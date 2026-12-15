# WAF en el Load Balancer (PROD). El primer WAF y los primeros 10 M de
# peticiones al mes no cuestan (lista de precios, dic 2026).
#
# - Límite de peticiones POST a /api/auth/ (login, MFA, refresh, logout).
# - Reglas de protección (OWASP) desde var.protection_capabilities. Sus
#   llaves y versiones se listan con la CLI (ver docs/plan-prod-resource-manager.md);
#   vacío = sin reglas de protección todavía.
# - waf_mode = "deteccion": las reglas solo marcan (CHECK). "bloqueo": 403.
#   El diseño pide 2 semanas en detección antes de bloquear.

locals {
  name              = "erp-${var.env}"
  protection_action = var.waf_mode == "bloqueo" ? "bloquear" : "revisar"
}

resource "oci_waf_web_app_firewall_policy" "this" {
  compartment_id = var.compartment_id
  display_name   = "waf-${local.name}"
  freeform_tags  = var.freeform_tags

  actions {
    name = "permitir"
    type = "ALLOW"
  }

  actions {
    name = "revisar"
    type = "CHECK"
  }

  actions {
    name = "bloquear"
    type = "RETURN_HTTP_RESPONSE"
    code = 403
    body {
      type = "STATIC_TEXT"
      text = "Solicitud bloqueada."
    }
  }

  actions {
    name = "limite"
    type = "RETURN_HTTP_RESPONSE"
    code = 429
    body {
      type = "STATIC_TEXT"
      text = "Demasiadas solicitudes. Intenta de nuevo en unos minutos."
    }
  }

  request_access_control {
    default_action_name = "permitir"
  }

  request_rate_limiting {
    rules {
      name               = "limite-auth"
      type               = "REQUEST_RATE_LIMITING"
      action_name        = "limite"
      condition_language = "JMESPATH"
      condition          = "http.request.method == 'POST' && starts_with(http.request.url.path, '/api/auth/')"

      configurations {
        period_in_seconds          = 60
        requests_limit             = var.auth_requests_per_minute
        action_duration_in_seconds = var.auth_block_seconds
      }
    }
  }

  dynamic "request_protection" {
    for_each = length(var.protection_capabilities) > 0 ? [1] : []
    content {
      rules {
        name                       = "owasp"
        type                       = "PROTECTION"
        action_name                = local.protection_action
        is_body_inspection_enabled = true

        dynamic "protection_capabilities" {
          for_each = var.protection_capabilities
          content {
            key     = protection_capabilities.value.key
            version = protection_capabilities.value.version
          }
        }
      }
    }
  }
}

resource "oci_waf_web_app_firewall" "this" {
  compartment_id             = var.compartment_id
  display_name               = "waf-${local.name}-lb"
  backend_type               = "LOAD_BALANCER"
  load_balancer_id           = var.load_balancer_id
  web_app_firewall_policy_id = oci_waf_web_app_firewall_policy.this.id
  freeform_tags              = var.freeform_tags
}

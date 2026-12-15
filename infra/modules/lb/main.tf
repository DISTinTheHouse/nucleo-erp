# Load Balancer flexible público.
#
# Modo simple (DEV): un backend set "bs-app" con Nginx de cada VM, que enruta
# por server_name a gunicorn (API) o a Next (frontend).
#
# Modo dividido (PROD, split_backends = true): un backend set por app con su
# propio health check (bs-api → /healthz/ de Django, bs-web → /webz/ de Next)
# y bs-acme, solo con la VM 1, para que la validación HTTP-01 de Let's
# Encrypt llegue a la VM donde corre certbot. Una política de ruteo elige el
# backend set por host y por ruta.
#
# Con certificado: 443 sirve y 80 redirige a HTTPS. Sin certificado: solo 80.

locals {
  name   = "erp-${var.env}"
  tls    = length(var.certificate_ids) > 0
  split  = var.split_backends
  max_bw = coalesce(var.max_bandwidth_mbps, var.bandwidth_mbps)

  # Llaves por posición (vm1, vm2...): las IPs de VMs nuevas no se conocen
  # en el plan y no pueden ser llaves de for_each.
  backend_ips = { for i, ip in var.backend_ips : "vm${i + 1}" => ip }

  split_sets = local.split ? {
    "bs-api"  = { health_path = var.health_check_path, ips = local.backend_ips }
    "bs-web"  = { health_path = var.web_health_check_path, ips = local.backend_ips }
    "bs-acme" = { health_path = var.health_check_path, ips = { for k, ip in local.backend_ips : k => ip if k == "vm1" } }
  } : {}

  split_backends = merge([
    for set_name, set in local.split_sets : {
      for vm, ip in set.ips : "${set_name}/${vm}" => { set = set_name, ip = ip }
    }
  ]...)

  reserved_ip_id = var.reserved_public_ip_id != null ? var.reserved_public_ip_id : try(oci_core_public_ip.lb[0].id, null)

  default_backend_set = local.split ? oci_load_balancer_backend_set.split["bs-web"].name : oci_load_balancer_backend_set.app[0].name
  routing_policy_name = local.split ? oci_load_balancer_load_balancer_routing_policy.hosts[0].name : null
}

resource "oci_load_balancer_load_balancer" "this" {
  compartment_id               = var.compartment_id
  display_name                 = "lb-${local.name}"
  shape                        = "flexible"
  subnet_ids                   = [var.subnet_id]
  network_security_group_ids   = var.nsg_ids
  is_private                   = false
  is_delete_protection_enabled = var.delete_protection ? true : null
  freeform_tags                = var.freeform_tags

  shape_details {
    minimum_bandwidth_in_mbps = var.bandwidth_mbps
    maximum_bandwidth_in_mbps = local.max_bw
  }

  # IP pública reservada: sobrevive a recrear el LB, así el DNS no cambia.
  # La condición usa solo valores de la configuración (el OCID de una IP
  # nueva no se conoce en el plan).
  dynamic "reserved_ips" {
    for_each = var.reserved_public_ip_id != null || var.create_reserved_ip ? [1] : []
    content {
      id = local.reserved_ip_id
    }
  }
}

resource "oci_core_public_ip" "lb" {
  count = var.create_reserved_ip && var.reserved_public_ip_id == null ? 1 : 0

  compartment_id = var.compartment_id
  display_name   = "ip-lb-${local.name}"
  lifetime       = "RESERVED"
  freeform_tags  = var.freeform_tags

  lifecycle {
    # Es la IP de los registros A del dominio.
    prevent_destroy = true
    # La asigna el LB al crearse.
    ignore_changes = [private_ip_id]
  }
}

# ---------- Modo simple (DEV) ----------

resource "oci_load_balancer_backend_set" "app" {
  count = local.split ? 0 : 1

  load_balancer_id = oci_load_balancer_load_balancer.this.id
  name             = "bs-app"
  policy           = "ROUND_ROBIN"

  health_checker {
    protocol          = "HTTP"
    port              = var.backend_port
    url_path          = var.health_check_path
    return_code       = 200
    interval_ms       = 10000
    timeout_in_millis = 3000
    retries           = 3
  }
}

# Antes de admitir el modo dividido el recurso no tenía count.
moved {
  from = oci_load_balancer_backend_set.app
  to   = oci_load_balancer_backend_set.app[0]
}

resource "oci_load_balancer_backend" "app" {
  for_each = local.split ? {} : local.backend_ips

  load_balancer_id = oci_load_balancer_load_balancer.this.id
  backendset_name  = oci_load_balancer_backend_set.app[0].name
  ip_address       = each.value
  port             = var.backend_port
}

# ---------- Modo dividido (PROD) ----------

resource "oci_load_balancer_backend_set" "split" {
  for_each = local.split_sets

  load_balancer_id = oci_load_balancer_load_balancer.this.id
  name             = each.key
  policy           = "ROUND_ROBIN"

  health_checker {
    protocol          = "HTTP"
    port              = var.backend_port
    url_path          = each.value.health_path
    return_code       = 200
    interval_ms       = 10000
    timeout_in_millis = 3000
    retries           = 3
  }
}

resource "oci_load_balancer_backend" "split" {
  for_each = local.split_backends

  load_balancer_id = oci_load_balancer_load_balancer.this.id
  backendset_name  = oci_load_balancer_backend_set.split[each.value.set].name
  ip_address       = each.value.ip
  port             = var.backend_port
}

# Las reglas se evalúan en orden y gana la primera que coincide. Lo que no
# coincide (otro host, health checks por IP) va al backend set por defecto
# del listener (bs-web), donde Nginx responde 444 a hosts desconocidos.
resource "oci_load_balancer_load_balancer_routing_policy" "hosts" {
  count = local.split ? 1 : 0

  load_balancer_id           = oci_load_balancer_load_balancer.this.id
  name                       = "por_host"
  condition_language_version = "V1"

  rules {
    name      = "acme"
    condition = "http.request.url.path sw '/.well-known/acme-challenge/'"
    actions {
      name             = "FORWARD_TO_BACKENDSET"
      backend_set_name = oci_load_balancer_backend_set.split["bs-acme"].name
    }
  }

  rules {
    name      = "api"
    condition = "http.request.headers[(i 'host')] eq '${var.api_hostname}'"
    actions {
      name             = "FORWARD_TO_BACKENDSET"
      backend_set_name = oci_load_balancer_backend_set.split["bs-api"].name
    }
  }

  rules {
    name      = "web"
    condition = "http.request.headers[(i 'host')] eq '${var.web_hostname}'"
    actions {
      name             = "FORWARD_TO_BACKENDSET"
      backend_set_name = oci_load_balancer_backend_set.split["bs-web"].name
    }
  }

  lifecycle {
    precondition {
      condition     = var.api_hostname != null && var.web_hostname != null
      error_message = "split_backends = true requiere api_hostname y web_hostname."
    }
  }
}

# ---------- Listeners ----------

resource "oci_load_balancer_rule_set" "https_redirect" {
  count = local.tls ? 1 : 0

  load_balancer_id = oci_load_balancer_load_balancer.this.id
  name             = "redirect_https"

  items {
    action = "REDIRECT"
    conditions {
      attribute_name  = "PATH"
      attribute_value = "/"
      operator        = "FORCE_LONGEST_PREFIX_MATCH"
    }
    redirect_uri {
      protocol = "HTTPS"
      port     = 443
      host     = "{host}"
      path     = "{path}"
      query    = "{query}"
    }
    response_code = 301
  }
}

resource "oci_load_balancer_listener" "http" {
  load_balancer_id         = oci_load_balancer_load_balancer.this.id
  name                     = "http"
  port                     = 80
  protocol                 = "HTTP"
  default_backend_set_name = local.default_backend_set
  routing_policy_name      = local.routing_policy_name
  rule_set_names           = local.tls ? [oci_load_balancer_rule_set.https_redirect[0].name] : []

  connection_configuration {
    idle_timeout_in_seconds = var.idle_timeout_seconds
  }
}

resource "oci_load_balancer_listener" "https" {
  count = local.tls ? 1 : 0

  load_balancer_id         = oci_load_balancer_load_balancer.this.id
  name                     = "https"
  port                     = 443
  protocol                 = "HTTP"
  default_backend_set_name = local.default_backend_set
  routing_policy_name      = local.routing_policy_name

  ssl_configuration {
    certificate_ids         = var.certificate_ids
    protocols               = ["TLSv1.2", "TLSv1.3"]
    verify_peer_certificate = false
  }

  connection_configuration {
    idle_timeout_in_seconds = var.idle_timeout_seconds
  }
}

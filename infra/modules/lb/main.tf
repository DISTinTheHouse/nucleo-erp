# Load Balancer flexible público. Un solo backend set (Nginx en la VM), que
# enruta por server_name a gunicorn (API) o a Next (frontend). Con
# certificado: 443 sirve y 80 redirige a HTTPS. Sin certificado: solo 80.

locals {
  name    = "erp-${var.env}"
  tls     = length(var.certificate_ids) > 0
  backend = "bs-app"
}

resource "oci_load_balancer_load_balancer" "this" {
  compartment_id             = var.compartment_id
  display_name               = "lb-${local.name}"
  shape                      = "flexible"
  subnet_ids                 = [var.subnet_id]
  network_security_group_ids = var.nsg_ids
  is_private                 = false
  freeform_tags              = var.freeform_tags

  shape_details {
    minimum_bandwidth_in_mbps = var.bandwidth_mbps
    maximum_bandwidth_in_mbps = var.bandwidth_mbps
  }
}

resource "oci_load_balancer_backend_set" "app" {
  load_balancer_id = oci_load_balancer_load_balancer.this.id
  name             = local.backend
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

resource "oci_load_balancer_backend" "app" {
  for_each = toset(var.backend_ips)

  load_balancer_id = oci_load_balancer_load_balancer.this.id
  backendset_name  = oci_load_balancer_backend_set.app.name
  ip_address       = each.value
  port             = var.backend_port
}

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
  default_backend_set_name = oci_load_balancer_backend_set.app.name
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
  default_backend_set_name = oci_load_balancer_backend_set.app.name

  ssl_configuration {
    certificate_ids         = var.certificate_ids
    protocols               = ["TLSv1.2", "TLSv1.3"]
    verify_peer_certificate = false
  }

  connection_configuration {
    idle_timeout_in_seconds = var.idle_timeout_seconds
  }
}

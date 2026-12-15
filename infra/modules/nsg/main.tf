# Tres NSG encadenadas: internet → LB (80/443) → app (Nginx) → db (5432).
# Cada salto solo acepta tráfico de la NSG anterior, no de un CIDR, así que
# añadir otra VM a la subred no le da acceso a la base por estar ahí.

locals {
  name = "erp-${var.env}"
  tcp  = "6"
}

resource "oci_core_network_security_group" "lb" {
  compartment_id = var.compartment_id
  vcn_id         = var.vcn_id
  display_name   = "nsg-${local.name}-lb"
  freeform_tags  = var.freeform_tags
}

resource "oci_core_network_security_group" "app" {
  compartment_id = var.compartment_id
  vcn_id         = var.vcn_id
  display_name   = "nsg-${local.name}-app"
  freeform_tags  = var.freeform_tags
}

resource "oci_core_network_security_group" "db" {
  compartment_id = var.compartment_id
  vcn_id         = var.vcn_id
  display_name   = "nsg-${local.name}-db"
  freeform_tags  = var.freeform_tags
}

# ---------- LB ----------

locals {
  lb_ingress = {
    for pair in setproduct(var.lb_ingress_cidrs, [80, 443]) :
    "${pair[0]}-${pair[1]}" => { cidr = pair[0], port = pair[1] }
  }
}

resource "oci_core_network_security_group_security_rule" "lb_in" {
  for_each = local.lb_ingress

  network_security_group_id = oci_core_network_security_group.lb.id
  direction                 = "INGRESS"
  protocol                  = local.tcp
  source_type               = "CIDR_BLOCK"
  source                    = each.value.cidr
  stateless                 = false
  description               = "Clientes → LB ${each.value.port}"

  tcp_options {
    destination_port_range {
      min = each.value.port
      max = each.value.port
    }
  }
}

resource "oci_core_network_security_group_security_rule" "lb_to_app" {
  network_security_group_id = oci_core_network_security_group.lb.id
  direction                 = "EGRESS"
  protocol                  = local.tcp
  destination_type          = "NETWORK_SECURITY_GROUP"
  destination               = oci_core_network_security_group.app.id
  stateless                 = false
  description               = "LB → Nginx (backends y health check)"

  tcp_options {
    destination_port_range {
      min = var.app_port
      max = var.app_port
    }
  }
}

# ---------- APP ----------

resource "oci_core_network_security_group_security_rule" "app_from_lb" {
  network_security_group_id = oci_core_network_security_group.app.id
  direction                 = "INGRESS"
  protocol                  = local.tcp
  source_type               = "NETWORK_SECURITY_GROUP"
  source                    = oci_core_network_security_group.lb.id
  stateless                 = false
  description               = "LB → Nginx"

  tcp_options {
    destination_port_range {
      min = var.app_port
      max = var.app_port
    }
  }
}

resource "oci_core_network_security_group_security_rule" "app_ssh_from_bastion" {
  count = var.app_ssh_source_cidr == null ? 0 : 1

  network_security_group_id = oci_core_network_security_group.app.id
  direction                 = "INGRESS"
  protocol                  = local.tcp
  source_type               = "CIDR_BLOCK"
  source                    = var.app_ssh_source_cidr
  stateless                 = false
  description               = "SSH solo desde el endpoint privado del OCI Bastion"

  tcp_options {
    destination_port_range {
      min = 22
      max = 22
    }
  }
}

resource "oci_core_network_security_group_security_rule" "app_to_db" {
  network_security_group_id = oci_core_network_security_group.app.id
  direction                 = "EGRESS"
  protocol                  = local.tcp
  destination_type          = "NETWORK_SECURITY_GROUP"
  destination               = oci_core_network_security_group.db.id
  stateless                 = false
  description               = "Django/worker → PostgreSQL"

  tcp_options {
    destination_port_range {
      min = var.db_port
      max = var.db_port
    }
  }
}

resource "oci_core_network_security_group_security_rule" "app_to_internet" {
  for_each = toset([for p in var.app_egress_tcp_ports : tostring(p)])

  network_security_group_id = oci_core_network_security_group.app.id
  direction                 = "EGRESS"
  protocol                  = local.tcp
  destination_type          = "CIDR_BLOCK"
  destination               = "0.0.0.0/0"
  stateless                 = false
  description               = "Salida por NAT, TCP ${each.value}"

  tcp_options {
    destination_port_range {
      min = tonumber(each.value)
      max = tonumber(each.value)
    }
  }
}

resource "oci_core_network_security_group_security_rule" "app_to_oracle_services" {
  network_security_group_id = oci_core_network_security_group.app.id
  direction                 = "EGRESS"
  protocol                  = local.tcp
  destination_type          = "SERVICE_CIDR_BLOCK"
  destination               = var.oracle_services_cidr
  stateless                 = false
  description               = "Object Storage y demás servicios OCI por el Service Gateway"

  tcp_options {
    destination_port_range {
      min = 443
      max = 443
    }
  }
}

# ---------- DB ----------

resource "oci_core_network_security_group_security_rule" "db_from_app" {
  network_security_group_id = oci_core_network_security_group.db.id
  direction                 = "INGRESS"
  protocol                  = local.tcp
  source_type               = "NETWORK_SECURITY_GROUP"
  source                    = oci_core_network_security_group.app.id
  stateless                 = false
  description               = "app → PostgreSQL"

  tcp_options {
    destination_port_range {
      min = var.db_port
      max = var.db_port
    }
  }
}
# Sin reglas de egreso en db: las respuestas a la app salen por ser stateful.

# ---------- OPS (solo PROD) ----------
# Runner de despliegue: entra solo SSH desde la subred ops (endpoint del
# Bastion) y sale por SSH a las VMs app, a internet por el NAT y a los
# servicios de OCI. No tiene ruta ni regla hacia la base.

locals {
  ops = var.ops_subnet_cidr != null
}

resource "oci_core_network_security_group" "ops" {
  count = local.ops ? 1 : 0

  compartment_id = var.compartment_id
  vcn_id         = var.vcn_id
  display_name   = "nsg-${local.name}-ops"
  freeform_tags  = var.freeform_tags
}

resource "oci_core_network_security_group_security_rule" "ops_ssh_from_bastion" {
  count = local.ops ? 1 : 0

  network_security_group_id = oci_core_network_security_group.ops[0].id
  direction                 = "INGRESS"
  protocol                  = local.tcp
  source_type               = "CIDR_BLOCK"
  source                    = var.ops_subnet_cidr
  stateless                 = false
  description               = "SSH al runner solo desde el endpoint privado del OCI Bastion"

  tcp_options {
    destination_port_range {
      min = 22
      max = 22
    }
  }
}

resource "oci_core_network_security_group_security_rule" "ops_to_app_ssh" {
  count = local.ops ? 1 : 0

  network_security_group_id = oci_core_network_security_group.ops[0].id
  direction                 = "EGRESS"
  protocol                  = local.tcp
  destination_type          = "NETWORK_SECURITY_GROUP"
  destination               = oci_core_network_security_group.app.id
  stateless                 = false
  description               = "Runner → VMs app por SSH (despliegue)"

  tcp_options {
    destination_port_range {
      min = 22
      max = 22
    }
  }
}

resource "oci_core_network_security_group_security_rule" "ops_to_internet" {
  for_each = local.ops ? toset([for p in var.ops_egress_tcp_ports : tostring(p)]) : toset([])

  network_security_group_id = oci_core_network_security_group.ops[0].id
  direction                 = "EGRESS"
  protocol                  = local.tcp
  destination_type          = "CIDR_BLOCK"
  destination               = "0.0.0.0/0"
  stateless                 = false
  description               = "Runner: salida por NAT, TCP ${each.value}"

  tcp_options {
    destination_port_range {
      min = tonumber(each.value)
      max = tonumber(each.value)
    }
  }
}

resource "oci_core_network_security_group_security_rule" "ops_to_oracle_services" {
  count = local.ops ? 1 : 0

  network_security_group_id = oci_core_network_security_group.ops[0].id
  direction                 = "EGRESS"
  protocol                  = local.tcp
  destination_type          = "SERVICE_CIDR_BLOCK"
  destination               = var.oracle_services_cidr
  stateless                 = false
  description               = "Runner → servicios OCI por el Service Gateway"

  tcp_options {
    destination_port_range {
      min = 443
      max = 443
    }
  }
}

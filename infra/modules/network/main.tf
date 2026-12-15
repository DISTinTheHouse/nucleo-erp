# VCN de tres subredes regionales: pública (LB), app (privada, sale a internet
# por NAT) y db (privada, sin salida a internet). Ningún tráfico se abre en las
# security lists: todas quedan vacías y las reglas viven en las NSG del módulo
# nsg, que se pegan a cada recurso. Así una regla nunca aplica "a toda la
# subred" por accidente.

locals {
  name      = "erp-${var.env}"
  dns_label = coalesce(var.dns_label, "erp${var.env}")
}

data "oci_core_services" "all" {
  filter {
    name   = "name"
    values = ["All .* Services In Oracle Services Network"]
    regex  = true
  }
}

resource "oci_core_vcn" "this" {
  compartment_id = var.compartment_id
  cidr_blocks    = [var.vcn_cidr]
  display_name   = "vcn-${local.name}"
  dns_label      = local.dns_label
  freeform_tags  = var.freeform_tags
}

resource "oci_core_internet_gateway" "this" {
  compartment_id = var.compartment_id
  vcn_id         = oci_core_vcn.this.id
  display_name   = "igw-${local.name}"
  enabled        = true
  freeform_tags  = var.freeform_tags
}

resource "oci_core_nat_gateway" "this" {
  compartment_id = var.compartment_id
  vcn_id         = oci_core_vcn.this.id
  display_name   = "nat-${local.name}"
  freeform_tags  = var.freeform_tags
}

resource "oci_core_service_gateway" "this" {
  compartment_id = var.compartment_id
  vcn_id         = oci_core_vcn.this.id
  display_name   = "sgw-${local.name}"
  freeform_tags  = var.freeform_tags

  services {
    service_id = data.oci_core_services.all.services[0].id
  }
}

# La security list por defecto que crea OCI (y el asistente de la consola)
# abre SSH 22 desde 0.0.0.0/0. Se toma control de ella y se deja sin reglas.
resource "oci_core_default_security_list" "this" {
  manage_default_resource_id = oci_core_vcn.this.default_security_list_id
  display_name               = "sl-${local.name}-default-vacia"
  freeform_tags              = var.freeform_tags
}

resource "oci_core_security_list" "empty" {
  compartment_id = var.compartment_id
  vcn_id         = oci_core_vcn.this.id
  display_name   = "sl-${local.name}-vacia"
  freeform_tags  = var.freeform_tags
  # Sin ingress_security_rules ni egress_security_rules a propósito: el
  # tráfico lo deciden las NSG.
}

resource "oci_core_route_table" "public" {
  compartment_id = var.compartment_id
  vcn_id         = oci_core_vcn.this.id
  display_name   = "rt-${local.name}-publica"
  freeform_tags  = var.freeform_tags

  route_rules {
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_internet_gateway.this.id
  }
}

resource "oci_core_route_table" "app" {
  compartment_id = var.compartment_id
  vcn_id         = oci_core_vcn.this.id
  display_name   = "rt-${local.name}-app"
  freeform_tags  = var.freeform_tags

  # Facturama, OpenAI, Google, SMTP, repos de paquetes.
  route_rules {
    destination       = "0.0.0.0/0"
    destination_type  = "CIDR_BLOCK"
    network_entity_id = oci_core_nat_gateway.this.id
  }

  # Object Storage, OS Management, logging... sin pasar por internet.
  route_rules {
    destination       = data.oci_core_services.all.services[0].cidr_block
    destination_type  = "SERVICE_CIDR_BLOCK"
    network_entity_id = oci_core_service_gateway.this.id
  }
}

resource "oci_core_route_table" "db" {
  compartment_id = var.compartment_id
  vcn_id         = oci_core_vcn.this.id
  display_name   = "rt-${local.name}-db"
  freeform_tags  = var.freeform_tags

  # Solo servicios de Oracle; la base nunca sale a internet.
  route_rules {
    destination       = data.oci_core_services.all.services[0].cidr_block
    destination_type  = "SERVICE_CIDR_BLOCK"
    network_entity_id = oci_core_service_gateway.this.id
  }
}

resource "oci_core_subnet" "public" {
  compartment_id             = var.compartment_id
  vcn_id                     = oci_core_vcn.this.id
  cidr_block                 = var.public_subnet_cidr
  display_name               = "subnet-${local.name}-publica-lb"
  dns_label                  = "pub"
  route_table_id             = oci_core_route_table.public.id
  security_list_ids          = [oci_core_security_list.empty.id]
  prohibit_public_ip_on_vnic = false
  freeform_tags              = var.freeform_tags
}

resource "oci_core_subnet" "app" {
  compartment_id             = var.compartment_id
  vcn_id                     = oci_core_vcn.this.id
  cidr_block                 = var.app_subnet_cidr
  display_name               = "subnet-${local.name}-privada-app"
  dns_label                  = "app"
  route_table_id             = oci_core_route_table.app.id
  security_list_ids          = [oci_core_security_list.empty.id]
  prohibit_public_ip_on_vnic = true
  freeform_tags              = var.freeform_tags
}

resource "oci_core_subnet" "db" {
  compartment_id             = var.compartment_id
  vcn_id                     = oci_core_vcn.this.id
  cidr_block                 = var.db_subnet_cidr
  display_name               = "subnet-${local.name}-privada-db"
  dns_label                  = "db"
  route_table_id             = oci_core_route_table.db.id
  security_list_ids          = [oci_core_security_list.empty.id]
  prohibit_public_ip_on_vnic = true
  freeform_tags              = var.freeform_tags
}

# ---------- Subred ops (solo PROD) ----------
# Runner de despliegue y endpoint privado del Bastion. Sale a internet por el
# NAT (GitHub, paquetes) igual que app y no recibe nada de internet.

# El endpoint del Bastion no acepta NSG: lo rigen las security lists de su
# subred. Esta deja salir SSH dentro de la VCN (Bastion → VMs y runner →
# VMs); quién lo recibe lo decide la NSG de destino.
resource "oci_core_security_list" "ops" {
  count = var.ops_subnet_cidr == null ? 0 : 1

  compartment_id = var.compartment_id
  vcn_id         = oci_core_vcn.this.id
  display_name   = "sl-${local.name}-ops-ssh-salida"
  freeform_tags  = var.freeform_tags

  egress_security_rules {
    destination      = var.vcn_cidr
    destination_type = "CIDR_BLOCK"
    protocol         = "6"
    stateless        = false
    description      = "SSH del Bastion y del runner hacia la VCN"

    tcp_options {
      min = 22
      max = 22
    }
  }
}

resource "oci_core_subnet" "ops" {
  count = var.ops_subnet_cidr == null ? 0 : 1

  compartment_id             = var.compartment_id
  vcn_id                     = oci_core_vcn.this.id
  cidr_block                 = var.ops_subnet_cidr
  display_name               = "subnet-${local.name}-privada-ops"
  dns_label                  = "ops"
  route_table_id             = oci_core_route_table.app.id
  security_list_ids          = [oci_core_security_list.ops[0].id]
  prohibit_public_ip_on_vnic = true
  freeform_tags              = var.freeform_tags
}

# VMs Ampere A1 privadas (sin IP pública) con Nginx + gunicorn + Next
# standalone + worker bajo systemd. SSH (usuario ubuntu) solo a través de OCI Bastion.
# DEV: 1 VM. PROD: 2 VMs, cada una en su fault domain (Monterrey tiene un solo AD).

locals {
  name  = "erp-${var.env}"
  multi = var.instance_count > 1
}

data "oci_identity_availability_domains" "ads" {
  compartment_id = var.compartment_id
}

data "oci_core_images" "latest" {
  compartment_id           = var.compartment_id
  operating_system         = var.image_operating_system
  operating_system_version = var.image_operating_system_version
  shape                    = var.shape
  sort_by                  = "TIMECREATED"
  sort_order               = "DESC"
}

resource "oci_core_instance" "app" {
  count = var.instance_count

  compartment_id      = var.compartment_id
  availability_domain = data.oci_identity_availability_domains.ads.availability_domains[var.availability_domain_index].name
  # Con una sola VM los nombres no cambian (DEV). Con varias: -1, -2...
  display_name  = local.multi ? "vm-erp-app-${var.env}-${count.index + 1}" : "vm-erp-app-${var.env}"
  fault_domain  = length(var.fault_domains) > 0 ? var.fault_domains[count.index % length(var.fault_domains)] : null
  shape         = var.shape
  freeform_tags = var.freeform_tags

  shape_config {
    ocpus         = var.ocpus
    memory_in_gbs = var.memory_gbs
  }

  source_details {
    source_type             = "image"
    source_id               = coalesce(var.image_id, data.oci_core_images.latest.images[0].id)
    boot_volume_size_in_gbs = var.boot_volume_gbs
  }

  create_vnic_details {
    subnet_id        = var.subnet_id
    nsg_ids          = var.nsg_ids
    assign_public_ip = false
    hostname_label   = local.multi ? "erp-app-${var.env}-${count.index + 1}" : "erp-app-${var.env}"
  }

  agent_config {
    plugins_config {
      name          = "Bastion"
      desired_state = var.enable_bastion ? "ENABLED" : "DISABLED"
    }
  }

  metadata = {
    ssh_authorized_keys = var.ssh_public_keys
    user_data = base64encode(templatefile("${path.module}/cloud-init.yaml.tftpl", {
      app_port               = var.app_port
      api_hostname           = var.api_hostname
      web_hostname           = var.web_hostname
      install_local_postgres = var.install_local_postgres
      gunicorn_workers       = coalesce(var.gunicorn_workers, max(1, 2 * var.ocpus - 1))
      trusted_proxy_cidr     = var.trusted_proxy_cidr == null ? "" : var.trusted_proxy_cidr
      # Con real_ip, $remote_addr ya es la IP del cliente: Django recibe solo
      # esa y no lo que el cliente haya escrito en X-Forwarded-For.
      forwarded_for = var.trusted_proxy_cidr == null ? "$proxy_add_x_forwarded_for" : "$remote_addr"
    }))
  }

  instance_options {
    are_legacy_imds_endpoints_disabled = true
  }

  lifecycle {
    # Sin image_id fijo, una imagen nueva cambiaría source_id y recrearía la
    # VM. cloud-init solo corre al crearla: cambiar el bootstrap no debe
    # recrear una VM ya desplegada (para aplicarlo, `terraform apply -replace`).
    ignore_changes = [source_details[0].source_id, metadata["user_data"]]
  }
}

# Antes de admitir varias VMs el recurso no tenía count.
moved {
  from = oci_core_instance.app
  to   = oci_core_instance.app[0]
}

resource "oci_bastion_bastion" "this" {
  count = var.enable_bastion ? 1 : 0

  compartment_id               = var.compartment_id
  bastion_type                 = "STANDARD"
  name                         = "bastion${replace(local.name, "-", "")}"
  target_subnet_id             = coalesce(var.bastion_subnet_id, var.subnet_id)
  client_cidr_block_allow_list = var.bastion_client_cidrs
  max_session_ttl_in_seconds   = 10800
  freeform_tags                = var.freeform_tags

  lifecycle {
    precondition {
      condition     = length(var.bastion_client_cidrs) > 0
      error_message = "Con enable_bastion=true define bastion_client_cidrs (tu IP pública /32)."
    }
  }
}

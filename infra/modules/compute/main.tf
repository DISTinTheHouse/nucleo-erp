# Una VM Ampere A1 privada (sin IP pública) con Nginx + gunicorn + Next
# standalone + worker bajo systemd. SSH (usuario ubuntu) solo a través de OCI Bastion.

locals {
  name = "erp-${var.env}"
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
  compartment_id      = var.compartment_id
  availability_domain = data.oci_identity_availability_domains.ads.availability_domains[var.availability_domain_index].name
  display_name        = "vm-erp-app-${var.env}"
  shape               = var.shape
  freeform_tags       = var.freeform_tags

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
    hostname_label   = "erp-app-${var.env}"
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

resource "oci_bastion_bastion" "this" {
  count = var.enable_bastion ? 1 : 0

  compartment_id               = var.compartment_id
  bastion_type                 = "STANDARD"
  name                         = "bastion${replace(local.name, "-", "")}"
  target_subnet_id             = var.subnet_id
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

# Runner de despliegue de PROD: VM A1 privada en la subred ops, separada de
# las VMs app. Compila (venv de Django y build de Next, mismo aarch64 que las
# VMs) y despliega por SSH VM por VM. No tiene secretos de la app, ni acceso
# a la base, ni permisos en OCI (no está en ningún dynamic group).
#
# Terraform solo deja el sistema base. El runner de GitHub Actions se
# registra a mano con un token de un solo uso (ver docs/runner-github-actions.md).

data "oci_identity_availability_domains" "ads" {
  compartment_id = var.compartment_id
}

data "oci_core_images" "latest" {
  compartment_id           = var.compartment_id
  operating_system         = "Canonical Ubuntu"
  operating_system_version = "24.04"
  shape                    = var.shape
  sort_by                  = "TIMECREATED"
  sort_order               = "DESC"
}

resource "oci_core_instance" "runner" {
  compartment_id      = var.compartment_id
  availability_domain = data.oci_identity_availability_domains.ads.availability_domains[var.availability_domain_index].name
  fault_domain        = var.fault_domain
  display_name        = "vm-erp-runner-${var.env}"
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
    hostname_label   = "erp-runner-${var.env}"
  }

  agent_config {
    plugins_config {
      name          = "Bastion"
      desired_state = "ENABLED"
    }
  }

  metadata = {
    ssh_authorized_keys = var.ssh_public_keys
    user_data           = base64encode(file("${path.module}/cloud-init.yaml"))
  }

  instance_options {
    are_legacy_imds_endpoints_disabled = true
  }

  lifecycle {
    ignore_changes = [source_details[0].source_id, metadata["user_data"]]

    precondition {
      condition     = var.subnet_id != null
      error_message = "El runner necesita la subred ops (ops_subnet_cidr)."
    }
  }
}

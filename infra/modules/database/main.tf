# OCI Database with PostgreSQL, gestionada, en la subred db y detrás de la
# NSG db (solo acepta 5432 desde la NSG app). Sin endpoint público.
#
# Alta disponibilidad (PROD): instance_count = 2 con almacenamiento por AD.
# En una región de un solo AD (Monterrey), OCI pone los nodos en fault
# domains distintos; failover automático con RTO < 2 min y RPO 0.

data "oci_identity_availability_domains" "ads" {
  compartment_id = var.compartment_id
}

locals {
  name = "erp-${var.env}"

  storage_ad = var.storage_regionally_durable ? null : data.oci_identity_availability_domains.ads.availability_domains[var.availability_domain_index].name

  config_items = merge(
    length(var.enabled_extensions) > 0 ? { "oci.admin_enabled_extensions" = join(",", var.enabled_extensions) } : {},
    var.extra_config_overrides,
  )

  use_vault = var.admin_password_secret_id != null
}

resource "oci_psql_configuration" "this" {
  count = length(local.config_items) > 0 ? 1 : 0

  compartment_id = var.compartment_id
  display_name   = "pgcfg-${local.name}"
  description    = "Configuración del ERP (extensiones habilitadas por admin)"
  db_version     = var.db_version
  is_flexible    = true
  # Configuración flexible: OCPU/memoria en 0, la define el DB system.
  instance_ocpu_count         = 0
  instance_memory_size_in_gbs = 0
  compatible_shapes           = [var.shape]
  freeform_tags               = var.freeform_tags

  db_configuration_overrides {
    dynamic "items" {
      for_each = local.config_items
      content {
        config_key             = items.key
        overriden_config_value = items.value
      }
    }
  }
}

resource "oci_psql_db_system" "this" {
  compartment_id              = var.compartment_id
  display_name                = "pg-${local.name}"
  description                 = "PostgreSQL del ERP Lazzar (${var.env})"
  db_version                  = var.db_version
  shape                       = var.shape
  instance_ocpu_count         = var.ocpu_count
  instance_memory_size_in_gbs = var.memory_gbs
  instance_count              = var.instance_count
  config_id                   = length(oci_psql_configuration.this) > 0 ? oci_psql_configuration.this[0].id : null
  freeform_tags               = var.freeform_tags

  network_details {
    subnet_id = var.subnet_id
    nsg_ids   = var.nsg_ids
  }

  storage_details {
    system_type           = "OCI_OPTIMIZED_STORAGE"
    is_regionally_durable = var.storage_regionally_durable
    availability_domain   = local.storage_ad
  }

  credentials {
    username = var.admin_username
    password_details {
      password_type  = local.use_vault ? "VAULT_SECRET" : "PLAIN_TEXT"
      secret_id      = local.use_vault ? var.admin_password_secret_id : null
      secret_version = local.use_vault ? tostring(var.admin_password_secret_version) : null
      password       = local.use_vault ? null : var.admin_password
    }
  }

  management_policy {
    maintenance_window_start = var.maintenance_window_start
    backup_policy {
      kind           = "DAILY"
      backup_start   = var.backup_start
      retention_days = var.backup_retention_days

      # Copia de cada backup a otra región (recuperación ante desastre).
      dynamic "copy_policy" {
        for_each = length(var.backup_copy_regions) > 0 ? [1] : []
        content {
          compartment_id   = coalesce(var.backup_copy_compartment_id, var.compartment_id)
          regions          = var.backup_copy_regions
          retention_period = var.backup_copy_retention_days
        }
      }
    }

    # Point-in-time recovery: restaurar a cualquier momento de la ventana,
    # siempre a un DB system nuevo.
    dynamic "pitr_policy" {
      for_each = var.pitr_restore_days == null ? [] : [var.pitr_restore_days]
      content {
        kind         = "STANDARD"
        restore_days = pitr_policy.value
      }
    }
  }

  lifecycle {
    # La contraseña solo se usa al crear; rotarla es una operación aparte
    # (consola o `oci psql db-system reset-master-user-password`).
    ignore_changes = [credentials]

    precondition {
      condition     = var.admin_password_secret_id != null || var.admin_password != null
      error_message = "Define admin_password_secret_id (Vault, recomendado) o admin_password."
    }

    precondition {
      condition     = var.pitr_restore_days == null || var.pitr_restore_days <= var.backup_retention_days
      error_message = "pitr_restore_days no puede pasar de backup_retention_days."
    }
  }
}

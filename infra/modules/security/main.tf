# Vault, llave y la identidad de las VMs app (PROD).
#
# - Vault virtual (DEFAULT, sin costo) con una llave AES-256 en HSM para
#   cifrar los secretos. Terraform crea el Vault y la llave; los secretos de
#   la app los capturas tú en la consola con el prefijo erp-<env>-app-.
# - La contraseña del admin de PostgreSQL la genera Vault (auto-generación):
#   no pasa por Terraform, ni por el state, ni por una persona.
# - Dynamic group con las VMs app y una política mínima: leer los secretos
#   erp-<env>-app-*, usar el bucket de archivos y solo crear/leer en el de
#   respaldos (no borrar ni sobrescribir).

locals {
  name       = "erp-${var.env}"
  dg_name    = "dg-erp-${var.env}-app"
  dg         = "dynamic-group '${var.identity_domain_name}'/'${local.dg_name}'"
  in_env     = "in compartment id ${var.compartment_id}"
  app_prefix = "erp-${var.env}-app-"
}

resource "oci_kms_vault" "this" {
  compartment_id = var.compartment_id
  display_name   = "vault-${local.name}"
  vault_type     = "DEFAULT"
  freeform_tags  = var.freeform_tags

  lifecycle {
    # Borrar un Vault borra sus llaves y deja ilegible todo lo cifrado.
    prevent_destroy = true
  }
}

resource "oci_kms_key" "secrets" {
  compartment_id      = var.compartment_id
  display_name        = "key-${local.name}-secretos"
  management_endpoint = oci_kms_vault.this.management_endpoint
  protection_mode     = "HSM"
  freeform_tags       = var.freeform_tags

  key_shape {
    algorithm = "AES"
    length    = 32
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "oci_vault_secret" "db_admin" {
  count = var.create_db_admin_secret ? 1 : 0

  compartment_id = var.compartment_id
  vault_id       = oci_kms_vault.this.id
  key_id         = oci_kms_key.secrets.id
  secret_name    = "pg-${local.name}-admin"
  description    = "Contraseña del admin de PostgreSQL (erpadmin). La genera Vault."
  freeform_tags  = var.freeform_tags

  enable_auto_generation = true
  secret_generation_context {
    generation_type     = "PASSPHRASE"
    generation_template = "DBAAS_DEFAULT_PASSWORD"
    passphrase_length   = var.db_admin_password_length
  }

  lifecycle {
    prevent_destroy = true
  }
}

# ---------- Identidad de las VMs app ----------

resource "oci_identity_dynamic_group" "app" {
  provider = oci.home

  compartment_id = var.tenancy_ocid
  name           = local.dg_name
  description    = "VMs app del ERP (${var.env}): leen sus secretos y usan los buckets con su propia identidad"
  matching_rule  = "ANY {${join(", ", [for id in var.app_instance_ids : "instance.id = '${id}'"])}}"
  freeform_tags  = var.freeform_tags
}

resource "oci_identity_policy" "app" {
  provider = oci.home

  compartment_id = var.compartment_id
  name           = "erp-${var.env}-app"
  description    = "Lo mínimo que necesitan las VMs app del ERP (${var.env})"
  freeform_tags  = var.freeform_tags

  statements = concat(
    [
      # Solo los secretos de la app; el del admin de la base queda fuera.
      "Allow ${local.dg} to read secret-bundles ${local.in_env} where target.secret.name = /${local.app_prefix}*/",
      "Allow ${local.dg} to read buckets ${local.in_env} where target.bucket.name = '${var.files_bucket_name}'",
      "Allow ${local.dg} to manage objects ${local.in_env} where target.bucket.name = '${var.files_bucket_name}'",
    ],
    var.backups_bucket_name == null ? [] : [
      "Allow ${local.dg} to read buckets ${local.in_env} where target.bucket.name = '${var.backups_bucket_name}'",
      "Allow ${local.dg} to manage objects ${local.in_env} where all {target.bucket.name = '${var.backups_bucket_name}', any {request.permission = 'OBJECT_CREATE', request.permission = 'OBJECT_INSPECT', request.permission = 'OBJECT_READ'}}",
    ],
  )

  depends_on = [oci_identity_dynamic_group.app]
}

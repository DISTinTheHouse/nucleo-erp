# Bucket privado y versionado para documentos del negocio (arte de bordado,
# PDFs adjuntos, .cer del SAT...). Django lo usa por la API S3 compatible de
# Object Storage con django-storages y sirve URLs prefirmadas: el bucket nunca
# es público. Ver docs/almacenamiento-archivos.md.

locals {
  bucket         = coalesce(var.bucket_name, "erp-${var.env}-files")
  backups_bucket = "erp-${var.env}-backups"
  sa             = "svc-erp-${var.env}-storage"
  group          = "erp-${var.env}-storage"

  # Buckets donde el propio servicio de Object Storage aplica reglas de
  # ciclo de vida.
  lifecycle_buckets = concat(
    var.noncurrent_version_retention_days > 0 ? [local.bucket] : [],
    var.create_backups_bucket ? [local.backups_bucket] : [],
  )
}

data "oci_objectstorage_namespace" "this" {
  compartment_id = var.tenancy_ocid
}

resource "oci_objectstorage_bucket" "files" {
  compartment_id = var.compartment_id
  namespace      = data.oci_objectstorage_namespace.this.namespace
  name           = local.bucket
  access_type    = "NoPublicAccess"
  storage_tier   = "Standard"
  versioning     = "Enabled"
  freeform_tags  = var.freeform_tags

  lifecycle {
    prevent_destroy = true
  }
}

# Las reglas de ciclo de vida las ejecuta el propio servicio de Object
# Storage, que necesita permiso explícito en el compartment.
resource "oci_identity_policy" "lifecycle_service" {
  count    = length(local.lifecycle_buckets) > 0 ? 1 : 0
  provider = oci.home

  compartment_id = var.compartment_id
  name           = "objectstorage-lifecycle-${var.env}"
  description    = "Permite al servicio Object Storage aplicar reglas de ciclo de vida en ${join(", ", local.lifecycle_buckets)}"
  freeform_tags  = var.freeform_tags
  statements = [
    for b in local.lifecycle_buckets :
    "Allow service objectstorage-${var.region} to manage object-family in compartment id ${var.compartment_id} where target.bucket.name='${b}'"
  ]
}

resource "oci_objectstorage_object_lifecycle_policy" "files" {
  count = var.noncurrent_version_retention_days > 0 ? 1 : 0

  namespace = data.oci_objectstorage_namespace.this.namespace
  bucket    = oci_objectstorage_bucket.files.name

  rules {
    name        = "borrar-versiones-viejas"
    action      = "DELETE"
    target      = "previous-object-versions"
    is_enabled  = true
    time_amount = var.noncurrent_version_retention_days
    time_unit   = "DAYS"
  }

  depends_on = [oci_identity_policy.lifecycle_service]
}

# ---------- Bucket de respaldos lógicos (PROD) ----------
# pg_dump cada hora y antes de cada migración. Las VMs solo crean y leen
# objetos (política del módulo security): no pueden borrar ni sobrescribir,
# así que una VM comprometida no borra los respaldos. El ciclo de vida los
# borra solos: 35 días, salvo mensual/ (12 meses).

resource "oci_objectstorage_bucket" "backups" {
  count = var.create_backups_bucket ? 1 : 0

  compartment_id = var.compartment_id
  namespace      = data.oci_objectstorage_namespace.this.namespace
  name           = local.backups_bucket
  access_type    = "NoPublicAccess"
  storage_tier   = "Standard"
  # Las reglas de retención no se pueden poner en un bucket con versionado.
  versioning    = "Disabled"
  freeform_tags = var.freeform_tags

  # Respaldos inmutables (WORM): nadie, ni un administrador, puede borrar ni
  # sobrescribir un objeto antes de backups_immutable_days días desde que se
  # subió. Sin bloqueo, un administrador todavía puede quitar la regla;
  # con backups_retention_lock_time queda bloqueada para siempre (OCI espera
  # 14 días antes de bloquearla; después solo se puede alargar).
  dynamic "retention_rules" {
    for_each = var.backups_immutable_days > 0 ? [1] : []
    content {
      display_name = "respaldos-inmutables"
      duration {
        time_amount = var.backups_immutable_days
        time_unit   = "DAYS"
      }
      time_rule_locked = var.backups_retention_lock_time
    }
  }

  lifecycle {
    prevent_destroy = true

    precondition {
      condition     = var.backups_immutable_days <= var.backups_retention_days
      error_message = "backups_immutable_days no puede pasar de backups_retention_days: el ciclo de vida no puede borrar objetos protegidos."
    }
    precondition {
      condition     = var.backups_retention_lock_time == null || var.backups_immutable_days > 0
      error_message = "backups_retention_lock_time necesita una regla de inmutabilidad (backups_immutable_days > 0)."
    }
  }
}

resource "oci_objectstorage_object_lifecycle_policy" "backups" {
  count = var.create_backups_bucket ? 1 : 0

  namespace = data.oci_objectstorage_namespace.this.namespace
  bucket    = oci_objectstorage_bucket.backups[0].name

  rules {
    name        = "borrar-respaldos-viejos"
    action      = "DELETE"
    target      = "objects"
    is_enabled  = true
    time_amount = var.backups_retention_days
    time_unit   = "DAYS"

    object_name_filter {
      exclusion_patterns = ["${var.monthly_backups_prefix}*"]
    }
  }

  rules {
    name        = "borrar-mensuales-viejos"
    action      = "DELETE"
    target      = "objects"
    is_enabled  = true
    time_amount = var.monthly_backups_retention_days
    time_unit   = "DAYS"

    object_name_filter {
      inclusion_prefixes = [var.monthly_backups_prefix]
    }
  }

  rules {
    name        = "abortar-cargas-incompletas"
    action      = "ABORT"
    target      = "multipart-uploads"
    is_enabled  = true
    time_amount = 2
    time_unit   = "DAYS"
  }

  depends_on = [oci_identity_policy.lifecycle_service]
}

# ---------- Identidad para la API S3 compatible ----------
# La API S3 de OCI no acepta instance principals: autentica con Customer
# Secret Keys, que pertenecen a un usuario. Se crea uno de servicio, sin
# consola ni llaves API, con acceso SOLO a los objetos de este bucket.

resource "oci_identity_user" "storage" {
  count    = var.create_service_user ? 1 : 0
  provider = oci.home

  compartment_id = var.tenancy_ocid
  name           = local.sa
  description    = "Usuario de servicio: Django → bucket ${local.bucket} (API S3)"
  email          = var.service_user_email
  freeform_tags  = var.freeform_tags

  lifecycle {
    precondition {
      condition     = var.service_user_email != null
      error_message = "create_service_user=true requiere service_user_email."
    }
  }
}

resource "oci_identity_user_capabilities_management" "storage" {
  count    = var.create_service_user ? 1 : 0
  provider = oci.home

  user_id                      = oci_identity_user.storage[0].id
  can_use_api_keys             = false
  can_use_auth_tokens          = false
  can_use_console_password     = false
  can_use_customer_secret_keys = true
  can_use_smtp_credentials     = false
}

resource "oci_identity_group" "storage" {
  count    = var.create_service_user ? 1 : 0
  provider = oci.home

  compartment_id = var.tenancy_ocid
  name           = local.group
  description    = "Acceso de la app al bucket ${local.bucket}"
  freeform_tags  = var.freeform_tags
}

resource "oci_identity_user_group_membership" "storage" {
  count    = var.create_service_user ? 1 : 0
  provider = oci.home

  user_id  = oci_identity_user.storage[0].id
  group_id = oci_identity_group.storage[0].id
}

resource "oci_identity_policy" "storage" {
  count    = var.create_service_user ? 1 : 0
  provider = oci.home

  compartment_id = var.compartment_id
  name           = "erp-${var.env}-storage"
  description    = "La app lee y escribe objetos solo en ${local.bucket}"
  freeform_tags  = var.freeform_tags
  statements = [
    "Allow group '${var.identity_domain_name}'/'${local.group}' to read buckets in compartment id ${var.compartment_id} where target.bucket.name='${local.bucket}'",
    "Allow group '${var.identity_domain_name}'/'${local.group}' to manage objects in compartment id ${var.compartment_id} where target.bucket.name='${local.bucket}'",
  ]

  depends_on = [oci_identity_group.storage]
}

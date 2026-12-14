# Recuperación ante desastre regional (opción A del diseño).
#
# Con dr_region definido (mx-queretaro-1):
# - cada backup de PostgreSQL se copia a esa región (14 días);
# - erp-prod-files y erp-prod-backups se replican a buckets *-dr allá
#   (los borrados también se replican; los objetos subidos antes de crear la
#   replicación no se copian);
# - recuperar = aplicar este mismo Terraform con region = dr_region y
#   restaurar desde lo copiado (runbook en el doc de diseño).
#
# Requisito: la tenancy suscrita a dr_region ANTES del plan. Oracle no
# permite cancelar una suscripción a región. dr_region = null: no se crea
# nada de esto.

provider "oci" {
  alias  = "dr"
  region = coalesce(var.dr_region, var.region)
}

locals {
  dr_buckets = local.dr ? {
    files   = local.files_bucket
    backups = local.backups_bucket
  } : {}
}

module "dr_storage" {
  source = "../../modules/dr-storage"
  count  = local.dr ? 1 : 0
  providers = {
    oci = oci.dr
  }

  compartment_id = var.compartment_ocid
  tenancy_ocid   = var.tenancy_ocid
  bucket_names   = { for k, name in local.dr_buckets : k => "${name}-dr" }
  freeform_tags  = merge(local.tags, { uso = "recuperacion" })
}

# La replicación la ejecuta el servicio Object Storage de la región origen.
resource "oci_identity_policy" "replication" {
  count    = local.dr ? 1 : 0
  provider = oci.home

  compartment_id = var.compartment_ocid
  name           = "objectstorage-replicacion-prod"
  description    = "Object Storage de ${var.region} replica los buckets de PROD a la región de recuperación"
  freeform_tags  = local.tags
  statements = [
    "Allow service objectstorage-${var.region} to manage object-family in compartment id ${var.compartment_ocid}",
  ]
}

resource "oci_objectstorage_replication_policy" "dr" {
  for_each = local.dr_buckets

  namespace               = module.erp.namespace
  bucket                  = each.key == "files" ? module.erp.bucket_name : module.erp.backups_bucket_name
  name                    = "dr-${each.key}"
  destination_region_name = var.dr_region
  destination_bucket_name = module.dr_storage[0].bucket_names[each.key]

  depends_on = [oci_identity_policy.replication]
}

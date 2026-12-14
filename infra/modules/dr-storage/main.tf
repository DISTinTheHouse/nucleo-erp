# Buckets destino de la replicación a la región de recuperación (Querétaro).
# Se usan con un provider apuntando a esa región. Al crear la política de
# replicación en el bucket origen, estos quedan de solo lectura: solo los
# actualiza la replicación, que también replica los borrados.

data "oci_objectstorage_namespace" "this" {
  compartment_id = var.tenancy_ocid
}

resource "oci_objectstorage_bucket" "dr" {
  for_each = var.bucket_names

  compartment_id = var.compartment_id
  namespace      = data.oci_objectstorage_namespace.this.namespace
  name           = each.value
  access_type    = "NoPublicAccess"
  storage_tier   = "Standard"
  versioning     = "Disabled"
  freeform_tags  = var.freeform_tags

  lifecycle {
    prevent_destroy = true
  }
}

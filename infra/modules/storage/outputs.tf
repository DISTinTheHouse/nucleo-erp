output "bucket_name" {
  value = oci_objectstorage_bucket.files.name
}

output "backups_bucket_name" {
  value = try(oci_objectstorage_bucket.backups[0].name, null)
}

output "namespace" {
  value = data.oci_objectstorage_namespace.this.namespace
}

output "s3_endpoint_url" {
  description = "AWS_S3_ENDPOINT_URL para django-storages."
  value       = "https://${data.oci_objectstorage_namespace.this.namespace}.compat.objectstorage.${var.region}.oraclecloud.com"
}

output "service_user_id" {
  description = "Genera su Customer Secret Key en la consola (Identidad → Usuarios → este usuario → Customer secret keys)."
  value       = try(oci_identity_user.storage[0].id, null)
}

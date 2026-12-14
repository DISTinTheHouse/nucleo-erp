output "bucket_names" {
  value = { for k, b in oci_objectstorage_bucket.dr : k => b.name }
}

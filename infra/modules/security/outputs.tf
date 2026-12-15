output "vault_id" {
  value = oci_kms_vault.this.id
}

output "key_id" {
  value = oci_kms_key.secrets.id
}

output "db_admin_secret_id" {
  value = try(oci_vault_secret.db_admin[0].id, null)
}

output "app_dynamic_group" {
  value = local.dg_name
}

output "app_secret_prefix" {
  description = "Prefijo de los secretos que las VMs pueden leer."
  value       = local.app_prefix
}

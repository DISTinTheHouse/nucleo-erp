output "lb_public_ip" {
  description = "IP reservada del LB: destino de los registros A (con tu OK)."
  value       = module.erp.lb_public_ip
}

output "lb_backend_sets" {
  value = module.erp.lb_backend_sets
}

output "app_private_ips" {
  value = module.erp.app_private_ips
}

output "runner_private_ip" {
  value = module.erp.runner_private_ip
}

output "bastion_id" {
  value = module.erp.bastion_id
}

output "db_private_ip" {
  value = module.erp.db_private_ip
}

output "db_admin_secret_id" {
  description = "Secreto con la contraseña de erpadmin (se ve en la consola de Vault)."
  value       = module.erp.db_admin_secret_id
}

output "vault_id" {
  value = module.erp.vault_id
}

output "vault_key_id" {
  value = module.erp.vault_key_id
}

output "app_secret_prefix" {
  description = "Nombre de los secretos que pueden leer las VMs: <prefijo><nombre>."
  value       = module.erp.app_secret_prefix
}

output "bucket_name" {
  value = module.erp.bucket_name
}

output "backups_bucket_name" {
  value = module.erp.backups_bucket_name
}

output "alerts_topic_id" {
  value = module.erp.alerts_topic_id
}

output "dr_buckets" {
  value = try(module.dr_storage[0].bucket_names, {})
}

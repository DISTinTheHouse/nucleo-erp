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

# Segunda llave del bloqueo irreversible: el plan falla si las dos fechas no
# coinciden, así que un solo campo lleno (o un error de dedo) no bloquea nada.
output "backups_retention_lock_time" {
  description = "Fecha en que la regla de erp-prod-backups queda bloqueada para siempre (null = sin bloqueo)."
  value       = local.lock_time

  precondition {
    condition     = local.lock_time == local.lock_confirm
    error_message = "Bloqueo irreversible: backups_retention_lock_confirm debe repetir exactamente la fecha de backups_retention_lock_time, o las dos deben ir vacías. Ver docs/bloqueo-respaldos-inmutables.md."
  }
}

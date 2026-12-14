output "vcn_id" {
  value = module.network.vcn_id
}

output "lb_public_ip" {
  value = module.lb.public_ip
}

output "app_instance_id" {
  value = module.compute.instance_id
}

output "app_private_ip" {
  value = module.compute.private_ip
}

output "app_instance_ids" {
  value = module.compute.instance_ids
}

output "app_private_ips" {
  value = module.compute.private_ips
}

output "bastion_id" {
  value = module.compute.bastion_id
}

output "db_system_id" {
  value = try(module.database[0].db_system_id, null)
}

output "db_private_ip" {
  value = try(module.database[0].primary_endpoint_ip, null)
}

output "bucket_name" {
  value = module.storage.bucket_name
}

output "s3_endpoint_url" {
  value = module.storage.s3_endpoint_url
}

output "storage_service_user_id" {
  value = module.storage.service_user_id
}

output "namespace" {
  value = module.storage.namespace
}

output "backups_bucket_name" {
  value = module.storage.backups_bucket_name
}

output "lb_backend_sets" {
  value = module.lb.backend_set_names
}

output "vault_id" {
  value = try(module.security[0].vault_id, null)
}

output "vault_key_id" {
  value = try(module.security[0].key_id, null)
}

output "db_admin_secret_id" {
  value = local.db_admin_secret_id
}

output "app_secret_prefix" {
  value = try(module.security[0].app_secret_prefix, null)
}

output "alerts_topic_id" {
  value = try(module.observability[0].topic_id, null)
}

output "runner_private_ip" {
  value = try(module.runner[0].private_ip, null)
}

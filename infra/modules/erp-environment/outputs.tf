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

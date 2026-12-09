output "lb_public_ip" {
  value = module.erp.lb_public_ip
}

output "app_private_ip" {
  value = module.erp.app_private_ip
}

output "bastion_id" {
  value = module.erp.bastion_id
}

output "db_private_ip" {
  value = module.erp.db_private_ip
}

output "bucket_name" {
  value = module.erp.bucket_name
}

output "s3_endpoint_url" {
  value = module.erp.s3_endpoint_url
}

output "storage_service_user_id" {
  value = module.erp.storage_service_user_id
}

output "parent_compartment_id" {
  value = module.iam.parent_compartment_id
}

output "environment_compartment_ids" {
  description = "Copia DEV y PROD a compartment_ocid de envs/dev y envs/prod."
  value       = module.iam.environment_compartment_ids
}

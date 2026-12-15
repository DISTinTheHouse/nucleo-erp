output "instance_id" {
  description = "Primera VM (compatibilidad con DEV, que tiene una sola)."
  value       = oci_core_instance.app[0].id
}

output "private_ip" {
  description = "IP privada de la primera VM."
  value       = oci_core_instance.app[0].private_ip
}

output "instance_ids" {
  value = oci_core_instance.app[*].id
}

output "private_ips" {
  value = oci_core_instance.app[*].private_ip
}

output "bastion_id" {
  value = try(oci_bastion_bastion.this[0].id, null)
}

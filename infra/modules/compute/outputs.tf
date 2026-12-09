output "instance_id" {
  value = oci_core_instance.app.id
}

output "private_ip" {
  value = oci_core_instance.app.private_ip
}

output "bastion_id" {
  value = try(oci_bastion_bastion.this[0].id, null)
}

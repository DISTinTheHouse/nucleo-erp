output "instance_id" {
  value = oci_core_instance.runner.id
}

output "private_ip" {
  value = oci_core_instance.runner.private_ip
}

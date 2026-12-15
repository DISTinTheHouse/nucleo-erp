output "lb_nsg_id" {
  value = oci_core_network_security_group.lb.id
}

output "app_nsg_id" {
  value = oci_core_network_security_group.app.id
}

output "db_nsg_id" {
  value = oci_core_network_security_group.db.id
}

output "ops_nsg_id" {
  value = try(oci_core_network_security_group.ops[0].id, null)
}

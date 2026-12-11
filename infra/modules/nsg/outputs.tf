output "lb_nsg_id" {
  value = oci_core_network_security_group.lb.id
}

output "app_nsg_id" {
  value = oci_core_network_security_group.app.id
}

output "db_nsg_id" {
  value = oci_core_network_security_group.db.id
}

output "vcn_id" {
  value = oci_core_vcn.this.id
}

output "public_subnet_id" {
  value = oci_core_subnet.public.id
}

output "app_subnet_id" {
  value = oci_core_subnet.app.id
}

output "app_subnet_cidr" {
  value = var.app_subnet_cidr
}

output "ops_subnet_id" {
  value = try(oci_core_subnet.ops[0].id, null)
}

output "db_subnet_id" {
  value = oci_core_subnet.db.id
}

output "oracle_services_cidr" {
  description = "Etiqueta de servicio (all-<región>-services-in-oracle-services-network) para reglas hacia el Service Gateway."
  value       = data.oci_core_services.all.services[0].cidr_block
}

output "db_system_id" {
  value = oci_psql_db_system.this.id
}

output "primary_endpoint_ip" {
  description = "IP privada del endpoint primario (host para DATABASE_URL)."
  value       = try(oci_psql_db_system.this.network_details[0].primary_db_endpoint_private_ip, null)
}

output "admin_username" {
  value = var.admin_username
}

output "shape" {
  description = "Shape sin el prefijo PostgreSQL."
  value       = trimprefix(oci_psql_db_system.this.shape, "PostgreSQL.")
}

output "load_balancer_id" {
  value = oci_load_balancer_load_balancer.this.id
}

output "public_ip" {
  description = "IP pública del LB: a ella apuntan los registros A/CNAME del dominio."
  value       = try([for ip in oci_load_balancer_load_balancer.this.ip_address_details : ip.ip_address if ip.is_public][0], null)
}

output "backend_set_names" {
  value = local.split ? keys(local.split_sets) : ["bs-app"]
}

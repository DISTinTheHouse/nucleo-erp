output "parent_compartment_id" {
  value = oci_identity_compartment.parent.id
}

output "environment_compartment_ids" {
  description = "Mapa ambiente → OCID del compartment (p. ej. { DEV = ocid1..., PROD = ocid1... })."
  value       = { for k, c in oci_identity_compartment.env : k => c.id }
}

output "admins_group_id" {
  value = oci_identity_group.admins.id
}

output "devs_group_id" {
  value = oci_identity_group.devs.id
}

output "budget_id" {
  value = oci_budget_budget.erp.id
}

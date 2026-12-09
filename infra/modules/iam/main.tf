# Compartments, grupos, política raíz y presupuesto: lo que el ERP necesita a
# nivel tenancy. Se aplica UNA vez (envs/global) contra la región home, porque
# IAM solo se escribe ahí. Los ambientes (envs/dev, envs/prod) leen sus
# compartments por OCID, nunca los crean.

resource "oci_identity_compartment" "parent" {
  compartment_id = var.tenancy_ocid
  name           = var.parent_compartment_name
  description    = "ERP Lazzar (Django/DRF + Next.js)"
  enable_delete  = var.compartments_enable_delete
  freeform_tags  = var.freeform_tags
}

resource "oci_identity_compartment" "env" {
  for_each = toset(var.environments)

  compartment_id = oci_identity_compartment.parent.id
  name           = each.value
  description    = "ERP Lazzar - ambiente ${each.value}"
  enable_delete  = var.compartments_enable_delete
  freeform_tags  = var.freeform_tags
}

resource "oci_identity_group" "admins" {
  compartment_id = var.tenancy_ocid
  name           = var.admins_group_name
  description    = "Administradores del ERP: control total sobre ${var.parent_compartment_name}"
  freeform_tags  = var.freeform_tags
}

resource "oci_identity_group" "devs" {
  compartment_id = var.tenancy_ocid
  name           = var.devs_group_name
  description    = "Desarrolladores del ERP: gestionan DEV, solo leen PROD"
  freeform_tags  = var.freeform_tags
}

locals {
  admins = "'${var.identity_domain_name}'/'${var.admins_group_name}'"
  devs   = "'${var.identity_domain_name}'/'${var.devs_group_name}'"
  parent = var.parent_compartment_name
}

# Política en la raíz, igual a la creada a mano. Los nombres de grupo van
# calificados con el dominio de identidad, como los escribe la consola nueva.
resource "oci_identity_policy" "erp_access" {
  compartment_id = var.tenancy_ocid
  name           = var.policy_name
  description    = "Acceso de ERP-Admins y ERP-Devs a ${local.parent}"
  freeform_tags  = var.freeform_tags

  statements = concat(
    ["Allow group ${local.admins} to manage all-resources in compartment ${local.parent}"],
    contains(var.environments, "DEV") ? ["Allow group ${local.devs} to manage all-resources in compartment ${local.parent}:DEV"] : [],
    contains(var.environments, "PROD") ? ["Allow group ${local.devs} to read all-resources in compartment ${local.parent}:PROD"] : [],
  )
}

resource "oci_budget_budget" "erp" {
  compartment_id = var.tenancy_ocid
  display_name   = var.budget_display_name
  description    = "Presupuesto mensual de ${local.parent}"
  amount         = var.budget_amount
  reset_period   = "MONTHLY"
  target_type    = "COMPARTMENT"
  targets        = [oci_identity_compartment.parent.id]
  freeform_tags  = var.freeform_tags
}

resource "oci_budget_alert_rule" "actual" {
  for_each = toset([for t in var.budget_actual_thresholds : tostring(t)])

  budget_id      = oci_budget_budget.erp.id
  display_name   = "real-${each.value}pct"
  type           = "ACTUAL"
  threshold      = tonumber(each.value)
  threshold_type = "PERCENTAGE"
  recipients     = var.budget_alert_recipients
  message        = "ERP Lazzar: el gasto real llegó al ${each.value}% del presupuesto mensual."
}

resource "oci_budget_alert_rule" "forecast" {
  for_each = toset([for t in var.budget_forecast_thresholds : tostring(t)])

  budget_id      = oci_budget_budget.erp.id
  display_name   = "pronostico-${each.value}pct"
  type           = "FORECAST"
  threshold      = tonumber(each.value)
  threshold_type = "PERCENTAGE"
  recipients     = var.budget_alert_recipients
  message        = "ERP Lazzar: el pronóstico del mes llega al ${each.value}% del presupuesto."
}

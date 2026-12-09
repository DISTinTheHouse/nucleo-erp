# Resource Manager llena tenancy_ocid y region solo; home_region hay que darla.

variable "tenancy_ocid" {
  type = string
}

variable "home_region" {
  description = "Región home de la tenancy (Perfil → Tenancy → Home region), p. ej. mx-monterrey-1."
  type        = string
}

variable "budget_amount" {
  type    = number
  default = 1600
}

variable "budget_alert_recipients" {
  type    = string
  default = ""
}

variable "policy_name" {
  description = "Nombre exacto de la política raíz ya creada en la consola."
  type        = string
  default     = "erp-access"
}

variable "budget_display_name" {
  type    = string
  default = "presupuesto-lazzar-erp"
}

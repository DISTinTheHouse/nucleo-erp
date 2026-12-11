variable "tenancy_ocid" {
  description = "OCID de la tenancy (raíz). Los compartments, grupos y la política raíz cuelgan de aquí."
  type        = string
}

variable "parent_compartment_name" {
  description = "Compartment padre del ERP."
  type        = string
  default     = "LAZZAR-ERP"
}

variable "environments" {
  description = "Compartments hijo, uno por ambiente (nombre exacto en la consola)."
  type        = list(string)
  default     = ["DEV", "PROD"]
}

variable "admins_group_name" {
  type    = string
  default = "ERP-Admins"
}

variable "devs_group_name" {
  type    = string
  default = "ERP-Devs"
}

variable "policy_name" {
  description = "Nombre de la política raíz. El nombre no se puede cambiar sin recrearla: al importar, pon el que ya tiene en la consola."
  type        = string
  default     = "erp-access"
}

variable "budget_display_name" {
  type    = string
  default = "presupuesto-lazzar-erp"
}

variable "identity_domain_name" {
  description = "Dominio de identidad donde viven los grupos. En las políticas se escribe 'Dominio'/'Grupo'."
  type        = string
  default     = "Default"
}

variable "budget_amount" {
  description = "Presupuesto mensual del compartment LAZZAR-ERP, en la moneda de la tenancy (MXN)."
  type        = number
  default     = 1600
}

variable "budget_alert_recipients" {
  description = "Correos que reciben las alertas del presupuesto (separados por coma, como los pide OCI)."
  type        = string
  default     = ""
}

variable "budget_actual_thresholds" {
  description = "Porcentajes del gasto REAL que disparan alerta."
  type        = list(number)
  default     = [50, 80]
}

variable "budget_forecast_thresholds" {
  description = "Porcentajes del gasto PRONOSTICADO que disparan alerta."
  type        = list(number)
  default     = [100]
}

variable "compartments_enable_delete" {
  description = "Si es false, `terraform destroy` deja los compartments en vez de borrarlos (borrar uno tarda y es irreversible en la práctica)."
  type        = bool
  default     = false
}

variable "freeform_tags" {
  type    = map(string)
  default = {}
}

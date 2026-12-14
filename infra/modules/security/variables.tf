variable "compartment_id" {
  type = string
}

variable "env" {
  type = string
}

variable "tenancy_ocid" {
  description = "Los dynamic groups viven en la raíz de la tenancy."
  type        = string
}

variable "identity_domain_name" {
  type    = string
  default = "Default"
}

variable "create_db_admin_secret" {
  description = "Crea el secreto pg-<env>-admin con contraseña generada por Vault. false = usar un secreto existente."
  type        = bool
  default     = true
}

variable "db_admin_password_length" {
  type    = number
  default = 24
}

variable "app_instance_ids" {
  description = "OCIDs de las VMs app (miembros del dynamic group)."
  type        = list(string)
}

variable "files_bucket_name" {
  type = string
}

variable "backups_bucket_name" {
  description = "null = sin bucket de respaldos."
  type        = string
  default     = null
}

variable "freeform_tags" {
  type    = map(string)
  default = {}
}

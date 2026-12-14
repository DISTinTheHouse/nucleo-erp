variable "compartment_id" {
  type = string
}

variable "env" {
  type = string
}

variable "tenancy_ocid" {
  type = string
}

variable "region" {
  description = "Región del bucket (p. ej. mx-monterrey-1); arma el endpoint S3 y el nombre del servicio objectstorage-<región>."
  type        = string
}

variable "bucket_name" {
  description = "Por defecto erp-<env>-files."
  type        = string
  default     = null
}

variable "noncurrent_version_retention_days" {
  description = "Días que se guardan las versiones viejas de un objeto antes de borrarlas. 0 = nunca se borran."
  type        = number
  default     = 90
}

variable "create_backups_bucket" {
  description = "Crea erp-<env>-backups para los pg_dump lógicos (PROD)."
  type        = bool
  default     = false
}

variable "backups_retention_days" {
  description = "Días que se guardan los respaldos lógicos, salvo los mensuales."
  type        = number
  default     = 35
}

variable "monthly_backups_prefix" {
  description = "Prefijo de los respaldos mensuales, que se guardan más tiempo."
  type        = string
  default     = "mensual/"
}

variable "monthly_backups_retention_days" {
  type    = number
  default = 365
}

variable "create_service_user" {
  description = "Crea usuario + grupo + política de servicio para que Django use la API S3 compatible. Las Customer Secret Keys se generan a mano (no quedan en el state)."
  type        = bool
  default     = true
}

variable "service_user_email" {
  description = "Correo del usuario de servicio (los dominios de identidad lo exigen)."
  type        = string
  default     = null
}

variable "identity_domain_name" {
  type    = string
  default = "Default"
}

variable "freeform_tags" {
  type    = map(string)
  default = {}
}

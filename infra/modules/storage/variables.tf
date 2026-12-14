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

variable "backups_immutable_days" {
  description = "Días que cada respaldo queda inmutable (regla de retención de Object Storage). 0 = sin regla. No puede pasar de backups_retention_days."
  type        = number
  default     = 0

  validation {
    condition     = var.backups_immutable_days >= 0 && floor(var.backups_immutable_days) == var.backups_immutable_days
    error_message = "backups_immutable_days debe ser un entero mayor o igual a 0."
  }
}

variable "backups_retention_lock_time" {
  description = "Fecha RFC 3339 en que la regla de inmutabilidad queda bloqueada para siempre: ni un administrador ni Oracle la pueden quitar, y el bucket solo se borra vacío. OCI espera 14 días antes de bloquear. null = sin bloqueo."
  type        = string
  default     = null

  validation {
    condition     = var.backups_retention_lock_time == null || can(formatdate("YYYY", var.backups_retention_lock_time))
    error_message = "Usa una fecha RFC 3339, p. ej. 2027-02-01T00:00:00Z."
  }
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

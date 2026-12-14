variable "compartment_id" {
  type = string
}

variable "env" {
  type = string
}

variable "subnet_id" {
  type = string
}

variable "nsg_ids" {
  type = list(string)
}

variable "db_version" {
  description = "Versión mayor de PostgreSQL. Supabase está en 17.6."
  type        = string
  default     = "17"
}

variable "shape" {
  description = "Shape del nodo, con el prefijo PostgreSQL. que devuelve `oci psql shape-summary list-shapes`. Sin prefijo el provider lo lee con él y el plan marca un cambio en cada corrida."
  type        = string
  default     = "PostgreSQL.VM.Standard.E5.Flex"
}

variable "ocpu_count" {
  description = "OCPU por nodo. Mínimo del shape E5: 1 OCPU / 16 GB (≈ USD 119 al mes por nodo, lista dic 2026)."
  type        = number
  default     = 1
}

variable "memory_gbs" {
  type    = number
  default = 16
}

variable "instance_count" {
  description = "Nodos. 1 = sin alta disponibilidad (RTO < 20 min). 2 = primario + réplica con failover automático (RTO < 2 min, RPO 0)."
  type        = number
  default     = 1
}

variable "storage_regionally_durable" {
  description = "false = almacenamiento por AD: en una región de 1 AD los nodos quedan en fault domains distintos. true = almacenamiento regional (nodos en ADs distintos, solo en regiones con varios AD)."
  type        = bool
  default     = false
}

variable "availability_domain_index" {
  description = "AD del almacenamiento cuando no es regional. Monterrey tiene uno solo (índice 0)."
  type        = number
  default     = 0
}

variable "pitr_restore_days" {
  description = "Días de point-in-time recovery. null = sin política explícita."
  type        = number
  default     = null
}

variable "backup_copy_regions" {
  description = "Regiones a las que se copia cada backup, p. ej. [\"mx-queretaro-1\"]. La tenancy debe estar suscrita a ellas. Vacío = sin copia."
  type        = list(string)
  default     = []
}

variable "backup_copy_retention_days" {
  description = "Días que se guardan las copias en la otra región."
  type        = number
  default     = 14
}

variable "backup_copy_compartment_id" {
  description = "Compartment de las copias. null = el mismo del DB system."
  type        = string
  default     = null
}

variable "admin_username" {
  type    = string
  default = "erpadmin"
}

variable "admin_password_secret_id" {
  description = "OCID de un secreto de OCI Vault con la contraseña del admin (recomendado: no queda en el state)."
  type        = string
  default     = null
}

variable "admin_password_secret_version" {
  type    = number
  default = 1
}

variable "admin_password" {
  description = "Alternativa a Vault: contraseña en texto. Queda en el state de Terraform; úsala solo en DEV."
  type        = string
  default     = null
  sensitive   = true
}

variable "enabled_extensions" {
  description = "Extensiones que requieren habilitarse por configuración (oci.admin_enabled_extensions). pg_trgm, pgcrypto y uuid-ossp vienen activas por defecto."
  type        = list(string)
  default     = ["pg_stat_statements"]
}

variable "extra_config_overrides" {
  description = "Otros parámetros de PostgreSQL (clave → valor) para la configuración personalizada."
  type        = map(string)
  default     = {}
}

variable "backup_start" {
  description = "Hora UTC del respaldo diario (09:00 UTC = 03:00 en CDMX)."
  type        = string
  default     = "09:00"
}

variable "backup_retention_days" {
  type    = number
  default = 7
}

variable "maintenance_window_start" {
  description = "Inicio de la ventana de mantenimiento, UTC: \"{día} {hora}\"."
  type        = string
  default     = "sun 09:00"
}

variable "freeform_tags" {
  type    = map(string)
  default = {}
}

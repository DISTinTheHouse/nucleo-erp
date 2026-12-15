variable "compartment_id" {
  type = string
}

variable "env" {
  type = string
}

variable "alert_emails" {
  description = "Correos que reciben las alarmas (cada uno confirma su suscripción)."
  type        = list(string)
  default     = []
}

variable "load_balancer_id" {
  type = string
}

variable "app_instance_ids" {
  description = "OCIDs de las VMs app: una alarma de CPU y una de memoria por VM."
  type        = list(string)
}

variable "log_retention_days" {
  description = "Retención de los logs del LB: 30 a 180, en múltiplos de 30."
  type        = number
  default     = 90

  validation {
    condition     = var.log_retention_days >= 30 && var.log_retention_days <= 180 && var.log_retention_days % 30 == 0
    error_message = "log_retention_days debe ser 30, 60, 90, 120, 150 o 180."
  }
}

variable "lb_5xx_threshold" {
  type    = number
  default = 20
}

variable "vm_cpu_threshold" {
  type    = number
  default = 85
}

variable "vm_memory_threshold" {
  type    = number
  default = 90
}

variable "pg_cpu_threshold" {
  type    = number
  default = 80
}

variable "pg_memory_threshold" {
  type    = number
  default = 90
}

variable "pg_storage_gb_threshold" {
  description = "La base mide hoy ≈ 83 MB; 20 GB avisa de un crecimiento anormal mucho antes de que cueste."
  type        = number
  default     = 20
}

variable "pg_connections_threshold" {
  description = "Ajustar después de medir el uso normal (2 VMs × workers de gunicorn + worker)."
  type        = number
  default     = 150
}

variable "pg_replication_lag_mb" {
  type    = number
  default = 64
}

variable "enable_destructive_events" {
  description = "Correo al borrar el DB system o un bucket, o al programar el borrado del Vault o de una llave."
  type        = bool
  default     = true
}

variable "enable_oracle_announcements" {
  description = "Suscribe el tópico de alertas a los avisos de Oracle (incidentes y mantenimientos)."
  type        = bool
  default     = true
}

variable "time_zone" {
  description = "Zona horaria de los avisos de Oracle (formato IANA)."
  type        = string
  default     = "America/Mexico_City"
}

variable "freeform_tags" {
  type    = map(string)
  default = {}
}

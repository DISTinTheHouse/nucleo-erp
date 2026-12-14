# Composición de un ambiente completo del ERP. envs/dev y envs/prod solo
# llaman este módulo con valores distintos: misma topología en ambos.

variable "env" {
  description = "dev | prod"
  type        = string
  validation {
    condition     = contains(["dev", "prod"], var.env)
    error_message = "env debe ser dev o prod."
  }
}

variable "tenancy_ocid" {
  type = string
}

variable "region" {
  type = string
}

variable "compartment_ocid" {
  description = "Compartment del ambiente (LAZZAR-ERP:DEV o LAZZAR-ERP:PROD); sale de envs/global."
  type        = string
}

variable "identity_domain_name" {
  type    = string
  default = "Default"
}

# ---------- red ----------
variable "vcn_cidr" {
  type = string
}

variable "public_subnet_cidr" {
  type = string
}

variable "app_subnet_cidr" {
  type = string
}

variable "db_subnet_cidr" {
  type = string
}

variable "ops_subnet_cidr" {
  description = "Subred ops (runner y endpoint del Bastion). null = sin ella (DEV)."
  type        = string
  default     = null
}

variable "lb_ingress_cidrs" {
  type    = list(string)
  default = ["0.0.0.0/0"]
}

variable "app_egress_tcp_ports" {
  type    = list(number)
  default = [80, 443, 587]
}

# ---------- cómputo ----------
variable "app_instance_count" {
  description = "VMs app detrás del LB. DEV 1; PROD 2."
  type        = number
  default     = 1
}

variable "app_fault_domains" {
  description = "Fault domain de cada VM, en orden. Vacío = lo elige OCI."
  type        = list(string)
  default     = []
}

variable "nginx_real_ip_from_lb" {
  description = "Nginx toma la IP del cliente de X-Forwarded-For solo si viene de la subred del LB (corrige la IP falsificable que ve Django)."
  type        = bool
  default     = false
}

variable "app_ocpus" {
  type    = number
  default = 2
}

variable "app_memory_gbs" {
  type    = number
  default = 12
}

variable "app_boot_volume_gbs" {
  type    = number
  default = 50
}

variable "app_image_id" {
  type    = string
  default = null
}

variable "ssh_public_keys" {
  type = string
}

variable "bastion_client_cidrs" {
  type    = list(string)
  default = []
}

variable "api_hostname" {
  type = string
}

variable "web_hostname" {
  type = string
}

# ---------- base de datos ----------
variable "enable_database" {
  description = "true = OCI Database with PostgreSQL (PROD). false = PostgreSQL 17 instalado en la VM (DEV)."
  type        = bool
  default     = true
}

variable "db_shape" {
  description = "Con el prefijo PostgreSQL., como lo devuelve `oci psql shape-summary list-shapes`."
  type        = string
  default     = "PostgreSQL.VM.Standard.E5.Flex"
}

variable "db_ocpu_count" {
  type    = number
  default = 1
}

variable "db_memory_gbs" {
  type    = number
  default = 16
}

variable "db_instance_count" {
  description = "1 = un nodo; 2 = alta disponibilidad con failover automático."
  type        = number
  default     = 1
}

variable "db_pitr_restore_days" {
  type    = number
  default = null
}

variable "db_admin_password_secret_id" {
  type    = string
  default = null
}

variable "db_admin_password" {
  type      = string
  default   = null
  sensitive = true
}

variable "db_backup_retention_days" {
  type    = number
  default = 7
}

# ---------- LB ----------
variable "lb_bandwidth_mbps" {
  type    = number
  default = 10
}

variable "lb_max_bandwidth_mbps" {
  type    = number
  default = null
}

variable "lb_certificate_ids" {
  type    = list(string)
  default = []
}

variable "lb_reserved_ip" {
  description = "IP pública reservada para el LB."
  type        = bool
  default     = false
}

variable "lb_delete_protection" {
  type    = bool
  default = false
}

variable "lb_split_backends" {
  description = "Un backend set por app con su health check, más bs-acme (VM 1) y ruteo por host."
  type        = bool
  default     = false
}

# ---------- almacenamiento ----------
variable "bucket_name" {
  type    = string
  default = null
}

variable "storage_service_user_email" {
  type    = string
  default = null
}

variable "create_storage_service_user" {
  type    = bool
  default = true
}

variable "noncurrent_version_retention_days" {
  type    = number
  default = 90
}

variable "create_backups_bucket" {
  description = "Bucket erp-<env>-backups para los pg_dump lógicos."
  type        = bool
  default     = false
}

variable "backups_immutable_days" {
  description = "Días que cada respaldo queda inmutable en erp-<env>-backups. 0 = sin regla."
  type        = number
  default     = 0
}

variable "backups_retention_lock_time" {
  description = "Fecha RFC 3339 en que la regla de inmutabilidad se bloquea para siempre. null = sin bloqueo."
  type        = string
  default     = null
}

# ---------- seguridad, monitoreo, WAF y runner (PROD) ----------
variable "enable_security" {
  description = "Vault + llave, contraseña del admin de la base generada por Vault, dynamic group y política de las VMs."
  type        = bool
  default     = false
}

variable "enable_observability" {
  description = "Tópico de alertas por correo, logs del LB y alarmas."
  type        = bool
  default     = false
}

variable "alert_emails" {
  type    = list(string)
  default = []
}

variable "enable_waf" {
  type    = bool
  default = false
}

variable "waf_mode" {
  type    = string
  default = "deteccion"
}

variable "waf_protection_capabilities" {
  type = list(object({
    key     = string
    version = number
  }))
  default = []
}

variable "enable_runner" {
  description = "VM de despliegue en la subred ops (requiere ops_subnet_cidr)."
  type        = bool
  default     = false
}

variable "runner_ocpus" {
  type    = number
  default = 1
}

variable "runner_memory_gbs" {
  type    = number
  default = 6
}

variable "runner_image_id" {
  type    = string
  default = null
}

variable "extra_tags" {
  type    = map(string)
  default = {}
}

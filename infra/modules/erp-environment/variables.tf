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

variable "lb_ingress_cidrs" {
  type    = list(string)
  default = ["0.0.0.0/0"]
}

variable "app_egress_tcp_ports" {
  type    = list(number)
  default = [80, 443, 587]
}

# ---------- cómputo ----------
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
  type    = string
  default = "VM.Standard.E5.Flex"
}

variable "db_ocpu_count" {
  type    = number
  default = 2
}

variable "db_memory_gbs" {
  type    = number
  default = 32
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

variable "lb_certificate_ids" {
  type    = list(string)
  default = []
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

variable "extra_tags" {
  type    = map(string)
  default = {}
}

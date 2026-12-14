# Resource Manager llena tenancy_ocid, region y compartment_ocid solo (el
# compartment que elijas al crear el stack: LAZZAR-ERP:<ambiente>).

variable "tenancy_ocid" {
  type = string
}

variable "region" {
  description = "Región del ambiente, p. ej. mx-monterrey-1."
  type        = string
}

variable "home_region" {
  description = "Región home de la tenancy, si es distinta de region."
  type        = string
  default     = null
}

variable "compartment_ocid" {
  description = "OCID del compartment del ambiente (salida environment_compartment_ids de envs/global)."
  type        = string
}

variable "ssh_public_keys" {
  description = "Llaves públicas SSH (una por línea) para el usuario ubuntu de la VM."
  type        = string
}

variable "bastion_client_cidrs" {
  description = "IPs públicas (/32) desde las que se abren sesiones del Bastion."
  type        = list(string)
}

variable "storage_service_user_email" {
  description = "Correo del usuario de servicio del bucket."
  type        = string
  default     = null
}

variable "db_admin_password_secret_id" {
  description = "OCID del secreto de Vault con la contraseña del admin de PostgreSQL."
  type        = string
  default     = null
}

variable "db_admin_password" {
  description = "Solo si no usas Vault. Queda en el state."
  type        = string
  default     = null
  sensitive   = true
}

variable "api_hostname" {
  description = "Host del API (Django). DEV: dev-api.portal-lazzar.com."
  type        = string
}

variable "web_hostname" {
  description = "Host del front (Next). DEV: dev.<dominio>."
  type        = string
}

variable "lb_certificate_ids" {
  description = "Certificados (OCI Certificates, llave RSA) para el listener 443. Vacío = solo HTTP."
  type        = list(string)
  default     = []
}

variable "create_storage_service_user" {
  description = "Crea usuario/grupo/política del bucket. Requiere admin de la tenancy (se crean en la raíz)."
  type        = bool
  default     = true
}

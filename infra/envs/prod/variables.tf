# Resource Manager llena tenancy_ocid, region y compartment_ocid solo (el
# compartment que elijas al crear el stack: LAZZAR-ERP:PROD).

variable "tenancy_ocid" {
  type = string
}

variable "region" {
  description = "Región del ambiente: mx-monterrey-1."
  type        = string
}

variable "home_region" {
  description = "Región home de la tenancy, si es distinta de region."
  type        = string
  default     = null
}

variable "compartment_ocid" {
  description = "OCID de LAZZAR-ERP:PROD."
  type        = string
}

variable "ssh_public_keys" {
  description = "Llaves públicas SSH (una por línea) del usuario ubuntu de las VMs y del runner."
  type        = string
}

variable "bastion_client_cidrs" {
  description = "IPs públicas (/32) desde las que se abren sesiones del Bastion."
  type        = list(string)
}

variable "app_image_id" {
  description = "OCID de la imagen Canonical Ubuntu 24.04 para A1 (aarch64). Fija para que las VMs sean idénticas y una imagen nueva no las recree."
  type        = string

  validation {
    condition     = startswith(var.app_image_id, "ocid1.image.")
    error_message = "app_image_id debe ser un OCID de imagen (ocid1.image...)."
  }
}

variable "api_hostname" {
  description = "Host del API (Django), p. ej. api.portal-lazzar.com. Pendiente de tu decisión."
  type        = string
}

variable "web_hostname" {
  description = "Host del front (Next), p. ej. erp.portal-lazzar.com. Pendiente de tu decisión."
  type        = string
}

variable "lb_certificate_ids" {
  description = "Certificados de OCI Certificates para el listener 443 (llave RSA). Vacío = solo HTTP hasta emitirlo."
  type        = list(string)
  default     = []
}

variable "db_admin_password_secret_id" {
  description = "OCID de un secreto de Vault existente con la contraseña del admin. null = la genera Vault (recomendado)."
  type        = string
  default     = null
}

variable "alert_emails" {
  description = "Correos que reciben las alarmas."
  type        = list(string)

  validation {
    condition     = length(var.alert_emails) > 0
    error_message = "Define al menos un correo para las alarmas."
  }
}

variable "waf_mode" {
  description = "deteccion (2 semanas, solo marca) o bloqueo."
  type        = string
  default     = "deteccion"
}

variable "waf_protection_capabilities" {
  description = "Reglas OWASP del WAF: [{ key, version }], de `oci waf protection-capability list`. Vacío = solo el límite de login."
  type = list(object({
    key     = string
    version = number
  }))
  default = []
}

variable "dr_region" {
  description = "Región de recuperación (mx-queretaro-1) para copias de backups y réplica de buckets. null = sin DR. Requiere suscribir la tenancy, que no se puede deshacer."
  type        = string
  default     = null
}

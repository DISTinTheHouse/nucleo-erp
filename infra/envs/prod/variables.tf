# Resource Manager llena tenancy_ocid, region y compartment_ocid solo (el
# compartment que elijas al crear el stack: LAZZAR-ERP:PROD).

variable "tenancy_ocid" {
  type = string
}

variable "region" {
  description = "Región del ambiente. PROD vive solo en mx-monterrey-1."
  type        = string

  validation {
    condition     = var.region == "mx-monterrey-1"
    error_message = "PROD vive solo en Monterrey (mx-monterrey-1): decisión definitiva del 14 dic 2026."
  }
}

variable "home_region" {
  description = "Región home de la tenancy. La única suscrita es Monterrey, así que es la misma: déjala vacía."
  type        = string
  default     = null

  validation {
    condition     = var.home_region == null || var.home_region == "" || var.home_region == "mx-monterrey-1"
    error_message = "La tenancy solo tiene Monterrey (mx-monterrey-1); no se usa otra región."
  }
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
  description = "IP pública fija de la oficina en /32 (la misma que DEV), p. ej. [\"203.0.113.10/32\"]. Solo IPs sueltas: ni rangos ni 0.0.0.0/0."
  type        = list(string)

  validation {
    condition     = length(var.bastion_client_cidrs) > 0 && alltrue([for c in var.bastion_client_cidrs : can(cidrnetmask(c)) && endswith(c, "/32")])
    error_message = "bastion_client_cidrs acepta solo IPs fijas en /32, p. ej. [\"203.0.113.10/32\"]. Nada de rangos ni 0.0.0.0/0: el Bastion es la única entrada a las VMs."
  }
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
  description = "OCID de un secreto de Vault existente con la contraseña del admin. Vacío = la genera Vault (recomendado)."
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

# Bloqueo permanente de la regla de inmutabilidad de erp-prod-backups. Va
# después del cutover, con las validaciones hechas y con autorización
# explícita: docs/bloqueo-respaldos-inmutables.md. Son dos llaves: si las dos
# fechas no coinciden, el plan falla (outputs.tf).
variable "backups_retention_lock_time" {
  description = "Bloqueo IRREVERSIBLE de erp-prod-backups: fecha RFC 3339 (p. ej. 2027-03-01T00:00:00Z), al menos 15 días adelante. Vacío = sin bloqueo. Solo con autorización escrita: docs/bloqueo-respaldos-inmutables.md."
  type        = string
  default     = null

  validation {
    condition     = var.backups_retention_lock_time == null || var.backups_retention_lock_time == "" || can(formatdate("YYYY", var.backups_retention_lock_time))
    error_message = "Usa una fecha RFC 3339, p. ej. 2027-03-01T00:00:00Z."
  }
}

variable "backups_retention_lock_confirm" {
  description = "Segunda llave del bloqueo: la misma fecha de backups_retention_lock_time, escrita otra vez. Si no coinciden, el plan falla. Vacío = sin bloqueo."
  type        = string
  default     = null
}

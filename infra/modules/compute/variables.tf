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

variable "availability_domain_index" {
  description = "Índice del AD (0 = primero). Las regiones de México tienen un solo AD."
  type        = number
  default     = 0
}

variable "shape" {
  type    = string
  default = "VM.Standard.A1.Flex"
}

variable "ocpus" {
  type    = number
  default = 2
}

variable "memory_gbs" {
  type    = number
  default = 12
}

variable "boot_volume_gbs" {
  type    = number
  default = 50
}

variable "image_operating_system" {
  description = "Ubuntu, como la VM de DEV creada a mano. El cloud-init asume Ubuntu (apt, iptables de la imagen de OCI)."
  type        = string
  default     = "Canonical Ubuntu"
}

variable "image_operating_system_version" {
  type    = string
  default = "24.04"
}

variable "image_id" {
  description = "OCID de imagen fijo. Si es null se usa la imagen más reciente del SO/versión para el shape. Fíjalo en PROD para que una imagen nueva no recree la VM."
  type        = string
  default     = null
}

variable "ssh_public_keys" {
  description = "Llaves públicas SSH autorizadas para el usuario ubuntu (una por línea)."
  type        = string
}

variable "app_port" {
  description = "Puerto de Nginx (destino del LB)."
  type        = number
  default     = 80
}

variable "api_hostname" {
  description = "Host público del API (Django), p. ej. dev-api.portal-lazzar.com. Nginx enruta por nombre de host."
  type        = string
}

variable "web_hostname" {
  description = "Host público del front (Next), p. ej. dev.<dominio>."
  type        = string
}

variable "install_local_postgres" {
  description = "Instala PostgreSQL 17 en la VM (DEV). En PROD la base es la gestionada y solo se instala el cliente."
  type        = bool
  default     = false
}

variable "gunicorn_workers" {
  description = "Workers de gunicorn. null = 2 × OCPU − 1."
  type        = number
  default     = null
}

variable "enable_bastion" {
  description = "Crea un OCI Bastion (gratuito) para SSH a la VM sin IP pública."
  type        = bool
  default     = true
}

variable "bastion_client_cidrs" {
  description = "IPs públicas desde las que se permite abrir sesiones del Bastion."
  type        = list(string)
  default     = []
}

variable "freeform_tags" {
  type    = map(string)
  default = {}
}

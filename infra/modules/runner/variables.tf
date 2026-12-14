variable "compartment_id" {
  type = string
}

variable "env" {
  type = string
}

variable "subnet_id" {
  description = "Subred ops."
  type        = string
}

variable "nsg_ids" {
  type = list(string)
}

variable "availability_domain_index" {
  type    = number
  default = 0
}

variable "fault_domain" {
  description = "FD distinto al de las VMs app."
  type        = string
  default     = "FAULT-DOMAIN-3"
}

variable "shape" {
  type    = string
  default = "VM.Standard.A1.Flex"
}

variable "ocpus" {
  description = "1 OCPU / 6 GB alcanza para compilar; si el build de Next se queda corto, 2 / 12."
  type        = number
  default     = 1
}

variable "memory_gbs" {
  type    = number
  default = 6
}

variable "boot_volume_gbs" {
  type    = number
  default = 50
}

variable "image_id" {
  description = "OCID de imagen fijo (recomendado). null = la Ubuntu 24.04 más reciente."
  type        = string
  default     = null
}

variable "ssh_public_keys" {
  type = string
}

variable "freeform_tags" {
  type    = map(string)
  default = {}
}

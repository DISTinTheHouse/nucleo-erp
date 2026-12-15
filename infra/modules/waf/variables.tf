variable "compartment_id" {
  type = string
}

variable "env" {
  type = string
}

variable "load_balancer_id" {
  type = string
}

variable "waf_mode" {
  description = "deteccion (las reglas OWASP solo marcan) o bloqueo (responden 403)."
  type        = string
  default     = "deteccion"

  validation {
    condition     = contains(["deteccion", "bloqueo"], var.waf_mode)
    error_message = "waf_mode debe ser deteccion o bloqueo."
  }
}

variable "protection_capabilities" {
  description = "Reglas de protección: [{ key = \"...\", version = 1 }]. Se listan con `oci waf protection-capability list`."
  type = list(object({
    key     = string
    version = number
  }))
  default = []
}

variable "auth_requests_per_minute" {
  description = "Límite de POST a /api/auth/ por minuto. Holgado: la oficina comparte una IP pública."
  type        = number
  default     = 120
}

variable "auth_block_seconds" {
  description = "Cuánto dura el bloqueo al pasar el límite."
  type        = number
  default     = 300
}

variable "freeform_tags" {
  type    = map(string)
  default = {}
}

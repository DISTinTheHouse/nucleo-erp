variable "compartment_id" {
  type = string
}

variable "env" {
  type = string
}

variable "subnet_id" {
  description = "Subred pública."
  type        = string
}

variable "nsg_ids" {
  type = list(string)
}

variable "backend_ips" {
  description = "IPs privadas de las VMs app."
  type        = list(string)
}

variable "backend_port" {
  type    = number
  default = 80
}

variable "health_check_path" {
  description = "/healthz/ de Django es liveness (no toca la BD). cloud-init deja Nginx respondiéndolo antes del primer despliegue."
  type        = string
  default     = "/healthz/"
}

variable "bandwidth_mbps" {
  description = "Ancho de banda del LB flexible (mín = máx). 10 Mbps entra en el nivel gratuito."
  type        = number
  default     = 10
}

variable "certificate_ids" {
  description = "OCIDs de certificados del servicio OCI Certificates para el listener 443. La llave debe ser RSA: el cipher suite por defecto del LB no acepta ECDSA (handshake failure). Vacío = solo HTTP (útil en DEV antes de tener dominio)."
  type        = list(string)
  default     = []
}

variable "idle_timeout_seconds" {
  description = "Tiempo de espera de una conexión inactiva. Reportes y fusiones de PDF pueden tardar."
  type        = number
  default     = 300
}

variable "freeform_tags" {
  type    = map(string)
  default = {}
}

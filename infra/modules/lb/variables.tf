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
  description = "Ancho de banda mínimo del LB flexible. 10 Mbps entra en el nivel gratuito (un LB por tenancy)."
  type        = number
  default     = 10
}

variable "max_bandwidth_mbps" {
  description = "Ancho de banda máximo. null = igual al mínimo (DEV). PROD: 100 para picos (reportes, PDFs)."
  type        = number
  default     = null
}

variable "create_reserved_ip" {
  description = "Crea una IP pública reservada para el LB (PROD). false + reserved_public_ip_id null = IP efímera, que cambia si se recrea el LB."
  type        = bool
  default     = false
}

variable "reserved_public_ip_id" {
  description = "OCID de una IP reservada que ya existe (p. ej. ip-lb-erp-dev, creada a mano). Tiene prioridad sobre create_reserved_ip."
  type        = string
  default     = null
}

variable "delete_protection" {
  description = "Impide borrar el LB por error (consola o API) mientras esté activo."
  type        = bool
  default     = false
}

variable "split_backends" {
  description = "true = un backend set por app (bs-api, bs-web) más bs-acme y ruteo por host (PROD). false = un solo bs-app (DEV)."
  type        = bool
  default     = false
}

variable "web_health_check_path" {
  description = "Health check de Next en modo dividido. Nginx lo pasa a /auth/login."
  type        = string
  default     = "/webz/"
}

variable "api_hostname" {
  description = "Host del API (Django); solo se usa en el ruteo del modo dividido."
  type        = string
  default     = null
}

variable "web_hostname" {
  description = "Host del front (Next); solo se usa en el ruteo del modo dividido."
  type        = string
  default     = null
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

variable "compartment_id" {
  type = string
}

variable "env" {
  type = string
}

variable "vcn_id" {
  type = string
}

variable "lb_ingress_cidrs" {
  description = "Quién puede llegar al Load Balancer por 80/443. Público por defecto; en DEV se puede cerrar a la IP de la oficina."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "app_port" {
  description = "Puerto donde Nginx escucha en la VM (destino del LB)."
  type        = number
  default     = 80
}

variable "app_ssh_source_cidr" {
  description = "Desde dónde se permite SSH a la VM. Debe ser la subred app: el OCI Bastion abre su endpoint privado dentro de ella. null = sin SSH."
  type        = string
  default     = null
}

variable "app_egress_tcp_ports" {
  description = "Puertos TCP de salida a internet (vía NAT) desde la VM: HTTPS para Facturama/OpenAI/Google, HTTP para repos de paquetes, SMTP de envío."
  type        = list(number)
  default     = [80, 443, 587]
}

variable "oracle_services_cidr" {
  description = "Etiqueta del Service Gateway (salida del módulo network)."
  type        = string
}

variable "ops_subnet_cidr" {
  description = "Subred ops (runner de despliegue y endpoint del Bastion). null = sin NSG ops, como DEV."
  type        = string
  default     = null
}

variable "ops_egress_tcp_ports" {
  description = "Salida a internet del runner por el NAT: GitHub, npm, pip y paquetes."
  type        = list(number)
  default     = [80, 443]
}

variable "db_port" {
  type    = number
  default = 5432
}

variable "freeform_tags" {
  type    = map(string)
  default = {}
}

variable "compartment_id" {
  type = string
}

variable "env" {
  description = "Sufijo del ambiente en los nombres (dev, prod)."
  type        = string
}

variable "vcn_cidr" {
  description = "CIDR de la VCN. DEV 10.0.0.0/16, PROD 10.1.0.0/16 (no se traslapan, por si algún día se hace peering)."
  type        = string
}

variable "public_subnet_cidr" {
  description = "Subred pública: solo el Load Balancer."
  type        = string
}

variable "app_subnet_cidr" {
  description = "Subred privada de aplicaciones (VM con Nginx + gunicorn + Next)."
  type        = string
}

variable "db_subnet_cidr" {
  description = "Subred privada de base de datos (OCI Database with PostgreSQL)."
  type        = string
}

variable "ops_subnet_cidr" {
  description = "Subred privada de operaciones (runner de despliegue y endpoint del Bastion). null = sin subred ops, como DEV."
  type        = string
  default     = null
}

variable "dns_label" {
  description = "Etiqueta DNS de la VCN (alfanumérica, máx. 15). Por defecto erp<env>."
  type        = string
  default     = null
}

variable "freeform_tags" {
  type    = map(string)
  default = {}
}

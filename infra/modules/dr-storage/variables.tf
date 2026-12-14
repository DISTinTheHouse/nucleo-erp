variable "compartment_id" {
  type = string
}

variable "tenancy_ocid" {
  type = string
}

variable "bucket_names" {
  description = "Llave lógica → nombre del bucket destino, p. ej. { files = \"erp-prod-files-dr\" }."
  type        = map(string)
}

variable "freeform_tags" {
  type    = map(string)
  default = {}
}

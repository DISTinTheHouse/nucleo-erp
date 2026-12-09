# PROD: misma topología que DEV en 10.1.0.0/16, con más capacidad y retención.

module "erp" {
  source = "../../modules/erp-environment"
  providers = {
    oci      = oci
    oci.home = oci.home
  }

  env              = "prod"
  tenancy_ocid     = var.tenancy_ocid
  region           = var.region
  compartment_ocid = var.compartment_ocid

  vcn_cidr           = "10.1.0.0/16"
  public_subnet_cidr = "10.1.1.0/24"
  app_subnet_cidr    = "10.1.2.0/24"
  db_subnet_cidr     = "10.1.3.0/24"

  app_ocpus       = 2
  app_memory_gbs  = 12
  ssh_public_keys = var.ssh_public_keys

  bastion_client_cidrs = var.bastion_client_cidrs
  api_hostname         = var.api_hostname
  web_hostname         = var.web_hostname

  enable_database             = true
  db_admin_password_secret_id = var.db_admin_password_secret_id
  db_admin_password           = var.db_admin_password
  db_backup_retention_days    = 14

  lb_certificate_ids = var.lb_certificate_ids

  bucket_name                       = "erp-prod-files"
  storage_service_user_email        = var.storage_service_user_email
  create_storage_service_user       = var.create_storage_service_user
  noncurrent_version_retention_days = 90
}

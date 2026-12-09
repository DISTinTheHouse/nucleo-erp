# DEV: reproduce lo creado a mano en la consola (vcn-erp-dev 10.0.0.0/16,
# subredes .1 pública, .2 app, .3 db; bucket erp-dev-files). Tamaños mínimos.
# Ver ../../docs/importar-dev.md para adoptar lo ya creado.

module "erp" {
  source = "../../modules/erp-environment"
  providers = {
    oci      = oci
    oci.home = oci.home
  }

  env              = "dev"
  tenancy_ocid     = var.tenancy_ocid
  region           = var.region
  compartment_ocid = var.compartment_ocid

  vcn_cidr           = "10.0.0.0/16"
  public_subnet_cidr = "10.0.1.0/24"
  app_subnet_cidr    = "10.0.2.0/24"
  db_subnet_cidr     = "10.0.3.0/24"

  app_ocpus       = 2
  app_memory_gbs  = 12
  ssh_public_keys = var.ssh_public_keys

  bastion_client_cidrs = var.bastion_client_cidrs
  api_hostname         = var.api_hostname
  web_hostname         = var.web_hostname

  # DEV usa PostgreSQL 17 instalado en la propia VM (decisión 2026-12-09);
  # la base gestionada (~USD 273/mes) es solo para PROD. La subred y la NSG
  # db quedan creadas por si DEV la necesita después.
  enable_database             = false
  db_admin_password_secret_id = var.db_admin_password_secret_id
  db_admin_password           = var.db_admin_password
  db_backup_retention_days    = 3

  lb_certificate_ids = var.lb_certificate_ids

  bucket_name                       = "erp-dev-files"
  storage_service_user_email        = var.storage_service_user_email
  create_storage_service_user       = var.create_storage_service_user
  noncurrent_version_retention_days = 30
}

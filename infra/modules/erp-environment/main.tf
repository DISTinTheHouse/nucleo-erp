locals {
  tags = merge({
    proyecto   = "erp-lazzar"
    ambiente   = var.env
    gestionado = "terraform"
  }, var.extra_tags)
}

module "network" {
  source = "../network"

  compartment_id     = var.compartment_ocid
  env                = var.env
  vcn_cidr           = var.vcn_cidr
  public_subnet_cidr = var.public_subnet_cidr
  app_subnet_cidr    = var.app_subnet_cidr
  db_subnet_cidr     = var.db_subnet_cidr
  freeform_tags      = local.tags
}

module "nsg" {
  source = "../nsg"

  compartment_id       = var.compartment_ocid
  env                  = var.env
  vcn_id               = module.network.vcn_id
  lb_ingress_cidrs     = var.lb_ingress_cidrs
  app_egress_tcp_ports = var.app_egress_tcp_ports
  app_ssh_source_cidr  = var.app_subnet_cidr # endpoint privado del Bastion
  oracle_services_cidr = module.network.oracle_services_cidr
  freeform_tags        = local.tags
}

module "compute" {
  source = "../compute"

  compartment_id       = var.compartment_ocid
  env                  = var.env
  subnet_id            = module.network.app_subnet_id
  nsg_ids              = [module.nsg.app_nsg_id]
  ocpus                = var.app_ocpus
  memory_gbs           = var.app_memory_gbs
  boot_volume_gbs      = var.app_boot_volume_gbs
  image_id             = var.app_image_id
  ssh_public_keys      = var.ssh_public_keys
  enable_bastion       = true
  bastion_client_cidrs = var.bastion_client_cidrs
  api_hostname         = var.api_hostname
  web_hostname         = var.web_hostname
  # Sin base gestionada, PostgreSQL 17 vive en la VM (DEV).
  install_local_postgres = !var.enable_database
  freeform_tags          = local.tags
}

module "lb" {
  source = "../lb"

  compartment_id  = var.compartment_ocid
  env             = var.env
  subnet_id       = module.network.public_subnet_id
  nsg_ids         = [module.nsg.lb_nsg_id]
  backend_ips     = [module.compute.private_ip]
  bandwidth_mbps  = var.lb_bandwidth_mbps
  certificate_ids = var.lb_certificate_ids
  freeform_tags   = local.tags
}

module "database" {
  source = "../database"
  count  = var.enable_database ? 1 : 0

  compartment_id           = var.compartment_ocid
  env                      = var.env
  subnet_id                = module.network.db_subnet_id
  nsg_ids                  = [module.nsg.db_nsg_id]
  shape                    = var.db_shape
  ocpu_count               = var.db_ocpu_count
  memory_gbs               = var.db_memory_gbs
  admin_password_secret_id = var.db_admin_password_secret_id
  admin_password           = var.db_admin_password
  backup_retention_days    = var.db_backup_retention_days
  freeform_tags            = local.tags
}

module "storage" {
  source = "../storage"
  providers = {
    oci      = oci
    oci.home = oci.home
  }

  compartment_id                    = var.compartment_ocid
  env                               = var.env
  tenancy_ocid                      = var.tenancy_ocid
  region                            = var.region
  bucket_name                       = var.bucket_name
  create_service_user               = var.create_storage_service_user
  service_user_email                = var.storage_service_user_email
  identity_domain_name              = var.identity_domain_name
  noncurrent_version_retention_days = var.noncurrent_version_retention_days
  freeform_tags                     = local.tags
}

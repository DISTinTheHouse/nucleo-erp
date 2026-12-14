locals {
  tags = merge({
    proyecto   = "erp-lazzar"
    ambiente   = var.env
    gestionado = "terraform"
  }, var.extra_tags)

  ops = var.ops_subnet_cidr != null

  # Contraseña del admin de la base: un secreto existente, o el que genera
  # Vault en el módulo security.
  create_db_admin_secret = var.enable_database && var.enable_security && var.db_admin_password_secret_id == null && var.db_admin_password == null
  db_admin_secret_id     = var.db_admin_password_secret_id != null ? var.db_admin_password_secret_id : try(module.security[0].db_admin_secret_id, null)
}

module "network" {
  source = "../network"

  compartment_id     = var.compartment_ocid
  env                = var.env
  vcn_cidr           = var.vcn_cidr
  public_subnet_cidr = var.public_subnet_cidr
  app_subnet_cidr    = var.app_subnet_cidr
  db_subnet_cidr     = var.db_subnet_cidr
  ops_subnet_cidr    = var.ops_subnet_cidr
  freeform_tags      = local.tags
}

module "nsg" {
  source = "../nsg"

  compartment_id       = var.compartment_ocid
  env                  = var.env
  vcn_id               = module.network.vcn_id
  lb_ingress_cidrs     = var.lb_ingress_cidrs
  app_egress_tcp_ports = var.app_egress_tcp_ports
  # SSH a las VMs app solo desde donde vive el endpoint del Bastion: la
  # subred app en DEV, la subred ops en PROD (Bastion y runner).
  app_ssh_source_cidr  = local.ops ? var.ops_subnet_cidr : var.app_subnet_cidr
  ops_subnet_cidr      = var.ops_subnet_cidr
  oracle_services_cidr = module.network.oracle_services_cidr
  freeform_tags        = local.tags
}

module "compute" {
  source = "../compute"

  compartment_id       = var.compartment_ocid
  env                  = var.env
  subnet_id            = module.network.app_subnet_id
  nsg_ids              = [module.nsg.app_nsg_id]
  instance_count       = var.app_instance_count
  fault_domains        = var.app_fault_domains
  ocpus                = var.app_ocpus
  memory_gbs           = var.app_memory_gbs
  boot_volume_gbs      = var.app_boot_volume_gbs
  image_id             = var.app_image_id
  ssh_public_keys      = var.ssh_public_keys
  enable_bastion       = true
  bastion_subnet_id    = module.network.ops_subnet_id
  bastion_client_cidrs = var.bastion_client_cidrs
  api_hostname         = var.api_hostname
  web_hostname         = var.web_hostname
  trusted_proxy_cidr   = var.nginx_real_ip_from_lb ? var.public_subnet_cidr : null
  # Sin base gestionada, PostgreSQL 17 vive en la VM (DEV).
  install_local_postgres = !var.enable_database
  freeform_tags          = local.tags
}

module "lb" {
  source = "../lb"

  compartment_id     = var.compartment_ocid
  env                = var.env
  subnet_id          = module.network.public_subnet_id
  nsg_ids            = [module.nsg.lb_nsg_id]
  backend_ips        = module.compute.private_ips
  bandwidth_mbps     = var.lb_bandwidth_mbps
  max_bandwidth_mbps = var.lb_max_bandwidth_mbps
  certificate_ids    = var.lb_certificate_ids
  create_reserved_ip = var.lb_reserved_ip
  delete_protection  = var.lb_delete_protection
  split_backends     = var.lb_split_backends
  api_hostname       = var.api_hostname
  web_hostname       = var.web_hostname
  freeform_tags      = local.tags
}

module "database" {
  source = "../database"
  count  = var.enable_database ? 1 : 0

  compartment_id             = var.compartment_ocid
  env                        = var.env
  subnet_id                  = module.network.db_subnet_id
  nsg_ids                    = [module.nsg.db_nsg_id]
  shape                      = var.db_shape
  ocpu_count                 = var.db_ocpu_count
  memory_gbs                 = var.db_memory_gbs
  instance_count             = var.db_instance_count
  admin_password_secret_id   = local.db_admin_secret_id
  admin_password             = var.db_admin_password
  backup_retention_days      = var.db_backup_retention_days
  pitr_restore_days          = var.db_pitr_restore_days
  backup_copy_regions        = var.db_backup_copy_regions
  backup_copy_retention_days = var.db_backup_copy_retention_days
  freeform_tags              = local.tags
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
  create_backups_bucket             = var.create_backups_bucket
  freeform_tags                     = local.tags
}

# ---------- Solo PROD (apagados por defecto) ----------

module "security" {
  source = "../security"
  count  = var.enable_security ? 1 : 0
  providers = {
    oci      = oci
    oci.home = oci.home
  }

  compartment_id         = var.compartment_ocid
  env                    = var.env
  tenancy_ocid           = var.tenancy_ocid
  identity_domain_name   = var.identity_domain_name
  create_db_admin_secret = local.create_db_admin_secret
  app_instance_ids       = module.compute.instance_ids
  files_bucket_name      = module.storage.bucket_name
  backups_bucket_name    = module.storage.backups_bucket_name
  freeform_tags          = local.tags
}

module "observability" {
  source = "../observability"
  count  = var.enable_observability ? 1 : 0

  compartment_id   = var.compartment_ocid
  env              = var.env
  alert_emails     = var.alert_emails
  load_balancer_id = module.lb.load_balancer_id
  app_instance_ids = module.compute.instance_ids
  freeform_tags    = local.tags
}

module "waf" {
  source = "../waf"
  count  = var.enable_waf ? 1 : 0

  compartment_id          = var.compartment_ocid
  env                     = var.env
  load_balancer_id        = module.lb.load_balancer_id
  waf_mode                = var.waf_mode
  protection_capabilities = var.waf_protection_capabilities
  freeform_tags           = local.tags
}

module "runner" {
  source = "../runner"
  count  = var.enable_runner ? 1 : 0

  compartment_id  = var.compartment_ocid
  env             = var.env
  subnet_id       = module.network.ops_subnet_id
  nsg_ids         = [module.nsg.ops_nsg_id]
  ocpus           = var.runner_ocpus
  memory_gbs      = var.runner_memory_gbs
  image_id        = var.runner_image_id
  ssh_public_keys = var.ssh_public_keys
  freeform_tags   = local.tags
}

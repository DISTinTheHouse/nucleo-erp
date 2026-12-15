# PROD: alta disponibilidad aprobada el 14 dic 2026 (2 VMs + PostgreSQL de
# 2 nodos). Misma topología que DEV en 10.1.0.0/16, más subred ops, Vault,
# WAF, alarmas y un runner de despliegue aislado.
#
# Solo Monterrey (decisión definitiva del 14 dic 2026): ningún recurso en
# otra región. Monterrey tiene un solo AD, así que la redundancia es por
# fault domain, y la recuperación usa backups, PITR y respaldos inmutables
# dentro de la misma región.
#
# Nada de esto se aplica sin revisar y aprobar el plan completo
# (docs/plan-prod-resource-manager.md).

locals {
  files_bucket   = "erp-prod-files"
  backups_bucket = "erp-prod-backups"

  # Resource Manager puede mandar un campo vacío del formulario como "" en
  # lugar de null: aquí los dos significan "sin valor".
  db_admin_password_secret_id = var.db_admin_password_secret_id == "" ? null : var.db_admin_password_secret_id
  lock_time                   = var.backups_retention_lock_time == "" ? null : var.backups_retention_lock_time
  lock_confirm                = var.backups_retention_lock_confirm == "" ? null : var.backups_retention_lock_confirm

  tags = {
    proyecto   = "erp-lazzar"
    ambiente   = "prod"
    gestionado = "terraform"
  }
}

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
  ops_subnet_cidr    = "10.1.4.0/24"

  # 2 VMs A1 de 2 OCPU / 12 GB, una por fault domain, misma imagen fija.
  app_instance_count    = 2
  app_fault_domains     = ["FAULT-DOMAIN-1", "FAULT-DOMAIN-2"]
  app_ocpus             = 2
  app_memory_gbs        = 12
  app_image_id          = var.app_image_id
  ssh_public_keys       = var.ssh_public_keys
  nginx_real_ip_from_lb = true

  bastion_client_cidrs = var.bastion_client_cidrs
  api_hostname         = var.api_hostname
  web_hostname         = var.web_hostname

  # PostgreSQL 17 gestionado: 2 nodos de 1 OCPU / 16 GB con failover
  # automático, almacenamiento por AD (nodos en fault domains distintos),
  # backups diarios y PITR de 35 días. La contraseña del admin la genera
  # Vault (módulo security) salvo que pases un secreto existente.
  enable_database             = true
  db_shape                    = "PostgreSQL.VM.Standard.E5.Flex"
  db_ocpu_count               = 1
  db_memory_gbs               = 16
  db_instance_count           = 2
  db_admin_password_secret_id = local.db_admin_password_secret_id
  db_backup_retention_days    = 35
  db_pitr_restore_days        = 35

  # LB 10–100 Mbps con IP reservada, protección contra borrado y un backend
  # set por app (bs-api, bs-web) más bs-acme para certbot en la VM 1.
  lb_bandwidth_mbps     = 10
  lb_max_bandwidth_mbps = 100
  lb_certificate_ids    = var.lb_certificate_ids
  lb_reserved_ip        = true
  lb_delete_protection  = true
  lb_split_backends     = true

  # Sin usuario de servicio ni llaves S3: las VMs usan su identidad
  # (instance principal) con la API nativa de Object Storage.
  bucket_name                       = local.files_bucket
  create_storage_service_user       = false
  noncurrent_version_retention_days = 90
  create_backups_bucket             = true

  # Respaldos inmutables 35 días (lo mismo que se guardan), sin bloqueo. El
  # bloqueo permanente es irreversible: va después del cutover y de validar
  # respaldos y restauraciones, solo con autorización explícita
  # (docs/bloqueo-respaldos-inmutables.md).
  backups_immutable_days      = 35
  backups_retention_lock_time = local.lock_time

  enable_security             = true
  enable_observability        = true
  alert_emails                = var.alert_emails
  enable_waf                  = true
  waf_mode                    = var.waf_mode
  waf_protection_capabilities = var.waf_protection_capabilities
  enable_runner               = true
  runner_image_id             = var.app_image_id
}

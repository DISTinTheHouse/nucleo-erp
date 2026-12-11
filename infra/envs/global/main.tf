# Recursos de nivel tenancy: compartments LAZZAR-ERP > DEV/PROD, grupos
# ERP-Admins/ERP-Devs, su política y el presupuesto. Se aplica una vez, por
# alguien con permisos de administrador de la tenancy, contra la región home.

terraform {
  required_version = ">= 1.5.0"
  required_providers {
    oci = {
      source  = "oracle/oci"
      version = ">= 6.0.0"
    }
  }
}

# En Resource Manager la autenticación es automática; en local usa
# ~/.oci/config (perfil DEFAULT) o las variables OCI_*.
provider "oci" {
  region = var.home_region
}

module "iam" {
  source = "../../modules/iam"

  tenancy_ocid            = var.tenancy_ocid
  budget_amount           = var.budget_amount
  budget_alert_recipients = var.budget_alert_recipients
  policy_name             = var.policy_name
  budget_display_name     = var.budget_display_name
  freeform_tags = {
    proyecto   = "erp-lazzar"
    gestionado = "terraform"
  }
}

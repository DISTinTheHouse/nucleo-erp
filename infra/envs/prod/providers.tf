terraform {
  required_version = ">= 1.5.0"
  required_providers {
    oci = {
      source  = "oracle/oci"
      version = ">= 6.0.0"
    }
  }
}

# Región del ambiente. En Resource Manager la autenticación es automática; en
# local usa ~/.oci/config (perfil DEFAULT) o las variables OCI_*.
provider "oci" {
  region = var.region
}

# Región home: IAM (usuario/grupo/políticas del bucket) solo se escribe ahí.
provider "oci" {
  alias  = "home"
  region = coalesce(var.home_region, var.region)
}

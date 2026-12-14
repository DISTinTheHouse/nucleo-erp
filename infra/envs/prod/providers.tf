terraform {
  # Misma versión que Resource Manager (1.5.x): un state escrito con una
  # versión más nueva no lo podría leer el stack.
  required_version = "~> 1.5.0"
  required_providers {
    oci = {
      source = "oracle/oci"
      # .terraform.lock.hcl fija 9.15.0 con los hashes de linux, macOS y
      # Windows (verificados contra los SHA256SUMS de HashiCorp).
      version = "~> 9.15"
    }
  }
}

# Región del ambiente. En Resource Manager la autenticación es automática; en
# local usa ~/.oci/config (perfil DEFAULT) o las variables OCI_*.
provider "oci" {
  region = var.region
}

# Región home: IAM (dynamic group y políticas) solo se escribe ahí.
provider "oci" {
  alias  = "home"
  region = coalesce(var.home_region, var.region)
}

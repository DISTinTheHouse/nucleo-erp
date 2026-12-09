terraform {
  required_version = ">= 1.5.0"
  required_providers {
    oci = {
      source  = "oracle/oci"
      version = ">= 6.0.0"
      # oci.home: región home de la tenancy (IAM). Se pasa al módulo storage.
      configuration_aliases = [oci.home]
    }
  }
}

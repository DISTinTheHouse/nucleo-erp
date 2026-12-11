terraform {
  required_version = ">= 1.5.0"
  required_providers {
    oci = {
      source  = "oracle/oci"
      version = ">= 6.0.0"
      # oci.home: región home de la tenancy, la única donde se escribe IAM.
      configuration_aliases = [oci.home]
    }
  }
}

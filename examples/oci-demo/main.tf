terraform {
  required_providers {
    oci = { source = "oracle/oci" }
  }
}

# Throwaway credentials: `terraform plan` for new resources makes no API calls.
provider "oci" {
  tenancy_ocid     = "ocid1.tenancy.oc1..aaaaaaaafaketenancy"
  user_ocid        = "ocid1.user.oc1..aaaaaaaafakeuser"
  fingerprint      = "11:22:33:44:55:66:77:88:99:aa:bb:cc:dd:ee:ff:00"
  private_key_path = "${path.module}/fake_key.pem"
  region           = "eu-frankfurt-1"
}

locals {
  compartment = "ocid1.compartment.oc1..aaaaaaaafakecompartment"
  ad          = "Uocm:EU-FRANKFURT-1-AD-1"
  image       = "ocid1.image.oc1.eu-frankfurt-1.aaaaaaaafakeimage"
}

resource "oci_core_vcn" "main" {
  compartment_id = local.compartment
  cidr_blocks    = ["10.0.0.0/16"]
}

resource "oci_core_subnet" "app" {
  compartment_id = local.compartment
  vcn_id         = oci_core_vcn.main.id
  cidr_block     = "10.0.1.0/24"
}

resource "oci_core_instance" "app" {
  compartment_id      = local.compartment
  availability_domain = local.ad
  shape               = "VM.Standard.E5.Flex"
  shape_config {
    ocpus         = 2
    memory_in_gbs = 16
  }
  source_details {
    source_type             = "image"
    source_id               = local.image
    boot_volume_size_in_gbs = 100
    boot_volume_vpus_per_gb = 20
  }
  create_vnic_details { subnet_id = oci_core_subnet.app.id }
}

resource "oci_core_instance" "arm" {
  compartment_id      = local.compartment
  availability_domain = local.ad
  shape               = "VM.Standard.A1.Flex"
  shape_config {
    ocpus         = 4
    memory_in_gbs = 24
  }
  source_details {
    source_type = "image"
    source_id   = local.image
  }
  create_vnic_details { subnet_id = oci_core_subnet.app.id }
}

resource "oci_core_volume" "data" {
  compartment_id      = local.compartment
  availability_domain = local.ad
  size_in_gbs         = 500
  vpus_per_gb         = 10
}

resource "oci_load_balancer_load_balancer" "public" {
  compartment_id = local.compartment
  display_name   = "public"
  shape          = "flexible"
  subnet_ids     = [oci_core_subnet.app.id]
  shape_details {
    minimum_bandwidth_in_mbps = 50
    maximum_bandwidth_in_mbps = 200
  }
}

resource "oci_database_autonomous_database" "orders" {
  compartment_id          = local.compartment
  db_name                 = "orders"
  compute_model           = "ECPU"
  compute_count           = 2
  data_storage_size_in_gb = 100
  db_workload             = "OLTP"
  admin_password          = var.admin_password
}

resource "oci_containerengine_cluster" "main" {
  compartment_id     = local.compartment
  kubernetes_version = "v1.31.1"
  name               = "main"
  vcn_id             = oci_core_vcn.main.id
  type               = "ENHANCED_CLUSTER"
}

resource "oci_containerengine_node_pool" "workers" {
  cluster_id         = oci_containerengine_cluster.main.id
  compartment_id     = local.compartment
  name               = "workers"
  node_shape         = "VM.Standard.E4.Flex"
  kubernetes_version = "v1.31.1"
  node_shape_config {
    ocpus         = 2
    memory_in_gbs = 16
  }
  node_source_details {
    source_type = "IMAGE"
    image_id    = local.image
  }
  node_config_details {
    size = 3
    placement_configs {
      availability_domain = local.ad
      subnet_id           = oci_core_subnet.app.id
    }
  }
}

resource "oci_objectstorage_bucket" "backups" {
  compartment_id = local.compartment
  name           = "backups"
  namespace      = "fakenamespace"
}

variable "admin_password" {
  type      = string
  sensitive = true
  default   = "Fake-Passw0rd-123"
}

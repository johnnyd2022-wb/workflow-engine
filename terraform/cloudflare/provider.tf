terraform {
  required_version = ">= 1.7.0, < 2.0.0" # 1.7 for for_each in import blocks

  required_providers {
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "5.27.0"
    }
  }
}

# CLOUDFLARE_API_TOKEN is supplied by ../tf.py from KeePassXC.
provider "cloudflare" {}

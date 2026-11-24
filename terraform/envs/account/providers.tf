locals {
  tags = {
    Project     = "account"
    Environment = "account"
    ManagedBy   = "terraform"
    Repository  = "remote-agent"
    Stack       = "envs/account"
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = local.tags
  }
}

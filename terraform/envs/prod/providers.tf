locals {
  # Applied to every taggable resource via default_tags, so this project's
  # resources are identifiable in a shared AWS account (console, Cost Explorer,
  # Resource Groups). Change values here, not on individual resources.
  tags = {
    Project     = var.name
    Environment = "prod"
    ManagedBy   = "terraform"
    Repository  = "remote-agent"
    Stack       = "envs/prod"
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = local.tags
  }
}

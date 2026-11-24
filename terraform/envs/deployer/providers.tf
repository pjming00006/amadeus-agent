locals {
  # Same Project as envs/prod: the deployer is part of this project.
  tags = {
    Project     = var.project
    Environment = "prod"
    ManagedBy   = "terraform"
    Repository  = "remote-agent"
    Stack       = "envs/deployer"
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = local.tags
  }
}

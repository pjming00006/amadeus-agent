# Same state bucket as envs/prod, separate key. bucket/region come from backend.hcl.
# Deploys can only touch envs/prod/ in it.
terraform {
  backend "s3" {
    key          = "envs/deployer/terraform.tfstate"
    encrypt      = true
    use_lockfile = true
  }
}

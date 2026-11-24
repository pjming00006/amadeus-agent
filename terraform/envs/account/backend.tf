# Same state bucket as envs/prod, separate key. bucket/region come from backend.hcl.
terraform {
  backend "s3" {
    key          = "envs/account/terraform.tfstate"
    encrypt      = true
    use_lockfile = true
  }
}

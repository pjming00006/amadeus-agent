# Partial configuration: bucket/region come from backend.hcl (gitignored),
# created from backend.hcl.example after running terraform/bootstrap.
terraform {
  backend "s3" {
    key          = "envs/prod/terraform.tfstate"
    encrypt      = true
    use_lockfile = true
  }
}

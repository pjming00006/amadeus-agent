variable "region" {
  type    = string
  default = "us-west-2"
}

variable "project" {
  description = "var.name of envs/prod (prefix of the resources it deploys)."
  type        = string
  default     = "remote-agent"
}

variable "github_repo" {
  description = "owner/repo that Telegram deploys check out."
  type        = string
}

variable "state_bucket" {
  description = "Terraform state bucket (same as in backend.hcl)."
  type        = string
}

variable "name" {
  description = "Name of the deployer's resources (CodeBuild project, role, SSM path /<name>/)."
  type        = string
}

variable "project" {
  description = "Name prefix of the prod stack's resources (var.name in envs/prod), e.g. remote-agent."
  type        = string
}

variable "github_repo" {
  description = "owner/repo the deploys come from."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_repo))
    error_message = "Use owner/repo."
  }
}

variable "state_bucket" {
  description = "Terraform state bucket (from terraform/bootstrap). The deployer can only touch envs/prod/ in it."
  type        = string
}

variable "bot_token_parameter" {
  description = "SSM parameter holding the Telegram bot token, used to report the result."
  type        = string
}

variable "log_retention_days" {
  type    = number
  default = 30
}

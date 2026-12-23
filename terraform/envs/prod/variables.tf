variable "region" {
  type    = string
  default = "us-west-2"
}

variable "name" {
  type    = string
  default = "remote-agent"
}

variable "agent_provider" {
  description = "Folder name under host/providers/ (claude, codex, ...)."
  type        = string
  default     = "claude"
}

locals {
  host_tool_names = keys(jsondecode(file("${path.module}/../../../host/lib/host-tools.json")))
}

variable "agent_settings" {
  description = "Host and provider settings. Values are strings except for host_tools, a list of bundle names."
  type        = any
  default     = {}

  validation {
    condition = can(keys(var.agent_settings)) && try(alltrue([
      for name in tolist(try(var.agent_settings.host_tools, [])) :
      contains(local.host_tool_names, name)
    ]), false)
    error_message = "agent_settings must be an object. host_tools must be a list of known bundles (${join(", ", local.host_tool_names)})."
  }
}

variable "instance_type" {
  type    = string
  default = "t4g.medium"
}

variable "idle_stop_minutes" {
  description = "Stop the instance after this many minutes without agent activity. 0 = always on."
  type        = number
  default     = 0
}

variable "task_idle_stop_minutes" {
  description = "Stop sooner, this many minutes after a scheduled task, when that task was the last activity. 0 = off."
  type        = number
  default     = 10
}

variable "data_snapshot_keep" {
  description = "Daily EBS snapshots of the data volume to keep (DLM, ~<$1/mo). 0 = off. Changing it is laptop-only."
  type        = number
  default     = 7
}

variable "telegram_user_ids" {
  description = "Telegram user IDs allowed to use the wake bot (not secret). Send the bot any message to learn yours."
  type        = list(string)
  default     = []
}

variable "wake_open_url" {
  description = "Link the wake bot sends when the host is up, e.g. your claude.ai/code?environment=... URL."
  type        = string
  default     = "https://claude.ai/code"
}

variable "timezone" {
  description = "Default IANA time zone before the owner sets a runtime preference."
  type        = string
  default     = "America/Los_Angeles"
}

variable "wake_bot_reserved_concurrency" {
  description = "Reserved concurrency of the wake bot Lambda (cap on copies running at once; its URL is public). null = no reservation, for an account whose Lambda concurrency limit is too low to reserve any (it must keep 100 unreserved; `aws lambda get-account-settings`)."
  type        = number
  default     = 10
}

variable "telegram_deploy" {
  description = "Enable Telegram /deploy. Apply envs/deployer first: it creates the CodeBuild project and the permissions boundary that every prod role then carries."
  type        = bool
  default     = false
}

variable "host_telegram_access" {
  description = "Allow the host instance role to use the Telegram bot. Set false before switching Telegram off on an AWS host. The Lambda and webhook keep their own permissions."
  type        = bool
  default     = true
}

variable "github_owner" {
  description = "GitHub account the agent may ask for new private repos in (ra-repo; README \"New GitHub repos\"). \"\" = the owner part of github_repo."
  type        = string
  default     = ""
}

variable "github_webhook_repos" {
  description = "owner/name of the repos whose GitHub webhook may ask the host to re-check open agent PRs for conflicts (README \"PRs that start to conflict\"; make github-webhook). null = github_repo only."
  type        = list(string)
  default     = null
}

variable "github_repo" {
  description = "owner/repo of this repository, for the review links /deploy sends."
  type        = string
  default     = ""
}

variable "alert_email" {
  description = "Email for this stack's AWS Budgets alerts (the GPU model box's budget). Same address as envs/account's alert_email, usually. Needed only when gpu_model_enabled."
  type        = string
  default     = ""
}

variable "gpu_model_enabled" {
  description = "Create the on-demand GPU model box (docs/setup/gpu-model.md). false = no GPU resources at all. Created stopped; turning it on is laptop-only (make apply)."
  type        = bool
  default     = false

  validation {
    condition     = !var.gpu_model_enabled || can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.alert_email))
    error_message = "gpu_model_enabled needs alert_email (the budget alert goes there)."
  }
}

variable "gpu_model_instance_type" {
  description = "GPU instance type. g6.xlarge = 1 x NVIDIA L4 24 GB ($0.805/h running)."
  type        = string
  default     = "g6.xlarge"
}

variable "gpu_model_availability_zone" {
  description = "Zone for the GPU box. null = the host's subnet; another zone adds a second public subnet there (when the type isn't offered in the host's zone)."
  type        = string
  default     = null
}

variable "gpu_model_ami_id" {
  description = "AMI for the GPU box. \"\" = latest Canonical Ubuntu 24.04 x86_64 at first apply."
  type        = string
  default     = ""
}

variable "gpu_model_disk_gb" {
  description = "GPU box disk (gp3, $0.08/GB-month while the box exists, also when stopped)."
  type        = number
  default     = 80
}

variable "gpu_model_disk_throughput" {
  description = "GPU box disk throughput, MB/s. 125 included; +$0.04/month per MB/s above."
  type        = number
  default     = 125
}

variable "gpu_model_port" {
  description = "Model server port on the GPU box; reachable only from the host's security group."
  type        = number
  default     = 8000
}

variable "gpu_model_budget_usd" {
  description = "Monthly AWS Budgets limit (USD) for the GPU box's instance hours; emails alert_email at 50% and 100%, and on a 100% forecast."
  type        = number
  default     = 60
}

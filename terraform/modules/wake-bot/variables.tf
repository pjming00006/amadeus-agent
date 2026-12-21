variable "name" {
  description = "Name prefix for the bot's resources. Its secrets live under /<name>/secrets/ in SSM."
  type        = string
}

variable "instance_id" {
  description = "EC2 instance the bot may start, stop and describe."
  type        = string
}

variable "gpu_instance_id" {
  description = "The GPU model box (modules/gpu-model) the bot may also start and stop. null = none (the box is off)."
  type        = string
  default     = null
}

variable "host_label" {
  description = "How the bot refers to the host in replies."
  type        = string
  default     = "agent host"
}

variable "telegram_user_ids" {
  description = "Telegram user IDs allowed to control the host. The bot tells an unknown user their ID."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for id in var.telegram_user_ids : can(regex("^[0-9]+$", id))])
    error_message = "Telegram user IDs are numbers, e.g. \"123456789\"."
  }
}

variable "open_url" {
  description = "Link the bot sends once the host is up (e.g. the claude.ai/code environment URL)."
  type        = string
  default     = "https://claude.ai/code"
}

variable "idle_stop_minutes" {
  description = "Shown in status replies; the host enforces it. 0 means the host never stops itself."
  type        = number
  default     = 0
}

variable "reserved_concurrency" {
  description = "Reserved concurrency for the bot's Lambda: the most copies that run at once (a flood on the public URL gets 429s beyond it). Lambda refuses a reservation that leaves the account under 100 unreserved, so on an account with a low limit set null (no reservation)."
  type        = number
  default     = 10
  nullable    = true

  validation {
    condition     = var.reserved_concurrency == null ? true : var.reserved_concurrency >= 3 && floor(var.reserved_concurrency) == var.reserved_concurrency
    error_message = "reserved_concurrency is a whole number, at least 3 (a /wake follow-up and a scheduled task can each wait minutes), or null."
  }
}

variable "log_retention_days" {
  description = "CloudWatch log retention for the function."
  type        = number
  default     = 14
}

variable "host_role_name" {
  description = "IAM role of the agent host; gets access to the chat queue and the bot token."
  type        = string
}

variable "host_parameter_prefix" {
  description = "The host's own SSM path (e.g. /remote-agent); the chat config is written under it."
  type        = string
}

variable "timezone" {
  description = "Default IANA time zone for user settings, e.g. America/Los_Angeles."
  type        = string
  default     = "UTC"
}

variable "max_tasks" {
  description = "Cap on scheduled tasks (pending + active), against runaway schedules."
  type        = number
  default     = 20
}

variable "activity_retention_days" {
  description = "How long the activity log keeps the Lambda's events (S3 lifecycle). The host keeps its half as long."
  type        = number
  default     = 400
}

variable "permissions_boundary" {
  description = "ARN of the IAM permissions boundary for the bot and scheduler roles. null = none."
  type        = string
  default     = null
}

variable "host_telegram_access" {
  description = "Whether the host instance role can access the Telegram queue, token and function."
  type        = bool
  default     = true
}

variable "github_owner" {
  description = "GitHub account new private repos are created in when the owner taps Create on the agent's ra-repo request (src/repo_create.py). Needs the Lambda-only admin token (make github-repo-admin-token). \"\" = off."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^([A-Za-z0-9][A-Za-z0-9-]{0,38})?$", var.github_owner))
    error_message = "A GitHub user name: letters, digits and -."
  }
}

variable "deploy" {
  description = "Telegram /deploy: the deployer's CodeBuild project and SSM path (envs/deployer), owner/repo for review links, and the SSM parameter holding a GitHub token (the host's PR token) used to look up main for the one-tap deploy buttons (\"\" = no buttons). null = off."
  type = object({
    project                = string
    parameter_prefix       = string
    github_repo            = string
    github_token_parameter = optional(string, "")
  })
  default = null
}

variable "agent_provider" {
  description = "The host's agent_provider: the /deploy overview says the agent restarts when its provider.sh changed (src/restarts.py). \"\" = unknown (it then says \"maybe\")."
  type        = string
  default     = ""
}

variable "accounts" {
  description = "The host's agent_settings.accounts (comma-separated account names, default first), so older task pins map to the same profile IDs as on the host. \"\" = one account, main."
  type        = string
  default     = ""
}

variable "github_webhook_repos" {
  description = "owner/name of the repos whose GitHub webhook (POST <url>/github, make github-webhook) may ask the host to re-check its open agent PRs for conflicts (src/github_webhook.py). Anything else is refused before the secret is read. [] = webhook refuses everything."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for r in var.github_webhook_repos : can(regex("^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$", r))])
    error_message = "Each entry is owner/name, e.g. \"octocat/hello-world\"."
  }
}

variable "dev_job_defaults" {
  type        = map(string)
  description = "Installed parallel job and post-job file hold defaults."
  default     = {}
}

variable "hosted_budget_defaults" {
  type        = map(number)
  description = "Installed hosted model USD budgets, keyed by setting name."
  default     = {}
}

variable "gpu_runtime_default" {
  type        = number
  description = "Installed GPU runtime limit in hours per rolling 24 hours."
  default     = 4
}

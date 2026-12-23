variable "name" {
  description = "Name prefix for every resource (also the SSM parameter path prefix)."
  type        = string
}

variable "tags" {
  description = "Project tags. Most resources get them from the provider's default_tags; this covers the few that don't (e.g. the instance root volume)."
  type        = map(string)
  default     = {}
}

variable "host_source_dir" {
  description = "Path to the repo's host/ directory; zipped and shipped to the instance."
  type        = string
}

variable "agent_provider" {
  description = "Which agent provider the host runs. Must match a folder in host/providers/."
  type        = string
  default     = "claude"
}

variable "agent_settings" {
  description = <<-EOT
    Free-form settings (all strings) passed to the host as JSON and read by provider.sh via `setting <key>`.
    Unknown keys are ignored. Provider-neutral: accounts (login account names, comma-separated, default first;
    default "main"), workdir (sessions' start dir under the agent home),
    chat_fallback (extra chat-only providers), chat_idle_notice_minutes (Telegram idle notice, default 30, 0 = off),
    chat_context_nudge_tokens (ignored: the size nudge follows the chat_compact_at_tokens user setting),
    dev_jobs_parallel (dev jobs at once, default 2), dev_jobs_min_free_mb (memory for a second job, default 1200),
    dev_jobs_auto_release_minutes (release a held PR lease after this many minutes, default 60, 0 = never). claude: spawn, capacity, name, permission_mode,
    chat_permission_mode, review_model. codex: codex_model, codex_review_model.
    The codex_chat_sandbox, deepseek_chat_sandbox and local_chat_sandbox keys are deprecated defaults
    for profiles without a sandbox override.
    Each key is described in envs/prod/terraform.tfvars.example.
  EOT
  type        = map(string)
  default     = {}
}

variable "host_tools" {
  description = "Optional command-line tool bundles to install on the host."
  type        = list(string)
  default     = []
}

variable "github_webhook_repos" {
  description = "GitHub owner/name pairs allowed for PR subscriptions, shared with the wake bot."
  type        = list(string)
  default     = []
}

variable "github_owner" {
  description = "GitHub account used for host repository allowlist checks."
  type        = string
}

variable "host_telegram_access" {
  description = "Whether the wake-bot policy grants the host instance role Telegram access."
  type        = bool
}

variable "instance_type" {
  description = "EC2 instance type. Graviton (t4g) is cheapest; t4g.medium = 2 vCPU / 4 GiB (2 chat sessions + a dev job + Chromium), t4g.small = 2 GiB."
  type        = string
  default     = "t4g.medium"
}

variable "root_volume_gb" {
  description = "Root (OS) volume size. Disposable: recreated with the instance."
  type        = number
  default     = 16
}

variable "data_volume_gb" {
  description = "Persistent data volume (agent home, logins, workspaces). Survives instance replacement."
  type        = number
  default     = 20
}

variable "vpc_cidr" {
  description = "CIDR for the dedicated VPC."
  type        = string
  default     = "10.42.0.0/16"
}

variable "idle_stop_minutes" {
  description = "The host powers itself off (instance stops) after this many minutes without agent activity. 0 disables."
  type        = number
  default     = 0

  validation {
    condition     = var.idle_stop_minutes == 0 || var.idle_stop_minutes >= 15
    error_message = "Use 0 (off) or at least 15 minutes."
  }
}

variable "task_idle_stop_minutes" {
  description = "Shorter idle stop when the last thing that happened was a scheduled task: the host powers off this many minutes after it (if the owner's last activity is idle_stop_minutes old too). 0 = off (idle_stop_minutes only). Ignored when idle_stop_minutes is 0."
  type        = number
  default     = 10

  validation {
    condition     = var.task_idle_stop_minutes == 0 || var.task_idle_stop_minutes >= 5
    error_message = "Use 0 (off) or at least 5 minutes (idle-check runs every 5 minutes)."
  }
}

variable "deploy_log_group" {
  description = "CloudWatch log group of the Telegram deployer's builds; the host may read it. null = no access."
  type        = string
  default     = null
}

variable "permissions_boundary" {
  description = "ARN of the IAM permissions boundary for the host role (set when Telegram deploys are on). null = none."
  type        = string
  default     = null
}

variable "data_snapshot_keep" {
  description = "Daily EBS snapshots of the data volume to keep (AWS Data Lifecycle Manager). 0 = no snapshots."
  type        = number
  default     = 7

  validation {
    condition     = var.data_snapshot_keep >= 0 && var.data_snapshot_keep <= 1000 && floor(var.data_snapshot_keep) == var.data_snapshot_keep
    error_message = "data_snapshot_keep must be a whole number from 0 to 1000."
  }
}

variable "data_snapshot_time_utc" {
  description = "Time of day (UTC, HH:MM) DLM starts the daily data volume snapshot. 10:00 UTC = 2-3 am Pacific."
  type        = string
  default     = "10:00"

  validation {
    condition     = can(regex("^([01][0-9]|2[0-3]):[0-5][0-9]$", var.data_snapshot_time_utc))
    error_message = "data_snapshot_time_utc must be HH:MM (UTC)."
  }
}

variable "extra_readable_parameters" {
  description = "SSM parameter names outside /<name>/ the host may read and decrypt (e.g. the wake bot's bot token). Every other parameter in the account is denied."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for p in var.extra_readable_parameters : can(regex("^/[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)+$", p))])
    error_message = "extra_readable_parameters must be full parameter names like /remote-agent-wake/secrets/telegram-bot-token (no wildcards)."
  }
}

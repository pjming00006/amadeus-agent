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

variable "agent_settings" {
  description = "Provider settings, passed through to the host as JSON."
  type        = map(string)
  default     = {}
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
  description = "IANA time zone for scheduled tasks (Telegram /at, /every and plain-language requests)."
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

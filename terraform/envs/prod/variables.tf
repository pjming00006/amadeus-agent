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
  default = "t4g.small"
}

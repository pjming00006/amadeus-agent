variable "region" {
  description = "AWS region for the state bucket."
  type        = string
  default     = "us-west-2"
}

variable "project" {
  description = "Name prefix for resources."
  type        = string
  default     = "remote-agent"
}

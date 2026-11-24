variable "region" {
  description = "Provider region (Budgets is global; this only picks the API endpoint)."
  type        = string
  default     = "us-west-2"
}

variable "alert_email" {
  description = "Email that receives budget alerts. Set in terraform.tfvars (gitignored)."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.alert_email))
    error_message = "alert_email must be an email address."
  }
}

variable "alert_thresholds_usd" {
  description = "Month-to-date actual spend (USD) at which to email. Max 5 per budget (AWS limit)."
  type        = list(number)
  default     = [25, 50]

  validation {
    condition     = length(var.alert_thresholds_usd) >= 1 && length(var.alert_thresholds_usd) <= 5
    error_message = "AWS Budgets allows 1-5 notifications per budget."
  }
}

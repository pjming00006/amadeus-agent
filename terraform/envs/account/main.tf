# Account-wide guardrails, not tied to any one project. Covers ALL spend in the
# AWS account (no cost filters), so other projects' costs count too.

resource "aws_budgets_budget" "account_monthly" {
  name         = "account-monthly"
  budget_type  = "COST"
  limit_amount = tostring(max(var.alert_thresholds_usd...))
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  # One email per threshold when month-to-date ACTUAL spend crosses it.
  dynamic "notification" {
    for_each = toset(var.alert_thresholds_usd)

    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value
      threshold_type             = "ABSOLUTE_VALUE"
      notification_type          = "ACTUAL"
      subscriber_email_addresses = [var.alert_email]
    }
  }
}

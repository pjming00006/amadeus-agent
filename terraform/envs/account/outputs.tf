output "budget_name" {
  value = aws_budgets_budget.account_monthly.name
}

output "alert_thresholds_usd" {
  value = var.alert_thresholds_usd
}

# Guard rail: a box left running costs about $580 a month. AWS Budgets can't filter by instance id, so this
# budget counts this instance type's hours in this region (UsageType "<region code>-BoxUsage:<type>"): in a
# shared account another team's instances of the same type count too, which only makes it alert sooner.
# The fixed disk cost ($6.40/month) is not in it.

locals {
  # Billing region codes (us-east-1 has none: "BoxUsage:<type>").
  usage_region_codes = {
    "us-east-1"    = ""
    "us-east-2"    = "USE2-"
    "us-west-1"    = "USW1-"
    "us-west-2"    = "USW2-"
    "eu-west-1"    = "EU-"
    "eu-central-1" = "EUC1-"
  }
  box_usage_type = "${lookup(local.usage_region_codes, data.aws_region.current.region, "")}BoxUsage:${var.instance_type}"
}

resource "aws_budgets_budget" "box" {
  name         = "${local.box_name}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  cost_filter {
    name   = "UsageType"
    values = [local.box_usage_type]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 50
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.budget_email]
  }
}

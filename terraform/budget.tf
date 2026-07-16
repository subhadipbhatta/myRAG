variable "budget_alert_email" {
  description = "Email to notify if actual or forecasted spend crosses the thresholds below. Set to \"\" to skip creating the budget."
  type        = string
  default     = ""
}

# Belt-and-suspenders for the <$5/month cap: alerts at 80% actual and 100%
# forecasted. This does not stop spending automatically - AWS Budgets can't
# shut resources off - it just gives you an early warning by email.
resource "aws_budgets_budget" "monthly_cap" {
  count = var.budget_alert_email != "" ? 1 : 0

  name         = "${var.project_name}-monthly-cap"
  budget_type  = "COST"
  limit_amount = "5"
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_alert_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.budget_alert_email]
  }
}

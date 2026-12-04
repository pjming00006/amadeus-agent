# Scheduled tasks: EventBridge Scheduler calls the Lambda at the scheduled time,
# which queues the task's prompt for the host (waking it if needed).
# The Lambda runs the task stored in the schedule, never what the invoking event says (src/tasks.py fired).
#
# Terraform owns the group, the role and the permissions. The schedules inside
# the group are runtime data the bot creates (like messages in the queue):
#   - the host's `agent-tasks` tool asks the Lambda to create one, always DISABLED;
#   - only a Confirm tap in Telegram (allowlisted user) enables it.
# So nothing on the host, including a prompt-injected agent, can activate a task,
# except a follow-up (`agent-tasks followup`): one-time, 15 min..7 days ahead, at most
# 5 waiting and 10 a day, only in the owner's private chat, created ENABLED with an FYI +
# Cancel. A prompt-injected agent can schedule such a later unattended run; its
# read-only rule is prompt policy only (ra-email/ra-drive approvals still gate sends/shares).

resource "aws_scheduler_schedule_group" "tasks" {
  name = "${var.name}-tasks"
}

data "aws_iam_policy_document" "assume_scheduler" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  name                 = "${var.name}-scheduler"
  assume_role_policy   = data.aws_iam_policy_document.assume_scheduler.json
  permissions_boundary = var.permissions_boundary
}

data "aws_iam_policy_document" "scheduler" {
  statement {
    sid       = "InvokeBot"
    actions   = ["lambda:InvokeFunction"]
    resources = [local.function_arn]
  }
}

resource "aws_iam_role_policy" "scheduler" {
  name   = "${var.name}-scheduler"
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.scheduler.json
}

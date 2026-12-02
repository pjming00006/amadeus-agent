data "aws_iam_policy_document" "assume_ec2" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "host" {
  name                 = "${var.name}-host"
  assume_role_policy   = data.aws_iam_policy_document.assume_ec2.json
  permissions_boundary = var.permissions_boundary
}

# Session Manager shell access + SSM Run Command (used by `make deploy`).
resource "aws_iam_role_policy_attachment" "ssm_core" {
  role       = aws_iam_role.host.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

data "aws_region" "current" {}
data "aws_caller_identity" "current" {}

locals {
  # The only SSM parameters the host may read (and decrypt): its own /<name>/* plus the few outside it
  # it needs (the wake bot's Telegram bot token). The account is shared with other teams.
  parameter_arn_prefix = "arn:aws:ssm:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:parameter"
  readable_parameter_arns = concat(
    ["${local.parameter_arn_prefix}/${var.name}/*"],
    [for p in var.extra_readable_parameters : "${local.parameter_arn_prefix}${p}"],
  )
}

data "aws_iam_policy_document" "host" {
  statement {
    sid       = "ReadHostArtifacts"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.artifacts.arn}/host/*"]
  }

  statement {
    sid       = "ReadOwnParameters"
    actions   = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath"]
    resources = ["${local.parameter_arn_prefix}/${var.name}/*"]
  }

  # AmazonSSMManagedInstanceCore allows ssm:GetParameter(s) on every parameter in the (shared) account.
  # This Deny caps that at our own: an explicit Deny beats any Allow, so Session Manager and Run Command
  # keep the managed policy they need, and a new parameter elsewhere (another team's, or a Lambda-only
  # one under /<name>-wake/) is unreadable without anyone having to list it.
  statement {
    sid           = "DenyOtherParameters"
    effect        = "Deny"
    actions       = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath", "ssm:GetParameterHistory"]
    not_resources = local.readable_parameter_arns
  }

  # Lets providers keep secrets as SecureString parameters under /<name>/secrets/. Only through SSM and
  # only for the parameters above (SSM puts the parameter's ARN in the encryption context).
  statement {
    sid       = "DecryptOwnSecureStrings"
    actions   = ["kms:Decrypt"]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.${data.aws_region.current.region}.amazonaws.com"]
    }

    condition {
      test     = "StringLike"
      variable = "kms:EncryptionContext:PARAMETER_ARN"
      values   = local.readable_parameter_arns
    }
  }

  # Telegram /deploy build logs, so the agent can debug a failed deploy (bin/deploy-logs).
  # Read-only: the host can't start, stop or change deploys.
  dynamic "statement" {
    for_each = var.deploy_log_group == null ? [] : [var.deploy_log_group]
    content {
      sid       = "ReadDeployLogs"
      actions   = ["logs:DescribeLogStreams", "logs:GetLogEvents", "logs:FilterLogEvents"]
      resources = ["arn:aws:logs:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:log-group:${statement.value}:*"]
    }
  }
}

resource "aws_iam_role_policy" "host" {
  name   = "${var.name}-host"
  role   = aws_iam_role.host.id
  policy = data.aws_iam_policy_document.host.json
}

resource "aws_iam_instance_profile" "host" {
  name = "${var.name}-host"
  role = aws_iam_role.host.name
}

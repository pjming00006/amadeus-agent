# The box's own role: SSM admin access (Session Manager, Run Command) and nothing else. Starting and stopping
# the box is not here and not on the host role (the agent user can use the host role): the wake bot Lambda
# holds that right (modules/wake-bot, gpu_instance_id).

data "aws_iam_policy_document" "assume_ec2" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "box" {
  name                 = local.box_name
  assume_role_policy   = data.aws_iam_policy_document.assume_ec2.json
  permissions_boundary = var.permissions_boundary
}

resource "aws_iam_role_policy_attachment" "ssm_core" {
  role       = aws_iam_role.box.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

locals {
  parameter_arn_prefix = "arn:aws:ssm:${data.aws_region.current.region}:${data.aws_caller_identity.current.account_id}:parameter"
}

# AmazonSSMManagedInstanceCore allows ssm:GetParameter(s) on every parameter in the (shared) account, and the
# box runs third-party code (vLLM, model files). Same cap as the host role: only its own /<name>/gpu-model/*.
# No kms:Decrypt, so no SecureString either until a change adds exactly the one it needs.
data "aws_iam_policy_document" "box" {
  statement {
    sid           = "DenyOtherParameters"
    effect        = "Deny"
    actions       = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParametersByPath", "ssm:GetParameterHistory"]
    not_resources = ["${local.parameter_arn_prefix}/${var.name}/gpu-model/*"]
  }
}

resource "aws_iam_role_policy" "box" {
  name   = local.box_name
  role   = aws_iam_role.box.id
  policy = data.aws_iam_policy_document.box.json
}

resource "aws_iam_instance_profile" "box" {
  name = local.box_name
  role = aws_iam_role.box.name
}

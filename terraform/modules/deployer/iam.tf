# What a Telegram deploy may do: apply the prod stack, nothing wider.
#
# - Everyday changes (host code, Lambda code, SSM config, queues, schedules,
#   role policies within the boundary) work.
# - Laptop-only, denied here: new IAM roles, trust policy changes, removing or
#   editing the boundary, touching this deployer, new instances, VPCs, subnets,
#   security groups or volumes, terminating instances, deleting volumes, opening
#   inbound ports, IMDS changes, and any EC2 change to resources not tagged
#   Project=<project>. The data volume's snapshot policy (DLM) is read-only here.
# - The boundary (boundary.tf) lets only the wake bot start builds, with no
#   overrides beyond SHA/NOW/CHAT_ID.
# - deploy.sh also refuses any plan that destroys or replaces a resource.

locals {
  p           = var.project
  arn_ssm     = "arn:aws:ssm:${local.region}:${local.account}:parameter"
  arn_iam     = "arn:aws:iam::${local.account}"
  boundary    = "${local.arn_iam}:policy/${var.project}-boundary"
  own_role    = "${local.arn_iam}:role/${var.name}"
  bot_token   = "${local.arn_ssm}${var.bot_token_parameter}"
  state_arn   = "arn:aws:s3:::${var.state_bucket}"
  state_paths = ["envs/prod/*"]
  # The owner's activity log (modules/wake-bot/activity.tf: "<project>-wake-activity-<account>").
  activity_arn = "arn:aws:s3:::${var.project}-wake-activity-${local.account}"
}

data "aws_iam_policy_document" "assume_codebuild" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["codebuild.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account]
    }
  }
}

resource "aws_iam_role" "deploy" {
  name               = var.name
  assume_role_policy = data.aws_iam_policy_document.assume_codebuild.json
}

data "aws_iam_policy_document" "deploy" {
  # --- The build itself ---------------------------------------------------------
  statement {
    sid       = "BuildLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.deploy.arn}:*"]
  }

  statement {
    sid       = "ReadDeployerParameters"
    actions   = ["ssm:GetParameter"]
    resources = ["${local.arn_ssm}/${var.name}/*", local.bot_token]
  }

  statement {
    sid       = "RecordLastDeploy"
    actions   = ["ssm:PutParameter"]
    resources = ["${local.arn_ssm}/${var.name}/last-sha"]
  }

  statement {
    sid       = "DecryptSecureStrings"
    actions   = ["kms:Decrypt"]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.${local.region}.amazonaws.com"]
    }
  }

  # --- Terraform state: envs/prod only -----------------------------------------
  statement {
    sid       = "ListProdState"
    actions   = ["s3:ListBucket"]
    resources = [local.state_arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = local.state_paths
    }
  }

  statement {
    sid       = "ProdState"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
    resources = [for p in local.state_paths : "${local.state_arn}/${p}"]
  }

  # --- Prod stack resources -----------------------------------------------------
  # Read anything; change only what in-place updates of the prod stack need
  # (tags, egress rules, routes, VPC/subnet attributes, volume size, power).
  # New network resources, instances and volumes are laptop-only. Shared
  # account: DenyEc2OutsideProject below limits every change to Project-tagged
  # resources.
  statement {
    sid = "Ec2InRegion"
    actions = [
      "ec2:Describe*", "ec2:Get*",
      "ec2:CreateTags", "ec2:DeleteTags",
      "ec2:StartInstances", "ec2:StopInstances",
      "ec2:ModifyVolume",
      "ec2:AuthorizeSecurityGroupEgress", "ec2:RevokeSecurityGroupEgress", "ec2:RevokeSecurityGroupIngress",
      "ec2:UpdateSecurityGroupRuleDescriptionsEgress",
      "ec2:CreateRoute", "ec2:ReplaceRoute", "ec2:DeleteRoute",
      "ec2:ModifyVpcAttribute", "ec2:ModifySubnetAttribute",
    ]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "aws:RequestedRegion"
      values   = [local.region]
    }
  }

  statement {
    sid       = "StartEncryptedVolumes"
    actions   = ["kms:CreateGrant"]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ec2.${local.region}.amazonaws.com"]
    }

    condition {
      test     = "Bool"
      variable = "kms:GrantIsForAWSResource"
      values   = ["true"]
    }
  }

  statement {
    sid     = "ArtifactsBucket"
    actions = ["s3:*"]
    resources = [
      "arn:aws:s3:::${local.p}-artifacts-*",
      "arn:aws:s3:::${local.p}-artifacts-*/*",
    ]
  }

  # The activity log's bucket (modules/wake-bot/activity.tf): the settings Terraform manages, never its events
  # (only the bot and RecordDeployResult below add them; nobody deletes them, the lifecycle expires them) and
  # no bucket policy (which could let the host write).
  statement {
    sid = "ActivityBucket"
    actions = [
      "s3:CreateBucket", "s3:Get*", "s3:ListBucket", "s3:PutBucketTagging", "s3:PutBucketPublicAccessBlock",
      "s3:PutBucketOwnershipControls", "s3:PutEncryptionConfiguration", "s3:PutLifecycleConfiguration",
    ]
    resources = [local.activity_arn]
  }

  statement {
    sid       = "RecordDeployResult"
    actions   = ["s3:PutObject"]
    resources = ["${local.activity_arn}/events/*"]
  }

  statement {
    sid = "ProjectParameters"
    actions = [
      "ssm:GetParameter", "ssm:GetParameters", "ssm:PutParameter", "ssm:DeleteParameter",
      "ssm:AddTagsToResource", "ssm:RemoveTagsFromResource", "ssm:ListTagsForResource",
    ]
    resources = ["${local.arn_ssm}/${local.p}/*"]
  }

  statement {
    sid = "SettingsCountDocument"
    actions = [
      "ssm:CreateDocument", "ssm:UpdateDocument", "ssm:UpdateDocumentDefaultVersion", "ssm:DeleteDocument",
      "ssm:GetDocument", "ssm:DescribeDocument", "ssm:ListDocumentVersions",
      "ssm:DescribeDocumentPermission", "ssm:ModifyDocumentPermission",
      "ssm:AddTagsToResource", "ssm:RemoveTagsFromResource", "ssm:ListTagsForResource",
    ]
    resources = ["arn:aws:ssm:${local.region}:${local.account}:document/${local.p}-wake-settings-count"]
  }

  statement {
    sid       = "PublicAmiParameter"
    actions   = ["ssm:GetParameter", "ssm:GetParameters"]
    resources = ["arn:aws:ssm:${local.region}::parameter/aws/service/*"]
  }

  statement {
    sid       = "DescribeParameters"
    actions   = ["ssm:DescribeParameters", "ssm:DescribeInstanceInformation"]
    resources = ["*"]
  }

  statement {
    sid     = "UpdateTheHost"
    actions = ["ssm:SendCommand"]
    resources = [
      "arn:aws:ssm:${local.region}::document/AWS-RunShellScript",
      "arn:aws:ec2:${local.region}:${local.account}:instance/*",
    ]
  }

  statement {
    sid       = "ReadCommandResults"
    actions   = ["ssm:GetCommandInvocation", "ssm:ListCommandInvocations", "ssm:ListCommands"]
    resources = ["*"]
  }

  statement {
    sid       = "ProjectLambda"
    actions   = ["lambda:*"]
    resources = ["arn:aws:lambda:${local.region}:${local.account}:function:${local.p}-*"]
  }

  statement {
    sid       = "ProjectQueues"
    actions   = ["sqs:*"]
    resources = ["arn:aws:sqs:${local.region}:${local.account}:${local.p}-*"]
  }

  statement {
    sid     = "ProjectSchedules"
    actions = ["scheduler:*"]
    resources = [
      "arn:aws:scheduler:${local.region}:${local.account}:schedule-group/${local.p}-*",
      "arn:aws:scheduler:${local.region}:${local.account}:schedule/${local.p}-*/*",
    ]
  }

  statement {
    sid     = "ProjectLogs"
    actions = ["logs:*"]
    resources = [
      "arn:aws:logs:${local.region}:${local.account}:log-group:/aws/lambda/${local.p}-*",
      "arn:aws:logs:${local.region}:${local.account}:log-group:/aws/lambda/${local.p}-*:*",
    ]
  }

  statement {
    sid       = "DescribeLogGroups"
    actions   = ["logs:DescribeLogGroups"]
    resources = ["*"]
  }

  statement {
    sid       = "ProjectResourceGroup"
    actions   = ["resource-groups:*"]
    resources = ["arn:aws:resource-groups:${local.region}:${local.account}:group/${local.p}"]
  }

  # The data volume's daily snapshot policy (modules/agent-host/snapshots.tf): read only, so a
  # deploy can refresh it. Creating or changing it (which passes the DLM role) is laptop-only.
  statement {
    sid       = "ReadSnapshotPolicies"
    actions   = ["dlm:GetLifecyclePolicy", "dlm:GetLifecyclePolicies", "dlm:ListTagsForResource"]
    resources = ["*"]
  }

  # The GPU model box's budget (modules/gpu-model/budget.tf): read only, so a deploy can refresh it.
  # Creating or changing it is laptop-only, like the box itself.
  statement {
    sid       = "ReadProjectBudgets"
    actions   = ["budgets:ViewBudget", "budgets:ListTagsForResource"]
    resources = ["arn:aws:budgets::${local.account}:budget/${local.p}-*"]
  }

  # --- IAM: read, and edit policies only on roles that carry the boundary ------
  statement {
    sid = "ReadProjectIam"
    actions = [
      "iam:GetRole", "iam:GetRolePolicy", "iam:ListRolePolicies", "iam:ListAttachedRolePolicies",
      "iam:ListInstanceProfilesForRole", "iam:ListRoleTags", "iam:GetInstanceProfile",
      "iam:GetPolicy", "iam:GetPolicyVersion",
    ]
    resources = [
      "${local.arn_iam}:role/${local.p}-*",
      "${local.arn_iam}:instance-profile/${local.p}-*",
      "arn:aws:iam::aws:policy/*",
      local.boundary,
    ]
  }

  statement {
    sid = "EditBoundedRolePolicies"
    actions = [
      "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:AttachRolePolicy", "iam:DetachRolePolicy",
    ]
    resources = ["${local.arn_iam}:role/${local.p}-*"]

    condition {
      test     = "StringEquals"
      variable = "iam:PermissionsBoundary"
      values   = [local.boundary]
    }
  }

  statement {
    sid       = "TagProjectRoles"
    actions   = ["iam:TagRole", "iam:UntagRole", "iam:TagInstanceProfile", "iam:UntagInstanceProfile"]
    resources = ["${local.arn_iam}:role/${local.p}-*", "${local.arn_iam}:instance-profile/${local.p}-*"]
  }

  statement {
    sid       = "PassProjectRoles"
    actions   = ["iam:PassRole"]
    resources = ["${local.arn_iam}:role/${local.p}-*"]

    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["lambda.amazonaws.com", "ec2.amazonaws.com", "scheduler.amazonaws.com"]
    }
  }

  # --- Laptop-only -------------------------------------------------------------
  statement {
    sid    = "DenyLaptopOnlyIam"
    effect = "Deny"
    actions = [
      "iam:CreateRole", "iam:DeleteRole", "iam:UpdateAssumeRolePolicy",
      "iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary",
      "iam:CreateUser", "iam:CreateAccessKey", "iam:CreateLoginProfile",
      "iam:CreatePolicy", "iam:CreatePolicyVersion", "iam:SetDefaultPolicyVersion", "iam:DeletePolicy",
      "iam:AddRoleToInstanceProfile", "iam:RemoveRoleFromInstanceProfile",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "DenyTouchingTheDeployer"
    effect    = "Deny"
    actions   = ["iam:*", "codebuild:*"]
    resources = [local.own_role, local.boundary, aws_codebuild_project.deploy.arn]
  }

  statement {
    sid    = "DenyLaptopOnlyEc2"
    effect = "Deny"
    actions = [
      "ec2:RunInstances", "ec2:TerminateInstances", "ec2:DeleteVolume",
      "ec2:AuthorizeSecurityGroupIngress", "ec2:ModifyInstanceMetadataOptions",
      "ec2:ModifyInstanceAttribute", "ec2:CreateVpcPeeringConnection",
    ]
    resources = ["*"]
  }

  # EC2 changes to existing resources must target this project's resources.
  # (Tagging at create time carries ec2:CreateAction and is allowed.)
  statement {
    sid    = "DenyEc2OutsideProject"
    effect = "Deny"
    actions = [
      "ec2:StartInstances", "ec2:StopInstances", "ec2:RebootInstances",
      "ec2:AttachVolume", "ec2:DetachVolume", "ec2:ModifyVolume",
      "ec2:Delete*", "ec2:Revoke*", "ec2:Modify*", "ec2:Replace*", "ec2:Disassociate*",
      "ec2:CreateTags", "ec2:DeleteTags",
      "ec2:AuthorizeSecurityGroupEgress", "ec2:UpdateSecurityGroupRuleDescriptionsEgress", "ec2:CreateRoute",
      # Can expose other teams' secrets (Windows passwords, boot logs, screens).
      "ec2:GetPasswordData", "ec2:GetConsoleOutput", "ec2:GetConsoleScreenshot",
    ]
    resources = ["*"]

    condition {
      test     = "StringNotEquals"
      variable = "aws:ResourceTag/Project"
      values   = [local.p]
    }

    condition {
      test     = "Null"
      variable = "ec2:CreateAction"
      values   = ["true"]
    }
  }

  statement {
    sid       = "DenyUpdatingOtherInstances"
    effect    = "Deny"
    actions   = ["ssm:SendCommand"]
    resources = ["arn:aws:ec2:${local.region}:${local.account}:instance/*"]

    condition {
      test     = "StringNotEquals"
      variable = "aws:ResourceTag/Project"
      values   = [local.p]
    }
  }
}

resource "aws_iam_role_policy" "deploy" {
  name   = var.name
  role   = aws_iam_role.deploy.id
  policy = data.aws_iam_policy_document.deploy.json
}

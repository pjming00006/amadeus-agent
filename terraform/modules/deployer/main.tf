# Telegram /deploy: the wake bot starts this CodeBuild project with a commit SHA.
# The build checks out exactly that commit of the prod stack, plans, refuses
# anything that destroys or replaces resources, applies, updates the host and
# reports back in Telegram.
#
# This module is applied from the laptop only (envs/deployer). The build steps
# are embedded here (gzip+base64: CodeBuild caps an inline buildspec at 25600 characters).
# The build never reads these scripts from the commit being deployed, so a commit can't change how it is deployed,
# what the deployer may do, or which commits count as merged on GitHub.

data "aws_region" "current" {}
data "aws_caller_identity" "current" {}

locals {
  region  = data.aws_region.current.region
  account = data.aws_caller_identity.current.account_id
}

resource "aws_cloudwatch_log_group" "deploy" {
  name              = "/aws/codebuild/${var.name}"
  retention_in_days = var.log_retention_days
}

resource "aws_codebuild_project" "deploy" {
  name                   = var.name
  description            = "Deploys one reviewed commit of the prod stack (Telegram /deploy)"
  service_role           = aws_iam_role.deploy.arn
  build_timeout          = 30
  queued_timeout         = 5
  concurrent_build_limit = 1

  artifacts {
    type = "NO_ARTIFACTS"
  }

  environment {
    type         = "ARM_CONTAINER"
    compute_type = "BUILD_GENERAL1_SMALL"
    image        = "aws/codebuild/amazonlinux-aarch64-standard:3.0"

    environment_variable {
      name  = "REPO"
      value = var.github_repo
    }
    environment_variable {
      name  = "STATE_BUCKET"
      value = var.state_bucket
    }
    environment_variable {
      name  = "PARAM_PREFIX"
      value = "/${var.name}"
    }
    environment_variable {
      name  = "BOT_TOKEN_PARAM"
      value = var.bot_token_parameter
    }
    # deploy.sh records each result in the owner's activity log (modules/wake-bot/activity.tf).
    environment_variable {
      name  = "ACTIVITY_BUCKET"
      value = "${var.project}-wake-activity-${local.account}"
    }
    # Set per build by the wake bot.
    environment_variable {
      name  = "SHA"
      value = ""
    }
    environment_variable {
      name  = "NOW"
      value = "0"
    }
    environment_variable {
      name  = "CHAT_ID"
      value = ""
    }
  }

  source {
    type = "NO_SOURCE"
    buildspec = templatefile("${path.module}/buildspec.yml.tftpl", {
      script = base64gzip(templatefile("${path.module}/deploy-scripts.sh.tftpl", {
        # Omit full-line shell comments to fit CodeBuild's inline limit. Keep shebangs.
        deploy              = replace(file("${path.module}/deploy.sh"), "/(?m)^ *# .*\n/", "")
        check_commits       = replace(file("${path.module}/check-commits.sh"), "/(?m)^ *# .*\n/", "")
        check_host_telegram = file("${path.module}/check_host_telegram.py")
        deploy_notice       = file("${path.module}/deploy_notice.py")
        activity_event      = file("${path.module}/../wake-bot/src/activity_event.py")
        telegram_failures   = file("${path.module}/../../../host/lib/chat/telegram_failures.py")
      }))
      web_flow_keys = base64gzip(file("${path.module}/web-flow.gpg"))
    })
  }

  logs_config {
    cloudwatch_logs {
      group_name = aws_cloudwatch_log_group.deploy.name
    }
  }
}

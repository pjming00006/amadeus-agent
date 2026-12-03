data "aws_caller_identity" "current" {}

locals {
  # Names created by envs/deployer (modules/deployer).
  permissions_boundary = var.telegram_deploy ? "arn:aws:iam::${data.aws_caller_identity.current.account_id}:policy/${var.name}-boundary" : null
}

module "agent_host" {
  source = "../../modules/agent-host"

  name            = var.name
  tags            = local.tags
  host_source_dir = "${path.root}/../../../host"

  agent_provider = var.agent_provider
  agent_settings = var.agent_settings
  instance_type  = var.instance_type

  idle_stop_minutes      = var.idle_stop_minutes
  task_idle_stop_minutes = var.task_idle_stop_minutes
  permissions_boundary   = local.permissions_boundary
  data_snapshot_keep     = var.data_snapshot_keep
  deploy_log_group       = var.telegram_deploy ? "/aws/codebuild/${var.name}-deploy" : null
  # Every other SSM parameter outside /<name>/* is denied to the host (shared account).
  extra_readable_parameters = [module.wake_bot.bot_token_parameter]
}

module "wake_bot" {
  source = "../../modules/wake-bot"

  name              = "${var.name}-wake"
  instance_id       = module.agent_host.instance_id
  host_label        = lookup(var.agent_settings, "name", var.name)
  telegram_user_ids = var.telegram_user_ids
  open_url          = var.wake_open_url

  timezone              = var.timezone
  host_role_name        = module.agent_host.role_name
  host_parameter_prefix = "/${var.name}"
  idle_stop_minutes     = var.idle_stop_minutes
  agent_provider        = var.agent_provider
  reserved_concurrency  = var.wake_bot_reserved_concurrency

  permissions_boundary = local.permissions_boundary
  # New private repos from Telegram (ra-repo): this account, default the owner of github_repo.
  github_owner = var.github_owner != "" ? var.github_owner : split("/", var.github_repo)[0]
  # GitHub webhooks that ask the host to re-check its open agent PRs for conflicts (make github-webhook).
  github_webhook_repos = var.github_webhook_repos != null ? var.github_webhook_repos : compact([var.github_repo])
  deploy = var.telegram_deploy ? {
    project          = "${var.name}-deploy"
    parameter_prefix = "/${var.name}-deploy"
    github_repo      = var.github_repo
    # The dev jobs' PR token (make github-pr-token), so /deploy can show main with Deploy buttons.
    github_token_parameter = "/${var.name}/secrets/github-pr-token"
  } : null
}

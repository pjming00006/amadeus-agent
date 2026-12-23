data "aws_caller_identity" "current" {}

locals {
  # Names created by envs/deployer (modules/deployer).
  permissions_boundary = var.telegram_deploy ? "arn:aws:iam::${data.aws_caller_identity.current.account_id}:policy/${var.name}-boundary" : null
  github_webhook_repos = var.github_webhook_repos != null ? var.github_webhook_repos : compact([var.github_repo])
  github_owner         = var.github_owner != "" ? var.github_owner : split("/", var.github_repo)[0]
}

module "agent_host" {
  source = "../../modules/agent-host"

  name            = var.name
  tags            = local.tags
  host_source_dir = "${path.root}/../../../host"

  agent_provider       = var.agent_provider
  agent_settings       = { for k, v in var.agent_settings : k => v if k != "host_tools" }
  host_tools           = try(var.agent_settings.host_tools, [])
  github_owner         = local.github_owner
  github_webhook_repos = local.github_webhook_repos
  instance_type        = var.instance_type

  idle_stop_minutes      = var.idle_stop_minutes
  task_idle_stop_minutes = var.task_idle_stop_minutes
  permissions_boundary   = local.permissions_boundary
  data_snapshot_keep     = var.data_snapshot_keep
  deploy_log_group       = var.telegram_deploy ? "/aws/codebuild/${var.name}-deploy" : null
  # Every other SSM parameter outside /<name>/* is denied to the host (shared account).
  extra_readable_parameters = [module.wake_bot.bot_token_parameter]
  host_telegram_access      = module.wake_bot.host_telegram_access
}

module "wake_bot" {
  source = "../../modules/wake-bot"

  name              = "${var.name}-wake"
  instance_id       = module.agent_host.instance_id
  gpu_instance_id   = one(module.gpu_model[*].instance_id)
  host_label        = lookup(var.agent_settings, "name", var.name)
  telegram_user_ids = var.telegram_user_ids
  open_url          = var.wake_open_url

  timezone              = var.timezone
  host_role_name        = module.agent_host.role_name
  host_parameter_prefix = "/${var.name}"
  idle_stop_minutes     = var.idle_stop_minutes
  agent_provider        = var.agent_provider
  accounts              = lookup(var.agent_settings, "accounts", "")
  reserved_concurrency  = var.wake_bot_reserved_concurrency

  dev_job_defaults = {
    for key, value in var.agent_settings : key => value
    if contains(["dev_jobs_parallel", "dev_jobs_auto_release_minutes"], key)
  }
  hosted_budget_defaults = {
    for key, value in var.agent_settings : key => try(tonumber(value), 2)
    if startswith(key, "model_gateway_daily_usd_")
  }
  gpu_runtime_default = try(tonumber(var.agent_settings.gpu_runtime_hours), 4)

  permissions_boundary = local.permissions_boundary
  # New private repos from Telegram (ra-repo): this account, default the owner of github_repo.
  github_owner         = local.github_owner
  host_telegram_access = var.host_telegram_access
  # GitHub webhooks that ask the host to re-check its open agent PRs for conflicts (make github-webhook).
  github_webhook_repos = local.github_webhook_repos
  deploy = var.telegram_deploy ? {
    project          = "${var.name}-deploy"
    parameter_prefix = "/${var.name}-deploy"
    github_repo      = var.github_repo
    # The dev jobs' PR token (make github-pr-token), so /deploy can show main with Deploy buttons.
    github_token_parameter = "/${var.name}/secrets/github-pr-token"
  } : null
}

# On-demand GPU model box (docs/architecture/gpu-model.md). Off by default: no resources at all. When on, the
# box is created stopped and only the wake bot may start and stop it. Turning it on is laptop-only
# (`make apply`): Telegram deploys can't launch instances or create roles.
module "gpu_model" {
  source = "../../modules/gpu-model"
  count  = var.gpu_model_enabled ? 1 : 0

  name = var.name
  tags = local.tags

  vpc_id                 = module.agent_host.vpc_id
  vpc_cidr               = module.agent_host.vpc_cidr
  host_subnet_id         = module.agent_host.public_subnet_id
  host_subnet_az         = module.agent_host.public_subnet_az
  public_route_table_id  = module.agent_host.public_route_table_id
  host_security_group_id = module.agent_host.security_group_id
  availability_zone      = var.gpu_model_availability_zone

  instance_type   = var.gpu_model_instance_type
  ami_id          = var.gpu_model_ami_id
  disk_gb         = var.gpu_model_disk_gb
  disk_throughput = var.gpu_model_disk_throughput
  model_port      = var.gpu_model_port

  permissions_boundary = local.permissions_boundary
  budget_usd           = var.gpu_model_budget_usd
  budget_email         = var.alert_email
}

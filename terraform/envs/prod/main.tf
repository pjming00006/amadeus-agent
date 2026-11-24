module "agent_host" {
  source = "../../modules/agent-host"

  name            = var.name
  tags            = local.tags
  host_source_dir = "${path.root}/../../../host"

  agent_provider = var.agent_provider
  agent_settings = var.agent_settings
  instance_type  = var.instance_type

  idle_stop_minutes = var.idle_stop_minutes
}

module "wake_bot" {
  source = "../../modules/wake-bot"

  name              = "${var.name}-wake"
  instance_id       = module.agent_host.instance_id
  host_label        = lookup(var.agent_settings, "name", var.name)
  telegram_user_ids = var.telegram_user_ids
  open_url          = var.wake_open_url

  timezone              = var.timezone
  default_agent         = var.agent_provider
  host_role_name        = module.agent_host.role_name
  host_parameter_prefix = "/${var.name}"
  idle_stop_minutes     = var.idle_stop_minutes
}

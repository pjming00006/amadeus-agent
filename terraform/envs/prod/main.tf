module "agent_host" {
  source = "../../modules/agent-host"

  name            = var.name
  tags            = local.tags
  host_source_dir = "${path.root}/../../../host"

  agent_provider = var.agent_provider
  agent_settings = var.agent_settings
  instance_type  = var.instance_type
}

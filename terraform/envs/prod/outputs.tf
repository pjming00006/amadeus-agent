output "instance_id" {
  value = module.agent_host.instance_id
}

output "region" {
  value = var.region
}

output "host_artifact" {
  value = module.agent_host.host_artifact
}

# Website apps

Choose the apps you need. Copy the relevant entries from [the example](terraform.tfvars.example)
into `agent_settings` in your local `terraform/envs/prod/terraform.tfvars`.

- [siteStats](site-stats.md) reads traffic reports with `site_stats_repo`.
- [siteControl](site-control.md) reads private conversations, usage and settings.
  Chat and settings changes need approval. Set both `site_control_repo` and `site_control_host`.
- [siteLinks](site-links.md) lists private short links and creates or disables them without a card.
  Set both `site_links_repo` and `site_links_origin`.

Existing installations keep their pins and secrets. Moving the manifests needs no setup.
To detach an app, remove its settings and deploy. This leaves the website running
with its current settings. To reconnect, restore the same settings and deploy.

The control manifest records the original fixed policy in `legacy_fixed_sha256` so existing
pins work. Leave that value unchanged. Policy changes require approval of a new pin.

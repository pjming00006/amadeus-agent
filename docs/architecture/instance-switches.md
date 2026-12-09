# Instance switches

Set the modules for one host in `/etc/remote-agent/instance.json`. Use a root-owned
directory (mode `0755`) and a regular file owned by `root:root` (mode `0644`). Edit the file
with `sudoedit`. The agent can read the switches. Root controls who can replace or change
the file.

The file is a JSON object. The optional `channels` object accepts `telegram` and `slack`.
Each optional switch takes the JSON boolean `true` or `false`. Unknown keys, duplicate keys,
wrong types and unsafe file permissions make validation fail. The file holds switches.
Keep settings and credentials in the sources described in each setup guide.
Agent profiles and routing still use their existing configuration.

The optional `mcp.enabled` array lists the shared MCP servers this host can use. Use server
names from [the MCP registry](../../host/mcp/servers). Unknown or repeated names fail
validation. Omit `mcp` to keep the registry defaults. Set `"mcp": {"enabled": []}` to
disconnect every shared server. Provider and account filters still apply within the list.

## Personal install

```json
{
  "channels": {
    "telegram": true,
    "slack": true
  }
}
```

Telegram needs its [wake-bot chat settings](../setup/telegram.md) and bot token in SSM.
Slack needs the [Slack pilot settings and credentials](../setup/slack-pilot.md).

## Work install

```json
{
  "channels": {
    "telegram": false,
    "slack": true
  },
  "mcp": {
    "enabled": []
  }
}
```

Slack can use the [standalone systemd setup](../setup/slack-pilot.md#set-up-the-host) with
no AWS account.

## Defaults and changes

- Without the file, or for an omitted channel, the host keeps the legacy behavior. Telegram
  starts unless `/etc/remote-agent/telegram.disabled` exists. Slack follows its existing
  systemd enablement and local config. The old Telegram flag takes precedence even over
  `"telegram": true` for bridge startup. Host tools keep their legacy access with that
  flag. Remove the flag when you want to start the bridge again.
- Run `agentctl instance-switches` to print effective channel switches and any configured
  MCP allowlist as JSON. On a
  standalone host use `/opt/remote-agent/bin/agentctl instance-switches`. For a legacy Slack
  install the command reports systemd enablement. The output describes policy and boot
  settings. Use `systemctl status` for current service health.
- On a full host, run `sudo agentctl install` to apply changes. It enables and starts
  opted-in channels and stops, disables and removes the installed units for explicit
  `false` switches. Switching off Telegram also removes `agent-tasks` and `tg-send`
  from PATH. Providers used only by Telegram fallback stop receiving managed MCP registrations.
  Providers referenced by another route, saved profile or the model gateway stay configured.
- On a standalone host, enable and start the enabled service using its setup guide.
  To switch off an already running Slack service, set `"slack": false` and run
  `sudo systemctl disable --now remote-agent-slack.service`. Service startup checks the
  file before systemd loads channel credentials. A channel explicitly set to `true`
  fails startup if required settings or credentials are missing. Check its systemd journal.
- The switches apply to this host. The AWS wake-bot Lambda and Telegram webhook are
  managed separately.

## Shared MCP servers

- After editing the list, run `sudo agentctl install` on the host. It stops and disables
  previously installed local servers outside the list and removes disabled server names
  from host-managed provider account files, including old accounts. Claude permission rules
  added by the owner stay in place when a server is disabled and re-enabled. Disabled servers
  are omitted from host guidance, including the files referenced by the lean prompt.
  Dependent repo skills leave the active skills folders
  when none of their servers are enabled. Existing copies move to `skills-backup`.
- Check `sudo agentctl mcp status` for disabled servers, enabled server health and account
  registrations. Start a new Remote Control session to reload the account registrations.
- Server-specific setup is in [MCP.md](../MCP.md). Setup errors with an explicit allowlist
  surface during install or in the server unit's journal. Existing server data and owner
  credentials stay on disk for re-enabling the server.
- If the host already has a Mac pairing and you enable only one of `browser` and
  `laptop-browser`, run `make home-line-setup` on the Mac after deploying this bundle
  and before applying the allowlist on the host. This creates separate pairing files
  so provisioning reads only the enabled browser's credential. A host browser with
  no Mac pairing can run without the home line.
- Claude.ai account connectors such as Zocdoc and Credit Karma are out of scope. Manage
  them in the Claude account. The MCP switch covers the browser server entries. The
  separate home line and laptop browser controls have their own settings.

## AWS access and rollback

On an existing AWS host, deploy the switch-aware bundle before creating `instance.json`.
If you use Telegram deploys, update the CodeBuild safety check from the laptop with
`make apply ENV=deployer` before switching Telegram off.
To switch Telegram off, set `host_telegram_access = false` in the prod Terraform variables
and apply from the laptop. This revokes the instance role's access to the Telegram token,
chat queue, chat parameter and direct wake-bot invocation. The installer checks the
applied setting from SSM when the local file explicitly turns Telegram off.
Use SSM to set the local switch and run `sudo agentctl install`. For a host that could
previously read the bot token, rotate it to invalidate any old copies. The Lambda keeps
its own permissions. To turn Telegram back on, first set the local switch to `true`.
Then set `host_telegram_access = true` and run `make apply ALLOW_HOST_TELEGRAM_ACCESS=1`
from the laptop. Run `sudo agentctl install` again to start the bridge.

Rollback to a bundle from before instance switches is available on legacy installs.
Once you explicitly set a channel or MCP allowlist, roll back to a bundle that supports
those switches.
Telegram and laptop deploys reject plans that drop the applied Telegram restriction
before running Terraform apply. For a laptop rollback, run `make deploy TF_DIR=<target>/terraform/envs/prod`
from the current checkout. Prepare the target worktree with the same prod backend
and variables. The current checkout supplies the deployment check.

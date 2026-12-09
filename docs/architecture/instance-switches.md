# Instance switches

Set the modules for one host in `/etc/remote-agent/instance.json`. Use a root-owned
directory (mode `0755`) and a regular file owned by `root:root` (mode `0644`). Edit the file
with `sudoedit`. The agent can read the switches. Root controls who can replace or change
the file.

The file is a JSON object. The optional `channels` object accepts `telegram` and `slack`.
Each optional switch takes the JSON boolean `true` or `false`. Unknown keys, duplicate keys,
wrong types and unsafe file permissions make validation fail. The file holds switches.
Keep channel settings and credentials in the sources described in each setup guide.
Agent profiles and routing still use their existing configuration.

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
- Run `agentctl instance-switches` to print effective channel switches as JSON. On a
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

## AWS access and rollback

On an existing AWS host, deploy the switch-aware bundle before creating `instance.json`.
To switch Telegram off, set `host_telegram_access = false` in the prod Terraform variables
and apply from the laptop. This revokes the instance role's access to the Telegram token,
chat queue, chat parameter and direct wake-bot invocation. The installer checks the
applied setting from SSM when the local file explicitly turns Telegram off.
Use SSM to set the local switch and run `sudo agentctl install`. For a host that could
previously read the bot token, rotate it to invalidate any old copies. The Lambda keeps
its own permissions. To turn Telegram back on, restore the role's access in Terraform,
set the local switch to `true`, and run `sudo agentctl install` again.

Rollback to a bundle from before instance switches is available on legacy installs.
Once you explicitly set a channel, roll back to a bundle that supports the switch file.

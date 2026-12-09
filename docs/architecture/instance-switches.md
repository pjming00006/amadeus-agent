# Instance switches

Set the modules for one host in `/etc/remote-agent/instance.json`. Use a root-owned
directory (mode `0755`) and a regular file owned by `root:root` (mode `0644`). Edit the file
with `sudoedit`. The agent can read the switches. Root controls who can replace or change
the file.

The file is a JSON object. The optional `channels` object accepts `telegram` and `slack`.
Each optional switch takes the JSON boolean `true` or `false`. Unknown keys, duplicate keys,
wrong types and unsafe file permissions make validation fail. Keep credentials in the
sources described in each setup guide.
Channel-only readers such as the Slack bridge skip the retained vault identity.
Agent profiles and routing still use their existing configuration.

The optional `mcp.enabled` array lists the shared MCP servers this host can use. Use server
names from [the MCP registry](../../host/mcp/servers). Unknown or repeated names fail
validation. Omit `mcp` to keep the registry defaults. Set `"mcp": {"enabled": []}` to
disconnect every shared server. Provider and account filters still apply within the list.

The optional `vault` object controls the personal knowledge vault. Set `enabled` to
`true` and supply `repo` as a GitHub `owner/name` and `clone_path` as an absolute path.
Omitting `vault` or setting `"vault": {"enabled": false}` turns it off.

The optional `memory` object controls shared agent memory and its nightly Git backup.
Set `enabled` to `true` to share memory across providers. Set `backup` to `true` to
enable the nightly push and supply `repo` as a private GitHub `owner/name`. An explicit
memory section defaults to backup off. Omitting the entire section keeps the legacy
shared folder, backup checkout and Pacific schedule.

## Personal install

```json
{
  "channels": {
    "telegram": true,
    "slack": true
  },
  "vault": {
    "enabled": true,
    "repo": "pjming00006/my-vault",
    "clone_path": "/srv/agent/home/workspace/my-vault"
  },
  "memory": {
    "enabled": true,
    "backup": true,
    "repo": "pjming00006/remote-agent-memory",
    "timezone": "America/Los_Angeles"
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
  },
  "vault": {
    "enabled": false
  },
  "memory": {
    "enabled": true,
    "backup": false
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
- Run `agentctl instance-switches` to print effective channel, vault and memory switches and any
  configured MCP allowlist as JSON. On a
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

## Personal knowledge vault

With the vault enabled, the host's memory prompts identify the configured repository and
clone path. The flight-price baseline skill uses that clone when Google Flights is
available. The configured clone can push to its main branch under the owner's vault rules.
The host installer checks the clone and its origin before applying the exemption.
The vault path must be separate from shared agent memory and any backup checkout,
including paths that resolve there through symlinks. The legacy backup checkout is
`/srv/agent/home/workspace/remote-agent-memory`.
For a new clone, use [`make repo-add`](../setup/repos.md#giving-the-agent-repos) after
setting the policy. Deploys do not create or sync the clone.

With the vault off, the host omits its guidance and backs up the managed flight-price
baseline skill outside the active skills folders. The installer retains the identity in
root-owned `/srv/agent/vault-identity.json` on the data volume after checking the enabled
clone. Provisioning access to the vault itself also retains the identity.
Both setting `"vault": {"enabled": false}` and removing the section keep that identity.
The installer uses it to restore the pre-push guard on custom clone paths. Deploy-key
requests, cloning, dev-job Git operations, PR scans and `ra-github` refuse the disconnected
repository. To disconnect a legacy vault that never used the switch, set `repo` and
`clone_path` alongside `"enabled": false` on the first apply. Run `sudo agentctl install`
to apply the change, then start a new agent session.

To finish disconnecting a vault with existing GitHub access, revoke its deploy key and
remove its GitHub App access and its entry in `/srv/agent/secrets/github/repos`. Move the
existing clone out of the agent's reach and disable saved tasks that use it. Before configuring
a different repository or path, complete those steps and remove `/srv/agent/vault-identity.json`
as root. Review skill backups and shared memory for old references. The host refreshes the
generated notes paragraph in the memory README and preserves owner edits and instructions.

### First upgrade on the personal host

The previous updater rejects the new key before fetching the bundle. From the merged
checkout, run `make apply` on the laptop to publish the new bundle. Then use `make shell`
to open SSM and run `sudo /usr/local/sbin/remote-agent-fetch`. Before installing that
bundle, use `sudoedit /etc/remote-agent/instance.json` to add the `vault` section from the
personal example above. Keep the existing channel and MCP selections and file permissions.
Check `agentctl instance-switches`, then run `sudo agentctl install` and
`sudo agentctl health-check`. Later releases can use the normal deploy command.

## Shared memory and backup

Deploy a bundle that supports memory switches before adding the `memory` object. Run
`sudo agentctl install` after editing the file on a full host. Start a new Remote Control
session to reload provider settings.

- With `backup` off, the installer stops, disables and removes the backup units. Shared
  memory stays local and needs no GitHub repo or deploy key. You can leave `repo` in the
  policy when you switch backup off.
- With `enabled` off, the host omits memory prompts and removes the links and Claude
  settings that point at the shared folder. The folder and its contents stay on disk.
- With `backup` on, set the policy, run `make repo-add REPO=owner/name`, then run
  `sudo agentctl install`. The dedicated checkout lives at
  `~/.local/state/remote-agent/memory-backups/<owner>/<repo>` under the agent account.
  Provisioning reuses the repo's write deploy key if it is already registered.
  Use an empty repo or one with `main` as its default branch. See the [repo setup](../setup/repos.md#giving-the-agent-repos).
- Give the host's [GitHub App or PR token](../setup/dev-jobs.md#dev-jobs-background-dev--review-loop)
  access to the backup repo's metadata. Install and each backup run require GitHub to
  confirm that `memory.repo` is private. They also check that the checkout fetches from
  and pushes only to that repo. A failed check stops the backup before it copies memory.
- Backup runs at 23:30 in `memory.timezone`, an optional IANA time zone such as
  `America/New_York`. With an explicit memory policy and no time zone, it uses the
  host's local time. A run missed while the host was off runs at the next boot.
- While memory is enabled, run `sudo agentctl memory export DIRECTORY` for a manual
  backup. Use an existing directory writable by the agent, outside the shared memory
  folder. The command prints the dated `tar.gz` path. The private archive includes hidden
  files and holds symlinks as links. It is unencrypted.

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
Once you explicitly set a channel, MCP allowlist, vault or memory policy, roll back to a bundle that supports
those switches.
Telegram and laptop deploys reject plans that drop the applied Telegram restriction
before running Terraform apply. For a laptop rollback, run `make deploy TF_DIR=<target>/terraform/envs/prod`
from the current checkout. Prepare the target worktree with the same prod backend
and variables. The current checkout supplies the deployment check.

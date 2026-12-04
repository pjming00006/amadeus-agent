Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

## 5. Power: idle stop and wake

```mermaid
stateDiagram-v2
  [*] --> running: make start / /wake / Siri / chat message / task fires
  running --> running: activity (session transcript writes, SSM shell, CPU load >= 0.5, a dev job running)
  running --> stopping: idle-check finds idle >= idle_stop_minutes, or a task was the last activity >= task_idle_stop_minutes ago (poweroff), or /sleep, make stop, or sudo ra-sleep (agent, on request; +1 min)
  stopping --> stopped
  stopped --> pending: any wake path
  stopping --> pending: chat message or task arrives (Lambda waits, then starts)
  pending --> running: boot, services start, Remote Control reconnects
```

The instance's shutdown behavior is `stop`, so powering off from inside the OS is the same as
`make stop`: the EBS volumes, Claude login and workspaces stay.

The agent can power off too, without any EC2 rights: when the owner asks it in chat, it runs `sudo ra-sleep`.
`agentctl install` copies `host/bin/ra-sleep` to `/usr/local/bin/ra-sleep` (root:root, 755) and writes
`/etc/sudoers.d/remote-agent` (checked with `visudo -c` before it replaces the old file) with exactly
`agent ALL=(root) NOPASSWD: /usr/local/bin/ra-sleep, /usr/local/bin/ra-email, /usr/local/bin/ra-mail, /usr/local/bin/ra-drive, /usr/local/bin/ra-calendar, /usr/local/bin/ra-repo, /usr/local/bin/ra-app, /usr/local/bin/ra-github, /usr/local/bin/ra-homeline, /usr/local/bin/ra-gpu, /usr/local/bin/ra-turn` (ra-email: [Email](email.md#email-gmail-send-only); ra-mail: [Reading forwarded email](mail.md#reading-forwarded-email-ra-mail); ra-drive: [Google Drive](drive.md#google-drive-ra-drive); ra-calendar: [Google Calendar](calendar.md#google-calendar-ra-calendar); ra-repo: [New GitHub repos](ra-repo.md#new-github-repos-ra-repo); ra-app: [Apps with secrets](ra-app.md#apps-with-secrets-ra-app); ra-github: [GitHub PR status](ra-github.md#github-pr-status-ra-github); ra-gpu: [GPU model box](gpu-model.md#wake-and-stop-ra-gpu)). The script refuses while a dev job runs (the jobs
worker's per-job markers in `jobs/active/`, or an older worker's `jobs/ACTIVE`, and an active
`remote-agent-jobs.service`; only the names are looked at), or while a chat-bridge turn other than the
caller's own runs (`ra_common/turn.py` `other_turns`: the bridge's `provider_chat` children, read from `/proc`),
unless `--force`, then runs
`shutdown -h +1`, so the agent's Telegram reply goes out first; `--cancel` runs `shutdown -c`. Its activity-log
line (and that turn count) imports `ra_common` through the same checked loader block as the other root tools (root-owned, no symlinks,
not group/other-writable), never straight from `/usr/local/lib/remote-agent`.

**The GPU model box stops with the host** ([GPU model box](gpu-model.md#wake-and-stop-ra-gpu)). Every way this
host powers off (idle stop, `sudo ra-sleep`, `/sleep`, `make stop`: EC2's stop is an ACPI shutdown) goes through
systemd's shutdown, so one unit covers them all: `remote-agent-gpu-stop.service` (`agentctl install` enables it
once; `ExecStart=/bin/true`, `RemainAfterExit`) runs `ra-gpu stop --host-shutdown` as its `ExecStop`. It is
ordered after `network-online.target`, so at shutdown it runs while the network is still up. ra-gpu then
checks `systemctl is-system-running` says `stopping` (a unit restart does nothing), signs a stop and invokes the
wake-bot Lambda asynchronously (`InvocationType=Event`: it returns once Lambda has queued it), records one
activity line and exits 0 whatever happens: errors are only logged, an alarm ends it after 12 s and
`TimeoutStopSec=20` caps the unit, so it never blocks the host's shutdown. A host that is force-stopped or
crashes skips it; the box then stops itself after 10 idle minutes (its own timer, no host needed).

`/bill` doesn't need the host: the Lambda calls Cost Explorer (`us-east-1`) with `GetCostAndUsage`
(`UnblendedCost`, month to date through yesterday, grouped by `SERVICE`, whole account) and `GetCostForecast`
(today to the 1st of next month); the reply is the total, the top 5 services and actual + forecast for the
month. Cost Explorer dates are UTC with an exclusive end, so on the 1st (Start would equal End) it shows last
month. The forecast is skipped if Cost Explorer can't make one. Each call is $0.01.

Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

## 5. Power: idle stop and wake

```mermaid
stateDiagram-v2
  [*] --> running: make start / /wake / Siri / chat message / task fires
  running --> running: activity (session transcript writes, SSM shell, CPU load >= 0.5, a keep-awake hold: a dev job running and not waiting for a decision, chat turns queued or running)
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
`agent ALL=(root) NOPASSWD: /usr/local/bin/ra-sleep, /usr/local/bin/ra-email, /usr/local/bin/ra-mail, /usr/local/bin/ra-drive, /usr/local/bin/ra-calendar, /usr/local/bin/ra-repo, /usr/local/bin/ra-app, /usr/local/bin/ra-github, /usr/local/bin/ra-homeline, /usr/local/bin/ra-gpu, /usr/local/bin/ra-turn, /usr/local/bin/ra-routes, /usr/local/bin/ra-idle` (ra-email: [Email](email.md#email-gmail-send-only); ra-mail: [Reading forwarded email](mail.md#reading-forwarded-email-ra-mail); ra-drive: [Google Drive](drive.md#google-drive-ra-drive); ra-calendar: [Google Calendar](calendar.md#google-calendar-ra-calendar); ra-repo: [New GitHub repos](ra-repo.md#new-github-repos-ra-repo); ra-app: [Apps with secrets](ra-app.md#apps-with-secrets-ra-app); ra-github: [GitHub PR status](ra-github.md#github-pr-status-ra-github); ra-gpu: [GPU model box](gpu-model.md#wake-and-stop-ra-gpu)). The script refuses while a dev job runs (the jobs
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

## Keep-awake holds and idle settings

One mechanism keeps the host awake and one place holds the idle-stop timings; both live in
`host/rootlib/ra_common/awake.py` (stdlib, the same code for root and the services).

**The rule: a new flow that needs the host up registers a hold. It never adds its own check to `agentctl
idle-check`.** idle-check counts any active hold as activity, next to the low-level signals that can't be holds:
transcript writes, the bridge's owner-activity marker, an SSM session, a running chat-bridge turn (read from
`/proc`), an eval or app unit, an `ra-sandbox` run and CPU load.

### Holds

A hold is one JSON file in `/srv/agent/home/.local/state/remote-agent/awake-holds/<source>--<key>.json`:
`{"v": 1, "source", "key", "reason", "created", "until"}`.

- `register(source, key, reason, until)`: write or refresh one (`created` stays on a refresh).
- `release(source, key)`: remove it.
- `sync(source, {key: reason}, ttl)`: a service's whole set: register or refresh each key until now + ttl,
  release the rest. `host/lib/awake_holds.py` wraps it for the services and writes a trace event when a hold
  starts or ends (`awake.hold` / `awake.release`); refreshes aren't traced.
- `holds()`: every readable hold; `active(...)`: the ones that count now.

Source and key are 1-40 of `a-z 0-9 _ . -`; the reason is one short line shown in `/host`.

Who writes them today:

- The dev-job worker (`source devjob`, key = job id): one hold per running job (the `jobs/active/` markers),
  refreshed every minute (ttl 15 min) and at once when a job starts or ends or its decision state changes.
  A job waiting for the owner's decision after review round 2 holds none, so the host stops on its normal idle
  rules; the job waits again after the restart ([dev jobs](dev-jobs.md), "Worker restart"). Once the owner
  decides (continue, including waiting for a free slot, accept or stop), it holds the host again until it ends.
- The dev-job worker (`source dev-jobs`, key `pr-<number>-<repo>`): while a held PR lease's auto-release is
  pending and a queued job waits for it, until the release time + 5 min ([dev jobs](dev-jobs.md), "Auto-release").
- The chat bridge (`source bridge`, key `turns`): while chat turns, tasks included, are queued or running;
  refreshed every minute (ttl 15 min), released once nothing waits.

The writers are our own services, which run as the agent user, so the agent could write a hold too. The reader
enforces the limits, not the writer. idle-check (root) counts a hold only while

- it was written after this boot (a hold from before a power-off is stale),
- now is before its `until`, and
- now is before root's first sighting of that source/key plus `awake_hold_max_minutes` (default 240). Root keeps
  the first sightings in `/run/remote-agent/awake-seen.json` (root-owned, cleared by a reboot) and forgets a
  hold once it's gone, so rewriting `created` or `until` can't stretch a hold past the cap.

A crashed writer's hold ends within its ttl, and the cap covers the rest. Root only reads the holds directory
(no symlinks followed, small regular files, at most 100); the writer side deletes expired holds. Known limit: a
process that keeps writing new keys could keep the host up, but such a process could do the same with CPU load
or transcript writes, which idle-check counts anyway.

### Idle settings

- `idle_stop_minutes`: 0 (off) or at least 15; default: Terraform `idle_stop_minutes`.
- `task_idle_stop_minutes`: 0 (off) or at least 5; default: Terraform `task_idle_stop_minutes`.
- `awake_hold_max_minutes`: 30 to 1440; default: 240 (built in).

`settings()` is the only reader: the owner's override if one is set, else the value in
`/etc/remote-agent/config.json` (from Terraform through SSM), else the built-in default. It reports where each
value came from (default or override). agentctl reads it through the module's CLI (`awake get NAME`,
`awake show` in `agentctl status`), `/host` and `ra-idle --status` call it directly. `awake_hold_max_minutes`
isn't a Terraform variable: a new `config.json` key would restart the agent service on the next deploy.

`change()` is the only writer. It checks the bounds, writes `/srv/agent/idle/settings.json` atomically (root
directory 0755, file 0644; a file that isn't root's or is writable by others is ignored) and records one activity
event (`power` `idle-set` / `idle-reset`) and one trace event (`power.idle_set` / `power.idle_reset`).

The owner changes them in Telegram:

```
/idle stop|task|hold MINUTES
/idle reset [stop|task|hold|all]
```

The wake-bot Lambda (`src/idle.py`) refuses anyone but the owner, signs the command with the approval key in its
own domain (`ra-idle-command/v1`) and queues it for the bridge (waking the host). The bridge hands it to `sudo -n
ra-idle --approval`. ra-idle checks the signature, expiry, nonce and that the command is newer than the last
change, then calls `change()`. A value out of bounds is refused and nothing changes. The agent can't sign, so it
can't change the timings. `/host` shows the current values, their source and the active holds.

The Lambda's `/status` only knows the Terraform default (it runs while the host is off), so it says so and points
to `/host`.

### Out of scope

- The browser MCP's tab idle timeout and the GPU box's own idle timer (`scripts/gpu-model/gpu_idle.py`,
  `agent_settings.gpu_idle_stop_minutes` for the bridge's heads-up) are separate machines and concepts. They
  don't use holds or these settings.
- Clock jumps aren't handled specially; a big jump forward can end holds early, the cap covers a jump back.


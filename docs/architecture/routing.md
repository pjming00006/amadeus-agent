Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Job routing

#### Design

- A profile has a stable ID and an editable, unique name. Provider and account are used for per-login
  usage and billing, Remote Control on `agent_provider`, provider launch, and trace analytics.
- The background kinds are `task`, `followup`, `email` and `dev`. Start on the item's pin
  (`--profile NAME_OR_ID`), the kind default (`/routes set KIND PROFILE [mode]`), or auto at the top
  of the global chain, in that order. With no populated chain, the host default is the only chain entry.
- Each kind mode applies to pins and kind defaults. `down` (default) continues below the start, or from
  the top if the start is off-chain. `top` starts at the top and skips the start. `none` stops and reports
  the refusal. Auto always walks the chain.
- Fallback advances only after a replay-safe start, auth, quota or capacity refusal before tools or output.
- Background work takes no profile or login from its creating chat. Each chat keeps its own current profile,
  which the owner switches with `/new NAME_OR_ID`. A bare `/new` keeps it. Chats use their own fallback setting.

#### Settings changes and launches

A chat holds later turns while a settings change is pending in that chat. The hold ends
when the change succeeds, fails, or reaches 10 seconds. Waiting turns start in order
using the settings in effect when they start. A late change can affect later turns.
Both bridges use the same dispatch rule. The Slack mention pilot uses its startup model
and has no in-chat settings controls.

Each turn uses one snapshot of its host settings, profile catalog, routing rules and
provider metadata.
The provider launch receives the same settings used for preflight. The Claude model
probe checks the login directory it will use. Claude can still reread its credential
files and discover managed policy at startup.

[Routing commands](../setup/routing.md)

```mermaid
flowchart LR
  own["owner: /routes set email deepseek-pro"] --> lam["wake-bot Lambda<br/>routes.py signs it"]
  ag["agent: sudo ra-routes propose"] -->|"Approve / Discard card"| lam
  lam -->|"routes_approval (SQS)"| br["chat bridge<br/>email_relay"]
  br -->|"sudo -n ra-routes --approval"| root["ra-routes (root)<br/>checks, writes"]
  root --> file[("/srv/agent/routing/routes.json<br/>root 0644")]
  file --> res["lib/job_routes.py plan()"]
  res --> mail["fresh email turns"]
  res --> task["scheduled tasks, follow-ups"]
  res --> dev["agent-dev (new dev jobs)"]
  file --> chat["Telegram bridge<br/>chat fallback"]
```

#### Kinds

- `email`: fresh email turns: the owner's own email to the bot, a forward with a note and a Bcc'd `Bot:` note
  (lib/chat/mail_turns.py), and a correspondent's email the owner opens as a new conversation (Process).
- `task`: scheduled tasks; `followup`: follow-ups (lib/chat/unattended_turn.py `run_task`).
- `dev`: new dev jobs (`agent-dev start`, also with `--continue`).
- `chat`: fallback for Telegram chats. The conversation supplies the starting destination.

Resumed mail, PR syncs, decision turns and parked chats use their own recorded context. A failed-job
investigation resumes the queuing conversation when it can. Otherwise it walks the failed job's saved chain
(`route_id` + `route_remaining`), or the global chain when the job has none (`jobfail` has no rule of its own).
A dev-job Retry and a blocked job's continuation load the signed route from the original job.

#### Storage

One file, `/srv/agent/routing/routes.json` (`ra_common/routes.py`): root:root 0644 in a root 0755 directory on the
data volume, so it survives restarts, deploys and `make stop`/`start`. Only root's `ra-routes` writes it, as an
atomic replace (`files.write_private`: temp file, fsync, rename). Readers (the bridge, agent-dev) check that the file
and its directory are root's and not writable by others. No file: no rules. A damaged or foreign file is never read
as "no rules": every routable job fails visibly ("the routing rules can't be read") until it's fixed.

```json
{"v": 1, "changed": 1765100000,
 "chain": ["claude-alt", "deepseek-flash", "deepseek-pro"],
 "rules": {"email": {"ref": "deepseek-pro", "mode": "top", "changed": 1765100000,
                     "by": "telegram:42", "via": "command"},
           "chat": {"mode": "down", "changed": 1765100000}}}
```

Defaults store a profile ID and optional mode. Older rules with a provider and login still load. Legacy
task records with a provider and explicit login map to a built-in pin at read time. Provider-only and inherited
login records use the default. Records with an older login of unknown origin also use the default.
`agent-tasks list` marks them with `legacy_account_unverified` for the owner to check before recreating them.
The bridge logs legacy task IDs as they run.

#### Changing the rules

The wake bot signs owner commands (`ra-routes-command/v1`), including any explicit mode, and queues them
to `ra-routes --approval`. The host checks signature, expiry, nonce and order. An agent proposal includes
the mode in the signed preview and uses the existing Approve and Discard
flow (`ra-routes-proposal/v1`). For a chain proposal the exact old and new order is part of the signed preview.
If the order has since changed, the tap is refused. Root continues to refuse proposals from email, scheduled,
follow-up and failed-job turns, and from detached processes. The root tool and wake bot record changes via the
existing activity log.

#### Resolution and dispatch

`ra_common.destinations.Ref` identifies a destination independently from its label or execution tuple.
`destinations.resolve()` accepts a registry supplied by trusted code. Named profiles can share a provider,
binding and alias. The ranking and fallback order use their IDs. Unknown IDs keep their persisted position
and are skipped at preflight.

Claude and Codex use the profile alias for an optional model pin. Creating a profile with a pin or
setting its model runs one short probe with its selected login before asking the owner to approve the
change. Claude checks the reported model and substitution notices. It skips the probe before CLI startup
if host or cached managed policy is present or the selected login cannot be identified as an
unmanaged Pro or Max subscription. Safe mode and `disableAllHooks` outside managed settings leave
managed hooks on, so no probe can run without them. A skipped probe still offers the change, and
the card marks the model as unchecked. Codex disables its
execution environment for the probe and requires a completed turn without tool calls or rerouting.
A refused or inconclusive probe stops the proposal. Later model refusals use the normal
launch-failure and replay checks. The error names the model and suggests changing or retiring the profile.

Codex, DeepSeek and local destinations carry the optional sandbox override from the same approved
profile catalog. Use `sudo ra-routes profiles propose sandbox PROFILE LEVEL` and approve the preview
to change it. Unset profiles inherit the deprecated provider setting or `workspace-write`.
See [Sandbox](../setup/agent-profiles.md#sandbox) for the accepted levels and reset command.

#### One dispatcher

Every agent turn that can fall back walks an ordered candidate tuple through `lib/route_dispatch.py`
`dispatch()`. Entries don't keep their own retry loops.

- One way to get a chain per entry. Fresh work uses `route_dispatch.plan()` (`job_routes.plan()` over the
  profile catalog). Work derived from a saved job uses `route_dispatch.saved()`: its `route_id` +
  `route_remaining` in order, under its saved mode. Never a single hand-built candidate.
- `dispatch()` checks each candidate (profile availability, login, support for the kind, the entry's own
  checks) and records `route.resolve` skipped, started, retry and the final outcome, then `route.exhausted`.
- It advances only when the attempt reports a reason in `SAFE_RETRY_REASONS` (one definition, in
  `lib/chat/chat_reply.py`): start, auth, quota and capacity refusals before any tool ran. A turn that already
  ran tools still fails.

Entries, their chain and where they walk it:

- Scheduled task, follow-up: `plan(task|followup, pin)`, `unattended_turn.dispatch`.
- Fresh email: `plan(email)`, `unattended_turn.dispatch`.
- Failed-job investigation: `saved(job, jobfail)`, else the global chain, `unattended_turn.dispatch`.
- Dev job, first turn: `plan(dev, pin)` signed at queue time, then `saved(job, dev)` in
  `dev_job_routing.first_turn`.
- Chat turn and handoff: the chat's profile + `chat_selection.fallback_ids`, `chat_turn.dispatch` (offer mode).

Chats run only their current profile. Offer mode returns the next eligible ID instead of running it: the
owner taps Continue, or the bridge switches at once when the profile is unavailable.

Invariant (`tests/test_route_dispatch.py`): for every unattended entry (task, follow-up, email, jobfail, dev
first turn), when candidate 1 refuses with `safe_retry=quota`, candidate 2 runs and its reply is delivered.
The test fails when a routing kind or a caller of `dispatch()`, `plan()`, `saved()` or `unattended_turn.run()`
is added without being listed there.

Each attempt resolves the profile alias and execution defaults before launch. The dispatcher trusts the
adapter's structured replay-safety signal. Stderr alone, incomplete streams and timeouts stop the route.
Scheduled work also checks for durable cancellation intent before replay. An unavailable cancellation check
stops replay.

Dev jobs sign the profile pin and full candidate order at queue time. The worker walks that saved order
through the dispatcher and checks each candidate's current registration, readiness and quota when starting
the first turn. A job can advance after a verified
refusal of that turn. The chosen profile supplies the agent and account for every role.
It can carry separate dev and [review model pins](../setup/dev-jobs.md#dev-jobs-background-dev--review-loop).
A review model refusal fails the job. Each dev turn reads the selected profile's current sandbox level.
Codex review turns always use `--sandbox read-only --ignore-rules`.

Chats store the profile ID with the session. The bridge maps legacy current and parked conversations to
built-in IDs when it reads state. A rename changes the catalog label and preserves every reference.
The bridge uses the chat mode to walk the configured chain after a safe retry signal.
Preflight failures and every replay-safe rejection, quota included, advance automatically, with no button
(owner decision 2026-12-15, for every profile, paid ones included). The remaining IDs are consumed in
order across attempts. Replying to a parked conversation checks its saved destination before applying the
chat fallback mode. Each fallback switch parks the previous conversation and starts a new session. The new
conversation gets a handoff pointer to the earlier ones (chaining a pending one), so its first turn quotes their
turns from the transcript store on any binding; the summary moves too. That turn runs the owner's message and
attachments, without the stalled turn's reply quote or reaction excerpts. The return command uses the original profile's current name.
When the chain is unset, the bridge maps the install fallback setting to profile IDs.

`route.resolve` records mode, candidate ID, provider, optional account, requested and effective alias, position,
sources, a fixed reason and outcome. For Codex-family profiles, the route and turn events record
the effective `sandbox` level. Attempts share the turn's trace ID.
`requested_model` on the turn event records the explicit launch model, including on a profile probe.
`route.claude_rejection` records a best-effort summary for unverified Claude failures after the CLI and
parser exit, including abnormal CLI exit codes the adapter receives. It records the attempt ID when
available, exit code, known event labels and error codes, rate-limit reset timestamp, rejection category,
error flag, server tool activity, and counts of tool-use and assistant text blocks. Unknown labels become
`unknown`. Message contents, tool payloads and result text are omitted. A timeout or crash that kills the
adapter can leave the summary missing. The route still stops when replay cannot be verified.
`route.exhausted` records exhausted plans (tool `bridge`, or `dev_job` for a dev job's first turn). Prompts, replies and credentials stay
out of routing traces. Telegram uses the same ID order for ranked choices and appends off-chain choices in
their existing provider order. Usage snapshots are queried once per credential binding. DeepSeek traces with
alias data are shown per alias and shared estimates or coverage caveats appear once.

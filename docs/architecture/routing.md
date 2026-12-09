Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Job routing (which provider and account runs background work)

A global destination order for background work and Telegram chat fallback. Background kinds also have
starting defaults. The owner sets routing in Telegram.
Agents can propose changes for the owner to approve. Setup and usage: [docs/setup/routing.md](../setup/routing.md).

```mermaid
flowchart LR
  own["owner: /routes set email deepseek"] --> lam["wake-bot Lambda<br/>routes.py signs it"]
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

Outside the chain: a correspondent's reply resumed with
Resume Conversation (its conversation's own agent and account), a queued dev job, a Retry (root's signed copy),
PR sync jobs, failed-job investigations and decision turns. Routing changes only which provider and account run
the job: mail archiving, senders, recipients and where replies are delivered stay as they are.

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

The chain key is optional. An absent key preserves legacy routing. An empty list disables global fallback.
Legacy `{"agent", "account"}` rules still load. Claude and Codex resolve to their built-in reference where the
binding matches. Unqualified DeepSeek follows its host alias setting and resolves to the corresponding
reference. Legacy DeepSeek `personal` maps to its single credential binding. Defaults can store exact IDs and
an optional `mode`. The chat rule stores only the mode and change metadata.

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

`job_routes.plan()` turns one snapshot of the rules into candidates. The default goes first.
`down` uses ranks below it, `top` restarts at the head and skips the starting ID, and `none` supplies zero
fallback candidates. An explicit `down` on an off-list default has no lower ranks. A stored rule with no
mode uses `down` when ranked and `top` when off-list. A nonempty chain supplies the start when there is no
default. An empty chain supplies only the primary route with its saved account requirement. An unset chain
preserves strict per-kind defaults and the existing same-account fallback for unrouted work.

A saved explicit agent or account constrains attempts. An inherited chat account can be replaced by the
destination's own binding. A legacy task with a saved alt account retains that restriction. Gateway
destinations declare a single credential binding in their provider capability, independent of their CLI config
directory. The `personal` sentinel is used by existing adapter calls. It is omitted from display and route
trace metadata for gateway destinations.

Each selection includes frozen `AttemptSettings`. The handoff resolves and validates the alias and
passes it to `provider_chat` as `RA_MODEL` for that process. Named profiles supply execution defaults.
Ordered primary routes that use the host's DeepSeek default resolve it before dispatch. Parked
conversations keep their model and profile selection. Dev jobs sign the selected provider and account
before queuing. DeepSeek declares `DEV_JOBS=no`.

The resolver checks availability, login, account constraints and workload support before dispatch.
Fresh scheduled tasks, follow-ups and email turns share an ordered dispatcher. It advances on a verified
startup failure or terminal authentication, quota or capacity rejection before any tool or task output.
Claude accepts personal and Team quota messages, structured `usage_limit_reached` errors, and terminal
errors corroborated by a rejected rate-limit status. It requires one terminal result and allows an
idle session status on either side of it. Tool calls, hook or task activity, interrupted terminal
reasons, assistant output beyond provider rejection messages, and positive output-token counts block
replay. Server tool counts in total or per-model usage also block replay, even without separate tool events.
Codex, Local and DeepSeek require a recognized provider rejection in Codex's terminal
`turn.failed` event. A 503 needs explicit capacity or pre-call rejection evidence for unattended replay.
Stderr alone, an incomplete stream, timeouts and task failures stop the route.
For scheduled work, the dispatcher checks for a durable cancellation intent after a retryable failure
and again after the next route's preflight, before sending its prompt. An unavailable read stops replay.
The cancellation handler stores the intent before stopping the schedule. A failed write leaves the schedule in
place. If Scheduler fails, the intent still blocks replay for the affected run and the owner can retry
cancellation. An attempt already running can still finish.
[Claude CLI event types](https://code.claude.com/docs/en/agent-sdk/typescript),
[Codex 0.173.0 error formats](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/protocol/src/error.rs)

Dev jobs only switch during preflight, before signing and queuing. For ordered local dev routes, `/routes`
and the queue share a check that reads the gateway client configuration for the selected alias without waking
the GPU. Dev jobs also use an explicit live quota refusal when the provider reports one. Cached snapshots and
usage-request failures leave quota eligibility unknown. Resumed mail and Retry taps use their recorded routes.

Telegram starts each message on the selected conversation's route, including for a resumed session. With a
configured chain, it uses the same fallback order and safe retry signals, with `down` as the default mode.
Preflight failures and verified capacity rejections advance automatically. Quota rejections offer a
Continue button bound to the stalled message and exact destination ID. The remaining IDs are consumed in
order across attempts. Replying to a parked conversation checks its saved destination before applying the
chat fallback mode. Each fallback switch parks the previous conversation and starts a new session. History,
summaries, reply quotes and reaction excerpts only travel between matching account bindings. A switch to
another binding receives the owner's new message and attachments. The return command names the original selection.
When the chain is unset, the bridge uses its legacy `agent_settings.chat_fallback` handoff.

`route.resolve` records mode, candidate ID, provider, optional account, requested and effective alias, position,
sources, a fixed reason and outcome. Attempts share the turn's trace ID.
`route.claude_rejection` records the event shapes for unverified Claude failures in the same daily trace
file, including after an abnormal CLI exit. It includes the attempt ID, exit code, event types and
subtypes, rate-limit status and reset timestamp, terminal reason and API error codes, the result's
error flag, recognized rejection phrases, server tool activity, and counts of tool-use and assistant text blocks.
The adapter flushes redacted summaries to a temporary file as events arrive. If the bridge stops the
process group on timeout, it records the flushed rows as `route.provider_timeout` under the same trace
and attempt IDs.
Message contents, tool payloads, and the rest of the result text are omitted.
`route.exhausted` records exhausted plans. Prompts, replies and credentials stay
out of routing traces. Telegram uses the same ID order for ranked choices and appends off-chain choices in
their existing provider order. Usage snapshots are queried once per credential binding. DeepSeek traces with
alias data are shown per alias and shared estimates or coverage caveats appear once.

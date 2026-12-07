Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Job routing (which provider and account runs background work)

A global destination order and per-kind starting defaults for background work. The owner sets them in Telegram.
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
```

#### Kinds

- `email`: fresh email turns: the owner's own email to the bot, a forward with a note and a Bcc'd `Bot:` note
  (lib/chat/mail_turns.py), and a correspondent's email the owner opens as a new conversation (Process).
- `task`: scheduled tasks; `followup`: follow-ups (lib/chat/unattended_turn.py `run_task`).
- `dev`: new dev jobs (`agent-dev start`, also with `--continue`).

Not routed: chat conversations (each chat picks its own with `/new`), a correspondent's reply resumed with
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
 "rules": {"email": {"ref": "deepseek-pro", "changed": 1765100000,
                     "by": "telegram:42", "via": "command"}}}
```

The chain key is optional. An absent key preserves legacy routing. An empty list disables global fallback.
Legacy `{"agent", "account"}` rules still load. Claude and Codex resolve to their built-in reference where the
binding matches. Unqualified DeepSeek follows its host alias setting and resolves to the corresponding
reference. Legacy DeepSeek `personal` maps to its single credential binding. New defaults can store exact IDs.

#### Changing the rules

The wake bot signs owner commands (`ra-routes-command/v1`) and queues them to `ra-routes --approval`. The
host checks signature, expiry, nonce and order. An agent proposal uses the existing Approve and Discard
flow (`ra-routes-proposal/v1`). For a chain proposal the exact old and new order is part of the signed preview.
If the order has since changed, the tap is refused. Root continues to refuse proposals from email, scheduled,
follow-up and failed-job turns, and from detached processes. The root tool and wake bot record changes via the
existing activity log.

#### Resolution and dispatch

`ra_common.destinations.Ref` identifies a destination independently from its label or execution tuple.
`destinations.resolve()` accepts a registry supplied by trusted code. Built-ins are the only entries registered
in production today. Future named entries may share a provider, binding and alias. The ranking, matching and
suffix use their IDs. Unknown IDs keep their persisted position and produce a visible skip.

`job_routes.plan()` turns one snapshot of the rules into candidates. A ranked default starts at its own
position and can only advance down the chain. Off-list defaults get the whole chain after their first attempt.
A nonempty chain supplies the start when there is no default. An empty chain supplies only the primary route
with its saved account requirement. An unset chain preserves strict per-kind defaults and the existing same-account fallback for
unrouted work.

A saved explicit agent or account constrains attempts. An inherited chat account can be replaced by the
destination's own binding. A legacy task with a saved alt account retains that restriction. Gateway
destinations declare a single credential binding in their provider capability, independent of their CLI config
directory. The `personal` sentinel is used by existing adapter calls. It is omitted from display and route
trace metadata for gateway destinations.

Each selection includes frozen `AttemptSettings`. The current handoff resolves and validates the alias and
passes it to `provider_chat` as `RA_MODEL` for that process. Future settings can extend that handoff with
destination defaults, per-task overrides and capability and host-policy bounds. There is no profile store or
task-settings UI. Ordered primary routes that use the host's DeepSeek default resolve it before dispatch.
Parked conversations save the actual alias. Dev jobs sign the selected provider and account
before queuing. Dev-job dispatch does not support DeepSeek.

The resolver checks availability, login, account constraints and workload support before dispatch. After
dispatch, the ordered chat runners can retry an adapter's verified preflight failure or quota or capacity
rejection before any tool or task output. The pinned Codex CLI's `turn.failed` event carries message text.
Ordered retries require a recognized provider rejection in that terminal event. Generic events and stderr
alone stop the route, as do timeouts, ambiguous errors, task failures and refusals.
[Codex 0.173.0 error formats](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/protocol/src/error.rs)

Dev jobs only switch during preflight, before signing and queuing. For ordered local dev routes, `/routes`
and the queue share a check that reads the gateway client configuration for the selected alias without waking
the GPU. Dev jobs also use an explicit live quota refusal when the provider reports one. Cached snapshots and
usage-request failures leave quota eligibility unknown. Normal chat switching, resumed mail and Retry taps
use their existing recorded routes.

`route.resolve` records candidate ID, provider, optional account, requested and effective alias, position,
sources, reason and outcome. `route.exhausted` records exhausted plans. Prompts, replies and credentials stay
out of routing traces. Telegram uses the same ID order for ranked choices and appends off-chain choices in
their existing provider order. Usage snapshots are queried once per credential binding. DeepSeek traces with
alias data are shown per alias and shared estimates or coverage caveats appear once.

Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Job routing (which provider and account runs background work)

Persistent rules that send each kind of background work to one provider and account, e.g. fresh email turns to
`deepseek`. Set by the owner in Telegram (`/routes`); an agent can only propose a change, which the owner approves
with a tap. Setup and usage: [docs/setup/routing.md](../setup/routing.md).

```mermaid
flowchart LR
  own["owner: /routes set email deepseek"] --> lam["wake-bot Lambda<br/>routes.py signs it"]
  ag["agent: sudo ra-routes propose"] -->|"Approve / Discard card"| lam
  lam -->|"routes_approval (SQS)"| br["chat bridge<br/>email_relay"]
  br -->|"sudo -n ra-routes --approval"| root["ra-routes (root)<br/>checks, writes"]
  root --> file[("/srv/agent/routing/routes.json<br/>root 0644")]
  file --> res["lib/job_routes.py resolve()"]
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

```
{"v": 1, "changed": 1765100000,
 "rules": {"email": {"agent": "deepseek", "account": "main", "changed": 1765100000,
                     "by": "telegram:42", "via": "command"}}}
```

#### Changing the rules

- `/routes set KIND AGENT [ACCOUNT]`, `/routes reset KIND|all` (wake-bot `routes.py`): only the owner
  (`email_approval.is_owner`). The Lambda signs the command with the approval key in its own domain
  (`ra-routes-command/v1`) and queues `{"routes_approval": …}` for the host (waking it). The bridge hands it to
  `sudo -n ra-routes --approval`: signature, expiry, nonce used once, newer than the last change (`iat`), and the
  agent must support that kind of work. A typed command is its own confirmation, like `/homeline on`.
- `sudo ra-routes propose KIND AGENT [ACCOUNT]` / `propose KIND --reset` (an agent, when the owner asks for it in
  chat): root freezes the request and the Lambda shows a byte-exact preview with Approve / Discard (email_approval
  KINDS `"routes"`, domain `ra-routes-proposal/v1`). Only the owner's Approve under that preview changes the rule.
  At most 3 waiting, 10 a day, 1 hour to tap.
- Turn provenance: root refuses a proposal from a turn it recorded as started by email (`mail`, `peer_mail`), a
  scheduled task (`task`), a follow-up (`followup`) or a failed job's investigation (`jobfail`), and from a process
  detached from its turn ([read-only turns](dev-jobs.md#read-only-turns); `mail` and `task` are recorded for this, and
  restrict nothing else). Plain chat turns, decision turns and the owner's SSM shell may propose.
- Support checks (`routes.support_problem`, from the provider's own provider.sh lines): it must implement
  `provider_chat`, `work` needs `ACCOUNT_ENV`, `dev` is refused for `DEV_JOBS=no` (deepseek: no dev jobs, per its
  docs). Checked when the rule is set and again when a job runs.

#### Resolution (`lib/job_routes.py resolve()`)

Each field on its own:

- agent: the job's explicit agent, else the rule's agent, else the default agent.
- account: the job's explicit account, else the rule's account when the agent is the rule's, else the default
  (personal for email; the task's inherited account; `RA_ACCOUNT` for agent-dev).

Explicit means: a task created with `--agent X` (not `auto`), a task whose `account_source` is `explicit`
(`agent-tasks --account`), `agent-dev --agent` / `--account`. Tasks record `account_source` since this change
(`explicit` or `inherited`; `/at` and `/every` are `inherited`). Older tasks have none: their stored account (absent =
personal) is kept as if explicit, because nothing says where it came from. Their agent `auto` still follows a rule.

A selection with any field from a rule is strict: before the run, `problem()` checks the provider is installed and
chat-capable, supports the kind and account, and is logged in or ready (`provider_status`); any of those fails is a
"❌ Not run" (tasks also get their failure email) with the rule named, or `agent-dev` refuses to queue. During
the run a usage limit or an unavailable model is a "❌ Not run" too: no fallback to another provider or account.
Without a rule, nothing changes: the default agent, the same account rules and the same-account fallback as before.

#### What's recorded

- Dev jobs: `job["agent"]`, `job["account"]` (as before) and `job["selection"]` (`{"agent": explicit|route|default,
  "account": …}`), all signed by root with the job; queued jobs and Retries never re-read the rules.
- Traces ([tracing](tracing.md)): `route.resolve` per routable job (kind, agent, account, sources, strict, outcome),
  `route.fallback` when a strict run's fallback was skipped, `route.status` for `/routes`, root's `routes.*` for
  every list, proposal, command, tap and change. The turn event itself has the provider and account that ran.
- Activity log ([activity-log](activity-log.md)): source `routes`: the Lambda's set / reset (approved, refused,
  failed), the proposal (`request` proposed), the tap (approve / discard) and root's change (`set` / `reset` done).
- Replies: a turn on a non-default agent or account is labeled as always (`[deepseek] …`).

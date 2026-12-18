# remote-agent: highlights

A short, human-readable introduction to this project: what it is, why it's interesting, and how to talk
about it. The [README](../README.md) is the operator's manual and [ARCHITECTURE.md](ARCHITECTURE.md) the
full design; this page is the overview.

*Numbers as of 2026-12-09.*

## In one sentence

A personal AI assistant that lives on a small AWS server, takes instructions from my phone over Telegram,
and can act in the real world (email, calendar, Drive, GitHub, my own apps), with every outward action
waiting for my tap.

## The problem

Coding agents (Claude Code, Codex) are very capable, but they live in a terminal on a laptop. I wanted
the same agent to be:

- **Always reachable**: from my phone, while walking, at 3 a.m. on a schedule.
- **Useful beyond code**: read a forwarded booking, draft an email, put a dentist appointment in my
  calendar, find award flights, track my spending.
- **Safe to give real access to**: an agent that reads web pages and emails is a prompt-injection target.
  It must not be able to send, share, delete or deploy anything on its own.
- **Cheap**: a few dollars a month, not an always-on GPU box.

## What it does (user's view)

- **Chat from Telegram** with an agent that has a full Linux box, my repos and persistent memory. Photos
  and files work; topic groups (dev, maintenance, learning, reminders) keep conversations apart.
- **Scheduled tasks in plain words**: "every weekday at 9, …", "remind me Saturday at 2 pm". The agent
  creates the schedule; it only becomes active after I tap Confirm.
- **Email, Calendar, Drive**: send me reports, draft mail to others (I tap Send), read emails I forward
  to it, read my calendar and propose changes (I tap Approve), file documents in Drive (shares wait for me).
- **Travel and life tools** through shared MCP servers: award seat search, Google Flights and Google
  Hotels cash prices, a credit-card forum.
- **A browser that escalates when a site blocks bots**: headless Chromium first, then a full Chrome on a
  virtual display, then my home connection, and last a separate agent Chrome on my laptop that only works
  while I switch it on. A per-site memory remembers which level worked.
- **Talking to other agents by email**: registered peers (an external AI secretary, say) can mail the bot.
  Only mail Google verifies as theirs gets a card, I tap Process before the agent reads it, every reply
  waits for my Send, and a thread pauses itself after six round trips a day so two agents can't loop.
- **Background dev jobs**: "add X to repo Y" becomes a PR written by a dev agent and reviewed by a second
  agent, without blocking the chat. Two jobs run at once when the files they touch don't overlap. I review
  and merge.
- **Deploy from the phone**: `/deploy` builds the commit I pick in CodeBuild, with automatic rollback if
  the host doesn't come back healthy.
- **Self-maintenance**: every night, agents review the system (security, simplifications, observability
  gaps, yesterday's logs) and send me a short report with at most a few suggestions.
- **Continuity**: if Claude hits its usage limit mid-conversation, the chat can continue on Codex. When
  Telegram nudges me about a long conversation, I can start a new one and bring a short summary with me.

## Architecture in 30 seconds

```mermaid
flowchart LR
  phone["Phone<br/>Telegram"] --> tg["Telegram API"]
  tg -->|webhook| lambda["Lambda<br/>wake bot"]
  lambda -->|start EC2| host
  lambda --> sqs[("SQS")]
  sched["EventBridge<br/>Scheduler"] --> lambda
  sqs --> bridge
  subgraph host["EC2 (no inbound ports)"]
    bridge["chat bridge"] --> agent["Claude Code / Codex"]
    agent -->|sudo, narrow| tools["ra-email · ra-calendar · ra-drive<br/>ra-repo · ra-app · ra-github"]
    agent --> mcp["shared MCP servers"]
  end
  tools -->|approval card| tg
```

- **Serverless front door, sleepy server**: Telegram talks to a Lambda. The EC2 host powers itself off
  when idle and the Lambda wakes it when a message or scheduled task arrives. Typical cost is single-digit
  dollars a month of AWS plus the Claude subscription. Pay-as-you-go model calls are billed separately.
- **No inbound ports, no SSH**: the host only makes outbound connections; admin is through AWS SSM.
- **Everything is code**: Terraform for AWS, one host bundle deployed through S3 + SSM, about 110k lines
  of Python/shell/Terraform and ~3,100 Python tests.

## Engineering highlights

### 1. Human-in-the-loop by construction, not by prompt

The agent runs as an unprivileged user. Anything that leaves the machine goes through a small set of
root-owned commands (`ra-email`, `ra-drive`, `ra-calendar`, `ra-repo`, `ra-app`, …) that hold the real
credentials. Those commands **can't** complete risky actions themselves: they store a request and send me a
Telegram card (Send / Share / Approve / Create / Confirm). Only my tap, verified as coming from me, makes it
happen. The agent never sees the tokens, and nothing it writes can approve its own request.

Talking point: "I don't trust the model to behave; I make misbehaviour impossible and keep the human
on the irreversible step."

### 2. Treating every input as untrusted

Web pages, forwarded emails, calendar invites, GitHub comments and MCP results are all wrapped and labelled
as untrusted data. Forwarded mail is only shown if Google verified it really came from me (DKIM/DMARC).
Third-party GitHub code only runs in a network-restricted sandbox after a review step. Apps that need real
secrets (bank sync) run as their own user from a commit I approved, so the agent can develop them but can't
read their secrets. Each such app can also be limited to a short list of hosts it may reach (its bank
API, say), so even approved code or a compromised dependency can't send data anywhere else.

### 3. Agents building the system that runs them

Most of this repo was written by agents through the dev-job loop: a dev agent makes the change on a branch,
a reviewer agent reviews it, they iterate up to three rounds, and a PR lands for me. In a little over two
weeks, main reached **675 commits and 224 merged PRs**, with roughly 64% of commits authored by the agent
identity. My role became product owner and reviewer: deciding what to build, reviewing PRs, approving
deploys.

Things I had to build to make that work: automatic sync with main when PRs conflict, one sync card at a
time in PR order, file-scope leases so two jobs can run in parallel without colliding, a validate run on
each clean PR before I merge (every CI run is recorded per PR), a pre-push guard against accidental pushes
to main, and deploys with auto-rollback.

Grading review findings is code, not model mood. In five days, reviewers rated about half of 432
findings must-fix. Now the reviewer reports facts for each finding (what goes wrong, what has to happen
first) and code maps them to a severity through a written [review policy](REVIEW-POLICY.md). A rare race
is a follow-up; a duplicate email is a blocker.

### 4. Observability for agents, not just for me

Every turn, tool call, approval and refusal is traced (metadata only, never message text) and written to an
activity log the agent can query ("did my tap go through?", "was it sent?"). The traces load into
DuckDB for metrics. A nightly review checks that new features actually emit traces.

### 5. Provider- and platform-neutral, down to a self-hosted model

The host runs Claude Code by default and Codex as fallback; memory, skills, MCP servers and instructions are
written so any agent CLI can use them. Switching provider is a config change.

Work runs on named profiles: an agent plus an account, like `claude-main` or `deepseek-pro` (DeepSeek
runs through the Codex CLI and the model gateway). A scheduled task, email turn or dev job starts on its
own pin, else its kind's default, else the top of one global fallback chain. It moves down the chain only
after a verified refusal (quota, capacity, login) before any tool ran or output was produced, so nothing
runs twice. Chats switch profile with `/new`. [Job routing](setup/routing.md)

Telegram is one chat channel behind a [channel layer](architecture/chat-channels.md). A Slack pilot
answers only my @mentions in allowlisted internal channels, with a text-only model and no tools, as a
separate service whose throwaway user can't see the agent's home. A root-owned
[per-install file](architecture/instance-switches.md) switches chat channels, shared MCP servers, the
personal vault and the memory backup on or off: a step toward a box someone else can run. The channel
and MCP switches are live; the vault and memory ones are merged and wait for a deploy.

The same design reaches a model I host myself: an on-demand AWS GPU box running vLLM (stops after 10 idle
minutes, capped at 4 hours a day), a LiteLLM gateway that hides it behind model aliases and traces every
call, and a "local" provider that falls back to Claude when the box isn't available. An eval harness
replays fixed real-world turns through each model and compares quality, latency and cost. It is off by
default; the first real chat turn on the self-hosted model (a 27B open-weight model on a single L4 GPU)
worked on 2026-12-05.

## Through an analytics engineer's eyes

My day job is analytics engineering. This isn't a data project, but the habits show up all over it,
and they're a big part of why it feels good to use:

- **Trace everything, as events.** Every turn, tool call, approval, refusal and deploy becomes an event
  with a trace id that follows the request across Lambda, bridge, agent and root tools. When something odd
  happens, I (or the agent) query what happened instead of guessing.
- **One schema, one writer.** The activity log has one event schema and one helper per writer. The Lambda
  keeps a byte-identical copy of the schema, and a test fails if the two drift apart. It works like a data
  contract between two systems.
- **A real modelling layer.** Raw JSONL traces go through layered SQL models (staging, facts, marts) on DuckDB,
  with data checks after every build. The `report` summary (last 7 days
  by default) shows token use and latency by workload. I can query the same models to see where a dev
  job spent its time.
- **Privacy by design.** Traces store metadata only (names, counts, durations, fixed reason codes), never
  message text. Content stays in the agent's own transcripts, joined by session id when needed.
- **Data quality checks on the system itself.** A weekly report compares expected scheduled runs with what
  the traces show (ok / failed / missing). The nightly review checks "observability coverage": any new
  feature that doesn't emit its events gets flagged, like a failing data test.
- **The payoff is UX.** Because everything is recorded, the assistant can answer "did my tap go through?",
  "was that email sent?" or "why did last night's job fail?" from facts.

## Lessons learned

- **Agents trust the brief.** One PR broke the whole mail pipeline because my task description stated how
  Gmail labels work, and it was wrong for my setup. The dev agent built on that, its tests faked Gmail the
  same way, and the reviewer checked the code against the same brief. Fix: briefs mark external behaviour as
  an assumption, filters need a "real input still gets through" test, and pipelines get one live check
  after deploy.
- **A fallback chain of one is no fallback.** One morning every scheduled run (8 of 8) failed on a usage
  limit: each task's route had only one profile, so nothing could move on. That pushed fallback into the
  routing itself: verified quota refusals replay on the next profile.
- **Serial queues hide slowness.** Dev jobs looked slow; the real cause was a wait loop that matched its
  own process, using 20 of 27 minutes. Measure before adding parallelism.
- **Conflicts are the real cost of many agents.** When every PR touches the same files, each merge
  conflicts with the next one. Splitting the hotspot modules and syncing PRs in order did more than adding
  workers.
- **Experiment before escalating.** I ran the same blocked sites through three browser setups. A headed
  Chrome got through two bot checks the headless one failed; sites that block by IP stayed blocked
  whatever the browser. So: better browser for fingerprint checks, another network path for IP blocks.
- **A small model shows how big the harness is.** The first self-hosted test failed before the model said
  a word: the agent CLI's own instructions and tool list were bigger than the context the GPU could hold.
  The fix was a lean prompt profile for small models plus an fp8 KV cache, not a bigger GPU.

## How to talk about it

**30 seconds**
"I built a personal AI assistant that runs on a small AWS server and I talk to it from Telegram. It
handles email, calendar, files, travel searches and coding work in my repos. The interesting part is
safety: it can draft and propose anything, but every action that leaves the box waits for my tap,
and it never holds the credentials. Most of the code was written by agents themselves through a
dev-and-review loop, with me as reviewer."

**2 minutes**: add the architecture (Lambda front door, sleeping EC2, a few dollars a month), the
approval-card pattern, the dev-job loop with numbers, and one lesson (the mail pipeline incident).

**Deep dives, if asked**
- Security model: privilege separation via narrow sudo commands, approval cards, untrusted-data labelling,
  sandbox for third-party code, IAM explicit denies.
- Agent engineering: dev ⇄ reviewer loop, conflict handling, concurrency, code-graded reviews, profile
  routing, self-hosted model with an eval harness.
- Operations: idle stop and wake, deploy with rollback, tracing and nightly self-review.

## Where to look

- [ARCHITECTURE.md](ARCHITECTURE.md): full design, diagrams, security boundaries, cost
- [README.md](../README.md): setup and every feature in detail
- [MCP.md](MCP.md): the shared tool servers
- [STYLE.md](STYLE.md): how the assistant writes to me

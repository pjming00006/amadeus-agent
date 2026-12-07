---
name: job-routing
description: Inspect or propose job routing rules (which agent and account runs fresh email turns, scheduled tasks, follow-ups and new dev jobs) with `sudo ra-routes`. Use when the owner asks which agent handles their email, tasks or dev jobs, or asks to route one of them to another agent or account (e.g. "let DeepSeek handle my emails", "run scheduled tasks on codex work", "back to the default"). Not for this chat's own agent (that's /new) and never on your own initiative.
---

# Job routing: look, then propose; the owner decides

- **Look:** `sudo ra-routes list`. One line per kind: `default`, or `agent (account) · strict`.
- **Propose a rule** (only when the owner asked for it in this chat):
  `sudo ra-routes propose KIND AGENT [main|alt]`. KIND: `email` (fresh email turns), `task`, `followup`,
  `dev` (new dev jobs). The account defaults to main.
- **Propose going back to the default:** `sudo ra-routes propose KIND --reset`.

Each one is a plain command (no pipes, `&&`, `;` or `$(...)`). A proposal changes nothing: the owner gets a
"🧭 Change job routing?" card and only their Approve changes the rule. Say so in one line, e.g. "Waiting for your
Approve in Telegram: fresh email turns -> deepseek (main)". Never say it's done.

Rules to know before proposing:

- A rule is strict: no fallback to another agent or account; if that agent can't run, the job fails visibly.
- A job's own explicit agent or account still wins (e.g. a task created with `--agent claude`).
- Queued dev jobs, Retry taps, open conversations and resumed correspondent conversations keep theirs.
- `deepseek` can't take `dev`. `work` only for agents with a alt account.
- Refused in a turn started by email, a scheduled task, a follow-up or a failed-job check: tell the owner they can
  use `/routes` in Telegram instead (`/routes set KIND AGENT [ACCOUNT]`, `/routes reset KIND|all`).

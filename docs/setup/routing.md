## Job routing (/routes)

Pick which agent and account runs each kind of background work. Unset kinds keep today's behaviour. How it works:
[docs/architecture/routing.md](../architecture/routing.md).

Kinds:

- `email`: fresh email turns (your own email to the bot, a forward with a note, a Bcc'd `Bot:` note, and a
  correspondent's email you open as a new conversation).
- `task`: scheduled tasks. `followup`: follow-ups.
- `dev`: new dev jobs.

In Telegram:

- `/routes`: the rules and whether each can run now (the host must be running).
- `/routes set email deepseek`: fresh email turns run on `deepseek (main)`. Add `work` for the alt account.
- `/routes reset email` (or `/routes reset all`): back to the default agent, with its usage-limit fallback.

Only you can set or reset. The bot confirms with `🧭 Routing set` or `🧭 Routing reset`.

Ask the agent in chat ("route scheduled tasks to codex"): it runs `sudo ra-routes propose task codex` and you get a
`🧭 Change job routing?` card with Approve / Discard. Nothing changes until you tap Approve. An agent turn started
by email, a scheduled task, a follow-up or a failed-job check can't even propose.

What a rule does:

- Strict: the job runs on exactly that agent and account. If it can't (not installed, not logged in or ready,
  usage limit, no such account, not allowed for that kind), you get `❌ Not run` with the rule named. It never
  falls back to another agent or account.
- A job's own choice wins, field by field: a task created with `--agent claude` keeps claude; `agent-tasks
  --account alt` or `agent-dev --account alt` keeps work. Tasks created before this change keep their stored
  account; their `auto` agent follows the rule.
- Already queued dev jobs, Retry taps, open conversations and a correspondent's resumed conversation keep the agent
  and account they have.
- Only the agent and account change. Mail archiving, who sends mail and where replies go stay the same.
- `deepseek` can't take `dev` (no dev jobs on it).

The rules live in `/srv/agent/routing/routes.json` on the data volume: they survive restarts, deploys and
`make stop`/`start`. On the host, `sudo ra-routes list` shows them.

### Smoke test after deploy

Harmless: one email from you, one cheap DeepSeek turn, nothing sent to anyone else. Needs `model_gateway = on` and
the DeepSeek key (`/agent` lists `deepseek` as ready).

1. Telegram: `/routes` shows every kind as `default`.
2. `/routes set email deepseek`. Expect `🧭 Routing set` · `Runs on: deepseek (main)`. `/routes` shows
   `Fresh email turns: deepseek (main) · strict · ready`.
3. From your own address, email the bot: subject `routing smoke test`, body `Reply with the word ok. Do nothing
   else.`
4. Within a few minutes: `📨 Email from you`, and a reply starting with `[deepseek]`.
5. On the host (`make shell`), check the trace: `grep -h route.resolve /srv/agent/traces/turns/*.jsonl | tail -1`
   shows `"kind":"email","agent":"deepseek"` and `"strict":true`.
6. Optional strict check: `/routes set email codex work` while codex has no alt login. The next email gives
   `❌ Not run` naming the rule, and no other agent answers.
7. `/routes reset email` (or keep the rule). Expect `🧭 Routing reset`.

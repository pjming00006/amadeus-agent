## Job routing (/routes)

Use one order for fresh email turns, scheduled tasks, follow-ups and new dev jobs. Per-kind defaults set the
starting point. [Routing architecture](../architecture/routing.md)

- `/routes` shows the order, each kind's starting destination, and reasons a destination may be unavailable.
- `/routes set chain claude-alt deepseek-flash deepseek-pro codex-main` saves those destinations in that order.
  Other IDs are `codex-alt`, `claude-main` and `local`. Leave out any destination you want to omit.
- `/routes set chain empty` removes all global fallback candidates. A per-kind default or the host default can still
  run first. `/routes reset chain` restores legacy routing.
- `/routes set email deepseek pro` sets an exact alias. `/routes set email deepseek` follows the host's DeepSeek
  setting. `/routes set task codex work` selects the alt login. Destination IDs also work as per-kind defaults.
- `/routes reset task` clears one default. `/routes reset all` clears all four defaults and keeps the global order.

The kinds are `email`, `task`, `followup` and `dev`. A ranked default starts at its rank and continues down the
list. An off-list default runs first, then the chain starts at the top. With no default, the chain starts at the
top. Jobs keep any explicit agent or login requirement. DeepSeek uses the gateway's own binding. Flash and Pro
can run email, tasks and follow-ups. Dev jobs skip them before queuing.

Only the owner can set or reset routing. An agent can use `sudo ra-routes propose chain ID …`,
`sudo ra-routes propose chain empty` or `sudo ra-routes propose chain --reset`. The approval card shows the
before and after order. Changes wait for the owner's Approve tap. Agents can also propose a per-kind default
with `sudo ra-routes propose task codex work` or reset it with `sudo ra-routes propose task --reset`.

`/agent` and `/usage` list ranked destinations first and mark the current conversation. Off-chain choices are
unranked. Group usage keeps quota data scoped to the group's current login. `/new` keeps its conversation
switching behavior. Open conversations, resumed email replies, queued dev jobs and dev-job Retry taps keep
their recorded route.

### Smoke test after deploy

With isolated routing state and a test bot, set a chain that has an unavailable login before a ready destination.
Check `/routes`, `/agent`, and `/usage` before and after via commands and the group Usage button. Use a synthetic
task and fresh email that only reply with a word. Confirm the skipped candidate and exact alias in
`route.resolve` traces. Repeat with a rank-two default, an explicit work task, and an empty chain. Replay a
fixture of a provider failure after a tool event and confirm that no second provider runs. Check that a new dev
job skips DeepSeek before queuing and a Retry keeps the signed job's route. On production, read-only checks are
`/routes`, `/agent` and `/usage`.

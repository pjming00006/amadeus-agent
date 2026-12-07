## Job routing (/routes)

Use one order for fresh email turns, scheduled tasks, follow-ups, new dev jobs and Telegram chat fallback.
Per-kind defaults set the starting point for background work. [Routing architecture](../architecture/routing.md)

- `/routes` shows the order, each kind's fallback mode and starting destination, and reasons a destination may
  be unavailable.
- `/routes set chain claude-alt deepseek-flash deepseek-pro codex-main` saves those destinations in that order.
  Other IDs are `codex-alt`, `claude-main` and `local`. Leave out any destination you want to omit.
- `/routes set chain empty` removes all global fallback candidates. A per-kind default or the host default can still
  run first. `/routes reset chain` restores legacy routing.
- `/routes set email deepseek-pro top` starts with DeepSeek Pro and goes to the top if Pro can't run.
  The shorthand `deepseek pro` also works. Plain `deepseek` follows the host's DeepSeek setting.
- `/routes set task codex work none` uses the Codex alt login and fails visibly if it can't run.
- `/routes reset task` clears one default. `/routes reset all` clears the background defaults and chat mode
  and keeps the global order.

The background kinds are `email`, `task`, `followup` and `dev`. Set one with
`/routes set KIND DESTINATION [down|top|none]`.

- **`down`** continues below the starting destination. A destination outside the chain has no lower ranks.
- **`top`** tries the starting destination first and then reads the chain from the top, skipping IDs
  already tried.
- **`none`** tries only the starting destination.

For older rules and commands that omit the mode, a ranked default uses `down` and an off-list default uses
`top`. With no per-kind default, jobs start at the top of the chain. Jobs keep any explicit agent or login
requirement. DeepSeek uses the gateway's own binding. Dev jobs skip DeepSeek before queuing.

### Telegram chat fallback

`/routes set chat top`, `/routes set chat down` and `/routes set chat none` set the fallback mode for all
Telegram chats on this host. Each conversation starts with its selected destination.
`/routes reset chat` restores `down`. With the chain unset, chats use
`agent_settings.chat_fallback` as before. An empty chain supplies zero fallback destinations.

The bot offers Continue and Wait on a verified usage limit. It switches automatically after a verified
preflight failure or capacity rejection. It stops if the provider may have produced output or run a tool.
The new conversation receives earlier history, summaries, reply quotes and reaction excerpts only when its
account matches. Each switch names the destination and gives the `/new` command to return to the original selection.

Only the owner can set or reset routing. An agent can use `sudo ra-routes propose KIND DESTINATION [down|top|none]`
or `sudo ra-routes propose chat top`. Use `sudo ra-routes propose KIND --reset` to reset a rule.
For the order, use `sudo ra-routes propose chain ID …`, `sudo ra-routes propose chain empty` or
`sudo ra-routes propose chain --reset`. The card previews the change and waits for the owner's Approve tap.

`/agent` and `/usage` list ranked destinations first and mark the current conversation. Off-chain choices are
unranked. Group usage keeps quota data scoped to the group's current login. `/new` keeps its conversation
switching behavior. Parked chats resume on their recorded route. Resumed email replies, queued dev jobs and
dev-job Retry taps also keep their recorded route.

### Smoke test after deploy

With isolated routing state and a test bot, set a chain that has an unavailable login before a ready destination.
Check `/routes`, `/agent`, and `/usage` before and after via commands and the group Usage button. Use a synthetic
task and fresh email that only reply with a word. Confirm the skipped candidate and exact alias in
`route.resolve` traces. Repeat with a rank-two default and each mode, an explicit work task, and an empty
chain. For chat, replay a quota rejection and tap Continue. Check the selected destination, history
isolation across logins and return command. Reply to a parked work conversation with its login unavailable.
Check that `none` stops there and `top` follows the chain without sharing the work reply quote. Replay a
failure after a tool event and confirm that no second
provider runs. Reset the chain and check the legacy chat handoff. Check that a new dev job skips DeepSeek
before queuing and a Retry keeps the signed job's route. On production, read-only checks are `/routes`,
`/agent` and `/usage`.

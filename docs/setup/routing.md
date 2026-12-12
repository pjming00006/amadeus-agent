## Job routing (/routes)

Fresh email turns, scheduled tasks, follow-ups and dev jobs start on an item pin, then the kind default,
then the first profile in the global chain. A chat supplies the delivery address. Its profile stays
with the conversation.

- `/routes` shows the defaults, order and readiness.
- `/routes set task codex-alt none` sets the task default and stops on a refusal from the start profile.
- `/routes set email pro top` uses the name `pro` after you rename a profile.
- `/routes set chain claude-alt deepseek-flash codex-main` sets the order. Names and IDs work here.
- `/routes reset KIND` clears a kind default. `/routes reset chain` or `/routes set chain empty` gives
  background work a one-profile chain containing the host default.

The kinds are `task`, `followup`, `email`, `dev` and `decision`. The `decision` route starts on
`deepseek-flash` with `down` fallback by default. The kind's fallback mode applies to both pins and defaults.
Auto starts at the top and walks the chain.

- `down` (default) continues below the starting profile, or from the top if it's off the chain.
- `top` starts at the top and skips the starting profile.
- `none` stops after the starting profile and reports why.

Fallback requires a refusal before any tools ran or output was produced. Read-only decision turns can
also try the next profile when a provider fails to produce a reply. The owner can set routes directly
or approve an agent's `sudo ra-routes propose KIND PROFILE [down|top|none]` proposal.

`/routes` shows the sandbox level for Codex-family route defaults, built-ins and saved profiles. To change a
profile's level, ask for a sandbox proposal and tap **Approve**. [Sandbox commands](agent-profiles.md#sandbox)

### Chat fallback

Switch with `/new PROFILE`. Set chat fallback with `/routes set chat down|top|none`. The chat
uses the global order when configured. With an unset chain, existing install fallback settings supply
the order. Set an empty chain to give chats no fallback. Parked conversations keep their profile ID.

### Smoke test after deploy

On a test bot, set a chain with an unavailable profile before a ready one. Run a synthetic task and fresh
email that only reply with a word. Check the candidate IDs and refusal in the `route.resolve` trace.
Repeat with a pinned task and each mode, then with the chain unset. Queue a dev job and check its selected
profile. [Routing architecture](../architecture/routing.md)

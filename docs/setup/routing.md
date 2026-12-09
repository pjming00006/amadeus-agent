## Job routing (/routes)

Fresh email turns, scheduled tasks, follow-ups and dev jobs start on an item pin, then the kind default,
then the first profile in the global chain. A chat supplies the delivery address. Its profile stays
with the conversation.

- `/routes` shows the defaults, order and readiness.
- `/routes set task codex-alt none` sets the task default and stops on a refusal from the start profile.
- `/routes set email "DeepSeek Pro" top` accepts a profile name. Quote names with spaces.
- `/routes set chain claude-alt deepseek-flash codex-main` saves the order by profile ID.
- `/routes reset KIND` clears a kind default. `/routes reset chain` or `/routes set chain empty` gives
  background work a one-profile chain containing the host default.

The kinds are `task`, `followup`, `email` and `dev`. The kind's fallback mode applies to both pins
and defaults. Auto starts at the top and walks the chain.

- `down` (default) continues below the starting profile, or from the top if it's off the chain.
- `top` starts at the top and skips the starting profile.
- `none` stops after the starting profile and reports why.

Fallback requires a refusal before any tools ran or output was produced. The owner can set routes directly
or approve an agent's `sudo ra-routes propose KIND PROFILE [down|top|none]` proposal.

### Telegram chat fallback

Switch the current chat profile with `/new`. Set chat fallback separately with `/routes set chat down|top|none`.
With an unset chain, chats use `agent_settings.chat_fallback`. An explicitly empty chain gives chats no
fallback profiles. Parked conversations and resumed email replies use their recorded selection.

### Smoke test after deploy

On a test bot, set a chain with an unavailable profile before a ready one. Run a synthetic task and fresh
email that only reply with a word. Check the candidate IDs and refusal in the `route.resolve` trace.
Repeat with a pinned task and each mode, then with the chain unset. Queue a dev job and check its selected
profile. [Routing architecture](../architecture/routing.md)

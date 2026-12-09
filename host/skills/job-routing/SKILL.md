---
name: job-routing
description: Inspect and propose profile defaults, fallback modes and global order with sudo ra-routes.
---

# Job routing

- Read the defaults and chain with `sudo ra-routes list`.
- Propose a kind default with `sudo ra-routes propose KIND PROFILE [down|top|none]`.
  Kinds are `task`, `followup`, `email` and `dev`. Use `propose KIND --reset` to clear it.
- Propose an order with `sudo ra-routes propose chain PROFILE …`. Reset with `propose chain --reset`.
  When the chain is empty or unset, background work has only the host default in its chain.
- Propose chat fallback separately with `sudo ra-routes propose chat down|top|none`. The owner
  switches the current chat with `/new NAME_OR_ID`. Bare `/new` keeps the profile.

Use `/profiles` or `sudo ra-routes profiles` to look up names and IDs. For a rename, propose
`sudo ra-routes profiles propose rename PROFILE NAME` and wait for approval.

A background item starts with its `--profile` pin, then its kind default, then auto at the top of the chain.
Auto always walks the chain. For a pin or a kind default, `down` (the default) continues below the start
or from the top if the start is off-chain. `top` goes to the top and skips the start. `none` stops after the
start. Fallback requires a replay-safe refusal before tools or output.

Use one plain command. Propose only when the owner asks in chat. The request waits for the owner's
Approve tap. The owner can also use `/routes set` and `/routes reset`.

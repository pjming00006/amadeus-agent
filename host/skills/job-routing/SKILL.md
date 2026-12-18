---
name: job-routing
description: Inspect routing and profile references. Propose defaults, fallback order and modes, or create, rename and retire profiles with sudo ra-routes.
---

# Job routing

- Read the defaults and chain with `sudo ra-routes list`.
- Propose a kind default with `sudo ra-routes propose KIND PROFILE [down|top|none]`.
  Kinds are `task`, `followup`, `checkin`, `email`, `dev` and `decision`. Use `propose KIND --reset` to clear it.
- Propose an order with `sudo ra-routes propose chain PROFILE …`. Reset with `propose chain --reset`.
  When the chain is empty or unset, background work has only the host default in its chain.
- Propose chat fallback separately with `sudo ra-routes propose chat down|top|none`. The owner
  switches the current chat with `/new NAME_OR_ID`. Bare `/new` keeps the profile.

Use `/profiles` or `sudo ra-routes profiles` to look up names and IDs.

- Create a profile on BASE's login with `sudo ra-routes profiles propose create BASE NAME`.
  Settings and the model pin are optional. Put settings first, as in
  `sudo ra-routes profiles propose create BASE NAME '{"reasoning_effort":"high"}' --model MODEL`.
- Rename with `sudo ra-routes profiles propose rename PROFILE NAME`.
- Before retiring a custom profile, check `sudo ra-routes profiles references PROFILE_ID`.
  Propose retirement with `sudo ra-routes profiles propose retire PROFILE`. Saved references
  keep the ID, but the retired profile can't run.

A background item starts with its `--profile` pin, then its kind default, then auto at the top of the chain.
Auto always walks the chain. For a pin or a kind default, `down` (the default) continues below the start
or from the top if the start is off-chain. `top` goes to the top and skips the start. `none` stops after the
start. Fallback requires a replay-safe refusal before tools or output.

Use one plain command at a time. Propose only when the owner asks in an interactive chat.
Each request waits for the owner's Approve tap. The owner can also use `/routes set` and `/routes reset`.

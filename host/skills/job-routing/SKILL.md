---
name: job-routing
description: Inspect and propose routing defaults, fallback modes and global order with sudo ra-routes. Use when the owner asks about background routing or Telegram chat fallback. Chat switching uses /new.
---

# Job routing

- Read the current defaults and global order with `sudo ra-routes list`.
- Propose a default with `sudo ra-routes propose KIND DESTINATION [down|top|none]`. Kinds are `email`,
  `task`, `followup` and `dev`. For example, `sudo ra-routes propose email deepseek-pro top`.
- Propose a chat fallback mode with `sudo ra-routes propose chat down|top|none`. Chat starts on the
  selected conversation. Its mode defaults to `down` when the chain is set.
- Propose an order with `sudo ra-routes propose chain ID …`. Use distinct IDs in the order the owner asked for.
  IDs are `claude-alt`, `codex-alt`, `claude-main`, `deepseek-flash`, `deepseek-pro`, `codex-main`
  and `local`. Use `propose chain empty` for an explicitly empty order or `propose chain --reset` for legacy routing.
- Propose removing a per-kind default with `sudo ra-routes propose KIND --reset`.

Use one plain command. A proposal waits for the owner's Approve tap under the exact preview. Only propose a change
when the owner asks for it in chat. Email, task, follow-up and failed-job turns cannot propose. The owner can
also use `/routes set` and `/routes reset` in Telegram.

`down` tries ranks below the starting destination. An unranked start has no lower ranks. `top` tries
the start first, then starts at the top and skips IDs already tried. `none` uses only the start.
With no mode on a background rule, ranked defaults use `down` and off-list defaults use `top`.
Unsetting the chain restores legacy routing. Jobs keep explicit agent and account requirements.
DeepSeek has one gateway credential binding and cannot run dev jobs. Queued jobs, Retry taps and
resumed conversations start on their recorded route.

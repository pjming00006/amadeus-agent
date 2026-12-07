---
name: job-routing
description: Inspect and propose routing defaults and global order for fresh email, scheduled tasks, follow-ups and new dev jobs with sudo ra-routes. Use when the owner asks about background routing or wants to change it. Chat switching uses /new.
---

# Job routing

- Read the current defaults and global order with `sudo ra-routes list`.
- Propose a default with `sudo ra-routes propose KIND DESTINATION`. Kinds are `email`, `task`, `followup`
  and `dev`. Examples are `sudo ra-routes propose email deepseek pro` and `sudo ra-routes propose task codex work`.
- Propose an order with `sudo ra-routes propose chain ID …`. Use distinct IDs in the order the owner asked for.
  IDs are `claude-alt`, `codex-alt`, `claude-main`, `deepseek-flash`, `deepseek-pro`, `codex-main`
  and `local`. Use `propose chain empty` for an explicitly empty order or `propose chain --reset` for legacy routing.
- Propose removing a per-kind default with `sudo ra-routes propose KIND --reset`.

Use one plain command. A proposal waits for the owner's Approve tap under the exact preview. Only propose a change
when the owner asks for it in chat. Email, task, follow-up and failed-job turns cannot propose. The owner can
also use `/routes set` and `/routes reset` in Telegram.

A ranked default starts at its slot and only proceeds down the order. An off-list default goes first.
Jobs keep explicit agent and account requirements. DeepSeek has one gateway credential binding and cannot
run dev jobs. Queued jobs, Retry taps and existing conversations use their recorded route.

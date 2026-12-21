# User settings

Ask in chat what a preference does, change it or ask to restore its default.
For example, “How many recent conversations do I see?” or “Restore the default title length.”
The agent can check the saved value and tell you when it takes effect.
Reset removes one override so later changes to the default take effect too.

- Send `/settings` to see your preferences and the source of each value.
- Use `/settings set feed_non_private off` to hide the Feed in groups or `/settings set feed_private off`
  to hide it in private chats. Both default to `on`. Each switch leaves Open loops and PR event turns alone.
- Send `/settings set timezone Asia/Tokyo` to change it. Use an IANA name such as `Europe/Paris`.
- When a change waits for approval, tap **Apply** or **Discard** in your private chat.

Once confirmed, the new zone applies to the next turn, host tools and newly created reminders. Existing
schedules keep their original zone. Set `timezone` in `terraform.tfvars` to choose the install default.

On the host, use `sudo ra-settings` with one of these operations.

- `list` lists keys by category. `get KEY` explains one setting and shows the current value,
  source, default, valid inputs, approval and timing.
- `set KEY VALUE` and `propose KEY VALUE` request the same change. `reset KEY` restores the default.
- `show` shows preferences and sources. `show limits` includes read-only ceilings.

Requests use the shared approval key. If the install has no key yet, run
`make email-approval-key` from the repo on your laptop once.

## Recent conversations

Send either request as a new text message to the agent, on its own.

- “Set /chats to show 6 recent conversations.” The default is 5. Choose 1 to 8.
- “Set /chats title length to 20 characters.” The default is 15. Choose 1 to 40.

Say “Reset chats_recent_count” or “Reset chats_title_chars” to follow the default again.
Saving a number keeps it fixed. These requests take effect on the next `/chats` list and the
next refresh of the pinned **Conversations** menu across your chats. Saved titles stay intact.
Numbers still refer to the last list you saw.

The agent confirms a saved change without an approval card. Other wording, replies, forwards
and attachments need a tap if the agent proposes a change. You can always send a command yourself, such as
`/settings set chats_recent_count 6`.

## Dev jobs

Ask “How many jobs can run together?”, “Give new dev jobs 90 minutes” or “Restore the default
file hold.” The agent checks the value with `sudo ra-settings get KEY` on the host. Changes and
resets to these limits wait for **Apply**. Ask again after approval to verify the value and source.

- `dev_review_rounds` sets 1 to 5 rounds, default 3. New jobs take this budget when queued.
  An explicit `--rounds` wins. Review-only jobs get one review.
- `dev_jobs_parallel` allows 1 to 4 jobs at once, default 2. The next queue check uses it.
  Running jobs continue. Memory, file leases and merge dependencies still govern starts.
- `dev_job_timeout_minutes` allows 1 to 240 minutes across all rounds, default 120.
- `dev_jobs_auto_release_minutes` holds a PR's files for 1 to 1440 minutes after a run,
  default 60. Set 0 to disable expiry. An explicit `--keep-hold` always disables expiry for that job.

The worker saves the timeout and hold duration when each job starts. Queued jobs pick up changes.
Running jobs and existing holds keep their limits. Resetting parallelism or hold duration restores
the installation's `agent_settings` value if set, within the bounds above.
See [Dev jobs](dev-jobs.md#control-a-run) for one-job controls.

“Set /jobs to show 3 finished jobs” changes `dev_jobs_recent_count` for the next job list.
Choose 1 to 20, default 5. All running and queued jobs stay visible. This display preference
uses the same [standalone message rule](#recent-conversations) as conversation lists.
Say “Reset dev_jobs_recent_count” to restore the default.

## Live chat replies

Telegram streaming defaults to `on` for all profiles in private chats and groups. Send
`/settings set telegram_streaming off` to hide live previews and **Stop**. A completed reply can
still include collapsed **Earlier messages**. Use `on` to restore previews and **Stop**.
The next reply uses the new setting. On the host, `sudo ra-settings propose telegram_streaming off`
asks for approval.

Tap **Stop** once to interrupt the current reply. Your next message stays in the conversation.
Completed actions stand. Pending approvals still need a decision. The `/stop` command still puts the
host to sleep.

## Operational limits

- Send `/settings limits` or run `sudo ra-settings show limits` on the host. Each quota shows its
  scope, counting window and source. System ceilings are read-only.
- Send `/settings set tasks_max 30` to edit a quota. Use the key shown under its value.
- The agent can run `sudo ra-settings propose tasks_max 30`. Apply the signed card to make the change.

`chat_compact_at_tokens` (default 200,000) sets the requested compaction point, capped at 2/3 of the model's
window when known. It applies from the next chat turn. See [Chat compaction](../architecture/chat-compaction.md).

`handoff_history_tokens` (default 100,000, range 10,000 to 1,000,000) caps the earlier turns that **Switch model ▸**
and the usage-limit fallback carry to the new profile. Tokens are counted as characters / 4, and the oldest turns are
cut first. Change it with `/settings set handoff_history_tokens 150000`. The cap is read when the switch counts the
turns and again when your next message carries them. It isn't fitted to the new profile: a value above that
profile's compaction point (`chat_compact_at_tokens`, at most 2/3 of its window) makes that first turn compact soon.

`raw_log_retention_days` (default 30, range 7 to 365) is how long the host keeps each agent CLI's raw session
logs (Claude's `projects/` and related dirs, Codex's `sessions/`) after their last change, in every account dir. A
nightly timer deletes older sessions. Change it with `/settings set raw_log_retention_days 60`; the next nightly run
uses it. The protected transcript store keeps its own 90 days. See
[Raw CLI log retention](../architecture/chat-channels.md#raw-cli-log-retention).

[Open loops](../architecture/open-loops.md) has three settings:
- `board_items_per_turn` (default 8, range 0 to 50): how many items each owner turn shows; `0` turns the block off.
- `board_owner_ttl_days` (default `never`, or 1 to 365): days an item recording your own words is kept after its
  last update.
- `board_agent_ttl_days` (default 3, or 1 to 365, or `never`): the same for agent items.
  The host keeps Subscription items open until the Subscription ends.
Change one with `/settings set board_agent_ttl_days 7` or `/settings set board_owner_ttl_days never`. A TTL change
applies to every item at once, counted from each item's last update.

A tighter limit is refused when existing commitments exceed it. For example, four live schedules
prevent lowering the task quota to three. Apply checks again in case more work was accepted after
the card was posted. Recent usage remains in its original window. Running dev jobs and GPU boots
keep the limits they started with.

The GPU setup command publishes a local `DAILY_CAP_HOURS` override, including zero to disable the cap, as the
install default. A saved Settings value takes precedence for later starts. If the GPU box cannot read its
boot cap, its local idle and runtime checks still run.

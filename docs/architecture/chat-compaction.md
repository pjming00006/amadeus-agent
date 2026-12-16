# Chat compaction

Goal: one chat conversation that never needs a reset. Within one model, the CLI's own auto-compaction keeps it
going. Across models, the lazy handoff carries the history (Switch model, chat fallback).

Every profile can use any model, so nothing assumes a model per provider. Each value below is per profile, from
the model the CLI actually used. New + Summary, scheduled tasks, follow-ups, mail, decision and failure turns,
dev jobs and reviewers keep their previous CLI settings. The gateway providers keep 2/3 of the configured
window for those turns.

## Observed window

Each provider adapter reports the context window its CLI used for a chat turn as `context_window` in the
`provider_chat` metrics. Where it comes from:

- Claude reads `modelUsage.<model>.contextWindow` from the result. It identifies the model from the top-level
  assistant events in the chat stream. The window stays unknown if the events identify multiple models or none.
- Codex reads `model_context_window` and `last_token_usage.input_tokens` independently from the turn's latest
  rollout usage event. The input count gives the size of the last model call.
- `local` and `deepseek` report the window passed to Codex from the gateway client file (`context_windows`).
  When the client file has no window, the rollout can supply it. Rollout usage can supply the last call's input
  count either way.

The bridge keeps it with the conversation's `ctx` (`chat_idle.context_of`). `lib/model_capabilities.py` also
keeps the last window per profile in `~/.local/state/remote-agent/context-windows.json`, keyed by provider,
login and launch model, including the host's `codex_model` when the profile leaves the model unset. A new
conversation on the same profile starts with the saved window. A missing observation leaves that turn's
window unknown and preserves the last known launch value.

`/agent` shows the observed window as the model context limit and CLI context window
(`model_capabilities.chat_report`). Scheduled task reports and their execution snapshots don't use it.

## Compaction point

The owner setting `chat_compact_at_tokens` (user settings, default 200,000, range 20,000 to 1,000,000) sets the
requested compaction point. Per profile:

- Window known: the setting, at most 2/3 of the window.
- Window unknown: the setting, at most 128,000.

Each adapter maps the point at chat launch (`chat_launch` in `host/providers/<name>/capabilities.py`):

- Claude: `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` = the point as a percent of the window, rounded up, 1 to 95. Not
  set while the window is unknown (the CLI's default).
- Codex: `-c model_auto_compact_token_limit=<point>`.
- `local` and `deepseek`: `-c model_context_window=<window>` and the same compaction flag.

The provider's shell side is `chat_compaction_launch` and `chat_compaction_finish` in `host/lib/common.sh`. The
reply's metrics carry the point the turn launched with (`compact_at_tokens`). The setting is read once per chat
turn. If it can't be read, the default applies.

Known limits (accepted as follow-ups):

- Claude Code may compact later than requested. In a live run with a 30,000-token request (3% of 1 million),
  Claude Code compacted between about 54,000 and 67,000 tokens. A delayed compaction can let the context reach
  the nudge threshold first.
- A profile whose CLI never reports a window keeps the 128,000-token cap on its compaction point.

## Long-chat nudge

The nudge fires when a turn's context size is at least 25% above the requested compaction point. After that it
fires at each further 80,000 tokens. For Codex the context size is the last call's input. For Claude it is the
turn's prompt tokens divided by its model calls. Unknown sizes skip the nudge.

The old fixed threshold `agent_settings.chat_context_nudge_tokens` is ignored. Old configs that still set it
keep working.

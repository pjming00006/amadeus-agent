# Chat compaction

Goal: one chat conversation that never needs a reset. Within one model, the CLI's own auto-compaction keeps it
going. Across models, the lazy handoff carries the history (Switch model, chat fallback).

Every profile can use any model, so nothing assumes a model per provider. Each value below is per profile, from
the model the CLI actually used. Chat turns only: scheduled tasks, follow-ups, mail, decision and failure turns,
dev jobs and reviewers keep their CLI's defaults. The gateway providers keep 2/3 of the window for those turns.

## Observed window

Each provider adapter reports the context window its CLI used for a chat turn as `context_window` in the
`provider_chat` metrics. Where it comes from:

- Claude: the result JSON's `modelUsage.<model>.contextWindow`, for the model with the highest cost (the main
  model, not a helper). `claude_parse` in `host/providers/claude/provider.sh`.
- Codex: the session's rollout file, the newest `token_count` event's `model_context_window`
  (`host/providers/codex/rollout.py`). `exec --json` doesn't print it. The same event's `last_token_usage`
  gives `context_tokens`, the size of the last model call.
- `local` and `deepseek`: the alias's window from the gateway client file (`context_windows`).

The bridge keeps it with the conversation's `ctx` (`chat_idle.context_of`). `lib/model_capabilities.py` also
keeps the last window per profile in `~/.local/state/remote-agent/context-windows.json`, keyed by provider,
login and model. A new conversation on the same profile starts with it. A CLI that reports no window leaves
it unknown: it is never guessed from a model name.

`/agent` shows the observed window as the model context limit and CLI context window
(`model_capabilities.chat_report`). Scheduled task reports and their execution snapshots don't use it.

## Compaction point

The owner setting `chat_compact_at_tokens` (user settings, default 200,000, range 20,000 to 1,000,000) gives the
compaction point. Per profile:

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

- Claude Code may compact later than the percent asks. A live run with 3% of 1M compacted at 54K-67K, not 30K.
- A profile whose CLI never reports a window stays at 128,000.

## Long-chat nudge

The nudge fires when a turn's context size exceeds the conversation's compaction point by 25% or more, so it only
shows when compaction isn't working. After that it fires at each further 80,000 tokens. The context size is
the last call's input where the provider reports it (Codex), else the turn's prompt tokens divided by its model
calls (Claude). Unknown sizes skip the nudge.

The old fixed threshold `agent_settings.chat_context_nudge_tokens` is ignored. Old configs that still set it
keep working.

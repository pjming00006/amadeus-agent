# Model capabilities and settings

In Telegram, send `/agent` and tap **View Capabilities**. The card reads the chat's current
selection at tap time. It shows the provider, optional login binding, model, and the settings the
host can verify for a normal bridge turn.

Run `agent-capabilities` on the host for the full JSON report. Pass a profile name or ID to inspect one
destination:

- `agent-capabilities claude-alt` shows the Claude login binding of the `alt` account. Claude selects the
  model and its native defaults, so the current model and effective effort can be unknown.
- `agent-capabilities deepseek-pro` shows the exact `deepseek-pro` alias and a null account.
  The gateway supplies its single credential binding. A legacy stored default-account value
  maps to that binding in the report.

The CLI, Telegram and routing use the same built-in IDs. The `local` report shows the
configured gateway alias in `observed_model_alias`. Native Codex reports its allowlisted
`codex_model` override in the same field and keeps the account's destination ID.
An unset override leaves model selection with the CLI.

For a Claude or Codex profile with a model pin, the capability card shows the saved model and
the JSON report lists it under `observed_model_alias` with `alias_source` set to `destination`.
The profile supplies the model ahead of the usual CLI selection, including the Codex host override.
The card reads the saved pin without making a model call.

## Field vocabulary

`model_context_limit_tokens` is the backend's published or provisioned context limit.
`settings` describes the harness and host:

- `reasoning_effort` is the model-dependent level. The DeepSeek backend documents
  `none`, `low`, `high`, and `max`, with `high` as its default. Scheduled tasks and profile
  defaults forward a declared Codex level to its CLI; the gateway currently skips this preference,
  and a model's internal effective effort can remain unknown.
  [DeepSeek Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/).
- `context_window_tokens` is the window the client uses to size its context.
  DeepSeek publishes a 1,048,576-token model limit. The gateway bundle supplies a smaller
  262,144-token client default for both aliases. The report uses the installed gateway
  client metadata for the per-launch override when available.
  [DeepSeek model metadata](https://api-docs.deepseek.com/api/list-models/).
- `compaction_window_tokens` is Claude Code's auto-compact window, before accounting for
  reserved space and other CLI rules. The documented knob accepts at least 100,000 tokens,
  capped by the model's window. `compaction_threshold_percent` is Claude Code's optional
  1–100% trigger relative to that window, where the session supports it.
  [Claude Code environment variables](https://code.claude.com/docs/en/env-vars),
  [Claude Code auto-compaction](https://code.claude.com/docs/en/model-config#context-window-and-auto-compaction).
- `compaction_threshold_tokens` is Codex's token trigger for automatic history compaction.
  The gateway providers pass two-thirds of the configured client window, rounded down.
  [Codex configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference).
- `/agent` and `agent-capabilities` show a profile as a chat turn launches it (`chat_report`): the window the
  gateway configures or the CLI last reported, and the chat compaction point from `chat_compact_at_tokens` as
  Claude's percent or Codex's token trigger. Scheduled tasks use the plain report.
  [Chat compaction](chat-compaction.md).
- `turn_timeout_seconds` is the configured deadline for a bridge turn. The bridge caps it
  at 1,800 seconds. Gateway providers also have a 900-second launch default and accept a
  positive whole-minute host setting. The bridge cap and gateway timer start at different
  points, so the smaller value is an upper bound on agent runtime.

Every setting has a provider `domain` with status, source and any known choices or bounds.
When host policy adds a bound, `host_policy` gives its own source and limits. For example, the
gateway accepts positive whole-minute timeouts in the shell's integer range. Telegram independently
caps the turn at 1,800 seconds.
`provider_default`, `runtime_override`, and `effective` each carry their own value, status and
source. `unknown` means the report lacks evidence for a value. `unset` means the inspected layer
supplies no value. `unsupported` means the adapter describes no equivalent knob.
`unavailable` means a known gateway setup problem prevents launch, so the configured values have
no effective counterpart. `gateway_setup` describes client metadata and alias setup, without a
connectivity test or live model call. The installed
CLI's flags, model selection, and config precedence are unverified, including Claude and Codex
settings resolved internally by the CLI.

`available_tools` lists the tool categories documented by the normal provider launch and input
configuration. `tool_inventory` stays unknown because actual tools depend on session permissions,
plugins and MCP servers. The report returns no credential material, CLI config dumps, or arbitrary
provider and model strings. A capability does not grant tool or account authorization.

## Adapter surface and rollout

`host/lib/model_capabilities.py` owns `Adapter`, `Destination`, `RunSettings`, and the report types.
Provider-specific facts and launch observations live in `host/providers/<provider>/capabilities.py`.
Both entry points call the same adapters. `describe(destination, cfg)` accepts a trusted resolved
destination including its opaque ID, provider, optional account and exact alias. The capability
reader does not start the provider or replace the routing and authorization checks.

With the ordered chain from PR #185, `/agent` shows destination ranks and readiness.
Without a chain, it shows gateway setup, Local readiness, and a readiness row for each DeepSeek alias.
The status check reads the installed CLI and gateway setup without a model call.

New DeepSeek chats use the shared gateway binding. The legacy default-account spelling selects
the same binding. A saved gateway session of another account resumes from that account's existing
provider directory, including when selected with `/chats` or by reply. Chat fallback uses the saved
account binding for readiness and launch selection, and only carries history and summaries to a
fallback on the same account. Its capability card shows the
saved directory binding without a selectable destination ID. An explicit request for another account on
a new gateway chat returns a copyable command for the requested alias.

Task settings and unattended dispatch are covered by PR #187.

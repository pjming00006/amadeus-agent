# Model capabilities and settings

In Telegram, send `/agent` and tap **View Capabilities**. The card reads the chat's current
selection at tap time. It shows the provider, optional login binding, model, and the settings the
host can verify for a normal bridge turn.

Run `agent-capabilities` on the host for the full JSON report. Pass a built-in ID to inspect one
destination:

- `agent-capabilities claude-alt` shows Claude's Alt login binding. Claude selects the
  model and its native defaults, so the current model and effective effort can be unknown.
- `agent-capabilities deepseek-pro` shows the exact `deepseek-pro` alias and a null account.
  The gateway supplies its single credential binding. The legacy stored `personal` value
  maps to that binding in the report.

Local gateway aliases have fixed IDs. For example, `local-qwen` always describes that alias and
`local-luna` always describes `luna`. Changing `local_model_alias` changes which destination the
Telegram card shows. An unallowlisted alias has no resolved ID.

Native Codex's account IDs have no fixed model alias. The report shows the observed
`codex_model` override separately, with `alias_source: host_setting`. The report omits the raw
value when it falls outside the allowlist. An unset override leaves model selection with the CLI.
Known explicit aliases also have fixed, account-specific IDs, such as `codex-alt-gpt-6-2-sol`.
The allowlist describes reportable names. The pinned CLI's login and model access can vary.
[OpenAI model selection](https://developers.openai.com/api/docs/guides/model-selection).

## Field vocabulary

`model_context_limit_tokens` is the backend's published or provisioned context limit.
`settings` describes the harness and host:

- `reasoning_effort` is the model-dependent level. The DeepSeek backend documents
  `none`, `low`, `high`, and `max`, with `high` as its default. The installed Codex and
  gateway request path still needs verification before it can apply or report effective effort.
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

PR #183 supplies the chat's DeepSeek alias selection. The current read-only ID projection can ship
independently of ordered fallback job `5pa9p3`. On main, a stored gateway Alt binding appears as
unsupported, without a built-in ID. This preserves evidence of the mismatch until routing handles it.

Merge both foundations before applying profile or task settings at runtime. The integration must pass
the routing registry's resolved destination to the adapter, reconcile exact local alias IDs with the
older `local` route, and keep the gateway sentinel at the launch boundary. Verify unqualified
`/new deepseek pro` from Claude Work and fallback from Claude Work to the Pro default. Check the launch
binding and alias, the Telegram label and the attempt trace. Cover legacy DeepSeek Personal and
explicit saved task account constraints in the same integration.

Later profiles can preserve distinct IDs for identical tuples, resolve preferences separately, and
record requested and effective settings for each authorized attempt.

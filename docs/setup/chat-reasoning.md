# Reasoning effort in chat

Send `/reasoning` to see available levels, the next setting and the last request sent to the provider adapter.
A reply marked `[main · high]` came from profile `main` with `high` passed to the CLI.
`[main · default]` means the provider chose the setting, including when the bridge skipped a request.
The model’s actual effort is unknown. The default profile normally omits the label.
It shows the label for an override or when it answers on fallback.

- `/reasoning once ultra Compare these two plans` applies to that task.
- `/reasoning once high` waits for the next chat turn. Checking status or running a scheduled task leaves it pending.
- `/reasoning set high` applies to this conversation, including when you resume it.
- `/reasoning reset` clears both overrides. The profile default applies again, or the provider chooses if the profile has no default.

You can also start a message with `Use ultra this time, compare these plans` or `这次用 ultra 思考，帮我分析这两个方案`.
Send `Use high from now on` or `接下来都用 high` on its own to keep a level.
Send `Reset reasoning effort` or `恢复默认推理强度` to clear it.
Use direct text. Quotes, forwards and file captions cannot set effort.

A one-turn request takes priority over the conversation setting. A new conversation starts with its profile defaults.
An unsupported standalone setting leaves the old setting in place. For a task sent with a level, the bridge keeps
the task and warns if the adapter skips the level. Automatic retries check the same request against each new profile.

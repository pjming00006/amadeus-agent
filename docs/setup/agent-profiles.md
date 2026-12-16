# Profiles

A profile has a stable ID and an editable name. Use its name or ID in commands. Names match exactly,
ignoring case. New names use 1–32 letters, digits, hyphens or underscores and start with a letter.
Names are unique among active profiles. Built-in IDs stay reserved.

- `/profiles` lists names and IDs. Built-ins start with names like `claude-alt` and `deepseek-pro`.
- `/profiles rename deepseek-pro pro` proposes a short name for the built-in. Tap **Approve** to save it.
- `/profiles create pro pro-long` proposes another profile with the same execution destination.
- `/new pro` switches this chat. A bare `/new` starts fresh on its current profile. `/agent` shows readiness
  and the chat's fallback order.

Renaming keeps the ID and existing connections to conversations, tasks and routes. Earlier names
with spaces are still accepted. If a name is ambiguous, use the ID and rename the profiles.

Use `--profile NAME_OR_ID` with `agent-tasks create|followup|edit` or `agent-dev start` to pin work.
`agent-tasks edit ID --clear-profile` restores default routing. See [Routing](routing.md) for kind defaults.
Task lists show the current profile name. When the host is off, `/tasks` shows pinned IDs.

From an interactive chat, an agent can propose edits with `sudo ra-routes profiles propose`:

```sh
sudo ra-routes profiles propose create pro long '{"turn_timeout_seconds":120}'
sudo ra-routes profiles propose create claude-alt calt-sonnet --model sonnet
sudo ra-routes profiles propose model calt-sonnet haiku
sudo ra-routes profiles propose model calt-sonnet --clear
sudo ra-routes profiles propose settings long '{}'
sudo ra-routes profiles propose retire long
sudo ra-routes profiles references PROFILE_ID
```

Profile changes wait for the owner's approval. Retirement keeps the ID for history and references.
Retired profiles show as unavailable when selected. Built-ins can be renamed.

Custom Claude and Codex profiles can pin a model accepted by their selected login. A short probe
checks the model before the approval card appears. Use `/new PROFILE` to start with that model.
Use `--clear` to restore the usual CLI selection. `/agent` shows the current profile's pin.

Profiles can also save a `reasoning_effort` default in their execution settings. Codex accepts
`low`, `medium`, `high`, `xhigh`, `max` and `ultra`; for example:

```sh
sudo ra-routes profiles propose create codex-alt focused '{"reasoning_effort":"ultra"}'
```

The host passes the setting only when the selected destination reports that level. A destination
without that level skips it and records that its reasoning control is unverified.

Claude checks the model only for an identifiable Pro or Max login without managed settings.
Managed settings can run startup hooks even in safe mode. Team and Enterprise logins
skip the check and still get the pin. The approval card says the check was skipped.
If the model is refused, the error appears when the profile first runs.

## Sandbox

Codex, DeepSeek and local profiles can use `workspace-write` or `danger-full-access`. The level
applies to chats, tasks, follow-ups, email and supported dev jobs on that profile. Dev-job reviewers
and other read-only turns always use the read-only sandbox with exec-policy rules disabled.

```sh
sudo ra-routes profiles
sudo ra-routes profiles propose sandbox PROFILE danger-full-access
sudo ra-routes profiles propose sandbox PROFILE workspace-write
sudo ra-routes profiles propose sandbox PROFILE --clear
```

Tap **Approve** in Telegram to save the change. `danger-full-access` lets commands run as the
host's agent user without bubblewrap. New turns use the approved level when they start. `--clear`
restores the provider default. If that default changes while the card is pending, ask for a new preview.
Profiles with no
sandbox override use any existing `codex_chat_sandbox`, `deepseek_chat_sandbox` or
`local_chat_sandbox` setting for their provider, or `workspace-write` if none is set. These older
settings are deprecated. To remove a legacy full-access default without changing behavior,
set `danger-full-access` on the profiles that use it first. Keep a legacy `read-only` default if
any profiles still depend on it.

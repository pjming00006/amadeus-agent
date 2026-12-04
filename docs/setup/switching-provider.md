Part of the setup and usage guides. Index: [README](../../README.md).

## Switching agent provider

1. Add `host/providers/<name>/provider.sh` with `provider_install`, `provider_login`,
   `provider_status` and `provider_serve` (see `claude/` and `codex/`; `local/` wraps `codex/` to run it on the
   model gateway, [local-provider.md](../architecture/local-provider.md)). Install the CLI at a pinned version
   (`cli-pin.json` + `pinned_download`, see "Agent CLI versions").
2. Set `agent_provider = "<name>"` in `terraform.tfvars`.
3. `make deploy && make login`.

Memory and instructions carry over (see "Shared agent memory" below). If the new CLI has its own
memory feature that can be pointed at `~/agent-memory`, configure that in `provider_install` and define
`provider_native_memory() { :; }`; otherwise leave it out and the chat/dev-job instructions tell the agent
how to use the folder. Link the CLI's user-level instructions file to `~/agent-memory/INSTRUCTIONS.md` in
`lib/shared-memory.sh` (like `~/.codex/AGENTS.md`), and if it sandboxes writes, allow `$(memory_dir)`.

Nothing else changes: the infra, power controls, persistent volume and `make` targets are
provider-agnostic. Both providers' logins can coexist on the volume, so switching back is
just steps 2–3 without the login.

Caveat: phone access through the Claude app is a Claude Code feature. Other providers run in
the same tmux service, and you reach them with `make attach` (or their own remote feature, if
they have one).

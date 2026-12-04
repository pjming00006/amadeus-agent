Part of the setup and usage guides. Index: [README](../../README.md).

## MCP servers (extra tools for the agents)

The host runs shared [MCP](https://modelcontextprotocol.io) servers that every agent (claude, codex), account
(personal, work) and context (Telegram chats, scheduled tasks, dev jobs, Remote Control) can use. The first one,
`nitan`, searches and reads the 美卡论坛 forum (uscardforum.com), read-only and without a login (through
upstream's curl_cffi Cloudflare bypass, in its own locked Python env: see [docs/MCP.md](../MCP.md#nitan-uscardforumcom)).
`seats-aero` is seats.aero's official hosted server (award availability, points prices, transfer partners):
nothing runs on the host, anonymous by default (60 days ahead); for your Pro features log each account in once,
[docs/MCP.md, seats.aero](../MCP.md#log-in-to-seatsaero-pro-once-per-account).

- Status: `make shell`, then `sudo agentctl mcp status` (unit, health check, tools, which accounts have it).
- Add one: a `host/mcp/servers/<name>/server.json`, `scripts/mcp-lock.sh <name>`, `make validate`, deploy.
  Step by step, plus the security model: [docs/MCP.md](../MCP.md).

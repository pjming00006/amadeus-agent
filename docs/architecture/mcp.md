Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Shared MCP servers (extra tools for every agent)

MCP servers give agents extra tools (read-only search of the uscardforum.com forum; seats.aero's hosted
award search; Google Flights and Google Hotels cash prices; a headless browser for JS-heavy pages, our own server). They
are declared once in `host/mcp/servers/<name>/server.json` and shared by every provider, account and
context. Full guide, including how to add one: [MCP.md](../MCP.md).

```mermaid
flowchart LR
  reg["host/mcp/servers/&lt;name&gt;/<br/>server.json + lock"] --> rt["lib/mcp_host/mcp_runtime.py install<br/>(root, agentctl install)"]
  rt --> unit["ra-mcp@&lt;name&gt;.service<br/>user ra-mcp · 127.0.0.1:&lt;port&gt;/mcp<br/>(stdio servers behind mcp-proxy)"]
  reg --> sync["lib/mcp_host/mcp_sync.py<br/>(agent user) + providers/*/mcp.py"]
  sync --> acc["claude, every account: user-scope mcpServers + permissions<br/>codex, every account: marked [mcp_servers.*] tables in config.toml"]
  acc -->|"chats, tasks, dev jobs,<br/>Remote Control"| unit
```

- One long-lived process per server (systemd template `ra-mcp@.service`), each as its own unprivileged user
  `ra-mcp-<name>`, hardened (no writable disk, no access to `/srv/agent`, no capabilities, `MemoryMax`, no
  metadata endpoint, no tailnet), on 127.0.0.1 only.
  Stdio-only servers run behind the pinned stdio-to-HTTP bridge [mcp-proxy](https://github.com/sparfenyuk/mcp-proxy):
  one child process, many clients. Hosted (`remote`) servers are only registered.
- Pinned: Node (sha256, `host/mcp/runtimes.json`), each package (exact version + integrity +
  `package-lock.json`, `npm ci --ignore-scripts` as the build user `ra-mcp`; Python servers and envs: `requirements.txt`,
  `pip --require-hashes`, wheels only), the bridge (`pip --require-hashes`), a server's `downloads`
  (sha256, e.g. the browser's Chrome Headless Shell). Builds go to `/opt/ra-mcp/`, root-owned.
- The browser server runs Chromium with its own sandbox on (an AppArmor profile lets only the pinned binary
  create user namespaces; the unit allows user/PID/network namespaces, `chroot` and `seccomp` for it; the server
  checks every start and refuses to browse without it), sends all of Chromium's traffic through
  `lib/sandbox_net.py`'s proxy (public addresses, ports 80/443 only), keeps no profile, refuses password/card/login fields and buy/sign-in
  clicks. One Chromium, a private context per MCP session (at most 3 at once), each closed after 5 idle
  minutes, Chromium with the last one ([MCP.md, Browser](../MCP.md#browser)).
- Registration is idempotent and removes only what it added; hand-added servers, tables and rules stay
  (an account sharing the default `config.toml` gets the union of both accounts' servers). It runs at
  every install and after `agentctl login`. Dev-job reviewers load no MCP servers. Tool
  approvals (Claude `permissions.allow`/`deny`, Codex `default_tools_approval_mode = "approve"` +
  `enabled_tools`/`disabled_tools`) are only for the managed servers' allowed tools, so headless runs don't block.
- `agentctl mcp status` shows unit, listener, an MCP initialize + `tools/list` health check, and the accounts
  each server is registered in; `agentctl status` and Telegram `/host` show one `MCP:` line. Idle servers don't
  count as activity for the idle auto-stop.

### Browser home line (optional)

Many sites block AWS addresses (Reddit: 403 "blocked by network security"). The home line lets the browser MCP
server retry such a page once through a small proxy on the owner's Mac, so the site sees the owner's home IP.
Details and limits: [MCP.md, Home line](../MCP.md#home-line-optional); setup: README "Browser home line".

```mermaid
flowchart LR
  chromium["Chromium<br/>(fresh context, one page)"] --> front["sandbox_net.Proxy<br/>public addresses only, :80/:443"]
  front -->|"CONNECT + token"| ts["tailscale0<br/>(host: tag:ra-host, shields up)"]
  ts -->|"WireGuard"| mac["Mac: home_proxy.py<br/>Tailscale IP only, host IP + token,<br/>session window, caps,<br/>public destinations only,<br/>not the home's own"]
  mac --> site["the site<br/>(sees the home IP)"]
  budget["home_line.py: switch, budget,<br/>grants, 1.5 s health check"] -.-> front
  budget -->|"outbox file"| spool["remote-agent-home-line.path<br/>→ root ra-homeline --spool"]
  spool --> act["activity log"]
  spool -->|"over budget"| card["Telegram: Open … via the home line?<br/>Approve / Discard"]
```

- **Direct first, one page**: only a `browser_open` that came back `Blocked by site` is retried, and only that URL;
  the copy is text and links only (no clicks on it, no typing). Every result that used it says so, and the agent
  tells the owner.
- **Not into the home**: the Mac's connections start inside the home, so it refuses the home's public IPv4
  (looked up at session start; hairpin NAT would reach the router) and the global IPv6 prefixes of its own
  interfaces (router, Mac, NAS), besides every non-public address. The browser keeps that load on the asked site:
  navigations elsewhere are aborted, and a page that redirected to another host is dropped.
- **Who decides**: the switch (`/homeline on|off`, Lambda-signed, root-applied, `/var/lib/ra-homeline/switch.json`,
  off by default) and approvals (`grants.json`, single use) are root's; the budget (2 per MCP session, 5 per day)
  is the browser unit's own state, which the agent can't write. The token is root's
  (`/srv/agent/secrets/home-line/`) and the browser unit's (systemd credential, readable only by its own
  `ra-mcp-browser` user): the agent can reach the Mac's port over the tailnet but can't use the proxy. The other
  MCP servers can't even reach it (every `ra-mcp@` unit denies the tailnet; only the browser's drop-in allows
  the Mac's address), and the browser's local relay for a home-line load takes only that load's random
  proxy credentials.
- **Setup over SSM without secrets in the clear**: `make home-line-setup` (laptop) agrees on a key with root by
  Diffie-Hellman (`ra_common/sealed.py`), both derive the proxy token from it, and the Tailscale auth key travels
  sealed; the host joins as `tag:ra-host` with `--shields-up`, `--accept-dns=false`, `--accept-routes=false` and
  deletes the used key. Nothing is put in SSM Parameter Store (which the host role, and so the agent, can read).
- **Fail fast**: Mac off, asleep, Tailscale or the proxy stopped: a 1.5 s connect fails and the block is returned as
  before, plus `Home line offline`.
- **Tailscale ACL** (owner's admin console): only `tag:ra-host` → the Mac's address on the proxy port; no rule
  with `tag:ra-host` as a destination (the host's shields-up refuses inbound anyway).

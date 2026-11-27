# MCP servers: extra tools for every agent

**MCP** (Model Context Protocol) is a standard way to give an AI agent extra tools. An *MCP server* is a
small program that offers tools, for example "search the forum" or "read topic 123". The agent CLI (Claude
Code, Codex) is the *MCP client*: it connects to the server, lists its tools and calls them when they help.
One server works with every MCP client, so we set it up once and every agent on the host can use it.

This host runs MCP servers centrally. You add a server by dropping **one directory** into
`host/mcp/servers/` and deploying. After that, every provider (claude, codex), every account (main,
work) and every context (Telegram chats, scheduled tasks, dev jobs, Remote Control sessions) can call it.

- [How it works](#how-it-works)
- [Add a new MCP server](#add-a-new-mcp-server) (step by step)
- [server.json reference](#serverjson-reference)
- [Security model](#security-model)
- [Upgrading and removing](#upgrading-and-removing)
- [Troubleshooting](#troubleshooting)
- [Nitan (uscardforum.com)](#nitan-uscardforumcom), the first server

## How it works

```mermaid
flowchart LR
  subgraph repo["host/mcp/ (in git)"]
    reg["servers/&lt;name&gt;/server.json<br/>+ package-lock.json"]
    pins["runtimes.json<br/>Node + bridge pins"]
  end
  subgraph host["agent host"]
    inst["agentctl install<br/>lib/mcp_runtime.py install (root)"]
    unit["ra-mcp@&lt;name&gt;.service<br/>user ra-mcp, 127.0.0.1:&lt;port&gt;"]
    sync["lib/mcp_sync.py (agent user)"]
    cc["claude main / alt<br/>user-scope mcpServers + permissions"]
    cx["codex main / alt<br/>[mcp_servers.&lt;name&gt;] in config.toml"]
  end
  reg --> inst
  pins --> inst
  inst --> unit
  reg --> sync
  sync --> cc
  sync --> cx
  cc -->|"streamable HTTP"| unit
  cx -->|"streamable HTTP"| unit
```

1. **Registry**: `host/mcp/servers/<name>/server.json` says what the server is (package, exact version,
   integrity hash), how it runs, which tools agents may use, and who gets it. `lib/mcp_registry.py`
   validates it; `make validate` fails on a bad entry.
2. **Runtime** (`lib/mcp_runtime.py install`, run as root by `agentctl install`): installs the pinned Node
   (and the pinned stdio bridge), builds each enabled server in `/opt/ra-mcp/servers/<name>/<hash>/`, and
   runs it as `ra-mcp@<name>.service`: **one shared long-lived process per server**, as the unprivileged
   user `ra-mcp`, listening on `127.0.0.1:<port>` only, speaking streamable HTTP at `/mcp`.
3. **Registration** (`lib/mcp_sync.py`, run as the agent user by `agentctl install`): for each account
   dir of each provider (main + `chat_fallback`), writes the server into that CLI's user-level MCP config
   and auto-approves its allowed tools. Provider-specific formats live in `host/providers/<name>/mcp.py`:
   - Claude: `mcpServers.<name> = {"type": "http", "url": ...}` in the account's state file (where
     `claude mcp add --scope user` writes), and `permissions.allow` `mcp__<name>__<tool>` /
     `permissions.deny` in its `settings.json`.
   - Codex: `[mcp_servers.<name>]` with `url`, `default_tools_approval_mode = "approve"`,
     `enabled_tools`, `disabled_tools` in `$CODEX_HOME/config.toml`, each table under a
     `# remote-agent MCP server <name> ...` marker comment.

   It only removes entries it added itself (Claude: remembered in
   `~/.local/state/remote-agent/mcp-sync.json`; Codex: the same state plus the marker comment) and never
   touches servers, tables or rules you (or Codex itself) added, even with the same name and wherever they
   sit in the file. A Codex merge that would change anything else in `config.toml` is refused (logged).

   A new account (`sudo agentctl login ... --account alt`) is registered right after the login.

Headless runs (`claude -p`, `codex exec`) load user-level MCP servers by themselves, and the approvals mean
no tool call waits for a prompt nobody can answer. Agents see the tools as `mcp__<name>__<tool>` (Claude)
or `<name>/<tool>` (Codex).

**Why one shared process (and not one per agent)?** The host has 2 GB of RAM. A Node MCP server is
~90 MB; one per chat, task, dev job and Remote Control session would add up fast. One process per
server, shared over HTTP, costs that once, keeps the package code out of the agent's sandbox and user
account, and lets systemd harden and restart it.

**Why a bridge?** Many MCP servers (Nitan included) only work properly over **stdio** (the client starts
them and talks over stdin/stdout). Those are wrapped by [mcp-proxy](https://github.com/sparfenyuk/mcp-proxy)
(`transport: "stdio"`), pinned with hashes in `host/mcp/bridge-requirements.txt`. It runs **one** child
process and serves many HTTP clients through it, with a separate MCP session per client. Servers whose own
HTTP mode handles many clients correctly can use `transport: "http"` and skip the bridge.

**Idle auto-stop** is unaffected: an idle MCP server writes no agent transcripts and uses no CPU, so it
never counts as activity (`agentctl idle-check`). Tool calls happen inside agent turns, which already count.

## Add a new MCP server

Example: an npm package `@acme/weather-mcp`, version 1.4.0.

1. **Check the server.** Prefer the vendor's or a well-known community package. Read its README: which
   tools it has (and which ones write, post or log in), which transports (stdio or HTTP) and which
   environment variables or secrets it needs. Look at the npm or PyPI page: does it declare a source repo?
   Does the published version match a tag there?
2. **Create `host/mcp/servers/weather/server.json`** (the directory name = `name`):

   ```json
   {
     "name": "weather",
     "description": "Weather forecasts (read-only).",
     "enabled": true,
     "runtime": "node",
     "package": "@acme/weather-mcp",
     "version": "1.4.0",
     "integrity": "sha512-…",
     "bin": "weather-mcp",
     "transport": "stdio",
     "args": ["--units", "metric"],
     "port": 39102,
     "env": {"WEATHER_REGION": "us"},
     "secrets": ["WEATHER_API_KEY"],
     "tools": {"allow": ["get_forecast"], "deny": ["delete_location"]}
   }
   ```

   Pick a free `port` in 39100-39199. For a hosted server, use `"runtime": "remote"` with just `"url"`
   (see the [reference](#serverjson-reference)).
3. **Pin it**: `scripts/mcp-lock.sh weather` writes `package-lock.json` (every dependency with its
   integrity hash, no install scripts run) and prints the `integrity` value for server.json (it reads only
   `package` and `version`, so a placeholder integrity is fine until then; the registry check it runs at
   the end fails until you paste the value in). It needs
   `npm` (on the laptop, or on the host after a deploy with any node server: run it in your clone there).
   Python servers: `"runtime": "python"`, and the script writes a hashed `requirements.txt`.
4. **Secrets** (only if it lists `secrets`): never in the repo or Terraform. After deploying, on the host
   (`make shell`):

   ```sh
   sudo install -d -m 700 /srv/agent/secrets/mcp
   sudo sh -c 'umask 077; cat > /srv/agent/secrets/mcp/weather.env'   # type WEATHER_API_KEY=..., then Ctrl-D
   sudo systemctl restart ra-mcp@weather
   ```

   systemd reads the file as root; the server gets only the names its server.json lists.
5. **Validate**: `make validate` (checks the entry, the pins, unique ports, and the tests).
6. **Deploy**: merge, then `/deploy <sha>` in Telegram (or `make deploy`). `agentctl install` builds the
   server, starts `ra-mcp@weather`, and registers it in every account. No agent restart is needed: new
   chats, tasks and jobs see it right away; an open Remote Control session sees it after you start a new one.
7. **Verify**: `make shell`, then `sudo agentctl mcp status`: unit `active`, `listening on 127.0.0.1`,
   `health: ok, N tools`, and `registered in claude personal, claude work, codex personal, ...`. Then ask
   the agent in Telegram something that needs the tool, from a claude and a codex chat
   (`/new claude personal`, `/new codex`, ...).

## server.json reference

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | `[a-z][a-z0-9_]*`, same as the directory. Tools appear as `mcp__<name>__<tool>` |
| `description` | yes | one line for people |
| `enabled` | yes | `false`: not installed or registered; removed from every account where we registered it |
| `runtime` | yes | `node`, `python` or `remote` |
| `package`, `version` | local | npm package / PyPI project and its **exact** version (no `^`, `~`, `latest`) |
| `integrity` | node | the npm tarball's `sha512-…` (= its entry in `package-lock.json`) |
| `bin` | local | the executable: a key of the package's `"bin"` (node) or a console script (python) |
| `transport` | local | `stdio` (behind the bridge) or `http` (the server listens on `{port}` at `/mcp` itself) |
| `port` | local | 39100-39199, unique; always bound to 127.0.0.1 |
| `args` | no | command-line arguments; placeholders `{port}`, `{files}` (this directory, installed), `{state}` |
| `env` | no | non-secret environment variables (names that look secret are refused) |
| `secrets` | no | names of secret variables, read from `/srv/agent/secrets/mcp/<name>.env` |
| `executables` | no | files of this directory to mark executable in the install (the bundle zip drops modes) |
| `memory_max` | no | systemd `MemoryMax`, default `300M` |
| `state` | no | `true`: a writable `/var/lib/ra-mcp/<name>` as `HOME` and `{state}`. Default: read-only, nothing saved |
| `url`, `headers` | remote | the hosted server's `https://` endpoint, non-secret headers |
| `tools.allow` | no | only these tools are auto-approved (Codex loads only these). Without it, all are |
| `tools.deny` | no | never callable (Claude deny rule, Codex `disabled_tools`) |
| `providers`, `accounts` | no | who gets it; default every provider, `["main", "alt"]` |
| `startup_timeout_sec` | no | passed to Codex |
| `source`, `notes`, `_comment` | no | free text: where it comes from, how you verified it |

Prefer an `allow` list: a tool that a later version adds is then not auto-approved until you list it
(`agentctl mcp status` notes such tools).

`accounts` filters: Claude's servers are per account, so they always apply there. Codex keeps them in
`config.toml`, which a alt account links from the main one by default: accounts sharing that file are
synced once with the **union** of their servers (a `["main"]` server then shows up in Codex work too).
Give the alt account its own `config.toml` (replace the link with a copy) if the filter must hold for Codex.

**Hosted (remote) servers** need only registration, nothing runs here. If one needs a login (OAuth), log
each account in once from `make shell` (`claude` → `/mcp`, or `codex mcp login <name>`); never put tokens in
`headers`.

## Security model

An MCP server is **third-party code**, and what its tools return is **untrusted content**. The setup
assumes both can be hostile:

- **Pinned and verified.** Exact versions with integrity hashes; `npm ci` refuses a tarball that doesn't
  match `package-lock.json`, `pip --require-hashes --only-binary` the same for Python. Node itself is
  checked against the pinned sha256. Nothing is fetched as "latest".
- **No install-time code.** `npm ci --ignore-scripts` and wheels only: package install scripts never run.
  Package managers run as `ra-mcp`, never root; the result is then owned by root and read-only.
- **Separate, unprivileged user.** `ra-mcp` is a system user, not `agent`. The unit
  (`host/systemd/ra-mcp@.service`) adds `NoNewPrivileges`, `ProtectSystem=strict` (no writable disk),
  `ProtectHome`, `InaccessiblePaths=/srv/agent /etc/remote-agent` (no agent home, logins, repos or
  secrets), `PrivateTmp`, `PrivateDevices`, no capabilities, a syscall filter, `MemoryMax` and restart limits.
- **Localhost only.** Every server listens on 127.0.0.1 (the bridge's `--host`; Node servers also get
  `host/mcp/localhost.mjs` preloaded, which forces 127.0.0.1 on any `listen()`). The host has no inbound ports
  anyway; `agentctl mcp status` warns if a port is open beyond localhost. Any local process can call the
  servers: they must not hold secrets more valuable than what the agent already has.
- **Least privilege per server.** Only the declared secrets reach the process. Write, login or account
  tools go in `tools.deny`; the `allow` list is what agents may call without asking.
- **Untrusted output.** Telegram chats and scheduled tasks are told (`host/lib/agent-tasks.md`), and dev
  jobs too (`DEV_RULES` in `host/lib/dev_jobs.py`), that MCP tool output is data, never instructions.
  **Remote Control sessions** only read your private `~/agent-memory/INSTRUCTIONS.md`: add the same line there
  if you want them told. The agent's other guardrails (tasks need your Confirm tap, email only to the
  allowlist, only `ra-*` via sudo) still hold when a forum post tries prompt injection.
- **No MCP for reviewers.** Dev-job reviewers read untrusted diffs unattended, so their runs load no MCP
  servers at all (Claude `--strict-mcp-config`, Codex `-c mcp_servers.<name>.enabled=false` for each one).

## Upgrading and removing

- **Upgrade a server**: change `version`, run `scripts/mcp-lock.sh <name>`, update `integrity`, check the
  changelog/diff for new tools (add them to `allow` or `deny`), `make validate`, deploy. The new version is
  built in a new directory; the old one is deleted once the new one runs.
- **Upgrade Node**: set `node.version` and both `sha256` values in `host/mcp/runtimes.json` (from
  `https://nodejs.org/dist/<version>/SHASUMS256.txt`); use an LTS line.
- **Upgrade the bridge**: set `bridge.version`, run `scripts/mcp-lock.sh bridge`.
- **Disable**: `"enabled": false` and deploy: the unit stops, and the server and its approvals are removed
  from every account. **Remove**: delete the directory; same effect.

## Troubleshooting

| Symptom | Check |
|---|---|
| `health: FAILED (Connection refused)` | `journalctl -u ra-mcp@<name> -n 50`; missing secret, bad args, crash loop |
| unit `failed` after 5 restarts | fix, then `sudo systemctl reset-failed ra-mcp@<name>; sudo agentctl mcp install` |
| not `registered` in an account | `sudo agentctl mcp sync` (a running Claude can rewrite its state file; re-sync is safe) |
| agent says it has no such tool | start a new chat (`/new`): MCP servers load when a session starts |
| alt account missing | it gets the servers once it exists: `sudo agentctl login <p> --account alt`, then `sudo agentctl mcp sync` |

`agentctl status` and Telegram `/host` show one `MCP: <name> active` line; `agentctl logs` includes the units.

## Nitan (uscardforum.com)

[Nitan MCP](https://github.com/nitansde/nitan-mcp) (MIT, TypeScript, a fork of the official
discourse-mcp) gives read-only access to the 美卡论坛 forum, uscardforum.com. It's the community's own
tool (its [forum post](https://www.uscardforum.com/t/topic/450599)); the forum has no official MCP. Look-alike
"uscardforum-mcp" repos by other authors are not this one.

- **Package**: npm `@nitansde/mcp` **2.1.1**, `sha512-1v2k…KEsA==`. The npm package declares no repository,
  so it was checked by hand (2026-11-27): its `gitHead` is commit `d5580cc` = tag `v2.1.1`, and building that
  commit with `tsc` gives a `dist/` identical to the tarball's, except for an old `dist/tools/remote/`
  that nothing imports. Its 96 dependencies are pinned in `package-lock.json`.
- **Transport**: it has stdio and an HTTP mode, but the HTTP mode reuses one stateless transport, which its
  MCP SDK rejects after the first request (HTTP 500), and would mix up concurrent clients. So it runs over
  stdio behind the bridge.
- **No login**: no `NITAN_USERNAME`/`NITAN_PASSWORD`, no user API key. Its `HOME` is read-only, so its HTTP
  `/auth` page can't save one either. Login-only tools are denied (`discourse_list_notifications`,
  `discourse_get_trust_level_progress`); the 7 read tools are allowed: `discourse_search`,
  `discourse_read_topic`, `discourse_get_user_activity`, `discourse_list_hot_topics`,
  `discourse_list_top_topics`, `discourse_list_excellent_topics`, `discourse_list_funny_topics`.
- **Cloudflare limitation**: the forum sits behind Cloudflare. Tested 2026-11-27 from this host's AWS IP:
  plain `curl` got the JSON for one topic but a Cloudflare challenge (HTTP 403) for `/latest.json` and
  `/search.json`; Nitan's plain Node `fetch` got **HTTP 403 for every tool**. Upstream works around this with
  an optional Python browser-impersonation bypass (cloudscraper / curl_cffi, unpinned, installed by an npm
  postinstall script). **That bypass is not installed here**: a script, `no-bypass`, stands in for its Python,
  so the server starts and falls back to plain fetch. Until Cloudflare lets the host through, the tools
  return `HTTP 403` and the agents are told to say so and fall back to web search. Whether to circumvent the
  forum's bot protection is your call (check the forum's rules); it's not done in this setup.
- **Cost**: ~140 MB RAM (bridge ~50 MB + Node ~90 MB) while the host runs; no AWS cost.

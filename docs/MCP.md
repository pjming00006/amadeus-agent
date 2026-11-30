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
- [seats.aero (hosted)](#seatsaero-hosted), the first hosted server, with its OAuth login runbook
- [Google Flights](#google-flights), the first Python server (cash fares, unofficial)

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
   Python servers: `"runtime": "python"`, and the script writes a hashed `requirements.txt`. Extras go
   in `"extras": ["mcp"]` (locked as `package[mcp]==version`). A dependency the package declares but never
   imports, and that has no wheel, goes in `"omit"`: the script leaves it out of the lock (the install is
   `--no-deps`, so nothing pulls it back in). pip-compile still builds an sdist's metadata, which runs its
   `setup.py`: read it first, or run the resolve in `ra-sandbox` as for [Google Flights](#google-flights).

   **A node server that needs Python packages** (e.g. a helper script it spawns, like Nitan's Cloudflare
   bypass) gets its **own Python env**: add `"python": {"packages": ["curl_cffi==0.17.0"]}` (top-level
   packages, exact versions) and pass `{python}` where the server wants an interpreter
   (`"args": ["--python_path", "{python}"]`). `scripts/mcp-lock.sh <name>` then also writes
   `python-requirements.txt`: every dependency pinned with the `--hash` of every wheel (all platforms).
   `agentctl install` builds it with the stdlib `python3 -m venv` into
   `/opt/ra-mcp/servers/<name>/<hash>/pyenv/`, one env per server, never shared, never system pip, with the
   same rules as the bridge: `pip --require-hashes --no-deps --only-binary=:all:`. So every package needs a
   wheel for **linux aarch64** (the host is arm64) and the host's Python (3.12): check the PyPI "Download
   files" list before pinning; the install fails rather than building from source.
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
| `name` | yes | lowercase letters and digits, parts joined by one `_` or `-` (`seats-aero`), max 31; same as the directory. Tools appear as `mcp__<name>__<tool>` |
| `description` | yes | one line for people |
| `enabled` | yes | `false`: not installed or registered; removed from every account where we registered it |
| `runtime` | yes | `node`, `python` or `remote` |
| `package`, `version` | local | npm package / PyPI project and its **exact** version (no `^`, `~`, `latest`) |
| `integrity` | node | the npm tarball's `sha512-…` (= its entry in `package-lock.json`) |
| `bin` | local | the executable: a key of the package's `"bin"` (node) or a console script (python) |
| `transport` | local | `stdio` (behind the bridge) or `http` (the server listens on `{port}` at `/mcp` itself) |
| `port` | local | 39100-39199, unique; always bound to 127.0.0.1 |
| `args` | no | command-line arguments; placeholders `{port}`, `{files}` (this directory, installed), `{state}`, `{python}` (the server's Python env's interpreter) |
| `env` | no | non-secret environment variables (names that look secret are refused) |
| `secrets` | no | names of secret variables, read from `/srv/agent/secrets/mcp/<name>.env` |
| `executables` | no | files of this directory to mark executable in the install (the bundle zip drops modes) |
| `memory_max` | no | systemd `MemoryMax`, default `300M` (it covers the bridge, the server and anything it spawns) |
| `python` | no | node only: `{"packages": ["name==1.2.3", ...]}`, the server's own Python env (`{python}`), locked in `python-requirements.txt` |
| `extras` | no | python only: the package's extras to lock with it (`["mcp"]` → `package[mcp]==version`) |
| `omit` | no | python only: declared dependencies it never imports, left out of `requirements.txt` (e.g. sdist-only ones) |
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

**Hosted (remote) servers** need only registration, nothing runs here: no unit, no port, no lock file.
`agentctl mcp status` probes the URL anonymously (so it lists only the tools an anonymous client gets) and
`/host` shows `<name> remote`. If one needs a login (OAuth), log each CLI account in once (the
[seats.aero runbook](#log-in-to-seatsaero-pro-once-per-account) works for any OAuth server); never put
tokens in `headers` (names that look secret, and `Authorization`, are refused). Keep `tools.allow` to the
tools you checked: a login often adds tools, and those must not be auto-approved by accident.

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
  secrets), `PrivateTmp`, `PrivateDevices`, no capabilities, a syscall filter, `MemoryMax` and restart limits,
  and `IPAddressDeny` for the instance metadata endpoint (no host-role credentials).
- **Localhost only.** Every server listens on 127.0.0.1 (the bridge's `--host`; Node servers also get
  `host/mcp/localhost.mjs` preloaded, which forces 127.0.0.1 on any `listen()`). The host has no inbound ports
  anyway; `agentctl mcp status` warns if a port is open beyond localhost. Any local process can call the
  servers: they must not hold secrets more valuable than what the agent already has.
- **Least privilege per server.** Only the declared secrets reach the process. Write, login or account
  tools go in `tools.deny`; the `allow` list is what agents may call without asking.
- **Untrusted output.** Telegram chats and scheduled tasks are told (`host/lib/agent-tasks.md`), and dev
  jobs too (`host/lib/dev-job-rules.md`), that MCP tool output is data, never instructions.
  **Remote Control sessions** only read your private `~/agent-memory/INSTRUCTIONS.md`: add the same line there
  if you want them told. The agent's other guardrails (tasks need your Confirm tap, email only to the
  allowlist, only `ra-*` via sudo) still hold when a forum post tries prompt injection.
- **No MCP for reviewers.** Dev-job reviewers read untrusted diffs unattended, so their runs load no MCP
  servers at all (Claude `--strict-mcp-config`, Codex `-c mcp_servers.<name>.enabled=false` for each one).

## Upgrading and removing

- **Upgrade a server**: change `version`, run `scripts/mcp-lock.sh <name>`, update `integrity`, check the
  changelog/diff for new tools (add them to `allow` or `deny`), `make validate`, deploy. The new version is
  built in a new directory; the old one is deleted once the new one runs.
- **Upgrade a server's Python env**: change the versions in `python.packages`, run
  `scripts/mcp-lock.sh <name>` (re-pins the whole tree, transitive dependencies included, to the newest
  versions that fit), check arm64 wheels exist, `make validate`, deploy. Re-running the script without
  changing anything also picks up newer transitive dependencies (e.g. `certifi`'s CA bundle). A changed
  lock is a new `<hash>` directory, so the switch is atomic and the old env is deleted. An Ubuntu upgrade
  that changes the system Python's minor version also gets a new directory (the version is in the hash).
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
| a tool returns `HTTP 403` | the server's Cloudflare bypass (if any) stopped working: see the server's section below |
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
- **Cloudflare bypass** (owner's decision, **approved 2026-11-27**, for this read-only, no-login,
  low-volume use): the forum sits behind Cloudflare, which answers plain requests from this host's AWS IP
  with a challenge (HTTP 403; plain `curl` and Nitan's Node `fetch` got 403 for `/latest.json`,
  `/search.json` and every tool). Upstream ships an optional Python bypass; here it runs on Nitan's own
  locked env (`"python"` in its server.json, `python-requirements.txt`):
  - **curl_cffi 0.17.0** (+ `cffi`, `pycparser`, `certifi`; arm64 wheels, bundles `libcurl-impersonate`).
    Per request, Nitan spawns `{python} dist/http/curl_cffi_wrapper.py`, sends
    `{"url", "method", "headers", "body", "cookies", "timeout"}` as JSON on stdin and reads
    `{"success", "status", "headers", "body", "cookies"}` from stdout. The wrapper impersonates Chrome's TLS
    and HTTP/2 fingerprint (`chrome110`) and first GETs the forum's home page (so each tool call is about two
    requests to the forum). `--python_path {python} --bypass_method curl_cffi`.
  - **cloudscraper is not installed**: from this IP it got 403 on every page, and upstream's default
    `both` mode tries cloudscraper first and gives up on its 403 without trying curl_cffi. The startup
    import check (`import cloudscraper, curl_cffi`) therefore logs a harmless *"Python dependencies are not
    fully installed"* warning in `journalctl -u ra-mcp@nitan`; ignore it.
  - **If the bypass breaks** (Python missing or crashing), upstream falls back to plain `fetch`, so the tool
    returns `HTTP 403` as a normal tool error and the server keeps running; agents are told to say so and
    fall back to web search. Verified by pointing `--python_path` at a missing file.
  - **Limits**: no login or cookies of ours (only Cloudflare's own session cookies, in memory), the same 7
    read tools, no extra traffic beyond what agents ask for. Upstream has no rate limiter of its own (its
    `concurrency` option is unused); volume stays low because tools are called only inside agent turns.
  - **Risk**: Cloudflare changes its checks; impersonation may stop working at any time (or the forum may
    tighten its rules). Then the tools go back to `HTTP 403`. Try a newer curl_cffi first (upgrade the
    pin, above); if that doesn't help, the remaining upstream option is its browser fallback
    (`--browser_fallback_enabled`, Playwright/Chromium: hundreds of MB, not set up here).
  - **Hardening**: the helper runs inside `ra-mcp@nitan` with the same unit. Checked with `strace`: it
    opens no file for writing (no `HOME`, cache or temp files), uses only `AF_INET`/`AF_INET6` sockets and
    syscalls within `@system-service`; peak RSS ~32 MB per request, so `MemoryMax=300M` stays.
- **Live check, 2026-11-27, from this host** (built with `mcp_runtime.ensure_server` into a scratch
  `MCP_HOME`, the server run over stdio with `mcp_runtime.command`'s argv and environment):

  | Tool | Result |
  |---|---|
  | `discourse_search` ("chase sapphire") | **pass**, 5 results |
  | `discourse_list_hot_topics` | **pass** |
  | `discourse_list_top_topics` (weekly) | **pass** |
  | `discourse_read_topic` (topic 548367) | **pass** |
  | `discourse_get_user_activity` | **pass** |
  | any tool, bypass disabled (plain `fetch`) | HTTP 403 (clean tool error) |

  Debug logs confirmed the requests went through curl_cffi (`curl_cffi GET .../hot.json -> 200`).
- **Cost**: ~140 MB RAM (bridge ~50 MB + Node ~90 MB) while the host runs, plus ~32 MB per request
  while the Python helper runs (well under a second); ~70 MB of disk for its env; no AWS cost.

## seats.aero (hosted)

[seats.aero](https://seats.aero/mcp)'s **official** MCP server: award-flight availability and points
prices (seats.aero's cache of what the mileage programs show), award routes, airports and bank/card points
transfer partners. It's hosted by seats.aero, so nothing runs on this host: `"runtime": "remote"`,
`"url": "https://seats.aero/mcp"` (streamable HTTP), no headers.

- **Checked 2026-11-27 from this host** (anonymous `initialize` + `tools/list`, as `agentctl mcp status`
  does): `serverInfo` seats.aero 1.0.0, protocol `2025-06-18`, **8 tools, each annotated
  `readOnlyHint: true`, `destructiveHint: false`**: `get_capabilities`, `get_flight_details`, `get_flights`,
  `list_routes`, `list_transfer_partners`, `list_transfer_program_mileage_programs`, `search_airports`,
  `search_help_docs`. Those 8 are `tools.allow`, nothing else. Registered with both CLIs from a scratch
  `HOME`: `claude mcp get seats-aero` → *Connected*, `codex mcp list` → `seats-aero ... enabled, Not logged in`
  (Codex sees it supports OAuth). A `get_flights` call (SFO→NRT) returned flights with `minutes_old` and a
  "View on seats.aero" link.
- **Anonymous** (what agents get until you log in): departures within the next **60 days**, cached
  results only, at most 50 per page, **1,000 requests per IP per day**, shared by every agent and account on
  this host (they all use the host's IP). `get_capabilities` reports the current limits and OAuth scope
  (anonymous: `seats.reference.read seats.awards.read`).
- **Pro** (your subscription) needs an OAuth login **per CLI account**: a year ahead, live search, deals,
  United upgrade space, alerts. Live searches spend your Pro account's own allowance; agents are told to
  prefer cached searches and live-search only when you ask.
- **Write tools.** seats.aero's OAuth metadata (`/.well-known/oauth-authorization-server`) lists write
  scopes: `seats.alerts.create`, `seats.alerts.expire`, `seats.pricing.write`, `seats.settings.write`,
  `seats.routes.request`. The Pro tools behind them aren't visible anonymously, so their names aren't known
  yet. They are **not** auto-approved: Codex loads only `enabled_tools` (= `tools.allow`), so it doesn't
  even see them; Claude asks first in an interactive session, but **Telegram chats run Claude in
  `chat_permission_mode` (default `auto`)**, where an unlisted tool may still run if Claude's auto-mode
  check lets it. `tools.deny` is the only hard block and needs exact names, so do the
  [follow-up](#after-the-first-login-follow-up-pr) right after the first Claude login. Agents are also told
  never to create, change or expire alerts unless you ask for exactly that.

### Log in to seats.aero Pro (once per account)

The OAuth redirect goes to `http://localhost:<random port>/callback` **on the host**, which your browser
can't reach (no inbound ports). Both CLIs handle that with `--no-browser`: they print the authorization
URL, you sign in on your laptop or phone, the browser then fails to load the `localhost` page, and you copy
that failed page's full URL (it carries `code=` and `state=`) from the address bar and paste it back into
the CLI. No port forwarding needed. (Checked 2026-11-27 with Claude Code 2.1.331 and codex-cli 0.172.0:
both print the URL and wait for the pasted callback; the sign-in itself wasn't done, it needs your account.)

Run it from the laptop, in a real terminal (Claude refuses without a TTY; `make shell` is one):

```sh
make shell
sudo -iu agent
cd ~
```

**Claude, personal** (`~/.claude.json` + `~/.claude/`):

```sh
claude mcp login --no-browser seats-aero
```

**Claude, work** (the same, with the alt account's config dir; that's how `agentctl` selects it,
`lib/accounts.py`):

```sh
CLAUDE_CONFIG_DIR=~/.claude-alt claude mcp login --no-browser seats-aero
```

Each prints `Visit this URL to authorize:` and the URL, then `Or paste the redirect URL here:`. Open the
URL (on a phone: copy it into the browser), sign in to seats.aero with your Pro account and approve. The
browser lands on `http://localhost:NNNNN/callback?code=...&state=...` and shows an error page: copy that
whole URL, paste it at the prompt, Enter. Claude asks for every scope the server offers (it has no scope
option), so the consent screen will list alert creation too; that's what the follow-up `tools.deny` is for.
The token goes into that account's `.credentials.json` (`~/.claude/` or `~/.claude-alt/`); `tg-send`
already refuses those files.

**Codex, main and alt** (`CODEX_HOME` per account; the alt account's `config.toml` is a link to the
personal one, but its tokens are its own). Codex can **request read scopes only**, so alert/settings
writes are refused by seats.aero itself, whatever tool is called (if seats.aero's consent screen still
lists write access, it ignored the request: say so in the follow-up PR):

```sh
SCOPES=seats.profile.read,seats.reference.read,seats.awards.read,seats.awards.live,seats.pricing.read,seats.alerts.read,seats.settings.read
codex mcp login --no-browser --scopes "$SCOPES" seats-aero
CODEX_HOME=~/.codex-alt codex mcp login --no-browser --scopes "$SCOPES" seats-aero
```

It prints `Authorize the MCP server by opening this URL in your browser:`, the URL, then
`Callback URL (input hidden):`: paste the same way (the input is hidden, just paste and press Enter).
Drop `--scopes` if you ever want Codex to manage alerts. Codex keeps the token per `CODEX_HOME` (the OS
keyring if there is one, else `$CODEX_HOME/.credentials.json`; `mcp_oauth_credentials_store` in
`config.toml` picks).

**Confirm**, still as `agent`:

```sh
codex mcp list                                   # seats-aero: Auth no longer "Not logged in"
CODEX_HOME=~/.codex-alt codex mcp list
claude mcp get seats-aero                        # Status: Connected
CLAUDE_CONFIG_DIR=~/.claude-alt claude mcp get seats-aero
```

Then in `claude` (and `CLAUDE_CONFIG_DIR=~/.claude-alt claude`) type `/mcp`, pick `seats-aero`: it shows
*authenticated* and **View tools** lists every tool the login unlocked. Finally ask an agent in Telegram
(`/new claude`, `/new codex`, and the alt accounts) to "call seats-aero get_capabilities": with Pro its
`scope` lists more than `seats.reference.read seats.awards.read` and `live_search` is `true`.
`sudo agentctl mcp status` still shows the anonymous 8 tools: its probe never uses your login.

Nothing else is needed: new chats, tasks and dev jobs pick the token up; an open Remote Control session
after you start a new one. Tokens refresh themselves (`refresh_token`). Re-deploys and `agentctl mcp sync`
don't touch them (they rewrite only the server entry, which stays the same).

**Log out / revoke**:

```sh
claude mcp logout seats-aero
CLAUDE_CONFIG_DIR=~/.claude-alt claude mcp logout seats-aero
codex mcp logout seats-aero
CODEX_HOME=~/.codex-alt codex mcp logout seats-aero
```

That deletes the local tokens; the server then works anonymously again. To also cut access on seats.aero's
side (e.g. the host may be compromised), remove the authorized/connected app in your seats.aero account
settings (look for connected apps or API/MCP access; this page wasn't checked here, so ask seats.aero support
if you can't find it), or change your password. seats.aero has an OAuth revocation endpoint
(`https://seats.aero/mcp/oauth/revoke`), which the CLIs may call on logout.

### After the first login: follow-up PR

1. In `claude` → `/mcp` → `seats-aero` → **View tools**, note every tool name and whether it reads or
   writes (its description / annotations).
2. Open a PR changing `host/mcp/servers/seats-aero/server.json`:
   - add the **read-only** Pro tools (live search, deals, United upgrade space, price history...) to
     `tools.allow`;
   - put **every alert-writing tool** (create / update / expire / delete alerts) and any settings,
     pricing-write or route-request tool in `tools.deny` (Claude deny rule, Codex `disabled_tools`);
   - update the tool list and date in this section and in `source.verified`.
3. `make validate`, merge, `/deploy <sha>`; then `sudo agentctl mcp status` and check
   `permissions.deny` in `~/.claude/settings.json` lists the alert tools.

Until then, prefer Codex chats (read-only scopes, Pro tools not loaded) for Pro searches, or log in only
Codex first.

## Google Flights

[Fli](https://github.com/punitarani/fli) (MIT, Python, PyPI project `flights`) searches **Google Flights**
for **cash fares** and schedules. Google has no public Flights API: Fli calls the same web endpoints the
Google Flights page uses (scraping), with Chrome TLS impersonation (curl_cffi). **Unofficial**, approved by
the owner on **2026-11-29** for low-volume, read-only personal use. No API key, no login, no Google account.

- **Package**: `flights` **0.11.1** with its `mcp` extra (`"extras": ["mcp"]`; fastmcp 4.2.6, mcp 2.3.0,
  curl_cffi 0.17.0), the whole tree (72 packages) hash-locked in `requirements.txt`. Checked 2026-11-30: the PyPI
  wheel (`sha256 22761c1b…`) has a `fli/` identical to tag `v0.11.1` = commit `f43a92d`. Source review: it
  talks only to `www.google.com`, reads only `FLI_TIMEOUT`, `FLI_SOCS_COOKIE` (Google's consent cookie; a
  built-in default) and CA-bundle variables (plus `HOST`/`PORT` in its HTTP mode, unused here), and has no
  subprocess or `eval`.
- **`ratelimit` is omitted** (`"omit"`): `flights` declares it but never imports it, and it is sdist-only,
  which the wheels-only install refuses.
- **Transport**: stdio (`fli-mcp`) behind the bridge.
- **Tools**: every one is annotated `readOnlyHint: true`. Allowed: `search_flights` (one-way or round trip;
  cabin, stops, airlines, times), `search_dates` (cheapest dates in a range), `search_explore` (cheap
  destinations from an airport), `find_airports` (local airport lookup, no network). **Denied:
  `get_booking_options`**: broken upstream (Google now requires a browser-signed `x-goog-batchexecute-bgr`
  header, [punitarani/fli#223](https://github.com/punitarani/fli/issues/223)). Allow it again only after an
  upgrade that fixes it.
- **Results** carry a Google Flights `booking_url` (per flight and per search). Agents are told to give that
  link, say when they searched, note that prices change, use `seats-aero` for award prices, and group
  round-trip results by outbound (each outbound repeats once per return).
- **Live check, 2026-11-30**, in `ra-sandbox` from this host's IP, installed exactly like the host does
  (`pip --require-hashes --no-deps --only-binary=:all:` on arm64 Python 3.12) and run behind the pinned
  `mcp-proxy`: `search_flights` SFO→JFK one-way (22 results, 1.3 s), SJC→HNL round trip (14), SFO→NRT
  business (8), OAK→LAS Southwest only (11); `search_dates` SFO→SEA January 2027 (30 of 31 dates priced);
  `find_airports`. `search_explore` was refused by Google (error 13, `retryable: true`); upstream says
  Google refuses about 40% of explore requests, so agents retry once. Only `www.google.com` was contacted.
- **Risk**: Google can change its pages or block the host's IP at any time; then searches fail with a tool
  error and agents fall back to web search. Upgrade Fli first (below).
- **Cost**: ~230 MB RAM (bridge ~55 MB + server ~140-175 MB), `memory_max` 400M; ~260 MB of disk for the
  envs; no AWS cost.

### Upgrade Fli

1. Check the [releases](https://github.com/punitarani/fli/releases) and the diff for new tools or env
   variables; check whether `get_booking_options` works again (#223).
2. Set `version`, then resolve the lock. pip-compile builds `ratelimit`'s metadata from its sdist (runs its
   `setup.py`), so on the host run the resolve in the sandbox (`ra-sandbox fetch --ref <tag>
   https://github.com/punitarani/fli`, then `ra-sandbox run --net on` with a venv holding the repo's
   `pip-tools` version and `pip-compile --generate-hashes --strip-extras --allow-unsafe` on
   `flights[mcp]==<version>`); on a laptop `scripts/mcp-lock.sh google-flights` does it directly. Either way
   `ratelimit` must end up only as the `# ... omitted` comment (`python3 host/lib/mcp_registry.py omit
   google-flights host/mcp/servers/google-flights/requirements.txt`).
3. Redo the wheel-vs-tag check and update `source.commit` / `source.verified` and this section.
4. `make validate`, merge, `/deploy <sha>`; then on the host `sudo agentctl mcp status` and the live
   smoke test: `RA_MCP_LIVE=1 make test` (it runs one `search_flights` through the running server).

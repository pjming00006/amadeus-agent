# MCP servers: extra tools for every agent

**MCP** (Model Context Protocol) is a standard way to give an AI agent extra tools. An *MCP server* is a
small program that offers tools, for example "search the forum" or "read topic 123". The agent CLI (Claude
Code, Codex) is the *MCP client*: it connects to the server, lists its tools and calls them when they help.
One server works with every MCP client, so we set it up once and every agent on the host can use it.

This host runs MCP servers centrally. You add a server by dropping **one directory** into
`host/mcp/servers/` and deploying. After that, every provider (claude, codex), every login account
and every context (Telegram chats, scheduled tasks, dev jobs, Remote Control sessions) can call it.

- [How it works](#how-it-works)
- [Add a new MCP server](#add-a-new-mcp-server) (step by step)
- [server.json reference](#serverjson-reference)
- [Security model](#security-model)
- [Upgrading and removing](#upgrading-and-removing)
- [Troubleshooting](#troubleshooting)
- [Nitan (uscardforum.com)](#nitan-uscardforumcom), the first server
- [seats.aero (hosted)](#seatsaero-hosted), the first hosted server, with its OAuth login runbook
- [Google Flights](#google-flights), the first Python server (cash fares, unofficial)
- [Google Hotels](#google-hotels), hotel cash prices (unofficial), with our stand-in for an sdist-only dependency
- [Browser](#browser), our own server: headless Chromium for JS-heavy pages (read and navigate only)

## How it works

```mermaid
flowchart LR
  subgraph repo["host/mcp/ (in git)"]
    reg["servers/&lt;name&gt;/server.json<br/>+ package-lock.json"]
    pins["runtimes.json<br/>Node + bridge pins"]
  end
  subgraph host["agent host"]
    inst["agentctl install<br/>lib/mcp_host/mcp_runtime.py install (root)"]
    unit["ra-mcp@&lt;name&gt;.service<br/>user ra-mcp, 127.0.0.1:&lt;port&gt;"]
    sync["lib/mcp_host/mcp_sync.py (agent user)"]
    cc["claude, every account<br/>user-scope mcpServers + permissions"]
    cx["codex, every account<br/>[mcp_servers.&lt;name&gt;] in config.toml"]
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
   integrity hash), how it runs, which tools agents may use, and who gets it. `lib/mcp_host/mcp_registry.py`
   validates it; `make validate` fails on a bad entry.
2. **Runtime** (`lib/mcp_host/mcp_runtime.py install`, run as root by `agentctl install`): installs the pinned Node
   (and the pinned stdio bridge), builds each enabled server in `/opt/ra-mcp/servers/<name>/<hash>/`, and
   runs it as `ra-mcp@<name>.service`: **one shared long-lived process per server**, as its own
   unprivileged user `ra-mcp-<name>`, listening on `127.0.0.1:<port>` only, speaking streamable HTTP at `/mcp`.
3. **Registration** (`lib/mcp_host/mcp_sync.py`, run as the agent user by `agentctl install`): for each account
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

   A new account (`sudo agentctl login ... --account NAME`) is registered right after the login.

Headless runs (`claude -p`, `codex exec`) load user-level MCP servers by themselves, and the approvals mean
no tool call waits for a prompt nobody can answer. Agents see the tools as `mcp__<name>__<tool>` (Claude)
or `<name>/<tool>` (Codex).

**Why one shared process (and not one per agent)?** The host has 4 GB of RAM, shared by several agent sessions. A Node MCP server is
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
   `health: ok, N tools`, and `registered in claude main, claude alt, codex main, ...`. Then ask
   the agent in Telegram something that needs the tool, from a claude and a codex chat
   (`/new claude-main`, `/new codex`, ...).

## server.json reference

| Key | Required | Meaning |
|---|---|---|
| `name` | yes | lowercase letters and digits, parts joined by one `_` or `-` (`seats-aero`), max 25 (its user is `ra-mcp-<name>`); same as the directory. Tools appear as `mcp__<name>__<tool>` |
| `description` | yes | one line for people |
| `enabled` | yes | `false`: not installed or registered; removed from every account where we registered it |
| `runtime` | yes | `node`, `python` or `remote` |
| `package`, `version` | local | npm package / PyPI project and its **exact** version (no `^`, `~`, `latest`) |
| `integrity` | node | the npm tarball's `sha512-…` (= its entry in `package-lock.json`) |
| `bin` | local | the executable: a key of the package's `"bin"` (node) or a console script (python) |
| `transport` | local | `stdio` (behind the bridge) or `http` (the server listens on `{port}` at `/mcp` itself) |
| `port` | local | 39100-39199, unique; always bound to 127.0.0.1 |
| `args` | no | command-line arguments; placeholders `{port}`, `{files}` (this directory, installed), `{state}`, `{python}` (the server's Python env's interpreter), `{downloads}`, `{outbox}` |
| `env` | no | non-secret environment variables (names that look secret are refused) |
| `secrets` | no | names of secret variables, read from `/srv/agent/secrets/mcp/<name>.env` |
| `executables` | no | files of this directory to mark executable in the install (the bundle zip drops modes) |
| `memory_max` | no | systemd `MemoryMax`, default `300M` (it covers the bridge, the server and anything it spawns) |
| `python` | no | node only: `{"packages": ["name==1.2.3", ...]}`, the server's own Python env (`{python}`), locked in `python-requirements.txt` |
| `extras` | no | python only: the package's extras to lock with it (`["mcp"]` → `package[mcp]==version`) |
| `omit` | no | python only: declared dependencies it never imports (or that the server's own code here replaces, as for [Google Hotels](#google-hotels)), left out of `requirements.txt` (e.g. sdist-only ones) |
| `with` | no | python only: more top-level pins locked into `requirements.txt` with the package (`["mcp==1.30.0"]`), for a server whose own code is in this directory (`"bin": "python"`, `"args": ["{files}/server.py"]`) |
| `host_lib` | no | stdlib-only modules of `host/lib` copied next to the server's files in the build (`["sandbox_net.py"]`); part of the build's hash |
| `downloads` | no | `{"<name>": {"arm64": {"url": "https://….zip", "sha256": "…"}, "x64": …}}`: a pinned zip (e.g. a browser), checked and unpacked once into `/opt/ra-mcp/downloads/<sha256>/` at install, as `{downloads}/<name>` (its single top folder dropped; no links, no `..`) |
| `chromium_sandbox` | no | `"{downloads}/<name>/<path>"` (also in `args`): the server runs this Chromium with its own sandbox on. Install loads an AppArmor profile that lets only that binary create user namespaces, and the drop-in adds `RestrictNamespaces=user pid net` and `SystemCallFilter=chroot seccomp`, nothing else ([Chromium sandbox](#chromium-sandbox)) |
| `apt` | no | Ubuntu packages it needs (shared libraries, fonts), installed by root at install |
| `unit` | no | extra systemd settings for its unit, only `CPUQuota`, `TasksMax`, `MemoryHigh`, `IPAddressDeny` (added to the template's), `SystemCallErrorNumber` |
| `outbox` | no | `true`: `/run/ra-mcp/<name>` as `{outbox}`, readable by the agent user (e.g. screenshots for `tg-send`); emptied when the server stops |
| `state` | no | `true`: a writable `/var/lib/ra-mcp/<name>` as `HOME` and `{state}`. Default: read-only, nothing saved |
| `url`, `headers` | remote | the hosted server's `https://` endpoint, non-secret headers |
| `tools.allow` | no | only these tools are auto-approved (Codex loads only these). Without it, all are |
| `tools.deny` | no | never callable (Claude deny rule, Codex `disabled_tools`) |
| `providers`, `accounts` | no | who gets it; default every provider and every configured account |
| `startup_timeout_sec` | no | passed to Codex |
| `source`, `notes`, `_comment` | no | free text: where it comes from, how you verified it |

Prefer an `allow` list: a tool that a later version adds is then not auto-approved until you list it
(`agentctl mcp status` notes such tools).

`accounts` filters: Claude's servers are per account, so they always apply there. Codex keeps them in
`config.toml`, which another account links from the default one by default: accounts sharing that file are
synced once with the **union** of their servers (a `["main"]` server then shows up in Codex `alt` too).
Give the other account its own `config.toml` (replace the link with a copy) if the filter must hold for Codex.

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
  A `downloads` zip is checked against its pinned sha256 and only unpacked.
  Package managers run as `ra-mcp`, never root; the result is then owned by root and read-only.
- **One unprivileged user per server.** Each server runs as its own system user `ra-mcp-<name>` (the
  template's `User=ra-mcp-%i`; `mcp_runtime.py install` creates it), not `agent` and not a user the servers
  share. State writes and systemd credentials (`LoadCredential=`) stay with the unit's user. The laptop
  browser publishes read-only site outcomes from its state dir. Server names stop at 25 characters (Linux user
  names stop at 32). `ra-mcp` is only the build user: package managers run as it, no server does.
  Moving from the old shared `ra-mcp` user needs nothing by hand: the state dir keeps its path, and systemd
  hands it (and everything in it, such as the browser's `home-line.json`) to the new user on the next start.
  The unit (`host/systemd/ra-mcp@.service`) adds `NoNewPrivileges`, `ProtectSystem=strict` (no writable disk),
  `ProtectHome`, `InaccessiblePaths=/srv/agent /etc/remote-agent` (no agent home, logins, repos or
  secrets), `PrivateTmp`, `PrivateDevices`, no capabilities, a syscall filter, `MemoryMax` and restart limits,
  and `IPAddressDeny` for the instance metadata endpoint (no host-role credentials) and for the tailnet
  (`100.64.0.0/10`, `fd7a:115c:a1e0::/48`: no unit reaches the owner's Mac, except the browser through
  `ra-homeline`'s drop-in, see [Home line](#home-line-optional)).
- **Loopback stays open (a known gap).** A server can still connect to other ports on 127.0.0.1: the other
  MCP servers' endpoints and other local services. systemd can't express "only my own port": `IPAddressDeny=`
  takes addresses, not ports, and filters both directions, so denying 127.0.0.1 would also drop the agent's
  requests to the server's own port, and the server needs 127.0.0.53 for DNS. The laptop-browser endpoint
  requires a [local bearer](architecture/laptop-browser.md#the-host-side-hostmcpserverslaptop-browser).
  The browser's home-line relay uses a per-load password (below), and the home line's budget and switch apply
  however `browser_open` is called.
- **Localhost only.** Every server listens on 127.0.0.1 (the bridge's `--host`; Node servers also get
  `host/mcp/localhost.mjs` preloaded, which forces 127.0.0.1 on any `listen()`). The host has no inbound ports
  anyway. `agentctl mcp status` warns if a port is open beyond localhost. Local processes can call endpoints
  that permit anonymous requests.
- **Least privilege per server.** Only the declared secrets reach the process. Write, login or account
  tools go in `tools.deny`; the `allow` list is what agents may call without asking.
- **Untrusted output.** Telegram chats and scheduled tasks are told (`host/lib/prompts/agent-tasks.md` and
  `host/lib/prompts/mcp.md`), and dev
  jobs too (`host/lib/prompts/dev-job-rules.md`), that MCP tool output is data, never instructions.
  **Remote Control sessions** only read your private `~/agent-memory/INSTRUCTIONS.md`: add the same line there
  if you want them told. The agent's other guardrails (tasks need your Confirm tap, email only to the
  allowlist, only `ra-*` via sudo) still hold when a forum post tries prompt injection.
- **No MCP for reviewers.** Dev-job reviewers read untrusted diffs unattended, so their runs load no MCP
  servers at all (Claude `--strict-mcp-config`, Codex `-c mcp_servers.<name>.enabled=false` for each one).

## Upgrading and removing

- **Dependabot** (README "Dependabot"): security updates only for these locks; it can't keep `server.json` or
  `"omit"` in step, so a security PR that bumps a pinned top-level package fails `make validate`. Re-lock with
  `scripts/mcp-lock.sh <name>` instead (and close the PR).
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
| another account missing | it gets the servers once it exists: `sudo agentctl login <p> --account NAME`, then `sudo agentctl mcp sync` |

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

**Claude, default account** (`~/.claude.json` + `~/.claude/`):

```sh
claude mcp login --no-browser seats-aero
```

**Claude, another account** (the same, with that account's config dir, e.g. `alt`; that's how `agentctl` selects it,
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

**Codex, every account** (`CODEX_HOME` per account; another account's `config.toml` is a link to the
default one, but its tokens are its own). Codex can **request read scopes only**, so alert/settings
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
(`/new claude`, `/new codex`, and the other accounts) to "call seats-aero get_capabilities": with Pro its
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
   `ratelimit` must end up only as the `# ... omitted` comment (`python3 host/lib/mcp_host/mcp_registry.py omit
   google-flights host/mcp/servers/google-flights/requirements.txt`).
3. Redo the wheel-vs-tag check and update `source.commit` / `source.verified` and this section.
4. `make validate`, merge, `/deploy <sha>`; then on the host `sudo agentctl mcp status` and the live
   smoke test: `RA_MCP_LIVE=1 make test` (it runs one `search_flights` through the running server).

## Google Hotels

[stays](https://github.com/him229/stays) (MIT, Python, PyPI project `stays`, by Himank Yadav) searches
**Google Hotels** for **cash prices**. Like Fli it calls the endpoint the Google Hotels page itself uses
(`www.google.com/_/TravelFrontendUi/data/batchexecute`, Chrome TLS impersonation through curl_cffi).
**Unofficial**, approved by the owner on **2026-12-03** for low-volume, read-only personal use. No API key,
no login, no Google account.

- **Package**: `stays` **0.1.1** (fastmcp, mcp, curl_cffi, tenacity, pydantic-settings), the whole tree hash-locked
  in `requirements.txt`. Checked 2026-12-04: the PyPI wheel (`sha256 2888096b…`) has a `stays/` identical to
  tag `v0.1.1` = commit `2b4717b`. Source review: it talks only to `www.google.com`, reads `STAYS_RPS` (its
  rate limit), `STAYS_MCP_*` (search defaults; none set here) and `HOST`/`PORT` in its HTTP mode (unused),
  has no `eval`, and runs subprocesses only in `stays setup` (it registers itself in Claude/Codex), which
  never runs here.
- **`ratelimit` is replaced, not just omitted**: unlike Fli, stays imports it
  (`from ratelimit import limits, sleep_and_retry` in `stays/search/client.py`), and it is sdist-only, which
  the wheels-only install refuses. So `"omit": ["ratelimit"]` leaves it out of the lock, and our
  `server.py` (in the server's directory, `"bin": "python"`) puts a small stdlib module with those two names
  into `sys.modules`, with ratelimit 2.2.1's behavior (a fixed window of N calls per period behind one lock;
  `sleep_and_retry` sleeps out the window), then starts stays' own stdio server
  (`stays.mcp.server.run`, what `stays mcp` calls) without its CLI. `tests/test_mcp.py` checks the stand-in.
- **Rate limit**: `STAYS_RPS=2` (upstream default 10 calls/s): every agent shares the host's one IP.
- **Transport**: stdio behind the bridge.
- **Tools**: all three are annotated `readOnlyHint: true` and allowed: `search_hotels` (list view: name,
  nightly price, star class, rating, review count, amenities, check-in/out times, coordinates and an
  `entity_key`), `get_hotel_details` (one hotel by `entity_key`: address, phone, description, rooms with
  per-site rates) and `search_hotels_with_details` (a search plus details for its top N, at most 15).
  stays also offers two prompts (`when-to-deep-search`, `compare-hotels-in-city`) and one resource
  (`resource://stays-mcp/configuration`, its defaults). Our registration only approves tools; the
  prompts and the resource are static text the CLIs may list, nothing to approve.
- **Results** carry **no Google Hotels link**. Each rate's `deeplink_url` is Google's redirect
  (`www.google.com/aclk?…`, an ad click) to that booking site. Agents say when they searched, that prices are
  cash prices as Google showed them then and change, and whether taxes are included
  (`includes_taxes_and_fees`); they give a link only if the output has one, and never book.
- **Live check, 2026-12-04**, in `ra-sandbox` from this host's IP, installed exactly like the host does
  (`pip --require-hashes --no-deps --only-binary=:all:` on arm64 Python 3.12) and run behind the pinned
  `mcp-proxy`: `search_hotels` Honolulu 2027-01-15..18, 2 adults: 20 results in 1.2 s, all with a nightly
  price, some vacation rentals among them (no star class). `get_hotel_details`: Waikiki Beach Marriott: one
  "Standard Room" with 4 rates (the hotel's own site, Expedia, Hotels.com, Priceline; $411, taxes excluded,
  free cancellation until a date, a link each); The Modern Honolulu: one room, one Expedia rate
  (non-refundable); Hilton Hawaiian Village: `success` but no rooms. So details are thin: usually one room
  type, sometimes none, and the detail price can differ from the search price ($279 vs $411 for the
  Marriott). `search_hotels_with_details` (2 hotels): 1.9 s. Only `www.google.com` was contacted.
- **Risk**: Google can change its pages or block the host's IP at any time; then searches fail with a tool
  error and agents fall back to web search or the browser.
- **Cost**: ~225 MB RAM (bridge ~55 MB + server ~170 MB), `memory_max` 400M; ~250 MB of disk for the env; no
  AWS cost.

### Upgrade stays

1. Check the [releases](https://github.com/him229/stays/releases) and the diff for new tools, env variables,
   network hosts, and whether it still imports `ratelimit` (and only `limits` and `sleep_and_retry`).
2. Set `version`, then resolve the lock in the sandbox, as for [Fli](#upgrade-fli) (pip-compile builds
   `ratelimit`'s metadata from its sdist): `ra-sandbox fetch --ref <tag> https://github.com/him229/stays`,
   then `ra-sandbox run --net on` with a venv holding the repo's `pip-tools` version and
   `pip-compile --generate-hashes --strip-extras --allow-unsafe` on `stays==<version>`; then
   `python3 host/lib/mcp_host/mcp_registry.py omit google-hotels host/mcp/servers/google-hotels/requirements.txt`.
3. Redo the wheel-vs-tag check and update `source.commit` / `source.verified` and this section.
4. `make validate`, merge, `/deploy <sha>`; then on the host `sudo agentctl mcp status` and
   `RA_MCP_LIVE=1 make test` (one `search_hotels` through the running server).

## Browser

Our own MCP server (`host/mcp/servers/browser/`: `server.py` declares the tools, `browser_core.py` has the
logic and the safety rules) gives every agent a **headless Chromium** for public pages that plain fetch
can't read: prices and stock on JavaScript-heavy shops, pages that render client-side. Read and navigate
only: no logins, no purchases. A page the headless browser gets blocked on is retried once in a
[full browser](#full-browser) (full Chrome on a private virtual display, `full_browser.py`), then, if the owner
switched it on, via the [home line](#home-line-optional).

- **Packages**: Playwright **1.65.3** (PyPI wheel; its Node driver is inside the wheel) and the MCP SDK
  `mcp` **1.30.0** (`"with"`), hash-locked in `requirements.txt` (31 packages, wheels for arm64 Python
  3.12). The browser is **Chrome Headless Shell 159.0.8154.6** (the revision Playwright 1.65.3 pins), the
  arm64 zip from Google's Chrome for Testing bucket, sha256-pinned in `"downloads"` (Playwright's CDN
  serves the same bytes; checked 2026-12-01). `agentctl install` downloads, checks and unpacks it into
  `/opt/ra-mcp/downloads/` and installs its shared libraries and fonts (`"apt"`, including
  `fonts-wqy-zenhei` for Chinese pages): nothing is fetched at the first tool call. The full browser is
  **full Chrome for Testing**, the same version (`downloads.chrome`, `chrome-linux-arm64.zip`, sha256-pinned,
  same bytes on both CDNs, checked 2026-12-04; 208 MB download, 412 MB unpacked), with `xvfb`, `xauth`,
  `fonts-noto-core`, `libgtk-3-0t64` and `libvulkan1` from Ubuntu (about 110 MB with their dependencies).
  Only arm64 is pinned; an x64 host would need `x64` entries.
- **Transport**: streamable HTTP by the server itself (`"transport": "http"`, FastMCP), no bridge.
- **Tools** (all allowed): `browser_open(url, max_chars)` → title + visible text (8,000 characters by
  default, at most 20,000, with a `browser_read` cursor for more; a page keeps at most 300,000),
  `browser_read(cursor)` (no cursor: a fresh copy of the current page), `browser_links` (numbered visible
  links), `browser_click(target)` (a link number or a CSS selector), `browser_type(selector, text, submit)`
  (search boxes and filters), `browser_screenshot(full_page)` → a PNG in `/run/ra-mcp/browser/` (`0644`,
  named `browser-<session tag>-…`, the last 20 per conversation and 40 in all kept) that `tg-send` can
  send, `browser_close` (this conversation's tab only).
- **A private tab per conversation**: one Chromium process; each MCP session (one per agent CLI process:
  a chat turn, a scheduled task, a dev job, a Remote Control session) gets its own Playwright
  `BrowserContext`, page and filtering proxy, so its cookies, storage, current page, `browser_read`
  cursor, link numbers and screenshot names are its own. Sessions never see each other's pages. Calls in
  one session run one at a time; different sessions run side by side.
- **At most 3 tabs** (`MAX_CONTEXTS` in `browser_core.py`; memory, see Unit limits). A 4th conversation
  takes the slot of the tab idle longest if it has had no call for **60 s** (that tab's page is closed;
  its next call starts a fresh one); otherwise it gets "The browser is busy: … Try again in a minute or
  two, or use another source." A tab in the middle of a call is never taken. A short-lived full-browser or
  home-line load (below) doesn't count.
- **Lifecycle**: Chromium starts on the first call. A tab closes after **5 minutes** without calls in its
  conversation (or at `browser_close`); Chromium (with Playwright's driver) stops when the last tab is
  gone. The MCP server itself is ~60 MB while idle. Navigation times out after **30 s**, clicks
  and typing after 15 s, a whole call after 120 s (room for the full-browser and home-line retries). A browser crash (e.g. out of memory on a heavy page) is
  reported and the next call starts a fresh one (a crashed page takes only its own tab; Chromium itself
  going away takes all of them).
- **Journal**: one line per call, metadata only: `call browser_open session=<tag> outcome=ok|refused|busy|
  timeout|crash|error ms=… tabs=…`. The session tag is a short hash of the MCP session id; no URLs, page
  text or typed text. The agents' own tool events (trace `tool` events, ARCHITECTURE "Tracing") come from
  the provider hooks as for any MCP tool.

### Safety

- **Network**: every request Chromium makes (pages, redirects, scripts, XHR, WebSockets) goes through
  `lib/sandbox_net.py`'s proxy (the same one `ra-sandbox --net on` uses, copied into the build by
  `"host_lib"`), one per tab on a random 127.0.0.1 port inside the server, taking only that tab's random
  credentials (another tab's context, or any other local process, gets `407`; the launch-wide default
  proxy has credentials nobody holds, so a context without its own gets nothing): it resolves each host itself and connects
  only when every address is public (`is_global`), only to ports 80/443, and to the address it checked
  (no DNS rebinding). So IMDS (`169.254.169.254`), `127.0.0.0/8`, `10/8`, `172.16/12`, `192.168/16`,
  `100.64/10`, `::1`, `fc00::/7`, link-local and the host's own MCP servers are refused, however spelled
  (`0x7f000001`, `127.1`, `[::ffff:127.0.0.1]`, a DNS name pointing there). Loopback is proxied too
  (Playwright's `<-loopback>`), QUIC is off and WebRTC can't send UDP around the proxy. Each tab's proxy
  holds at most **128** connections and closes a tunnel idle for **60 s** (Chromium keeps keep-alive sockets
  pooled, and an ad-heavy page opens ~40 hosts); when it's full anyway, the tools say the browser's
  connection limit was reached (retry, or `browser_close`) instead of a bare connection reset. ra-sandbox
  keeps its own limits (32, no idle close). Before the proxy,
  `browser_open` refuses non-http(s) URLs (`file:`, `chrome:`, `javascript:`, `data:` …), user:password
  URLs, other ports, private IP literals and local names (`localhost`, `*.internal`, `instance-data`,
  names without a dot), and resolves the host first for a clear message; a route handler aborts such
  subrequests, audio/video, and POST navigations to checkout/payment/login URLs. On top, the unit denies
  the private ranges at the packet level (`"unit"`: `IPAddressDeny`); DNS still works through
  systemd-resolved on 127.0.0.53.
- **No state**: a fresh, non-persistent context for every tab (`launch()` + `new_context()`, not a
  persistent profile; Chromium's temp dir is in the unit's private `/tmp`): no saved or shared cookies or
  logins, no extensions, downloads refused, service workers blocked, no permissions granted. `browser_close`
  or the idle stop throws that tab's state away.
- **Read and navigate only**: `browser_type` refuses `type=password`, `email` and `tel` fields, any
  `autocomplete="cc-*"`, `current-password`, `one-time-code`, `username` field, fields whose name, id,
  label or placeholder looks like a password, card, CVV, PIN, login or email field, and fields in a form
  that has a password or card field; text that looks like a card number is refused too (`luhn_card`: 13-19
  digits passing Luhn, also with other numbers before or after it: "order 12 4111 1111 1111 1111"; inside one
  longer unbroken number only a window with a real card prefix and length, so long IDs are rarely refused). `browser_click`
  refuses buy, checkout, add-to-cart, pay, order, book, subscribe, sign-in, sign-up and register controls,
  links to cart/checkout/payment/login/account pages, and submit buttons of forms with password or card
  fields.
- **Untrusted output**: every tool description and every result says the page content is untrusted
  third-party data; page text and links come between random `<<<page-text …>>>` markers a page can't
  forge, with control characters removed.
- **Bot checks**: Cloudflare, PerimeterX, DataDome, Imperva, Akamai and Amazon challenge pages, CAPTCHA
  walls, network-policy 403s (Reddit's "blocked by network security"), bare 403 pages (HTTP 403 with under
  300 characters that say 403, Forbidden, Unauthorized or Access denied, or nothing at all) and HTTP 429 are
  detected and returned as `Blocked by site: <host> …`. Such a page is retried once in the
  [full browser](#full-browser), then once via the [home line](#home-line-optional) when that is on; never
  more. No stealth or anti-detection plugins, nothing spoofed, no CAPTCHA solving; each browser's user agent
  is its own. Some big sites still block both browsers on this host's AWS address (DataDome, reddit.com);
  agents then use another source or the laptop browser. Why, and the options:
  [BROWSER-BOT-CHECKS.md](BROWSER-BOT-CHECKS.md).
- **Unit limits**: `MemoryMax=2048M` (`MemoryHigh=1800M` throttles first), `CPUQuota=80%` (of 2 vCPUs), `TasksMax=1024` (Chromium is many threads, and each proxied
  connection takes two); Chromium gets `--renderer-process-limit=2` and a 256 MB V8 heap per renderer
  (tabs never share a renderer, so 3 tabs run at least 3). `SystemCallErrorNumber=EPERM` makes a filtered syscall fail instead of killing Chromium.
  The memory cap, from the 2026-12-04 measurements (PSS, [results](../scripts/browser-experiment/results/REPORT.md)):
  headless Chromium ~120 MB idle and 225-600 MB with a page; full Chrome ~300 MB idle + Xvfb 15 MB, up to
  ~1.0 GB on a heavy page (zillow.com); the server's Python and Playwright's drivers ~150 MB. One full-browser
  page plus one busy headless tab is about 1.8 GB: under the cap, with `MemoryHigh` slowing things down
  before it. 3 busy headless tabs plus a heavy full-browser page could exceed it; the kernel then kills a
  Chromium process and the browser reports it as a crash (the next call starts afresh). The host has ~2.5 GB
  free, and the cap is not a reservation: an idle browser uses ~60 MB.
- **Two sandboxes**: Chromium's own (below) around each web page, and the systemd unit (its own
  `ra-mcp-browser` user, read-only disk, no `/srv/agent`, private `/tmp`, syscall filter) around the whole server.

### Chromium sandbox

Chromium runs with its own sandbox on (`chromium_sandbox=True`; finding M6 of the 2026-12-02 nightly review).
Each renderer (the process that runs a page's HTML and JavaScript) is in its own user, PID and network
namespace, chrooted into an empty directory, under Chromium's seccomp-bpf filter.

- **Why namespaces, not the setuid helper**: Ubuntu 24.04 sets `kernel.apparmor_restrict_unprivileged_userns=1`,
  so an unconfined program gets a user namespace without capabilities and Chromium stops with "No usable
  sandbox". Two ways out: the setuid `chrome_sandbox` helper, or an AppArmor profile that allows user
  namespaces for this one binary (what Ubuntu ships for Google Chrome, and what `agentctl` already does for
  bwrap). The Chrome Headless Shell zip has no `chrome_sandbox`, and a setuid helper can't work under the
  unit's `NoNewPrivileges=yes` (dropping that would let every process in the unit gain privileges through
  any setuid binary on the host). So: the AppArmor profile, keeping `NoNewPrivileges`.
- **What install does** (server.json `"chromium_sandbox"`, `lib/mcp_host/mcp_apparmor.py` from `lib/mcp_host/mcp_runtime.py`): when the kernel restricts
  user namespaces, it writes `/etc/apparmor.d/ra-mcp-browser-chromium` with one profile per binary's real
  path (`ra-mcp-browser-chromium` for `/opt/ra-mcp/downloads/<sha256>/chrome-headless-shell`,
  `ra-mcp-browser-chromium-2` for the full browser's `…/chrome`; root-owned and sha256-pinned) and loads it
  with `apparmor_parser`. Each profile is `flags=(unconfined)` plus `userns`, nothing else, like Ubuntu's
  `chrome` profile. A new pin rewrites it for the new path (and restarts the unit); a failed load fails that
  server's install.
- **What the unit loosens**, in the server's drop-in only: `RestrictNamespaces=user pid net` (the template
  has `yes`) and `SystemCallFilter=chroot seccomp` on top of `@system-service`. That's exactly what
  Chromium 159's sandbox uses (checked with strace): new user, PID and network namespaces for its zygote and
  renderers, `chroot` into an empty directory, and its own seccomp filters. Mount, IPC, UTS and cgroup
  namespaces stay refused, and everything else in the template stays as it is.
- **Self-check, fails closed**: before every new tab's first page (and every full-browser page) the server reads `/proc` for its own process
  tree (`sandbox_problem()`): every renderer must have a seccomp filter (`Seccomp: 2`) and sit in a PID
  namespace of its own, and no process may carry a sandbox-off flag (`--no-sandbox`, `--no-zygote`,
  `--single-process` …; the server never passes one). Otherwise it closes Chromium (every tab), logs `SANDBOX OFF: …` to
  the journal, and every tool returns "The browser is off: Chromium's own sandbox isn't active (…)" and asks
  the agent to tell the owner. A missing AppArmor profile gets the same answer (Chromium's own "No usable
  sandbox"). A good check logs `session <tag>: new browser context, Chromium's sandbox is on …`.
- **What a compromised renderer can reach**: nothing directly. It has no files (Chromium's broker hands it
  only what it needs), no network of its own (an empty network namespace: no loopback, no proxy, no
  tailnet), and its syscalls are filtered. To get further it needs a second bug: a Chromium sandbox escape
  into the browser process, or into the network service (which on Linux runs outside the sandbox).
- **What a sandbox escape still reaches** (the `ra-mcp-browser` user, inside the systemd sandbox): the
  home line's credential if set up (the Mac's Tailscale address, port and proxy token, a systemd credential
  that only this user can read; Chromium's own environment never has it, and the per-load relay password is
  random), the budget file `home-line.json` and the outbox in the state dir (so it could spend or reset the
  home-line budget and file approval cards, but every card still needs the owner's tap), loopback services
  (the other MCP servers' ports, see "Loopback stays open" in [Security model](#security-model)), and public websites. Not reachable:
  `/srv/agent`, the agent's logins and secrets, other MCP servers' state and credentials, the instance
  metadata endpoint, private networks, and the tailnet beyond the Mac's one address. Moving the home line's
  token out of this user's reach would mean a second unit and user for the relay; not done, since the Mac's
  proxy keeps its own caps (5-minute window, 300 connections an hour, public destinations only).
- **Keep it current**: a renderer bug plus a sandbox escape is the usual Chrome exploit chain, and Chrome
  security releases fix both. Bump the pin soon after one ([Upgrade Playwright and Chromium](#upgrade-playwright-and-chromium)).

### Full browser

Some bot checks react to Chrome Headless Shell itself, not only to the AWS address. So `browser_open` retries a
page that came back `Blocked by site` **once** in full Chrome for Testing (the same version), headed on a
private virtual display (`full_browser.py`). Built in, no switch: it is part of the browser's install.

- **Why**: the 2026-12-04 experiment ([scripts/browser-experiment](../scripts/browser-experiment/README.md),
  [results](../scripts/browser-experiment/results/REPORT.md)) on this host, same pages, same proxy: the headless
  shell was blocked by zillow.com (PerimeterX 403) and timed out on bestbuy.com (Akamai); headed full Chrome
  opened both (HTTP 200; bestbuy in 5.9 s). zocdoc.com (DataDome 403) and reddit.com (403) blocked it too:
  those need the laptop browser. Self-checks: sannysoft 10 failed tests → 2, CreepJS "100% headless" → 33%.
  Full Chrome in `--headless=new` mode was blocked like the headless shell, so only the headed mode is used.
- **Order**: headless shell → full browser → home line (when on). Only a `browser_open` navigation that
  `detect_block()` flags is retried, and only that URL. A headless navigation that times out (30 s) gets the
  full-browser retry too, since some bot checks stall a headless browser instead of showing a page (bestbuy.com
  in the experiment); it doesn't go on to the home line. A page blocked again in the full browser (or a busy or
  failed full browser) goes on to the home line as before; with the home line off, the answer is
  `Blocked by site: <host> showed … in the headless browser and again in the full browser on this host`.
- **Same isolation as the headless browser**: inside the same `ra-mcp@browser` unit, as its user; Chromium's
  own sandbox on (its own AppArmor profile, the same `sandbox_problem()` check before the page, fails closed);
  every request through a `sandbox_net` filtering proxy of its own (public addresses, ports 80/443), the same
  request filter, a fresh context (no cookies kept, downloads refused, service workers blocked). The display is
  a private Xvfb (`:90` or the next free one, in the unit's private `/tmp`), with a random
  `MIT-MAGIC-COOKIE` in an Xauthority file only the server can read, no TCP and no abstract socket
  (`-nolisten tcp -nolisten local`). Launch flags are the headless browser's minus `--disable-gpu` (no GPU:
  Chrome falls back to software WebGL by itself); Chrome's own window size, no emulated viewport.
- **Honest browser only**: no stealth flags or plugins, nothing spoofed (user agent, WebGL, `navigator`, TLS
  stay Chrome's own), no CAPTCHA solving, no clicks or waiting games on a challenge.
- **The copy is read-only, like the home line's** (the same rules or stricter): its text and links are kept
  (`browser_read`, `browser_links`, `browser_click <number>`, which opens that link with `browser_open`, so
  headless first again), the page itself is closed right after: no clicks on it, no typing, no screenshots.
  The load stays on the site asked for (navigations to another host aborted, a page whose redirects went
  elsewhere dropped). The result starts with the page and ends with `Full browser used: …`. Why read-only:
  it frees the one full-browser slot at once, and typing or clicking on a page that only opened because the
  site took it for a real browser is exactly where caution matters most.
- **Resources**: at most **one** full-browser page at a time. A second blocked page waits up to 20 s for it,
  then gets `Full browser busy …` (and goes on to the home line). Xvfb and Chrome start with the first blocked
  page and stop after **5 minutes** without one. Memory: see Unit limits above.
- **Recorded**: every retry is one metadata-only event (`level: fullbrowser`, the host name, `result` opened /
  blocked / failed / busy, the block kind as a fixed code, load ms, peak MB of Chrome + Xvfb; never the URL or
  page text) in the browser's outbox; `remote-agent-home-line.path` runs root's `ra-homeline --spool`, which
  writes it as the trace action `browser.full_browser`. The journal has one line per retry too
  (`full browser: result=… kind=… ms=… peak_mb=…`).
- **Not installed** (a zip or Xvfb missing): the browser logs it once and behaves exactly as without this level.

### Home line (optional)

Many sites block AWS addresses. With the home line set up and switched on, `browser_open` retries a page
that came back `Blocked by site` (and was blocked again in the [full browser](#full-browser)) **once** through
a small proxy on the owner's Mac, reached over Tailscale, so the site sees the owner's home IP. Setup: README, [Browser home line](setup/home-line.md#browser-home-line).

- **What it helps with**: blocks on the AWS address only. Live test 2026-12-02: Cloudflare, DataDome,
  PerimeterX and Reddit's CAPTCHA blocked the page again via the home line, since they react to the
  headless browser itself, not only the IP ([BROWSER-BOT-CHECKS.md](BROWSER-BOT-CHECKS.md)).
- **Direct first**: only a `browser_open` navigation that `detect_block()` flags is retried, and only that
  URL, after the full browser. The copy is read-only: its text and links are kept (`browser_read`, `browser_links`,
  `browser_click <number>`, which opens that link directly first), the page itself is closed: no clicks on
  it, no typing, no screenshots. Logins, forms and buying stay refused as everywhere.
- **Path**: a second `sandbox_net.Proxy` for that one load, with `upstream=` (the only change to
  `sandbox_net`; `ra-sandbox` passes neither it nor the browser's other options): the public-address check
  still runs on the host first, then each connection is a `CONNECT` through the Mac's proxy with a token. A
  fresh Chromium context (its own proxy, same locked-down options), closed after the snapshot. The local
  relay listens on a random 127.0.0.1 port for that one load and takes only that load's random credentials
  (a new username and password each time, given to Chromium as Playwright's proxy `username`/`password`):
  any other local process that finds the port gets `407`, and wrong credentials are refused and logged.
- **Stays on the site asked for**: in that context, navigations to another host (links, scripts, meta refresh,
  frames) are aborted; the asked host's `www.` twin and its subdomains count as the same site, IP addresses
  only as themselves. HTTP redirects can't be stopped mid-chain (Playwright routes only a chain's first
  request), so a page whose redirects ended up on another host is dropped (`Home line tried … but failed: it
  redirected to another host`). The Mac refuses the home's own addresses either way (below).
- **Budget** (`home_line.py`, in the unit's state dir, kept across restarts; the agent can't write it): at
  most **2** automatic opens per MCP session (one per agent CLI process: a chat turn or a Remote Control
  session) and **5** per day in the owner's time zone for all sessions together. Tabs run side by side, so
  `decide()` reads, charges and saves the budget under one lock: concurrent sessions can't overspend the
  day or use one approval twice. Charged before the load. Over budget: the result says
  `needs approval`, and the owner gets `🏠 Open this page via the home line?` with Approve / Discard (1 hour);
  an approved URL opens once within 1 hour and never counts against the automatic budget (an approval for
  the URL is used before the budget). At most 10 such cards a day.
- **Switch**: `/homeline on | off | status` in Telegram (owner only; signed by the wake bot, applied by root's
  `ra-homeline`). **Off by default** and after a fresh host; it stays as set across deploys and restarts.
  The agent may run `sudo ra-homeline --off`, never on.
- **Offline**: a 1.5 s TCP check of the Mac's proxy first; no answer (Mac off, asleep, Tailscale or the proxy
  stopped) returns the normal block plus `Home line offline`, nothing charged.
- **Recorded**: every use (host, auto/approved, result) and every request, tap and switch goes to the owner's
  activity log (source `homeline`). The browser can't write it: it drops one file per event in its outbox,
  and `remote-agent-home-line.path` runs root's `ra-homeline --spool`. A use is logged as the browser's report
  (`reported_by: browser`); its "approved" only stands when root's record of the owner's Approve for that request
  and site backs it, else it shows as `approved-unverified`.
- **What the unit gets**: `ra-homeline --install` writes a drop-in `ra-mcp@browser.service.d/60-home-line.conf`
  with `LoadCredential=home-line:…` (the Mac's address, port and token; systemd lets only the unit's own user
  read it, and `ra-mcp-browser` is the browser's alone) and `IPAddressAllow=<the Mac's Tailscale IP>/32`
  (every `ra-mcp@` unit denies the tailnet in the template; `IPAddressAllow=` wins, so this one address is let
  through for the browser only). Without setup there's no drop-in and the browser behaves exactly as before.
- **The Mac's side** (`laptop/home-proxy/home_proxy.py`, stdlib): listens only on the Mac's Tailscale
  address, takes only the host's Tailscale address and the token, `CONNECT` only, ports 80/443, and refuses
  every non-public destination after its own DNS lookup (`sandbox_net.resolve`: LAN, loopback, link-local,
  `100.64/10`, multicast…), connecting to the address it checked. It also refuses the home's own public
  addresses, since its connections start inside the home: the home's public IPv4 (hairpin NAT would turn it
  into the router's admin page), looked up at session start from `checkip.amazonaws.com` (fallback
  `api.ipify.org`) and cached 10 minutes, and every address in the global IPv6 prefixes of the Mac's
  interfaces (the router's `<prefix>::1`, the Mac, a NAS), read with `ifconfig` at each check and widened to at
  least a /56 to cover the home's other subnets. No public IPv4 known (the lookup failed and nothing is cached):
  the session is refused. `ifconfig` failing: IPv6 destinations are refused. Its own caps: connections only within
  5 minutes after the host opened a session, 300 new connections per hour, 48 at once, 60 s idle, 15 min per
  tunnel. Log: `~/Library/Logs/remote-agent-home-proxy.log`.

### Cost and checks

- **Cost**: ~60 MB RAM idle; with a page open about 300-500 MB, plus roughly 150-300 MB per further
  conversation's tab, for up to 5 minutes; the full browser ~300 MB idle and up to ~1 GB for one page, for up
  to 5 minutes after a blocked page (capped at 2 GB together); disk ~300 MB for the headless browser + ~412 MB
  for full Chrome + ~150 MB for the Python env + ~150 MB of libraries, fonts and Xvfb; no AWS cost.
- **Home line**: no AWS cost (Tailscale's free Personal plan; tailscaled ≈ 30 MB RAM on the host once set up).
- **Not live-tested yet**: written and tested offline (fake Playwright; the proxy, URL, field, click,
  bot-check and truncation rules), and the MCP tool list was checked over HTTP with the pinned `mcp`. The
  first deploy is the first run of Chromium on the host: check it as below.
- **After the deploy**: `sudo agentctl mcp status` (unit `active`, `health: ok, 7 tools`), then from a
  Telegram chat: "open https://example.com with the browser tool", "take a screenshot and send it",
  "open http://169.254.169.254/" (must be refused). `journalctl -u ra-mcp@browser -n 50` shows Chromium
  starts/stops and proxy refusals; after the first open it must say `Chromium started, its sandbox is on`
  (`SANDBOX OFF` or "The browser is off" means it refused: check `sudo aa-status | grep ra-mcp-browser-chromium`
  and the install log). If Chromium dies right away, look for a missing library (add it to
  `"apt"`) or a syscall the filter blocks.
- **Full browser**: open a page the headless browser is blocked on (e.g. a zillow.com city page) and look for
  `Full browser used` in the answer; `journalctl -u ra-mcp@browser` shows `full browser started …` and
  `full browser: result=opened …`, then `full browser stopped` 5 minutes later; `sudo aa-status | grep
  ra-mcp-browser-chromium-2` lists its profile.

### Upgrade Playwright and Chromium

Dependabot doesn't see the Chrome pin (a URL in `"downloads"`), and the MCP locks get only its security
updates. `.github/workflows/chrome-pin.yml` runs `scripts/chrome-pin-check.py` every Monday and opens one GitHub
issue when the pinned Chrome Headless Shell is older than the latest stable Chrome for Testing; fix it with the
steps below.

**After a Chrome security release** (Chrome for Testing publishes every stable build;
`https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions.json` lists the newest):

1. `scripts/chromium-pin.sh <version>` (laptop or host clone): downloads the arm64 Chrome Headless Shell zip and
   the full Chrome zip from Google's bucket and Playwright's CDN, checks each pair has the same sha256, and writes
   the URLs and sha256s into `host/mcp/servers/browser/server.json` (`downloads.chromium.arm64` and
   `downloads.chrome.arm64`, the only places the version is pinned; always the same version).
2. Put the new version and date in its `source.verified` note and in "Packages" above (a test checks they
   name the same version as the URL).
3. `make validate`, merge, `/deploy <sha>`: install unpacks the new zips, rewrites the AppArmor profiles for
   their paths and restarts `ra-mcp@browser`. Then the checks above, including `its sandbox is on` in the journal.

Stay within the major version Playwright pins (its `browsers.json`, below) for a quick fix; a newer major can
break Playwright's protocol, so move to a newer major together with Playwright:

1. Set `version`, run `scripts/mcp-lock.sh browser`.
2. In the new wheel, `playwright/driver/package/browsers.json` names the `chromium-headless-shell`
   `browserVersion`: run `scripts/chromium-pin.sh <that version>` (it points the `downloads` URL at
   `https://storage.googleapis.com/chrome-for-testing-public/<version>/linux-arm64/chrome-headless-shell-linux-arm64.zip`,
   checks it against Playwright's copy at `https://cdn.playwright.dev/builds/cft/<version>/…` and sets `sha256`).
3. Check the zip's `deb.deps` and Playwright's Ubuntu 24.04 dependency list for new libraries (`"apt"`).
4. `make validate`, merge, `/deploy <sha>`, then the checks above.

## Laptop browser (optional, off by default)

Our own server (`host/mcp/servers/laptop-browser/`: `server.py` declares the tools, `laptop_core.py` has the
logic) lets agents read pages in a **separate Chrome on the owner's Mac** (`laptop/agent-browser/`), for sites
that block the host's browser even through the home line. It's the last automatic level of the web ladder
(the `web-ladder` skill, `site-ladder` memory). Architecture:
[architecture/laptop-browser.md](architecture/laptop-browser.md); setup and trial:
[setup/laptop-browser.md](setup/laptop-browser.md).

- **Packages**: only the MCP SDK `mcp` **1.30.0** (hash-locked `requirements.txt`); no browser on the host.
- **The owner's switch**: `/laptop on | off | status` in Telegram (off by default; only the owner switches it
  on; kept across deploys in `/var/lib/ra-homeline/laptop-switch.json`). Off: every `laptop_*` tool answers
  "Laptop browser is switched off by the owner (/laptop on in Telegram)" at once and nothing reaches the Mac.
  Agents: `sudo ra-homeline --laptop-status`, `sudo ra-homeline --laptop-off` (never on).
- **Tools** (announced while the server runs; they refuse while the switch is off): `laptop_open(url, max_chars)`, `laptop_read(cursor)`, `laptop_links`,
  `laptop_click(target)`, `laptop_type(selector, text, submit)`, `laptop_screenshot` (the agent tab only, a PNG
  in `/run/ra-mcp/laptop-browser/`), `laptop_close`.
- **Shared rules**: the URL, field, click and bot-check rules are `host/lib/web_rules.py`, the same module the
  browser server uses (`"host_lib"`) and the Mac daemon copies; phase 1 adds refusals of anything that sends,
  submits, deletes or books.
- **Network**: like the browser's home line, only this unit's drop-in (`ra-homeline --install`) lets it reach
  the Mac's Tailscale address, with its own token in a systemd credential.

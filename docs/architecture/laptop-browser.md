Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Laptop browser (an agent Chrome on the owner's Mac, off by default)

Some sites block the host's headless browser even through the [home line](mcp.md#browser-home-line-optional):
they look at the browser itself (the headless fingerprint, its TLS handshake), not only at the IP. The laptop
browser lets host agents read such pages in a **separate, real Google Chrome on the owner's Mac**, at the page
(DOM) level: no pixels, no OS-level mouse or keyboard, no access to the owner's own Chrome profiles. Setup and
trial: [docs/setup/laptop-browser.md](../setup/laptop-browser.md).

```mermaid
flowchart LR
  agent["host agent<br/>(any provider)"] -->|"laptop_* tools + local bearer"| srv["ra-mcp@laptop-browser<br/>laptop_core.py: URL + text checks,<br/>1.5 s health check, outbox"]
  srv -->|"JSON over Tailscale (WireGuard)<br/>token + session id"| ts["tailscale0<br/>(drop-in: only the Mac's address)"]
  ts --> d["Mac: agent_browser.py (launchd)<br/>host IP + token, one session,<br/>caps, human pacing, page rules"]
  d -->|"CDP on 127.0.0.1"| chrome["Google Chrome<br/>own --user-data-dir, signed out,<br/>sync off, one background tab"]
  chrome --> proxy["sandbox_net.Proxy in the daemon<br/>public addresses :80/:443,<br/>not the home's own"]
  proxy --> site["the site<br/>(sees real Chrome on the owner's IP)"]
  srv -->|"outbox files"| spool["remote-agent-laptop-browser.path<br/>→ root ra-homeline --spool-laptop"]
  spool --> tr["trace events (actions/)"]
  spool --> act["activity log<br/>(session lines)"]
```

#### The Mac side (`laptop/agent-browser/`)

- **`agent_browser.py`**, stdlib only, a launchd agent (`make agent-browser-install`), from a copy in
  `~/Library/Application Support/remote-agent-agent-browser/` together with `home_proxy.py`, `sandbox_net.py`
  and `web_rules.py` (the same files as on the host, copied by the install).
- **Its own Chrome.** A dedicated `--user-data-dir` (`chrome-profile/` next to the config), never one of the
  owner's. Chrome 136+ ignores `--remote-debugging-port` on the default profile ([Chrome's
  announcement](https://developer.chrome.com/blog/remote-debugging-port)), so CDP only works this way anyway.
  `--disable-sync`; a profile signed in to a Google account is refused at every session start (Local State's
  profile cache), and Google's sign-in hosts are refused as destinations. The profile persists, so a site can
  build trust in it over time; `make agent-browser-reset` deletes it.
- **Debugging stays local.** `--remote-debugging-port=<a port picked per start>` binds 127.0.0.1 only, without
  `--remote-allow-origins` (pages can't open the DevTools socket). Not `--remote-debugging-pipe` and not port 0:
  Chromium sets the automation flag (`navigator.webdriver`) for both (`content/child/runtime_features.cc`), which
  bot checks read. Never `--enable-automation` or `--headless`.
- **Traffic.** `--proxy-server` points at a `sandbox_net.Proxy` inside the daemon: every connection goes to a
  public address on port 80/443 only, checked after its own DNS lookup; `<-loopback>` sends localhost through it
  too (refused); `--force-webrtc-ip-handling-policy=disable_non_proxied_udp` keeps WebRTC off the LAN. On top,
  `home_proxy.HomeProxy`'s home checks: the home's public IPv4 (hairpin NAT to the router) and this Mac's global
  IPv6 prefixes are refused. Downloads are denied.
- **The API.** On the Mac's Tailscale address only, from the host's Tailscale address only, with the token
  (Bearer, constant-time compare). `POST /session` opens a 10-minute window for one host session at a time (the
  session id goes in `X-Session`); another session gets "busy" until the first closes or idles 3 minutes. Then
  `/open`, `/read`, `/links`, `/click`, `/type`, `/screenshot`, `/close`, JSON in and out, at most 16 KB in.
- **Caps and pacing.** 240 calls an hour, 40 page opens an hour, 12 per site an hour; at least 1.5 s (plus
  jitter) between actions. Keys go one at a time (40-120 ms each). Clicks use the element's centre for hit
  testing and dispatch one DOM `click` to the verified hit. Sites that require trusted mouse input or separate
  pointer down/up events may ignore it. Chrome quits after 15 idle minutes, and the next `/open` starts it again.
- **Page rules** (on the Mac, where the page is): `web_rules` (shared with the host's browser) refuses
  non-public URLs, password, card, login, email and phone fields, card numbers (also split over calls), and buy,
  checkout, sign-in and sign-up controls. **Phase 1** adds: nothing that sends, submits, posts, replies, deletes,
  books, schedules, uploads or shares (by the control's words); no submit buttons except a search form's; no
  message boxes (textarea, rich text); no forms with more than 4 fields unless it's a search form.
  Chrome hit-tests the point and the isolated world checks the actual control and its form, including inside
  shadow roots. The hit must be on the selected node or a descendant. Embedded frames are refused. The
  isolated world rechecks the hit and control details in the same call that dispatches the click. This leaves
  no button press for pointer capture to redirect or for a refusal to interrupt. Typing focuses the checked
  field directly and verifies focus before each character and before Enter. Enter can only submit a search form.
  A redirect to a refused destination leaves a blank tab.
- **Bot checks** (`web_rules.detect_block`: DataDome, Cloudflare, PerimeterX, CAPTCHAs, bare 403s) come back as
  `blocked`. Never solved, never retried; the owner decides.
- **Screenshots** are `Page.captureScreenshot` of the agent tab: never the screen, never other windows.
- **Log**: `~/Library/Logs/remote-agent-agent-browser.log`, one line per decision, site host names only.

#### The host side (`host/mcp/servers/laptop-browser/`)

- A shared MCP server like the others ([mcp.md](mcp.md)): its own user `ra-mcp-laptop-browser`, 127.0.0.1 only,
  enabled. The owner's switch controls access to the Mac (below).
- **Client authentication.** Host install generates a local bearer in `/etc/remote-agent/laptop-mcp-token`
  (root-owned, readable by the agent group). Systemd gives it to this unit with `LoadCredential`.
  MCP sync adds the Authorization header to the managed Claude, Codex and local configs and writes them with
  mode `0600`. The local bearer protects every MCP HTTP method and is separate from the token used to reach
  the Mac. Start a new CLI session to pick up the header after updating.
- **Reaching the Mac.** Every `ra-mcp@` unit denies the tailnet. `ra-homeline --install` gives only this unit a
  drop-in that allows the Mac's address and a systemd credential (the Mac's address, port 8788, its token) that
  only its user can read. The token comes from the same Diffie-Hellman pairing as the home line
  (`make home-line-setup`), with its own derivation label (`agent-browser-token`), so the home proxy's token and
  this one are different and each server holds only its own.
- **Before anything leaves the host:** `web_rules.check_url` (public http(s) only) and card numbers in typed
  text. A 1.5 s TCP check first: Mac asleep, Tailscale or the daemon stopped -> `Laptop browser offline`, once.
- **The owner's switch** (`/laptop on | off | status` in Telegram, off by default): the same pattern as the
  home line's `/homeline`. The wake-bot Lambda (`src/homeline.py`, `cmd_laptop`) signs `/laptop on|off` from the
  owner only (own signing domain `ra-laptop-switch/v1`, `"act": "laptop"`) and queues it for the bridge, which
  hands it to `sudo -n ra-homeline --approval`; root checks the signature, that it's newer than the last change
  and its nonce, and writes `/var/lib/ra-homeline/laptop-switch.json` (root 0644; missing = off, so it stays off
  after a deploy until the owner switches it on, and keeps its state across deploys). `laptop_core` reads that
  file before every call: off (or missing, unreadable, not root's) -> every `laptop_*` tool answers "Laptop
  browser is switched off by the owner (/laptop on in Telegram)" at once and nothing is sent to the Mac; a session
  still open is dropped without a `/close` (the daemon frees it after its own idle time). The agent may switch it
  off (`sudo ra-homeline --laptop-off`), never on. `/laptop status` and `sudo ra-homeline --laptop-status`: the
  switch, whether the Mac's daemon answers, today's page opens (counted by `--spool-laptop`).
- **The tools stay announced while off**: the server runs (`"enabled": true`) and refuses. Agent CLIs read their
  tool list when a session starts, so hiding the tools would only take effect in new sessions (and need a
  re-registration on every switch); the refusal works at once and tells the agent to ask the owner.
- **Sessions:** one daemon session per MCP session, closed by `laptop_close` or after 5 idle minutes.
- **Results:** page text and links between random markers, labeled untrusted (`web_rules.render`), and a line
  showing that the page opened in the laptop browser.

#### Fallback ladder

The rule agents follow is the `web-ladder` skill (`host/skills/web-ladder/SKILL.md`); the memory is
`host/lib/site_ladder.py` with the `site-ladder` CLI.

1. `fetch`: an API, an MCP server or plain web fetch
2. `browser`: the host's headless browser
3. `fullbrowser`: full Chrome headed on a virtual display, on the host (the browser does this itself, once)
4. `home`: the browser via the home line (the browser does this itself, once, within its budget)
5. `laptop`: the laptop agent Chrome
6. `owner`: CAPTCHA, login, or blocked everywhere: the owner does it

- **One attempt per level**, at a human pace; never a retry of the same level, never a loop.
- **Per-site memory.** Use `site-ladder record <domain> <level> ok|blocked|offline|failed` for host attempts
  (`fetch` through `home`). `site-ladder get <domain>` reads both stores, and `site-ladder forget <domain>`
  clears the host records. Host results can advance the starting level as far as `home`.
- The laptop MCP service records successful and blocked page opens in
  `/var/lib/ra-mcp/laptop-browser/site-ladder.json`. Its systemd state directory grants write access to the
  service user and read access to the agent. Chrome uses the top-level document's HTTP response to
  classify the open. A successful open can select `laptop` next time, and a block can select `owner`.
  A newer host success brings the starting level down again. Old laptop entries in the
  agent-owned file are ignored. Both stores keep only host names, levels, fixed outcomes and dates, and
  entries expire after 60 days.
- **Laptop asleep / daemon down:** `Laptop browser offline`, said once; the agent tells the owner instead of
  waiting or looping.
- **Don't switch machines mid-flow:** the host browser and the laptop Chrome have different cookies; moving up a
  level restarts that step.

#### Tracing and the activity log

- Tool calls: the provider hooks' `tool` events, as for every MCP tool (no arguments).
- `laptop_core` writes one outbox file per call (tool, site host, result) and at each session's start and end
  (counts, up to 10 site hosts). `remote-agent-laptop-browser.path` runs `ra-homeline --spool-laptop`, which
  writes them as root `action` events (`laptop_browser.call`, `laptop_browser.session`, `level: "laptop"`) and the
  sessions as activity-log lines (`source: homeline`, `action: laptop-session`, started / done). A call refused
  by the switch is `result: "switched_off"`. The switch itself: `/laptop on|off` -> activity `laptop-on` /
  `laptop-off` (approved by the Lambda, done by `ra-homeline`; refused for anyone but the owner), trace
  `laptop_browser.on|off` (`via: telegram|cli`), `laptop_browser.status`. Malformed files,
  unknown kinds, symlinks and files not owned by the server's user are dropped. Never URLs, page text, typed text
  or selectors. Input-check refusals use fixed reason codes (`target_check`, `hit_target`, `focus_target`,
  `form_submit`). Invalid loopback bearers record `mcp_auth` at most once per minute.
- `site-ladder` writes agent `action` events (`site_ladder.get|record|list|forget`: domain, level, result).

#### Approvals (not built in phase 1)

Reads and navigation run freely. Anything that would submit, pay, send or delete is refused on the Mac. A later
phase can add a Telegram Approve card for exactly one such click (the `ra-*` pattern: the server spools a
request, root shows it, the owner's signed tap grants that one action), as the home line does for over-budget
pages.

#### Not verified yet

- The Mac's Chrome behavior for isolated-world click and focus checks. Offline tests cover the CDP calls and
  refusal paths with fakes.

- Whether real Chrome with a fresh profile, on the owner's IP, passes DataDome on Zocdoc (the reason for this
  feature) and other sites that blocked the host. Expected mostly yes, but a brand-new profile has no history;
  the trial checklist in the setup guide answers it.
- macOS specifics on the owner's Mac: whether Chrome's window stays in the background when launched from launchd
  (move it to another Space if not), and the local network prompt for Python on first use.

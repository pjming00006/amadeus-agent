# Browser experiment: headless shell vs full Chrome

A measured experiment, not a feature. Question: does a genuine full Chromium on the host (headless, or headed on a
virtual display) get through sites that block the browser MCP's Chrome Headless Shell? The answer decides whether a
"full browser on the host" level goes between "home line" and "laptop agent Chrome" in the fallback ladder.
Background: [BROWSER-BOT-CHECKS.md](../../docs/BROWSER-BOT-CHECKS.md) (option 2) and
[MCP.md, Browser](../../docs/MCP.md#browser).

Results so far: [results/REPORT.md](results/REPORT.md) (config A only; B and C need the install below).

## Configs

- **A**: Chrome Headless Shell 159.0.8154.6, exactly as the browser MCP runs it: same binary, flags, context options
  (1280x900 viewport, `en-US`), filtering proxy and request filter.
- **B**: full Chrome for Testing 159.0.8154.6 (same version), headless. Full Chrome only has the new headless mode,
  so this is `--headless=new`.
- **C**: the same full Chrome, headed, on a private Xvfb display (1920x1080, 24-bit), Chrome's own window size (no
  emulated viewport), with the host's fonts plus `fonts-noto-core`.
- **D** (C through the home line): not in the runner. The home line's credential belongs to the browser unit's
  own user (`ra-mcp-browser`), by design, so a script run as the agent can't use it. The home line was off when
  this was written (`sudo ra-homeline --status`: "Switch: off", Mac proxy offline).

B and C drop the MCP's `--disable-gpu`: a desktop Chrome without a GPU falls back to software WebGL by itself.
Everything else is the MCP's flag list.

## Rules (honest browser only)

- No stealth flags or plugins. Nothing spoofed: user agent, WebGL, `navigator`, TLS all stay Chrome's own.
- No CAPTCHA solving, no clicks, no typing, no logins, no forms.
- One visit per page per config, 4 to 7 seconds between pages. No retries. A blocked page gets one more look after
  10 seconds of plain waiting (a non-interactive challenge may clear itself); no reload, no new request from us.
- Every request goes through the MCP's filtering proxy (`sandbox_net`: public addresses, ports 80/443). Chromium's
  own sandbox must be on (the MCP's `sandbox_problem()` check before each page), else the config stops.
- Results are metadata only: HTTP status, blocked or not (fixed kind codes, marker names, the matched block
  phrase), load times, memory (PSS of Chromium's processes, sampled every 0.5 s), fingerprint values read from the
  browser's own properties, and the self-check pages' verdict counts. No page text.

"Blocked" is the browser MCP's own `detect_block()` (`classify.py` feeds it from the page), so it means exactly
what the MCP would report as `Blocked by site`.

## Pages

- Self-checks: `bot.sannysoft.com`, `browserleaks.com/webgl`, CreepJS.
- Targets that blocked the host before: zocdoc.com search (DataDome), reddit.com (403 "blocked by network
  security"), zillow.com (PerimeterX).
- Price sites: costco.com search (opened on 2026-12-02, the control), bestbuy.com search (Akamai).

The list is `PAGES` in [run.py](run.py).

## Run A now (nothing to install)

On the host, as the agent, from a clone of this repo:

```bash
PY="$(ls -d /opt/ra-mcp/servers/browser/*/venv | head -1)/bin/python"
$PY -I scripts/browser-experiment/run.py run --configs A
```

It writes `results/<UTC time>-<configs that ran>.json` and one metadata-only trace action event
(`browser_experiment.run`: counts only; not in the analytics warehouse, which takes only the listed agent families).
About 2 minutes per config.

## Turn on B and C

What `agent_settings.browser_experiment = "on"` installs (`host/lib/browser_experiment.py`, from `agentctl install`):

- Ubuntu packages: `xvfb`, `xauth`, `fonts-noto-core`, `libgtk-3-0t64`, `libvulkan1`, with their dependencies
  (Mesa, GTK and icon themes): about 110 MB of disk.
- Full Chrome for Testing 159.0.8154.6 for linux-arm64, sha256-pinned
  (`4a9ea5f9…ce38`, the same bytes on Google's bucket and Playwright's CDN, checked 2026-12-04): a 208 MB download,
  412 MB unpacked in `/opt/ra-browser-experiment/downloads/<sha256 prefix>/`.
- An AppArmor profile `ra-mcp-browser-experiment-chromium` (`flags=(unconfined)` + `userns` for that one binary,
  like the browser MCP's), so Chrome's own sandbox works under Ubuntu's user-namespace restriction.

Nothing runs until you start the runner: no service, no timer. The runner starts Xvfb (with a random
`MIT-MAGIC-COOKIE`, no TCP) and Chrome as the agent user and stops both at the end. RAM only while it runs: config A
used about 120 MB idle and 225 to 580 MB per page (PSS); expect full Chrome to use more, plus a few MB for Xvfb.
Close other heavy work first; the host has about 2.5 GB free.

Steps:

1. In `terraform/envs/prod/terraform.tfvars`, `agent_settings`: `browser_experiment = "on"`.
2. `make deploy` from the laptop (applies the setting; the first install downloads 208 MB).
3. On the host (`make shell`, or ask the agent), run all three configs one after another:
   ```bash
   cd ~/workspace/remote-agent
   PY="$(ls -d /opt/ra-mcp/servers/browser/*/venv | head -1)/bin/python"
   $PY -I scripts/browser-experiment/run.py run --configs A,B,C
   $PY -I scripts/browser-experiment/run.py report scripts/browser-experiment/results/*-ABC.json \
     --out scripts/browser-experiment/results/REPORT.md
   ```
   Check: `python3 -I host/lib/browser_experiment.py status` prints `"installed": true` and the Chrome path.

## Remove it

1. `browser_experiment = "off"` (or delete the line) and `make deploy`: the Chrome directory and the AppArmor
   profile are deleted.
2. The Ubuntu packages stay (other software may share them). To remove them too, on the host:
   `sudo apt-get remove --autoremove xvfb fonts-noto-core libgtk-3-0t64 libvulkan1` (`xauth` was there before).

## Files

- `run.py`: the runner (`run`, `report`).
- `classify.py`: page HTML -> blocked or not, with the browser MCP's own markers and `detect_block()`.
- `results/`: the result JSON files and `REPORT.md`.
- Tests: `tests/test_browser_experiment.py` (classifier on fixture HTML in `tests/fixtures/browser_experiment/`,
  the report, the install switch). No network.

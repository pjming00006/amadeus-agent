# Browser experiment: headless shell vs full Chrome

A historical record, plus the runner as a measurement tool. Question (2026-12-04): does a genuine full Chromium on
the host (headless, or headed on a virtual display) get through sites that block the browser MCP's Chrome Headless
Shell? Background: [BROWSER-BOT-CHECKS.md](../../docs/BROWSER-BOT-CHECKS.md) (option 2).

## Outcome

Results: [results/REPORT.md](results/REPORT.md) (configs A, B and C, run 2026-12-05 00:16 UTC on the host;
`results/2026-12-05-0016-ABC.json`; the earlier A-only run is `results/2026-12-04-2255-A.json`).

- **A** (headless shell): zocdoc DataDome 403, reddit 403, zillow PerimeterX 403, bestbuy timed out, costco ok.
- **B** (full Chrome, `--headless=new`): the same blocks as A.
- **C** (full Chrome headed on Xvfb): zillow and bestbuy opened, costco ok; zocdoc and reddit still blocked.

So C became the browser MCP's built-in [full browser](../../docs/MCP.md#full-browser) level
(`host/mcp/servers/browser/full_browser.py`): a page the headless shell gets blocked on is retried once in C,
before the home line. Its full Chrome and Xvfb are now part of the browser's own install; the
`agent_settings.browser_experiment` switch and its separate install (`/opt/ra-browser-experiment`, AppArmor profile
`ra-mcp-browser-experiment-chromium`) are gone (`agentctl install` deletes the leftovers).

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

## Run it again

On the host, as the agent, from a clone of this repo (the browser MCP's install brings everything: both
Chromiums, Xvfb, fonts):

```bash
PY="$(ls -d /opt/ra-mcp/servers/browser/*/venv | head -1)/bin/python"
$PY -I scripts/browser-experiment/run.py run --configs A,B,C
$PY -I scripts/browser-experiment/run.py report scripts/browser-experiment/results/<file>.json \
  --out scripts/browser-experiment/results/REPORT.md
```

It writes `results/<UTC time>-<configs that ran>.json` and one metadata-only trace action event
(`browser_experiment.run`: counts only; not in the analytics warehouse, which takes only the listed agent families).
About 2 minutes per config. It runs as the agent user, outside the browser's unit (so no home line: D above).
RAM only while it runs: up to ~1 GB for C on a heavy page. Close other heavy work first; the host has about
2.5 GB free.

## Files

- `run.py`: the runner (`run`, `report`). Its Xvfb and memory helpers are the browser MCP's (`full_browser.py`).
- `classify.py`: page HTML -> blocked or not, with the browser MCP's own markers, `detect_block()` and block kind
  codes, and the block regexes from `host/lib/web_rules.py`.
- `results/`: the result JSON files and `REPORT.md`.
- Tests: `tests/test_browser_experiment.py` (classifier on fixture HTML in `tests/fixtures/browser_experiment/`,
  the report, the committed results). No network.

# Browser: bot checks (assessment)

Why the browser MCP server (`host/mcp/servers/browser/`) gets `Blocked by site` on some public pages even
through the [home line](MCP.md#home-line-optional), and what could help, within the browser's rules:
read-only public pages, never log in, never buy, no CAPTCHA solving, and no way around a block except the
home line (no mirrors, caches or other proxies). This is an assessment, nothing here is built yet unless it
says so. Built since: option 2 (full Chrome, headed under Xvfb) is the browser's
[full browser](MCP.md#full-browser) level (2026-12-05), and option 3 is the
[laptop browser](MCP.md#laptop-browser-optional-off-by-default).

## What the live test showed (2026-12-02)

Home line set up and reachable.

- **Opened directly:** doctorofcredit.com, costco.com.
- **Blocked on AWS and again via the home line:**
  - reddit.com/search: CAPTCHA wall
  - uscardforum.com/latest: Cloudflare "Just a moment..."
  - zillow.com: PerimeterX "Press & Hold"
  - yelp.com/search: DataDome
  - 1point3acres.com/bbs: Cloudflare
- **Not detected:** flyertalk.com/forum returned HTTP 403 with only "403 Unauthorized". Fixed in the same
  PR as this note: a bare 403 page now counts as blocked, so the home line retries it. flyertalk looks like a
  plain IP block, so the home line will probably help there.

So for these five sites the block is about the **browser**, not (only) the address. Chrome Headless Shell
gives itself away in many ways: `HeadlessChrome` in the user agent, `navigator.webdriver`, no GPU (WebGL
renderer "SwiftShader"), missing plugins and codecs, a 1280x900 window without a desktop around it, the
Chrome DevTools Protocol (CDP) that Playwright drives it through, and a UTC timezone with an en-US locale.
Cloudflare Bot Management, DataDome and PerimeterX (HUMAN) score exactly these signals, plus TLS/HTTP2
fingerprints and behavior (no mouse movement, one request and gone). A home IP lowers the score, but not
below their thresholds.

## Options

### 1. Stealth flags and fingerprint hardening on the host

Change the user agent to a normal Chrome one, `--disable-blink-features=AutomationControlled`, patch
`navigator.webdriver`/plugins/WebGL (playwright-stealth, undetected-chromedriver, patchright, Camoufox).

- **Per site:** Cloudflare: sometimes passes its non-interactive check, mostly with a home IP. Reddit: a
  better user agent helps a bit. DataDome (yelp) and PerimeterX (zillow): rarely; they detect CDP and
  patched properties and update weekly. 1point3acres: like Cloudflare above.
- **Effort:** small for a user agent and flags; ongoing for real patching (an arms race, breaks with every
  Chromium update).
- **Concerns:** it's deliberate disguise, which docs/MCP.md rules out today ("No stealth or anti-detection
  plugins"); most of these sites' terms forbid automated access that evades their controls. Third-party
  stealth packages are code we'd have to pin and trust inside the browser's sandbox.
- **Cost:** none.

Honest consistency (timezone `America/Los_Angeles` to match the home line, `Accept-Language` matching the
`en-US` locale) is not disguise, but alone it won't change the outcome for these five sites. Not
implemented in this PR: the gain is too small to justify touching the browser's fingerprint policy.

### 2. Full (headed) Chromium on the host (done)

Run full Chrome instead of Chrome Headless Shell, headed under Xvfb or with `--headless=new`.

**Measured 2026-12-04** on this host ([scripts/browser-experiment](../scripts/browser-experiment/README.md),
[results](../scripts/browser-experiment/results/REPORT.md)): the same Chrome 159 three ways, same pages, same
filtering proxy, honest browser only (no stealth flags, nothing spoofed, no CAPTCHA solving), one visit each.

- **A, Chrome Headless Shell** (the browser until then): zocdoc.com DataDome 403, reddit.com 403, zillow.com
  PerimeterX 403, bestbuy.com timed out after 30 s, costco.com opened. sannysoft: 10 failed tests; CreepJS:
  100% headless. Idle 120 MB.
- **B, full Chrome `--headless=new`**: the same blocks as A. sannysoft: 5 failed. Idle 218 MB.
- **C, full Chrome headed on Xvfb (1920x1080)**: **zillow.com and bestbuy.com opened** (HTTP 200; bestbuy in
  5.9 s), costco.com opened; zocdoc.com (DataDome 403) and reddit.com (403) still blocked. sannysoft: 2 failed;
  CreepJS: 33% headless. Idle 300 MB + Xvfb 15 MB; peak ~1.0 GB on zillow.

**Done:** C is the browser's [full browser](MCP.md#full-browser) level: a page the headless shell gets blocked
on is retried once in C, on the host's address, before the home line. Same unit, user, sandbox, proxy and
refusals as the headless browser; one page at a time; started on demand and stopped after 5 idle minutes; the
unit's memory cap raised to 2 GB for it. DataDome and reddit.com need the laptop browser.

### 3. Run the browser on the owner's Mac

Instead of only tunnelling TCP through the Mac, drive a real Chrome there (Playwright `connect_over_cdp`, or
a small Playwright server on the Mac reached over Tailscale).

- **Per site:** the best chance by far: a real GPU, real fonts, a residential IP and a normal Chrome build.
  Cloudflare (uscardforum, 1point3acres) and Reddit would likely pass; DataDome (yelp) and PerimeterX
  (zillow) often too, though they can still spot CDP automation and may show a "Press & Hold" that we must
  not solve.
- **Effort:** high. A launchd service and a dedicated, empty Chrome profile (separate macOS user ideally),
  an authenticating relay in front of CDP (CDP itself has no auth and gives full control of the browser),
  the browser's network still forced through `home_proxy.py`'s public-only check so it can't reach the LAN,
  all of today's refusals (login, buy, fields) re-applied on a browser we don't sandbox, and the Mac awake.
- **Concerns:** the big one. Today the Mac only relays TCP to public addresses; this would run untrusted
  pages in a browser on the owner's personal machine, steered by an agent that reads untrusted text. A
  Chrome exploit or a mistake in the relay lands on the Mac instead of in a throwaway systemd sandbox on the
  host. Terms of service: still automated access, from the owner's own address (their IP could get
  flagged on these sites).
- **Cost:** none in AWS; Mac CPU, RAM and battery while it runs.

### 4. Site APIs and feeds instead of the page

- **uscardforum.com:** already solved: the [Nitan MCP server](MCP.md#nitan-uscardforumcom) reads the forum
  through Discourse's JSON API (`/latest.json`, `/t/<id>.json`, search). Agents should use it, not the
  browser.
- **reddit.com:** `.json` and `.rss` endpoints (`/search.json?q=…`, `old.reddit.com`) are usually blocked from
  cloud addresses too. Options: open the `.json` URL with `browser_open`, so the home line retries it
  (likely to work: no JavaScript challenge on those endpoints); or the official Data API with an app-only
  OAuth token (a registered "script" app, free for non-commercial use, 100 requests a minute; no user
  login, but a new secret, so through SSM or `ra-app`). Effort: small for the first, medium for the second.
- **yelp.com:** the Yelp Places API (formerly Fusion) gives search results and ratings with an API key;
  it's paid after a trial since 2024. Medium effort, a monthly cost.
- **zillow.com, 1point3acres.com:** no usable public API (Zillow's APIs are for partners). Use other
  sources (web search, county records, other forums).
- **Concerns:** none beyond the API terms; this is the access the sites offer for programs.

### Not acceptable

- **CAPTCHA solving services** (2Captcha, CapSolver, AI solvers): they defeat a control the site put up on
  purpose, and they're against the browser's rules and most sites' terms.
- **Residential proxy networks and scraping APIs** (Bright Data, ScraperAPI, ZenRows): "proxies other than
  the home line", also paid and often built on other people's devices.
- **Caches and mirrors** (Google cache, archive.org, read-it-later services) to get around a block.
- **Logging in** (a Reddit or Zillow account) to get past a wall.

## Recommendation

1. **Use the sites' own APIs.** uscardforum through Nitan (already there; worth saying in the agent's
   browser hints). For Reddit, try `browser_open` on the `.json` URL via the home line first; if that's
   blocked too, add the official Reddit API as a small separate MCP server or skill (owner creates the app).
2. **Keep the browser honest.** No stealth patching (option 1): an endless arms race. Full Chrome on the host
   (option 2) turned out to be worth it once measured (zillow, bestbuy), so it is now built in, honest and
   unpatched, as one retry per blocked page.
3. **For yelp, zillow, 1point3acres, accept the block.** The agent reports it and uses another source; the
   owner opens those pages themselves when it matters. Yelp's paid API only if the owner needs Yelp data
   often.
4. **Don't build the Mac browser (option 3) now.** It's the only option that would beat DataDome and
   PerimeterX at times, but it moves untrusted browsing onto the owner's personal machine. Revisit only if
   blocked sites become a frequent problem, and then as a separate macOS user with a design review first.

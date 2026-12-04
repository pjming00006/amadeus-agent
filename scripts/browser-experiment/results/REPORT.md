# Browser experiment results

Runs: 2026-12-04T22:55:03+00:00 (UTC). Playwright 1.65.3, arm64, 24 fontconfig fonts at run time.

## Configs

- **A** (Chrome Headless Shell (the browser MCP today)): Chrome 159.0.8154.6, launch 174 ms, idle 119.5 MB (+ Xvfb 0.0 MB), sandbox on
- **B** (full Chrome, new headless mode): skipped: full Chrome isn't installed: set agent_settings.browser_experiment = "on" and deploy (scripts/browser-experiment/README.md)
- **C** (full Chrome, headed under Xvfb): skipped: full Chrome isn't installed: set agent_settings.browser_experiment = "on" and deploy (scripts/browser-experiment/README.md)

## Pages

**sannysoft** (self-check)
- A: opened, HTTP 200 · load 3509 ms · peak 260.5 MB

**browserleaks-webgl** (self-check)
- A: opened, HTTP 200 · load 1193 ms · peak 274.7 MB

**creepjs** (self-check)
- A: opened, HTTP 200 · load 584 ms · peak 339.6 MB

**zocdoc** (DataDome)
- A: blocked: datadome, HTTP 403 · load 1020 ms · peak 259.9 MB

**reddit** (Reddit network security (403 from AWS))
- A: blocked: block-page, HTTP 403 · load 190 ms · peak 225.4 MB

**costco** (Akamai (opened directly on 2026-12-02))
- A: opened, HTTP 200 · load 7231 ms · peak 520.1 MB

**bestbuy** (Akamai)
- A: timed out after 30 s, some content shown, not flagged as blocked · load - ms · peak 576.8 MB

**zillow** (PerimeterX)
- A: blocked: perimeterx, HTTP 403 · load 3311 ms · peak 509.6 MB

## Fingerprints (self-check pages)

**A**
- webdriver: True · Headless in UA: True · brands: HeadlessChrome, Not/A)Brand, Chromium
- WebGL: Google Inc. (Google) / ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (LLVM 10.0.0) (0x0000C0DE)), SwiftShader driver)
- fonts: 12 of 50 · plugins: 0 · window.chrome: undefined
- screen [1280, 900, 24], outer [1280, 900], inner [1280, 900], timezone UTC
- sannysoft: 10 failed, 1 warn, 20 passed
- creepjs: 100% headless, 88% like headless, 0% stealth

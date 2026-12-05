# Browser experiment results

Runs: 2026-12-05T00:16:24+00:00 (UTC). Playwright 1.65.3, arm64, 295 fontconfig fonts at run time.

## Configs

- **A** (Chrome Headless Shell (the browser MCP today)): Chrome 159.0.8154.6, launch 268 ms, idle 120.3 MB (+ Xvfb 0.0 MB), sandbox on
- **B** (full Chrome, new headless mode): Chrome 159.0.8154.6, launch 406 ms, idle 218.2 MB (+ Xvfb 0.0 MB), sandbox on
- **C** (full Chrome, headed under Xvfb): Chrome 159.0.8154.6, launch 484 ms, idle 300.4 MB (+ Xvfb 14.6 MB), sandbox on

## Pages

**sannysoft** (self-check)
- A: opened, HTTP 200 · load 3819 ms · peak 260.0 MB
- B: opened, HTTP 200 · load 3804 ms · peak 423.2 MB
- C: opened, HTTP 200 · load 3729 ms · peak 506.1 MB

**browserleaks-webgl** (self-check)
- A: opened, HTTP 200 · load 1077 ms · peak 273.8 MB
- B: opened, HTTP 200 · load 1336 ms · peak 428.3 MB
- C: opened, HTTP 200 · load 1419 ms · peak 507.5 MB

**creepjs** (self-check)
- A: opened, HTTP 200 · load 425 ms · peak 340.8 MB
- B: opened, HTTP 200 · load 590 ms · peak 502.6 MB
- C: opened, HTTP 200 · load 755 ms · peak 588.7 MB

**zocdoc** (DataDome)
- A: blocked: datadome, HTTP 403 · load 1030 ms · peak 265.4 MB
- B: blocked: datadome, HTTP 403 · load 979 ms · peak 437.0 MB
- C: blocked: datadome, HTTP 403 · load 1481 ms · peak 553.7 MB

**reddit** (Reddit network security (403 from AWS))
- A: blocked: block-page, HTTP 403 · load 198 ms · peak 232.8 MB
- B: blocked: block-page, HTTP 403 · load 488 ms · peak 394.0 MB
- C: blocked: block-page, HTTP 403 · load 360 ms · peak 478.0 MB

**costco** (Akamai (opened directly on 2026-12-02))
- A: opened, HTTP 200 · load 5648 ms · peak 562.5 MB
- B: opened, HTTP 200 · load 6163 ms · peak 779.9 MB
- C: opened, HTTP 200 · load 6352 ms · peak 795.1 MB

**bestbuy** (Akamai)
- A: timed out after 30 s, some content shown, not flagged as blocked · load - ms · peak 601.9 MB
- B: timed out after 30 s, some content shown, not flagged as blocked · load - ms · peak 726.6 MB
- C: opened, HTTP 200 · load 5854 ms · peak 903.7 MB

**zillow** (PerimeterX)
- A: blocked: perimeterx, HTTP 403 · load 1197 ms · peak 518.1 MB
- B: blocked: perimeterx, HTTP 403 · load 1264 ms · peak 626.4 MB
- C: opened, HTTP 200 · load 9213 ms · peak 1005.3 MB

## Fingerprints (self-check pages)

**A**
- webdriver: True · Headless in UA: True · brands: HeadlessChrome, Not/A)Brand, Chromium
- WebGL: Google Inc. (Google) / ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (LLVM 10.0.0) (0x0000C0DE)), SwiftShader driver)
- fonts: 18 of 50 · plugins: 0 · window.chrome: undefined
- screen [1280, 900, 24], outer [1280, 900], inner [1280, 900], timezone UTC
- sannysoft: 10 failed, 1 warn, 20 passed
- creepjs: 100% headless, 88% like headless, 0% stealth

**B**
- webdriver: True · Headless in UA: True · brands: Chromium, Not/A)Brand
- WebGL: Google Inc. (Google) / ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (LLVM 10.0.0) (0x0000C0DE)), SwiftShader driver)
- fonts: 18 of 50 · plugins: 5 · window.chrome: object
- screen [1280, 900, 24], outer [1280, 900], inner [1280, 900], timezone UTC
- sannysoft: 5 failed, 0 warn, 26 passed
- creepjs: 100% headless, 63% like headless, 0% stealth

**C**
- webdriver: True · Headless in UA: False · brands: Chromium, Not/A)Brand
- WebGL: Google Inc. (Google) / ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (LLVM 10.0.0) (0x0000C0DE)), SwiftShader driver)
- fonts: 18 of 50 · plugins: 5 · window.chrome: object
- screen [1920, 1080, 24], outer [945, 1060], inner [945, 973], timezone UTC
- sannysoft: 2 failed, 0 warn, 29 passed
- creepjs: 33% headless, 56% like headless, 0% stealth

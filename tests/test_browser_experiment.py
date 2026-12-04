"""Offline tests for the browser experiment (scripts/browser-experiment/): the block classifier on saved fixture
HTML, the report, and the setting-gated install (host/lib/browser_experiment.py). No network, no Chromium.
"""

import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

import support  # noqa: F401  (host/lib on sys.path, test isolation)
from support import ROOT

import browser_experiment  # host/lib

EXP = ROOT / "scripts/browser-experiment"
FIXTURES = ROOT / "tests/fixtures/browser_experiment"


def load(name):
    spec = importlib.util.spec_from_file_location(f"browser_experiment_{name}", EXP / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(EXP))
    spec.loader.exec_module(mod)
    return mod


classify = load("classify")
run = load("run")


def fixture(name):
    return (FIXTURES / name).read_text()


class ClassifierTest(unittest.TestCase):
    def check(self, name, status, blocked, kind):
        v = classify.classify(status, fixture(name))
        self.assertEqual((v["blocked"], v["kind"]), (blocked, kind), v)
        return v

    def test_datadome(self):
        v = self.check("datadome.html", 403, True, "datadome")
        self.assertEqual(v["markers"], ["DataDome bot check"])

    def test_cloudflare(self):
        v = self.check("cloudflare.html", 403, True, "cloudflare")
        self.assertEqual(v["phrase"], "just a moment")

    def test_perimeterx(self):
        self.check("perimeterx.html", 403, True, "perimeterx")

    def test_reddit_network_block(self):
        v = self.check("reddit-network-403.html", 403, True, "block-page")
        self.assertIn("blocked", v["phrase"])

    def test_bare_403(self):
        self.check("bare-403.html", 403, True, "bare-403")

    def test_rate_limit(self):
        self.check("plain-ok.html", 429, True, "rate-limit")

    def test_captcha_wall(self):
        self.check("recaptcha-wall.html", 200, True, "captcha")

    def test_short_captcha_widget_page(self):
        page = '<html><head><title>Hi</title></head><body><div class="g-recaptcha"></div></body></html>'
        self.assertEqual(classify.classify(200, page)["kind"], "captcha")

    def test_content_page_with_a_captcha_widget_is_not_blocked(self):
        v = self.check("content-with-recaptcha.html", 200, False, None)
        self.assertEqual(v["markers"], ["CAPTCHA"])
        self.assertIsNone(v["phrase"])

    def test_block_words_in_scripts_dont_count(self):
        _, text, _ = classify.extract(fixture("content-with-recaptcha.html"))
        self.assertNotIn("access denied", text)

    def test_normal_page(self):
        self.check("plain-ok.html", 200, False, None)

    def test_live_dom_markers_and_text_win(self):
        v = classify.classify(200, "<html><body>x</body></html>", ["PerimeterX bot check"], title="t", text="x")
        self.assertEqual(v["kind"], "perimeterx")

    def test_every_mcp_marker_selector_is_understood(self):
        names = {name for name, _ in classify.MARKERS}
        self.assertEqual(names, set(classify.browser_core.BLOCK_MARKERS.values())
                         | set(classify.browser_core.WEAK_MARKERS.values()))
        with self.assertRaises(ValueError):
            classify.parse_selector("div > p")

    def test_selector_matching(self):
        sel = classify.parse_selector("#main-iframe[src*='Incapsula']")
        self.assertTrue(classify.matches(sel, "iframe", {"id": "main-iframe", "src": "/_Incapsula_Resource?x"}))
        self.assertFalse(classify.matches(sel, "iframe", {"id": "main-iframe", "src": "/other"}))
        self.assertTrue(classify.matches(classify.parse_selector(".h-captcha"), "div", {"class": "a h-captcha"}))


def result(pages, configs):
    return {"started": "2026-12-04T22:55:00+00:00", "playwright": "1.65.3",
            "host": {"arch": "arm64", "fontconfig_fonts": 24}, "pages": pages, "configs": configs}


class ReportTest(unittest.TestCase):
    def test_report_cards_no_tables(self):
        pages = [{"id": "zocdoc", "kind": "target", "defense": "DataDome", "url": "https://www.zocdoc.com/"},
                 {"id": "sannysoft", "kind": "self-check", "url": "https://bot.sannysoft.com/"}]
        a = {"config": "A", "label": "headless shell", "browser_version": "159", "launch_ms": 800,
             "idle_pss_mb": {"chrome": 200, "xvfb": 0}, "sandbox": "on",
             "pages": [{"page": "zocdoc", "status": 403, "blocked": True, "block_kind": "datadome", "load_ms": 900,
                        "peak_pss_mb": {"chrome": 260}, "after_wait": {"blocked": True}},
                       {"page": "sannysoft", "status": 200, "blocked": False, "load_ms": 1000, "text_chars": 10,
                        "peak_pss_mb": {"chrome": 250}, "sannysoft": {"failed": 10, "warn": 1, "passed": 20},
                        "fingerprint": {"webdriver": True, "ua_headless": True, "ua_brands": ["HeadlessChrome"],
                                        "webgl_vendor": "Google", "webgl_renderer": "SwiftShader",
                                        "fonts_found": 12, "fonts_tested": 50}}]}
        b = {"config": "B", "label": "full headless", "skipped": "full Chrome isn't installed"}
        text = run.report([result(pages, [a, b])])
        self.assertIn("- A: blocked: datadome, HTTP 403", text)
        self.assertIn("**B** (full headless): skipped", text)
        self.assertIn("sannysoft: 10 failed", text)
        self.assertFalse([line for line in text.splitlines() if line.startswith("|")])

    def test_verdicts(self):
        self.assertEqual(run.verdict(None), "not run")
        self.assertIn("cleared after waiting",
                      run.verdict({"blocked": True, "block_kind": "cloudflare", "status": 403,
                                   "after_wait": {"blocked": False}}))
        self.assertIn("timed out", run.verdict({"error": "TimeoutError: x", "status": None, "text_chars": 0}))

    def test_checked_in_results_are_metadata_only(self):
        allowed = {"page", "kind", "url", "sandbox", "load_ms", "status", "settled_ms", "blocked", "block_kind",
                   "markers", "phrase", "final_host", "text_chars", "after_wait", "fingerprint", "sannysoft",
                   "creepjs", "peak_pss_mb", "proxy_refusals", "error"}
        for path in sorted((EXP / "results").glob("*.json")):
            data = json.loads(path.read_text())
            for c in data["configs"]:
                for p in c.get("pages", []):
                    with self.subTest(file=path.name, config=c["config"], page=p["page"]):
                        self.assertLessEqual(set(p), allowed)

    def test_configs_never_turn_the_sandbox_off(self):
        for name, cfg in run.CONFIGS.items():
            with self.subTest(config=name):
                self.assertEqual(run.browser_core.launch_args(cfg["args"]), cfg["args"])
                self.assertFalse([a for a in cfg["args"] if "user-agent" in a or "AutomationControlled" in a])


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.home = pathlib.Path(tempfile.mkdtemp())
        self.logs = []

    def cfg(self, value):
        return {"settings": {"browser_experiment": value}} if value is not None else {}

    def test_setting(self):
        self.assertTrue(browser_experiment.enabled(self.cfg("on")))
        self.assertTrue(browser_experiment.enabled(self.cfg(" ON ")))
        for v in (None, "off", "", "yes"):
            self.assertFalse(browser_experiment.enabled(self.cfg(v)))

    def test_pin(self):
        p = browser_experiment.pin("arm64")
        self.assertRegex(p["sha256"], r"^[0-9a-f]{64}$")
        self.assertIn(f"/{browser_experiment.VERSION}/linux-arm64/chrome-linux-arm64.zip", p["url"])
        server = json.loads((ROOT / "host/mcp/servers/browser/server.json").read_text())
        self.assertIn(f"/{browser_experiment.VERSION}/", server["downloads"]["chromium"]["arm64"]["url"],
                      "keep the experiment's Chrome on the browser MCP's version")
        with self.assertRaises(RuntimeError):
            browser_experiment.pin("x64")

    def test_off_installs_nothing_and_removes_leftovers(self):
        (self.home / "downloads/abc").mkdir(parents=True)
        rt = browser_experiment.mcp_runtime
        with mock.patch.object(rt, "ensure_apt") as apt, mock.patch.object(rt, "ensure_download") as dl, \
                mock.patch.object(browser_experiment.mcp_apparmor, "remove", return_value=True) as rm:
            self.assertEqual(browser_experiment.install(self.cfg("off"), self.home, self.logs.append), "off")
        apt.assert_not_called()
        dl.assert_not_called()
        rm.assert_called_once_with("browser-experiment", self.logs.append)
        self.assertFalse(self.home.exists())

    def test_on_installs_packages_chrome_and_profile(self):
        rt = browser_experiment.mcp_runtime
        sha = browser_experiment.pin("arm64")["sha256"]
        d = rt.download_dir(sha, self.home)
        old = self.home / "downloads/0000000000000000"
        old.mkdir(parents=True)
        with mock.patch.object(rt, "arch", return_value="arm64"), \
                mock.patch.object(rt, "ensure_apt") as apt, \
                mock.patch.object(rt, "ensure_download", return_value=d) as dl, \
                mock.patch.object(browser_experiment.mcp_apparmor, "ensure") as aa:
            self.assertEqual(browser_experiment.install(self.cfg("on"), self.home, self.logs.append), "on")
        apt.assert_called_once_with(browser_experiment.APT)
        self.assertIn("xvfb", browser_experiment.APT)
        dl.assert_called_once_with(browser_experiment.pin("arm64")["url"], sha, self.home)
        self.assertEqual(aa.call_args.args[:2], ("browser-experiment", d / "chrome"))
        self.assertFalse(old.exists())

    def test_status(self):
        with mock.patch.object(browser_experiment.mcp_runtime, "arch", return_value="arm64"):
            self.assertEqual(browser_experiment.status(self.cfg(None), self.home),
                             {"setting": "off", "installed": False})

    def test_agentctl_install_runs_it(self):
        text = (ROOT / "host/bin/agentctl").read_text()
        self.assertIn('"$RA_ROOT/lib/browser_experiment.py" install', text)
        install = text[text.index("ensure_gateway\n  ensure_browser_experiment"):]
        self.assertTrue(install)

    def test_documented(self):
        example = (ROOT / "terraform/envs/prod/terraform.tfvars.example").read_text()
        self.assertIn("browser_experiment", example)


if __name__ == "__main__":
    unittest.main()

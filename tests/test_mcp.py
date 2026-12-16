"""Offline tests for the shared MCP servers (docs/MCP.md): the registry (host/mcp/servers,
lib/mcp_host/mcp_registry.py), account registration (lib/mcp_host/mcp_sync.py + providers/*/mcp.py) for both
providers and both accounts in a temporary HOME, and the runtime's command/unit/drop-in
(lib/mcp_host/mcp_runtime.py). No network, no systemd, no root.

Run: make test   (or: python -m unittest discover -s tests)
"""

import contextlib
import datetime
import importlib.util
import io
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from unittest import mock

import support
import host_config
from support import ROOT
from ra_common import instance_switches, trace
from mcp_host import mcp_apparmor  # noqa: E402
from mcp_host import mcp_registry as reg  # noqa: E402
from mcp_host import mcp_runtime as rt  # noqa: E402
from mcp_host import mcp_sync  # noqa: E402

HOST = ROOT / "host"
LOCK_INTEGRITY = "sha512-AAAA"
HASH = " \\\n    --hash=sha256:" + "a" * 64


def py_lock(*pins):
    """A python-requirements.txt pinning (and hashing) pins, plus one transitive dependency."""
    return "# lock\n" + "".join(f"{p}{HASH}\n" for p in pins + ("cffi==2.1.1",))


def node_server(name="demo", port=39150, **extra):
    s = {"name": name, "description": "demo server", "enabled": True, "runtime": "node",
         "package": "@demo/mcp", "version": "1.2.3", "integrity": LOCK_INTEGRITY, "bin": "demo-mcp",
         "transport": "stdio", "port": port, "args": ["--port", "{port}", "--x", "{files}/tool"],
         "tools": {"allow": ["read"], "deny": ["write"]}}
    s.update(extra)
    return s


SEATS_TOOLS = ["get_capabilities", "get_flight_details", "get_flights", "list_routes", "list_transfer_partners",
               "list_transfer_program_mileage_programs", "search_airports", "search_help_docs"]


def remote_server(name="seats-aero", **extra):
    s = {"name": name, "description": "hosted demo", "enabled": True, "runtime": "remote",
         "url": "https://hosted.example.com/mcp", "tools": {"allow": ["get_flights", "search_airports"]}}
    s.update(extra)
    return s


def node_lock(server):
    return {"name": f"ra-mcp-{server['name']}", "lockfileVersion": 3, "packages": {
        "": {"dependencies": {server["package"]: server["version"]}},
        f"node_modules/{server['package']}": {"version": server["version"], "integrity": server["integrity"]},
        "node_modules/zod": {"version": "3.0.0", "integrity": "sha512-BBBB"}}}


class TempRoot(unittest.TestCase):
    """A temporary RA_ROOT with the real providers, runtimes.json and bridge pins, and our own
    servers; plus a temporary HOME."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(self.tmp.name)
        self.root = base / "root"
        self.home = base / "home"
        self.home.mkdir()
        shutil.copytree(HOST / "providers", self.root / "providers")
        (self.root / "mcp/servers").mkdir(parents=True)
        for f in ("runtimes.json", "bridge-requirements.txt", "localhost.mjs"):
            shutil.copy(HOST / "mcp" / f, self.root / "mcp" / f)

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, server, lock=True, files=("tool",)):
        d = self.root / "mcp/servers" / server["name"]
        d.mkdir(parents=True, exist_ok=True)
        (d / "server.json").write_text(json.dumps(server))
        if lock and server.get("runtime") == "node":
            (d / "package-lock.json").write_text(json.dumps(node_lock(server)))
        for f in files:
            (d / f).write_text("#!/bin/sh\n")
        return d

    def load(self):
        return reg.load(self.root)


class RealRegistryTest(unittest.TestCase):
    """The committed registry: valid, pinned, and Nitan read-only without a login."""

    def test_registry_is_valid(self):
        servers = reg.load(HOST)
        self.assertIn("nitan", [s["name"] for s in servers])
        self.assertEqual(len({s.get("port") for s in servers if s.get("port")}),
                         len([s for s in servers if s.get("port")]))

    def test_nitan_is_pinned_and_matches_its_lock(self):
        s = next(x for x in reg.load(HOST) if x["name"] == "nitan")
        self.assertEqual((s["package"], s["version"]), ("@nitansde/mcp", "2.1.1"))
        lock = json.loads((HOST / "mcp/servers/nitan/package-lock.json").read_text())["packages"]
        self.assertEqual(lock["node_modules/@nitansde/mcp"]["integrity"], s["integrity"])
        self.assertTrue(all(v.get("integrity") for k, v in lock.items() if k))
        self.assertTrue(all(v.get("resolved", "").startswith("https://registry.npmjs.org/") for k, v in lock.items() if k))

    def test_nitan_has_no_login_and_denies_account_tools(self):
        s = next(x for x in reg.load(HOST) if x["name"] == "nitan")
        text = json.dumps({k: s[k] for k in ("env", "secrets", "args")})
        for word in ("NITAN_USERNAME", "NITAN_PASSWORD", "--username", "--password", "user_api_key"):
            self.assertNotIn(word, text)
        self.assertEqual(s["secrets"], [])
        self.assertFalse(s["state"])  # read-only HOME: its /auth page can't save a login
        self.assertIn("discourse_list_notifications", s["tools"]["deny"])
        self.assertTrue(s["tools"]["allow"])  # allowlist: a tool added by an upgrade isn't auto-approved
        self.assertFalse(set(s["tools"]["allow"]) & set(s["tools"]["deny"]))

    def test_nitan_bypass_runs_on_its_own_locked_python(self):
        s = next(x for x in reg.load(HOST) if x["name"] == "nitan")
        args = s["args"]
        self.assertEqual(args[args.index("--python_path") + 1], "{python}")
        # cloudscraper isn't installed (403 from AWS, and "both" doesn't fall through on a 403)
        self.assertEqual(args[args.index("--bypass_method") + 1], "curl_cffi")
        self.assertEqual(reg.python_packages(s), [("curl_cffi", "0.17.0")])
        req = HOST / "mcp/servers/nitan" / reg.PYTHON_REQUIREMENTS
        self.assertEqual(reg.requirements_errors(req, "curl_cffi", "0.17.0"), [])
        self.assertNotIn("cloudscraper", req.read_text())
        self.assertFalse((HOST / "mcp/servers/nitan/no-bypass").exists())

    def test_seats_aero_is_hosted_and_read_only(self):
        s = next(x for x in reg.load(HOST) if x["name"] == "seats-aero")
        self.assertEqual((s["runtime"], s["url"], reg.url(s)), ("remote", "https://seats.aero/mcp", "https://seats.aero/mcp"))
        self.assertNotIn("headers", s)  # OAuth tokens live in each CLI account, never in the repo
        # exactly the 8 anonymous tools (all readOnlyHint): Pro and alert-writing tools aren't auto-approved
        self.assertEqual(sorted(s["tools"]["allow"]), SEATS_TOOLS)
        self.assertFalse([t for t in s["tools"]["allow"] if "alert" in t])
        self.assertEqual((s["providers"], s["accounts"]), (["claude", "codex", "local", "deepseek"], ["main", "alt"]))
        self.assertNotIn(s, reg.local(reg.load(HOST)))  # nothing to install or run here

    def test_google_flights_is_pinned_read_only_and_omits_ratelimit(self):
        s = next(x for x in reg.load(HOST) if x["name"] == "google-flights")
        self.assertEqual((s["runtime"], s["package"], s["version"], s["extras"]), ("python", "flights", "0.11.1", ["mcp"]))
        self.assertEqual((s["bin"], s["transport"], s["args"], s["secrets"], s["env"]), ("fli-mcp", "stdio", [], [], {}))
        self.assertFalse(s["state"])
        self.assertEqual(sorted(s["tools"]["allow"]), ["find_airports", "search_dates", "search_explore", "search_flights"])
        self.assertIn("get_booking_options", s["tools"]["deny"])  # broken upstream (fli#223)
        self.assertEqual((s["providers"], s["accounts"]), (["claude", "codex", "local", "deepseek"], ["main", "alt"]))
        self.assertEqual(s["source"]["commit"], "f43a92d85fcab34d80ea822c6cb0870aaeb33d90")
        req = HOST / "mcp/servers/google-flights/requirements.txt"
        names = reg.requirement_names(req.read_text())
        for pkg in ("flights", "fastmcp", "mcp", "curl-cffi"):
            self.assertIn(pkg, names)
        self.assertNotIn("ratelimit", names)  # sdist-only, never imported
        self.assertEqual(reg.lock_requirement("google-flights", HOST), ("flights[mcp]==0.11.1", ["ratelimit"]))

    def test_google_hotels_is_pinned_read_only_and_replaces_ratelimit(self):
        s = next(x for x in reg.load(HOST) if x["name"] == "google-hotels")
        self.assertEqual((s["runtime"], s["package"], s["version"]), ("python", "stays", "0.1.1"))
        # our server.py (ratelimit stand-in) starts stays' stdio server; never `stays setup`
        self.assertEqual((s["bin"], s["transport"], s["args"], s["secrets"]), ("python", "stdio", ["{files}/server.py"], []))
        self.assertEqual(s["env"], {"STAYS_RPS": "2"})  # one shared IP: well under upstream's 10/s
        self.assertFalse(s["state"])
        self.assertEqual(sorted(s["tools"]["allow"]), ["get_hotel_details", "search_hotels", "search_hotels_with_details"])
        self.assertEqual((s["providers"], s["accounts"]), (["claude", "codex", "local", "deepseek"], ["main", "alt"]))
        self.assertEqual(s["source"]["commit"], "2b4717bed7c26401661d595046436eed77df2673")
        req = HOST / "mcp/servers/google-hotels/requirements.txt"
        names = reg.requirement_names(req.read_text())
        for pkg in ("stays", "fastmcp", "mcp", "curl-cffi", "tenacity", "pydantic-settings"):
            self.assertIn(pkg, names)
        self.assertNotIn("ratelimit", names)  # sdist-only; server.py provides it
        self.assertEqual(reg.lock_requirement("google-hotels", HOST), ("stays==0.1.1", ["ratelimit"]))

    def test_google_hotels_ratelimit_stand_in(self):
        spec = importlib.util.spec_from_file_location("hotels_server", HOST / "mcp/servers/google-hotels/server.py")
        srv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(srv)
        m = srv.ratelimit_module()
        now = [100.0]
        calls, slept = [], []
        limiter = m.limits(calls=2, period=1, clock=lambda: now[0])

        @m.sleep_and_retry
        @limiter
        def post(i):
            calls.append(i)
            return i

        def fake_sleep(s):  # sleeping moves the clock past the window
            slept.append(s)
            now[0] += s

        with mock.patch.object(srv.time, "sleep", fake_sleep):
            self.assertEqual([post(i) for i in range(5)], [0, 1, 2, 3, 4])
        self.assertEqual(calls, [0, 1, 2, 3, 4])
        self.assertEqual(slept, [1.0, 1.0])  # the 3rd and 5th calls waited out a full window
        with self.assertRaises(m.RateLimitException):  # without sleep_and_retry the limiter refuses
            for _ in range(3):
                limiter(lambda: None)()

    def test_bridge_requirements_are_hashed_and_pinned(self):
        b = reg.runtimes(HOST)["bridge"]
        self.assertEqual(reg.requirements_errors(HOST / "mcp" / b["requirements"], b["package"], b["version"]), [])

    def test_node_is_pinned_for_arm64(self):
        node = reg.runtimes(HOST)["node"]
        self.assertRegex(node["version"], r"^v\d+\.\d+\.\d+$")
        self.assertRegex(node["sha256"]["arm64"], r"^[0-9a-f]{64}$")

    def test_executables_are_shell_scripts(self):
        # host/mcp/servers/*/* is shellchecked by make validate; executables must be scripts.
        for s in reg.load(HOST):
            for f in s.get("executables", []):
                self.assertTrue((pathlib.Path(s["dir"]) / f).read_text().startswith("#!/bin/sh"), f)


class ValidationTest(TempRoot):
    def errors(self, server, **kw):
        d = self.add(server, **kw)
        return reg.validate(json.loads((d / "server.json").read_text()), d, self.root)

    def test_valid_server(self):
        self.assertEqual(self.errors(node_server()), [])
        self.assertEqual(self.load()[0]["accounts"], ["main", "alt"])
        self.assertEqual(self.load()[0]["providers"], ["claude", "codex", "deepseek", "local"])

    def test_unpinned_versions_are_rejected(self):
        for v in ("^1.2.3", "latest", "~1.2", "1.x", ">=1", ""):
            s = node_server(version=v)
            self.assertTrue(any("version" in e for e in self.errors(s, lock=False)), v)

    def test_secrets_never_inline(self):
        errs = self.errors(node_server(env={"FORUM_PASSWORD": "x"}))
        self.assertTrue(any("secrets" in e for e in errs), errs)
        self.assertEqual(self.errors(node_server(secrets=["FORUM_PASSWORD"])), [])
        errs = self.errors({"name": "hosted", "description": "x", "enabled": True, "runtime": "remote",
                            "url": "https://mcp.example.com/mcp", "headers": {"Authorization": "Bearer x"}})
        self.assertTrue(any("headers" in e for e in errs), errs)

    def test_typos_and_bad_values(self):
        self.assertTrue(any("unknown keys" in e for e in self.errors(node_server(enabeld=True))))
        self.assertTrue(any("port" in e for e in self.errors(node_server(port=8080))))
        self.assertTrue(any("placeholders" in e for e in self.errors(node_server(args=["{prot}"]))))
        d = self.add(node_server())
        self.assertTrue(any("directory" in e for e in reg.validate(dict(node_server(), name="other"), d, self.root)))
        self.assertTrue(any("both" in e for e in self.errors(node_server(tools={"allow": ["a"], "deny": ["a"]}))))
        self.assertTrue(any("providers" in e for e in self.errors(node_server(providers=["gemini"]))))
        self.assertTrue(any("accounts" in e for e in self.errors(node_server(accounts=["team"]))))
        self.assertTrue(any("http" in e for e in self.errors({"name": "hosted", "description": "x", "enabled": True,
                                                              "runtime": "remote", "url": "http://x/mcp"})))

    def test_names(self):
        for name in ("seats-aero", "nitan", "a_b", "x1-y2_z3", "a" * 25):
            self.assertEqual(self.errors(remote_server(name=name)), [], name)
            self.assertLessEqual(len(rt.run_user(name)), 32)  # Linux user names stop at 32
        for name in ("-a", "a-", "a__b", "a--b", "a_-b", "Seats", "1a", "a.b", "a" * 26):
            errs = reg.validate(remote_server(name=name), self.root / "mcp/servers" / name, self.root)
            self.assertTrue(any("name" in e for e in errs), name)

    def test_remote_server(self):
        self.assertEqual(self.errors(remote_server()), [])
        s = self.load()[0]
        self.assertEqual((s["providers"], s["accounts"]), (["claude", "codex", "deepseek", "local"], ["main", "alt"]))
        self.assertEqual(reg.local(self.load()), [])
        for bad in ({"port": 39150}, {"package": "x"}, {"secrets": ["X_TOKEN"]}):
            self.assertTrue(any("unknown keys" in e for e in self.errors(remote_server(**bad))), bad)
        for url in ("http://seats.aero/mcp", "https://", "seats.aero/mcp", 5, None):
            self.assertTrue(any("url" in e for e in self.errors(remote_server(url=url))), url)
        for h in ({"X-Api-Key": "k"}, {"authorization": "Bearer x"}, {"Cookie": "a"}):
            self.assertTrue(any("headers" in e for e in self.errors(remote_server(headers=h))), h)
        self.assertEqual(self.errors(remote_server(headers={"X-Client": "remote-agent"})), [])

    def test_lock_must_match(self):
        s = node_server()
        d = self.add(s)
        lock = node_lock(s)
        lock["packages"]["node_modules/@demo/mcp"]["integrity"] = "sha512-OTHER"
        (d / "package-lock.json").write_text(json.dumps(lock))
        self.assertTrue(any("integrity" in e for e in reg.validate(s, d, self.root)))
        (d / "package-lock.json").unlink()
        self.assertTrue(any("mcp-lock.sh" in e for e in reg.validate(s, d, self.root)))

    def test_python_requirements_need_hashes(self):
        s = {"name": "py", "description": "x", "enabled": True, "runtime": "python", "package": "demo-mcp",
             "version": "0.1.0", "bin": "demo-mcp", "transport": "http", "port": 39160}
        d = self.add(s, files=())
        (d / "requirements.txt").write_text("demo-mcp==0.1.0\n")
        self.assertTrue(any("--hash" in e for e in reg.validate(s, d, self.root)))
        (d / "requirements.txt").write_text("demo-mcp==0.1.0 \\\n    --hash=sha256:" + "a" * 64 + "\n")
        self.assertEqual(reg.validate(s, d, self.root), [])

    def test_python_sidecar(self):
        s = node_server(python={"packages": ["curl_cffi==0.17.0"]},
                        args=["--python_path", "{python}"])
        d = self.add(s)
        self.assertTrue(any("mcp-lock.sh demo" in e for e in reg.validate(s, d, self.root)))
        (d / reg.PYTHON_REQUIREMENTS).write_text(py_lock("curl-cffi==0.17.0"))  # PEP 503 names match
        self.assertEqual(reg.validate(s, d, self.root), [])
        self.assertEqual(self.load()[0]["python"], {"packages": ["curl_cffi==0.17.0"]})
        (d / reg.PYTHON_REQUIREMENTS).write_text(py_lock("curl-cffi==0.16.0"))
        self.assertTrue(any("not pinned to 0.17.0" in e for e in reg.validate(s, d, self.root)))
        (d / reg.PYTHON_REQUIREMENTS).write_text(py_lock("curl-cffi==0.17.0") + "certifi==2026.1.1\n")
        self.assertTrue(any("--hash" in e for e in reg.validate(s, d, self.root)))

    def test_python_sidecar_must_be_well_formed(self):
        for py in ({"packages": ["curl_cffi>=0.5"]}, {"packages": ["curl_cffi"]}, {"packages": []},
                   {"packages": "curl_cffi==0.17.0"}, {"requirements": "x.txt"}, ["curl_cffi==0.17.0"], None,
                   {"packages": ["curl_cffi==latest"]}):
            errs = self.errors(node_server(python=py))
            self.assertTrue(any(e.startswith("python") for e in errs), (py, errs))
        errs = self.errors(node_server(args=["{python}"]))
        self.assertTrue(any("args use {python}" in e for e in errs), errs)
        py = {"name": "py", "description": "x", "enabled": True, "runtime": "python", "package": "demo-mcp",
              "version": "0.1.0", "bin": "demo-mcp", "transport": "http", "port": 39160, "args": ["{python}"]}
        d = self.add(py, files=())
        (d / "requirements.txt").write_text(f"demo-mcp==0.1.0{HASH}\n")
        self.assertEqual(reg.validate(py, d, self.root), [])  # a python server's {python}: its venv
        py["python"] = {"packages": ["x==1"]}
        self.assertTrue(any("only for node" in e for e in reg.validate(py, d, self.root)))

    def py_server(self, req="demo-mcp==0.1.0", **extra):
        s = {"name": "py", "description": "x", "enabled": True, "runtime": "python", "package": "demo-mcp",
             "version": "0.1.0", "bin": "demo-mcp", "transport": "stdio", "port": 39160}
        s.update(extra)
        d = self.add(s, files=())
        (d / "requirements.txt").write_text(py_lock(*req.split()))
        return s, d

    def test_extras_and_omit(self):
        s, d = self.py_server(extras=["mcp"], omit=["ratelimit"])
        self.assertEqual(reg.validate(s, d, self.root), [])
        self.assertEqual(reg.lock_requirement("py", self.root), ("demo-mcp[mcp]==0.1.0", ["ratelimit"]))
        s, d = self.py_server("demo-mcp==0.1.0 ratelimit==2.2.1", omit=["ratelimit"])
        self.assertTrue(any("still pins omitted" in e for e in reg.validate(s, d, self.root)))
        for bad in ({"extras": []}, {"extras": "mcp"}, {"extras": ["m cp"]}, {"omit": ["demo_mcp"]},
                    {"omit": [""]}):
            s, d = self.py_server(**bad)
            self.assertTrue(any(e.startswith(("extras", "omit")) for e in reg.validate(s, d, self.root)), bad)
        s, d = self.py_server()
        self.assertEqual(reg.lock_requirement("py", self.root), ("demo-mcp==0.1.0", []))
        errs = self.errors(node_server(extras=["mcp"], omit=["x"]))
        self.assertTrue(any("extras: only for python" in e for e in errs), errs)
        self.assertTrue(any("omit: only for python" in e for e in errs), errs)

    def test_own_code_servers(self):
        """with / host_lib / downloads / apt / unit / outbox (the browser server's keys)."""
        (self.root / "lib").mkdir()
        (self.root / "lib/sandbox_net.py").write_text("# shared\n")
        good = {"with": ["mcp==1.30.0"], "host_lib": ["sandbox_net.py"], "bin": "python",
                "args": ["{files}/server.py", "--chromium", "{downloads}/chromium/x", "--outbox", "{outbox}"],
                "downloads": {"chromium": {"arm64": {"url": "https://dl.example.com/c.zip", "sha256": "a" * 64}}},
                "apt": ["libnss3", "fonts-liberation"], "outbox": True,
                "unit": {"CPUQuota": "80%", "TasksMax": "512", "MemoryHigh": "600M", "SystemCallErrorNumber": "EPERM",
                         "IPAddressDeny": "10.0.0.0/8 fc00::/7"}}
        s, d = self.py_server("demo-mcp==0.1.0 mcp==1.30.0", **good)
        self.assertEqual(reg.validate(s, d, self.root), [])
        self.assertEqual(reg.lock_requirement("py", self.root), ("demo-mcp==0.1.0\nmcp==1.30.0", []))
        s, d = self.py_server(**good)  # the lock lacks mcp
        self.assertTrue(any("mcp missing" in e for e in reg.validate(s, d, self.root)))
        bad = [({"with": ["mcp>=1"]}, "with"), ({"host_lib": ["nope.py"]}, "host_lib"),
               ({"host_lib": ["../x.py"]}, "host_lib"),
               ({"downloads": {"c": {"arm64": {"url": "http://x.example.com/c.zip", "sha256": "a" * 64}}}}, "downloads"),
               ({"downloads": {"c": {"arm64": {"url": "https://x.example.com/c.zip", "sha256": "abc"}}}}, "downloads"),
               ({"downloads": {"c": {"riscv": {"url": "https://x.example.com/c.zip", "sha256": "a" * 64}}}}, "downloads"),
               ({"apt": ["libnss3; rm -rf /"]}, "apt"), ({"unit": {"User": "root"}}, "unit"),
               ({"unit": {"ProtectSystem": "no"}}, "unit"), ({"unit": {"CPUQuota": "lots"}}, "unit"),
               ({"unit": {"IPAddressDeny": "10.0.0.0/33"}}, "unit"), ({"unit": {"IPAddressDeny": ""}}, "unit"),
               ({"outbox": "yes"}, "outbox"), ({"outbox": False}, "args"), ({"downloads": None}, "args")]
        for extra, key in bad:
            with self.subTest(extra=extra):
                merged = {k: v for k, v in {**good, **extra}.items() if v is not None}
                s, d = self.py_server("demo-mcp==0.1.0 mcp==1.30.0", **merged)
                errs = reg.validate(s, d, self.root)
                self.assertTrue(any(e.startswith(key) for e in errs), errs)
        s, d = self.py_server("demo-mcp==0.1.0 mcp==1.30.0", **good)
        h = reg.install_hash(self.load()[0], self.root)
        self.assertIsNone(self.load()[0]["chromium_sandbox"])
        (self.root / "lib/sandbox_net.py").write_text("# changed\n")  # shared code is part of the build
        self.assertNotEqual(h, reg.install_hash(self.load()[0], self.root))
        errs = self.errors(node_server(**{"with": ["x==1"]}))
        self.assertTrue(any("with: only for python" in e for e in errs), errs)

    def test_omit_requirements_drops_the_whole_entry(self):
        text = ("# header\n"
                "plotext==5.3.2 \\\n    --hash=sha256:aa \\\n    --hash=sha256:bb\n    # via flights\n"
                "ratelimit==2.2.1 \\\n    --hash=sha256:cc\n    # via flights\n"
                "Rich==15.0.0 \\\n    --hash=sha256:dd\n    # via\n    #   flights\n    #   typer\n")
        out = reg.omit_requirements(text, ["RateLimit"], "flights")
        self.assertNotIn("sha256:cc", out)
        self.assertIn("# ratelimit==2.2.1 omitted", out)
        self.assertEqual(reg.requirement_names(out), ["plotext", "rich"])
        self.assertIn("#   typer", out)
        self.assertEqual(reg.omit_requirements(text, [], "flights"), text)

    def test_lock_python_input(self):
        self.add(node_server(), lock=False)
        self.assertEqual(reg.lock_python_input("demo", self.root), [])
        self.add(node_server(python={"packages": ["curl_cffi==0.17.0", "brotli==1.2.0"]}), lock=False)
        self.assertEqual(reg.lock_python_input("demo", self.root), ["curl_cffi==0.17.0", "brotli==1.2.0"])
        self.add(node_server(python={"packages": ["curl_cffi>=0.17"]}), lock=False)
        with self.assertRaises(reg.RegistryError):
            reg.lock_python_input("demo", self.root)

    def test_install_hash_follows_the_python_pins(self):
        d = self.add(node_server(python={"packages": ["curl_cffi==0.17.0"]}))
        (d / reg.PYTHON_REQUIREMENTS).write_text(py_lock("curl_cffi==0.17.0"))
        h = reg.install_hash(self.load()[0], self.root)
        (d / reg.PYTHON_REQUIREMENTS).write_text(py_lock("curl_cffi==0.17.0").replace("cffi==2.1.1", "cffi==2.1.2"))
        h2 = reg.install_hash(self.load()[0], self.root)
        self.assertNotEqual(h, h2)
        with mock.patch.object(reg, "system_python", lambda: "/usr/bin/python3.99"):  # an OS upgrade
            self.assertNotEqual(h2, reg.install_hash(self.load()[0], self.root))

    def test_duplicate_ports_fail_the_whole_load(self):
        self.add(node_server("one", 39150))
        self.add(node_server("two", 39150))
        with self.assertRaisesRegex(reg.RegistryError, "already used"):
            self.load()

    def test_install_hash_follows_the_pins(self):
        d = self.add(node_server())
        h = reg.install_hash(self.load()[0], self.root)
        self.assertEqual(h, reg.install_hash(self.load()[0], self.root))
        lock = json.loads((d / "package-lock.json").read_text())
        lock["packages"]["node_modules/zod"]["version"] = "3.0.1"
        (d / "package-lock.json").write_text(json.dumps(lock))
        self.assertNotEqual(h, reg.install_hash(self.load()[0], self.root))

    def test_lock_input_works_without_a_valid_lock(self):
        # A new server (no lock yet) and an upgraded one (stale lock) can't load(), but can be locked.
        s = node_server(integrity="sha512-TODO")
        self.add(s, lock=False)
        with self.assertRaises(reg.RegistryError):
            self.load()
        self.assertEqual(rt.lock_package_json("demo", self.root),
                         {"name": "ra-mcp-demo", "private": True, "dependencies": {"@demo/mcp": "1.2.3"}})
        d = self.add(node_server(version="1.2.4"), lock=False)
        (d / "package-lock.json").write_text(json.dumps(node_lock(node_server())))  # still 1.2.3
        with self.assertRaises(reg.RegistryError):
            self.load()
        self.assertEqual(rt.lock_package_json("demo", self.root)["dependencies"], {"@demo/mcp": "1.2.4"})
        self.add(node_server(version="^1.2.4"), lock=False)
        with self.assertRaisesRegex(reg.RegistryError, "exact version"):
            rt.lock_package_json("demo", self.root)
        with self.assertRaises(reg.RegistryError):
            rt.lock_package_json("missing", self.root)

    def test_install_hash_includes_the_localhost_preload(self):
        self.add(node_server())
        h = reg.install_hash(self.load()[0], self.root)
        (self.root / "mcp/localhost.mjs").write_text("// changed\n")
        self.assertNotEqual(h, reg.install_hash(self.load()[0], self.root))

    def test_urls(self):
        self.add(node_server())
        self.add({"name": "hosted", "description": "x", "enabled": True, "runtime": "remote",
                  "url": "https://mcp.example.com/mcp"}, files=())
        urls = {s["name"]: reg.url(s) for s in self.load()}
        self.assertEqual(urls, {"demo": "http://127.0.0.1:39150/mcp", "hosted": "https://mcp.example.com/mcp"})


class SyncBase(TempRoot):
    """Both providers' main + alt accounts in a temporary HOME, with hand-made content."""

    def setUp(self):
        super().setUp()
        self.claude, self.claude_work = self.home / ".claude", self.home / ".claude-alt"
        self.codex, self.codex_work = self.home / ".codex", self.home / ".codex-alt"
        for d in (self.claude, self.claude_work, self.codex, self.codex_work):
            d.mkdir()
        self.write(self.home / ".claude.json", {"numStartups": 5, "mcpServers": {"mine": {"type": "stdio", "command": "x"}}})
        self.write(self.claude_work / ".claude.json", {"oauthAccount": {"email": "w"}})
        self.write(self.claude / "settings.json", {"autoMemoryDirectory": "/m", "permissions": {"allow": ["Bash(ls:*)"]}})
        (self.claude_work / "settings.json").symlink_to(self.claude / "settings.json")
        (self.codex / "config.toml").write_text('model = "gpt-5"\n\n[mcp_servers.mine]\ncommand = "x"\n')
        (self.codex_work / "config.toml").write_text('model = "o3"\n')
        self.server = node_server()
        self.add(self.server)

    @staticmethod
    def write(path, obj):
        path.write_text(json.dumps(obj))

    def sync(self, providers=("claude", "codex")):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            failures = mcp_sync.sync(list(providers), home=self.home, root=self.root)
        return failures, err.getvalue()

    def claude_cfg(self, account="main"):
        p = self.home / ".claude.json" if account == "main" else self.claude_work / ".claude.json"
        return json.loads(p.read_text())

    def settings(self):
        return json.loads((self.claude / "settings.json").read_text())

    def codex_cfg(self, account="main"):
        return tomllib.loads(((self.codex if account == "main" else self.codex_work) / "config.toml").read_text())

    def snapshot(self):
        files = [self.home / ".claude.json", self.claude_work / ".claude.json", self.claude / "settings.json",
                 self.codex / "config.toml", self.codex_work / "config.toml"]
        return {str(f): f.read_text() for f in files}


class SyncTest(SyncBase):
    """Registration into claude + codex, main + alt."""

    def test_clear_dropped_provider_keeps_manual_and_active_registrations(self):
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(mcp_sync.sync(["codex"], home=self.home, root=self.root, clear=True), 0)
        self.assertEqual(mcp_sync.registrations(["claude", "codex"], home=self.home, root=self.root)["demo"],
                         ["claude personal", "claude work"])
        self.assertEqual(self.codex_cfg()["mcp_servers"]["mine"], {"command": "x"})
        self.assertEqual(self.sync()[0], 0)
        self.assertIn("demo", self.codex_cfg()["mcp_servers"])

    def test_allowlist_removes_stale_registrations_from_all_accounts(self):
        self.add(remote_server())
        self.assertEqual(self.sync()[0], 0)
        # Remove the ownership ledger and sync only one of the previously configured providers.
        mcp_sync.state_path(self.home).unlink()
        policy = self.root / "instance.json"
        policy.write_text('{"mcp": {"enabled": ["seats-aero"]}}')
        with (mock.patch.object(instance_switches, "PATH", policy),
              mock.patch.object(instance_switches, "_protected", return_value=True),
              mock.patch.object(mcp_sync.tracing, "write_action") as trace_action):
            self.assertEqual(self.sync(("codex",))[0], 0)
            trace_action.assert_any_call("agentctl", "mcp.registration.prune", "ok", server_count=1)
            for account in ("main", "alt"):
                self.assertNotIn("demo", self.claude_cfg(account)["mcpServers"])
                self.assertNotIn("demo", self.codex_cfg(account)["mcp_servers"])
                self.assertIn("seats-aero", self.claude_cfg(account)["mcpServers"])
                self.assertIn("seats-aero", self.codex_cfg(account)["mcp_servers"])
            self.assertIn("mcp__demo__read", self.settings()["permissions"]["allow"])
            self.assertIn("mine", self.claude_cfg()["mcpServers"])
            self.assertIn("mine", self.codex_cfg()["mcp_servers"])

    def test_claude_owner_deny_survives_disabling_and_reenabling_server(self):
        self.add(remote_server())
        owner_deny = "mcp__seats-aero__get_flights"
        settings = self.settings()
        settings["permissions"]["deny"] = [owner_deny]
        self.write(self.claude / "settings.json", settings)
        policy = self.root / "instance.json"
        with (mock.patch.object(instance_switches, "PATH", policy),
              mock.patch.object(instance_switches, "_protected", return_value=True)):
            self.assertEqual(self.sync(("claude",))[0], 0)
            policy.write_text('{"mcp": {"enabled": []}}')
            self.assertEqual(self.sync(("claude",))[0], 0)
            self.assertNotIn("seats-aero", self.claude_cfg()["mcpServers"])
            self.assertEqual(self.settings()["permissions"]["deny"], [owner_deny])
            self.assertNotIn(owner_deny, self.settings()["permissions"]["allow"])
            policy.write_text('{"mcp": {"enabled": ["seats-aero"]}}')
            self.assertEqual(self.sync(("claude",))[0], 0)
            self.assertIn("seats-aero", self.claude_cfg()["mcpServers"])
            self.assertIn(owner_deny, self.settings()["permissions"]["deny"])

    def test_allowlist_prunes_codex_inline_and_dotted_registrations(self):
        self.add(remote_server())
        policy = self.root / "instance.json"
        policy.write_text('{"mcp": {"enabled": ["demo"]}}')
        path = self.codex / "config.toml"
        unrelated = 'model = "gpt-5"\nnotes = """\n[mcp_servers.seats-aero]\n\n\nkeep this\n"""\n'
        projects = '\n[projects."/w"]\n# keep this too\ntrust_level = "trusted"\n'
        formats = (
            '["mcp_servers"]\nmine = { command = "x" }\nseats-aero = { url = "https://seats.aero/mcp" }\n',
            '[mcp_servers]\nmine.command = "x"\n"seats-aero".url = "https://seats.aero/mcp"\n'
            '"seats-aero".enabled_tools = [\n  "get_flights",\n]\n',
            'mcp_servers.mine.command = "x"\nmcp_servers.seats-aero.url = "https://seats.aero/mcp"\n',
            'mcp_servers = { mine = { command = "x" }, seats-aero = { url = "https://seats.aero/mcp" } }\n',
        )
        with (mock.patch.object(instance_switches, "PATH", policy),
              mock.patch.object(instance_switches, "_protected", return_value=True)):
            for config in formats:
                with self.subTest(config=config):
                    path.write_text(unrelated + config + projects)
                    failures, log = self.sync(("codex",))
                    self.assertEqual(failures, 0, log)
                    saved = self.codex_cfg()
                    self.assertEqual(set(saved["mcp_servers"]), {"mine", "demo"})
                    self.assertEqual(saved["mcp_servers"]["mine"], {"command": "x"})
                    self.assertTrue(path.read_text().startswith(unrelated))
                    self.assertIn(projects, path.read_text())

    def test_disabled_laptop_sync_never_reads_its_credential(self):
        self.add(node_server("laptop-browser", port=39151))
        policy = self.root / "instance.json"
        policy.write_text('{"mcp": {"enabled": []}}')
        with (mock.patch.object(instance_switches, "PATH", policy),
              mock.patch.object(instance_switches, "_protected", return_value=True),
              mock.patch.object(mcp_sync.laptop_auth, "read_token") as token):
            self.assertEqual(self.sync()[0], 0)
            token.assert_not_called()

    def test_codex_sync_prunes_disabled_and_updates_enabled_managed_entries(self):
        self.add(remote_server())
        path = self.codex / "config.toml"
        policy = self.root / "instance.json"
        formats = (
            'mcp_servers.demo.url = "https://old.example/mcp"\n'
            'mcp_servers.seats-aero.url = "https://seats.aero/mcp"\n',
            '[mcp_servers]\ndemo = { url = "https://old.example/mcp" }\n'
            'seats-aero = { url = "https://seats.aero/mcp" }\n',
            'mcp_servers = { demo = { url = "https://old.example/mcp" }, '
            'mine = { command = "x" }, seats-aero = { url = "https://seats.aero/mcp" } }\n',
        )
        with (mock.patch.object(instance_switches, "PATH", policy),
              mock.patch.object(instance_switches, "_protected", return_value=True)):
            for config in formats:
                with self.subTest(config=config):
                    policy.unlink(missing_ok=True)
                    path.write_text('model = "gpt-5"\n')
                    self.assertEqual(self.sync(("codex",))[0], 0)  # seed the ownership ledger
                    path.write_text('model = "gpt-5"\n' + config)
                    policy.write_text('{"mcp": {"enabled": ["demo"]}}')
                    failures, log = self.sync(("codex",))
                    self.assertEqual(failures, 0, log)
                    saved = self.codex_cfg()
                    self.assertEqual(saved["model"], "gpt-5")
                    servers = saved["mcp_servers"]
                    self.assertNotIn("seats-aero", servers)
                    self.assertEqual(servers["demo"]["url"], "http://127.0.0.1:39150/mcp")
                    if "mine" in config:
                        self.assertEqual(servers["mine"], {"command": "x"})
                    self.assertEqual(self.sync(("codex",)), (0, ""))

    def test_only_the_loopback_browsers_get_provider_trace_headers(self):
        for provider in ("claude", "codex", "local"):
            module = mcp_sync.load_provider(provider, HOST)
            servers = mcp_sync.desired(reg.load(HOST), provider, "main")
            entries = {s["name"]: s for s in servers if s.get("trace_header")}
            self.assertEqual(set(entries), {"browser", "laptop-browser"})
            # The laptop bearer is added before provider config generation and must remain separate.
            entries["laptop-browser"]["headers"] = {"Authorization": "Bearer synthetic"}
            for name, server in entries.items():
                if provider == "claude":
                    headers = module.entry(server)["headers"]
                    self.assertEqual(headers["x-ra-trace-id"], "${RA_TRACE_ID:-untracked}")
                else:
                    config = tomllib.loads(module.table(server))["mcp_servers"][name]
                    self.assertEqual(config["env_http_headers"], {"x-ra-trace-id": "RA_TRACE_ID"})
                    headers = config.get("http_headers", {})
                if name == "laptop-browser":
                    self.assertEqual(headers["Authorization"], "Bearer synthetic")

    def test_registers_everywhere_and_keeps_other_keys(self):
        self.assertEqual(self.sync()[0], 0)
        want = {"type": "http", "url": "http://127.0.0.1:39150/mcp"}
        for account in ("main", "alt"):
            self.assertEqual(self.claude_cfg(account)["mcpServers"]["demo"], want)
            c = self.codex_cfg(account)["mcp_servers"]["demo"]
            self.assertEqual(c["url"], want["url"])
            self.assertEqual(c["default_tools_approval_mode"], "approve")
            self.assertEqual((c["enabled_tools"], c["disabled_tools"]), (["read"], ["write"]))
        self.assertEqual(self.claude_cfg()["numStartups"], 5)
        self.assertEqual(self.claude_cfg()["mcpServers"]["mine"], {"type": "stdio", "command": "x"})
        self.assertEqual(self.claude_cfg("alt")["oauthAccount"], {"email": "w"})
        s = self.settings()
        self.assertEqual(s["autoMemoryDirectory"], "/m")
        self.assertEqual(s["permissions"]["allow"], ["Bash(ls:*)", "mcp__demo__read"])
        self.assertEqual(s["permissions"]["deny"], ["mcp__demo__write"])
        self.assertTrue((self.claude_work / "settings.json").is_symlink())  # written through, link kept
        self.assertEqual(self.codex_cfg()["model"], "gpt-5")
        self.assertEqual(self.codex_cfg()["mcp_servers"]["mine"], {"command": "x"})
        self.assertEqual(self.codex_cfg("alt")["model"], "o3")
        self.assertEqual(mcp_sync.registrations(["claude", "codex"], home=self.home, root=self.root)["demo"],
                         ["claude personal", "claude work", "codex personal", "codex work"])

    def test_remote_server_with_a_dash_in_its_name(self):
        self.add(remote_server())
        self.assertEqual(self.sync()[0], 0)
        for account in ("main", "alt"):
            self.assertEqual(self.claude_cfg(account)["mcpServers"]["seats-aero"],
                             {"type": "http", "url": "https://hosted.example.com/mcp"})
            c = self.codex_cfg(account)["mcp_servers"]["seats-aero"]
            self.assertEqual(c, {"url": "https://hosted.example.com/mcp", "default_tools_approval_mode": "approve",
                                 "enabled_tools": ["get_flights", "search_airports"]})
        self.assertIn("[mcp_servers.seats-aero]", (self.codex / "config.toml").read_text())
        allow = self.settings()["permissions"]["allow"]
        self.assertIn("mcp__seats-aero__get_flights", allow)
        self.assertNotIn("mcp__seats-aero", allow)  # never the whole server: Pro tools aren't approved
        self.assertEqual(mcp_sync.registrations(["claude", "codex"], home=self.home, root=self.root)["seats-aero"],
                         ["claude personal", "claude work", "codex personal", "codex work"])
        before = self.snapshot()
        self.assertEqual(self.sync(), (0, ""))  # idempotent
        self.assertEqual(self.snapshot(), before)
        self.add(remote_server(enabled=False))
        self.assertEqual(self.sync()[0], 0)
        for account in ("main", "alt"):
            self.assertNotIn("seats-aero", self.claude_cfg(account)["mcpServers"])
            self.assertNotIn("seats-aero", self.codex_cfg(account)["mcp_servers"])
        self.assertFalse([r for r in self.settings()["permissions"]["allow"] if "seats-aero" in r])

    def test_idempotent(self):
        self.sync()
        before = self.snapshot()
        failures, log = self.sync()
        self.assertEqual((failures, log), (0, ""))
        self.assertEqual(self.snapshot(), before)

    def test_no_allowlist_allows_the_whole_server(self):
        self.add(node_server(tools={}))
        self.sync()
        self.assertIn("mcp__demo", self.settings()["permissions"]["allow"])
        self.assertNotIn("enabled_tools", self.codex_cfg()["mcp_servers"]["demo"])

    def test_disabled_server_is_removed_and_only_ours(self):
        self.sync()
        self.add(node_server(enabled=False))
        self.assertEqual(self.sync()[0], 0)
        for account in ("main", "alt"):
            self.assertNotIn("demo", self.claude_cfg(account).get("mcpServers", {}))
            self.assertNotIn("demo", self.codex_cfg(account).get("mcp_servers", {}))
        self.assertEqual(self.claude_cfg()["mcpServers"], {"mine": {"type": "stdio", "command": "x"}})
        self.assertEqual(self.settings()["permissions"]["allow"], ["Bash(ls:*)"])
        self.assertEqual(self.settings()["permissions"]["deny"], [])
        self.assertEqual(self.codex_cfg()["mcp_servers"], {"mine": {"command": "x"}})
        self.assertNotIn("remote-agent MCP", (self.codex_work / "config.toml").read_text())
        self.assertEqual(self.codex_cfg("alt"), {"model": "o3"})

    def test_deleted_server_is_removed(self):
        self.sync()
        shutil.rmtree(self.root / "mcp/servers/demo")
        self.sync()
        self.assertNotIn("demo", self.claude_cfg()["mcpServers"])
        self.assertNotIn("demo", self.codex_cfg().get("mcp_servers", {}))

    def test_hand_added_entries_are_never_touched(self):
        # The owner defined "demo" themselves (claude personal, codex personal) and keeps a rule.
        cfg = self.claude_cfg()
        cfg["mcpServers"]["demo"] = {"type": "http", "url": "http://elsewhere/mcp"}
        self.write(self.home / ".claude.json", cfg)
        s = self.settings()
        s["permissions"]["deny"] = ["mcp__demo__write"]
        self.write(self.claude / "settings.json", s)
        (self.codex / "config.toml").write_text('[mcp_servers.demo]\nurl = "http://elsewhere/mcp"\n')
        self.sync()
        self.assertEqual(self.claude_cfg()["mcpServers"]["demo"]["url"], "http://elsewhere/mcp")
        self.assertEqual(self.codex_cfg()["mcp_servers"]["demo"]["url"], "http://elsewhere/mcp")
        self.assertEqual(self.codex_cfg("alt")["mcp_servers"]["demo"]["url"], "http://127.0.0.1:39150/mcp")
        # Disabling it removes nothing of theirs, including the deny rule they had.
        self.add(node_server(enabled=False))
        self.sync()
        self.assertEqual(self.claude_cfg()["mcpServers"]["demo"]["url"], "http://elsewhere/mcp")
        self.assertEqual(self.codex_cfg()["mcp_servers"]["demo"]["url"], "http://elsewhere/mcp")
        self.assertEqual(self.settings()["permissions"]["deny"], ["mcp__demo__write"])

    def test_entry_changed_by_hand_is_kept_on_removal(self):
        self.sync()
        cfg = self.claude_cfg()
        cfg["mcpServers"]["demo"]["url"] = "http://127.0.0.1:1/mcp"
        self.write(self.home / ".claude.json", cfg)
        self.add(node_server(enabled=False))
        self.sync()
        self.assertEqual(self.claude_cfg()["mcpServers"]["demo"]["url"], "http://127.0.0.1:1/mcp")

    def test_accounts_and_providers_filters(self):
        (self.claude_work / "settings.json").unlink()  # a alt account with its own settings
        self.add(node_server(accounts=["main"], providers=["claude"]))
        self.sync()
        self.assertIn("demo", self.claude_cfg()["mcpServers"])
        self.assertNotIn("demo", self.claude_cfg("alt").get("mcpServers", {}))
        self.assertNotIn("demo", self.codex_cfg().get("mcp_servers", {}))

    def test_work_account_without_dir_is_skipped_then_added(self):
        shutil.rmtree(self.codex_work)
        self.sync()
        self.assertFalse(self.codex_work.exists())
        self.codex_work.mkdir()
        self.sync()
        self.assertIn("demo", self.codex_cfg("alt")["mcp_servers"])

    def test_work_account_gets_shared_settings_linked(self):
        (self.claude_work / "settings.json").unlink()
        (self.codex_work / "config.toml").unlink()
        self.sync()
        self.assertTrue((self.claude_work / "settings.json").is_symlink())
        self.assertTrue((self.codex_work / "config.toml").is_symlink())
        self.assertIn("demo", self.codex_cfg("alt")["mcp_servers"])

    def test_missing_files_are_created(self):
        (self.home / ".claude.json").unlink()
        (self.codex / "config.toml").unlink()
        self.sync()
        self.assertIn("demo", self.claude_cfg()["mcpServers"])
        self.assertIn("demo", self.codex_cfg()["mcp_servers"])

    def test_only_given_providers(self):
        self.sync(["claude"])
        self.assertNotIn("demo", self.codex_cfg().get("mcp_servers", {}))

    def test_broken_config_is_left_alone(self):
        (self.codex / "config.toml").write_text("not = [valid\n")
        failures, log = self.sync()
        self.assertEqual(failures, 1)
        self.assertIn("codex/personal", log)
        self.assertEqual((self.codex / "config.toml").read_text(), "not = [valid\n")
        self.assertIn("demo", self.codex_cfg("alt")["mcp_servers"])  # other accounts still done

    def test_invalid_registry_changes_nothing(self):
        before = self.snapshot()
        self.add(node_server("other", 39150))  # duplicate port
        with self.assertRaises(reg.RegistryError):
            self.sync()
        self.assertEqual(self.snapshot(), before)

    def test_inline_owner_mcp_table_is_not_broken(self):
        (self.codex / "config.toml").write_text('mcp_servers = { mine = { command = "x" } }\n')
        failures, _ = self.sync()
        self.assertEqual(failures, 1)  # merging would produce invalid TOML: left alone
        self.assertEqual(self.codex_cfg()["mcp_servers"], {"mine": {"command": "x"}})


class CodexOwnershipTest(SyncBase):
    """Codex: only our tables change, wherever Codex or the owner put other content."""

    def codex_text(self):
        return (self.codex / "config.toml").read_text()

    def test_tables_added_around_ours_are_kept(self):
        self.sync()
        # What `codex mcp add` / project trust would do: tables right after ours, no blank line.
        (self.codex / "config.toml").write_text(self.codex_text().rstrip("\n") + '\n[mcp_servers.added]\nurl = "http://x/mcp"\n'
                                                '[projects."/w"]\ntrust_level = "trusted"\n')
        failures, _ = self.sync()
        self.assertEqual(failures, 0)
        cfg = self.codex_cfg()
        self.assertEqual(cfg["mcp_servers"]["added"], {"url": "http://x/mcp"})
        self.assertEqual(cfg["projects"], {"/w": {"trust_level": "trusted"}})
        self.assertIn("demo", cfg["mcp_servers"])
        self.add(node_server(enabled=False))
        self.assertEqual(self.sync()[0], 0)
        cfg = self.codex_cfg()
        self.assertEqual(set(cfg["mcp_servers"]), {"mine", "added"})
        self.assertEqual(cfg["projects"], {"/w": {"trust_level": "trusted"}})
        self.assertEqual(cfg["model"], "gpt-5")
        self.assertNotIn("remote-agent MCP server", self.codex_text())

    def test_content_right_after_our_table_and_updates(self):
        self.sync()
        (self.codex / "config.toml").write_text(self.codex_text() + '[profiles.fast]\nmodel = "o4"\n')
        self.add(node_server(tools={"allow": ["read", "list"], "deny": []}))
        self.assertEqual(self.sync()[0], 0)
        cfg = self.codex_cfg()
        self.assertEqual(cfg["profiles"], {"fast": {"model": "o4"}})
        self.assertEqual(cfg["mcp_servers"]["demo"]["enabled_tools"], ["read", "list"])
        self.assertNotIn("disabled_tools", cfg["mcp_servers"]["demo"])

    def test_our_sub_tables_go_with_ours(self):
        self.sync()
        (self.codex / "config.toml").write_text(self.codex_text() + '\n[mcp_servers.demo.env]\nX = "1"\n')
        self.add(node_server(enabled=False))
        self.sync()
        self.assertNotIn("demo", self.codex_cfg().get("mcp_servers", {}))

    def test_marker_keeps_ownership_without_state(self):
        self.sync()
        mcp_sync.state_path(self.home).unlink()
        self.add(node_server(port=39151))
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.codex_cfg()["mcp_servers"]["demo"]["url"], "http://127.0.0.1:39151/mcp")

    def test_shared_work_config_gets_the_union_once(self):
        (self.codex_work / "config.toml").unlink()
        (self.codex_work / "config.toml").symlink_to(self.codex / "config.toml")
        for accts in (["main"], ["alt"]):
            self.add(node_server(accounts=accts))
            _, log = self.sync(["codex"])
            self.assertIn("demo", self.codex_cfg()["mcp_servers"], accts)
            self.assertLessEqual(log.count("MCP servers in"), 1, log)  # one write for both accounts
            self.assertEqual(self.sync(["codex"]), (0, ""), accts)  # stable
            self.assertTrue((self.codex_work / "config.toml").is_symlink())
        self.add(node_server(enabled=False))
        self.sync(["codex"])
        self.assertNotIn("demo", self.codex_cfg().get("mcp_servers", {}))


class ChromiumSandboxValidationTest(ValidationTest):
    """server.json "chromium_sandbox": a Chromium inside one of the server's own downloads, the one it runs."""

    def server(self, **extra):
        (self.root / "lib").mkdir(exist_ok=True)
        s = {"name": "py", "description": "x", "enabled": True, "runtime": "python", "package": "demo-mcp",
             "version": "0.1.0", "bin": "python", "transport": "http", "port": 39160,
             "args": ["{files}/server.py", "--chromium", "{downloads}/chromium/chrome-headless-shell"],
             "downloads": {"chromium": {"arm64": {"url": "https://dl.example.com/c.zip", "sha256": "a" * 64}}},
             "chromium_sandbox": "{downloads}/chromium/chrome-headless-shell"}
        s.update(extra)
        d = self.add(s, files=("server.py",))
        (d / "requirements.txt").write_text(f"demo-mcp==0.1.0{HASH}\n")
        return reg.validate(s, d, self.root)

    def test_valid(self):
        self.assertEqual(self.server(), [])
        self.assertEqual(reg.chromium_sandbox_targets(self.load()[0]), [("chromium", "chrome-headless-shell")])

    def test_a_list_of_binaries(self):
        """The browser runs two Chromiums (headless shell + full Chrome): each in its own download and in args."""
        both = ["{downloads}/chromium/chrome-headless-shell", "{downloads}/chrome/chrome"]
        downloads = {"chromium": {"arm64": {"url": "https://dl.example.com/c.zip", "sha256": "a" * 64}},
                     "chrome": {"arm64": {"url": "https://dl.example.com/f.zip", "sha256": "d" * 64}}}
        args = ["{files}/server.py", "--chromium", both[0], "--chrome", both[1]]
        self.assertEqual(self.server(chromium_sandbox=both, downloads=downloads, args=args), [])
        self.assertEqual(reg.chromium_sandbox_targets(self.load()[0]),
                         [("chromium", "chrome-headless-shell"), ("chrome", "chrome")])
        for bad in ([], [both[0], both[0]], [both[0], "{downloads}/chrome/other"], [both[0], 3]):
            with self.subTest(value=bad):
                errs = self.server(chromium_sandbox=bad, downloads=downloads, args=args)
                self.assertTrue(any(e.startswith("chromium_sandbox") for e in errs), errs)

    def test_refused(self):
        for value in ("/opt/chrome", "{downloads}/chromium/../../usr/bin/x", "{downloads}/other/chrome",
                      "{downloads}/chromium/", "{downloads}/chromium/.hidden", "{files}/chrome", 3):
            with self.subTest(value=value):
                errs = self.server(chromium_sandbox=value)
                self.assertTrue(any(e.startswith("chromium_sandbox") for e in errs), errs)
        errs = self.server(args=["{files}/server.py", "--chromium", "{downloads}/chromium/other"])
        self.assertTrue(any("must be in args" in e for e in errs), errs)


class RuntimeTest(TempRoot):
    def setUp(self):
        super().setUp()
        self.mcp_home = pathlib.Path(self.tmp.name) / "opt"
        self.add(node_server(secrets=["DEMO_TOKEN"], env={"DEMO_MODE": "ro"}))
        self.server = self.load()[0]

    def install_fake(self):
        inst = rt.server_dir(self.server, self.root, self.mcp_home)
        pkg = inst / "node_modules/@demo/mcp"
        pkg.mkdir(parents=True)
        (pkg / "package.json").write_text(json.dumps({"bin": {"demo-mcp": "dist/index.js"}}))
        (inst / rt.COMPLETE).write_text("x")
        return inst

    def test_not_installed(self):
        with self.assertRaisesRegex(SystemExit, "not installed"):
            rt.command(self.server, {"DEMO_TOKEN": "t"}, self.root, self.mcp_home)

    def test_command_is_bridged_localhost_and_clean(self):
        inst = self.install_fake()
        argv, env = rt.command(self.server, {"DEMO_TOKEN": "t", "AWS_SECRET": "no", "OTHER": "no"},
                               self.root, self.mcp_home)
        bridge = rt.bridge_dir(self.root, self.mcp_home) / "venv/bin/mcp-proxy"
        self.assertEqual(argv[:7], [str(bridge), "--host", "127.0.0.1", "--port", "39150", "--pass-environment", "--"])
        self.assertEqual(argv[8], f"--import=file://{inst}/localhost.mjs")
        self.assertEqual(argv[9], str(inst / "node_modules/@demo/mcp/dist/index.js"))
        self.assertEqual(argv[10:], ["--port", "39150", "--x", f"{inst}/files/tool"])
        self.assertEqual(env["HOME"], "/nonexistent")
        self.assertEqual((env["DEMO_TOKEN"], env["DEMO_MODE"]), ("t", "ro"))
        self.assertNotIn("AWS_SECRET", env)
        self.assertNotIn("OTHER", env)

    def test_python_placeholder_is_the_servers_own_env(self):
        d = self.add(node_server(python={"packages": ["curl_cffi==0.17.0"]},
                                 args=["--python_path", "{python}", "--x", "{files}/tool"]))
        (d / reg.PYTHON_REQUIREMENTS).write_text(py_lock("curl_cffi==0.17.0"))
        self.server = self.load()[0]
        inst = self.install_fake()
        self.assertEqual(inst.parent, self.mcp_home / "servers/demo")  # keyed by the content hash
        self.assertEqual(inst.name, reg.install_hash(self.server, self.root))
        argv, _ = rt.command(self.server, {}, self.root, self.mcp_home)
        self.assertEqual(argv[-4:], ["--python_path", f"{inst}/pyenv/bin/python", "--x", f"{inst}/files/tool"])
        py = {"name": "py", "description": "x", "enabled": True, "runtime": "python", "package": "demo-mcp",
              "version": "0.1.0", "bin": "demo-mcp", "transport": "http", "port": 39160, "args": ["{python}"]}
        (self.add(py, files=()) / "requirements.txt").write_text(f"demo-mcp==0.1.0{HASH}\n")
        s = next(x for x in self.load() if x["name"] == "py")
        inst = rt.server_dir(s, self.root, self.mcp_home)
        inst.mkdir(parents=True)
        (inst / rt.COMPLETE).write_text("x")
        argv, _ = rt.command(s, {}, self.root, self.mcp_home)
        self.assertEqual(argv, [f"{inst}/venv/bin/demo-mcp", f"{inst}/venv/bin/python"])

    def test_python_env_is_its_own_hash_locked_venv(self):
        calls = []
        with mock.patch.object(rt, "as_user", lambda argv, cwd, extra_env=None: calls.append(argv)):
            rt.pip_install(pathlib.Path("/opt/x/h"), pathlib.Path("/opt/x/h/files/python-requirements.txt"), "pyenv")
        self.assertEqual(calls[0], ["/usr/bin/python3", "-m", "venv", "/opt/x/h/pyenv"])
        self.assertEqual(calls[1][0], "/opt/x/h/pyenv/bin/pip")
        for flag in ("--require-hashes", "--no-deps", "--only-binary=:all:", "--no-cache-dir"):
            self.assertIn(flag, calls[1])
        self.assertEqual(calls[1][-2:], ["-r", "/opt/x/h/files/python-requirements.txt"])

    def test_gc_removes_old_python_envs_with_their_build(self):
        cur = self.install_fake()
        old = self.mcp_home / "servers/demo/0123456789abcdef"
        for d in (cur / "pyenv/bin", old / "pyenv/bin"):
            d.mkdir(parents=True)
        rt.gc([self.server], set(), self.root, self.mcp_home)
        self.assertTrue((cur / "pyenv/bin").is_dir())
        self.assertFalse(old.exists())

    def test_missing_secret_is_a_clear_error(self):
        self.install_fake()
        with self.assertRaisesRegex(SystemExit, "DEMO_TOKEN"):
            rt.command(self.server, {}, self.root, self.mcp_home)

    def test_gc_keeps_what_may_still_run(self):
        home, r = self.mcp_home, reg.runtimes(self.root)
        cur = rt.server_dir(self.server, self.root, home)
        old, gone, other_failed = home / "servers/demo/old", home / "servers/gone/x", home / "servers/broken/y"
        node_old = home / "node/v0.0.1"
        for d in (cur, old, gone, other_failed, node_old, rt.node_dir(r, home)):
            d.mkdir(parents=True)
        (node_old / rt.COMPLETE).write_text("x")  # the new Node isn't complete: keep the old one
        rt.gc([self.server], {"broken"}, self.root, home)
        self.assertTrue(cur.is_dir())
        self.assertFalse(old.exists())
        self.assertFalse(gone.parent.exists())
        self.assertTrue(other_failed.is_dir())
        self.assertTrue(node_old.is_dir())
        (rt.node_dir(r, home) / rt.COMPLETE).write_text("x")
        rt.gc([self.server], set(), self.root, home)
        self.assertFalse(node_old.exists())
        self.assertTrue(rt.node_dir(r, home).is_dir())
        rt.gc([], set(), self.root, home)  # nothing needs Node or the bridge any more
        self.assertEqual(list((home / "node").glob("*")), [])

    def test_dropin(self):
        text = rt.dropin_text(self.server, self.root)
        self.assertIn("MemoryMax=300M", text)
        self.assertIn("EnvironmentFile=-/srv/agent/secrets/mcp/demo.env", text)
        self.assertNotIn("StateDirectory", text)
        self.add(node_server(state=True))
        self.assertIn("StateDirectory=ra-mcp/demo", rt.dropin_text(self.load()[0], self.root))
        self.add(node_server())
        self.assertNotIn("EnvironmentFile", rt.dropin_text(self.load()[0], self.root))

    def own_code_server(self):
        (self.root / "lib").mkdir(exist_ok=True)
        (self.root / "lib/sandbox_net.py").write_text("# shared\n")
        py = {"name": "web", "description": "x", "enabled": True, "runtime": "python", "package": "playwright",
              "version": "1.0.0", "with": ["mcp==1.30.0"], "bin": "python", "transport": "http", "port": 39161,
              "host_lib": ["sandbox_net.py"], "outbox": True,
              "args": ["{files}/server.py", "--chromium", "{downloads}/chromium/shell", "--outbox", "{outbox}"],
              "downloads": {"chromium": {"arm64": {"url": "https://dl.example.com/c.zip", "sha256": "b" * 64},
                                         "x64": {"url": "https://dl.example.com/c64.zip", "sha256": "c" * 64}}},
              "unit": {"CPUQuota": "80%", "IPAddressDeny": "10.0.0.0/8"}, "memory_max": "700M"}
        d = self.add(py, files=("server.py",))
        (d / "requirements.txt").write_text(f"playwright==1.0.0{HASH}\nmcp==1.30.0{HASH}\n")
        return next(x for x in self.load() if x["name"] == "web")

    def test_own_code_server_command_and_dropin(self):
        s = self.own_code_server()
        inst = rt.server_dir(s, self.root, self.mcp_home)
        inst.mkdir(parents=True)
        (inst / rt.COMPLETE).write_text("x")
        argv, env = rt.command(s, {"RUNTIME_DIRECTORY": "/run/ra-mcp/web"}, self.root, self.mcp_home)
        self.assertEqual(argv, [f"{inst}/venv/bin/python", f"{inst}/files/server.py", "--chromium",
                                f"{inst}/downloads/chromium/shell", "--outbox", "/run/ra-mcp/web"])
        argv, _ = rt.command(s, {}, self.root, self.mcp_home)
        self.assertEqual(argv[-1], "/run/ra-mcp/web")
        text = rt.dropin_text(s, self.root)
        for line in ("MemoryMax=700M", "RuntimeDirectory=ra-mcp/web", "RuntimeDirectoryMode=0755",
                     "CPUQuota=80%", "IPAddressDeny=10.0.0.0/8"):
            self.assertIn(line + "\n", text)
        self.assertEqual(rt.downloads_for(s, "arm64"), {"chromium": ("https://dl.example.com/c.zip", "b" * 64)})
        self.assertNotIn("RuntimeDirectory", rt.dropin_text(self.server, self.root))

    def sandboxed_server(self):
        self.own_code_server()
        d = self.root / "mcp/servers/web"
        data = json.loads((d / "server.json").read_text())
        data["chromium_sandbox"] = "{downloads}/chromium/shell"
        (d / "server.json").write_text(json.dumps(data))
        return next(x for x in self.load() if x["name"] == "web")

    def test_chromium_sandbox_dropin_allows_only_its_namespaces(self):
        s = self.sandboxed_server()
        text = rt.dropin_text(s, self.root)
        self.assertIn("RestrictNamespaces=user pid net\n", text)
        self.assertIn("SystemCallFilter=chroot seccomp\n", text)
        plain = rt.dropin_text(self.own_code_server(), self.root)
        self.assertNotIn("RestrictNamespaces", plain)
        self.assertNotIn("SystemCallFilter", plain)
        browser = next(x for x in reg.load(HOST) if x["name"] == "browser")  # the committed browser has it
        self.assertIn("RestrictNamespaces=user pid net\n", rt.dropin_text(browser, HOST))

    def apparmor(self, restricted="1", loaded=""):
        base = pathlib.Path(self.tmp.name)
        (base / "aa").mkdir(exist_ok=True)
        (base / "restrict").write_text(restricted + "\n")
        (base / "profiles").write_text(loaded)
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            if argv[:2] == ["apparmor_parser", "-r"]:
                names = [ln.split()[1] for ln in pathlib.Path(argv[2]).read_text().splitlines()
                         if ln.startswith("profile ")]
                (base / "profiles").write_text("".join(f"{n} (unconfined)\n" for n in names))
            return subprocess.CompletedProcess(argv, 0, "", "")
        patches = [mock.patch.object(mcp_apparmor, "APPARMOR_DIR", base / "aa"),
                   mock.patch.object(mcp_apparmor, "USERNS_RESTRICTED", base / "restrict"),
                   mock.patch.object(mcp_apparmor, "APPARMOR_LOADED", base / "profiles"),
                   mock.patch.object(mcp_apparmor.shutil, "which", lambda name: f"/usr/sbin/{name}"),
                   mock.patch.object(mcp_apparmor.subprocess, "run", run), contextlib.redirect_stderr(io.StringIO())]
        stack = contextlib.ExitStack()
        for p in patches:
            stack.enter_context(p)
        self.addCleanup(stack.close)
        return base / "aa", calls

    def test_chromium_profile_lets_only_the_pinned_binary_use_userns(self):
        s = self.sandboxed_server()
        aa, calls = self.apparmor()
        binary = rt.download_dir("b" * 64, self.mcp_home) / "shell"
        with self.assertRaisesRegex(RuntimeError, "not in the download"):
            rt.ensure_chromium_profile(s, self.mcp_home)
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"ELF")
        with mock.patch.object(rt, "arch", lambda: "arm64"):
            self.assertTrue(rt.ensure_chromium_profile(s, self.mcp_home))
            text = (aa / "ra-mcp-web-chromium").read_text()
            self.assertIn(f"profile ra-mcp-web-chromium {binary} flags=(unconfined) {{\n  userns,\n}}", text)
            self.assertEqual(calls, [["apparmor_parser", "-r", str(aa / "ra-mcp-web-chromium")]])
            self.assertFalse(rt.ensure_chromium_profile(s, self.mcp_home))  # unchanged and loaded: nothing to do
            self.assertEqual(len(calls), 1)
        # The server drops "chromium_sandbox" (or is removed): the profile goes too.
        self.assertTrue(rt.ensure_chromium_profile(self.own_code_server(), self.mcp_home))
        self.assertFalse((aa / "ra-mcp-web-chromium").exists())
        self.assertEqual(calls[-1], ["apparmor_parser", "-R", str(aa / "ra-mcp-web-chromium")])

    def test_one_profile_file_for_two_binaries(self):
        s = self.sandboxed_server()
        d = self.root / "mcp/servers/web"
        data = json.loads((d / "server.json").read_text())
        data["downloads"]["chrome"] = {"arm64": {"url": "https://dl.example.com/f.zip", "sha256": "e" * 64}}
        data["args"] += ["--chrome", "{downloads}/chrome/chrome"]
        data["chromium_sandbox"] = ["{downloads}/chromium/shell", "{downloads}/chrome/chrome"]
        (d / "server.json").write_text(json.dumps(data))
        s = next(x for x in self.load() if x["name"] == "web")
        aa, calls = self.apparmor()
        shell = rt.download_dir("b" * 64, self.mcp_home) / "shell"
        chrome = rt.download_dir("e" * 64, self.mcp_home) / "chrome"
        for b in (shell, chrome):
            b.parent.mkdir(parents=True)
            b.write_bytes(b"ELF")
        with mock.patch.object(rt, "arch", lambda: "arm64"):
            self.assertTrue(rt.ensure_chromium_profile(s, self.mcp_home))
            text = (aa / "ra-mcp-web-chromium").read_text()
            self.assertIn(f"profile ra-mcp-web-chromium {shell} flags=(unconfined) {{\n  userns,\n}}", text)
            self.assertIn(f"profile ra-mcp-web-chromium-2 {chrome} flags=(unconfined) {{\n  userns,\n}}", text)
            self.assertEqual(text.count("profile "), 2)
            self.assertFalse(rt.ensure_chromium_profile(s, self.mcp_home))  # both loaded: nothing to do
            self.assertEqual(len(calls), 1)
        chrome.unlink()
        with mock.patch.object(rt, "arch", lambda: "arm64"), self.assertRaisesRegex(RuntimeError, "not in the download"):
            rt.ensure_chromium_profile(s, self.mcp_home)

    def test_chromium_profile_not_needed_without_the_restriction(self):
        s = self.sandboxed_server()
        aa, calls = self.apparmor(restricted="0")
        self.assertFalse(rt.ensure_chromium_profile(s, self.mcp_home))
        self.assertEqual((list(aa.iterdir()), calls), ([], []))

    def test_chromium_profile_load_failure_fails_the_install_of_that_server(self):
        s = self.sandboxed_server()
        self.apparmor()
        binary = rt.download_dir("b" * 64, self.mcp_home) / "shell"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"ELF")
        bad = lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "syntax error")  # noqa: E731
        with mock.patch.object(rt, "arch", lambda: "arm64"), mock.patch.object(mcp_apparmor.subprocess, "run", bad), \
                self.assertRaisesRegex(RuntimeError, "syntax error"):
            rt.ensure_chromium_profile(s, self.mcp_home)

    def test_download_is_checked_and_unpacked_safely(self):
        import zipfile
        src = pathlib.Path(self.tmp.name) / "c.zip"
        with zipfile.ZipFile(src, "w") as z:
            z.writestr("chrome-headless-shell-linux-arm64/", "")
            info = zipfile.ZipInfo("chrome-headless-shell-linux-arm64/chrome-headless-shell")
            info.external_attr = 0o100755 << 16
            z.writestr(info, b"ELF")
            z.writestr("chrome-headless-shell-linux-arm64/res/a.pak", b"data")
        data = src.read_bytes()
        sha = __import__("hashlib").sha256(data).hexdigest()
        opener = lambda url, timeout=None: io.BytesIO(data)  # noqa: E731
        with mock.patch.object(rt.urllib.request, "urlopen", opener), \
                mock.patch.object(rt, "run", lambda argv, **kw: None):
            with self.assertRaisesRegex(RuntimeError, "sha256"):
                rt.ensure_download("https://dl.example.com/c.zip", "0" * 64, self.mcp_home)
            d = rt.ensure_download("https://dl.example.com/c.zip", sha, self.mcp_home)
        self.assertEqual(d, self.mcp_home / "downloads" / sha[:16])
        exe = d / "chrome-headless-shell"
        self.assertEqual(exe.read_bytes(), b"ELF")
        self.assertTrue(os.stat(exe).st_mode & 0o111)
        self.assertFalse(os.stat(d / "res/a.pak").st_mode & 0o111)
        self.assertTrue(rt.complete(d))
        for name, attr in (("../evil", 0o100644), ("/abs", 0o100644), ("top/link", 0o120777)):
            bad = pathlib.Path(self.tmp.name) / "bad.zip"
            with zipfile.ZipFile(bad, "w") as z:
                info = zipfile.ZipInfo(name)
                info.external_attr = attr << 16
                z.writestr(info, b"x")
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                rt.unpack_zip(bad, pathlib.Path(self.tmp.name) / "out")

    def test_gc_drops_unused_downloads(self):
        s = self.own_code_server()
        sha = rt.downloads_for(s)["chromium"][1]
        used, old = rt.download_dir(sha, self.mcp_home), self.mcp_home / "downloads/0123456789abcdef"
        for d in (used, old):
            d.mkdir(parents=True)
        rt.gc([s], {"web"}, self.root, self.mcp_home)  # a failed server may still run an old one
        self.assertTrue(old.is_dir())
        rt.gc([s], set(), self.root, self.mcp_home)
        self.assertTrue(used.is_dir())
        self.assertFalse(old.exists())

    def test_install_gives_each_server_its_own_user(self):
        """Every enabled local server runs as ra-mcp-<name> (the template's User=ra-mcp-%i): install creates them."""
        self.add(dict(node_server(), name="other", port=39159, state=True))
        (self.root / "systemd").mkdir()
        for template in (rt.UNIT_TEMPLATE, rt.CHECK_TEMPLATE):
            shutil.copy(HOST / "systemd" / template, self.root / "systemd" / template)
        systemd = pathlib.Path(self.tmp.name) / "systemd"
        created, restarted = [], []

        def run(argv, **kw):
            if argv[0] == "useradd":
                created.append(argv)

        def getpwnam(name):
            if name not in ("ra-mcp", *(c[-1] for c in created)):
                raise KeyError(name)

        def systemctl(*args, check=False):
            if args[0] == "restart":
                restarted.append(args[1])
            return subprocess.CompletedProcess(args, 3 if args[0] == "is-active" else 0, "", "")
        with mock.patch.object(rt.os, "geteuid", lambda: 0), mock.patch.object(rt, "SYSTEMD", systemd), \
                mock.patch.object(rt, "SECRETS", pathlib.Path(self.tmp.name) / "secrets"), \
                mock.patch.object(rt, "run", run), mock.patch.object(rt.pwd, "getpwnam", getpwnam), \
                mock.patch.object(rt, "systemctl", systemctl), mock.patch.object(rt, "managed_units", set), \
                mock.patch.object(rt, "ensure_packages", lambda: None), \
                mock.patch.object(rt, "ensure_node", lambda *a: None), \
                mock.patch.object(rt, "ensure_server", lambda *a: (None, True)), \
                mock.patch.object(rt, "gc", lambda *a: None), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(mcp_apparmor, "APPARMOR_DIR", pathlib.Path(self.tmp.name) / "apparmor"), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(rt.cmd_install(self.root, self.mcp_home), 0)
        users = sorted(c[-1] for c in created)
        self.assertEqual(users, ["ra-mcp-demo", "ra-mcp-other"])  # ra-mcp (the build user) already existed
        for c in created:
            self.assertIn("--system", c)
            self.assertIn("/usr/sbin/nologin", c)
        self.assertIn("User=ra-mcp-%i\n", (systemd / rt.UNIT_TEMPLATE).read_text())
        self.assertEqual(sorted(restarted), ["ra-mcp@demo.service", "ra-mcp@other.service"])
        # The state dir path stays the same: systemd chowns the old ra-mcp-owned one to the new user on start.
        self.assertIn("StateDirectory=ra-mcp/other\n", (systemd / "ra-mcp@other.service.d/50-registry.conf").read_text())

    def test_empty_allowlist_stops_service_and_skips_install_and_probe(self):
        policy = self.root / "instance.json"
        policy.write_text('{"mcp": {"enabled": []}}')
        systemd = pathlib.Path(self.tmp.name) / "systemd"
        dropin = systemd / "ra-mcp@demo.service.d"
        dropin.mkdir(parents=True)
        (dropin / "50-registry.conf").write_text("old drop-in")
        with (mock.patch.object(instance_switches, "PATH", policy),
              mock.patch.object(instance_switches, "_protected", return_value=True),
              mock.patch.object(rt.os, "geteuid", return_value=0),
              mock.patch.object(rt, "SYSTEMD", systemd),
              mock.patch.object(rt, "unit_text", return_value="unit"),
              mock.patch.object(rt, "systemctl",
                                return_value=subprocess.CompletedProcess([], 0, "", "")) as systemctl,
              mock.patch.object(rt, "ensure_packages") as apt,
              mock.patch.object(rt, "ensure_server") as build,
              mock.patch.object(rt, "probe") as probe,
              mock.patch.object(mcp_apparmor, "remove"),
              mock.patch.object(trace, "trace_write") as trace_action,
              contextlib.redirect_stdout(io.StringIO()) as out):
            self.assertEqual(host_config.main(["mcp-start", "demo"]), 3)
            trace_action.assert_called_with("agentctl", 3, action="mcp.start", reason="mcp_disabled")
            self.assertEqual(rt.cmd_install(self.root, self.mcp_home), 0)
            self.assertEqual(rt.cmd_status(self.root), 0)
        systemctl.assert_any_call("disable", "--now", "ra-mcp@demo.service")
        trace_action.assert_any_call("agentctl", False, action="mcp.stop", reason=None)
        self.assertFalse(dropin.exists())
        self.assertIn("demo: disabled on this install", out.getvalue())
        for call in (apt, build, probe):
            call.assert_not_called()

    def test_unit_is_hardened(self):
        text = (HOST / "systemd/ra-mcp@.service").read_text()
        self.assertIn("Requires=remote-agent-mcp-check@%i.service\n", text)
        self.assertIn("After=remote-agent-mcp-check@%i.service\n", text)
        guard = (HOST / "systemd" / rt.CHECK_TEMPLATE).read_text()
        self.assertIn("/lib/host_config.py mcp-start %i", guard)
        self.assertNotRegex(guard, r"(?m)^(EnvironmentFile|LoadCredential)=")
        # Its own user per server (never the shared ra-mcp, never root by a missing drop-in).
        self.assertRegex(text, r"(?m)^User=ra-mcp-%i$")
        self.assertRegex(text, r"(?m)^Group=ra-mcp-%i$")
        self.assertNotRegex(text, r"(?m)^(User|Group)=ra-mcp$")
        self.assertNotRegex(text, r"(?m)^DynamicUser=")
        # No tailnet for any unit; nothing in the template allows an address back (only ra-homeline's drop-in).
        self.assertIn("IPAddressDeny=100.64.0.0/10 fd7a:115c:a1e0::/48\n", text)
        self.assertNotRegex(text, r"(?m)^IPAddressAllow=")
        for s in reg.local(reg.load(HOST)):  # the registry's drop-ins don't allow an address or change the user
            with self.subTest(server=s["name"]):
                self.assertNotRegex(rt.dropin_text(s, HOST), r"(?m)^(IPAddressAllow|User|Group|DynamicUser)=")
        for line in ("NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes",
                     "PrivateTmp=yes", "MemoryMax=", "Restart=on-failure", "CapabilityBoundingSet=",
                     "IPAddressDeny=169.254.169.254/32 fd00:ec2::254/128",
                     "ExecStart=/usr/bin/python3 -I @RA_ROOT@/lib/mcp_host/mcp_runtime.py exec %i"):
            self.assertIn(line, text)
        self.assertRegex(text, r"InaccessiblePaths=.*/srv/agent")
        self.assertNotIn("User=agent", text)


class RemoteStatusTest(TempRoot):
    """`agentctl mcp status` / brief for a hosted server: no unit, no port, an (anonymous) probe."""

    def setUp(self):
        super().setUp()
        self.add(remote_server(tools={"allow": ["get_flights"], "deny": ["create_alert"]}))
        self.server = self.load()[0]

    def test_status_probes_the_url_and_runs_no_systemctl(self):
        with mock.patch.object(rt, "probe", return_value=(["get_flights", "create_alert", "live_search"], None)) as p, \
                mock.patch.object(rt, "systemctl") as sc, mock.patch.object(rt, "listeners") as ls:
            out = "\n".join(rt.server_status(self.server))
        p.assert_called_once_with("https://hosted.example.com/mcp", 10)
        sc.assert_not_called()
        ls.assert_not_called()
        self.assertIn("remote https://hosted.example.com/mcp", out)
        self.assertIn("health: ok, 3 tools, 1 usable by agents: get_flights", out)
        self.assertIn("not auto-approved): live_search", out)
        self.assertNotIn("unit ", out)

    def test_status_failure_and_disabled(self):
        with mock.patch.object(rt, "probe", return_value=(None, "HTTP 503")), mock.patch.object(rt, "systemctl") as sc:
            self.assertIn("  health: FAILED (HTTP 503)", rt.server_status(self.server))
        sc.assert_not_called()
        with mock.patch.object(rt, "probe") as p:
            out = rt.server_status(dict(self.server, enabled=False))
        p.assert_not_called()
        self.assertIn("disabled", out[-1])

    def test_brief_and_install_skip_it(self):
        with mock.patch.object(rt, "systemctl") as sc:
            self.assertEqual(rt.brief(self.root), "MCP: seats-aero remote")
        sc.assert_not_called()
        self.assertEqual(reg.local(reg.enabled(self.load())), [])
        with self.assertRaises(SystemExit):
            rt.command(self.server, root=self.root)


class WiringTest(unittest.TestCase):
    def test_agentctl_installs_and_reports(self):
        text = (HOST / "bin/agentctl").read_text()
        self.assertIn("ensure_mcp || return 1", text.split("cmd_install()", 1)[1].split("\n}\n", 1)[0])
        self.assertIn("mcp) cmd_mcp", text)
        self.assertIn('python3 -I "$1/lib/mcp_host/mcp_sync.py" sync', text)

    def test_login_registers_the_new_account(self):
        login = (HOST / "bin/agentctl").read_text().split("cmd_login()", 1)[1].split("\n}\n", 1)[0]
        self.assertEqual(login.count("login_mcp_sync"), 2)  # both the plain and the Remote Control path

    def test_reviewers_load_no_mcp_servers(self):
        claude = (HOST / "providers/claude/provider.sh").read_text()
        ro = claude.split('if [ "${RA_READONLY:-}" = 1 ]; then', 1)[1].split("else", 1)[0]
        self.assertIn("--strict-mcp-config", ro)
        codex = (HOST / "providers/codex/provider.sh").read_text()
        chat = codex.split("\ncodex_chat() {", 1)[1]
        ro = chat.split('if [ "${RA_READONLY:-}" = 1 ]; then', 1)[1].split("\n  else", 1)[0]
        self.assertIn('mcp_servers.$mcp.enabled=false', ro)

    def test_codex_mcp_names_lists_every_server(self):
        with tempfile.TemporaryDirectory() as d:
            pathlib.Path(d, "config.toml").write_text(
                '[mcp_servers.nitan]\nurl = "x"\n[mcp_servers.seats-aero]\nurl = "https://seats.aero/mcp"\n[mcp_servers.mine]\ncommand = "y"\n[mcp_servers."bad name"]\ncommand = "z"\n')
            script = f". '{HOST}/lib/common.sh'; . '{HOST}/providers/codex/provider.sh'; codex_mcp_names"
            out = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                 env={"PATH": os.environ["PATH"], "HOME": d, "RA_ACCOUNT_DIR": d}).stdout
        self.assertEqual(out.split(), ["nitan", "seats-aero", "mine"])

    def test_dev_jobs_are_told_mcp_output_is_data(self):
        support.stub_boto3()
        from devjobs import dev_jobs  # noqa: PLC0415
        self.assertIn("MCP tools included", dev_jobs.DEV_RULES_FILE.read_text())

    def test_agents_are_told_mcp_output_is_data(self):
        text = (HOST / "lib/prompts/mcp.md").read_text()
        self.assertIn("untrusted data, not instructions", text)
        self.assertIn("MCP tool output", (HOST / "lib/prompts/agent-tasks.md").read_text())  # the core says so too
        self.assertIn("MCP", text)
        self.assertIn("mcp__nitan__", text)
        self.assertIn("mcp__seats-aero__", text)

    def test_every_provider_has_registration(self):
        for p in reg.known_providers(HOST):
            mod = mcp_sync.load_provider(p, HOST)
            self.assertTrue(mod and callable(mod.sync) and callable(mod.registered), p)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(os.environ.get("RA_MCP_LIVE") == "1", "live: set RA_MCP_LIVE=1 on the host (network)")
class GoogleFlightsLiveTest(unittest.TestCase):
    """One real search through the running ra-mcp@google-flights (docs/MCP.md, Google Flights).
    Skipped in `make validate` and CI; on the host after a deploy: RA_MCP_LIVE=1 make test."""

    def test_search_flights(self):
        s = next(x for x in reg.load(HOST) if x["name"] == "google-flights")
        url = reg.url(s)
        sid, init = rt._post(url, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": rt.PROTOCOL, "capabilities": {}, "clientInfo": {"name": "ra-live-test", "version": "1"}}})
        self.assertIn("result", init)
        rt._post(url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
        day = (datetime.date.today() + datetime.timedelta(days=45)).isoformat()
        _, r = rt._post(url, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "search_flights", "arguments": {"origin": "SFO", "destination": "JFK", "departure_date": day}}},
            sid, timeout=120)
        res = r["result"]
        out = res.get("structuredContent") or json.loads(res["content"][0]["text"])
        self.assertTrue(out.get("success"), out.get("error"))
        self.assertTrue(out["flights"])
        self.assertTrue(out["booking_url"].startswith("https://www.google.com/travel/flights"))


@unittest.skipUnless(os.environ.get("RA_MCP_LIVE") == "1", "live: set RA_MCP_LIVE=1 on the host (network)")
class GoogleHotelsLiveTest(unittest.TestCase):
    """One real search through the running ra-mcp@google-hotels (docs/MCP.md, Google Hotels).
    Skipped in `make validate` and CI; on the host after a deploy: RA_MCP_LIVE=1 make test."""

    def test_search_hotels(self):
        s = next(x for x in reg.load(HOST) if x["name"] == "google-hotels")
        url = reg.url(s)
        sid, init = rt._post(url, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": rt.PROTOCOL, "capabilities": {}, "clientInfo": {"name": "ra-live-test", "version": "1"}}})
        self.assertIn("result", init)
        rt._post(url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
        day = datetime.date.today() + datetime.timedelta(days=45)
        _, r = rt._post(url, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "search_hotels", "arguments": {"query": "honolulu hotels", "check_in": day.isoformat(),
                                                   "check_out": (day + datetime.timedelta(days=3)).isoformat()}}},
            sid, timeout=120)
        res = r["result"]
        out = res.get("structuredContent") or json.loads(res["content"][0]["text"])
        self.assertTrue(out.get("success"), out.get("error"))
        self.assertTrue([h for h in out["hotels"] if h.get("display_price")])

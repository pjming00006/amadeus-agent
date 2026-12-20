"""The model gateway (host/lib/gateway, docs/architecture/model-gateway.md):

- aliases (host/gateway/models.json) and the config generated from settings: LiteLLM's config holds no secrets,
  an alias without its base URL or key stays listed with a clear reason, egress/direct addresses follow the aliases
- the files install writes and their permissions: keys root-only 0600 in a 0700 dir, the client file 0640,
  no provider key anywhere but the secrets dir
- make gateway-secret's host side: a sealed key is opened, checked and stored; activity + trace events
- the LiteLLM hooks: client key and routes, alias refusals, metadata-only model_call events
- brief() for agentctl status and /host; the lock file and the units
"""

import asyncio
import datetime
import fcntl
import io
import json
import os
import pathlib
import stat
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import support  # noqa: F401  (host/lib on sys.path, RA_TRACES and the activity dir in temp dirs)
from chat import gateway_budget_notice
from gateway import egress, gateway_budget, gateway_hooks, model_gateway as mg
from ra_common import Refused, activity, sealed, user_settings
from ra_common.approval import Lock
from tracing import tracing

ROOT = support.ROOT
SETTINGS_ON = {"model_gateway": "on", "local_model_base_url": "http://10.0.1.23:8000/v1"}
ALL_KEYS = {"openai_api_key", "vllm_api_key", "deepseek_api_key"}


def mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


class Aliases(unittest.TestCase):
    def test_repo_models(self):
        models = mg.load_models(ROOT / "host")
        self.assertEqual(sorted(models), ["deepseek-flash", "deepseek-pro", "local-qwen", "luna"])
        self.assertEqual(models["luna"]["model"], "gpt-6-luna")
        self.assertEqual(models["local-qwen"]["backend"], "vllm")
        self.assertEqual(mg.secret_names(models), ["deepseek_api_key", "openai_api_key", "vllm_api_key"])

    def test_deepseek_aliases(self):
        # Both on DeepSeek's own API (LiteLLM's deepseek/ prefix; its default api_base is on api.deepseek.com,
        # the backend's egress host), with one key.
        models = mg.load_models(ROOT / "host")
        flash, pro = models["deepseek-flash"], models["deepseek-pro"]
        self.assertEqual((flash["backend"], flash["model"], flash["key"]), ("deepseek", "deepseek-flash", "deepseek_api_key"))
        self.assertEqual((pro["backend"], pro["model"], pro["key"]), ("deepseek", "deepseek-v4-pro", "deepseek_api_key"))
        self.assertEqual((flash["cost_per_mtok"], pro["cost_per_mtok"]), ([0.30, 1.20], [1.32, 3.96]))
        self.assertEqual((flash["context_window"], pro["context_window"]), (262144, 262144))
        r = mg.resolve(models, {}, {"deepseek_api_key"})
        self.assertEqual((r["deepseek-flash"]["error"], r["deepseek-pro"]["error"]), (None, None))
        self.assertEqual((r["deepseek-flash"]["daily_budget_usd"], r["deepseek-pro"]["daily_budget_usd"]),
                         (mg.DEFAULT_DAILY_USD, mg.DEFAULT_DAILY_USD))
        self.assertEqual(mg.egress_hosts(r), ["api.deepseek.com"])
        by = {m["model_name"]: m["litellm_params"] for m in mg.litellm_config(r)["model_list"]}
        thinking = {"thinking": {"type": "enabled"}}  # LiteLLM then puts back reasoning_content on earlier turns
        self.assertEqual(by["deepseek-flash"], {"model": "deepseek/deepseek-flash",
                                                "api_key": "os.environ/DEEPSEEK_API_KEY", **thinking})
        self.assertEqual(by["deepseek-pro"], {"model": "deepseek/deepseek-v4-pro",
                                              "api_key": "os.environ/DEEPSEEK_API_KEY", **thinking})
        self.assertNotIn("api_base", by["deepseek-flash"])  # LiteLLM's default, on api.deepseek.com
        unset = mg.litellm_config(mg.resolve(models, {}, set()))["model_list"]
        self.assertNotIn("thinking", next(m for m in unset if m["model_name"] == "deepseek-pro")["litellm_params"])
        doc = mg.client_doc(r, "k")
        self.assertEqual(doc["text_only"], ["deepseek-pro"])  # flash reads images, pro doesn't
        self.assertEqual(doc["context_windows"]["deepseek-flash"], 262144)
        self.assertNotIn("deepseek-flash", doc["self_hosted"])
        missing = mg.resolve(models, {}, set())
        self.assertIn("make gateway-secret NAME=deepseek_api_key", missing["deepseek-flash"]["error"])

    def test_broken_models_refused(self):
        bad = [
            {"aliases": {}},
            {"aliases": {"x": {"backend": "nope", "model": "m", "key": "k_key"}}},
            {"aliases": {"x": {"backend": "openai", "model": "m", "key": "master_key"}}},  # generated names
            {"aliases": {"x": {"backend": "vllm", "model": "m", "key": "k_key"}}},  # self-hosted needs its URL
            {"aliases": {"x": {"backend": "openai", "model": "m", "key": "k_key", "base_url_setting": "u_url"}}},
            {"aliases": {"x": {"backend": "openai", "model": "m", "key": "k_key", "cost_per_mtok": [1]}}},
            {"aliases": {"Bad Alias": {"backend": "openai", "model": "m", "key": "k_key"}}},
            {"aliases": {"x": {"backend": "openai", "model": "m", "key": "k_key", "vision": "no"}}},
        ]
        for raw in bad:
            with tempfile.TemporaryDirectory() as d, self.subTest(raw=raw):
                (pathlib.Path(d) / "gateway").mkdir()
                (pathlib.Path(d) / "gateway/models.json").write_text(json.dumps(raw))
                with self.assertRaises(mg.GatewayError):
                    mg.load_models(pathlib.Path(d))

    def test_invalid_pricing_fields(self):
        bad_rates = (None, True, "0.006", -1, float("nan"), float("inf"), 10**400)
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            path = root / mg.MODELS
            path.parent.mkdir()
            for field, values in (
                ("cost_per_mtok", [[rate, 1] for rate in bad_rates]),
                ("cost_per_mtok_cache_hit", bad_rates),
                ("discount_schedule", (None, True, [], "unknown")),
            ):
                for value in values:
                    with self.subTest(field=field, value=value):
                        spec = {"backend": "deepseek", "model": "m", "key": "k_key", field: value}
                        path.write_text(json.dumps({"aliases": {"x": spec}}))
                        with self.assertRaisesRegex(mg.GatewayError, field):
                            mg.load_models(root)

    def test_enabled(self):
        self.assertFalse(mg.enabled({}))
        self.assertFalse(mg.enabled({"model_gateway": "off"}))
        self.assertTrue(mg.enabled({"model_gateway": "on"}))


class Config(unittest.TestCase):
    def setUp(self):
        self.models = mg.load_models(ROOT / "host")

    def test_unset_base_url_is_a_clear_error_not_a_missing_alias(self):
        r = mg.resolve(self.models, {}, ALL_KEYS)
        self.assertIn("local_model_base_url isn't set", r["local-qwen"]["error"])
        self.assertIsNone(r["luna"]["error"])
        cfg = mg.litellm_config(r)
        entry = next(m for m in cfg["model_list"] if m["model_name"] == "local-qwen")
        self.assertEqual(entry["litellm_params"]["api_base"], mg.UNSET_BASE)
        self.assertEqual(mg.hooks_config(r)["aliases"]["local-qwen"]["error"], r["local-qwen"]["error"])
        self.assertEqual(mg.direct_ips(r), [])

    def test_missing_key_names_the_make_target(self):
        r = mg.resolve(self.models, SETTINGS_ON, set())
        self.assertIn("make gateway-secret NAME=openai_api_key", r["luna"]["error"])
        self.assertIn("NAME=vllm_api_key", r["local-qwen"]["error"])
        self.assertEqual(mg.egress_hosts(r), [])

    def test_gpu_address_does_not_wait_for_the_key(self):
        # Deploy before make gpu-key: the alias isn't usable yet, but the drop-in already lets the box through,
        # so the key alone (no second deploy) makes it work.
        r = mg.resolve(self.models, SETTINGS_ON, {"openai_api_key"})
        self.assertIn("vllm_api_key", r["local-qwen"]["error"])
        self.assertIsNone(r["local-qwen"]["api_base"])
        self.assertEqual(mg.direct_ips(r), ["10.0.1.23"])

    def test_ready(self):
        r = mg.resolve(self.models, dict(SETTINGS_ON, local_model_name="qwen-test"), ALL_KEYS)
        self.assertEqual({a: v["error"] for a, v in r.items()},
                         {"local-qwen": None, "luna": None, "deepseek-flash": None, "deepseek-pro": None})
        cfg = mg.litellm_config(r)
        by = {m["model_name"]: m["litellm_params"] for m in cfg["model_list"]}
        self.assertEqual(by["local-qwen"], {"model": "hosted_vllm/qwen-test", "api_key": "os.environ/VLLM_API_KEY",
                                            "api_base": "http://10.0.1.23:8000/v1"})
        self.assertEqual(by["luna"], {"model": "openai/gpt-6-luna", "api_key": "os.environ/OPENAI_API_KEY"})
        self.assertEqual(mg.egress_hosts(r), ["api.deepseek.com", "api.openai.com"])
        self.assertEqual(mg.direct_ips(r), ["10.0.1.23"])
        dropin = mg.dropin_text(pathlib.Path("/opt/ra-gateway/abc"), mg.direct_ips(r), ROOT / "host")
        self.assertIn("IPAddressAllow=10.0.1.23/32", dropin)
        self.assertIn("NO_PROXY=127.0.0.1,localhost,10.0.1.23", dropin)
        self.assertIn("--host 127.0.0.1 --port 39200", dropin)

    def test_config_settings(self):
        cfg = mg.litellm_config(mg.resolve(self.models, SETTINGS_ON, ALL_KEYS))
        ls, gs = cfg["litellm_settings"], cfg["general_settings"]
        self.assertTrue(ls["global_disable_no_log_param"])
        self.assertTrue(ls["turn_off_message_logging"])
        self.assertTrue(ls["redact_messages_in_exceptions"])
        self.assertEqual(ls["callbacks"], ["gateway_hooks.logger"])
        self.assertEqual(gs["custom_auth"], "gateway_hooks.auth")
        self.assertTrue(gs["disable_spend_logs"])
        self.assertEqual(gs["master_key"], "os.environ/LITELLM_MASTER_KEY")
        self.assertTrue(cfg["router_settings"]["disable_cooldowns"])

    def test_hosted_budget_defaults_and_overrides(self):
        for override, limit in (("0.75", 0.75), ("0", 0), ("nan", 2), ("-1", 2), ("inf", 2)):
            settings = dict(SETTINGS_ON, model_gateway_daily_usd_luna=override, **{"model_gateway_daily_usd_local-qwen": "1"})
            aliases = mg.hooks_config(mg.resolve(self.models, settings, ALL_KEYS))["aliases"]
            self.assertEqual(aliases["luna"]["daily_budget_usd"], limit)
            self.assertIsNone(aliases["local-qwen"]["daily_budget_usd"])
        unpriced = {"luna": dict(self.models["luna"], cost_per_mtok=[0, 0])}
        self.assertEqual(mg.resolve(unpriced, SETTINGS_ON, ALL_KEYS)["luna"]["error"],
                         "hosted token rates aren't configured")

    def test_bad_base_urls(self):
        for url in ("http://3.3.3.3:8000/v1", "http://gpu.internal:8000/v1", "http://u:p@10.0.0.5/v1",
                    "http://127.0.0.1:8000/v1", "http://169.254.169.254/v1", "ftp://10.0.0.5/v1",
                    "http://10.0.0.5/v1?x=1"):
            with self.subTest(url=url):
                r = mg.resolve(self.models, {"local_model_base_url": url}, ALL_KEYS)
                self.assertIn("local_model_base_url", r["local-qwen"]["error"])
                self.assertIsNone(r["local-qwen"]["ip"])

    def test_env_file(self):
        text = mg.env_file({"master_key": "m" * 20, "client_key": "c" * 20, "openai_api_key": "sk-proj-abc_DEF-123"})
        self.assertIn("LITELLM_MASTER_KEY=" + "m" * 20, text)
        self.assertIn("RA_GATEWAY_CLIENT_KEY=" + "c" * 20, text)
        self.assertIn("OPENAI_API_KEY=sk-proj-abc_DEF-123", text)
        with self.assertRaises(mg.GatewayError):
            mg.env_file({"openai_api_key": "has space in it"})


class Files(unittest.TestCase):
    """write_runtime() as install calls it, in temp dirs (as a non-root user: no chown, same modes)."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)])
        for name, value in (("SECRETS", self.tmp / "secrets/model-gateway"), ("CONF_DIR", self.tmp / "etc/ra-gateway"),
                            ("CLIENT_FILE", self.tmp / "etc/remote-agent/model-gateway.json"),
                            ("SYSTEMD", self.tmp / "systemd"), ("TRACE_DIR", self.tmp / "models"),
                            ("HOME", self.tmp / "opt")):
            p = mock.patch.object(mg, name, value)
            p.start()
            self.addCleanup(p.stop)
        (self.tmp / "etc/remote-agent").mkdir(parents=True)
        (self.tmp / "secrets").mkdir(mode=0o700)
        mg.SYSTEMD.mkdir()

    def test_permissions_and_no_key_leaks(self):
        mg.SECRETS.mkdir(mode=0o700)
        mg.write_secret("openai_api_key", "sk-proj-SECRETVALUE123")
        resolved, changed = mg.write_runtime(SETTINGS_ON, ROOT / "host")
        self.assertTrue(changed)
        self.assertEqual(mode(mg.SECRETS), 0o700)
        for name in ("openai_api_key", "master_key", "client_key", "gateway.env"):
            self.assertEqual(mode(mg.SECRETS / name), 0o600, name)
        self.assertEqual(mode(mg.CONF_DIR), 0o750)
        for name in ("config.yaml", "aliases.json", "egress.json"):
            self.assertEqual(mode(mg.CONF_DIR / name), 0o640, name)
            self.assertNotIn("SECRETVALUE", (mg.CONF_DIR / name).read_text())
        self.assertEqual(mode(mg.CLIENT_FILE), 0o640)
        doc = json.loads(mg.CLIENT_FILE.read_text())
        self.assertNotIn("SECRETVALUE", mg.CLIENT_FILE.read_text())
        self.assertEqual(doc["base_url"], "http://127.0.0.1:39200/v1")
        self.assertEqual(doc["api_key"], (mg.SECRETS / "client_key").read_text().strip())
        self.assertNotEqual(doc["api_key"], (mg.SECRETS / "master_key").read_text().strip())
        self.assertIsNone(doc["aliases"]["luna"])
        self.assertIn("vllm_api_key", doc["aliases"]["local-qwen"])
        self.assertIn("OPENAI_API_KEY=sk-proj-SECRETVALUE123", (mg.SECRETS / "gateway.env").read_text())
        self.assertEqual(json.loads((mg.CONF_DIR / "egress.json").read_text()),
                         {"port": 39201, "hosts": ["api.openai.com"]})
        # Same inputs: nothing changes, the generated keys stay.
        key = doc["api_key"]
        _, changed = mg.write_runtime(SETTINGS_ON, ROOT / "host")
        self.assertFalse(changed)
        self.assertEqual(json.loads(mg.CLIENT_FILE.read_text())["api_key"], key)

    def test_new_key_rewrites_the_dropin(self):
        from mcp_host import mcp_runtime
        systemd, home = mg.SYSTEMD, self.tmp / "opt"
        build = home / mg.build_hash(ROOT / "host")
        (build).mkdir(parents=True)
        (build / mcp_runtime.COMPLETE).write_text("")
        (systemd / mg.UNIT).write_text("[Unit]\n")
        dropin = systemd / f"{mg.UNIT}.d" / "50-gateway.conf"
        mg.SECRETS.mkdir(mode=0o700)
        settings = dict(SETTINGS_ON, local_model_base_url="http://10.42.1.165:8000/v1")
        with mock.patch.object(mg, "SYSTEMD", systemd), \
                mock.patch.object(mg, "systemctl", return_value=subprocess.CompletedProcess([], 0)) as sc:
            mg.write_dropin(build, mg.resolve(mg.load_models(ROOT / "host"), {}, set()), ROOT / "host")
            self.assertNotIn("10.42.1.165", dropin.read_text())  # an install before the base URL was set
            mg.write_secret("vllm_api_key", "v" * 40)
            mg.refresh(settings, ROOT / "host", home)
            sc.assert_called_with("daemon-reload")
        self.assertIn("NO_PROXY=127.0.0.1,localhost,10.42.1.165", dropin.read_text())
        self.assertIn("IPAddressAllow=10.42.1.165/32", dropin.read_text())
        self.assertIsNone(json.loads(mg.CLIENT_FILE.read_text())["aliases"]["local-qwen"])

    def test_store_secret_roundtrip(self):
        peer_private, peer_public = sealed.keypair()
        _, host_public = mg.transfer_private(mg.SECRETS)
        self.assertEqual(mode(mg.SECRETS / mg.TRANSFER), 0o600)
        key = sealed.shared(peer_private, host_public, mg.SEAL_DOMAIN)
        blob = sealed.seal(key, mg.SEAL_DOMAIN, "openai_api_key", b"sk-proj-abc123456\n")
        self.assertEqual(mg.store_secret("openai_api_key", peer_public, blob, ROOT / "host", mg.SECRETS),
                         "openai_api_key")
        self.assertEqual((mg.SECRETS / "openai_api_key").read_text(), "sk-proj-abc123456\n")
        self.assertEqual(mode(mg.SECRETS / "openai_api_key"), 0o600)
        self.assertFalse((mg.SECRETS / mg.TRANSFER).exists())  # one transfer key per upload

    def test_secret_upload_activates_egress_before_gateway(self):
        for unit in (mg.EGRESS_UNIT, mg.UNIT):
            (mg.SYSTEMD / unit).touch()
        mg.write_runtime(SETTINGS_ON)
        config = mg.CONF_DIR / "egress.json"
        self.assertEqual(egress.load(config)[1], [])
        restart_code = 1

        def systemctl(action, unit):
            self.assertEqual(action, "restart")
            self.assertEqual(egress.load(config)[1], ["api.deepseek.com"])
            return subprocess.CompletedProcess([], restart_code)

        with mock.patch.object(mg, "need_root"), mock.patch.object(mg, "store_secret") as store, \
                mock.patch.object(mg.host_config, "settings", return_value=SETTINGS_ON), \
                mock.patch.object(mg, "systemctl", side_effect=systemctl) as sc, \
                mock.patch("sys.stdout", new_callable=io.StringIO), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            store.side_effect = lambda name, *_: mg.write_secret(name, "d" * 40)
            self.assertEqual(mg.cmd_secret("deepseek_api_key", "peer", "blob"), 1)
            self.assertEqual((mg.SECRETS / "deepseek_api_key").read_text(), "d" * 40 + "\n")
            self.assertIn("agentctl gateway secret: key stored but activation failed", stderr.getvalue())
            sc.assert_called_once_with("restart", mg.EGRESS_UNIT)

            sc.reset_mock()
            restart_code = 0
            self.assertEqual(mg.cmd_secret("deepseek_api_key", "peer", "blob"), 0)
            self.assertEqual(sc.call_args_list, [mock.call("restart", mg.EGRESS_UNIT),
                                                mock.call("restart", mg.UNIT)])

    def test_deploy_activates_a_changed_egress_allowlist(self):
        config = mg.CONF_DIR / "egress.json"
        loaded = []

        def systemctl(*args):
            if args == ("restart", mg.EGRESS_UNIT):
                loaded.append(egress.load(config)[1])
            return subprocess.CompletedProcess(args, 0)

        with mock.patch.object(mg, "need_root"), mock.patch.object(mg, "ensure_users"), \
                mock.patch.object(mg, "ensure_build", return_value=(self.tmp / "build", False)) as build, \
                mock.patch.object(mg, "gc"), mock.patch.object(mg, "systemctl", side_effect=systemctl), \
                mock.patch.object(mg.host_config, "settings", return_value=SETTINGS_ON), \
                mock.patch.object(mg, "log"), mock.patch.object(mg, "deploy_note"):
            self.assertEqual(mg.cmd_install(), 0)
            daily = mg.TRACE_DIR / "2026-12-06.jsonl"
            daily.write_text("{}\n")
            daily.chmod(0o644)
            mg.write_secret("deepseek_api_key", "d" * 40)
            build.side_effect = OSError("interrupted after writing runtime config")
            self.assertEqual(mg.cmd_install(), 1)
            self.assertEqual(egress.load(config)[1], ["api.deepseek.com"])
            self.assertEqual(loaded, [[]])  # the old proxy still runs with its original rules
            build.side_effect = None
            self.assertEqual(mg.cmd_install(), 0)
            self.assertEqual(mode(daily), 0o664)
            self.assertEqual(mg.cmd_install(), 0)
            (mg.SECRETS / "deepseek_api_key").unlink()
            self.assertEqual(mg.cmd_install(), 0)
        self.assertEqual(loaded, [[], ["api.deepseek.com"], []])

    def test_failed_upload_overlapping_deploy_leaves_activation_pending(self):
        config = mg.CONF_DIR / "egress.json"
        pending = mg.SECRETS / mg.INSTALL_PENDING
        deploy_restarted_egress = threading.Event()
        upload_waiting = threading.Event()
        finish_deploy = threading.Event()
        loaded = []
        fail_upload_restart = True
        enter_lock = Lock.__enter__

        def observe_lock(lock):
            if deploy_restarted_egress.is_set() and not finish_deploy.is_set():
                with lock.p.open("r+") as probe:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                upload_waiting.set()
            return enter_lock(lock)

        def systemctl(*args):
            if args == ("restart", mg.EGRESS_UNIT):
                hosts = egress.load(config)[1]
                if hosts and fail_upload_restart:
                    return subprocess.CompletedProcess(args, 1)
                loaded.append(hosts)
            if args == ("restart", mg.UNIT) and not deploy_restarted_egress.is_set():
                deploy_restarted_egress.set()
                self.assertTrue(finish_deploy.wait(5))
            return subprocess.CompletedProcess(args, 0)

        def store_secret(name, *_):
            self.assertFalse(pending.exists())  # deploy released the lock after marker cleanup
            mg.write_secret(name, "d" * 40)

        with mock.patch.object(mg, "need_root"), mock.patch.object(mg, "ensure_users"), \
                mock.patch.object(mg, "ensure_build", return_value=(self.tmp / "build", False)), \
                mock.patch.object(mg, "gc"), mock.patch.object(mg, "systemctl", side_effect=systemctl), \
                mock.patch.object(mg.host_config, "settings", return_value=SETTINGS_ON), \
                mock.patch.object(mg, "log"), mock.patch.object(mg, "deploy_note"), \
                mock.patch.object(mg, "store_secret", side_effect=store_secret), \
                mock.patch.object(Lock, "__enter__", observe_lock), mock.patch("builtins.print"), \
                ThreadPoolExecutor(max_workers=2) as pool:
            deploy = pool.submit(mg.cmd_install)
            try:
                self.assertTrue(deploy_restarted_egress.wait(5))
                upload = pool.submit(mg.cmd_secret, "deepseek_api_key", "peer", "blob")
                self.assertTrue(upload_waiting.wait(5))
            finally:
                finish_deploy.set()
            self.assertEqual(deploy.result(timeout=5), 0)
            self.assertEqual(upload.result(timeout=5), 1)
            self.assertTrue(pending.is_file())
            self.assertEqual(loaded, [[]])
            self.assertEqual(egress.load(config)[1], ["api.deepseek.com"])

            fail_upload_restart = False
            self.assertEqual(mg.cmd_install(), 0)
            self.assertFalse(pending.exists())
            self.assertEqual(loaded, [[], ["api.deepseek.com"]])

    def test_repair_only_changes_regular_daily_trace_files(self):
        mg.ensure_dir(mg.TRACE_DIR, 0o2775)
        daily = mg.TRACE_DIR / "2026-12-06.jsonl"
        other = self.tmp / "other"
        for path in (daily, other):
            path.write_text("{}\n")
            path.chmod(0o644)
        (mg.TRACE_DIR / "2026-12-05.jsonl").symlink_to(other)
        os.link(other, mg.TRACE_DIR / "2026-12-04.jsonl")

        tracing.repair_model_files(mg.TRACE_DIR)
        self.assertEqual(mode(daily), 0o664)
        self.assertEqual(daily.read_text(), "{}\n")
        self.assertEqual(mode(other), 0o644)

    def test_store_secret_refusals(self):
        peer_private, peer_public = sealed.keypair()
        _, host_public = mg.transfer_private(mg.SECRETS)
        key = sealed.shared(peer_private, host_public, mg.SEAL_DOMAIN)
        with self.assertRaises(mg.GatewayError):  # not a key the aliases use
            mg.store_secret("master_key", peer_public, sealed.seal(key, mg.SEAL_DOMAIN, "master_key", b"x" * 20),
                            ROOT / "host", mg.SECRETS)
        with self.assertRaises(Refused):  # sealed for another name
            mg.store_secret("openai_api_key", peer_public,
                            sealed.seal(key, mg.SEAL_DOMAIN, "vllm_api_key", b"x" * 20), ROOT / "host", mg.SECRETS)
        with self.assertRaises(mg.GatewayError):  # not key-shaped
            mg.store_secret("openai_api_key", peer_public,
                            sealed.seal(key, mg.SEAL_DOMAIN, "openai_api_key", b"two words"), ROOT / "host",
                            mg.SECRETS)
        self.assertFalse((mg.SECRETS / "openai_api_key").exists())

    def test_cmd_secret_records_activity_and_trace(self):
        peer_private, peer_public = sealed.keypair()
        _, host_public = mg.transfer_private(mg.SECRETS)
        key = sealed.shared(peer_private, host_public, mg.SEAL_DOMAIN)
        blob = sealed.seal(key, mg.SEAL_DOMAIN, "openai_api_key", b"sk-proj-abc123456")
        with mock.patch.object(mg, "need_root"), mock.patch.object(mg, "RA_ROOT", ROOT / "host"), \
                mock.patch.object(mg.host_config, "settings", return_value={}), \
                mock.patch("builtins.print"):
            self.assertEqual(mg.cmd_secret("openai_api_key", peer_public, blob), 0)
            self.assertEqual(mg.cmd_secret("openai_api_key", peer_public, "bm90IGEgYmxvYg=="), 3)
        events = [e for e in activity.read_local(activity.parse_since("1d")) if e["source"] == "gateway"]
        self.assertEqual([(e["action"], e["outcome"], e["actor"]) for e in events[-2:]],
                         [("secret", "done", "owner"), ("secret", "refused", "owner")])
        self.assertEqual(events[-2]["details"], {"name": "openai_api_key"})
        self.assertNotIn("sk-proj", json.dumps(events))
        actions = [json.loads(line) for f in pathlib.Path(support.TRACES, "actions").glob("*.jsonl")
                   for line in f.read_text().splitlines()]
        mine = [a for a in actions if a["tool"] == "model-gateway"]
        self.assertEqual([a["outcome"] for a in mine[-2:]], ["ok", "refused"])
        self.assertEqual(mine[-1]["meta"], {"name": "openai_api_key"})
        self.assertNotIn("sk-proj", json.dumps(mine))


class Hooks(unittest.TestCase):
    ALIASES = {"luna": {"backend": "openai", "cost_per_mtok": [0.1, 0.5], "error": None},
               "local-qwen": {"backend": "vllm", "cost_per_mtok": [0, 0], "error": "not configured"}}

    def test_key_and_routes(self):
        self.assertTrue(gateway_hooks.key_ok("Bearer abc123", "abc123"))
        self.assertTrue(gateway_hooks.key_ok("abc123", "abc123"))
        for k in ("Bearer abc124", "", None, "master"):
            self.assertFalse(gateway_hooks.key_ok(k, "abc123"))
        self.assertFalse(gateway_hooks.key_ok("anything", ""))  # no client key configured: nothing gets in
        for path in ("/v1/chat/completions", "/chat/completions", "/v1/responses", "/v1/models"):
            self.assertTrue(gateway_hooks.route_ok(path))
        for path in ("/key/generate", "/model/info", "/config/update", "/ui", "/spend/logs", "/v1/files", ""):
            self.assertFalse(gateway_hooks.route_ok(path))

    def test_alias_refusals(self):
        self.assertIsNone(gateway_hooks.alias_refusal("luna", self.ALIASES))
        self.assertEqual(gateway_hooks.alias_refusal("local-qwen", self.ALIASES)[:2], (503, "not_set_up"))
        self.assertIn("not configured", gateway_hooks.alias_refusal("local-qwen", self.ALIASES)[2])
        self.assertEqual(gateway_hooks.alias_refusal("gpt-4o", self.ALIASES)[:2], (400, "unknown_alias"))

    def test_success_event_is_metadata_only(self):
        slo = {"model_group": "luna", "custom_llm_provider": "openai", "call_type": "acompletion", "stream": True,
               "prompt_tokens": 1000, "completion_tokens": 200, "startTime": 100.0, "endTime": 101.5,
               "completionStartTime": 100.25, "status": "success", "messages": [{"content": "PROMPT-TEXT"}],
               "response": {"choices": [{"message": {"content": "COMPLETION-TEXT"}}]},
               "api_base": "https://api.openai.com/v1", "metadata": {"user_api_key_hash": "HASH"}}
        ev = gateway_hooks.call_event(slo, True, self.ALIASES, "t_0123456789abcdef")
        self.assertEqual(ev["alias"], "luna")
        self.assertEqual(ev["backend"], "openai")
        self.assertEqual(ev["start_epoch_s"], 100.0)
        self.assertEqual(ev["usage"], {"input_tokens": 1000, "output_tokens": 200, "cache_hit_tokens": None})
        self.assertEqual((ev["latency_ms"], ev["ttft_ms"]), (1500, 250))
        self.assertAlmostEqual(ev["cost_usd"], (1000 * 0.1 + 200 * 0.5) / 1e6)
        self.assertEqual((ev["outcome"], ev["status"], ev["trace_id"]), ("ok", 200, "t_0123456789abcdef"))
        text = json.dumps(ev)
        for leak in ("PROMPT-TEXT", "COMPLETION-TEXT", "api.openai.com", "HASH"):
            self.assertNotIn(leak, text)

    def test_cache_hit_tokens_from_litellms_usage_object(self):
        def hits(usage_object, tokens_in=1000):
            slo = {"model_group": "luna", "prompt_tokens": tokens_in, "completion_tokens": 10,
                   "metadata": {"usage_object": usage_object}}
            return gateway_hooks.call_event(slo, True, self.ALIASES)["usage"]["cache_hit_tokens"]
        # chat usage, and a Responses call's usage after LiteLLM maps it to chat usage (checked in 1.112.1)
        self.assertEqual(hits({"prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 900}}), 900)
        self.assertEqual(hits({"prompt_cache_hit_tokens": 640, "prompt_cache_miss_tokens": 360}), 640)
        self.assertEqual(hits({"input_tokens_details": {"cached_tokens": 12}}), 12)
        self.assertEqual(hits({"prompt_tokens_details": {"cached_tokens": 0}}), 0)
        self.assertEqual(hits({"prompt_tokens_details": {"cached_tokens": 1001}}), 1000)
        for unknown in ({}, None, {"prompt_tokens_details": None}, {"prompt_tokens_details": {"cached_tokens": -1}}):
            self.assertIsNone(hits(unknown), unknown)
        self.assertIsNone(hits({"prompt_cache_hit_tokens": 5}, tokens_in=None))
        self.assertIsNone(gateway_hooks.refusal_event("route")["usage"]["cache_hit_tokens"])

    def test_cached_input_pricing(self):
        models = mg.load_models(ROOT / "host")
        flash = models["deepseek-flash"]
        self.assertEqual(gateway_hooks.cost_usd(flash, 1_000_000, 1_000_000, 500_000), 1.353)
        for hits in (None, 0, -1):
            with self.subTest(hits=hits):
                self.assertEqual(gateway_hooks.cost_usd(flash, 1_000_000, 1_000_000, hits), 1.50)
        self.assertEqual(gateway_hooks.cost_usd(flash, 1_000_000, 0, 2_000_000), 0.006)
        self.assertEqual(gateway_hooks.cost_usd(models["luna"], 1_000_000, 1_000_000, 500_000), 0.60)
        self.assertEqual(gateway_hooks.cost_usd(models["local-qwen"], 1_000_000, 1_000_000, 500_000), 0)

    def test_deepseek_pro_pricing_at_utc_boundaries(self):
        pro = mg.load_models(ROOT / "host")["deepseek-pro"]
        # Aggregate usage from t_5f8b5303e69bbb7c, priced as if all calls fell in each window.
        for day, hour, minute, expected in (
            (7, 0, 59, 0.09685368), (7, 1, 0, 0.19370736),
            (7, 3, 59, 0.19370736), (7, 4, 0, 0.09685368),
            (7, 5, 59, 0.09685368), (7, 6, 0, 0.19370736),
            (7, 9, 59, 0.19370736), (7, 10, 0, 0.09685368),
            (5, 2, 0, 0.09685368), (5, 8, 0, 0.09685368),
        ):
            start = datetime.datetime(2026, 12, day, hour, minute, tzinfo=datetime.timezone.utc)
            with self.subTest(start=start):
                self.assertEqual(gateway_hooks.cost_usd(pro, 1_528_365, 14_597, 1_474_560, start.timestamp()),
                                 expected)

    def test_failure_event_reason_codes(self):
        def fail(**err):
            slo = {"model_group": "luna", "prompt_tokens": 0, "completion_tokens": 0, "error_information": err}
            return gateway_hooks.call_event(slo, False, self.ALIASES, "not-a-trace-id")
        ev = fail(error_code="401", error_class="AuthenticationError", llm_provider="openai",
                  error_message="Incorrect API key provided: sk-...", normalized_error="401_AUTHENTICATION_FAILED")
        self.assertEqual((ev["outcome"], ev["reason"], ev["status"], ev["trace_id"]),
                         ("error", "backend_auth", 401, None))
        self.assertEqual(ev["upstream_status"], 401)
        self.assertNotIn("Incorrect", json.dumps(ev))
        self.assertEqual(fail(error_code="500", llm_provider="openai",
                              normalized_error="500_PROVIDER_CONNECTION_ERROR")["reason"], "unreachable")
        self.assertEqual(fail(error_code="", error_class="ValueError", llm_provider="")["reason"], "rejected")
        self.assertEqual(fail(error_code="429", llm_provider="openai")["reason"], "rate_limit")

    def test_payment_required_uses_the_upstream_status_without_error_text(self):
        mapped = SimpleNamespace(litellm_provider_origin_status=402, response=SimpleNamespace(status_code=500))
        for code, exception in (("402", None), ("500", mapped)):
            with self.subTest(code=code):
                slo = {"model_group": "luna", "error_information": {
                    "error_code": code, "llm_provider": "openai", "normalized_error": "UPSTREAM_RATE_LIMIT",
                    "error_message": "private upstream error body",
                }}
                logger = gateway_hooks.GatewayLogger()
                with mock.patch.object(gateway_hooks, "write") as write:
                    asyncio.run(logger.async_log_failure_event(
                        {"standard_logging_object": slo, "exception": exception}, None, None, None))
                event = write.call_args.args[0]
                self.assertEqual((event["status"], event["upstream_status"], event["reason"]),
                                 (int(code), 402, "payment_required"))
                self.assertNotIn("private upstream", json.dumps(event))

    def test_own_refusals_not_logged_twice(self):
        self.assertTrue(gateway_hooks.ours({"error_class": "HTTPException",
                                            "error_message": "401: {'error': 'x', 'by': 'ra-gateway'}"}))
        self.assertFalse(gateway_hooks.ours({"error_class": "HTTPException", "error_message": "401: other"}))
        self.assertFalse(gateway_hooks.ours(None))

    def test_trace_header(self):
        self.assertEqual(gateway_hooks.trace_id_from({"X-RA-Trace-Id": "t_0123456789abcdef"}), "t_0123456789abcdef")
        self.assertIsNone(gateway_hooks.trace_id_from({"x-ra-trace-id": "evil; rm -rf"}))
        self.assertIsNone(gateway_hooks.trace_id_from(None))

    def test_events_go_to_traces_models(self):
        ev = gateway_hooks.refusal_event("bad_key", status=401)
        self.assertTrue(gateway_hooks.write(ev))
        day = pathlib.Path(support.TRACES, "models", f"{tracing.now():%Y-%m-%d}.jsonl")
        last = json.loads(day.read_text().splitlines()[-1])
        self.assertEqual((last["type"], last["writer"], last["outcome"], last["reason"]),
                         ("model_call", "gateway", "refused", "bad_key"))
        self.assertTrue(egress.tracing.append("models", egress.refusal_event("evil.example", "not_listed")))
        last = json.loads(day.read_text().splitlines()[-1])
        self.assertEqual((last["type"], last["host"], last["reason"]), ("egress", "evil.example", "not_listed"))

    def test_either_writer_creates_a_group_writable_model_trace(self):
        writers = (
            lambda: gateway_hooks.write(gateway_hooks.refusal_event("bad_key")),
            lambda: egress.tracing.append("models", egress.refusal_event("example.org", "not_listed")),
        )
        for first, second in (writers, writers[::-1]):
            day = datetime.datetime(2026, 12, 6, tzinfo=datetime.timezone.utc)
            with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"RA_TRACES": tmp}), \
                    mock.patch.object(tracing, "now", return_value=day):
                umask = os.umask(0o002)
                try:
                    self.assertTrue(first())
                    self.assertTrue(second())
                    self.assertTrue(tracing.append("turns", {}))
                finally:
                    os.umask(umask)
                daily, = (pathlib.Path(tmp) / "models").glob("*.jsonl")
                self.assertEqual(mode(daily), 0o664)
                self.assertEqual(len(daily.read_text().splitlines()), 2)
                turn, = (pathlib.Path(tmp) / "turns").glob("*.jsonl")
                self.assertEqual(mode(turn), 0o644)

    def test_prune_covers_models(self):
        with tempfile.TemporaryDirectory() as d:
            (pathlib.Path(d) / "models").mkdir()
            old = pathlib.Path(d) / "models/2000-01-01.jsonl"
            old.write_text("{}\n")
            self.assertIn(old, tracing.prune(d, keep_days=90))


class Budget(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(gateway_budget, "STATE_DIR", tmp))
        self.enterContext(mock.patch.object(gateway_budget, "notice_dir", return_value=tmp / "notices"))
        self.enterContext(mock.patch.object(gateway_budget_notice, "STATE", tmp / "sent.json"))
        self.clock = self.enterContext(mock.patch.object(tracing, "now"))
        self.clock.return_value = datetime.datetime(2026, 12, 5, 23, 55, tzinfo=datetime.timezone.utc)
        self.write = self.enterContext(mock.patch.object(gateway_hooks, "write"))
        self.error = self.enterContext(mock.patch.object(gateway_hooks, "_http_error", side_effect=RuntimeError))
        self.enterContext(mock.patch.object(gateway_budget, "QUEUE_SECONDS", 0.3))
        self.enterContext(mock.patch.object(gateway_budget, "POLL_SECONDS", 0.01))
        self.logger = self.new_logger()

    @staticmethod
    def new_logger():
        logger = gateway_hooks.GatewayLogger()
        aliases = mg.resolve(mg.load_models(ROOT / "host"), dict(SETTINGS_ON, model_gateway_daily_usd_luna="0.0001"),
                             ALL_KEYS)
        logger.aliases = mg.hooks_config(aliases)["aliases"]
        return logger

    async def call(self, model="luna", call_type="aresponses", **kwargs):
        return await self.logger.async_pre_call_hook(None, None, {
            "model": model, "input": "PROMPT",
            "proxy_server_request": {"headers": {"x-ra-trace-id": "t_123456789abcdef0"}}, **kwargs,
        }, call_type)

    async def finish(self, data, input_tokens=1000):
        await self.logger.async_log_success_event({
            "litellm_params": {k: data[k] for k in ("metadata", "litellm_metadata") if k in data},
            "standard_logging_object": {"prompt_tokens": input_tokens, "completion_tokens": 0},
        }, None, None, None)

    async def fail(self, data, status, **usage_and_cost):
        await self.logger.async_log_failure_event({
            "litellm_params": {"litellm_metadata": data["litellm_metadata"]},
            "standard_logging_object": {
                "error_information": {"error_code": str(status), "llm_provider": "openai"},
                **usage_and_cost,
            },
        }, None, None, None)

    async def test_attempt_comes_from_the_request_header(self):
        attempt = "t_1234432112344321"
        data = await self.call(proxy_server_request={"headers": {
            "x-ra-trace-id": "t_123456789abcdef0", "x-ra-attempt-id": attempt}},
            metadata={"ra_attempt_id": "t_ffffffffffffffff"})
        self.assertNotIn("ra_attempt_id", data["metadata"])
        await self.finish(data)
        self.assertEqual(self.write.call_args.args[0]["attempt_id"], attempt)

        with self.assertRaises(RuntimeError):
            await self.call(proxy_server_request={"headers": {
                "x-ra-trace-id": "t_123456789abcdef0", "x-ra-attempt-id": attempt}})
        self.assertEqual(self.write.call_args.args[0]["attempt_id"], attempt)

    async def test_deepseek_settles_ledger_at_corrected_cost(self):
        start = datetime.datetime(2026, 12, 7, 0, 59, 59, tzinfo=datetime.timezone.utc)
        self.clock.return_value = start
        data = await self.call("deepseek-pro")
        end = start + datetime.timedelta(seconds=5)
        self.clock.return_value = end
        await self.logger.async_log_success_event({
            "litellm_params": {"litellm_metadata": data["litellm_metadata"]},
            "standard_logging_object": {
                "startTime": start, "endTime": end,
                "prompt_tokens": 1_528_365, "completion_tokens": 14_597,
                "metadata": {"usage_object": {"prompt_cache_hit_tokens": 1_474_560}},
            },
        }, None, start, end)
        event = self.write.call_args.args[0]
        self.assertEqual(event["cost_usd"], 0.09685368)
        self.assertEqual(event["usage"]["cache_hit_tokens"], 1_474_560)
        ledger = gateway_budget.read(gateway_budget.STATE_DIR / "deepseek-pro.json")
        self.assertEqual(ledger["spent"], event["cost_usd"])
        await self.call("deepseek-pro")

    async def test_cap_persists_across_gateway_restarts_and_resets_the_next_day(self):
        pacific = ZoneInfo("America/Los_Angeles")
        self.clock.return_value = datetime.datetime(2026, 12, 5, 15, 55, tzinfo=pacific)
        data = await self.call(metadata={"ra_budget_id": "spoof", "custom": "value"})
        self.assertEqual(data["metadata"], {"custom": "value"})
        await self.finish(data)
        self.assertEqual(self.write.call_args.args[0]["cost_usd"], 0.0001)
        self.logger = self.new_logger()
        self.clock.return_value += datetime.timedelta(minutes=10)  # UTC midnight has passed.
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                await self.call()
            self.error.assert_called_with(429, "Model budget reached. Limit is $0.0001 per day in the installed time zone."
                                               " Resets Sun Dec 06 00:00 PST.")
            event = self.write.call_args.args[0]
            self.assertEqual((event["alias"], event["reason"], event["trace_id"]),
                             ("luna", "daily_budget", "t_123456789abcdef0"))
            self.assertNotIn("PROMPT", json.dumps(event))
        marker = gateway_budget.read(gateway_budget.notice_dir() / "2026-12-05.json")
        self.assertEqual(marker["alias"], "luna")
        self.assertEqual(marker["day"], "2026-12-05")
        bridge = mock.Mock(owner="owner")
        bridge.notices = support.notice_sender(bridge.tg)
        bridge.tg.send.return_value = [42]
        with mock.patch.object(gateway_budget_notice.host_config, "owner_tz_name", return_value=pacific.key):
            gateway_budget_notice.tick(bridge, background=False)
        self.assertIn("Resets: Sun Dec 06 00:00 PST", bridge.tg.send.call_args.args[1])
        await self.call("local-qwen")
        self.clock.return_value = datetime.datetime(2026, 12, 6, 0, 0, tzinfo=pacific)
        await self.call()

    async def test_runtime_budget_changes_apply_to_new_calls_without_revoking_a_reservation(self):
        self.logger.aliases["luna"]["runtime_limits"] = True
        with mock.patch.object(gateway_hooks, "runtime_limits", return_value=(1.0, None)) as read:
            admitted = await self.call()
            read.return_value = (0.0, None)
            await self.finish(admitted)
            with self.assertRaises(RuntimeError):
                await self.call()
            self.error.assert_called_with(429, "Model budget reached. Limit is $0 per day in the installed time zone.")
            self.assertEqual(gateway_budget.read(gateway_budget.STATE_DIR / "luna.json")["spent"], 0.0001)
            read.return_value = (2.0, None)
            await self.call()
            self.assertEqual(read.call_count, 3)

    def ledger(self, alias="deepseek-flash"):
        return gateway_budget.read(gateway_budget.STATE_DIR / f"{alias}.json")

    async def test_n_calls_in_flight_and_the_next_one_times_out_busy(self):
        calls = [await self.call("deepseek-flash") for _ in range(gateway_budget.DEFAULT_MAX_INFLIGHT)]
        self.assertEqual(len(self.ledger()["inflight"]), 4)
        self.assertEqual(self.write.call_count, 0)  # no refusal so far, and none of them waited
        self.assertTrue(all("ra_queue_ms" not in c["litellm_metadata"] for c in calls))
        with self.assertRaises(RuntimeError):
            await self.call("deepseek-flash")
        event = self.write.call_args.args[0]
        self.assertEqual((event["reason"], event["status"], event["outcome"]), ("budget_busy", 429, "refused"))
        self.assertGreaterEqual(event["queue_ms"], 300)
        self.error.assert_called_with(429, gateway_hooks.BUDGET_MESSAGES["budget_busy"])
        self.assertNotIn("queue", self.ledger())  # the timed-out request gave its place up
        await self.finish(calls[0], input_tokens=10)
        await self.call("deepseek-flash")  # a slot is free again

    async def test_a_queued_call_is_admitted_when_one_settles_and_records_its_wait(self):
        calls = [await self.call("deepseek-flash") for _ in range(4)]
        self.enterContext(mock.patch.object(gateway_budget, "QUEUE_SECONDS", 5))
        waiting = asyncio.create_task(self.call("deepseek-flash"))
        await asyncio.sleep(0.1)
        self.assertFalse(waiting.done())  # the event loop kept running while it waited
        self.assertEqual(len(self.ledger()["queue"]), 1)
        await self.finish(calls[2], input_tokens=10)
        data = await asyncio.wait_for(waiting, 2)
        queue_ms = data["litellm_metadata"]["ra_queue_ms"]
        self.assertGreaterEqual(queue_ms, 100)
        self.assertNotIn("queue", self.ledger())
        self.assertEqual(len(self.ledger()["inflight"]), 4)
        await self.finish(data, input_tokens=10)
        event = self.write.call_args.args[0]
        self.assertEqual((event["outcome"], event["queue_ms"]), ("ok", queue_ms))
        await self.finish(calls[0], input_tokens=10)
        self.assertNotIn("queue_ms", self.write.call_args.args[0])  # it never waited

    async def test_client_metadata_cannot_set_the_queue_wait(self):
        data = await self.call("deepseek-flash", litellm_metadata={"ra_queue_ms": 99})
        self.assertNotIn("ra_queue_ms", data["litellm_metadata"])

    def test_waiters_are_served_oldest_first(self):
        now = self.clock.return_value
        first, = [gateway_budget.admit("deepseek-flash", 2.0, now, 1)[0]]
        self.assertEqual(gateway_budget.admit("deepseek-flash", 2.0, now, 1, "older"), (None, "budget_busy"))
        later = now + datetime.timedelta(seconds=1)
        self.assertEqual(gateway_budget.admit("deepseek-flash", 2.0, later, 1, "newer"), (None, "budget_busy"))
        gateway_budget.settle("deepseek-flash", first, 0.001)
        self.assertEqual(gateway_budget.admit("deepseek-flash", 2.0, later, 1, "newer"), (None, "budget_busy"))
        self.assertEqual(gateway_budget.admit("deepseek-flash", 2.0, later, 1)[1], "budget_busy")  # no ticket
        admitted, reason = gateway_budget.admit("deepseek-flash", 2.0, later, 1, "older")
        self.assertIsNone(reason)
        gateway_budget.settle("deepseek-flash", admitted, 0.001)
        self.assertIsNone(gateway_budget.admit("deepseek-flash", 2.0, later, 1, "newer")[1])
        self.assertNotIn("queue", self.ledger())
        # A waiter that stops checking (a restarted gateway) loses its place; one that keeps checking doesn't.
        gateway_budget.admit("deepseek-flash", 2.0, later, 1, "dead")
        gateway_budget.admit("deepseek-flash", 2.0, later, 1, "live")
        for seconds in (6, 12, 18):
            gateway_budget.admit("deepseek-flash", 2.0, later + datetime.timedelta(seconds=seconds), 1, "live")
        self.assertEqual(list(self.ledger()["queue"]), ["live"])
        self.assertEqual(self.ledger()["queue"]["live"][0], later.timestamp())  # it kept its place

    async def test_a_cancelled_wait_gives_its_place_up(self):
        calls = [await self.call("deepseek-flash") for _ in range(4)]
        self.enterContext(mock.patch.object(gateway_budget, "QUEUE_SECONDS", 5))
        waiting = asyncio.create_task(self.call("deepseek-flash"))
        await asyncio.sleep(0.1)
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        await asyncio.sleep(0.05)  # a check still running in its thread is undone when it ends
        self.assertNotIn("queue", self.ledger())
        self.assertEqual(sorted(self.ledger()["inflight"]), sorted(c["litellm_metadata"]["ra_budget_id"] for c in calls))

    async def test_cancel_during_a_check_frees_the_slot_it_took(self):
        started, release = threading.Event(), threading.Event()
        admit = gateway_budget.admit

        def slow_admit(*args):
            started.set()
            release.wait(5)
            return admit(*args)

        with mock.patch.object(gateway_budget, "admit", side_effect=slow_admit):
            pending = asyncio.create_task(self.call("deepseek-flash"))
            await asyncio.to_thread(started.wait, 5)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
            release.set()
            for _ in range(100):
                await asyncio.sleep(0.01)
                if self.ledger() and "inflight" not in self.ledger():
                    break
        self.assertEqual(self.ledger(), {"day": "2026-12-05", "spent": 0})

    async def test_runtime_in_flight_setting_applies_per_alias(self):
        self.logger.aliases["deepseek-flash"]["runtime_limits"] = True
        self.logger.aliases["deepseek-pro"]["runtime_limits"] = True
        with mock.patch.object(gateway_hooks, "runtime_limits", return_value=(2.0, 1)):
            await self.call("deepseek-flash")
            await self.call("deepseek-pro")  # another alias has its own slots
            with self.assertRaises(RuntimeError):
                await self.call("deepseek-flash")
            self.assertEqual(self.write.call_args.args[0]["reason"], "budget_busy")
        with mock.patch.object(gateway_hooks, "runtime_limits", return_value=(2.0, None)):
            await self.call("deepseek-flash")  # an older limits service: the installed value (4)
        with mock.patch.object(gateway_hooks, "runtime_limits", side_effect=ValueError("Invalid in-flight limit.")):
            with self.assertRaises(RuntimeError):
                await self.call("deepseek-flash")
        self.assertEqual(self.write.call_args.args[0]["reason"], "budget_unavailable")
        self.logger.aliases["deepseek-flash"].update(runtime_limits=False, max_inflight=0)
        with self.assertRaises(RuntimeError):
            await self.call("deepseek-flash")
        self.assertEqual(self.write.call_args.args[0]["reason"], "budget_unavailable")

    async def test_cap_reached_with_calls_in_flight(self):
        first, second = await self.call(), await self.call()
        await self.finish(first)  # $0.0001: the cap
        with self.assertRaises(RuntimeError):
            await self.call()
        self.assertEqual(self.write.call_args.args[0]["reason"], "daily_budget")
        await self.finish(second)  # still charged: the accepted overshoot of calls already in flight
        self.assertEqual(self.ledger("luna"), {"day": "2026-12-05", "spent": 0.0002})

    async def test_cap_reached_while_waiting_refuses_the_waiter(self):
        calls = [await self.call() for _ in range(4)]
        self.enterContext(mock.patch.object(gateway_budget, "QUEUE_SECONDS", 5))
        waiting = asyncio.create_task(self.call())
        await asyncio.sleep(0.05)
        await self.finish(calls[0])
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(waiting, 2)
        event = self.write.call_args.args[0]
        self.assertEqual(event["reason"], "daily_budget")
        self.assertIn("queue_ms", event)
        self.assertNotIn("queue", self.ledger("luna"))

    async def test_missing_usage_closes_the_day_with_calls_in_flight(self):
        data = await self.call(call_type="acompletion", stream=True)
        other = await self.call()
        await self.finish(data, input_tokens=0)
        with self.assertRaises(RuntimeError):
            await self.call()
        self.assertEqual(self.write.call_args.args[0]["reason"], "daily_budget")
        await self.finish(other)
        self.assertTrue(self.ledger("luna")["unmetered"])
        self.assertNotIn("inflight", self.ledger("luna"))

    async def test_stale_reservation_from_today_closes_the_alias(self):
        self.clock.return_value = datetime.datetime(2026, 12, 5, 10, 0, tzinfo=datetime.timezone.utc)
        await self.call("deepseek-flash")
        await self.call("deepseek-flash")
        self.clock.return_value += datetime.timedelta(seconds=gateway_budget.PENDING_SECONDS - 1)
        await self.call("deepseek-flash")  # not stale yet
        self.clock.return_value += datetime.timedelta(seconds=1)
        with self.assertRaises(RuntimeError):
            await self.call("deepseek-flash")
        self.assertEqual(self.write.call_args.args[0]["reason"], "daily_budget")  # their spend is unknown
        self.assertTrue(self.ledger()["unmetered"])
        self.assertEqual(len(self.ledger()["inflight"]), 1)  # the newer call keeps its reservation

    async def test_calls_from_an_earlier_day_hold_a_slot_but_charge_their_own_day(self):
        old = await self.call("deepseek-flash")  # Sat Dec 5 23:55
        self.clock.return_value += datetime.timedelta(minutes=10)
        today = await self.call("deepseek-flash")
        state = self.ledger()
        self.assertEqual((state["day"], state["spent"], len(state["earlier"]), len(state["inflight"])),
                         ("2026-12-06", 0, 1, 1))
        await self.fail(old, 429, total_tokens=10, response_cost=0, cost_finalized=False)  # unknown cost
        await self.finish(today, input_tokens=1_000_000)
        state = self.ledger()
        self.assertNotIn("unmetered", state)  # the unknown cost belonged to Dec 5
        self.assertNotIn("earlier", state)
        self.assertGreater(state["spent"], 0)
        # A call from an earlier day that never settles is dropped once stale; it doesn't close the alias.
        await self.call("deepseek-flash")
        self.clock.return_value += datetime.timedelta(days=1)
        for _ in range(4):
            await self.call("deepseek-flash")
        self.assertEqual(len(self.ledger()["inflight"]), 4)
        self.assertNotIn("earlier", self.ledger())

    async def test_ledger_from_before_several_calls_per_alias_is_honoured(self):
        path = gateway_budget.STATE_DIR / "deepseek-flash.json"
        now = self.clock.return_value.timestamp()
        self.logger.aliases["deepseek-flash"]["max_inflight"] = 1
        path.write_text(json.dumps({"day": "2026-12-05", "spent": 0.5, "pending": "old", "started": now - 60}))
        with self.assertRaises(RuntimeError):
            await self.call("deepseek-flash")
        self.assertEqual(self.write.call_args.args[0]["reason"], "budget_busy")  # the old call holds the slot
        gateway_budget.settle("deepseek-flash", "old", 0.25)
        self.assertEqual(self.ledger(), {"day": "2026-12-05", "spent": 0.75})
        await self.call("deepseek-flash")
        # Stale from today: closes the day. Stale from an earlier day: dropped.
        for day, started, reason in (("2026-12-05", now - gateway_budget.PENDING_SECONDS, "daily_budget"),
                                     ("2026-12-04", now - gateway_budget.PENDING_SECONDS, None)):
            with self.subTest(day=day):
                path.write_text(json.dumps({"day": day, "spent": 0.5, "pending": "old", "started": started}))
                if reason:
                    with self.assertRaises(RuntimeError):
                        await self.call("deepseek-flash")
                    self.assertEqual(self.write.call_args.args[0]["reason"], reason)
                else:
                    await self.call("deepseek-flash")
                    self.assertEqual(self.ledger()["spent"], 0)
                    self.assertNotIn("old", json.dumps(self.ledger()))

    def test_unchanged_checks_do_not_rewrite_the_ledger(self):
        now = self.clock.return_value
        gateway_budget.admit("deepseek-flash", 2.0, now, 1)
        gateway_budget.admit("deepseek-flash", 2.0, now, 1, "waiter")
        with mock.patch.object(gateway_budget.host_config, "write_json") as write:
            self.assertEqual(gateway_budget.admit("deepseek-flash", 2.0, now, 1, "waiter"), (None, "budget_busy"))
            gateway_budget.settle("deepseek-flash", "unknown", 1.0)
        write.assert_not_called()

    def test_runtime_limits_reads_both_values_from_the_settings_socket(self):
        class Socket:
            def __init__(self, line):
                self.line = line

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def settimeout(self, _):
                pass

            def connect(self, _):
                pass

            def makefile(self, _):
                return io.BytesIO(self.line)

        cases = (({"luna": 2.0, "max_inflight": 6}, (2.0, 6)), ({"luna": 0}, (0, None)),
                 ({"luna": 2.0, "max_inflight": 17}, ValueError), ({"luna": 2.0, "max_inflight": 2.5}, ValueError),
                 ({"luna": 2.0, "max_inflight": True}, ValueError), ({"luna": -1}, ValueError))
        for values, expected in cases:
            with self.subTest(values=values), mock.patch.object(
                    gateway_hooks.socket, "socket", return_value=Socket(json.dumps(values).encode() + b"\n")):
                if expected is ValueError:
                    with self.assertRaises(ValueError):
                        gateway_hooks.runtime_limits("luna")
                else:
                    self.assertEqual(gateway_hooks.runtime_limits("luna"), expected)

    def test_limits_service_sends_the_in_flight_setting(self):
        from gateway import gateway_limits
        store = mock.Mock()
        store.read.return_value = ({"values": {"model_gateway_max_inflight": 7}}, "etag")
        store.effective.side_effect = lambda key, state: (state["values"].get(key, 2.0), "stored")
        out = io.StringIO()
        with mock.patch.object(gateway_limits.host_config, "owner_settings_store", return_value=store), \
                mock.patch("sys.stdout", out):
            gateway_limits.main()
        sent = json.loads(out.getvalue())
        self.assertEqual(sent[gateway_hooks.LIMITS_INFLIGHT], 7)
        self.assertEqual({k: v for k, v in sent.items() if k != gateway_hooks.LIMITS_INFLIGHT},
                         {alias: 2.0 for alias in user_settings.HOSTED_ALIASES})
        self.assertNotIn(gateway_hooks.LIMITS_INFLIGHT, user_settings.HOSTED_ALIASES)

    def test_in_flight_setting_matches_the_gateway(self):
        spec = user_settings.REGISTRY["model_gateway_max_inflight"]
        self.assertEqual(spec.default, gateway_budget.DEFAULT_MAX_INFLIGHT)
        low, high = gateway_budget.MAX_INFLIGHT_RANGE
        self.assertEqual(user_settings.parse("model_gateway_max_inflight", str(low)), low)
        self.assertEqual(user_settings.parse("model_gateway_max_inflight", str(high)), high)
        for bad in (low - 1, high + 1):
            with self.assertRaises(ValueError):
                user_settings.validate("model_gateway_max_inflight", bad)
            self.assertFalse(gateway_budget.valid_inflight(bad))

    async def test_unbilled_upstream_errors_keep_the_alias_available(self):
        for status, usage in ((402, {}), (500, {"prompt_tokens": 0, "completion_tokens": 0, "response_cost": 0})):
            with self.subTest(status=status):
                await self.fail(await self.call(), status, **usage)
                event = self.write.call_args.args[0]
                self.assertEqual((event["outcome"], event["upstream_status"], event["cost_usd"]),
                                 ("error", status, 0))
                state = gateway_budget.read(gateway_budget.STATE_DIR / "luna.json")
                self.assertEqual(state, {"day": "2026-12-05", "spent": 0})
        await self.call()

    async def test_failure_preserves_reported_cost_even_without_usage(self):
        await self.fail(await self.call(), 402, response_cost=0.00005)
        self.assertEqual(self.write.call_args.args[0]["cost_usd"], 0.00005)
        state = gateway_budget.read(gateway_budget.STATE_DIR / "luna.json")
        self.assertEqual(state, {"day": "2026-12-05", "spent": 0.00005})
        await self.call()

    async def test_failure_with_usage_and_unknown_cost_closes_the_day(self):
        await self.fail(await self.call(), 429, total_tokens=10, response_cost=0, cost_finalized=False)
        self.assertIsNone(self.write.call_args.args[0]["cost_usd"])
        with self.assertRaises(RuntimeError):
            await self.call()
        self.assertEqual(self.write.call_args.args[0]["reason"], "daily_budget")

    async def test_full_slots_block_across_midnight_until_settled(self):
        self.logger.aliases["luna"]["max_inflight"] = 1
        data = await self.call()
        self.clock.return_value += datetime.timedelta(minutes=6)
        with self.assertRaises(RuntimeError):
            await self.call()
        self.assertEqual(self.write.call_args.args[0]["reason"], "budget_busy")
        await self.finish(data)
        fresh = await self.call()
        await self.finish(data)  # duplicate callback may not clear the newer admission
        with self.assertRaises(RuntimeError):
            await self.call()
        await self.finish(fresh)

    async def test_routing_overrides_and_background_cannot_bypass_metering(self):
        with self.assertRaises(RuntimeError):
            await self.call("local-qwen", fallbacks=["luna"])
        self.assertEqual(self.write.call_args.args[0]["reason"], "routing_override")
        with self.assertRaises(RuntimeError):
            await self.call(background=True)
        self.assertEqual(self.write.call_args.args[0]["reason"], "background")

    async def test_owner_notice_is_once_per_day_and_traced(self):
        bridge = mock.Mock(owner="owner")
        bridge.notices = support.notice_sender(bridge.tg)
        bridge.tg.send.return_value = [42]
        with mock.patch.object(tracing, "write_action") as action:
            gateway_budget.flag_notice("2026-12-05", "luna", "t_123456789abcdef0")
            gateway_budget_notice.tick(bridge, background=False)
            gateway_budget.flag_notice("2026-12-05", "another", None)
            gateway_budget_notice.tick(bridge, background=False)
            bridge.tg.send.assert_called_once()
            chat, body = bridge.tg.send.call_args.args
            self.assertEqual(chat, "owner")
            self.assertIn("Model: luna", body)
            action.assert_called_once_with("bridge", "bridge.gateway_budget_notice", "ok", None,
                                           "t_123456789abcdef0", alias="luna")

    async def test_unconfirmed_budget_notice_stops_at_one_attempt(self):
        bridge = mock.Mock(owner="42")
        client = support.FakeTelegram(ids=True, refuse={"42": {"ok": False, "error_code": 502}})
        bridge.notices = support.notice_sender(client)
        with mock.patch.object(tracing, "write_action") as action:
            gateway_budget.flag_notice("2026-12-05", "luna", "t_123456789abcdef0")
            for _ in range(2):
                gateway_budget_notice.tick(bridge, background=False)
        self.assertEqual(len(client.sent), 1)
        self.assertEqual(action.call_args.args[2:4], ("error", "send_failed"))

    async def test_failed_notice_retries_after_midnight_even_with_a_new_refusal(self):
        bridge = mock.Mock(owner="owner")
        bridge.notices = support.notice_sender(bridge.tg)
        bridge.tg.send.side_effect = [[], [42], [43]]
        trace_id = "t_123456789abcdef0"
        with mock.patch.object(tracing, "write_action") as action:
            gateway_budget.flag_notice("2026-12-05", "luna", trace_id)
            gateway_budget_notice.tick(bridge, background=False)
            self.assertFalse(gateway_budget_notice.STATE.exists())
            self.clock.return_value += datetime.timedelta(minutes=6)
            gateway_budget.flag_notice("2026-12-06", "another", None)
            for _ in range(3):
                gateway_budget_notice.tick(bridge, background=False)

        messages = [call.args[1] for call in bridge.tg.send.call_args_list]
        self.assertEqual(len(messages), 3)
        self.assertEqual(messages[0], messages[1])
        self.assertTrue(messages[1].startswith("❌ Hosted requests paused\n"))
        self.assertIn("Date: 2026-12-05", messages[1])
        self.assertIn("Date: 2026-12-06", messages[2])
        self.assertIn("Model: another", messages[2])
        self.assertEqual(gateway_budget.read(gateway_budget_notice.STATE), {"days": ["2026-12-05", "2026-12-06"]})
        self.assertEqual(action.call_args_list[:2], [
            mock.call("bridge", "bridge.gateway_budget_notice", "error", "send_failed", trace_id, alias="luna"),
            mock.call("bridge", "bridge.gateway_budget_notice", "ok", None, trace_id, alias="luna"),
        ])


class Status(unittest.TestCase):
    def test_brief(self):
        self.assertIsNone(mg.brief({}))
        with tempfile.TemporaryDirectory() as d:
            f = pathlib.Path(d) / "client.json"
            f.write_text(json.dumps({"aliases": {"local-qwen": "not set", "luna": None}}))
            with mock.patch.object(mg, "systemctl",
                                   return_value=subprocess.CompletedProcess([], 0, "active\n", "")):
                self.assertEqual(mg.brief({"model_gateway": "on"}, f),
                                 "Model gateway: active, local-qwen (not set up), luna")

    def test_client_env(self):
        with tempfile.TemporaryDirectory() as d:
            f = pathlib.Path(d) / "client.json"
            f.write_text(json.dumps({"base_url": "http://127.0.0.1:39200/v1", "api_key": "k" * 20}))
            with mock.patch.object(mg, "CLIENT_FILE", f), mock.patch("builtins.print") as p:
                self.assertEqual(mg.main(["client-env"]), 0)
            self.assertEqual([c.args[0] for c in p.call_args_list],
                             ["RA_GATEWAY_BASE_URL=http://127.0.0.1:39200/v1", "RA_GATEWAY_API_KEY=" + "k" * 20])
            with mock.patch.object(mg, "CLIENT_FILE", pathlib.Path(d) / "missing"), mock.patch("builtins.print"):
                self.assertEqual(mg.main(["client-env"]), 1)


class Shipping(unittest.TestCase):
    def test_lock_pins_litellm_with_hashes_and_omits_the_binary(self):
        text = (ROOT / "host/gateway/requirements.txt").read_text()
        self.assertIn("\nlitellm==1.112.1 \\\n", text)
        self.assertIn("# litellm-proxy==1.112.1 omitted", text)
        self.assertNotIn("\nlitellm-proxy==", text)
        blocks = [b for b in text.split("\n") if b and b[0].isalnum() and "==" in b]
        self.assertGreater(len(blocks), 50)
        for line in blocks:
            self.assertTrue(line.endswith("\\"), f"{line} has no --hash")
        pin = json.loads((ROOT / "host/gateway/litellm.json").read_text())
        self.assertEqual(pin["requirement"], "litellm[proxy]==1.112.1")
        self.assertEqual(pin["omit"], ["litellm-proxy"])

    def test_units(self):
        unit = (ROOT / "host/systemd/ra-gateway.service").read_text()
        for line in ("User=ra-gateway", "IPAddressDeny=any", "IPAddressAllow=localhost",
                     "EnvironmentFile=/srv/agent/secrets/model-gateway/gateway.env", "LITELLM_TELEMETRY_DISABLED=true",
                     "LITELLM_OFFLINE_MODE=true", "HTTPS_PROXY=http://127.0.0.1:39201", "TemporaryFileSystem=/srv/agent:ro",
                     "BindPaths=/srv/agent/traces/models", "NoNewPrivileges=yes", "UMask=0002"):
            self.assertIn(line, unit)
        self.assertNotIn("ExecStart=", unit)  # the drop-in sets it (the pinned build's path)
        egress_unit = (ROOT / "host/systemd/ra-gateway-egress.service").read_text()
        self.assertIn("User=ra-gateway-egress", egress_unit)
        self.assertIn("SupplementaryGroups=ra-gateway", egress_unit)
        self.assertIn("UMask=0002", egress_unit)
        self.assertIn("IPAddressDeny=169.254.169.254/32", egress_unit)

    def test_agentctl_installs_it(self):
        text = (ROOT / "host/bin/agentctl").read_text()
        install = text[text.index("cmd_install() {"):text.index("health_check() {")]
        self.assertIn("ensure_gateway", install)
        self.assertIn("gateway) cmd_gateway", text)


if __name__ == "__main__":
    unittest.main()

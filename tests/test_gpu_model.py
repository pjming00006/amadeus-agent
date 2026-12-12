"""GPU model box scripts (scripts/gpu-model/): lint (make validate's file list doesn't reach the
subdirectory), settings, pins, the self-shutdown decision, model download checks and the benchmark's
parsing and report. Offline: no GPU, no network, nothing runs as root.
"""

import argparse
import hashlib
import io
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from support import ROOT

GM = ROOT / "scripts/gpu-model"
if str(GM) not in sys.path:
    sys.path.insert(0, str(GM))

import benchmark  # noqa: E402
import fetch_model  # noqa: E402
import gpu_settings  # noqa: E402
import gpu_idle  # noqa: E402
import kv_plan  # noqa: E402
import pins  # noqa: E402

VENV = ROOT / ".venv/bin"
DEFAULTS = gpu_settings.parse((GM / "settings.env").read_text())
BOOT = 1_800_000_000.0  # a Tuesday afternoon UTC


class LintTest(unittest.TestCase):
    def test_shellcheck(self):
        shellcheck = shutil.which("shellcheck", path=str(VENV))
        if not shellcheck:
            self.skipTest("no .venv/bin/shellcheck (make dev)")
        files = sorted(str(p) for p in GM.glob("*.sh"))
        self.assertGreaterEqual(len(files), 3)
        out = subprocess.run([shellcheck, "-x", *files], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_ruff(self):
        ruff = shutil.which("ruff", path=str(VENV))
        if not ruff:
            self.skipTest("no .venv/bin/ruff (make dev)")
        out = subprocess.run([ruff, "check", "--quiet", "--select", "F,E9", str(GM)], cwd=ROOT,
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_box_scripts_are_executable(self):
        for name in ("setup.sh", "push.sh", "vllm-serve.sh", "gpu_idle.py", "fetch_model.py", "benchmark.py", "pins.py",
                     "kv_plan.py"):
            with self.subTest(name=name):
                self.assertTrue((GM / name).stat().st_mode & 0o111, f"chmod +x scripts/gpu-model/{name}")

    def test_units_point_at_installed_files(self):
        units = {p.name: p.read_text() for p in (GM / "systemd").iterdir()}
        self.assertEqual(set(units), {"gpu-model-vllm.service", "gpu-model-idle.service", "gpu-model-idle.timer"})
        self.assertIn("ExecStart=/opt/gpu-model/bin/vllm-serve.sh", units["gpu-model-vllm.service"])
        self.assertIn("LoadCredential=api-key:/etc/gpu-model/api-key", units["gpu-model-vllm.service"])
        self.assertIn("WantedBy=multi-user.target", units["gpu-model-vllm.service"])
        self.assertIn("ExecStopPost=-/usr/bin/python3 /opt/gpu-model/bin/kv_plan.py stopped", units["gpu-model-vllm.service"])
        self.assertIn('"$SRC/kv_plan.py"', (GM / "setup.sh").read_text())
        self.assertIn("ExecStart=/opt/gpu-model/bin/gpu_idle.py", units["gpu-model-idle.service"])
        self.assertIn("OnUnitActiveSec=1min", units["gpu-model-idle.timer"])
        setup = (GM / "setup.sh").read_text()
        for name in units:
            self.assertIn(name, setup)


class SettingsTest(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(DEFAULTS["IDLE_STOP_MINUTES"], "10")
        self.assertEqual(DEFAULTS["DAILY_CAP_HOURS"], "4")
        self.assertEqual(DEFAULTS["MODEL_PORT"], "8000")
        self.assertEqual(DEFAULTS["EXTRA_VLLM_ARGS"], "")
        self.assertFalse([k for k in DEFAULTS if k.startswith("VLLM_")], "vLLM warns about unknown VLLM_* variables")

    def test_publish_existing_runtime_override_with_guest_numeric_semantics(self):
        with tempfile.TemporaryDirectory() as temp:
            path = pathlib.Path(temp) / "settings.local.env"
            self.assertEqual(gpu_settings.runtime_install_cap(path), "default")
            for raw, canonical in ((".5", "0.5"), ("5e-1", "0.5"), ("0", "0.0"), ("-1", "default")):
                with self.subTest(raw=raw):
                    path.write_text(f"DAILY_CAP_HOURS={raw}\n")
                    self.assertEqual(gpu_settings.runtime_install_cap(path), canonical)
                    if canonical != "default":
                        self.assertEqual(gpu_settings.number(gpu_settings.load((path,)), "DAILY_CAP_HOURS", 4),
                                         float(canonical))

    def test_context_window_is_what_the_host_compacts_for(self):
        # The host's Codex gets the local-qwen alias's context_window (providers/local, the gateway's client file).
        models = json.loads((ROOT / "host/gateway/models.json").read_text())["aliases"]
        self.assertEqual(int(DEFAULTS["MAX_MODEL_LEN"]), models["local-qwen"]["context_window"])

    def test_idle_heads_up_knows_the_idle_stop(self):
        sys.path.insert(0, str(ROOT / "host/lib"))
        from chat import gpu_idle_notice
        self.assertEqual(int(DEFAULTS["IDLE_STOP_MINUTES"]), gpu_idle_notice.IDLE_STOP_MINUTES)

    def test_served_name_is_what_the_gateway_asks_for(self):
        models = json.loads((ROOT / "host/gateway/models.json").read_text())["aliases"]
        self.assertEqual(DEFAULTS["SERVED_MODEL_NAME"], models["local-qwen"]["model"])
        self.assertEqual(benchmark.Server({}, "k").model, DEFAULTS["SERVED_MODEL_NAME"])

    def test_defaults_fit_an_l4(self):
        # First live test (L4, 24 GB): 2.13 GiB left for the KV cache, vLLM's own estimate 29,952 tokens with a 16-bit
        # cache. fp8 halves the bytes per token; the defaults keep >= 5% headroom on both.
        auto_fits = 29952
        self.assertEqual(DEFAULTS["KV_CACHE_DTYPE"], "fp8")
        self.assertLessEqual(int(DEFAULTS["MAX_MODEL_LEN"]), 2 * auto_fits * 0.95)
        # Second live test: vLLM measured at most 46,343 tokens with fp8 on the L4.
        self.assertLessEqual(int(DEFAULTS["MAX_MODEL_LEN"]), 46343)
        self.assertGreaterEqual(int(DEFAULTS["MAX_MODEL_LEN"]), 44 * 1024)
        self.assertLessEqual(int(DEFAULTS["FALLBACK_MAX_MODEL_LEN"]), auto_fits * 0.96)
        self.assertEqual(int(DEFAULTS["LOAD_MAX_MINUTES"]), 30)

    def test_bash_reads_the_same_values(self):
        keys = sorted(DEFAULTS)
        script = f". {GM / 'settings.env'}; " + "; ".join(f'printf "%s\\n" "${k}"' for k in keys)
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.splitlines(), [DEFAULTS[k] for k in keys])

    def test_later_files_win_and_bad_lines_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = pathlib.Path(tmp, "a"), pathlib.Path(tmp, "b")
            a.write_text("IDLE_STOP_MINUTES=10\nMODEL=x/y\n")
            b.write_text("# comment\nIDLE_STOP_MINUTES=20  # longer\nnot a setting\nlower=1\nX='unclosed\n")
            s = gpu_settings.load((a, b, pathlib.Path(tmp, "missing")))
        self.assertEqual(s, {"IDLE_STOP_MINUTES": "20", "MODEL": "x/y"})

    def test_number_never_turns_a_rule_off_by_mistake(self):
        self.assertEqual(gpu_settings.number({"N": "abc"}, "N", 10), 10)
        self.assertEqual(gpu_settings.number({"N": "-1"}, "N", 10), 10)
        self.assertEqual(gpu_settings.number({}, "N", 4), 4)
        self.assertEqual(gpu_settings.number({"N": "0"}, "N", 10), 0)

    def test_model_slug(self):
        self.assertEqual(gpu_settings.model_slug("Intel/Qwen3.6-27B-int4-AutoRound"), "Intel--Qwen3.6-27B-int4-AutoRound")
        for bad in ("", "noslash", "../x/y", "a/b/c", "a/../b"):
            with self.subTest(model=bad), self.assertRaises(ValueError):
                gpu_settings.model_slug(bad)


class PinsTest(unittest.TestCase):
    def test_default_model_has_a_complete_manifest(self):
        path = GM / "models" / (gpu_settings.model_slug(DEFAULTS["MODEL"]) + ".json")
        m = json.loads(path.read_text())
        self.assertEqual(m["repo"], DEFAULTS["MODEL"])
        self.assertRegex(m["revision"], r"^[0-9a-f]{40}$")
        names = {f["path"] for f in m["files"]}
        self.assertTrue({"config.json", "tokenizer.json", "model.safetensors.index.json"} <= names)
        for f in m["files"]:
            self.assertRegex(f["sha256"], r"^[0-9a-f]{64}$")
            self.assertGreater(f["size"], 0)
            self.assertFalse(f["path"].startswith("/") or ".." in f["path"].split("/"))
        self.assertTrue(any(n.endswith(".safetensors") for n in names))
        self.assertIn("--language-model-only", m["vllm_args"])

    def test_lock_pins_vllm_with_hashes(self):
        text = (GM / "vllm-requirements.txt").read_text()
        self.assertRegex(text, r"(?m)^vllm==\d+\.\d+\.\d+ \\$")
        text, kernels = text.split("\n" + pins.KERNELS_MARK + "\n")
        version = re.search(r"(?m)^flashinfer-python==(\S+) ", text).group(1)
        for name in ("flashinfer-cubin", "flashinfer-jit-cache", f"flashinfer-jit-cache-{pins.GPU_ARCH}"):
            with self.subTest(kernels=name):
                self.assertRegex(kernels, rf"(?m)^{name} @ https://github\.com/flashinfer-ai/flashinfer/releases/download/"
                                          rf"v{re.escape(version)}/\S+-{re.escape(version)}\S*\.whl \\\n    --hash=sha256:[0-9a-f]{{64}}$")
        self.assertIn(f"+{pins.CUDA_TAG}-", kernels)
        # The L4's kernels (second live test: the meta package alone "requires flashinfer-jit-cache-sm89"),
        # sha256 as FlashInfer's index lists it for the x86_64 wheel.
        self.assertEqual(pins.GPU_ARCH, "sm89")
        self.assertIn("flashinfer_jit_cache_sm89-0.7.3+cu130-cp39-abi3-manylinux_2_28_x86_64.whl \\\n    --hash=sha256:"
                      "943d9942f0ceb02f8ca179012ad3af7b994338fde8b68a5cdcc2ff98693a6542", kernels)
        blocks = re.split(r"\n(?=[A-Za-z0-9])", text.split("\n", 3)[3].strip())
        self.assertGreater(len(blocks), 50)
        for block in blocks:
            with self.subTest(package=block.split("==")[0]):
                self.assertRegex(block.splitlines()[0], r"^[A-Za-z0-9_.\-]+==\S+")
                self.assertRegex(block, r"--hash=sha256:[0-9a-f]{64}")

    def test_wheel_fits_x86_64_cpython_312(self):
        fits = pins.wheel_fits
        self.assertTrue(fits("torch-2.14.0-cp312-cp312-manylinux_2_28_x86_64.whl"))
        self.assertTrue(fits("vllm-0.34.0-cp38-abi3-manylinux_2_28_x86_64.whl"))
        self.assertTrue(fits("six-1.17.0-py2.py3-none-any.whl"))
        self.assertTrue(fits("numpy-2.3.0-cp312-cp312-manylinux_2_17_x86_64.manylinux2014_x86_64.whl"))
        self.assertFalse(fits("torch-2.14.0-cp312-cp312-manylinux_2_28_aarch64.whl"))
        self.assertFalse(fits("torch-2.14.0-cp311-cp311-manylinux_2_28_x86_64.whl"))
        self.assertFalse(fits("x-1.0-cp313-abi3-manylinux_2_28_x86_64.whl"))
        self.assertFalse(fits("torch-2.14.0-cp312-cp312-win_amd64.whl"))
        self.assertFalse(fits("x-1.0.tar.gz"))

    def test_kernel_pins_from_flashinfer_index(self):
        h1, h2, h3 = "1" * 64, "2" * 64, "3" * 64
        rel = "https://github.com/flashinfer-ai/flashinfer/releases/download"
        pages = {
            "flashinfer-cubin": f'<a href="{rel}/v0.7.3/flashinfer_cubin-0.7.3-py3-none-any.whl#sha256={h1}">x</a>'
                                f'<a href="{rel}/v0.7.4/flashinfer_cubin-0.7.4-py3-none-any.whl#sha256={h3}">x</a>',
            "flashinfer-jit-cache":
                f'<a href="{rel}/v0.7.3/flashinfer_jit_cache-0.7.3+cu130-cp39-abi3-manylinux_2_28_x86_64.whl#sha256={h2}">'
                f'<a href="{rel}/v0.7.3/flashinfer_jit_cache-0.7.3+cu130-cp39-abi3-manylinux_2_28_aarch64.whl#sha256={h3}">',
            "flashinfer-jit-cache-sm89":
                f'<a href="{rel}/v0.7.3/flashinfer_jit_cache_sm89-0.7.3+cu130-cp39-abi3-manylinux_2_28_x86_64.whl#sha256={h1}">'
                f'<a href="{rel}/v0.7.4/flashinfer_jit_cache_sm89-0.7.4+cu130-cp39-abi3-manylinux_2_28_x86_64.whl#sha256={h3}">',
        }
        fetch = lambda url: pages[url.rstrip("/").rsplit("/", 1)[1]]  # noqa: E731
        block = pins.kernel_pins("vllm==0.34.0 \\\nflashinfer-python==0.7.3 \\\n", fetch)
        self.assertIn(f"flashinfer-cubin @ {rel}/v0.7.3/flashinfer_cubin-0.7.3-py3-none-any.whl \\\n    --hash=sha256:{h1}", block)
        self.assertIn(f"flashinfer_jit_cache-0.7.3+cu130-cp39-abi3-manylinux_2_28_x86_64.whl \\\n    --hash=sha256:{h2}", block)
        self.assertIn(f"flashinfer-jit-cache-sm89 @ {rel}/v0.7.3/flashinfer_jit_cache_sm89-0.7.3+cu130-cp39-abi3-"
                      f"manylinux_2_28_x86_64.whl \\\n    --hash=sha256:{h1}", block)
        self.assertNotIn(h3, block)
        with tempfile.TemporaryDirectory() as tmp:  # rewrites only its own block
            lock = pathlib.Path(tmp, "lock.txt")
            lock.write_text("# header\nflashinfer-python==0.7.3 \\\n    --hash=sha256:" + "a" * 64 + "\n")
            with mock.patch("builtins.print"):
                pins.write_kernels(fetch, lock)
                once = lock.read_text()
                pins.write_kernels(fetch, lock)
            self.assertEqual(lock.read_text(), once)
            self.assertEqual(once.count(pins.KERNELS_MARK), 1)
        with self.assertRaises(SystemExit):
            pins.kernel_pins("flashinfer-python==0.9.9 \\\n", fetch)

    def test_trim_lock_keeps_only_installable_hashes(self):
        a, b, c = "a" * 64, "b" * 64, "c" * 64
        lock = (f"torch==2.14.0 \\\n    --hash=sha256:{a} \\\n    --hash=sha256:{b}\n    # via vllm\n"
                f"six==1.0 \\\n    --hash=sha256:{c}\n")
        pypi = {
            "torch": [{"filename": "torch-2.14.0-cp312-cp312-manylinux_2_28_x86_64.whl", "digests": {"sha256": a}},
                      {"filename": "torch-2.14.0-cp312-cp312-manylinux_2_28_aarch64.whl", "digests": {"sha256": b}}],
            "six": [{"filename": "six-1.0-py3-none-any.whl", "digests": {"sha256": c}}],
        }
        out = pins.trim_lock(lock, fetch=lambda url: {"urls": pypi[url.split("/")[4]]})
        self.assertEqual(out, f"torch==2.14.0 \\\n    --hash=sha256:{a}\n    # via vllm\nsix==1.0 \\\n    --hash=sha256:{c}\n")
        with self.assertRaises(SystemExit):
            pins.trim_lock(f"torch==2.14.0 \\\n    --hash=sha256:{b}\n",
                           fetch=lambda url: {"urls": pypi["torch"][1:]})


METRICS = """# HELP vllm:num_requests_running Number of requests in model execution batches.
# TYPE vllm:num_requests_running gauge
vllm:num_requests_running{engine="0",model_name="local-qwen"} %(running)s
vllm:num_requests_waiting{engine="0",model_name="local-qwen"} 0.0
vllm:request_success_total{engine="0",finished_reason="stop",model_name="local-qwen"} %(ok)s
vllm:request_success_total{engine="0",finished_reason="length",model_name="local-qwen"} %(length)s
vllm:request_success_created{engine="0",finished_reason="stop",model_name="local-qwen"} 1.8e+09
vllm:prompt_tokens_total{engine="0",model_name="local-qwen"} %(prompt)s
vllm:generation_tokens_total{engine="0",model_name="local-qwen"} %(gen)s
http_requests_total{handler="/health",method="GET",status="2xx"} 99.0
"""


def metrics(running=0, ok=2, prompt=100, length=1):
    return gpu_idle.parse_metrics(METRICS % {"running": running, "ok": ok, "prompt": prompt, "length": length, "gen": prompt / 10})


def quiet():
    """A healthy vLLM that has served nothing yet."""
    return metrics(ok=0, prompt=0, length=0)


class IdleStopTest(unittest.TestCase):
    settings = dict(DEFAULTS, CAP_TIMEZONE="UTC")

    def tick(self, state, minutes, m=None, held=False, settings=None, boot_id="b1", boot=BOOT):
        return gpu_idle.decide(state, boot + minutes * 60, boot_id, boot, m, held, settings or self.settings)

    def run_minutes(self, state, start, end, m=None, **kw):
        reason = None
        for minute in range(start, end + 1):
            state, reason = self.tick(state, minute, m, **kw)
            if reason:
                return state, reason, minute
        return state, reason, None

    def test_parse_metrics_sums_labels_and_ignores_the_rest(self):
        m = metrics(running=1, ok=2, prompt=100)
        self.assertEqual(m["vllm:num_requests_running"], 1.0)
        self.assertEqual(m["vllm:request_success_total"], 3.0)
        self.assertEqual(m["vllm:prompt_tokens_total"], 100.0)
        self.assertNotIn("http_requests_total", m)

    def test_guest_holds_its_boot_cap_and_uses_local_settings_when_offline(self):
        cap = 0.5
        with (mock.patch.object(gpu_idle, "boot_info", return_value=("boot", 1000)),
              mock.patch.object(gpu_idle.time, "time", return_value=1060),
              mock.patch.object(gpu_idle, "read_metrics", return_value=quiet()),
              mock.patch.object(gpu_idle, "held", return_value=False),
              mock.patch.object(gpu_idle.gpu_settings, "load", return_value=self.settings),
              mock.patch.object(gpu_idle, "load_state", return_value={}) as previous,
              mock.patch.object(gpu_idle, "save_state") as save,
              mock.patch.object(gpu_idle, "admitted_cap", return_value=cap) as read):
            gpu_idle.main()
            state = save.call_args.args[0]
            self.assertEqual(state["cap_hours"], cap)
            previous.return_value = state
            read.return_value = 0
            gpu_idle.main()
            self.assertEqual(save.call_args.args[0]["cap_hours"], cap)
            read.assert_called_once_with(1000)
            previous.return_value = {}
            read.return_value = None
            gpu_idle.main()
            self.assertNotIn("cap_hours", save.call_args.args[0])

    def test_no_requests_powers_off_after_idle_minutes_but_never_in_the_grace(self):
        _, reason, minute = self.run_minutes({}, 1, 60, quiet())
        self.assertEqual((reason, minute), ("idle", 10))
        s = dict(self.settings, STARTUP_GRACE_MINUTES="15")
        _, reason, minute = self.run_minutes({}, 1, 60, quiet(), settings=s)
        self.assertEqual((reason, minute), ("idle", 15))

    def test_time_before_vllm_first_answers_is_not_idle(self):
        # A slow first boot: vLLM answers only after 25 minutes; the idle clock starts then.
        state, reason, minute = self.run_minutes({}, 1, 24, None)
        self.assertIsNone(minute)
        state, reason, minute = self.run_minutes(state, 25, 120, quiet())
        self.assertEqual((reason, minute), ("idle", 34))
        # Healthy once: a later vLLM restart (benchmark, setting change) is not "loading" again.
        state, reason, minute = self.run_minutes({}, 1, 2, quiet())
        state, reason, minute = self.run_minutes(state, 3, 60, None)
        self.assertEqual((reason, minute), ("idle", 10))

    def test_a_vllm_that_never_answers_stops_after_its_own_cap(self):
        _, reason, minute = self.run_minutes({}, 1, 120, None)
        self.assertEqual((reason, minute), ("not_healthy", 39))  # last "loading" tick at 29 min, then 10 idle
        s = dict(self.settings, LOAD_MAX_MINUTES="0")
        _, reason, minute = self.run_minutes({}, 1, 120, None, settings=s)
        self.assertEqual((reason, minute), ("not_healthy", 10))
        state, reason, minute = self.run_minutes({}, 1, 300, None, settings=dict(self.settings, DAILY_CAP_HOURS="0.25"))
        self.assertEqual((reason, minute), ("daily_cap", 15))  # the cap still applies while loading

    def test_a_request_restarts_the_idle_clock(self):
        state, reason, _ = self.run_minutes({}, 1, 7, metrics(ok=2))
        self.assertIsNone(reason)
        state, reason = self.tick(state, 8, metrics(ok=3))  # one more request finished
        self.assertIsNone(reason)
        state, reason, minute = self.run_minutes(state, 9, 60, metrics(ok=3))
        self.assertEqual((reason, minute), ("idle", 18))

    def test_a_request_in_flight_keeps_it_up(self):
        state, reason, minute = self.run_minutes({}, 1, 30, metrics(running=1))
        self.assertIsNone(minute)
        self.assertEqual(state["last_active"], BOOT + 30 * 60)

    def test_health_checks_and_restarts_are_not_requests(self):
        state, _ = self.tick({}, 1, metrics(ok=5, prompt=900))  # requests before the first check count
        self.assertEqual(state["last_active"], BOOT + 60)
        state, _ = self.tick(state, 2, metrics(ok=5, prompt=900))
        self.assertEqual(state["last_active"], BOOT + 60)
        state, _ = self.tick(state, 3, metrics(ok=0, prompt=0, length=0))  # vLLM restarted: counters back at zero
        self.assertEqual(state["last_active"], BOOT + 60)
        self.assertEqual(state["counters"]["vllm:prompt_tokens_total"], 0.0)
        state, _ = self.tick(state, 4, metrics(ok=1, prompt=50))
        self.assertEqual(state["last_active"], BOOT + 240)

    def test_setup_or_ssm_session_holds_it(self):
        _, _, minute = self.run_minutes({}, 1, 40, None, held=True)
        self.assertIsNone(minute)

    def test_daily_cap_stops_even_a_busy_box(self):
        state, reason, minute = self.run_minutes({}, 1, 300, metrics(running=1))
        self.assertEqual((reason, minute), ("daily_cap", 240))
        self.assertGreaterEqual(state["run_seconds"], 4 * 3600)

    def test_daily_cap_counts_across_stop_and_start_but_not_the_gap(self):
        state, _, _ = self.run_minutes({}, 1, 120, metrics(running=1))
        self.assertAlmostEqual(state["run_seconds"], 120 * 60)
        boot2 = BOOT + 4 * 3600  # started again two hours after it stopped, same day
        state, reason, minute = self.run_minutes(state, 1, 200, metrics(running=1), boot_id="b2", boot=boot2)
        self.assertEqual((reason, minute), ("daily_cap", 120))

    def test_midnight_does_not_reset_the_cap(self):
        # 22:30 PST. The cap should stop the box at 02:30, including time before midnight.
        boot = 1_796_106_600.0
        state, reason, minute = self.run_minutes({}, 1, 300, metrics(running=1), boot=boot)
        self.assertEqual((reason, minute, state["run_seconds"]), ("daily_cap", 240, 4 * 3600))

    def test_window_clips_old_runs_and_applies_during_startup_grace(self):
        state, _ = self.tick({}, 240, metrics(running=1))
        state, reason = self.tick(state, 1, metrics(running=1), boot_id="b2", boot=BOOT + 12 * 3600)
        self.assertEqual(reason, "daily_cap")
        state, reason = self.tick(state, 0, metrics(running=1), boot_id="b3", boot=BOOT + 25 * 3600)
        self.assertIsNone(reason)
        self.assertEqual(state["run_seconds"], 3 * 3600 + 60)

    def test_existing_box_state_preserves_known_runtime_after_setup(self):
        old = {"day": "2026-12-05", "boot_id": "b0", "last_tick": BOOT - 60, "run_seconds": 4 * 3600}
        state, reason = self.tick(old, 1, metrics(running=1))
        self.assertEqual(reason, "daily_cap")
        self.assertEqual(state["run_seconds"], 4 * 3600 + 60)
        self.assertNotIn("day", state)

    def test_zero_turns_a_rule_off_and_bad_values_fall_back(self):
        off = dict(self.settings, IDLE_STOP_MINUTES="0", DAILY_CAP_HOURS="0")
        _, _, minute = self.run_minutes({}, 1, 600, None, settings=off)
        self.assertIsNone(minute)
        bad = dict(self.settings, IDLE_STOP_MINUTES="ten", DAILY_CAP_HOURS="-3", CAP_TIMEZONE="Mars/Base")
        _, reason, minute = self.run_minutes({}, 1, 60, quiet(), settings=bad)
        self.assertEqual((reason, minute), ("idle", 10))



class KvPlanTest(unittest.TestCase):
    """KV_CACHE_DTYPE=fp8 by default, auto + FALLBACK_MAX_MODEL_LEN when it can't run: never a crash loop."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = pathlib.Path(tmp.name, "vllm/kv-state.json")

    def plan(self, kernels=True, settings=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            self.assertEqual(kv_plan.main(["plan"], self.path, settings or DEFAULTS, kernels), 0)
        return out.getvalue().split(), err.getvalue()

    def stopped(self, result, status=""):
        with mock.patch.dict("os.environ", {"SERVICE_RESULT": result, "EXIT_STATUS": status}), \
                mock.patch("sys.stderr", io.StringIO()) as err:
            kv_plan.main(["stopped"], self.path)
        return err.getvalue()

    def test_fp8_with_its_kernels(self):
        self.assertEqual(self.plan(), (["fp8", DEFAULTS["MAX_MODEL_LEN"]], ""))
        self.assertEqual(kv_plan.load(self.path)["phase"], "starting")
        kv_plan.main(["healthy"], self.path)
        self.assertEqual(kv_plan.load(self.path)["phase"], "healthy")

    def test_no_kernels_falls_back_at_once_and_says_so(self):
        plan, err = self.plan(kernels=False)
        self.assertEqual(plan, ["auto", DEFAULTS["FALLBACK_MAX_MODEL_LEN"]])
        self.assertIn("KV_CACHE_DTYPE=fp8 unavailable: FlashInfer's prebuilt kernels", err)
        self.assertIn("Starting with KV_CACHE_DTYPE=auto MAX_MODEL_LEN=28672 instead", err)
        self.assertIn("prebuilt kernels", kv_plan.load(self.path)["fallback"])

    def test_one_failed_fp8_start_then_auto(self):
        self.plan()
        self.assertIn("the next start uses KV_CACHE_DTYPE=auto", self.stopped("exit-code", "1"))
        plan, err = self.plan()
        self.assertEqual(plan, ["auto", "28672"])
        self.assertIn("the last start with it failed before vLLM was healthy (exit-code 1", err)
        self.stopped("exit-code", "1")  # auto fails too (another problem): fp8 stays remembered as failed
        self.assertEqual(self.plan()[0], ["auto", "28672"])
        kv_plan.main(["reset"], self.path)  # setup.sh
        self.assertEqual(self.plan(), (["fp8", DEFAULTS["MAX_MODEL_LEN"]], ""))

    def test_a_stop_or_restart_while_loading_is_not_a_failure(self):
        self.plan()
        self.assertEqual(self.stopped("success"), "")
        self.assertEqual(self.plan()[0][0], "fp8")
        kv_plan.main(["healthy"], self.path)
        self.stopped("exit-code", "1")  # crashed after it was healthy: not a start failure
        self.assertEqual(self.plan()[0][0], "fp8")

    def test_auto_and_bad_values(self):
        self.assertEqual(kv_plan.choose({"KV_CACHE_DTYPE": "auto", "MAX_MODEL_LEN": "20000"}, False, {}),
                         ("auto", 20000, None))
        dtype, n, why = kv_plan.choose({"KV_CACHE_DTYPE": "fp8", "MAX_MODEL_LEN": "16384"}, False, {})
        self.assertEqual((dtype, n), ("auto", 16384))  # the fallback never raises MAX_MODEL_LEN
        self.assertEqual(kv_plan.choose({"KV_CACHE_DTYPE": "fp8", "MAX_MODEL_LEN": "x", "FALLBACK_MAX_MODEL_LEN": "-1"},
                                        False, {})[:2], ("auto", 28672))

    def test_kernels_ready_finds_the_jit_cache_in_the_venv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            self.assertFalse(kv_plan.kernels_ready(root, which=lambda *_, **__: None))
            self.assertTrue(kv_plan.kernels_ready(root, which=lambda *_, **kw: "/usr/local/cuda/bin/nvcc" if kw else None))
            site = root / "venv/lib/python3.12/site-packages"
            pkg = site / "flashinfer_jit_cache"
            pkg.mkdir(parents=True)
            (pkg / "__init__.py").write_text("")
            no_nvcc = lambda *_, **__: None  # noqa: E731
            # The meta package alone has no kernels (second live test).
            self.assertFalse(kv_plan.kernels_ready(root, which=no_nvcc))
            self.assertIn("flashinfer-jit-cache-sm89 isn't installed", kv_plan.kernels_problem(root, no_nvcc, "sm89"))
            (site / "flashinfer_jit_cache_sm89-0.7.3+cu130.dist-info").mkdir()
            self.assertTrue(kv_plan.kernels_ready(root, which=no_nvcc))
            self.assertTrue(kv_plan.kernels_ready(root, which=no_nvcc, arch="sm89"))
            self.assertFalse(kv_plan.kernels_ready(root, which=no_nvcc, arch="sm90"), "another GPU's kernels")

    def test_gpu_arch_from_nvidia_smi(self):
        def smi(out, rc=0):
            return lambda *a, **k: subprocess.CompletedProcess(a, rc, out, "")
        self.assertEqual(kv_plan.gpu_arch(smi("8.9\n")), "sm89")
        self.assertEqual(kv_plan.gpu_arch(smi("12.0\n8.9\n")), "sm120")
        self.assertIsNone(kv_plan.gpu_arch(smi("", 9)))
        self.assertIsNone(kv_plan.gpu_arch(smi("No devices were found\n")))

        def missing(*a, **k):
            raise FileNotFoundError("nvidia-smi")
        self.assertIsNone(kv_plan.gpu_arch(missing))

    def test_kernels_reason_reaches_the_journal_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp, "kv.json")
            err = io.StringIO()
            with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", err):
                kv_plan.main(["plan"], path, DEFAULTS, "FlashInfer has no kernels for this GPU (x)")
            self.assertIn("unavailable: FlashInfer has no kernels for this GPU", err.getvalue())
            self.assertEqual(kv_plan.load(path)["dtype"], "auto")

    def test_setup_treats_a_missing_arch_package_as_no_fp8(self):
        setup = (GM / "setup.sh").read_text()
        self.assertIn("requires flashinfer-jit-cache-sm", setup)
        self.assertIn("kv_plan.py\" kernels", setup)
        self.assertIn("compute_cap", setup)
        # The old message said "fp8 can run" whenever the meta package imported.
        self.assertNotIn('find_spec("flashinfer_jit_cache")', setup)

    def test_push_status_reads_a_finished_setups_log_by_name(self):
        push = (GM / "push.sh").read_text()
        self.assertIn("journalctl SYSLOG_IDENTIFIER=setup.sh", push)

    def test_vllm_serve_uses_the_plan(self):
        text = (GM / "vllm-serve.sh").read_text()
        self.assertIn('kv_plan.py" plan)', text)
        self.assertIn('--kv-cache-dtype "$kv_dtype"', text)
        self.assertIn('--max-model-len "$max_len"', text)
        self.assertIn('kv_plan.py" healthy', text)
        self.assertIn('runuser -u vllm -- /usr/bin/python3 "$GM/bin/kv_plan.py" reset', (GM / "setup.sh").read_text())

    def test_only_the_authenticated_proxy_listens_on_the_model_port(self):
        script = (GM / "vllm-serve.sh").read_text()
        self.assertTrue(script.rstrip().endswith("--host 127.0.0.1 --port 18000"))
        site = (GM / "nginx.conf").read_text()
        self.assertIn("listen 0.0.0.0:@MODEL_PORT@", site)
        self.assertLess(site.index('if ($http_authorization != "Bearer @API_KEY@")'), site.index("location /"))
        self.assertIn("return 401;", site)
        self.assertIn("proxy_pass http://127.0.0.1:18000;", site)
        self.assertIn("proxy_buffering off;", site)
        self.assertIn("http://127.0.0.1:18000/metrics", (GM / "gpu_idle.py").read_text())


class FetchModelTest(unittest.TestCase):
    DATA = b"weights" * 1000

    def setUp(self):
        for stream in ("stdout", "stderr"):
            patcher = mock.patch(f"sys.{stream}", io.StringIO())
            patcher.start()
            self.addCleanup(patcher.stop)

    def opener(self, served, status=None):
        calls = []

        class Resp(io.BytesIO):
            def __init__(self, data, code):
                super().__init__(data)
                self.status = code

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake(req, timeout=None):
            rng = req.get_header("Range")
            calls.append(rng)
            if rng and status != 200:
                start = int(rng.split("=")[1].rstrip("-"))
                return Resp(served[start:], 206)
            return Resp(served, 200)
        return fake, calls

    def manifest(self, tmp, data):
        m = {"repo": "org/model", "revision": "a" * 40, "vllm_args": ["--language-model-only"],
             "files": [{"path": "model.safetensors", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}]}
        path = pathlib.Path(tmp, "org--model.json")
        path.write_text(json.dumps(m))
        return path

    def test_downloads_verifies_and_marks(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = pathlib.Path(tmp, "models/org--model")
            target.mkdir(parents=True)
            (target / "stale.bin").write_text("old")
            fake, calls = self.opener(self.DATA)
            fetch_model.fetch(self.manifest(tmp, self.DATA), target, opener=fake)
            self.assertEqual((target / "model.safetensors").read_bytes(), self.DATA)
            self.assertFalse((target / "stale.bin").exists())
            self.assertEqual((target / ".vllm-args").read_text(), "--language-model-only\n")
            self.assertTrue((target / ".verified").read_text().strip())
            fetch_model.fetch(self.manifest(tmp, self.DATA), target, opener=fake)  # already verified: no download
            self.assertEqual(len(calls), 1)

    def test_resumes_a_partial_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = pathlib.Path(tmp, "f")
            pathlib.Path(tmp, "f.part").write_bytes(self.DATA[:1000])
            fake, calls = self.opener(self.DATA)
            fetch_model.download("http://hf.invalid/f", dest, len(self.DATA), hashlib.sha256(self.DATA).hexdigest(), opener=fake)
            self.assertEqual(calls, ["bytes=1000-"])
            self.assertEqual(dest.read_bytes(), self.DATA)

    def test_server_ignoring_range_starts_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = pathlib.Path(tmp, "f")
            pathlib.Path(tmp, "f.part").write_bytes(self.DATA[:1000])
            fake, _ = self.opener(self.DATA, status=200)
            fetch_model.download("http://hf.invalid/f", dest, len(self.DATA), hashlib.sha256(self.DATA).hexdigest(), opener=fake)
            self.assertEqual(dest.read_bytes(), self.DATA)

    def test_wrong_bytes_never_become_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = pathlib.Path(tmp, "f")
            fake, calls = self.opener(b"x" * len(self.DATA))
            with mock.patch.object(fetch_model.time, "sleep"), self.assertRaises(ValueError):
                fetch_model.download("http://hf.invalid/f", dest, len(self.DATA),
                                     hashlib.sha256(self.DATA).hexdigest(), attempts=2, opener=fake)
            self.assertFalse(dest.exists())
            self.assertFalse(pathlib.Path(tmp, "f.part").exists())
            self.assertEqual(calls, [None, None])

    def test_manifest_paths_stay_inside(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp, "m.json")
            path.write_text(json.dumps({"repo": "o/m", "revision": "a" * 40,
                                        "files": [{"path": "../evil", "size": 1, "sha256": "0" * 64}]}))
            with self.assertRaises(ValueError):
                fetch_model.fetch(path, pathlib.Path(tmp, "t"), opener=None)


class BenchmarkTest(unittest.TestCase):
    LOG = [
        "1800000030.000000 box vllm-serve.sh[900]: INFO Model loading took 16.55 GiB memory and 92.413 seconds",
        "1800000060.000000 box vllm-serve.sh[900]: INFO Available KV cache memory: 3.05 GiB",
        "1800000061.000000 box vllm-serve.sh[900]: INFO GPU KV cache size: 99,840 tokens, Maximum concurrency for 32,768 tokens per request: 3.05x",
        "1800000090.000000 box vllm-serve.sh[900]: INFO init engine (profile, create kv cache, warmup model) took 41.20 s",
        "1800000101.500000 box vllm-serve.sh[900]: INFO:     Application startup complete.",
    ]

    def test_parse_vllm_log(self):
        r = benchmark.parse_vllm_log(self.LOG)
        self.assertEqual(r["kv_tokens"], 99840)
        self.assertEqual(r["kv_gib"], 3.05)
        self.assertEqual(r["weights_gib"], 16.55)
        self.assertAlmostEqual(r["weights_load_s"], 92.413)
        self.assertAlmostEqual(r["engine_init_s"], 41.2)
        self.assertEqual(r["ready_ts"], 1800000101.5)
        self.assertEqual(benchmark.parse_vllm_log(["garbage"]), {})

    def test_attention_layout_of_the_pinned_model_family(self):
        cfg = {"text_config": {"layer_types": ["linear_attention"] * 3 + ["full_attention"]}}
        self.assertEqual(benchmark.attention_layout(cfg), (3, 1))
        self.assertIsNone(benchmark.attention_layout({"num_hidden_layers": 64}))

    def test_stream_stats(self):
        events = [(10.0, {"choices": [{"text": ""}]}), (12.0, {"choices": [{"text": "a"}]}),
                  (22.0, {"choices": [{"text": "b"}]}), (22.0, {"choices": [], "usage": {"prompt_tokens": 25000,
                                                                                         "completion_tokens": 201}})]
        s = benchmark.stream_stats(events, 7.0)
        self.assertAlmostEqual(s["ttft_s"], 5.0)
        self.assertAlmostEqual(s["prefill_tps"], 5000.0)
        self.assertAlmostEqual(s["gen_tps"], 20.0)

    def test_wait_healthy_stops_at_the_first_exit_or_restart(self):
        server = benchmark.Server({}, "k")
        clock = iter(range(0, 10_000, 5))
        states = iter([{"active": "activating", "restarts": 0}, {"active": "activating", "restarts": 0},
                       {"active": "activating", "restarts": 1}])
        with mock.patch.object(server, "healthy", return_value=False):
            ok, why = server.wait_healthy(unit=lambda: next(states), clock=lambda: next(clock), sleep=lambda _: None)
        self.assertFalse(ok)
        self.assertIn("vLLM exited while starting", why)
        with mock.patch.object(server, "healthy", return_value=False):
            ok, why = server.wait_healthy(timeout=60, unit=lambda: {"active": "activating", "restarts": 0},
                                          clock=lambda: next(clock), sleep=lambda _: None)
        self.assertEqual((ok, why), (False, "vLLM wasn't healthy after 1 min"))

    def test_error_lines(self):
        lines = ["1800000030.0 box vllm-serve.sh[900]: INFO Loading weights",
                 '1800000031.0 box vllm-serve.sh[900]:   File "/opt/x.py", line 3, in f',
                 "1800000032.0 box vllm-serve.sh[900]: ValueError: To serve at least one request with the models's "
                 "max seq len (32768), (2.34 GiB KV cache is needed, which is larger than the available KV cache "
                 "memory (2.13 GiB)."]
        self.assertEqual(len(benchmark.error_lines(lines)), 1)
        self.assertTrue(benchmark.error_lines(lines)[0].startswith("ValueError: To serve"))

    def test_kv_runs_skip_fp8_when_unsupported(self):
        healthy_fp8 = {"phase": "healthy", "dtype": "fp8"}
        self.assertEqual(benchmark.kv_runs("fp8", healthy_fp8, True, True), [("fp8", None), ("auto", None)])
        fell_back = {"phase": "healthy", "dtype": "auto", "fp8_failed": {"dtype": "fp8", "result": "exit-code 1"}}
        runs = benchmark.kv_runs("fp8", fell_back, True, True)
        self.assertEqual(runs[0], ("auto", None))
        self.assertIn("the last fp8 start failed (exit-code 1", runs[1][1])
        self.assertIn("prebuilt kernels", benchmark.kv_runs("auto", {}, False, True)[1][1])
        self.assertEqual(benchmark.kv_runs("auto", {}, False, False), [("auto", None)])

    def test_auto_comparison_fits_the_16_bit_cache(self):
        self.assertEqual(benchmark.kv_override("auto", {"MAX_MODEL_LEN": "53248", "FALLBACK_MAX_MODEL_LEN": "28672"}),
                         "KV_CACHE_DTYPE=auto\nMAX_MODEL_LEN=28672\n")
        self.assertEqual(benchmark.kv_override("auto", {"MAX_MODEL_LEN": "16384"}),
                         "KV_CACHE_DTYPE=auto\nMAX_MODEL_LEN=16384\n")
        self.assertEqual(benchmark.kv_override("fp8", {"MAX_MODEL_LEN": "16384"}), "KV_CACHE_DTYPE=fp8\n")

    def test_run_with_the_defaults_compares_auto_at_a_length_that_fits(self):
        overrides = []

        def restart(server, override=None):
            overrides.append(override)
            return True, ""

        states = iter([{"phase": "healthy", "dtype": "fp8", "max_model_len": 53248}] * 2
                      + [{"phase": "healthy", "dtype": "auto", "max_model_len": 28672}] * 2)
        report = {"model": DEFAULTS["MODEL"], "kv": []}
        speed = mock.Mock(return_value={})
        with tempfile.TemporaryDirectory() as tmp:
            key = pathlib.Path(tmp, "api-key")
            key.write_text("k\n")
            with mock.patch.object(gpu_settings, "API_KEY_FILE", key), \
                    mock.patch.object(gpu_settings, "model_dir", return_value=pathlib.Path(tmp, "none")), \
                    mock.patch.object(benchmark, "OVERRIDE", pathlib.Path(tmp, "override.env")), \
                    mock.patch.object(benchmark.subprocess, "run", side_effect=OSError), \
                    mock.patch.object(benchmark.Server, "wait_healthy", return_value=(True, "")), \
                    mock.patch.object(benchmark, "journal", return_value=[]), \
                    mock.patch.object(benchmark, "current_invocation_log", return_value={}), \
                    mock.patch.object(benchmark, "gpu_info", return_value={}), \
                    mock.patch.object(benchmark, "ram_info", return_value={}), \
                    mock.patch.object(benchmark, "speed_run", speed), \
                    mock.patch.object(benchmark, "restart_vllm", side_effect=restart), \
                    mock.patch.object(benchmark.kv_plan, "kernels_ready", return_value=True), \
                    mock.patch.object(benchmark.kv_plan, "load", side_effect=lambda: next(states)):
                args = argparse.Namespace(prompt_tokens=25000, gen_tokens=256, no_kv_compare=False)
                benchmark.run(args, dict(DEFAULTS), report)
        self.assertEqual(overrides, ["KV_CACHE_DTYPE=auto\nMAX_MODEL_LEN=28672\n", None])
        self.assertEqual([e["dtype"] for e in report["kv"]], ["fp8", "auto"])
        self.assertEqual([e["max_model_len"] for e in report["kv"]], [53248, 28672])
        self.assertNotIn("error", report)

    def test_report_is_written_when_vllm_never_starts(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp, "benchmark.txt")
            key = pathlib.Path(tmp, "api-key")
            key.write_text("k\n")
            with mock.patch.object(benchmark, "OUT", out), mock.patch.object(gpu_settings, "API_KEY_FILE", key), \
                    mock.patch.object(benchmark.os, "geteuid", return_value=0), \
                    mock.patch.object(benchmark.gpu_settings, "load", return_value=dict(DEFAULTS)), \
                    mock.patch.object(benchmark.subprocess, "run", side_effect=OSError), \
                    mock.patch.object(benchmark.Server, "wait_healthy",
                                      return_value=(False, "vLLM exited while starting (unit activating, 3 restarts)")), \
                    mock.patch.object(benchmark, "vllm_errors", return_value=["ValueError: 2.34 GiB KV cache is needed"]), \
                    mock.patch("builtins.print"):
                self.assertEqual(benchmark.main([]), 1)
            text = out.read_text()
            self.assertIn("Not finished: vLLM exited while starting", text)
            self.assertIn("  vLLM: ValueError: 2.34 GiB KV cache is needed", text)
            self.assertTrue(out.with_suffix(".json").exists())

    def test_render_plain_words(self):
        report = {"model": "Intel/Qwen3.6-27B-int4-AutoRound", "when": "Fri 2026-12-04 12:00 PST", "vllm": "0.34.0",
                  "cold_start_s": 185, "weights_load_s": 92.4, "engine_init_s": 41.2, "weights_gib": 16.55,
                  "max_model_len": 32768, "attention": [48, 16],
                  "gpu": {"name": "NVIDIA L4", "driver": "580.95", "used_gib": 20.6, "total_gib": 22.5},
                  "ram": {"used_gib": 4.1, "total_gib": 15.4},
                  "kv": [{"dtype": "auto", "kv_tokens": 99840, "kv_gib": 3.05,
                          "run": {"prompt_tokens": 25000, "gen_tokens": 256, "ttft_s": 12.5, "prefill_tps": 2000,
                                  "gen_tps": 19.5, "cached_ttft_s": 0.4}},
                         {"dtype": "fp8", "skipped": "FlashInfer's prebuilt kernels aren't installed (run setup.sh)"}]}
        text = benchmark.render(report)
        self.assertIn("Cold start: 3 min 5 s from boot to healthy (weights load 1 min 32 s, engine warm-up 41 s)", text)
        self.assertIn("Context that fits with auto KV cache: 99,840 tokens", text)
        self.assertIn("Prompt processing: 2,000 tokens/s (25,000-token prompt, first token after 12.5 s)", text)
        self.assertIn("Generation: 19.5 tokens/s", text)
        self.assertIn("Context with fp8 KV cache: skipped, FlashInfer's prebuilt kernels aren't installed", text)
        self.assertIn("Attention: hybrid, 48 linear-attention + 16 full-attention layers", text)
        self.assertIn("GPU memory: 20.6 of 22.5 GiB in use", text)
        self.assertNotRegex(text, r"[一-鿿]")
        self.assertIn("Cold start: unknown", benchmark.render({"model": "m", "when": "now", "kv": []}))


if __name__ == "__main__":
    unittest.main()

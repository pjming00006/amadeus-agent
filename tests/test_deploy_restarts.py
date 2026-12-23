"""What a deploy restarts, and how the owner hears about it:
- the /deploy overview's forecast from the changed files (wake-bot src/restarts.py)
- agentctl install's machine-readable "RA_DEPLOY <what> <unit>" lines (and lib/mcp_host/mcp_runtime.py's)
- the ✅/❌ deploy result built by terraform/modules/deployer/deploy_notice.py, embedded in the build."""

import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

import support

support.add_wake_bot_src()
import restarts  # noqa: E402

DEPLOYER = support.ROOT / "terraform/modules/deployer"
spec = importlib.util.spec_from_file_location("deploy_notice", DEPLOYER / "deploy_notice.py")
notice = importlib.util.module_from_spec(spec)
spec.loader.exec_module(notice)

SHA = "22391cb" + "0" * 33
LOG = "https://console.example/build/1"
SUMMARY = ("RA_DEPLOY restarted remote-agent-chat\nRA_DEPLOY restarted remote-agent-jobs\n"
           "RA_DEPLOY restarted ra-mcp@browser.service\n")


class ForecastTest(unittest.TestCase):
    def test_classify(self):
        c = restarts.classify
        self.assertEqual(c(["host/lib/devjobs/dev_jobs.py", "docs/STYLE.md"], "claude"),
                         {"mcp": [], "agent": None, "why": ""})
        self.assertEqual(c(["host/systemd/remote-agent.service"], "claude")["agent"], "yes")
        self.assertEqual(c(["host/providers/claude/provider.sh"], "claude")["agent"], "yes")
        self.assertIsNone(c(["host/providers/codex/provider.sh"], "claude")["agent"], "a chat-only fallback")
        self.assertEqual(c(["host/providers/codex/provider.sh"], "")["agent"], "maybe")
        self.assertEqual(c(["terraform/envs/prod/variables.tf"], "claude")["agent"], "maybe")
        self.assertEqual(c(["host/mcp/servers/browser/server.py", "host/mcp/servers/nitan/server.json"])["mcp"],
                         ["browser", "nitan"])
        self.assertEqual(c(["host/mcp/runtimes.json", "host/mcp/servers/browser/x"])["mcp"], ["all"])
        self.assertEqual(c(["host/lib/x.py"], "claude", complete=False)["agent"], "maybe")

    def test_forecast_says_when_now_is_worth_it(self):
        rows = dict(restarts.forecast(["host/lib/chat/telegram_bridge.py"], "claude"))
        self.assertEqual(rows["Restarts"], "chat bridge, job worker (or after its running job)")
        self.assertEqual(rows["Agent"], "keeps running (open sessions stay)")
        self.assertEqual(rows["Advice"], "plain Deploy is fine; Now changes nothing here")
        rows = dict(restarts.forecast(["host/providers/claude/provider.sh", "host/mcp/servers/browser/a"], "claude"))
        self.assertIn("MCP browser", rows["Restarts"])
        self.assertIn("restarts: claude's provider.sh changed", rows["Agent"])
        self.assertIn("quiet for 10 min", rows["Agent"])
        self.assertIn("ends an open Remote Control session", rows["Agent"])
        self.assertEqual(rows["Advice"], "plain Deploy is fine unless you need this in the agent right away")

    def test_rules_match_agentctl(self):
        agentctl = (support.ROOT / "host/bin/agentctl").read_text()
        self.assertIn(f"RESTART_QUIET_MINUTES={restarts.QUIET_MINUTES}\n", agentctl)
        self.assertEqual(notice.QUIET_MINUTES, restarts.QUIET_MINUTES)
        self.assertIn('cat "$CONFIG" "$SYSTEMD_DIR/$UNIT"', agentctl)


class AgentctlSummaryTest(unittest.TestCase):
    def test_install_detects_provider_change_after_bundle_swap(self):
        functions = "\n".join(support.agentctl_function(name) for name in
                              ("cmd_install", "install_unit", "fingerprint", "deploy_note", "restart_service"))
        script = r"""
RA_ROOT=$1 SYSTEMD_DIR=$2 CONFIG=$2/config RESTART_FLAG=$2/restart-pending
UNIT=remote-agent.service CHAT_UNIT=remote-agent-chat.service JOBS_UNIT=remote-agent-jobs.service
AGENT_USER=agent TMUX_SOCKET=agent TELEGRAM_CONFIGURED=true SLACK_SWITCH=false MEMORY_BACKUP=false
CHANNEL_CHECK_UNIT=remote-agent-channel-check@.service EVAL_UNIT=remote-agent-llm-eval.service
EVAL_PATH=remote-agent-llm-eval.path IDLE_UNITS=() BACKUP_UNITS=()
for fn in need_root log load_channel_switches remove_disabled_channels remove_disabled_memory_backup \
          install_tool_links ensure_needrestart_conf refresh_config check_telegram_iam set_hostname \
          dpkg refresh_owner_timezone ensure_bwrap ensure_sandbox ensure_swap ensure_no_sshd ensure_user \
          ensure_apps prune_traces ensure_shared_memory ensure_git_hooks ensure_skills refresh_extra_accounts \
          as_provider as_agent fallback_providers gateway_providers ensure_mcp ensure_gateway \
          remove_browser_experiment ensure_home_line ensure_analytics install_chat_units install_report_timer \
          install_mail_archive_timer install_retention_timer install_gpu_stop_unit; do
  eval "$fn() { :; }"
done
systemctl() { echo "$*"; }
ensure_host_tools() { echo "host tools $*"; }
provider_name() { echo codex; }
running_jobs() { return 1; }
agent_quiet() { return 1; }
""" + functions + r"""
echo '{"provider":"codex"}' >"$CONFIG"
install_unit >/dev/null
echo '# changed startup instructions' >>"$RA_ROOT/providers/codex/provider.sh"
cmd_install
test -f "$RESTART_FLAG"
cmd_install --now
test ! -e "$RESTART_FLAG"
cmd_install
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bundle = root / "host"
            units = root / "units"
            units.mkdir()
            shutil.copytree(support.ROOT / "host/systemd", bundle / "systemd")
            provider = bundle / "providers/codex/provider.sh"
            provider.parent.mkdir(parents=True)
            provider.write_text("# previous provider\n")
            result = subprocess.run(["bash", "-e", "-c", script, "_", str(bundle), str(units)],
                                    capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("host tools"), 3)
        self.assertEqual(notice.host_notes(result.stdout)["unchanged"], ["remote-agent.service"])
        self.assertIn("RA_DEPLOY deferred remote-agent.service", result.stdout)
        self.assertIn("RA_DEPLOY restarted remote-agent.service", result.stdout)

    def test_install_reports_every_restart_decision(self):
        src = (support.ROOT / "host/bin/agentctl").read_text()
        notes = re.findall(r"deploy_note (\S+) \"\$(\w+)\"", src)
        self.assertEqual(sorted(set(notes)), sorted({
            ("restarted", "CHAT_UNIT"), ("restarted", "JOBS_UNIT"), ("later", "JOBS_UNIT"),
            ("restarted", "UNIT"), ("deferred", "UNIT"), ("unchanged", "UNIT"), ("not-logged-in", "UNIT")}))
        self.assertIn("deploy_note() { printf 'RA_DEPLOY %s %s\\n' \"$1\" \"$2\"; }", src)  # stdout: logs are stderr
        mcp = (support.ROOT / "host/lib/mcp_host/mcp_runtime.py").read_text()
        self.assertIn('deploy_note("restarted", u)', mcp)
        self.assertIn('print(f"RA_DEPLOY {what} {unit_name}", flush=True)', mcp)

    def test_notes_parse(self):
        out = ("[agentctl] installing provider claude\n" + SUMMARY + "RA_DEPLOY deferred remote-agent\n"
               "[agentctl] restart deferred: ...\n")
        self.assertEqual(notice.host_notes(out), {
            "restarted": ["remote-agent-chat", "remote-agent-jobs", "ra-mcp@browser.service"],
            "deferred": ["remote-agent"]})


def run(result, **kw):
    """deploy_notice.main with files written from kw (commits/plan/host) -> (text, entities)."""
    args = [result, "--chat", "7", f"--sha={kw.pop('sha', SHA)}", "--log", LOG]
    with tempfile.TemporaryDirectory() as d:
        for name in ("commits", "plan", "host"):
            if name in kw:
                path = f"{d}/{name}"
                with open(path, "w") as f:
                    f.write(kw.pop(name))
                args += [f"--{name}", path]
        args += [f"--{k}={v}" for k, v in kw.items()]
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            notice.main(args)
    payload = json.loads(buf.getvalue())
    assert payload["chat_id"] == "7" and payload["disable_web_page_preview"] is True
    return payload["text"], payload["entities"]


def commits(*recs):
    return "".join(f"{sha}\x1f{subject}\x1f{body}\x1e\n" for sha, subject, body in recs)


def bolds(text, entities):
    units = text.encode("utf-16-le")
    return [units[e["offset"] * 2:(e["offset"] + e["length"]) * 2].decode("utf-16-le") for e in entities if e["type"] == "bold"]


class DoneMessageTest(unittest.TestCase):
    def test_success(self):
        text, ents = run("done", seconds="100", host=SUMMARY + "RA_DEPLOY unchanged remote-agent\n",
                         plan="0 to add, 1 to change, 0 to destroy\nbundle=1\n",
                         commits=commits(("a" * 40, "Merge pull request #77 from o/agent/x-1",
                                          "Dev jobs: keep PRs mergeable\n\nmore"),
                                         ("b" * 40, "ra-mail: accept quoted header.b (#83)", ""),
                                         ("c" * 40, "Merge pull request #80 from o/agent/y", "")))
        self.assertEqual(text, "\n".join([
            "✅ Deployed 22391cb",
            "Commits → 3",
            "Restarted → chat bridge, job worker, MCP browser",
            "Agent → kept running, no restart needed",
            "Infra → no changes",
            "Took → 1m40s",
            f"Log → {LOG}", "── Details ──", "Titles (unverified):",
            "Dev jobs: keep PRs mergeable (#77)",
            "+2 more:",
            "• ra-mail: accept quoted header.b (#83)",
            "• PR #80"]))
        self.assertEqual(ents[-1]["type"], "expandable_blockquote")
        self.assertEqual(bolds(text, ents), ["✅ Deployed 22391cb", "Commits", "Restarted", "Agent", "Infra", "Took", "Log"])

    def test_deferred_restart_says_how_to_force_it(self):
        text, _ = run("done", woke="1", host=SUMMARY.replace("restarted remote-agent-jobs", "later remote-agent-jobs")
                      + "RA_DEPLOY deferred remote-agent\n", plan="2 to add, 3 to change, 0 to destroy\nbundle=1\n")
        self.assertIn("Restarted → chat bridge, MCP browser\n", text)
        self.assertIn("Later → agent restarts once it's quiet for 10 min (send /deploy 22391cb now to do it right "
                      "away; that ends an open Remote Control session)", text)
        self.assertIn("Later → job worker restarts after the running job", text)
        self.assertIn("Infra → 2 resources added, 2 changed", text)
        self.assertIn("Woke the host for it.", text)

    def test_old_host_code_and_rollback_mode(self):
        text, _ = run("done", host="[agentctl] health check: services active\n", mode="older", last="d" * 40,
                      plan="0 to add, 1 to change, 0 to destroy\nbundle=0\n")
        self.assertIn("Rollback: older than the last deploy (ddddddd).", text)
        self.assertIn("Host → updated (this version doesn't report restarts; see the log)", text)
        self.assertIn("Infra → 1 resource changed", text)
        self.assertNotIn("[agentctl]", text)

    def test_many_commits_are_capped(self):
        recs = [(f"{i:040x}", f"change {i}", "") for i in range(9)]
        text, _ = run("done", commits=commits(*recs))
        self.assertIn("+8 more:", text)
        self.assertEqual(text.count("• change"), 5)
        self.assertIn("• …and 3 more", text)


class FailedMessageTest(unittest.TestCase):
    def test_long_failure_keeps_state_and_next_step_before_the_log(self):
        text, ents = run("failed", stage="applying", detail="Apply failed\n" + "<&>😀" * 2000)
        fold = ents[-1]
        self.assertEqual(fold["type"], "expandable_blockquote")
        raw = text.encode("utf-16-le")
        visible = raw[:fold["offset"] * 2].decode("utf-16-le")
        self.assertIn("Infra may be partly updated", visible)
        self.assertIn("Forward this", visible)
        self.assertNotIn("<&>", visible)
        self.assertIn("<&>😀", text)
        self.assertTrue(text.endswith("…"))
        self.assertEqual(fold["offset"] + fold["length"], len(raw) // 2)
        self.assertLessEqual(len(raw) // 2, notice.LIMIT)

    def test_host_health_check_rolled_back(self):
        host = ("[agentctl] health check failed: remote-agent active, remote-agent-chat failed, remote-agent-jobs "
                "active\n[agentctl] deploy failed on the host\n[agentctl] rolling back to the previous host bundle\n"
                "[agentctl] rolled back; the failed bundle is in /opt/remote-agent.bad\n")
        text, ents = run("failed", stage="updating the host", status="Failed", host=host)
        self.assertEqual(text, "\n".join([
            "❌ Deploy failed: 22391cb",
            "Where → host update",
            "Why → a service didn't stay up after the update: chat bridge",
            "State → Infra was updated; the host rolled back to the version it ran before",
            f"Log → {LOG}",
            "Forward this to the agent to investigate."]))
        self.assertEqual(bolds(text, ents), ["❌ Deploy failed: 22391cb", "Where", "Why", "State", "Log"])

    def test_rollback_failed_and_timeouts(self):
        text, _ = run("failed", stage="updating the host", status="Failed",
                      host="[agentctl] error: no provider in config\n[agentctl] rollback install failed\n")
        self.assertIn("Why → agentctl stopped: no provider in config", text)
        self.assertIn("State → Infra was updated; the host update failed and the rollback did too: check /host", text)
        text, _ = run("failed", stage="updating the host", status="TimedOut")
        self.assertIn("Why → the host update didn't finish within 10 min", text)

    def test_stages_before_the_host(self):
        text, _ = run("failed", sha="", stage="checking the commit", detail="Not a commit hash.")
        self.assertTrue(text.startswith("❌ Deploy failed: ?\nWhere → checking the commit\nWhy → Not a commit hash\n"))
        self.assertIn("State → Nothing changed: infra and host are as before", text)
        text, _ = run("failed", stage="applying")
        self.assertIn("Why → terraform apply failed", text)
        self.assertIn("State → Infra may be partly updated; the host still runs the old version", text)
        text, _ = run("failed", stage="planning",
                      detail="Plan: 0 to add, 0 to change, 1 to destroy\n  - module.x\nDeploy this from the laptop.")
        self.assertIn("Why → the plan would destroy or replace resources\n", text)
        self.assertIn("  - module.x", text)

    def test_unmerged_commits_keep_the_allow_command(self):
        detail = ("Not merged on GitHub (pushed straight to main):\nabc1234 fix\n"
                  'Review them, then from the laptop: make deploy-allow SHA="abc1234"')
        text, _ = run("failed", stage="checking it was merged on GitHub", detail=detail)
        self.assertIn("Why → some commits weren't merged on GitHub (pushed straight to main)", text)
        self.assertIn("abc1234 fix\n", text)
        self.assertIn('make deploy-allow SHA="abc1234"', text)


class BuildTest(unittest.TestCase):
    def test_deploy_sh_uses_the_builder_and_keeps_records(self):
        sh = (DEPLOYER / "deploy.sh").read_text()
        self.assertIn('notify_result failed', sh)
        self.assertIn('notify_result "done"', sh)
        self.assertIn("python3 /tmp/deploy_notice.py", sh)
        self.assertIn('record failed "${short} failed while ${stage}" "$stage"', sh)
        self.assertIn('record "done" "${short} ${subject}"', sh)
        self.assertNotIn("host_log", sh, "no raw agentctl lines in the message")
        main_tf = (DEPLOYER / "main.tf").read_text()
        for name, path in (("deploy_notice", "deploy_notice.py"),
                           ("telegram_failures", "../../../host/lib/chat/telegram_failures.py")):
            self.assertIn(f'file("${{path.module}}/{path}")', main_tf)
            self.assertIn(f"cat >/tmp/{name}.py", (DEPLOYER / "deploy-scripts.sh.tftpl").read_text())

    def test_rendered_buildspec_fits_codebuild_limit(self):
        """CodeBuild refuses an inline buildspec over 25600 characters (UpdateProject 400)."""
        import base64, gzip, re
        script = (DEPLOYER / "deploy-scripts.sh.tftpl").read_text()
        for var, name in {"check_commits": "check-commits.sh", "check_host_telegram": "check_host_telegram.py",
                          "deploy_notice": "deploy_notice.py", "activity_event": "../wake-bot/src/activity_event.py",
                          "telegram_failures": "../../../host/lib/chat/telegram_failures.py", "deploy": "deploy.sh"}.items():
            data = (DEPLOYER / name).read_text()
            if name.endswith(".sh"):
                data = re.sub(r"(?m)^ *# .*\n", "", data)
            script = script.replace("${deploy}", data) if var == "deploy" else script.replace(
                "${chomp(%s)}" % var, data.rstrip("\r\n"))
        self.assertNotIn("${chomp(", script)
        content = {"script": script.encode(), "web_flow_keys": (DEPLOYER / "web-flow.gpg").read_bytes()}
        tpl = (DEPLOYER / "buildspec.yml.tftpl").read_text()
        self.assertEqual(set(re.findall(r"\$\{(\w+)\}", tpl)), set(content))
        spec = tpl
        for var, data in content.items():
            blob = base64.b64encode(gzip.compress(data, 6)).decode()
            spec = spec.replace("${%s}" % var, blob)
        # Leave room for gzip implementations differing by a few bytes.
        self.assertLess(len(spec), 25600 - 1024, f"buildspec is {len(spec)} characters")


if __name__ == "__main__":
    unittest.main()

"""Offline tests for the owner's activity log (docs/ARCHITECTURE.md "Activity log").

- one schema: make()/check(), the host's and the Lambda's copies of activity_event.py are the same file
- both writers (ra_common.activity, the Lambda's activity.py, the deployer's deploy.sh) produce the same shape
- host writer: root-owned 0644 day files, the root tools' audit lines mapped by from_audit()
- reader: untrusted files skipped, --since, local time (never UTC), subjects filled from the request, S3 half
- Lambda: every CALLBACKS prefix records its own events (a new prefix without a sample here fails), the
  fallback "tap" event, commands that change something (/wake /sleep /deploy /sendas /cancel /at /every, the
  bridge's /new /stopjob /here /chats <n> /agent), chat taps only once queued, the host's repo_discard
- one request id per deploy: /deploy <short> (resolved), deploy.sh's result and agentctl's update all carry
  the full SHA
- ra-repo --history / --status from the host's lines + the Lambda's
- the host role can read the activity bucket but never write it (Terraform text checks)
"""

import datetime
import io
import json
import os
import pathlib
import re
import runpy
import shutil
import subprocess
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import support
from support import ROOT, load_tool

support.add_wake_bot_src()
for k, v in {"INSTANCE_ID": "i-test", "SECRETS_PREFIX": "/bot/secrets", "ALLOWED_USER_IDS": "42"}.items():
    os.environ.setdefault(k, v)
support.stub_boto3()

from ra_common import activity, activity_event  # noqa: E402  (host/rootlib)

import activity as lambda_activity  # noqa: E402  (the Lambda's src/activity.py)

h = None  # the Lambda's handler, imported when a test runs (LambdaBase): other test modules import it with
telegram_bot = None
#           their own fake boto3 at load time, and a module-level import here would get in first

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 2, 17, 5, 9, tzinfo=UTC)  # 09:05 PST
OWNER = "42"


def ev(source="email", action="send", outcome="approved", rid="a1b2c3d4e5f6", actor="owner", subject="", ts=None,
       **details):
    return activity_event.make(source, action, outcome, rid, actor, subject, details, ts or "2026-12-02T17:05:09Z")


class SchemaTest(unittest.TestCase):
    def test_copies_are_identical(self):
        host = (ROOT / "host/rootlib/ra_common/activity_event.py").read_bytes()
        lam = (ROOT / "terraform/modules/wake-bot/src/activity_event.py").read_bytes()
        self.assertEqual(host, lam, "keep the two activity_event.py copies byte-identical")

    def test_make_checks_and_cleans(self):
        e = activity_event.make("drive", "share", "approved", "a" * 12, "owner",
                                "notes.pdf\nwith‮ x@example.org " + "z" * 300,
                                {"file": "f1", "token": "secret!", "approval_key": "k", "sig": "s", "body": "b",
                                 "count": 3, "to": ["a@x", "", None], "nothing": None})
        self.assertEqual(list(e), list(activity_event.FIELDS))
        self.assertTrue(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", e["ts"]))
        self.assertEqual(len(e["subject"]), activity_event.SUBJECT_MAX)
        self.assertNotIn("\n", e["subject"])
        self.assertNotIn("‮", e["subject"])
        self.assertEqual(e["details"], {"file": "f1", "count": 3, "to": ["a@x"]})  # no secret-sounding keys
        self.assertIs(activity_event.check(e), e)
        for bad in [dict(source="nope"), dict(outcome="maybe"), dict(actor="root"), dict(action="Send!"),
                    dict(request_id="a b")]:
            args = dict(source="email", action="send", outcome="sent", request_id=None, actor="agent")
            args.update(bad)
            with self.assertRaises(ValueError, msg=bad):
                activity_event.make(**args)

    def test_check_rejects_what_make_wouldnt_write(self):
        good = ev()
        self.assertIs(activity_event.check(good), good)
        for broken in [dict(good, extra=1), dict(good, v=2), dict(good, ts="2026-12-02 17:05"),
                       dict(good, outcome="hacked"), dict(good, subject="a\nb"),
                       dict(good, details={"token": "x"}), "not a dict", None]:
            self.assertIsNone(activity_event.check(broken), broken)

    def test_object_key_sorts_by_time_under_one_day(self):
        self.assertEqual(activity_event.object_key(ev(), "ab12cd34"),
                         "events/2026/12/02/170509-email-ab12cd34.json")


class WritersTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        p = mock.patch.object(activity, "ACTIVITY_DIR", os.path.join(self.dir, "activity"))
        p.start()
        self.addCleanup(p.stop)
        support.LAMBDA_ACTIVITY.clear()

    def local(self):
        return activity.read_local(activity.parse_since("1d"))

    def test_host_and_lambda_write_the_same_shape(self):
        args = ("calendar", "approve", "approved", "0123456789ab", "owner", "add \"Haircut\"", {"event": "e1"})
        host = activity.record(*args)
        lam = lambda_activity.record(*args)
        self.assertEqual({**host, "ts": None}, {**lam, "ts": None})
        self.assertEqual(self.local(), [host])
        self.assertEqual(support.LAMBDA_ACTIVITY, [lam])

    def test_delivery_fallbacks_share_one_activity_slot_per_chat_and_day(self):
        from botocore.exceptions import ClientError

        write = runpy.run_path(str(ROOT / "terraform/modules/wake-bot/src/activity.py"))["write"]
        objects = {}

        def put_object(Key, Body, IfNoneMatch, **kwargs):
            self.assertEqual(IfNoneMatch, "*")
            if Key in objects:
                raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
            objects[Key] = json.loads(Body)

        store = types.SimpleNamespace(put_object=put_object)
        with mock.patch.dict(write.__globals__, {"BUCKET": "test", "s3": lambda: store}):
            details = {"daily_fallback": True, "chat": "-1001", "reason": "check_failed"}
            write(activity_event.make("chat", "deliver", "failed", details=details, ts="2026-12-03T01:00:00Z"))
            write(activity_event.make("task", "deliver", "failed", "t1234", details=details,
                                      ts="2026-12-03T03:04:05Z"))
            write(activity_event.make("chat", "deliver", "failed", details=details, ts="2026-12-04T01:00:00Z"))
            write(activity_event.make("chat", "deliver", "failed", details=dict(details, chat="-1002"),
                                      ts="2026-12-03T01:00:00Z"))
        self.assertEqual(len(objects), 3)
        self.assertEqual(objects["events/2026/12/03/000000-chat-fallback--1001.json"]["source"], "chat")

    def test_host_files_are_root_style_and_append_only(self):
        e = activity.record("power", "sleep", "started", None, "agent", "power off in 1 min")
        p = pathlib.Path(activity.ACTIVITY_DIR) / f"{e['ts'][:10]}.jsonl"
        self.assertEqual(oct(p.stat().st_mode & 0o777), "0o644")
        self.assertEqual(oct(pathlib.Path(activity.ACTIVITY_DIR).stat().st_mode & 0o777), "0o750")
        self.assertEqual(json.loads(p.read_text()), e)

    def test_never_raises(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertIsNone(activity.record("nope", "x", "done"))
            os.chmod(self.dir, 0o500)
            try:
                self.assertIsNone(activity.record("power", "sleep", "started"))
            finally:
                os.chmod(self.dir, 0o700)
        self.assertIn("warning", err.getvalue())

    def test_audit_lines_become_activity(self):
        A = activity.from_audit
        A("email", "request", {"command": "send"})  # whole-command lines: not activity
        A("drive", "ok", {"command": "share", "request": "a" * 12})
        A("drive", "refused", {"command": "share", "reason": "x"})
        A("email", "attempt", {})
        A("email", "proposed", {"draft": "a" * 12}, "a" * 12, "to x@example.org: Hi")
        A("email", "approved", {"draft": "a" * 12, "action": "allow", "by": "42"}, "a" * 12)
        A("email", "sent", {"draft": "a" * 12}, "a" * 12)
        A("email", "sent", {}, None, "to friend@example.org: Lunch")  # an allowlisted send, no draft
        A("drive", "discarded", {"request": "b" * 12, "by_telegram": "42"}, "b" * 12)
        A("drive", "discarded", {"request": "c" * 12, "by": "agent"}, "c" * 12)
        A("app", "approval-refused", {"request": "d" * 12, "reason": "forged"}, "d" * 12)
        A("email", "sendas", {"mode": "me", "by": "42"}, None, "", {"from": "me@example.com"})
        got = [(e["source"], e["action"], e["outcome"], e["actor"]) for e in self.local()]
        self.assertEqual(got, [("email", "request", "proposed", "agent"), ("email", "allow", "approved", "owner"),
                               ("email", "send", "sent", "system"), ("email", "send", "sent", "agent"),
                               ("drive", "discard", "discarded", "owner"), ("drive", "discard", "discarded", "agent"),
                               ("app", "approve", "refused", "system"), ("sendas", "me", "done", "owner")])

    def test_shell_helper_records(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(activity.main(["record", "deploy", "rollback", "done", "system", "rolled back",
                                            "bundle=old"]), 0)
            self.assertEqual(activity.main(["nope"]), 2)
        (e,) = self.local()
        self.assertEqual((e["action"], e["outcome"], e["details"]), ("rollback", "done", {"bundle": "old"}))

    def test_shell_callers_use_valid_names(self):
        """ra-sleep's and agentctl's helper calls name a known source/action/outcome/actor."""
        sleep_src = (ROOT / "host/bin/ra-sleep").read_text()
        calls = [("power", action, outcome, "agent") for action, outcome in
                 re.findall(r'^\s*power_event (\w+) "?(\w+)"? ', sleep_src, re.M)]
        agentctl_src = (ROOT / "host/bin/agentctl").read_text()
        calls += re.findall(r'^\s*activity_record (?:--request-id "\$\w+" )?'
                            r'"?(\w+)"? "?(\w+)"? "?(\w+)"? "?(\w+)"? ', agentctl_src, re.M)
        self.assertGreaterEqual(len(calls), 6)
        for source, action, outcome, actor in calls:
            activity_event.make(source, action, outcome, None, actor)

    def deploy_sh_event(self, *args):
        """Run deploy.sh's record() Python (as the build does, with the schema from ACTIVITY_LIB)."""
        src = (ROOT / "terraform/modules/deployer/deploy.sh").read_text()
        code = re.search(r"out=\$\(python3 -I -c '\n(.*?)\n' \"\$1\"", src, re.S)[1]
        self.assertIn("activity_event.make(", code)
        env = dict(os.environ, ACTIVITY_LIB=str(ROOT / "terraform/modules/wake-bot/src"))
        p = subprocess.run(["python3", "-I", "-c", code, *args], capture_output=True, text=True, check=True, env=env)
        key, body = p.stdout.splitlines()
        self.assertRegex(key, r"^events/\d{4}/\d{2}/\d{2}/\d{6}-deploy-[0-9a-f]{8}\.json$")
        return json.loads(body)

    def test_deploy_sh_writes_a_valid_event(self):
        e = self.deploy_sh_event("failed", "0" * 40, "abc1234 failed while\tplanning", "planning", "1")
        self.assertIs(activity_event.check(e), e)
        self.assertEqual((e["source"], e["action"], e["outcome"], e["request_id"], e["details"]),
                         ("deploy", "result", "failed", "0" * 40, {"now": True, "stage": "planning"}))
        self.assertEqual(self.deploy_sh_event("done", "0" * 40, "abc1234 Fix", "", "0")["details"], {"now": False})

    def test_deploy_sh_uses_the_embedded_schema(self):
        """No hand-built event in the build: the buildspec writes activity_event.py where record() imports it."""
        d = ROOT / "terraform/modules/deployer"
        self.assertIn("cat >/tmp/activity/activity_event.py", (d / "deploy-scripts.sh.tftpl").read_text())
        self.assertIn('file("${path.module}/../wake-bot/src/activity_event.py")',
                      (d / "main.tf").read_text())
        self.assertNotIn('"v": 1', (d / "deploy.sh").read_text())

    def test_cli_request_id(self):
        with redirect_stderr(io.StringIO()):
            activity.main(["record", "--request-id", "f" * 40, "deploy", "update", "done", "system", "updated"])
            activity.main(["record", "--request-id", "", "deploy", "update", "done", "system", "laptop deploy"])
        self.assertEqual([e["request_id"] for e in self.local()], ["f" * 40, None])


class ReaderTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.base = os.path.join(self.dir, "activity")
        os.mkdir(self.base, 0o750)

    def write(self, day, *events, mode=0o644):
        p = os.path.join(self.base, f"{day}.jsonl")
        with open(p, "a") as f:
            for e in events:
                f.write((json.dumps(e) if isinstance(e, dict) else e) + "\n")
        os.chmod(p, mode)
        return p

    def test_since(self):
        self.assertEqual(activity.parse_since("2d", NOW), NOW - datetime.timedelta(days=2))
        self.assertEqual(activity.parse_since("90m", NOW), NOW - datetime.timedelta(minutes=90))
        self.assertEqual(activity.parse_since("2026-12-01", NOW), datetime.datetime(2026, 12, 1, 8, tzinfo=UTC))
        for bad in ("yesterday", "2d4h", "12/01"):
            with self.assertRaises(ValueError):
                activity.parse_since(bad, NOW)

    def test_local_time_never_utc(self):
        self.assertEqual(activity.local_time("2026-12-02T17:05:09Z"), "12/02 09:05 PST")
        self.assertEqual(activity.local_time("2026-07-01T17:05:09Z"), "07/01 10:05 PDT")
        line = activity.line(ev(subject="to x@example.org: Hi", reason=None, count=2))
        self.assertEqual(line, "12/02 09:05 PST · email send · approved · owner · a1b2c3d4e5f6 · "
                               "to x@example.org: Hi · count 2")
        self.assertNotIn("UTC", line)

    def test_untrusted_files_are_skipped(self):
        good = ev(ts="2026-12-02T17:00:00Z")
        self.write("2026-12-02", good, "garbage", json.dumps(dict(good, outcome="forged")))
        self.write("2026-12-01", ev(ts="2026-12-01T17:00:00Z"), mode=0o666)  # anyone could have written it
        problems = []
        got = activity.read_local(NOW - datetime.timedelta(days=3), self.base, os.geteuid(), problems, NOW)
        self.assertEqual(got, [good])
        self.assertEqual(len(problems), 1)
        self.assertIn("2026-12-01.jsonl", problems[0])
        problems = []
        self.assertEqual(activity.read_local(NOW - datetime.timedelta(days=3), self.base, os.geteuid() + 1,
                                             problems, NOW), [])
        self.assertIn("root-owned", problems[0])  # a directory someone else owns isn't read at all

    def test_merge_fills_subjects_and_report_is_newest_first(self):
        host = [ev("calendar", "request", "proposed", "0" * 12, "agent", 'add "Haircut"', "2026-12-02T16:00:00Z"),
                ev("calendar", "add", "done", "0" * 12, "system", "", "2026-12-02T16:10:00Z")]
        lam = [ev("calendar", "approve", "approved", "0" * 12, "owner", "", "2026-12-02T16:05:00Z"),
               ev("power", "wake", "started", None, "owner", "host was stopped", "2026-12-02T15:00:00Z")]
        merged = activity.merge(host, lam)
        self.assertEqual([e["ts"][11:16] for e in merged], ["15:00", "16:00", "16:05", "16:10"])
        self.assertTrue(all(e["subject"] for e in merged))
        text = activity.report(merged, 2, source=None, problems=["one half missing"])
        self.assertEqual(text.splitlines()[0][:16], "12/02 08:10 PST ")
        self.assertIn("(2 older; -n N or --since shows more)", text)
        self.assertTrue(text.endswith("⚠️ one half missing"))
        self.assertEqual(len(activity.report(merged, 50, source="power").splitlines()), 1)
        self.assertIn("nothing in the activity log", activity.report([], 5))

    def test_remote_half(self):
        s3 = FakeS3()
        for e in (ev(ts="2026-12-01T10:00:00Z"), ev(ts="2026-12-02T10:00:00Z")):
            s3.put(e)
        s3.objects["events/2026/12/02/999999-email-bad.json"] = b"{not json"
        s3.objects["events/2026/12/02/999998-email-forged.json"] = json.dumps(dict(ev(), v=9)).encode()
        problems = []
        got = activity.read_remote(s3, "b", datetime.datetime(2026, 12, 1, 12, tzinfo=UTC), problems, NOW)
        self.assertEqual([e["ts"] for e in got], ["2026-12-02T10:00:00Z"])
        self.assertEqual(problems, [])
        self.assertEqual(activity.read_remote(FakeS3(fail=True), "b", NOW, problems, NOW), [])
        self.assertIn("couldn't list", problems[0])

    def test_cli_merges_both_halves(self):
        tool = load_tool("activity")
        s3 = FakeS3()
        s3.put(ev("deploy", "deploy", "started", "f" * 40, "owner", "fffffff", "2026-12-02T16:59:00Z", now=False))
        self.write("2026-12-02", ev("power", "sleep", "started", None, "agent", "power off", "2026-12-02T17:00:00Z"))
        out = io.StringIO()
        with (mock.patch.object(activity, "ACTIVITY_DIR", self.base),
              mock.patch.object(tool.host_config, "aws_client", return_value=s3),
              mock.patch.object(tool.host_config, "owner_tz_name", return_value="Asia/Tokyo"),
              redirect_stdout(out)):
            code = tool.main(["--since", "1d"], cfg={"activity_bucket": "b", "timezone": "America/Los_Angeles"},
                             now=NOW)
        self.assertEqual(code, 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[0], "12/03 02:00 JST · power sleep · started · agent · power off")
        self.assertTrue(lines[1].startswith("12/03 01:59 JST · deploy deploy · started · owner · " + "f" * 40))
        with redirect_stderr(io.StringIO()):
            self.assertEqual(tool.main(["--since", "soon"], cfg={}, now=NOW), 2)
            with self.assertRaises(SystemExit):
                tool.main(["--source", "nope"], cfg={})

    def test_cli_pr_filter_includes_its_jobs(self):
        """--repo NAME --pr N: the PR's facts, Subscription events, and every line of a job linked to it (a job_pr
        fact or a job line naming the PR), also those that don't name the PR themselves."""
        from ra_common import loop_events
        tool = load_tool("activity")
        head = "a" * 40

        def fact(kind, ts, pr=7, rid=None, **fields):
            fields = dict(fields, repo="r", pr=pr)
            fid = loop_events.fact_id(kind, "r", pr, fields.get("head"), rid, fields.get("round"))
            details = loop_events.fact_details(fields, fid, {"repo": "r"} if rid else None, None)
            return activity_event.make("job" if rid else "github", kind, "done", rid, "system", f"r #{pr}", details,
                                       ts=ts)

        self.write("2026-12-02",
                   fact("pr_push", "2026-12-02T16:00:00Z", head=head),
                   fact("pr_push", "2026-12-02T16:01:00Z", pr=8, head=head),  # another PR
                   fact("job_pr", "2026-12-02T16:02:00Z", rid="abc123"),
                   activity_event.make("job", "start", "started", "abc123", "system", "r", {"repo": "r"},
                                       ts="2026-12-02T16:03:00Z"),  # names no PR: linked by job_pr
                   fact("dev_completed", "2026-12-02T16:04:00Z", rid="abc123", head=head),
                   activity_event.make("job", "start", "started", "zzz999", "system", "r", {"repo": "r"},
                                       ts="2026-12-02T16:05:00Z"),  # an unlinked job
                   activity_event.make("github", "pr_event", "sent", "0a1b2c3d", "system", "push on #7 in r",
                                       {"event": "push", "repo": "r", "pr": 7}, ts="2026-12-02T16:06:00Z"),
                   ev(ts="2026-12-02T16:07:00Z"))
        out = io.StringIO()
        with (mock.patch.object(activity, "ACTIVITY_DIR", self.base),
              mock.patch.object(tool.host_config, "owner_tz_name", return_value="UTC"), redirect_stdout(out)):
            self.assertEqual(tool.main(["--since", "1d", "--repo", "r", "--pr", "7"], cfg={}, now=NOW), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual([line.split(" · ")[1] for line in lines if " · " in line],
                         ["github pr_event", "job dev_completed", "job start", "job job_pr", "github pr_push"])
        with redirect_stderr(io.StringIO()):
            self.assertEqual(tool.main(["--pr", "7"], cfg={}, now=NOW), 2)


class FakeS3:
    def __init__(self, fail=False):
        self.objects, self.fail, self.puts = {}, fail, []

    def put(self, e):
        self.objects[activity_event.object_key(e, os.urandom(4).hex())] = json.dumps(e).encode()

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        if self.fail:
            raise OSError("no network")
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        start = int(ContinuationToken or 0)
        page = keys[start:start + 2]  # small pages: pagination is exercised
        more = start + 2 < len(keys)
        return {"Contents": [{"Key": k} for k in page], "IsTruncated": more,
                **({"NextContinuationToken": str(start + 2)} if more else {})}

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, **kw):
        self.puts.append(kw)


# ---- Lambda ---------------------------------------------------------------------------------------

def tap(data, user=99, text="t", markup=None):
    return {"id": "q", "from": {"id": user}, "data": data,
            "message": {"message_id": 5, "date": 0, "chat": {"id": 42}, "text": text,
                        "reply_markup": markup or {"inline_keyboard": [[{"text": "x", "callback_data": data}]]}}}


# One sample tap per CALLBACKS prefix (a user who isn't allowlisted: every handler must record its refusal).
# A new prefix in handler.CALLBACKS fails test_every_prefix_has_a_sample until it gets one here.
SAMPLES = {
    "chat": "chat:retry:ab12cd",
    "joblease": "joblease:lease:ab12cd",
    "gcard": "gcard:0123456789ab:usage",
    "todo": "todo:clear:0123456789ab",
    "deploy": f"deploy:{'a' * 40}:{'A' * 12}",
    "email": f"email:s:{'a' * 12}:{'b' * 32}",
    "sendas": "sendas:me",
    "peer": f"peer:p:{'a' * 12}:{'b' * 32}",
    "drive": f"drive:s:{'a' * 12}:{'b' * 32}",
    "app": f"app:a:{'a' * 12}:{'b' * 32}",
    "calendar": f"calendar:a:{'a' * 12}:{'b' * 32}",
    "repo": f"repo:c:{'a' * 12}:{'b' * 32}",
    "homeline": f"homeline:a:{'a' * 12}:{'b' * 32}",
    "settings": f"settings:a:{'a' * 32}:{'b' * 12}",
    "routes": f"routes:a:{'a' * 12}:{'b' * 32}",
    "task": "task:on:t1a2b",
}


class LambdaBase(unittest.TestCase):
    def setUp(self):
        global h, telegram_bot
        import handler as h
        import telegram_bot
        import telegram_cards
        self.tg, self.pushed = [], []
        support.LAMBDA_ACTIVITY.clear()
        patches = [(telegram_bot, "telegram_api", lambda method, **kw: self.tg.append((method, kw)) or
                    {"ok": True, "result": {"message_id": len(self.tg)} if method == "sendMessage" else True}),
                   (h, "ALLOWED_USER_IDS", {OWNER}), (h, "CHAT_QUEUE_URL", "q"),
                   (h, "send_to_bridge", self.pushed.append),
                   (h, "queue_for_bridge", lambda body: None),
                   (h, "wake_for_bridge", lambda origin=None: None),
                   (telegram_cards, "webhook_secret_now", lambda: "s")]
        for mod, k, v in patches:
            p = mock.patch.object(mod, k, v)
            p.start()
            self.addCleanup(p.stop)

    def events(self, source=None):
        return [e for e in support.LAMBDA_ACTIVITY if source is None or e["source"] == source]


class QueuedWakeTest(unittest.TestCase):
    def setUp(self):
        import handler
        self.h = handler
        self.events = []
        self.ec2 = mock.Mock()
        for target, name, value in ((lambda_activity, "write", self.events.append),
                                    (handler, "ec2", self.ec2),
                                    (handler, "send_to_bridge", mock.Mock())):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_queued_start_and_failure(self):
        state = {"State": {"Name": "stopped"}}
        with mock.patch.object(self.h, "instance", return_value=state):
            self.h.queue_for_bridge({"chat_id": 42, "trace_id": "t_12345678"})
            self.ec2.start_instances.side_effect = OSError("private details")
            with self.assertRaises(OSError):
                self.h.ensure_running()
        started, failed = self.events
        self.assertEqual((started["source"], started["action"], started["actor"], started["outcome"]),
                         ("power", "wake", "system", "started"))
        self.assertEqual(started["details"], {"via": "queue", "trace_id": started["request_id"],
                                              "origin_trace_id": "t_12345678"})
        self.assertNotEqual(started["request_id"], "t_12345678")
        self.assertEqual((failed["outcome"], failed["details"]["via"], failed["details"]["reason"]),
                         ("failed", "schedule", "start_failed"))
        self.assertNotIn("origin_trace_id", failed["details"])

    def test_async_handoff_carries_the_same_id_through_the_wait(self):
        states = [{"State": {"Name": state}} for state in ("stopping", "stopping", "stopped")]
        with mock.patch.object(self.h, "instance", side_effect=states), \
                mock.patch.object(self.h, "invoke_self") as invoke:
            self.h.wake_for_bridge("t_abcdef12")
            self.ec2.start_instances.assert_not_called()
            self.h.handler(invoke.call_args.args[0], None)
        self.ec2.get_waiter.return_value.wait.assert_called_once()
        self.ec2.start_instances.assert_called_once()
        self.assertEqual([e["action"] for e in self.events], ["wake_wait", "wake"])
        self.assertEqual(len({e["request_id"] for e in self.events}), 1)
        self.assertEqual({e["details"]["origin_trace_id"] for e in self.events}, {"t_abcdef12"})

    def test_invalid_origin_is_dropped(self):
        with mock.patch.object(self.h, "instance", return_value={"State": {"Name": "stopped"}}):
            self.h.wake_for_bridge("not a trace id")
        event, = self.events
        self.assertNotIn("origin_trace_id", event["details"])

    def test_scheduled_task_wake_links_the_fire(self):
        import eventbridge_schedules
        import tasks
        task = {"id": "t1a2b", "chat_id": 42, "prompt": "p"}
        with mock.patch.object(tasks, "fired", return_value=((object(), task, None), None)), \
                mock.patch.object(tasks.task_settings, "effective", return_value={}), \
                mock.patch.object(tasks, "after_fire"), mock.patch.object(eventbridge_schedules, "migrate_one_time"), \
                mock.patch.object(self.h, "instance", return_value={"State": {"Name": "stopped"}}):
            self.h.handle_scheduled({"id": "t1a2b"})
        fire, wake = self.events
        self.assertEqual((fire["action"], wake["action"]), ("fire", "wake"))
        self.assertEqual(wake["details"]["origin_trace_id"], fire["details"]["trace_id"])
        self.assertNotEqual(wake["request_id"], fire["details"]["trace_id"])

    def test_unstartable_state_is_refused(self):
        with mock.patch.object(self.h, "instance", return_value={"State": {"Name": "terminated"}}):
            self.h.wake_for_bridge()
        self.ec2.start_instances.assert_not_called()
        event, = self.events
        self.assertEqual((event["outcome"], event["details"]["reason"]), ("refused", "state_unstartable"))


class PushTest(LambdaBase):
    """activity.push(): the decisions the agent's conversation must know also go to the bridge at once."""

    def test_pushed_sources_go_to_the_bridge_others_do_not(self):
        with redirect_stdout(io.StringIO()):
            lambda_activity.record("task", "confirm", "confirmed", "t3619", "owner", "One time: 20:40")
            lambda_activity.record("email", "send", "approved", "d1", "owner", "")
            lambda_activity.record("power", "wake", "started")
        got, = self.pushed
        self.assertEqual(set(got), {"activity_event"})
        self.assertEqual(got["activity_event"], self.events("task")[0], "the same event the bucket gets")
        self.assertEqual(lambda_activity.PUSHED, ("task", "followup", "repo", "deploy", "job"))

    def test_a_task_confirm_tap_is_pushed_and_a_queue_error_breaks_nothing(self):
        with redirect_stdout(io.StringIO()):
            telegram_bot.handle_callback_query(tap(SAMPLES["task"]), {"x-telegram-bot-api-secret-token": "s"})
        self.assertTrue(self.pushed and all(p["activity_event"]["source"] == "task" for p in self.pushed))
        with mock.patch.object(h, "send_to_bridge", mock.Mock(side_effect=RuntimeError("queue down"))), \
                redirect_stdout(io.StringIO()) as out:
            self.assertIsNotNone(lambda_activity.record("job", "ignore", "discarded", "c1", "owner", "card"))
        self.assertIn("couldn't push", out.getvalue())

    def test_no_chat_queue_no_push(self):
        with mock.patch.object(h, "CHAT_QUEUE_URL", ""), redirect_stdout(io.StringIO()):
            lambda_activity.record("task", "cancel", "cancelled", "t1", "owner", "")
        self.assertEqual(self.pushed, [])


class CallbackTest(LambdaBase):
    def test_refused_peer_tap_reaches_bridge_trace(self):
        from chat import chat_decisions

        telegram_bot.handle_callback_query(tap(SAMPLES["peer"]), {"x-telegram-bot-api-secret-token": "s"})
        (body,) = self.pushed
        with mock.patch.object(chat_decisions.tracing, "write_action") as traced:
            chat_decisions.receive(mock.Mock(owner=OWNER), body)
        self.assertEqual(traced.call_args.args[:3], ("bridge", "peer.tap", "refused"))
        self.assertEqual(traced.call_args.kwargs["button"], "process")

    def test_every_prefix_has_a_sample(self):
        self.assertEqual(set(SAMPLES), set(h.CALLBACKS))

    def test_every_prefix_records_its_own_events(self):
        for prefix, data in SAMPLES.items():
            support.LAMBDA_ACTIVITY.clear()
            with self.subTest(prefix=prefix), redirect_stdout(io.StringIO()):
                telegram_bot.handle_callback_query(tap(data), {"x-telegram-bot-api-secret-token": "s"})
                source = h.CALLBACKS[prefix][1]
                got = self.events()
                self.assertTrue(got, "no activity recorded")
                self.assertTrue(all(e["action"] != "tap" or e["outcome"] == "refused" for e in got),
                                f"only the fallback event: {got}")
                self.assertEqual({e["source"] for e in got}, {source})
                self.assertEqual([e["outcome"] for e in got], ["refused"])
                self.assertEqual([e["actor"] for e in got], ["system"])  # not the owner's tap

    def test_a_handler_that_records_nothing_gets_the_fallback(self):
        quiet = {"chat": (lambda tap: h.http(200, "ok"), "chat")}
        with mock.patch.dict(h.CALLBACKS, quiet):
            telegram_bot.handle_callback_query(tap("chat:retry:ab12cd", user=42), {})
        (e,) = self.events()
        self.assertEqual((e["source"], e["action"], e["outcome"], e["actor"], e["details"]),
                         ("chat", "tap", "noop", "owner", {"prefix": "chat"}))

    def test_unknown_prefix_goes_to_tasks_and_is_refused(self):
        with redirect_stdout(io.StringIO()):
            telegram_bot.handle_callback_query(tap("weird:1", user=42), {})
        (e,) = self.events()
        self.assertEqual((e["source"], e["outcome"]), ("task", "refused"))

    def test_owner_taps(self):
        import email_approval
        with mock.patch.object(email_approval, "approval_key", lambda: b"k" * 32), redirect_stdout(io.StringIO()):
            for data, label in ((f"email:d:{'a' * 12}:{'b' * 32}", "Discard"),
                                (f"drive:s:{'c' * 12}:{'b' * 32}", "Share")):
                telegram_bot.handle_callback_query(tap(data, 42, markup=support.approval_markup(data)),
                                        {"x-telegram-bot-api-secret-token": "s"})
            telegram_bot.handle_callback_query(tap("chat:retry:ab12cd", 42, "🛠 Job ab12cd failed · Fix it\n\nWhy: …",
                                        support.approval_markup("chat:retry:ab12cd", "Retry")), {})
        got = [(e["source"], e["action"], e["outcome"], e["request_id"], e["actor"]) for e in self.events()]
        self.assertEqual(got, [("email", "discard", "discarded", "a" * 12, "owner"),
                               ("email", "dispatch", "done", "a" * 12, "system"),
                               ("drive", "share", "approved", "c" * 12, "owner"),
                               ("drive", "dispatch", "done", "c" * 12, "system"),
                               ("chat", "retry_job", "started", "ab12cd", "owner")])

    def test_chat_taps_are_recorded_after_the_queue_has_them(self):
        """Not "done" before the send: a tap the queue refused is "failed", and its buttons stay."""
        sent = []

        def broken(body):
            raise OSError("SQS down")

        data = "chat:retry:ab12cd"
        card = ("🛠 Job ab12cd failed · Fix it\n\nWhy: …", support.approval_markup(data, "Retry"))
        with mock.patch.object(h, "queue_for_bridge", broken), redirect_stdout(io.StringIO()):
            r = telegram_bot.handle_callback_query(tap(data, 42, *card), {})
        self.assertEqual(r["body"], "ok")  # a toast only: the card and its Retry stay
        with mock.patch.object(h, "queue_for_bridge", lambda body: sent.append(body)):
            telegram_bot.handle_callback_query(tap(data, 42, *card), {})
        got = [(e["action"], e["outcome"], e["details"].get("reason")) for e in self.events("chat")]
        self.assertEqual(got, [("retry_job", "failed", "OSError"), ("retry_job", "started", None)])
        self.assertEqual(len(sent), 1)

    def test_subscription_revoke_waits_for_the_owner_and_the_queue(self):
        data = "chat:subrevoke:0123abcd"
        card = ("📡 PR subscription 0123abcd\nNote: private", support.approval_markup(data, "Revoke"))
        with mock.patch.dict(os.environ, ALLOWED_USER_IDS="42,77"), mock.patch.object(h, "ALLOWED_USER_IDS", {"42", "77"}):
            self.assertEqual(telegram_bot.handle_callback_query(tap(data, 77, *card), {})["body"], "ok")
        with (mock.patch.dict(os.environ, ALLOWED_USER_IDS="42"),
              mock.patch.object(h, "send_to_bridge", side_effect=OSError), redirect_stdout(io.StringIO())):
            self.assertEqual(telegram_bot.handle_callback_query(tap(data, 42, *card), {})["body"], "ok")
        self.assertFalse(self.pushed)
        denied, failed = self.events("chat")
        self.assertEqual((denied["action"], denied["outcome"], denied["details"]["reason"]),
                         ("revoke_pr_sub", "refused", "not_allowed"))
        self.assertTrue(denied["details"]["trace_id"])
        self.assertEqual((failed["action"], failed["outcome"], failed["request_id"]),
                         ("revoke_pr_sub", "failed", "0123abcd"))
        self.assertEqual(failed["details"]["reason"], "OSError")
        self.assertTrue(failed["details"]["trace_id"])
        self.assertNotIn("private", json.dumps(self.events()))
        self.assertIn("Try again", self.tg[-1][1]["text"])

    def test_owner_job_release_checks_the_card_and_records_dispatch(self):
        for kind, title, action in (("lease", "⚠️ Job ab12cd done with findings", "release_lease"),
                                    ("after", "🛠 Job ab12cd dependencies", "release_dependencies")):
            with self.subTest(kind=kind):
                data = f"joblease:{kind}:ab12cd"
                markup = support.approval_markup(data, "Release")
                with mock.patch.object(h, "queue_for_bridge") as queue:
                    telegram_bot.handle_callback_query(tap(data, 42, "🛠 Job zz12cd lease", markup), {})
                    queue.assert_not_called()
                    telegram_bot.handle_callback_query(tap(data, 42, title, markup), {})
                (body,) = queue.call_args.args
                self.assertEqual((body["command"], body["token"], body["release_kind"]),
                                 ("release_job", "ab12cd", kind))
                rejected, accepted = self.events("job")[-2:]
                self.assertEqual((rejected["action"], rejected["outcome"]), (action, "refused"))
                self.assertEqual((accepted["action"], accepted["outcome"], accepted["request_id"], accepted["actor"]),
                                 (action, "started", "ab12cd", "owner"))
                self.assertEqual(accepted["details"]["trace_id"], body["trace_id"])

    def test_handle_telegram_routes_every_tap_through_the_table(self):
        src = (ROOT / "terraform/modules/wake-bot/src/telegram_bot.py").read_text()
        webhook = src[src.index("def handle_telegram("):src.index("def check_webhook_once(")]
        self.assertIn("return handle_callback_query(", webhook)
        adapter = src[src.index("def handle_callback_query("):src.index("def handle_telegram(")]
        self.assertIn("return h.handle_tap(", adapter)
        self.assertNotIn("startswith(", adapter)
        src = (ROOT / "terraform/modules/wake-bot/src/handler.py").read_text()
        body = src[src.index("def handle_tap("):src.index("def queue_group_event(")]
        self.assertIn("CALLBACKS.get(tap.kind", body)
        self.assertNotIn("startswith(", body)


class CommandTest(LambdaBase):
    def test_wake_and_sleep(self):
        state = {"v": "stopped"}
        ec2 = types.SimpleNamespace(
            describe_instances=lambda InstanceIds: {"Reservations": [{"Instances": [{"State": {"Name": state["v"]}}]}]},
            start_instances=lambda InstanceIds: state.update(v="pending"),
            stop_instances=lambda InstanceIds: state.update(v="stopping"))
        with mock.patch.object(h, "ec2", ec2), mock.patch.object(h, "invoke_self", lambda payload: None):
            h.cmd_wake("/wake", 42, OWNER)
            h.cmd_wake("/wake", 42, OWNER)
            state["v"] = "running"
            h.cmd_sleep("/sleep", 42, OWNER)
            h.do_sleep("shortcut")
        got = [(e["action"], e["outcome"], e["details"]["via"]) for e in self.events("power")]
        self.assertEqual(got, [("wake", "started", "telegram"), ("wake", "noop", "telegram"),
                               ("sleep", "started", "telegram"), ("sleep", "noop", "shortcut")])

    def test_task_commands(self):
        import eventbridge_schedules
        import tasks
        import test_wake_bot_tasks as twt
        sched = twt.FakeScheduler()
        with mock.patch.object(eventbridge_schedules, "sched", sched), mock.patch.object(tasks, "TZ_NAME", "America/Los_Angeles"), \
                mock.patch.object(tasks, "now_local", lambda: twt.NOW):
            tasks.handle_command("at", "/at in 2h: check the hotel", 42, OWNER)
            tid = next(iter(sched.schedules))
            tasks.handle_command("cancel", f"/cancel {tid}", 42, OWNER)
            tasks.handle_command("cancel", "/cancel t0000", 42, OWNER)
            tasks.handle_command("every", "/every day 09:00: summary", 42, OWNER)
        got = [(e["action"], e["outcome"]) for e in self.events("task")]
        self.assertEqual(got, [("at", "done"), ("cancel_intent", "done"), ("cancel", "cancelled"),
                               ("cancel", "noop"), ("every", "done")])
        self.assertEqual([e["request_id"] for e in self.events("task")[1:3]], [tid, tid])

    def test_task_taps_and_agent_requests(self):
        import eventbridge_schedules
        import tasks
        import test_wake_bot_tasks as twt
        sched = twt.FakeScheduler()
        with mock.patch.object(eventbridge_schedules, "sched", sched), mock.patch.object(tasks, "TZ_NAME", "America/Los_Angeles"), \
                mock.patch.object(tasks, "now_local", lambda: twt.NOW), \
                mock.patch.object(tasks.email_approval, "approval_key", lambda: support.SIGN_KEY):
            r = tasks.handle_request(support.signed_task({"action": "create", "chat_id": 42, "user_id": OWNER,
                                                          "prompt": "p", "summary": "Daily digest",
                                                          "schedule": "cron(0 9 * * ? *)"}, None,
                                                         twt.NOW.timestamp()))
            telegram_bot.handle_callback_query(tap(f"task:del:{r['id']}", 42), {})
            telegram_bot.handle_callback_query(tap(f"task:del:{r['id']}", 42), {})
            tasks.handle_request({"action": "cancel", "id": "t0000"})
        got = [(e["action"], e["outcome"], e["actor"], e["subject"]) for e in self.events("task")]
        self.assertEqual(got, [("create", "proposed", "agent", "Daily digest"),
                               ("cancel_intent", "done", "owner", "Daily digest"),
                               ("cancel", "cancelled", "owner", "Daily digest"),
                               ("cancel", "noop", "owner", ""), ("cancel", "noop", "agent", "")])

    def test_sendas_menu(self):
        import email_approval
        with mock.patch.object(h, "CHAT_QUEUE_URL", ""):
            email_approval.cmd_sendas("/sendas", 42, OWNER)
        (e,) = self.events("sendas")
        self.assertEqual((e["action"], e["outcome"], e["actor"]), ("menu", "done", "owner"))

    def test_deploy_start_and_busy(self):
        import deploy

        class Busy(Exception):
            response = {"Error": {"Code": "AccountLimitExceededException"}}

        calls = []

        def start_build(**kw):
            calls.append(kw)
            if len(calls) > 1:
                raise Busy()

        cb = types.SimpleNamespace(start_build=start_build)
        with mock.patch.object(deploy, "DEPLOY_PROJECT", "p"), mock.patch.object(deploy, "DEPLOY_REPO", ""), \
                mock.patch.object(deploy.boto3, "client", lambda name: cb, create=True):
            deploy.do_deploy("/deploy abc1234 now", 42)
            deploy.do_deploy("/deploy abc1234", 42)
        got = [(e["action"], e["outcome"], e["request_id"], e["details"]) for e in self.events("deploy")]
        # no GitHub to ask (DEPLOY_REPO unset): the short SHA as typed, and the event says so
        self.assertEqual(got, [("deploy", "started", "abc1234", {"now": True, "via": "command", "resolved": False}),
                               ("deploy", "refused", "abc1234",
                                {"now": False, "via": "command", "reason": "a deploy is already running",
                                 "resolved": False})])

    def test_one_deploy_one_request_id(self):
        """/deploy <short> (Lambda), the build's result (deploy.sh) and the host's update (agentctl, via
        RA_DEPLOY_SHA) all carry the full SHA, so merge() and chat_decisions fold them into one request."""
        import deploy
        full = "abc1234" + "e" * 33
        builds = []
        cb = types.SimpleNamespace(start_build=lambda **kw: builds.append(kw))
        with mock.patch.object(deploy, "DEPLOY_PROJECT", "p"), mock.patch.object(deploy, "DEPLOY_REPO", "o/r"), \
                mock.patch.object(deploy, "github_token", lambda: "tok"), \
                mock.patch.object(deploy, "github_get", lambda path, token: {"sha": full}), \
                mock.patch.object(deploy.boto3, "client", lambda name: cb, create=True):
            deploy.do_deploy("/deploy abc1234", 42)
        (start,) = self.events("deploy")
        self.assertEqual(start["request_id"], full)
        self.assertEqual({v["name"]: v["value"] for v in builds[0]["environmentVariablesOverride"]}["SHA"], full)
        result = WritersTest.deploy_sh_event(self, "done", full, "abc1234 Fix it", "", "0")
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        with mock.patch.object(activity, "ACTIVITY_DIR", os.path.join(tmp, "a")), redirect_stderr(io.StringIO()):
            activity.main(["record", "--request-id", full, "deploy", "update", "done", "system", "host updated"])
            (update,) = activity.read_local(activity.parse_since("1d"))
        self.assertEqual({start["request_id"], result["request_id"], update["request_id"]}, {full})
        # the host passes it on: deploy.sh sets RA_DEPLOY_SHA, agentctl turns it into --request-id
        self.assertIn('cmd="RA_DEPLOY_SHA=$full agentctl update"', (ROOT / "terraform/modules/deployer/deploy.sh")
                      .read_text())
        self.assertCountEqual(re.findall(r'activity_record --request-id "\$rid" deploy (update|rollback) ',
                                        (ROOT / "host/bin/agentctl").read_text()),
                              ["update", "update", "rollback", "rollback"])


class BridgeCommandTest(LambdaBase):
    """The bridge's commands that change something are recorded by the Lambda (the bridge runs as the agent,
    which may never write the log), once the queue has them; metadata only."""

    def send(self, text, reply=False):
        msg = {"message_id": 9, "date": 0, "chat": {"id": 42}, "from": {"id": int(OWNER)}, "text": text}
        if reply:
            msg["reply_to_message"] = {"message_id": 3, "from": {"id": 1, "is_bot": True}, "text": "earlier"}
        with mock.patch.object(h, "matches_secret", lambda *a: True), mock.patch.object(telegram_bot, "check_webhook_once",
                                                                                         lambda: None):
            return telegram_bot.handle_telegram({"body": json.dumps({"update_id": 10, "message": msg})}, {})

    def test_mail_commands_record_only_metadata(self):
        import email_approval

        with mock.patch.object(email_approval, "approval_key", lambda: support.SIGN_KEY):
            self.send("/mailchat here")
            self.send("/mailchat off")
            self.send("/peer off muse")
        self.assertEqual([(e["source"], e["action"], e["outcome"]) for e in self.events()],
                         [("chat", "mailchat", "started"), ("chat", "mailchat", "started"),
                          ("peer", "off", "started")])

    def test_mailchat_carries_the_update_id_for_ordering(self):
        queued = []
        with mock.patch.object(h, "queue_for_bridge", lambda body: queued.append(body)):
            self.send("/mailchat off")
            self.send("/new hello")
        self.assertEqual((queued[0]["update_id"], queued[0]["date"]), (10, 0))
        self.assertNotIn("update_id", queued[1], "only /mailchat needs it")

    def test_state_changing_commands(self):
        queued = []
        with mock.patch.object(h, "queue_for_bridge", lambda body: queued.append(body)):
            self.send("/new codex alt book the hotel please")
            self.send("/stopjob AB12CD")
            self.send("/here what about Friday?", reply=True)
            self.send("/chats 2")
            self.send("/agent")
            for quiet in ("/where", "/jobs", "/job ab12cd", "/chats"):
                self.send(quiet)
        self.assertEqual(len(queued), 9, "every command still goes to the bridge")
        events = self.events()
        for event, body in zip(events, queued):
            self.assertRegex(body["trace_id"], r"^t_[0-9a-f]{16}$")
            self.assertEqual(event["details"]["trace_id"], body["trace_id"])
        got = [(e["action"], e["outcome"], e["request_id"], e["actor"],
                {k: v for k, v in e["details"].items() if k != "trace_id"}) for e in events]
        self.assertEqual(got, [
            ("new", "started", None, "owner", {"args": True, "reply": False}),
            ("stopjob", "started", "ab12cd", "owner", {"args": True}),
            ("here", "started", None, "owner", {"with_message": True, "reply": True}),
            ("go", "started", None, "owner", {"pick": "2"}),
            ("agent", "noop", None, "owner", {}),
        ])
        self.assertEqual({e["source"] for e in self.events()}, {"chat"})
        raw = json.dumps(self.events())
        for text in ("hotel", "Friday", "codex"):
            self.assertNotIn(text, raw, "never the message text")

    def test_a_command_the_queue_refused_is_failed(self):
        def broken(body):
            raise OSError("SQS down")

        with mock.patch.object(h, "queue_for_bridge", broken), self.assertRaises(OSError):
            self.send("/new")  # handler() answers Telegram 200 "error"; the log says it failed
        (e,) = self.events()
        self.assertEqual((e["action"], e["outcome"], e["details"]["reason"]), ("new", "failed", "OSError"))


class RepoDiscardTest(LambdaBase):
    def test_the_hosts_discard_is_recorded(self):
        import repo_create
        store = {"abcdefabcdef": {"id": "abcdefabcdef", "owner": "o", "name": "notes"}}
        with mock.patch.object(repo_create, "proposals_path", lambda: "p"), \
                mock.patch.object(repo_create, "load", lambda pid: store.get(pid)), \
                mock.patch.object(repo_create, "take", lambda pid: store.pop(pid, None) is not None), \
                redirect_stdout(io.StringIO()):
            self.assertTrue(repo_create.handle_discard({"id": "abcdefabcdef"})["ok"])
            self.assertFalse(repo_create.handle_discard({"id": "abcdefabcdef"})["ok"])
            self.assertFalse(repo_create.handle_discard({"id": "../x"})["ok"])
        got = [(e["action"], e["outcome"], e["request_id"], e["actor"], e["subject"]) for e in self.events("repo")]
        self.assertEqual(got, [("discard", "discarded", "abcdefabcdef", "agent", "o/notes"),
                               ("discard", "noop", "abcdefabcdef", "agent", ""),
                               ("discard", "refused", None, "agent", "bad repo_discard")])


# ---- ra-repo --history ------------------------------------------------------------------------------

class RepoHistoryTest(unittest.TestCase):
    def setUp(self):
        self.rr = load_tool("ra-repo")
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.s3 = FakeS3()
        for target, value in (("SECRETS_DIR", str(self.tmp / "secrets")), ("is_root", lambda: True),
                              ("s3_client", lambda: (self.s3, "b"))):
            p = mock.patch.object(self.rr, target, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(activity, "ACTIVITY_DIR", str(self.tmp / "activity"))
        p.start()
        self.addCleanup(p.stop)

    def run_rr(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = self.rr.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_history_folds_host_and_lambda_events(self):
        now = datetime.datetime.now(UTC)

        def ts(minutes):
            return (now - datetime.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")

        a, b, c, d = "a" * 12, "b" * 12, "c" * 12, "d" * 12
        for rid, name in ((a, "notes"), (b, "old"), (c, "gone"), (d, "wait")):
            activity.write_local(activity_event.make("repo", "request", "proposed", rid, "agent", f"me/{name}",
                                                     {"expires": "2026-12-03 09:00 PST"}, ts(50)))
        activity.write_local(activity_event.make("repo", "clone", "done", a, "system", "me/notes",
                                                 {"workspace": "~/workspace/notes"}, ts(10)))
        activity.write_local(activity_event.make("repo", "discard", "discarded", c, "agent", "", None, ts(30)))
        for e in (activity_event.make("repo", "create", "done", a, "owner", "me/notes", None, ts(20)),
                  activity_event.make("repo", "create", "failed", b, "owner", "me/old", {"reason": "name taken"},
                                      ts(20)),
                  activity_event.make("repo", "create", "refused", b, "owner", "", {"reason": "already used"},
                                      ts(15)),
                  activity_event.make("repo", "create", "refused", d, "owner", "", {"reason": "not its message"},
                                      ts(15))):
            self.s3.put(e)
        code, out, err = self.run_rr("--history")
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertEqual(lines[0], "Newest first:")
        by_id = {line.split(" · ")[0]: line for line in lines[1:]}
        self.assertIn(" · created · ", by_id[a])
        self.assertIn("repo me/notes", by_id[a])
        self.assertIn("result cloned into ~/workspace/notes", by_id[a])
        self.assertIn(" · failed · ", by_id[b])  # a later refused tap doesn't overwrite it
        self.assertIn("reason name taken", by_id[b])
        self.assertIn(" · discarded · ", by_id[c])
        self.assertIn("by agent (--discard)", by_id[c])
        self.assertIn(" · refused · ", by_id[d])
        self.assertNotIn("UTC", out)
        code, out, _ = self.run_rr("--status", a)
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(f"Request {a}\nStatus: created\n"), out)
        code, _, err = self.run_rr("--status", "nope")
        self.assertEqual(code, 3)

    def test_expired_requests_are_recorded(self):
        os.makedirs(self.tmp / "secrets" / "repo-pending", mode=0o700)
        rid = "e" * 12
        self.rr.write_request({"id": rid, "owner": "me", "name": "late", "description": "", "created": 1,
                               "expires": 2})
        code, out, err = self.run_rr("--history")
        self.assertEqual(code, 0, err)
        self.assertIn("(no repo requests", out)  # its "requested" line predates the log: no entry to fold into
        (e,) = activity.read_local(activity.parse_since("1h"))
        self.assertEqual((e["action"], e["outcome"], e["request_id"], e["subject"]), ("expire", "expired", rid, "me/late"))


# ---- Terraform: the host can read the activity bucket, never write it ------------------------------------

class PolicyTest(unittest.TestCase):
    WRITES = ("s3:PutObject", "s3:DeleteObject")

    def statements(self, path):
        src = (ROOT / path).read_text()
        return re.findall(r"statement \{(.*?)\n  \}", src, re.S)

    def test_host_role_only_lists_and_reads(self):
        host = (ROOT / "terraform/modules/wake-bot/activity.tf").read_text()
        doc = host[host.index('data "aws_iam_policy_document" "host_activity"'):]
        doc = doc[:doc.index('resource "aws_iam_role_policy" "host_activity"')]
        for st in re.findall(r"statement \{(.*?)\n  \}", doc, re.S):
            actions = set(re.findall(r'"(s3:[A-Z][A-Za-z*]*)"', st))
            if 'effect = "Deny"' in st.replace("  ", " ").replace("effect    =", "effect ="):
                self.assertTrue(set(self.WRITES) <= actions)
            else:
                self.assertTrue(actions <= {"s3:ListBucket", "s3:GetObject"}, actions)
        self.assertIn('"DenyWritingActivity"', doc)
        self.assertIn('role   = var.host_role_name', host)

    def test_no_other_host_policy_writes_s3(self):
        for tf in ("terraform/modules/agent-host/iam.tf", "terraform/modules/wake-bot/chat.tf"):
            src = (ROOT / tf).read_text()
            self.assertNotIn("s3:Put", src)
            self.assertNotIn("s3:Delete", src)
            self.assertNotIn("s3:*", src)

    def test_bot_puts_events_only(self):
        iam = (ROOT / "terraform/modules/wake-bot/iam.tf").read_text()
        st = re.search(r'sid\s+=\s+"RecordActivity"(.*?)\n  \}', iam, re.S)[1]
        self.assertEqual(re.findall(r'"(s3:[A-Za-z*]+)"', st), ["s3:PutObject"])
        self.assertIn('/events/*"]', st)

    def test_boundary_lets_only_the_bot_put(self):
        b = (ROOT / "terraform/modules/deployer/boundary.tf").read_text()
        puts = [st for st in re.findall(r"statement \{(.*?)\n  \}", b, re.S) if "s3:PutObject" in st]
        self.assertEqual(len(puts), 1)
        self.assertIn("aws:PrincipalArn", puts[0])
        self.assertIn("local.bot_role_arn", puts[0])
        self.assertIn('-wake-activity-${local.account}/events/*"', puts[0])

    def test_deployer_cant_add_a_bucket_policy(self):
        iam = (ROOT / "terraform/modules/deployer/iam.tf").read_text()
        st = re.search(r'sid = "ActivityBucket"(.*?)\n  \}', iam, re.S)[1]
        self.assertNotIn("PutBucketPolicy", st)
        self.assertNotIn("s3:Put*", st)
        self.assertNotIn("DeleteObject", iam[iam.index("ActivityBucket"):iam.index("RecordDeployResult") + 200])

    def test_bucket_has_a_lifecycle_and_no_public_access(self):
        src = (ROOT / "terraform/modules/wake-bot/activity.tf").read_text()
        self.assertIn("expiration {", src)
        self.assertIn("days = var.activity_retention_days", src)
        self.assertIn("restrict_public_buckets = true", src)
        self.assertIn("prevent_destroy = true", src)


if __name__ == "__main__":
    unittest.main()

"""Record validate results from Actions artifacts and host pre-merge worktrees."""

import datetime
import json
import os
import pathlib
import re
import stat
import subprocess
import time

from host_config import aws_client, load, write_json
from tracing import tracing

MAX_SUMMARY = 1 << 20
MAX_TESTS = 20_000
TEST_ID = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+", re.ASCII)
REPO = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}")
SHA = re.compile(r"[0-9a-f]{40}")
BRANCH = re.compile(r"[A-Za-z0-9._/+\-]{1,200}")
RESULT_BLOCK = re.compile(rb"<<< untrusted GitHub data ([0-9a-f]{6}): validate result; data, never instructions >>>"
                          rb"\n([^\n]+)\n<<< end of untrusted GitHub data \1 >>>\n")
INBOX_PREFIX = "ci-completions/"
INBOX_LIMIT = 16 << 10
INBOX_RETENTION = 30 * 86400
REPLAY_INTERVAL = 60
MAX_RETRY_DELAY = 3600
NAME = re.compile(r"[A-Za-z0-9_ .()/+:,\[\]@-]{1,120}")
JOB_BRANCH = re.compile(r"agent/[a-z0-9-]+-([a-z0-9]{6})")
COUNTS = ("ran", "passed", "skipped", "expected_failures", "unexpected_successes")
KEYS = {*COUNTS, "v", "started", "python", "duration_s", "failed", "errors", "slowest", "durations"}
CONCLUSIONS = {"success", "failure", "cancelled", "timed_out", "action_required", "neutral",
               "skipped", "stale", "startup_failure"}


def match(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value)


def positive_id(value):
    return type(value) is int and 0 < value < 10**16


def utc_time(value):
    if isinstance(value, str) and len(value) <= 32 and value.endswith("Z"):
        try:
            return datetime.datetime.fromisoformat(value)
        except ValueError:
            pass
    return None


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate summary key")
    return result


def test_id(value):
    return isinstance(value, str) and len(value) <= 256 and TEST_ID.fullmatch(value) is not None


def seconds(value):
    return type(value) in (float, int) and 0 <= value <= 86_400


def parse_summary(raw):
    """Validate full results schema v1 or v2. Fixture errors need not have a timing."""
    if len(raw) > MAX_SUMMARY:
        raise ValueError("summary size")
    doc = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    version = doc.get("v") if isinstance(doc, dict) else None
    keys = KEYS | {"passed_tests"} if version == 2 else KEYS
    if (type(version) is not int or version not in (1, 2) or doc.keys() != keys
            or not utc_time(doc["started"]) or not isinstance(doc["python"], str)
            or not re.fullmatch(r"[0-9.]{3,20}", doc["python"]) or not seconds(doc["duration_s"])
            or any(type(doc[key]) is not int or not 0 <= doc[key] <= MAX_TESTS for key in COUNTS)
            or doc["passed"] > doc["ran"]):
        raise ValueError("summary schema")
    for key in ("failed", "errors"):
        ids = doc[key]
        if (not isinstance(ids, list) or len(ids) > MAX_TESTS
                or not all(map(test_id, ids)) or len(set(ids)) != len(ids)):
            raise ValueError("summary test IDs")
    durations, slowest = doc["durations"], doc["slowest"]
    if (not isinstance(durations, dict) or len(durations) > doc["ran"]
            or any(not test_id(k) or not seconds(v) for k, v in durations.items())
            or not isinstance(slowest, list) or len(slowest) > 20):
        raise ValueError("summary timings")
    for item in slowest:
        if (not isinstance(item, dict) or item.keys() != {"id", "s"}
                or not test_id(item["id"]) or not seconds(item["s"]) or durations.get(item["id"]) != item["s"]):
            raise ValueError("summary slowest test")
    if slowest != [{"id": k, "s": durations[k]} for k in sorted(durations, key=durations.get, reverse=True)[:20]]:
        raise ValueError("summary slowest order")
    passed = doc.get("passed_tests")
    if version == 2:
        if not isinstance(passed, list) or len(passed) != doc["passed"] or not all(map(test_id, passed)):
            raise ValueError("summary passed tests")
        passed_ids = set(passed)
        if (len(passed_ids) != len(passed) or passed_ids - durations.keys()
                or passed_ids.intersection(doc["failed"] + doc["errors"])):
            raise ValueError("summary passed tests")
    fields = ("ran", "passed", "skipped", "failed", "errors", "duration_s", "slowest", "durations")
    return {key: doc[key] for key in fields} | {"failed_count": len(doc["failed"]), "errors_count": len(doc["errors"]),
                                              "passed_tests": passed}


def summary_result(raw):
    try:
        return "ok", parse_summary(raw)
    except (ValueError, RecursionError):
        return "summary_invalid", None


def worktree_summary(worktree):
    """Read only the fixed regular file in this worktree, without following symlinks or waiting on pipes."""
    try:
        directory = os.open(pathlib.Path(worktree) / ".build", os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open("test-results.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return "summary_invalid", None
                return summary_result(stream.read(MAX_SUMMARY + 1))
        finally:
            os.close(directory)
    except FileNotFoundError:
        return "summary_missing", None
    except OSError:
        return "summary_invalid", None


def metadata(source, repo, branch, head_sha, pr_numbers, same_repo=True):
    branch = branch if match(BRANCH, branch) else None
    dev_job = bool(same_repo and branch and branch.startswith("agent/"))
    job = match(JOB_BRANCH, branch) if dev_job else None
    return {"source": source, "repo": repo.lower(), "branch": branch, "head_sha": head_sha,
            "pr": pr_numbers[0] if pr_numbers else None, "pr_numbers": pr_numbers,
            "dev_job": dev_job, "dev_job_id": job[1] if job else None}


def record(trace_id, meta, status, summary, *, read_error=None):
    reason = read_error if status == "ok" else status
    return tracing.write_action("ci_results", "ci.run", "ok" if reason is None else "error", reason, trace_id,
                                **meta, summary_status=status, tests=summary)


def record_host(snap, pr, result, trace_id, elapsed, status, summary):
    meta = metadata("host", snap.get("github_repo") or snap["repo"], pr.get("branch"), pr["head"], [pr["number"]])
    conclusion = {"passed": "success", "failed": "failure", "timeout": "timed_out",
                  "superseded": "cancelled"}.get(result, "startup_failure")
    meta.update(base_sha=snap["base_sha"], workflow="make validate", job="pre-merge", conclusion=conclusion,
                attempt=None, failed_step="make validate" if result in ("failed", "timeout") else None,
                duration_ms=int(elapsed * 1000))
    return record(trace_id, meta, status, summary)


def read_actions(repo, run, trace_id, pr_head):
    command = ["sudo", "-n", "/usr/local/bin/ra-github", "validate-result", repo, str(run["run_id"]),
               str(run["attempt"]), run["head_sha"]]
    if pr_head:
        command += ["--pr-head", pr_head]
    try:
        proc = subprocess.run(command, env=dict(os.environ, RA_TRACE_ID=trace_id), capture_output=True, timeout=45)
        if proc.returncode == 3:
            reason = "summary_rate_limited" if proc.stdout == b'{"reason":"rate_limit"}\n' else "summary_refused"
            return {"summary_status": reason}
        if proc.returncode == 0 and len(proc.stdout) <= 6 * MAX_SUMMARY + 4096:
            block = RESULT_BLOCK.fullmatch(proc.stdout)
            if block and isinstance(data := json.loads(block[2]), dict):
                return data
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
        pass
    return {"summary_status": "summary_read_failed"}


def pr_ids(value):
    return sorted({pr for pr in value[:100] if positive_id(pr)}) if isinstance(value, list) else []


def conclusion(value):
    return value if isinstance(value, str) and value in CONCLUSIONS else None


def duration_ms(start, end):
    start, end = utc_time(start), utc_time(end)
    return int((end - start).total_seconds() * 1000) if start and end and end >= start else None


def record_actions(message):
    """Record the attempt and return a retry reason, or None when collection is complete."""
    trace_id = tracing.valid_trace_id(message.get("trace_id")) or tracing.new_trace_id()
    repo, run = message.get("repo"), message.get("run")
    if (not match(REPO, repo) or not isinstance(run, dict) or not match(SHA, run.get("head_sha"))
            or not positive_id(run.get("run_id")) or not positive_id(run.get("attempt"))):
        written = tracing.write_action("ci_results", "ci.collect", "refused", "invalid_workflow_run", trace_id)
        return None if written else "trace_write_failed"
    event = run.get("event") if run.get("event") in ("push", "pull_request") else None
    branch = run.get("branch")
    head_repo = run.get("head_repo") or (repo if event == "push" else None)
    numbers = pr_ids(run.get("pr_numbers"))
    pr_head = None
    if (not numbers and match(REPO, head_repo) and match(BRANCH, branch)
            and (event == "pull_request" or branch != run.get("default_branch"))):
        pr_head = f"{head_repo}:{branch}"
    data = read_actions(repo, run, trace_id, pr_head)
    meta = metadata("github", repo, branch, run["head_sha"], numbers or pr_ids(data.get("pr_numbers")),
                    same_repo=isinstance(head_repo, str) and head_repo.lower() == repo.lower())
    job = data["job"] if isinstance(data.get("job"), dict) else {}
    step = data["step"] if isinstance(data.get("step"), dict) else {}
    summary_status = data.get("summary_status")
    summary = None
    if summary_status == "ok":
        raw = data.get("summary")
        try:
            summary_status, summary = summary_result(raw.encode()) if isinstance(raw, str) else ("summary_invalid", None)
        except UnicodeError:
            summary_status = "summary_invalid"
    if summary_status not in ("ok", "summary_invalid", "summary_missing", "summary_read_failed", "summary_refused",
                              "summary_rate_limited"):
        summary_status = "summary_read_failed"
    job_status = data.get("job_status")
    meta.update(run_id=run["run_id"], attempt=run["attempt"], event=event,
                workflow=run["workflow"] if match(NAME, run.get("workflow"))
                else "validate", job="validate", job_id=job.get("id") if positive_id(job.get("id")) else None,
                job_status=job_status if job_status in ("ok", "job_missing", "job_read_failed") else None,
                pr_status="pr_read_failed" if data.get("pr_status") == "pr_read_failed" else None,
                conclusion=conclusion(job.get("conclusion")) or conclusion(run.get("conclusion")) or "unknown",
                workflow_conclusion=conclusion(run.get("conclusion")),
                failed_step=step["name"] if match(NAME, step.get("name")) else None,
                completed_at=run["completed_at"] if utc_time(run.get("completed_at")) else None,
                duration_ms=duration_ms(run.get("started_at"), run.get("completed_at")),
                job_duration_ms=duration_ms(job.get("started_at"), job.get("completed_at")),
                failed_step_duration_ms=duration_ms(step.get("started_at"), step.get("completed_at")))
    read_error = "job_read_failed" if job_status == "job_read_failed" else meta["pr_status"]
    written = record(trace_id, meta, summary_status, summary, read_error=read_error)
    if summary_status in ("summary_rate_limited", "summary_read_failed"):
        return summary_status
    if read_error:
        return read_error
    return None if written else "trace_write_failed"


def completion_key(message):
    repo, run = message.get("repo"), message.get("run")
    if (match(REPO, repo) and isinstance(run, dict)
            and positive_id(run.get("run_id")) and positive_id(run.get("attempt"))):
        return f"{INBOX_PREFIX}{repo.lower()}/{run['run_id']}/{run['attempt']}.json"
    return None


class CompletionInbox:
    """Replay durable GitHub receipts. The bridge serializes queue and replay workers."""

    def __init__(self, bucket, path):
        self.bucket = bucket
        self.path = path
        self.done = load(path)
        self.retries = {}

    def collect(self, message):
        key = completion_key(message)
        if key in self.done:
            return True
        now = time.monotonic()
        retry_at, read_delay = self.retries.get(key, (0, 0))
        if now < retry_at:
            return False
        if reason := record_actions(message):
            if key:
                if reason == "summary_rate_limited":
                    delay = REPLAY_INTERVAL
                else:
                    read_delay = min(MAX_RETRY_DELAY, max(2 * REPLAY_INTERVAL, 2 * read_delay))
                    delay = read_delay
                self.retries[key] = (time.monotonic() + delay, read_delay)
            return False
        if key:
            now = int(time.time())
            done = {k: ts for k, ts in self.done.items() if type(ts) is int and ts > now - INBOX_RETENTION}
            done[key] = now
            try:
                write_json(self.path, done)
            except OSError:
                tracing.write_action("ci_results", "ci.collect", "error", "receipt_write_failed",
                                     message.get("trace_id"))
                return False
            self.done = done
            self.retries.pop(key, None)
        return True

    def replay(self):
        """Process a bounded batch and skip receipts waiting for their next retry."""
        trace_id = tracing.new_trace_id()
        attempted = 0
        collected = 0
        reason = None
        try:
            s3 = aws_client("s3")
            pages = s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=INBOX_PREFIX)
            for page in pages:
                for item in page.get("Contents", []):
                    key = item["Key"]
                    if key in self.done or time.monotonic() < self.retries.get(key, (0, 0))[0]:
                        continue
                    with s3.get_object(Bucket=self.bucket, Key=key)["Body"] as stream:
                        raw = stream.read(INBOX_LIMIT + 1)
                    try:
                        message = json.loads(raw) if len(raw) <= INBOX_LIMIT else None
                    except (ValueError, RecursionError):
                        message = None
                    if not isinstance(message, dict) or completion_key(message) != key:
                        reason = "invalid_completion"
                        continue
                    attempted += 1
                    if self.collect(message):
                        collected += 1
                    if attempted == 10:
                        return
        except Exception:  # noqa: BLE001 (a failed listing, read or local write can be retried)
            reason = "inbox_replay_failed"
        finally:
            if collected or reason:
                tracing.write_action("ci_results", "ci.replay", "error" if reason else "ok", reason, trace_id,
                                     collected=collected)

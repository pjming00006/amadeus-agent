"""GitHub webhook: POST /github -> one "rescan <repo>" message for the host's PR conflict check (host lib/devjobs/pr_sync.py).

Why: a merge on GitHub (the owner merging a PR) can make another open agent/* PR conflict with main. The host only
looked again when a dev job ended or the bridge started, so such a PR could wait without a card (PR #96, 2026-12-02).

Checks, cheapest first (nothing past a failed one runs; no SSM read before step 5):
  1. POST only; at most RATE_MAX requests per RATE_WINDOW s in this execution environment (429 past that);
     a body of at most MAX_BODY bytes
  2. X-GitHub-Event is push, pull_request, pull_request_review, workflow_run or ping; X-Hub-Signature-256 looks like "sha256=<64 hex>"
  3. the JSON body's repository.full_name is on the allowlist (GITHUB_WEBHOOK_REPOS: Terraform
     github_webhook_repos, default the github_repo of this repo)
  4. (nothing else from the body is trusted before step 5)
  5. the HMAC-SHA256 of the raw body under the Lambda-only secret (SSM <SECRETS_PREFIX>/github-webhook-secret,
     make github-webhook) matches, compared with hmac.compare_digest; a mismatch reads the secret once more
     (a rotation works at once). No secret yet: 503, "not_setup" (the host then relies on its bridge-start scan)
Then only these events ask for a rescan: push to the repo's default branch; pull_request opened / reopened /
ready_for_review / closed / synchronize / converted_to_draft, or pull_request_review submitted, on a same-repo agent/*
branch. ping answers "pong"; everything else is acknowledged (202) and dropped.
Completed validate workflows are saved in a 30-day S3 inbox before the chat queue is notified.
An existing receipt coalesces duplicate deliveries of the same attempt.

Coalescing: the rescan goes on the chat queue with DelaySeconds=DELAY, and later events for the same repo within
DELAY s in this execution environment are dropped ("coalesced"): the delayed message hasn't been read yet, so
its scan sees their changes too. The bridge coalesces again (lib/devjobs/pr_sync.py request_rescan), so a burst, or a
backlog from while the host was off, is one scan. It never wakes the host (send_to_bridge, not
queue_for_bridge) and adds no timer: the message waits in SQS (1 day) until the bridge runs.
An unmerged PR closure bypasses the delay and coalescing and carries the verified PR number and closure time. So does a
submitted review, with the PR number, the review's id and the commit it is on: the host decides whether it counts
(host lib/devjobs/outside_review.py).

Activity log: every request is one "github" / "webhook" event (actor system): started (rescan queued), noop
(ping, an event we don't act on, coalesced), refused (with a fixed reason code), failed (the queue refused it).
Only allowlisted repo names, known event names and GitHub's delivery GUID are recorded, never anything else
from an unverified body. Refusals are capped at REFUSED_MAX records per hour per execution environment (the
rest are printed to CloudWatch only), so junk traffic can't flood the log. Tracing: an accepted rescan carries
a new trace id (also in its activity event); the bridge writes the scan's action event under it.
"""

import hashlib
import hmac
import json
import os
import re
import time
from datetime import datetime, timezone

import activity

SECRET_NAME = "github-webhook-secret"
EVENTS = ("push", "pull_request", "pull_request_review", "workflow_run", "ping")
PR_ACTIONS = ("opened", "reopened", "ready_for_review", "closed", "synchronize", "converted_to_draft")
REVIEW_ACTIONS = ("submitted",)
BRANCH_PREFIX = "agent/"  # host lib/devjobs/dev_job_recovery.py JOB_BRANCH_PREFIX
MAX_BODY = 1_000_000
RATE_WINDOW, RATE_MAX = 60, 60
REFUSED_WINDOW, REFUSED_MAX = 3600, 20
DELAY = 20  # s: SQS DelaySeconds of a rescan, and the coalescing window
SIGNATURE = re.compile(r"sha256=([0-9a-f]{64})")
DELIVERY = re.compile(r"[0-9A-Fa-f-]{8,64}")
REPO = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}")
SHA = re.compile(r"[0-9a-f]{40}")

_hits, _refused, _last_rescan = [], [], {}


def allowed_repos(environ=None):
    """GITHUB_WEBHOOK_REPOS ("owner/name,...") as a set of lower-case names (GitHub names ignore case)."""
    raw = (os.environ if environ is None else environ).get("GITHUB_WEBHOOK_REPOS", "")
    return {r.strip().lower() for r in raw.split(",") if REPO.fullmatch(r.strip())}


def raw_body(event):
    """The request body as the bytes GitHub signed."""
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        import base64
        return base64.b64decode(body)
    return body.encode()


def signature_ok(body, header, key):
    """header ("sha256=<hex>") is the HMAC-SHA256 of body under key. Constant-time compare."""
    m = SIGNATURE.fullmatch(header or "")
    if not (m and key):
        return False
    want = hmac.new(key.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, m[1])


def _within(stamps, window, cap, now):
    """Sliding-window counter: True (and counted) while fewer than `cap` stamps are younger than `window`."""
    stamps[:] = [t for t in stamps if now - t < window]
    if len(stamps) >= cap:
        return False
    stamps.append(now)
    return True


def wanted(kind, payload):
    """(True, action) when this verified event should trigger a rescan, else (False, reason code)."""
    repo = payload.get("repository") or {}
    if kind == "push":
        default = repo.get("default_branch") or ""
        return (True, None) if default and payload.get("ref") == f"refs/heads/{default}" else (False, "not_default")
    pr = payload.get("pull_request") or {}
    action = payload.get("action")
    if action not in (REVIEW_ACTIONS if kind == "pull_request_review" else PR_ACTIONS):
        return False, "action"
    head = pr.get("head") or {}
    if not str(head.get("ref") or "").startswith(BRANCH_PREFIX):
        return False, "not_agent_branch"
    if ((head.get("repo") or {}).get("full_name") or "").lower() != (repo.get("full_name") or "").lower():
        return False, "fork"
    if kind == "pull_request_review" and not submitted_review(kind, payload):
        return False, "review"
    return True, action


def submitted_review(kind, payload):
    """{"number", "id", "commit"} of a verified pull_request_review event, or None (another event, or malformed)."""
    if kind != "pull_request_review":
        return None
    review = payload.get("review") or {}
    number, rid, commit = (payload.get("pull_request") or {}).get("number"), review.get("id"), review.get("commit_id")
    if not (type(number) is int and number > 0 and type(rid) is int and 0 < rid < 10**16
            and isinstance(commit, str) and SHA.fullmatch(commit)):
        return None
    return {"number": number, "id": rid, "commit": commit}


def unmerged_close(kind, action, payload, now):
    if kind != "pull_request" or action != "closed":
        return None
    pr = payload.get("pull_request") or {}
    number = pr.get("number")
    if pr.get("merged") is not False:
        return None
    if type(number) is not int or number <= 0:
        return None
    try:
        closed_at = datetime.strptime(pr["closed_at"], "%Y-%m-%dT%H:%M:%SZ")
        closed_at = closed_at.replace(tzinfo=timezone.utc).timestamp()
    except (KeyError, TypeError, ValueError):
        closed_at = now
    return {"number": number, "at": closed_at}


def validate_run(payload):
    """Select completed validate attempts and copy only the fields used by the host."""
    run = payload.get("workflow_run") or {}
    path = str(run.get("path", "")).partition("@")[0]
    if payload.get("action") != "completed" or path != ".github/workflows/validate.yml":
        return None
    fields = {"event": run.get("event"), "head_sha": run.get("head_sha"), "branch": run.get("head_branch"),
              "head_repo": (run.get("head_repository") or {}).get("full_name"),
              "default_branch": payload["repository"].get("default_branch"),
              "workflow": run.get("name"), "conclusion": run.get("conclusion"),
              "started_at": run.get("run_started_at"), "completed_at": run.get("updated_at")}
    result = {k: v for k, v in fields.items() if isinstance(v, str) and v.isascii() and len(v) <= 200}
    numbers = [pr.get("number") for pr in (run.get("pull_requests") or [])[:100]]
    return dict(result, run_id=run.get("id"), attempt=run.get("run_attempt"),
                pr_numbers=[n for n in numbers if type(n) is int and 0 < n < 10**16])


def store_completion(message):
    """Keep one receipt per repo/run/attempt, including the original trace ID."""
    run = message["run"]
    key = f"ci-completions/{message['repo'].lower()}/{run['run_id']}/{run['attempt']}.json"
    return activity.put_json(key, message, IfNoneMatch="*") is not None


def handle(event, headers, now=None):
    """The /github route (handler.handler). -> the Function URL response."""
    import handler as h  # lazily: handler imports this module on first use
    now = time.time() if now is None else now
    kind = headers.get("x-github-event") or ""
    kind = kind if kind in EVENTS else None
    delivery = headers.get("x-github-delivery") or ""
    delivery = delivery if DELIVERY.fullmatch(delivery) else None
    facts = {"event": kind or "other", "delivery": delivery}

    def refuse(status, reason, repo=None):
        print(f"github webhook refused: {reason} (event {kind or 'other'}, delivery {delivery})")
        if _within(_refused, REFUSED_WINDOW, REFUSED_MAX, now):
            activity.record("github", "webhook", "refused", delivery, "system", f"webhook refused: {reason}",
                            dict(facts, reason=reason, repo=repo))
        return h.http(status, reason)

    method = ((event.get("requestContext") or {}).get("http") or {}).get("method") or "POST"
    if method != "POST":
        return refuse(405, "method")
    if not _within(_hits, RATE_WINDOW, RATE_MAX, now):
        return refuse(429, "rate_limit")
    body = raw_body(event)
    if len(body) > MAX_BODY:
        return refuse(413, "too_large")
    if not kind:
        return refuse(400, "event")
    header = headers.get("x-hub-signature-256") or ""
    if not SIGNATURE.fullmatch(header):
        return refuse(401, "signature")
    try:
        payload = json.loads(body)
    except ValueError:
        return refuse(400, "payload")
    repository = payload.get("repository") if isinstance(payload, dict) else None
    full_name = str(repository.get("full_name") or "") if isinstance(repository, dict) else ""
    if full_name.lower() not in allowed_repos():
        return refuse(403, "repo")
    repo = full_name  # allowlisted: safe to record
    key = h.secret(SECRET_NAME)
    if not key:
        return refuse(503, "not_setup", repo)
    if not signature_ok(body, header, key):
        if not signature_ok(body, header, h.recheck_secret(SECRET_NAME)):  # rotated? (rate-limited re-read)
            return refuse(401, "signature", repo)

    facts["repo"] = repo
    if kind == "ping":
        activity.record("github", "webhook", "noop", delivery, "system", f"ping from {repo}", facts)
        return h.http(200, "pong")
    ci = validate_run(payload) if kind == "workflow_run" else None
    if ci is not None and not (type(ci["run_id"]) is int and 0 < ci["run_id"] < 10**16
                               and type(ci["attempt"]) is int and 0 < ci["attempt"] < 10**9
                               and SHA.fullmatch(ci.get("head_sha", ""))):
        return refuse(400, "workflow_run", repo)
    ok, why = ((ci is not None, "completed" if ci is not None else "action")
               if kind == "workflow_run" else wanted(kind, payload))
    facts["action"] = why if ok else (payload.get("action") if payload.get("action") in PR_ACTIONS else None)
    label = f"{kind}{'.' + facts['action'] if facts.get('action') else ''} on {repo}"
    if not ok:
        activity.record("github", "webhook", "noop", delivery, "system", f"{label}: nothing to check",
                        dict(facts, reason=why))
        return h.http(202, "ignored")
    closure, review = unmerged_close(kind, why, payload, now), submitted_review(kind, payload)
    key = repo.lower()
    if not (ci or closure or review) and now - _last_rescan.get(key, -DELAY) < DELAY:
        activity.record("github", "webhook", "noop", delivery, "system", f"{label}: already queued",
                        dict(facts, reason="coalesced"))
        return h.http(202, "coalesced")
    if not ci and not h.CHAT_QUEUE_URL:
        activity.record("github", "webhook", "failed", delivery, "system", f"{label}: chat not set up",
                        dict(facts, reason="not_setup"))
        return h.http(503, "chat not set up")
    trace_id = activity.new_trace_id()
    message = {"command": "pr_rescan", "repo": repo, "event": kind, "trace_id": trace_id}
    if ci:
        message.update(command="ci_run", run=ci)
        try:
            stored = store_completion(message)
        except Exception as e:  # noqa: BLE001 (GitHub can redeliver if we did not persist the receipt)
            print(f"github webhook: completion not stored ({e.__class__.__name__})")
            activity.record("github", "webhook", "failed", delivery, "system", f"{label}: not stored",
                            dict(facts, trace_id=trace_id, reason="inbox_write_failed"))
            return h.http(502, "not stored")
        if not stored:
            activity.record("github", "webhook", "noop", delivery, "system", f"{label}: already stored",
                            dict(facts, reason="coalesced"))
            return h.http(202, "coalesced")
    elif closure:
        message["unmerged_close"] = closure
    elif review:
        message["review"] = review
    try:
        h.sqs.send_message(QueueUrl=h.CHAT_QUEUE_URL, DelaySeconds=0 if closure or review else DELAY,
                           MessageBody=json.dumps(message))
    except Exception as e:  # noqa: BLE001
        print(f"github webhook: {kind} not queued ({e.__class__.__name__})")
        activity.record("github", "webhook", "failed", delivery, "system", f"{label}: not queued",
                        dict(facts, trace_id=trace_id, reason="queue_write_failed" if ci else e.__class__.__name__))
        return h.http(202, "stored") if ci else h.http(502, "not queued")
    if not (ci or closure or review):
        _last_rescan[key] = now
    queued = "CI result queued" if ci else "rescan queued"
    activity.record("github", "webhook", "started", delivery, "system", f"{label}: {queued}",
                    dict(facts, trace_id=trace_id))
    return h.http(202, "queued")

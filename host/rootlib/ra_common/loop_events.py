"""Dev jobs and Subscriptions in the owner's activity log: the one record the Feed and `activity --pr` read
(docs/architecture/activity-log.md "Loop events").

Root writes every event here, through `ra-turn` (the host files are root-only and append-only):
  job queue started          `ra-turn note job` queued: a job entered the queue (request id: the job id)
  job start started          `ra-turn check job`: root let the worker run it (it left the queue)
  job finish done | failed   `ra-turn note job` done / failed: the worker finished it (cancelled jobs aren't noted)
  job control started        `ra-turn control job` (actor owner): the owner's stop or round change, with the
                             job's repo and pr / continues from root's copy; a stop takes a queued job out of the queue
  github pr_event ...        `ra-turn note sub`: a Subscription's event (request id: the Subscription id). Event
                             "subscribed" with step "notice": its card went out and delivery started
  github unsubscribe ...     `ra-turn end sub`: root ended it; "active": true when its card had gone out
Root takes the origin (chat, conversation) and the clone's name from its own signed copy (of the job or the
Subscription), never from the request. The rest are fixed codes, ids and counts the caller passes and root checks:
pr, continues (the PR a continuation picks up), round (a number or "merge"), verdict (VERDICTS), findings (a count).

The readers take these events as they are: feed_item() maps one to the Feed's item fields
(host/lib/chat/chat_elsewhere.py), for_pr() keeps the events about one PR (`activity --repo NAME --pr N`).
Full review findings stay in the job's own record (host/lib/devjobs/loop_content.py); the log only points at them.
Stdlib only.
"""

import re

JOB_EVENTS = {"queued": ("queue", "started"), "done": ("finish", "done"), "failed": ("finish", "failed")}
JOB_START = ("start", "started")
JOB_ACTIONS = ("queue", "start", "finish")
STOPS = ("stop", "now", "after-round")  # a job control that takes a queued job out of the queue
VERDICTS = ("approve", "changes", "clean", "needs_attention", "accepted", "failed", "pr_wait", "unknown")
CHAT = re.compile(r"-?[0-9]{1,20}").fullmatch
CONV = re.compile(r"[0-9a-f]{1,16}").fullmatch
REPO = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}").fullmatch  # = signed.REPO_NAME: a clone under ~/workspace
ROUND_MAX = 99
PR_MAX = 10**9


def verdict_code(value):
    """A job's verdict or a result's outcome as one of VERDICTS ("needs attention" -> "needs_attention",
    "waiting for #N" -> "pr_wait"), or None."""
    text = str(value or "").strip().lower()
    if text.startswith("waiting for"):
        return "pr_wait"
    text = text.replace(" ", "_")
    return text if text in VERDICTS else None


def pr_number(value):
    return value if type(value) is int and 0 < value < PR_MAX else None


def round_value(value):
    return value if (type(value) is int and 0 <= value <= ROUND_MAX) or value == "merge" else None


def count(value):
    return value if type(value) is int and 0 <= value < 10**6 else None


def checked_meta(req):
    """The caller's pr / round / verdict / findings when well-formed. -> (dict, None) or (None, the bad field)."""
    out = {}
    for key, check in (("pr", pr_number), ("round", round_value), ("verdict", lambda v: v if v in VERDICTS else None),
                       ("findings", count)):
        value = req.get(key)
        if value is None:
            continue
        if check(value) is None:
            return None, key
        out[key] = value
    return out, None


def job_origin(kept_job):
    """{"chat", "conv"} from root's signed copy of a job (its chat_id and origin.conv_id), each when well-formed."""
    job = kept_job if isinstance(kept_job, dict) else {}
    chat = str(job.get("chat_id") or "")
    conv = str((job.get("origin") or {}).get("conv_id") or "") if isinstance(job.get("origin"), dict) else ""
    return {k: v for k, v in (("chat", chat if CHAT(chat) else None), ("conv", conv if CONV(conv) else None)) if v}


def sub_origin(kept_sub):
    """{"chat", "conv"} from root's signed copy of a Subscription (its origin), each when well-formed."""
    origin = (kept_sub or {}).get("origin") if isinstance((kept_sub or {}).get("origin"), dict) else {}
    chat, conv = str(origin.get("chat_id") or ""), str(origin.get("conv_id") or "")
    return {k: v for k, v in (("chat", chat if CHAT(chat) else None), ("conv", conv if CONV(conv) else None)) if v}


def repo_of(record):
    repo = str((record or {}).get("repo") or "")
    return repo if REPO(repo) else None


def job_details(kept_job, meta, trace_id):
    """The details of a job event, in the order make() keeps them (it keeps at most DETAILS_MAX)."""
    job = kept_job if isinstance(kept_job, dict) else {}
    continues = pr_number((job.get("continues") or {}).get("pr")) if isinstance(job.get("continues"), dict) else None
    details = {**job_origin(job), "repo": repo_of(job), "pr": meta.get("pr") or pr_number(job.get("pr_number")),
               "continues": continues, "round": meta.get("round"), "verdict": meta.get("verdict"),
               "findings": meta.get("findings"), "trace_id": trace_id}
    return {k: v for k, v in details.items() if v is not None}


def sub_details(kept_sub, base, meta):
    """A Subscription event's details: base (event, step, reason, job, pr, trace_id), then its origin and clone,
    then the result's round, verdict and findings. At most 12 (activity_event.DETAILS_MAX)."""
    details = {**base, **sub_origin(kept_sub), "repo": repo_of(kept_sub), **meta}
    return {k: v for k, v in details.items() if v is not None}


# ---- reading --------------------------------------------------------------------------------------------------

def is_job_event(ev):
    return ev.get("source") == "job" and ev.get("action") in JOB_ACTIONS and ev.get("actor") == "system"


def is_job_stop(ev):
    """The owner's stop of a job (root's `job control` line): a queued job never runs after it."""
    return (ev.get("source") == "job" and ev.get("action") == "control" and ev.get("actor") == "owner"
            and (ev.get("details") or {}).get("rounds") in STOPS)


def is_sub_event(ev):
    """A Subscription's pr_event (the bridge's, actor system) or its ending (actor owner for a Revoke or a
    cancellation): only ra-turn writes these."""
    action, actor = ev.get("action"), ev.get("actor")
    return ev.get("source") == "github" and (
        (action == "pr_event" and actor == "system") or (action == "unsubscribe" and actor in ("owner", "system")))


def event_key(ev):
    """What tells two Subscription events apart beyond the log's own fields (one second, one Subscription, one
    outcome): the event's own trace id and kind. "" for any other event."""
    if not is_sub_event(ev):
        return ""
    d = ev.get("details") or {}
    return f"{d.get('event') or ''}:{d.get('trace_id') or ''}"


def origin(ev):
    """{"chat", "conv"} root wrote on a job or Subscription event (from its signed copy), or None."""
    if not (is_job_event(ev) or is_sub_event(ev)):
        return None
    d = ev.get("details") or {}
    out = {k: str(d[k]) for k, check in (("chat", CHAT), ("conv", CONV)) if check(str(d.get(k) or ""))}
    return out or None


JOB_WORDS = {"started": "queued", "done": "done", "failed": "failed"}


def feed_item(ev):
    """The Feed's fields for one job or Subscription event, or None when it doesn't count (or isn't one):
    a job queued / done / failed; a Subscription's start, each delivered event and its end once its card was out.
    A job's start or the owner's stop of it -> {"key", "drop": True}: its queued entry goes, and nothing shows
    (the Feed only ever said queued, done or failed).
    -> {"src", "rid", "key", "word" (jobs), "pr", and for a Subscription "sub", "kind", "reason", "outcome",
    "round", "findings"}. A merge or close and the ending after it share a key (one entry); other Subscription
    items have none (each delivery is its own entry)."""
    d, rid = ev.get("details") or {}, str(ev.get("request_id") or "")
    if rid and ((is_job_event(ev) and ev.get("action") == JOB_START[0]) or is_job_stop(ev)):
        return {"src": "job", "rid": rid, "key": f"job:{rid}", "drop": True}  # it left the queue: no Feed entry
    if is_job_event(ev) and rid and ev.get("outcome") in JOB_WORDS:
        return {"src": "job", "rid": rid, "key": f"job:{rid}", "word": JOB_WORDS[ev["outcome"]],
                "pr": pr_number(d.get("pr"))}
    if not is_sub_event(ev) or not rid:
        return None
    if ev["action"] == "unsubscribe":
        if d.get("active") is not True:
            return None
        item = {"kind": "end", "reason": d.get("reason")}
    elif ev.get("outcome") == "sent" or (d.get("event") == "subscribed" and d.get("step") == "notice"):
        item = {"kind": d.get("event")}
        verdict = d.get("verdict")
        item.update(reason=d.get("reason"), outcome=verdict.replace("_", " ") if isinstance(verdict, str) else None,
                    round=round_value(d.get("round")), findings=count(d.get("findings")))
    else:
        return None
    item = {k: v for k, v in item.items() if v is not None}
    terminal = item.get("reason") if item["kind"] == "end" else item["kind"]
    key = f"{rid}:{terminal}" if terminal in ("merged", "closed") else None
    return dict(item, src="subscription", sub=rid, rid=rid, key=key, pr=pr_number(d.get("pr")))


def for_pr(events, repo, number):
    """The job and Subscription events about PR `number` of clone `repo` (its name under ~/workspace), in order:
    an event whose pr (or the PR a job continues) is that number, the owner's stops of those jobs included. Any session can see where a PR is."""
    out = []
    for ev in events:
        d = ev.get("details") or {}
        if (is_job_event(ev) or is_job_stop(ev) or is_sub_event(ev)) and str(d.get("repo") or "") == repo and number in (
                pr_number(d.get("pr")), pr_number(d.get("continues"))):
            out.append(ev)
    return out

"""Dev jobs and Subscriptions in the owner's activity log: the one record the Feed reads
(docs/architecture/activity-log.md "Loop events").

Root writes every event here, through `ra-turn` (the host files are root-only and append-only):
  job queue started          `ra-turn note job` queued: a job entered the queue (request id: the job id)
  job start started          `ra-turn check job`: root let the worker run it (it left the queue)
  job finish done | failed   `ra-turn note job` done / failed: the worker finished it (cancelled jobs aren't noted)
  job control started        `ra-turn control job` (actor owner): the owner's stop or round change; a stop takes
                             a queued job out of the queue
  github pr_event ...        `ra-turn note sub`: a Subscription's event (request id: the Subscription id). Event
                             "subscribed" with step "notice": its card went out and delivery started
  github unsubscribe ...     `ra-turn end sub`: root ended it; "active": true when its card had gone out
Facts (`ra-turn note fact`, outcome done, actor system): what happened in a PR or a job round, logged once when it
happens, whether or not anything follows it. Every fact carries a stable id (details "fact", fact_id(): its kind
and content), so the same fact written or read twice is one fact; root writes each id once.
  github pr_push | pr_ready | pr_merged | pr_closed   the chat bridge saw it on a PR (repo, pr, head; a push: the
                             job queued or running on that PR, if any; a ready: "opened" when the PR was first seen
                             already ready)
  job dev_completed | review_completed               the dev-job worker published a step or finished a review
                             (job, repo, pr, round, head, verdict, findings, producer: the job's agent)
  job review_completed       with round "outside": the chat bridge took a review an agent outside this host left on the
                             PR (host/lib/devjobs/outside_review.py). Its job is that review's record (OUTSIDE_ID),
                             its producer "outside", and root adds "self_reported": true
  job job_pr                 the dev-job worker opened or adopted the job's PR (job, repo, pr)
  github override_recorded   the owner recorded overrides for a PR in chat (repo, pr, override: the record's id,
                             decisions: how many stand now); its text stays in root's record (overrides.py)
  github override_applied    the PR's author says it applied that override (repo, pr, override, decisions, and the job
                             when a dev job did): the dev-job worker for its round, the chat bridge for an outside
                             author's line in the PR body. The author's own claim: root adds "self_reported": true
Root takes the origin (chat, conversation) and the clone's name from its own signed copy (of the job or the
Subscription), never from the request. The rest are fixed codes, ids and counts the caller passes and root checks:
pr, continues (the PR a continuation picks up), round (a number, "merge" or "outside"), verdict (VERDICTS),
findings (a count).

The readers take these events as they are: feed_item() maps one to the Feed's item fields
(host/lib/chat/chat_elsewhere.py).
Full review findings stay in the job's own record (host/lib/devjobs/loop_content.py); the log only points at them.
Stdlib only.
"""

import hashlib
import re

from ra_common import overrides, signed

JOB_EVENTS = {"queued": ("queue", "started"), "done": ("finish", "done"), "failed": ("finish", "failed")}
JOB_START = ("start", "started")
JOB_ACTIONS = ("queue", "start", "finish")
STOPS = ("stop", "now", "after-round")  # a job control that takes a queued job out of the queue
OVERRIDE_RECORDED, OVERRIDE_APPLIED = OVERRIDE_FACTS = ("override_recorded", "override_applied")
SUB_EVENTS = ("push", "ready", "merged", "closed", "job", "ended", "dev_completed", "review_completed",
              *OVERRIDE_FACTS, "subscribed")  # a Subscription event's codes (`ra-turn note sub` takes only these)
VERDICTS = ("approve", "changes", "clean", "needs_attention", "accepted", "failed", "pr_wait", "unknown")
CHAT = re.compile(r"-?[0-9]{1,20}").fullmatch
CONV = re.compile(r"[0-9a-f]{1,16}").fullmatch
PR_FACTS = {"pr_push": "push", "pr_ready": "ready", "pr_merged": "merged", "pr_closed": "closed"}  # action -> event
JOB_FACTS = ("dev_completed", "review_completed", "job_pr")
GITHUB_FACTS = (*PR_FACTS, *OVERRIDE_FACTS)  # the facts with source "github"; the rest are "job"
FACTS = (*GITHUB_FACTS, *JOB_FACTS)
FACT_ID = re.compile(r"f_[0-9a-f]{16}").fullmatch
ROUND_MAX = 99
OUTSIDE = "outside"  # the round and the producer of a review from outside this host
OUTSIDE_ID = re.compile(r"gh-[1-9][0-9]{0,15}").fullmatch  # its record's id: GitHub's review id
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
    return value if (type(value) is int and 0 <= value <= ROUND_MAX) or value in ("merge", OUTSIDE) else None


def count(value):
    return value if type(value) is int and 0 <= value < 10**6 else None


def sub_event_code(value):
    """A Subscription event's kind as one of SUB_EVENTS, else "other" (for traces: never the raw value)."""
    return value if isinstance(value, str) and value in SUB_EVENTS else "other"


FINISH_PHASES = ("ended", "exhausted", "stopped", "unpublished")
FINISH_FIELDS = ("head", "reviewed_head", "phase")


def finish_fields(req):
    """The worker's finish snapshot, also carried by a Subscription delivery."""
    out = {}
    for key in FINISH_FIELDS:
        value = req.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not (value in FINISH_PHASES if key == "phase" else signed.GIT_OID(value)):
            return None
        out[key] = value
    return out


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
    finish = finish_fields(req)
    if finish is None:
        return None, "finish"
    return {**out, **finish}, None


def checked_origin(chat, conv):
    """{"chat", "conv"}, each only when well-formed (the one check for every origin root writes or the Feed reads)."""
    chat, conv = str(chat or ""), str(conv or "")
    return {k: v for k, v in (("chat", chat if CHAT(chat) else None), ("conv", conv if CONV(conv) else None)) if v}


def job_origin(kept_job):
    """{"chat", "conv"} from root's signed copy of a job (its chat_id and origin.conv_id), each when well-formed."""
    job = kept_job if isinstance(kept_job, dict) else {}
    origin = job.get("origin") if isinstance(job.get("origin"), dict) else {}
    return checked_origin(job.get("chat_id"), origin.get("conv_id"))


def sub_origin(kept_sub):
    """{"chat", "conv"} from root's signed copy of a Subscription (its origin), each when well-formed."""
    origin = (kept_sub or {}).get("origin") if isinstance((kept_sub or {}).get("origin"), dict) else {}
    return checked_origin(origin.get("chat_id"), origin.get("conv_id"))


def repo_of(record):
    repo = str((record or {}).get("repo") or "")
    return repo if signed.REPO_NAME(repo) else None


# ---- facts ----------------------------------------------------------------------------------------------------

def fact_id(kind, repo, pr=None, head=None, job=None, rnd=None, override=None):
    """A fact's stable id from its content: a PR fact by kind, repo, PR and head; a job fact by kind, job, round and
    head (job_pr: job and PR); an override fact by kind, repo, PR and override. The same fact always gets the
    same id, whoever writes or reads it."""
    if kind in OVERRIDE_FACTS:
        parts = (kind, repo, pr, override)
    elif kind in PR_FACTS:
        parts = (kind, repo, pr, head)
    elif kind == "job_pr":
        parts = (kind, job, pr)
    else:
        parts = (kind, job, rnd, head)
    text = "|".join("" if p is None else str(p) for p in parts)
    return "f_" + hashlib.sha256(text.encode()).hexdigest()[:16]


def event_trace(fid, sub_id):
    """The trace id of the event a fact starts for one Subscription: derived from both, so the bridge's observation
    (root's eligibility and finality) and the later delivery agree on it, and each Subscription's event has its own."""
    return "t_" + hashlib.sha256(f"{sub_id}:{fid}".encode()).hexdigest()[:16]


def checked_fact(req, kept_job=None):
    """A fact request checked field by field -> (kind, fields) or (None, the bad field). PR facts: repo, pr, head
    (40 or 64 hex), job (a push only), opened (a ready only). Job facts: the job (its kept copy gives repo and
    origin), pr, round, head, verdict, findings; an outside review (round "outside") names its repo and record."""
    kind = req.get("kind") if isinstance(req.get("kind"), str) else None
    if kind not in FACTS:
        return None, "kind"
    out = {"kind": kind, "pr": pr_number(req.get("pr"))}
    if out["pr"] is None:
        return None, "pr"
    if kind in OVERRIDE_FACTS:
        if not (isinstance(req.get("override"), str) and overrides.ID(req["override"])):
            return None, "override"
        if not (isinstance(req.get("repo"), str) and signed.REPO_NAME(req["repo"])):
            return None, "repo"
        if req.get("decisions") is not None and count(req["decisions"]) is None:
            return None, "decisions"
        out.update(override=req["override"], repo=req["repo"], decisions=req.get("decisions"))
        return out, None
    head = req.get("head")
    if head is not None and not (isinstance(head, str) and signed.GIT_OID(head)):
        return None, "head"
    if kind in PR_FACTS:
        repo, job, opened = req.get("repo"), req.get("job"), req.get("opened")
        if not (isinstance(repo, str) and signed.REPO_NAME(repo)):
            return None, "repo"
        if head is None:
            return None, "head"
        if job is not None and (kind != "pr_push" or not (isinstance(job, str) and signed.JOB_ID(job))):
            return None, "job"
        if opened is not None and (kind != "pr_ready" or type(opened) is not bool):
            return None, "opened"
        out.update(repo=repo, head=head, job=job, opened=opened or None)
        return out, None
    meta, bad = checked_meta({k: req.get(k) for k in ("round", "verdict", "findings")})
    if bad:
        return None, bad
    if kind == "job_pr" and (meta or head is not None):
        return None, "round" if meta else "head"
    if kind == "dev_completed" and (head is None or "verdict" in meta or "findings" in meta
                                    or meta.get("round") in ("merge", OUTSIDE)):
        return None, "head" if head is None else "verdict"
    if kind == "review_completed" and (head is None or "round" not in meta):
        return None, "head" if head is None else "round"
    if meta.get("round") == OUTSIDE:
        if not (isinstance(req.get("repo"), str) and signed.REPO_NAME(req["repo"])):
            return None, "repo"
        if not (isinstance(req.get("job"), str) and OUTSIDE_ID(req["job"])):
            return None, "job"
        out.update(repo=req["repo"], job=req["job"])
    status = req.get("review_status")
    if status is not None:
        if kind != "review_completed" or status not in ("published", "local", "final_published", "final_local"):
            return None, "review_status"
        out["review_status"] = status
    out.update(head=head, **meta)
    return out, None


def fact_details(fields, fid, kept_job, trace_id, kept_override=None):
    """A fact's details, in the order make() keeps them (at most DETAILS_MAX): the id, then the origin, clone and
    producer from root's copy of the job (job facts; an override's origin: from root's record), then the checked
    fields."""
    job = kept_job if isinstance(kept_job, dict) else {}
    outside = fields.get("round") == OUTSIDE
    agent = OUTSIDE if outside else str(job.get("agent") or "")
    # An override record's origin has a Subscription's shape.
    origin_ = sub_origin(kept_override) if kept_override else job_origin(job)
    details = {"fact": fid, **origin_, "repo": fields.get("repo") or repo_of(job),
               "pr": fields["pr"], "head": fields.get("head"),
               "job": fields.get("job") if fields.get("kind") in GITHUB_FACTS else None,
               "round": fields.get("round"), "verdict": fields.get("verdict"), "findings": fields.get("findings"),
               "review_status": fields.get("review_status"), "override": fields.get("override"),
               "decisions": fields.get("decisions"),
               "self_reported": True if outside or fields.get("kind") == OVERRIDE_APPLIED else None,
               "opened": fields.get("opened"), "producer": agent if signed.NAME_PART(agent) else None,
               "trace_id": trace_id}
    return {k: v for k, v in details.items() if v is not None}


def fact(ev):
    """One fact as the readers take it, or None (not a fact, or its id doesn't match its content):
    {"id", "kind", "ts", "repo", "pr", "head", "job", "round", "verdict", "findings", "opened", "producer",
    "trace_id"} (an override fact also "override" and "decisions"). A job fact's job is its request id."""
    action, d = ev.get("action"), ev.get("details") or {}
    if ev.get("actor") != "system" or ev.get("outcome") != "done" or action not in FACTS:
        return None
    if (ev.get("source"), action in GITHUB_FACTS) not in (("github", True), ("job", False)):
        return None
    job = d.get("job") if action in GITHUB_FACTS else ev.get("request_id")
    out = {"id": d.get("fact"), "kind": action, "ts": ev.get("ts"), "repo": d.get("repo"),
           "pr": pr_number(d.get("pr")), "head": d.get("head"), "job": job, "round": round_value(d.get("round")),
           "verdict": d.get("verdict") if d.get("verdict") in VERDICTS else None, "findings": count(d.get("findings")),
           "opened": d.get("opened") is True, "producer": d.get("producer"),
           "trace_id": d.get("trace_id")}
    if action == "review_completed" and d.get("review_status"):
        out["review_status"] = d["review_status"]
    if action in OVERRIDE_FACTS:
        out.update(override=d.get("override"), decisions=count(d.get("decisions")))
    if not (out["pr"] and isinstance(out["repo"], str)) or out["id"] != fact_id(
            action, out["repo"], out["pr"], out["head"], job, out["round"], out.get("override")):
        return None
    return out


def job_finish(ev):
    """A job's `job finish` line as the readers take it next to the facts ({"id", "kind": "job_finish", "ts", "job",
    "repo", "pr", "verdict", ...}), or None."""
    if not (is_job_event(ev) and ev.get("action") == JOB_EVENTS["done"][0] and ev.get("request_id")):
        return None
    d = ev.get("details") or {}
    return {"id": f"finish:{ev['request_id']}", "kind": "job_finish", "ts": ev.get("ts"), "job": ev["request_id"],
            "repo": d.get("repo"), "pr": pr_number(d.get("pr")) or pr_number(d.get("continues")),
            "outcome": ev.get("outcome"), "head": None, **(finish_fields(d) or {}), "round": round_value(d.get("round")),
            "verdict": d.get("verdict"), "findings": count(d.get("findings")), "trace_id": d.get("trace_id")}


def loop_facts(events):
    """The facts and job results among activity events (oldest first), each once (the first copy of an id)."""
    seen, out = set(), []
    for ev in events:
        item = fact(ev) or job_finish(ev)
        if item and item["id"] not in seen:
            seen.add(item["id"])
            out.append(item)
    return out


def about_pr(events, repo, pr):
    """The activity events about PR `pr` of clone `repo`: the PR's facts, Subscription events and job lines with
    that PR, and every job line of a job linked to it (a job_pr fact, or a job line that names the PR)."""
    def names(ev):
        d = ev.get("details") or {}
        return d.get("repo") == repo and pr in (pr_number(d.get("pr")), pr_number(d.get("continues")))
    jobs = {ev.get("request_id") for ev in events if ev.get("source") == "job" and ev.get("request_id") and names(ev)}
    return [ev for ev in events if names(ev) or (ev.get("source") == "job" and ev.get("request_id") in jobs)]


def job_details(kept_job, meta, trace_id):
    """The details of a job event, in the order make() keeps them (it keeps at most DETAILS_MAX)."""
    job = kept_job if isinstance(kept_job, dict) else {}
    continues = pr_number((job.get("continues") or {}).get("pr")) if isinstance(job.get("continues"), dict) else None
    details = {**job_origin(job), "repo": repo_of(job), "pr": meta.get("pr") or pr_number(job.get("pr_number")),
               "continues": continues, "round": meta.get("round"), "verdict": meta.get("verdict"),
               "findings": meta.get("findings"), "trace_id": trace_id, **(finish_fields(meta) or {})}
    return {k: v for k, v in details.items() if v is not None}


def sub_details(kept_sub, base, meta):
    """A delivery has no failure reason. Pack its validated snapshot into the 12th detail.
    Use '-' for missing fields because Activity removes empty list elements."""
    details = {**base, **sub_origin(kept_sub), "repo": repo_of(kept_sub), **meta}
    if any(k in details for k in FINISH_FIELDS):
        details["finish"] = [details.pop(k, "-") for k in FINISH_FIELDS]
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


def is_override(ev):
    return ev.get("action") in OVERRIDE_FACTS and fact(ev) is not None


def is_outside_review(ev):
    return ev.get("action") == "review_completed" and (fact(ev) or {}).get("round") == OUTSIDE


def event_key(ev):
    """What tells two Subscription events apart beyond the log's own fields (one second, one Subscription, one
    outcome): the event's own trace id and kind; two override facts: their id. "" for any other event."""
    if is_override(ev):
        return str(ev["details"].get("fact") or "")
    if not is_sub_event(ev):
        return ""
    d = ev.get("details") or {}
    return f"{d.get('event') or ''}:{d.get('trace_id') or ''}"


def origin(ev):
    """{"chat", "conv"} root wrote on a job, Subscription or override event (from its signed copy), or None."""
    if not (is_job_event(ev) or is_sub_event(ev) or is_override(ev)):
        return None
    d = ev.get("details") or {}
    out = {k: str(d[k]) for k, check in (("chat", CHAT), ("conv", CONV)) if check(str(d.get(k) or ""))}
    return out or None


JOB_WORDS = {"started": "queued", "done": "done", "failed": "failed"}


def feed_item(ev):
    """The Feed's fields for one job, Subscription, override or outside review event, or None when it doesn't
    count (or isn't one):
    a job queued / done / failed; a Subscription's start, each delivered event and its end once its card was out;
    an owner override recorded or applied ("src": "override", "decisions": the count; the latest one per PR); an
    outside review ("src": "outside_review", the fields of a delivered review; the latest one per PR). The delivery of
    those two to a Subscription isn't a second entry.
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
                "pr": pr_number(d.get("pr")) or pr_number(d.get("continues")), "repo": repo_of(d),
                "outcome": verdict_code(d.get("verdict")), "round": round_value(d.get("round")),
                "findings": count(d.get("findings")), **(finish_fields(d) or {})}
    if is_override(ev):
        f = fact(ev)
        return {"src": "override", "rid": f["override"], "key": f"override:{f['repo']}#{f['pr']}",
                "word": "recorded" if f["kind"] == OVERRIDE_RECORDED else "applied (self-reported)",
                "pr": f["pr"], "repo": f["repo"], "decisions": f["decisions"]}
    if is_outside_review(ev):
        f = fact(ev)
        return {"src": "outside_review", "rid": rid, "key": f"outside:{f['repo']}#{f['pr']}", "kind": f["kind"],
                "pr": f["pr"], "repo": f["repo"], "outcome": f["verdict"], "round": OUTSIDE, "findings": f["findings"]}
    if not is_sub_event(ev) or not rid or d.get("event") in OVERRIDE_FACTS or d.get("round") == OUTSIDE:
        return None
    if ev["action"] == "unsubscribe":
        if d.get("active") is not True:
            return None
        item = {"kind": "end", "reason": d.get("reason")}
    elif ev.get("outcome") == "sent" or (d.get("event") == "subscribed" and d.get("step") == "notice"):
        item = {"kind": d.get("event")}
        snapshot = d.get("finish")
        if isinstance(snapshot, list) and len(snapshot) == len(FINISH_FIELDS):
            item.update(finish_fields({k: v for k, v in zip(FINISH_FIELDS, snapshot) if v != "-"}) or {})
        verdict = d.get("verdict")
        item.update(reason=d.get("reason"), outcome=verdict.replace("_", " ") if isinstance(verdict, str) else None,
                    round=round_value(d.get("round")), findings=count(d.get("findings")))
    else:
        return None
    item = {k: v for k, v in item.items() if v is not None}
    terminal = item.get("reason") if item["kind"] == "end" else item["kind"]
    key = f"{rid}:{terminal}" if terminal in ("merged", "closed") else None
    return dict(item, src="subscription", sub=rid, rid=rid, key=key, pr=pr_number(d.get("pr")))

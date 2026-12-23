"""Loop facts: what happened in a PR or a dev job round, logged once in the activity log when it happens, whether or
not anything follows it (docs/architecture/activity-log.md "Loop events"). Root writes them (`sudo ra-turn note
fact`, ra_common/loop_events.py checks every field and writes each fact id once); this module produces and reads them.

Producers:
  observe_prs()  the chat bridge, after each pr_sync scan: every PR it saw (the open agent PRs and the subscribed ones)
                 against what it saw last (STATE) -> pr_push (a new head, with the job queued or running on it),
                 pr_ready (draft -> ready, or "opened" when first seen ready), pr_merged, pr_closed. A PR's state moves
                 on only once its facts are in the log, so a failed write is tried again on the next scan. Also
                 override_applied, once per override, when the PR body has the line an author adds after applying
                 the owner overrides (ra_common/overrides.py applied_in; the worker logs a dev job's own).
  job_fact()     the dev-job worker: dev_completed, review_completed (job_progress) and job_pr (record_pr). A failed
                 write waits in this process and is tried again at the job's next step (flush()), and by the worker from verified
                 reports after interruption or a failed terminal write.
Readers: read(since) -> the facts and job results after `since` (loop_events.loop_facts), each id once.
"""

import contextlib
import datetime
import fcntl
import json
import pathlib
import threading

import host_config
from ra_common import activity, loop_events
from tracing import tracing, turn_record

STATE = pathlib.Path.home() / ".local/state/remote-agent/loop-facts.json"
KEEP_PRS = 500  # PRs whose last observation is kept (the oldest closed ones go first)
PENDING_MAX = 50
BASE = None  # the activity log's host files (None: activity.ACTIVITY_DIR); tests point it elsewhere
OWNER = None  # who must own them (None: root)
log = host_config.log
_lock = threading.Lock()
_pending = []  # the worker's job facts root couldn't write yet: (kind, fields, trace_id)
_cache = {}  # day file -> ((path, size, mtime), its facts)


# --- reading ----------------------------------------------------------------------------------------------------

def parse_ts(ts):
    return datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)


def day_facts(day, problems):
    """The facts and job results in one day's host file (cached by its size and change time: the bridge reads after
    every poll, and the file only grows)."""
    base = BASE or activity.ACTIVITY_DIR
    path = pathlib.Path(base) / f"{day.isoformat()}.jsonl"
    try:
        st = path.lstat()
    except FileNotFoundError:
        return []
    key = (str(path), st.st_size, st.st_mtime_ns)
    if _cache.get(str(path), (None,))[0] != key:
        start = datetime.datetime.combine(day, datetime.time(), datetime.timezone.utc)
        events = activity.read_local(start, base=base, owner_uid=OWNER, problems=problems,
                                     now=start + datetime.timedelta(hours=23, minutes=59))
        _cache[str(path)] = (key, loop_events.loop_facts(events))
    return _cache[str(path)][1]


def read(since):
    """The facts and job results at or after `since` (a log timestamp, "...Z"), oldest first, each id once. A log
    that can't be read gives what could be read (the problem logged)."""
    problems, items = [], []
    try:
        for day in activity.days(parse_ts(since)):
            items += [f for f in day_facts(day, problems) if f["ts"] >= since]
    except (OSError, ValueError) as e:
        problems.append(type(e).__name__)
    for p in problems:
        log(f"loop facts: {p}")
    seen, out = set(), []
    for f in items:
        if f["id"] not in seen:
            seen.add(f["id"])
            out.append(f)
    return out


def position():
    """Where a new reader starts: after the newest fact in the log now (nothing before it counts), or now."""
    now = datetime.datetime.now(datetime.timezone.utc)
    facts = read((now - datetime.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    return {"ts": facts[-1]["ts"], "fact": facts[-1]["id"]} if facts else {"ts": now_ts(), "fact": None}


def now_ts():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- writing ----------------------------------------------------------------------------------------------------

def write(kind, trace_id, **fields):
    """Root writes one fact. -> its id, "refused", or None (root unavailable: try again later)."""
    out, problem, refused = turn_record.note_fact(kind, trace_id=tracing.valid_trace_id(trace_id), **fields)
    if problem or not isinstance(out, dict) or not loop_events.FACT_ID(str(out.get("fact") or "")):
        log(f"loop fact {kind}: not written ({problem or 'no answer'})")
        return "refused" if refused else None
    return out["fact"]


# --- PR facts (the chat bridge) ---------------------------------------------------------------------------------

def load_state():
    try:
        st = json.loads(STATE.read_text())
    except (FileNotFoundError, ValueError):
        return {"v": 1, "prs": {}}
    return st if isinstance(st, dict) and st.get("v") == 1 and isinstance(st.get("prs"), dict) else \
        {"v": 1, "prs": {}}


@contextlib.contextmanager
def locked_state():
    """The producer state under this process's lock and a file lock (the bridge scans; a subscription's match in
    another process seeds it)."""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    with _lock, STATE.with_suffix(".lock").open("a") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        st = load_state()
        yield st
        host_config.write_json(STATE, st, indent=1, mode=0o600)


def seed(repo, facts):
    """The host looked at a PR outside a scan (a subscription matched it): its head, draft flag and state are the
    baseline of its next facts when no scan saw it yet. No fact is written. Never raises."""
    try:
        if not (loop_events.pr_number(facts.get("number")) and facts.get("head")):
            return
        with locked_state() as st:
            st["prs"].setdefault(f"{repo}#{facts['number']}", {
                "head": facts["head"], "draft": bool(facts.get("draft")), "state": facts.get("state") or "open",
                "at": int(datetime.datetime.now().timestamp())})
    except Exception as e:  # noqa: BLE001
        log(f"loop facts of {repo}: no baseline ({e!r})")


def pr_changes(prev, now):
    """The facts between two observations of one PR ({"head", "draft", "state"}): [(kind, extra fields)]."""
    out = []
    head, draft, state = now["head"], now["draft"], now["state"]
    if prev is None:  # first seen: its head is the baseline
        if state == "open" and not draft:
            out.append(("pr_ready", {"opened": True}))
        elif state in ("merged", "closed"):
            out.append((f"pr_{state}", {}))
        return out
    if head and head != prev.get("head"):
        out.append(("pr_push", {}))
    if prev.get("draft") and not draft and state == "open":
        out.append(("pr_ready", {}))
    if state in ("merged", "closed") and prev.get("state") == "open":
        out.append((f"pr_{state}", {}))
    return out


def observe_prs(repo, prs, trace_id, *, busy=None, lookup=None):
    """Log the facts for every PR of `repo` seen in one scan (prs: [{"number", "head", "draft", "state", "branch",
    "applied"}]). lookup(number) -> the same fields for a PR last seen open that this scan didn't list (it merged or
    closed), or None. busy(pr) -> the job queued or running on it (a push's "job"). -> {number: [{"id", "kind", "head",
    "job", "opened"}]}: this scan's facts per PR, written or already in the log. Never raises."""
    found = {}
    try:
        with locked_state() as st:
            listed = {p["number"] for p in prs}
            if lookup:
                for key, prev in list(st["prs"].items()):
                    name, _, number = key.rpartition("#")
                    if name == repo and prev.get("state") == "open" and int(number) not in listed:
                        try:
                            now = lookup(int(number))
                        except Exception as e:  # noqa: BLE001  (GitHub down: the next scan looks again)
                            log(f"loop facts: {repo} #{number}: {e!r}")
                            continue
                        if now:
                            prs = [*prs, now]
            for p in prs:
                if not (loop_events.pr_number(p.get("number")) and p.get("head")):
                    continue
                key = f"{repo}#{p['number']}"
                now = {"head": p["head"], "draft": bool(p.get("draft")), "state": p.get("state") or "open"}
                facts, ok = [], True
                for kind, extra in pr_changes(st["prs"].get(key), now):
                    if kind == "pr_push" and busy:
                        extra = dict(extra, job=busy(p))
                    fid = loop_events.fact_id(kind, repo, p["number"], now["head"])
                    facts.append({"id": fid, "kind": kind, "head": now["head"], "job": extra.get("job"),
                                  "opened": bool(extra.get("opened"))})
                    if write(kind, trace_id, repo=repo, pr=p["number"], head=now["head"], **extra) is None:
                        ok = False
                        tracing.write_action("pr_sync", "pr_sync.fact", "error", "root_unavailable", trace_id,
                                             pr=p["number"], event=kind)
                applied = p.get("applied")
                if applied:
                    now["applied"] = applied[0]
                    if applied[0] != (st["prs"].get(key) or {}).get("applied") and write(
                            "override_applied", trace_id, repo=repo, pr=p["number"], override=applied[0],
                            decisions=applied[1]) is None:
                        ok = False
                        tracing.write_action("pr_sync", "pr_sync.fact", "error", "root_unavailable", trace_id,
                                             pr=p["number"], event="override_applied")
                if ok:
                    st["prs"][key] = dict(now, at=int(datetime.datetime.now().timestamp()))
                if facts:
                    found[p["number"]] = facts
            if len(st["prs"]) > KEEP_PRS:
                prs = st["prs"]
                order = sorted(prs, key=lambda k: (prs[k].get("state") == "open", prs[k].get("at", 0)))
                for key in order[:len(st["prs"]) - KEEP_PRS]:
                    del st["prs"][key]
    except Exception as e:  # noqa: BLE001  (facts never stop a scan)
        log(f"loop facts of {repo}: {e!r}")
        tracing.write_action("pr_sync", "pr_sync.fact", "error", type(e).__name__, trace_id)
    return found


# --- job facts (the dev-job worker) -----------------------------------------------------------------------------

def _try(kind, fields, trace_id):
    fid = write(kind, trace_id, **fields)
    if fid is None:
        return False
    if fid == "refused":
        tracing.write_action("dev_job", "dev_job.fact", "refused", "root_refused", trace_id,
                             job_id=fields.get("job"), event=kind)
        return None
    return True


def flush():
    """Try the facts root couldn't write before once more (the worker's next step). Never raises."""
    with _lock:
        waiting, _pending[:] = list(_pending), []
    for kind, fields, trace_id in waiting:
        try:
            done = _try(kind, fields, trace_id)
        except Exception:  # noqa: BLE001 (never block the next job on a writer failure)
            done = False
        if done is False:
            with _lock:
                _pending.append((kind, fields, trace_id))


def job_fact(job, kind, **fields):
    """The worker logs one fact of `job` (dev_completed, review_completed, job_pr), after the ones still waiting.
    A failed write waits for the next step (logged and traced). Never raises."""
    trace_id = tracing.valid_trace_id(job.get("trace_id"))
    try:
        flush()
        fields = dict(fields, job=job["id"])
        done = _try(kind, fields, trace_id)
        if done:
            return True
        if done is False:
            with _lock:
                entry = (kind, fields, trace_id)
                if len(_pending) < PENDING_MAX and entry not in _pending:
                    _pending.append(entry)
            tracing.write_action("dev_job", "dev_job.fact", "error", "root_unavailable", trace_id,
                                 job_id=job["id"], event=kind)
    except Exception as e:  # noqa: BLE001  (a fact never stops a job)
        log(f"job {job.get('id')}: fact {kind} not written ({e!r})")
        tracing.write_action("dev_job", "dev_job.fact", "error", "writer_error", trace_id, event=kind)
    job["retry_facts"] = True
    return False


def review_fields(report, *, final=False):
    # Use the report itself. A later failure, merge review or stop can change the job verdict.
    status = "local" if report.get("unpublished") else "published"
    return {"head": report["head"], "round": report["round"],
            "verdict": loop_events.verdict_code(report.get("verdict")),
            "findings": len(report.get("findings") or []),
            "review_status": ("final_" if final else "") + status}


def report_facts(job, *, repair=False):
    """Only the live worker or a verified repair calls this. Root deduplicates stable IDs."""
    pr = job.get("pr_number")
    if not pr:
        return True
    ok = True
    if repair:
        ok = job_fact(job, "job_pr", pr=pr)
        for step in job.get("step_reports", []):
            ok &= job_fact(job, "dev_completed", pr=pr, head=step["head"], round=step["round"])
    progress = job.get("progress_reviews", 0)
    terminal = job.get("status") != "running"
    for i, report in enumerate(job.get("review_reports", [])):
        if (i < progress and repair) or (i >= progress and terminal):
            final = i >= progress and job["status"] in ("done", "failed") and not job.get("continuation_id")
            ok &= job_fact(job, "review_completed", pr=pr, **review_fields(report, final=final))
    return ok

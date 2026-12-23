"""Failed dev jobs: one read-only investigation turn per failed job, in the conversation that queued it.

Worker side (lib/devjobs/dev_jobs.py, the agent user): when a job ends "failed" (an error in run_job, a timeout or
usage-limit salvage that still fails, or the "worker restarted mid-job" sweep in dev_jobs.main), report(job)
writes SPOOL/<epoch>-<job id>.json = {"v": 1, "job": "<id>"}. Not for cancelled or done jobs, and not for a
job an investigation turn queued (origin kind "jobfail"; agent-dev refuses those anyway: no chains). The
worker never runs an agent for it.

Bridge side (like lib/chat/mail_turns.py): tick() after every SQS poll. An entry carries only a job id, and the
worker runs as the agent user, so nothing in it is trusted: the job must exist in dev_jobs.JOBS_DIR, be
"failed", have finished less than MAX_AGE ago and not have been investigated; the prompt is built here from
the job record (lib/prompts/job-failure.md). Each job is investigated at most once (DONE, recorded when the worker
takes the turn, before it runs; skipped entries are recorded too) and at most PER_DAY turns run in any 24 h
(more get a short notice with the Retry button instead). Task idle clock (lib/idle_stop.py), trace entry
"jobfail", RA_TASK_KIND=jobfail. Read-only is enforced, not only asked for: the bridge has root record the turn
(lib/tracing/turn_record.py, `ra-turn`) and, during it, the root ra-* tools refuse side effects and agent-dev / agent-tasks
refuse to queue anything, whatever the environment says (docs/ARCHITECTURE.md "Read-only turns"). The prompt puts
the job's title, error, task and log tail in an untrusted-data block with a fresh tag per run.

The turn (run): job["origin"] (agent-dev: RA_CONV_ID, RA_AGENT, RA_ACCOUNT of the chat turn that queued it)
names a conversation. When it still exists in the chat state (current or parked) with a session on the same
agent and account, that session is resumed, so the agent has the original context, and the reply is indexed
there. Otherwise (no origin, conversation gone, other agent/account, a resume error or usage limit) a fresh
conversation gets the same self-contained prompt through lib/chat/unattended_turn.py (parked as its own conversation),
walking the failed job's saved chain (route_id + route_remaining; lib/route_dispatch.py saved()), or a fresh plan on
the global chain for a job without one. Either way the reply is its own labeled message
("🛠 Job <id> failed · <title>") with a Retry button, the owner replies to it to go on there, and which
conversation is current never changes. With a dev chat set (/devchat, lib/chat/dev_chat.py) the turn and its notices go
there instead (route_of): the origin conversation is resumed only when it is in that chat. A dev chat the owner isn't
in is skipped with a "↪️ Sent here" line under the label.

A failed job's subscription event replaces the investigation (why_not).

Retry (retry(), only on the owner's tap: chat:retry:<job id> -> {"command": "retry_job"}, bridge_controls):
the job again, once, as a new job with the same task, title, repo, agent, account, chat and origin:
`--continue` its branch when that branch is on origin, else a fresh job. Never automatic. The job file is the
agent's (any turn, the read-only investigation too, can write it), so root checks it first (`sudo ra-turn verify
job`): the new job is built from root's own copy of what it signed, and a record whose task, repo, agent, account,
chat or origin changed since is refused (root writes "job retry refused" to the activity log). The branch to
continue is taken only when it is the job's own (agent/<slug>-<id>) or the one root's copy continued. One
dev_job.retry action event per tap (fixed reason codes, the new job's trace id when queued).
"""

import json
import pathlib
import re
import secrets
import threading
import time
from datetime import datetime, timezone

import accounts  # same directory
import job_routes
from chat import chat_selection
from devjobs import dev_job_cards, pr_subscriptions
import named_profiles
import route_dispatch
from chat import chat_delivery
from chat import chat_kind
from chat import conversations
from chat import dev_chat
from devjobs import dev_job_recovery
import host_config  # same directory
from ra_common import user_settings
import idle_stop  # same directory
from tracing import tracing, turn_record
from chat import unattended_turn
from chat.notice_format import BUTTON, notice

STATE = pathlib.Path.home() / ".local/state/remote-agent"
SPOOL = STATE / "job-failures"
DONE = STATE / "job-failures.json"
PROMPT = pathlib.Path(__file__).resolve().parent.parent / "prompts/job-failure.md"
NAME = re.compile(r"([0-9]{1,12})-([a-z0-9]{6})\.json")
KIND = "jobfail"          # RA_TASK_KIND, trace entry, pending-message prefix
MAX_AGE = 3 * 86400       # an older failure (the bridge was down that long) isn't investigated any more
PER_DAY = 5               # investigation turns in any 24 h
DONE_KEEP = 30 * 86400
MAX_FILE = 4096
LOG_LINES, LOG_CHARS, TASK_CHARS, ERROR_CHARS = 40, 3000, 3000, 1500
log = host_config.log
_retry_lock = threading.Lock()  # two taps on Retry at once queue one job
_done_lock = threading.Lock()


def dev_jobs():
    from devjobs import dev_jobs as dj  # lazily: dev_jobs imports this module, and a job-module bug can't stop chat
    return dj


def retry_buttons(job_id):
    return [(BUTTON["retry"], f"chat:retry:{job_id}")]


# --- Worker side -----------------------------------------------------------------------------------

def report(job, note=log, now=None):
    """The job just ended "failed": spool it for the bridge's investigation turn. Never raises."""
    try:
        if job.get("status") != "failed" or (job.get("origin") or {}).get("kind") == KIND:
            return None
        path = SPOOL / f"{int(now or time.time())}-{job['id']}.json"
        host_config.write_json(path, {"v": 1, "job": job["id"]})
        note("spooled for an investigation turn")
        return path
    except Exception as e:  # noqa: BLE001  (the worker goes on)
        note(f"couldn't spool the failure for an investigation: {e!r}")
        return None


# --- Bridge side: which failures to investigate --------------------------------------------------------

def load_done(path=None):
    """{job id: {"at": epoch, "ran": bool}}: every failure taken (ran) or skipped."""
    try:
        v = json.loads(pathlib.Path(path or DONE).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(v, dict):
        return {}
    return {k: e for k, e in v.items() if isinstance(e, dict) and type(e.get("at")) is int}


def mark_done(job_id, ran, now=None, path=None, *, reporting=False):
    now = int(now or time.time())
    with _done_lock:
        done = {k: e for k, e in load_done(path).items() if e["at"] > now - DONE_KEEP}
        if not done.get(job_id, {}).get("reporting"):
            done[job_id] = {"at": now, "ran": bool(ran), "reporting": reporting}
            host_config.write_json(path or DONE, done)


def claim_report(job_id, ran, now=None):
    """Serialize the investigation or limit notice with the Feed taking the result."""
    job = load(job_id) or {"id": job_id}
    try:
        with pr_subscriptions.locked() as st:
            taken = any(job_id in s.get("jobs", []) for s in st["subs"].values() if s.get("card"))
            mark_done(job_id, ran, now, reporting=not taken)
    except (OSError, ValueError):
        # An unreadable subscription store must not suppress the ordinary failure report.
        dev_jobs().job_action(job, "failure_report", "error", "claim_unavailable")
        mark_done(job_id, ran, now, reporting=True)
        taken = False
    reason = "subscription" if taken else "investigation" if ran else "limit_notice"
    dev_jobs().job_action(job, "failure_report", "ok", reason)
    return not taken


def ran_since(done, since):
    """Investigations run since `since`."""
    return len(investigation_times(done, since))


def investigation_times(done, since):
    return [e["at"] for e in done.values() if e.get("ran") and e["at"] > since]


def load(job_id):
    """The job record, or None."""
    try:
        job = dev_jobs().load_job(job_id)
    except (ValueError, OSError):
        return None
    return job if isinstance(job, dict) and job.get("id") == job_id else None


def finished_at(job):
    try:
        return int(datetime.strptime(str(job.get("finished")), "%Y-%m-%dT%H:%M:%SZ")
                   .replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return 0


def why_not(job, now):
    """Why this job gets no investigation, or None."""
    if not job:
        return "no such job"
    if job.get("status") != "failed":
        return f"it is {job.get('status')}"
    if finished_at(job) < now - MAX_AGE:
        return "it failed too long ago"
    if (job.get("origin") or {}).get("kind") == KIND:
        return "an investigation turn queued it"
    if pr_subscriptions.reported(job["id"]):
        return "a PR subscription reports it in its conversation"
    return None


def waiting(now=None):
    """Spooled failures to investigate, oldest first."""
    now = int(now or time.time())
    try:
        names = sorted(p.name for p in SPOOL.iterdir())
    except OSError:
        return []
    done, out = load_done(), []
    for name in names:
        m = NAME.fullmatch(name)
        if not m:
            continue
        key = job_id = m.group(2)
        if key in done or int(m.group(1)) < now - MAX_AGE or any(k == key for k, _ in out):
            (SPOOL / name).unlink(missing_ok=True)
            continue
        try:
            entry = json.loads((SPOOL / name).read_text(encoding="utf-8")[:MAX_FILE])
        except (OSError, ValueError, UnicodeDecodeError):
            entry = None
        ok = isinstance(entry, dict) and entry.get("v") == 1 and entry.get("job") == job_id
        job = load(job_id) if ok else None
        if ok and job and pr_subscriptions.awaiting_delivery(job_id):
            continue  # leave the spool intact until activation, delivery or cancellation
        why = why_not(job, now) if ok else "not a valid spool entry"
        if why:
            log(f"job failure {name}: {why}; not run")
            mark_done(key, False, now)
            continue
        out.append((key, job))
    return out


def route_of(bridge, job):
    """(chat, note): the dev chat when the owner set one (/devchat, lib/chat/dev_chat.py route(): checked that the
    owner is in it, a migrated group followed), else the job's chat when it's an allowlisted one (the record is the
    agent's), else the owner's. Keep the skipped group's failure for the reply or failure notice."""
    cid = str(job.get("chat_id") or "")
    default = cid if cid in bridge.allowed else bridge.owner
    chat, fallback = bridge.notices.dev_route(default, bridge.owner)
    if not fallback and chat_kind.is_group(cid) and str(chat) == str(bridge.owner):
        fallback = chat_delivery.Fallback(cid, "check_failed")
    return chat, fallback


def chat_of(bridge, job):
    return route_of(bridge, job)[0]


def can_use_origin(notices, chat, owner, allowed, *, cached=True):
    """Apply the bridge's sender allowlist and check the owner's group membership."""
    return str(owner) in allowed and (chat == str(owner) or (
        chat_kind.is_group_text(chat) and dev_chat.owner_in(notices.groups, chat, owner, follow_migration=False,
                                                            cached=cached) is True))


def tick(bridge, now=None):
    """Queue the failed jobs not investigated yet (Bridge.run, after each SQS poll). bridge.owner None: off.
    Never raises: a bug here mustn't hold up the poll loop's other work (idle notices)."""
    if not bridge.owner:
        return
    try:
        _tick(bridge, int(now or time.time()))
    except Exception as e:  # noqa: BLE001
        log(f"failed-job investigations: {e!r}")


def _tick(bridge, now):
    limit = None
    for key, job in waiting(now):
        job_id = job["id"]
        mid = f"{KIND}:{key}"
        with bridge.cond:
            if mid in bridge.pending or mid in bridge.done:
                continue
            queued = sum(1 for i in bridge.pending.values() if i["body"].get(KIND))
        chat_id, chat_note = route_of(bridge, job)
        if limit is None:
            limit = host_config.operational_limit("dev_investigations", 0)
        recent = investigation_times(load_done(), now - 86400)
        if len(recent) + queued >= limit:
            if not claim_report(job_id, False, now):
                continue
            log(f"job {job_id} failed: {limit} investigations in 24 h already, not investigated")
            text = notice(f"🛠 Job {job_id} not investigated",
                          ("Limit", f"{limit} automatic investigations per rolling 24 h"),
                          ("Resets", user_settings.local_reset(user_settings.rolling_reset(recent, limit - queued),
                                                              host_config.zone(host_config.owner_tz_name()))),
                          "Ask about it in chat (/job for its log), or tap Retry.")
            bridge.notices.send_dev(bridge.owner, text, bridge.owner, (KIND, job_id), None,
                                    buttons=retry_buttons(job_id), trace_id=job.get("trace_id"))
            continue
        body = {"chat_id": chat_id, "user_id": bridge.owner,
                KIND: {"job": job_id},
                "delivery_fallback": chat_note}
        activity = bridge.activity()  # outside the lock: runs provider.sh
        with bridge.cond:
            bridge.enqueue(mid, {"handle": None, "sent": now * 1000, "jobfail_id": key,
                                 "body": body})
            bridge.mark(idle_stop.on_task_queued(bridge.marker, task_id(job_id), activity, now))
        log(f"investigation of failed job {job_id} queued")


def taken(item):
    """The worker took a pending item: an investigation is recorded as done before it runs."""
    if item.get("jobfail_id"):
        try:
            claim_report(item["jobfail_id"], True)
        except OSError as e:
            log(f"couldn't record the investigation of job {item['jobfail_id']} as done: {e!r}")


def task_id(job_id):
    return f"{KIND}-{job_id}"


def task_of(body):
    """{"id"} of a queued investigation's body for the idle marker, or {}."""
    j = body.get(KIND)
    return {"id": task_id(j.get("job"))} if isinstance(j, dict) else {}


def task(job):
    """The task-like dict for the idle marker, the trace and the conversation title."""
    return {"id": task_id(job["id"]), "summary": f"Job {job['id']} failed", "icon": "🛠"}


# --- Bridge side: the turn -----------------------------------------------------------------------------

def tail(job):
    try:
        text = (dev_jobs().JOBS_DIR / f"{job['id']}.log").read_text(errors="replace")
    except OSError:
        return "(no log)"
    text = "\n".join(text.strip().splitlines()[-LOG_LINES:])
    return text[-LOG_CHARS:] or "(empty)"


def untrusted(text):
    """Text for the untrusted block. Lines starting with <<< or >>> get a "| " prefix, so nothing in the data looks
    like a marker line (the tag is fresh each run anyway)."""
    return "\n".join(("| " + line) if line.lstrip().startswith(("<<<", ">>>")) else line
                     for line in str(text).splitlines()) or "-"


def prompt(job, resumed=False, tag=None, *, include_diagnostics=True):
    """The agent's prompt (lib/prompts/job-failure.md filled in from the job record). Title, error, task and log tail go
    into an untrusted-data block with a fresh random tag (like ra-calendar's): they hold the dev and review
    agents' output, which can quote PR comments or CI output."""
    tag = tag or secrets.token_hex(4)
    values = {"CONTEXT": "You queued this job earlier in this conversation.\n\n" if resumed else "",
              "JOB": job["id"], "TITLE": untrusted(job.get("title") or "-"), "REPO": job.get("repo") or "-",
              "BRANCH": job.get("branch") or "- (none yet)",
              "LINK": job.get("pr_url") or job.get("compare_url") or "-",
              "PROFILE": dev_job_cards.profile_label(job),
              "CREATED": job.get("created") or "-", "FINISHED": job.get("finished") or "-",
              "ERROR": untrusted(str(job.get("error") or "-")[:ERROR_CHARS]) if include_diagnostics else "[omitted]",
              "TASK": untrusted(str(job.get("task") or "")[:TASK_CHARS]),
              "LOG": untrusted(tail(job)) if include_diagnostics else "[omitted]",
              "TAG": tag}
    # One pass over the template: a value with "{TAG}" (or any placeholder) in it stays as it is.
    return re.sub(r"\{([A-Z]+)\}", lambda m: values.get(m.group(1), m.group(0)), PROMPT.read_text())


class Run:
    """unattended_turn's bookkeeping: a "❌ Not run" notice with the Retry button, no emails. owner: the owner's
    private chat, for a chat that's gone (lib/chat/chat_delivery.py)."""

    def __init__(self, job, owner=None, fallback=None, chat=None):
        self.job, self.fallback_note, self.owner = job, None, owner
        self.buttons = retry_buttons(job["id"])
        self.delivery_fallback = fallback
        is_dev = fallback.reason == "owner_absent" if fallback else str(chat) == dev_chat.get()
        self.what = ("devchat" if is_dev else KIND, job["id"])
        self.group_title = dev_chat.title() if is_dev else None

    def not_run(self, notices, chat_id, label, reason, *extra, trace=None):
        text = notice(label, "❌ Not investigated", ("Reason", reason), *extra,
                      "Ask about it in chat (/job for its log), or tap Retry.")
        chat_delivery.send(notices, chat_id, text,
                           self.owner, self.what, fallback=self.delivery_fallback, trace_id=(trace or {}).get("trace_id"),
                           group_title=self.group_title, report_what=(KIND, self.job["id"]), buttons=self.buttons)

    def use_fallback(self, agent, account, trace):
        return dict(trace, fallback=True)

    def finished(self, trace):
        pass


def resumable(state, lock, chat_id, job, agents):
    """(conv_id, agent, account, session, model) of the job's origin conversation when it can be resumed, else
    None. model: the conversation's own (/new deepseek pro), or None."""
    o = job.get("origin") if isinstance(job.get("origin"), dict) else {}
    cid = o.get("conv_id")
    if state is None or lock is None or not isinstance(cid, str) or not cid:
        return None
    with lock:
        conv = conversations.get(state.get(str(chat_id)) or {}, cid)
    if not conv or not conv.get("session") or conv.get("gateway_work"):
        return None
    identity = origin_identity(conv, o, agents)
    if not identity:
        return None
    return cid, *identity, conv["session"], chat_selection.chat_model(conv), conv.get("profile_id")


def origin_identity(conv, origin, agents):
    """(agent, account) conversation `conv` resumes under, when they are what `origin` recorded (a job's origin, a
    PR subscription's: lib/devjobs/pr_sub_turns.py resumable) and the agent is available; else None (switched
    to another agent or account since: start fresh, or for a subscription, its session is gone)."""
    agent, account = chat_selection.chat_agent(conv), chat_selection.resume_account(conv) or accounts.default()
    if agent not in agents or agent != origin.get("agent") or account != (origin.get("account") or accounts.default()):
        return None
    return agent, account


def resume(tb, notices, msg, job, origin, label, trace, state, lock, run):
    """The turn in the origin conversation. -> False when it couldn't run there (go fresh instead)."""
    cid, agent, account, session, model, profile_id = origin
    try:
        options = named_profiles.launch_options(profile_id, agent)
    except ValueError:
        return False
    if options:
        account = options["destination"].account
    chat_id = msg["chat_id"]
    text = prompt(job, resumed=True)
    new_session, reply, limit = tb.run_agent(agent, session, text, chat_id, msg.get("user_id"), account=account,
                                             trace=trace, task_kind=KIND, conv_id=cid, model=model, **options)

    def record(outcome=None, sent=None, conv_id=cid):
        unattended_turn.record_result(notices, chat_id, KIND, trace, prompt(job, resumed=True, include_diagnostics=False),
                                      agent=agent, profile_id=profile_id, conv_id=conv_id,
                                      sent=sent, reply=reply, outcome=outcome)

    if limit is not None or trace.get("outcome") == "error" or not new_session:
        record(trace.get("outcome") if trace.get("outcome") in ("aborted", "refused") else "error")
        log(f"job {job['id']}: couldn't resume conversation {cid} ({'usage limit' if limit else 'error'}); "
            "investigating in a fresh one")
        return False
    if tb.no_update(reply):
        record("no_update")
        log(f"job {job['id']}: {tb.NO_UPDATE}, nothing sent")
        return True
    sent = unattended_turn.send(tb, notices, chat_id, label, None, agent, reply, account, run.buttons,
                                msg.get("user_id"), run.what, fallback=run.delivery_fallback,
                                trace_id=trace["trace_id"], group_title=run.group_title, report_what=(KIND, job["id"]))
    parked = unattended_turn.park_resumed(tb, state, lock, chat_id, cid, sent, dict(task(job), run_profile_id=profile_id),
                                         agent, account, new_session, text, reply)
    record(sent=sent, conv_id=parked or cid)
    return True


def run(tb, notices, agents, msg, state=None, lock=None):
    """The worker runs one investigation (turn_core.handle)."""
    job_id = str((msg.get(KIND) or {}).get("job") or "")
    job = load(job_id)
    why = why_not(job, int(time.time()))
    if why:
        return log(f"investigation of job {job_id} skipped: {why}")
    chat_id, owner, t = msg["chat_id"], msg.get("user_id"), task(job)
    label = t["summary"]
    title = job.get("title")
    label = f"🛠 {label}" + (f" · {title}" if title else "")
    trace = {"trace_id": tracing.new_trace_id(), "entry": KIND, "task_id": t["id"], "attachments": 0}
    r = Run(job, owner, msg.get("delivery_fallback"), chat_id)
    origin = resumable(state, lock, chat_id, job, agents)
    if origin and resume(tb, notices, msg, job, origin, label, trace, state, lock, r):
        return
    try:
        candidates = route_dispatch.saved(job, KIND, tb.default_agent())
    except job_routes.RouteError as e:
        job_routes.record(None, "error", "rules_unreadable", trace["trace_id"], task_id=t["id"])
        result = r.not_run(notices, chat_id, label, f"the routing rules can't be read ({e})", trace=trace)
        unattended_turn.record_result(notices, chat_id, KIND, trace, prompt(job, include_diagnostics=False), outcome="error")
        return result
    log(f"investigating failed job {job_id} on {candidates[0].label()} "
        "in a fresh conversation")
    unattended_turn.run(tb, notices, agents, msg, r, label, prompt(job), trace, t, KIND,
                        state, lock, buttons=r.buttons, candidates=candidates,
                        transcript_prompt=prompt(job, include_diagnostics=False))


# --- Retry (the owner's tap) ------------------------------------------------------------------------------

def retry(job_id, branch_on_origin=None, *, trace_id=None):
    """Re-queue failed job `job_id` once (module docstring). -> the notice for the owner."""
    dj = dev_jobs()
    on_origin = branch_on_origin or dev_job_recovery.branch_on_origin
    job_id = str(job_id or "")
    trace_id = tracing.valid_trace_id(trace_id) or tracing.new_trace_id()

    def refused(reason, why, **meta):
        tracing.write_action("dev_job", "dev_job.retry", "refused", reason, trace_id, **meta)
        return notice("⚠️ Not retried", ("Job", job_id), ("Reason", why))

    with _retry_lock:
        try:
            job = dj.load_job(job_id)
        except (ValueError, OSError):
            tracing.write_action("dev_job", "dev_job.retry", "refused", "not_found", trace_id)
            return notice("❓ Job not found", ("Job", job_id), "See /jobs.")
        if job.get("status") != "failed":
            return refused("not_failed", f"it is {job.get('status')}", job_id=job_id)
        if job.get("retried_as"):
            return refused("already_retried", f"already retried as job {job['retried_as']}", job_id=job_id)
        kept, problem, root_said_no = turn_record.verify_job(job, trace_id=trace_id)
        if problem:
            log(f"job {job_id} not retried: {problem}")
            return refused("unverified" if root_said_no else "root_unavailable", problem, job_id=job_id)
        account = dj.job_account(kept)
        if not kept.get("route_id") and not kept.get("expected_head") and not kept.get("start_head"):
            try:
                accounts.require_logged_in(kept.get("agent") or "", account)
            except ValueError as e:
                return refused("not_logged_in", str(e), job_id=job_id)
        kept_cont = kept.get("continues") if isinstance(kept.get("continues"), dict) else None
        branch, cont = job.get("branch"), None
        if not (isinstance(branch, str) and (branch.endswith(f"-{job_id}") or branch == (kept_cont or {}).get("branch"))):
            branch = None  # not this job's own branch: the record may have been changed
        try:
            dj.check_job_branch(branch or "", job.get("base"))
            if not kept.get("expected_head") and on_origin(dj.WORKSPACE / kept["repo"], branch):
                cont = {"branch": branch}
        except ValueError:
            pass
        if cont is None and kept_cont and kept_cont.get("pr"):
            cont, branch = {"pr": kept_cont["pr"]}, f"#{kept_cont['pr']}"
        if kept.get("review_only") and cont is None:
            return refused("review_only_no_pr", "a review-only job needs its PR's branch on origin", job_id=job_id)
        new = dj.new_job(kept["repo"], kept["task"], kept.get("title"), kept.get("agent"), account,
                         kept.get("chat_id"), origin=kept.get("origin"), continues=cont, retry_of=job_id,
                         after=kept.get("after"), keep_hold=kept.get("keep_hold"), review_only=kept.get("review_only"),
                         expected_head=kept.get("expected_head"), start_head=kept.get("start_head"),
                         expected_repo=kept.get("expected_repo"),
                         max_rounds=kept.get("max_rounds"), target_repo=kept.get("target_repo"),
                         **dj.route_fields(kept))
        try:
            dj.queue_job(new, trace_id=trace_id)
        except ValueError as e:
            return refused("not_signed", str(e), job_id=job_id)
        job["retried_as"] = new["id"]
        dj.save_job(job)
    tracing.write_action("dev_job", "dev_job.retry", "ok", None, trace_id, job_id=job_id, new_job=new["id"],
                         continued=bool(cont))
    log(f"job {job_id} retried as {new['id']}" + (f", continuing {branch}" if cont else ""))
    return notice(f"🛠 Job {new['id']} queued", ("Retry of", job_id), ("Branch", f"{branch} (continued)" if cont else None),
                  ("Mode", "review only" if new.get("review_only") else None),
                  None if cont else "It starts over from the default branch.", f"/stopjob {new['id']} cancels it.")

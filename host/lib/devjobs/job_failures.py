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

Decision turns (lib/devjobs/dev_job_decision.py): report_decision spools a job that needs an early or final
choice. The bridge starts a fresh, read-only conversation on the decision route, in the origin chat when
available; for a PR a conversation subscribed to (lib/devjobs/pr_subscriptions.py take_decision) it resumes that
conversation instead (subscribed_decision), with the same card, buttons and choices. A failed job whose PR has a
subscription gets that subscription's event in place of an investigation (why_not). Its reply carries the owner's choice buttons. If no profile answers, the bridge sends the findings
and buttons itself. These turns use task id "jobdecide-<id>" and done key "<id>.decide" and don't count
toward the investigation limit.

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
import types
from datetime import datetime, timezone

import accounts  # same directory
import job_routes
from chat import chat_selection
from devjobs import dev_job_cards, dev_job_decision, dev_job_gates, pr_subscriptions
import named_profiles
import route_dispatch
from chat import chat_delivery
from chat import chat_kind
from chat import conversations
from chat import dev_chat
from chat.owner_notice import CommandButton, Origin
from devjobs import dev_job_recovery
import host_config  # same directory
from ra_common import user_settings
import idle_stop  # same directory
from tracing import tracing, turn_record
from chat import unattended_turn
from chat.notice_format import BUTTON, Detailed, notice, shorten

STATE = pathlib.Path.home() / ".local/state/remote-agent"
SPOOL = STATE / "job-failures"
DONE = STATE / "job-failures.json"
PROMPT = pathlib.Path(__file__).resolve().parent.parent / "prompts/job-failure.md"
DECISION_PROMPT = pathlib.Path(__file__).resolve().parent.parent / "prompts/job-decision.md"
NAME = re.compile(r"([0-9]{1,12})-([a-z0-9]{6})(\.decide)?\.json")
DECIDE = ".decide"        # spool name and done-key suffix of a decision turn
KIND = "jobfail"          # RA_TASK_KIND, trace entry, pending-message prefix
MAX_AGE = 3 * 86400       # an older failure (the bridge was down that long) isn't investigated any more
PER_DAY = 5               # investigation turns in any 24 h
DONE_KEEP = 30 * 86400
MAX_FILE = 4096
LOG_LINES, LOG_CHARS, TASK_CHARS, ERROR_CHARS = 40, 3000, 3000, 1500
DECISION_BUTTONS = {"continue": "Continue", "accept": "Accept", "stop": "Stop",
                    "more3": "+3 Rounds", "more1": "+1 Round", "release": "Release"}
CARD_REPLY_CHARS = 2900  # leave room for the title, a delivery note and the tap result
log = host_config.log
_retry_lock = threading.Lock()  # two taps on Retry at once queue one job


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


def report_decision(job, note=log, now=None):
    """The job just ended and needs the owner's decision: spool its decision turn. Never raises."""
    try:
        if (job.get("origin") or {}).get("kind") == KIND:
            return None
        path = SPOOL / f"{int(now or time.time())}-{job['id']}{DECIDE}.json"
        host_config.write_json(path, {"v": 1, "job": job["id"], "decide": True, "kind": job["decision"]["kind"]})
        note("spooled for a decision turn")
        return path
    except Exception as e:  # noqa: BLE001  (the worker goes on)
        note(f"couldn't spool the decision turn: {e!r}")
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


def mark_done(job_id, ran, now=None, path=None):
    now = int(now or time.time())
    done = {k: e for k, e in load_done(path).items() if e["at"] > now - DONE_KEEP}
    done[job_id] = {"at": now, "ran": bool(ran)}
    host_config.write_json(path or DONE, done)


def ran_since(done, since):
    """Investigations run since `since` (decision turns don't count toward PER_DAY)."""
    return len(investigation_times(done, since))


def investigation_times(done, since):
    return [e["at"] for k, e in done.items() if e.get("ran") and e["at"] > since and not k.endswith(DECIDE)]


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


def why_not(job, now, decide=False):
    """Why this job gets no investigation (decide: no decision turn), or None."""
    if not job:
        return "no such job"
    if decide:
        if not dev_job_decision.pending(job):
            return f"it doesn't wait for a decision (it is {job.get('status')})"
        if newer := dev_job_decision.newer_continuation(job, dev_jobs().list_jobs()):
            return f"the newer job {newer['id']} replaced it"
    elif job.get("status") != "failed":
        return f"it is {job.get('status')}"
    if not decide and finished_at(job) < now - MAX_AGE:
        return "it failed too long ago"
    if (job.get("origin") or {}).get("kind") == KIND:
        return "an investigation turn queued it"
    if not decide and pr_subscriptions.reported(job["id"]):
        return "a PR subscription reports it in its conversation"
    return None


def waiting(now=None):
    """[(done key, job, decide)] of spooled failures to investigate and decisions to ask for, oldest first (done
    key: the job id, or "<id>.decide"). A bad entry is recorded as done (skipped) and its file removed, like an
    entry already done or too old."""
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
        job_id, decide = m.group(2), bool(m.group(3))
        key = job_id + (DECIDE if decide else "")
        if key in done or int(m.group(1)) < now - MAX_AGE or any(k == key for k, _, _ in out):
            (SPOOL / name).unlink(missing_ok=True)
            continue
        try:
            entry = json.loads((SPOOL / name).read_text(encoding="utf-8")[:MAX_FILE])
        except (OSError, ValueError, UnicodeDecodeError):
            entry = None
        ok = (isinstance(entry, dict) and entry.get("v") == 1 and entry.get("job") == job_id
              and bool(entry.get("decide")) == decide)
        job = load(job_id) if ok else None
        if decide and job and entry.get("kind") != (job.get("decision") or {}).get("kind"):
            ok = False
        if ok and job and pr_subscriptions.awaiting_delivery(job_id, decide):
            continue  # leave the spool intact until activation, delivery or cancellation
        why = why_not(job, now, decide) if ok else "not a valid spool entry"
        if why:
            log(f"job {'decision' if decide else 'failure'} {name}: {why}; not run")
            mark_done(key, False, now)
            continue
        out.append((key, job, decide))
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
    for key, job, decide in waiting(now):
        job_id = job["id"]
        mid = f"{KIND}:{key}"
        with bridge.cond:
            if mid in bridge.pending or mid in bridge.done:
                continue
            queued = sum(1 for i in bridge.pending.values()
                         if i["body"].get(KIND) and not i["body"][KIND].get("decide"))
        chat_id, chat_note = route_of(bridge, job)
        if not decide and limit is None:
            limit = host_config.operational_limit("dev_investigations", 0)
        recent = investigation_times(load_done(), now - 86400) if not decide else []
        if not decide and len(recent) + queued >= limit:
            mark_done(job_id, False, now)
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
                KIND: {"job": job_id, "decide": True} if decide else {"job": job_id},
                "delivery_fallback": chat_note}
        origin_chat = str(job.get("chat_id") or "")
        if (decide and origin_chat != str(chat_id)
                and can_use_origin(bridge.notices, origin_chat, bridge.owner, bridge.allowed)):
            body.update(chat_id=origin_chat, delivery_fallback=None, decision_backup=(chat_id, chat_note))
        activity = bridge.activity()  # outside the lock: runs provider.sh
        with bridge.cond:
            bridge.enqueue(mid, {"handle": None, "sent": now * 1000, "jobfail_id": key,
                                 "body": body})
            bridge.mark(idle_stop.on_task_queued(bridge.marker, task_id(job_id, decide), activity, now))
        log(f"{'decision turn for' if decide else 'investigation of failed'} job {job_id} queued")


def taken(item):
    """The worker took a pending item: an investigation is recorded as done before it runs."""
    if item.get("jobfail_id"):
        try:
            mark_done(item["jobfail_id"], True)
        except OSError as e:
            log(f"couldn't record the investigation of job {item['jobfail_id']} as done: {e!r}")


def task_id(job_id, decide=False):
    return f"{'jobdecide' if decide else KIND}-{job_id}"


def task_of(body):
    """{"id"} of a queued investigation's (or decision turn's) body for the idle marker, or {}."""
    j = body.get(KIND)
    return {"id": task_id(j.get("job"), bool(j.get("decide")))} if isinstance(j, dict) else {}


def task(job, decide=False):
    """The task-like dict for the idle marker, the trace and the conversation title."""
    what = "needs a decision" if decide else "failed"
    return {"id": task_id(job["id"], decide), "summary": f"Job {job['id']} {what}", "icon": "🛠"}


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


def decision_prompt(job, tag=None):
    """The brief excerpt, review history and fix reports, framed as untrusted data."""
    tag = tag or secrets.token_hex(4)
    d = job["decision"]
    rounds = []
    for review in d.get("history") or [{"round": d["round"], "findings": d.get("findings")}]:
        findings = "\n".join(f"- {line}" for line in review.get("findings") or []) or "- None"
        rounds.append(f"Review {review['round']}\n{findings}")
    fixes = []
    for fix in job.get("fix_summaries", []):
        where = " of the previous job" if fix.get("previous_job") else ""
        stage = fix.get("stage")
        heading = (f"Check fix after review {fix['round']}{where}" if stage == "fix_check" else
                   "Check fix after the first dev turn" if stage == "dev_check" else
                   f"Check fix after merging the base before review {fix['round']}" if stage == "sync_check" else
                   f"Fix after review {fix['round']}{where}")
        fixes.append(f"{heading}\n{fix['summary']}")
    choices = ("**continue** (one fix and review round), **accept** (record PR follow-ups), or "
               "**stop** (release the files and leave the PR open)" if d["kind"] == "early" else
               "**more3** (up to three fix and review rounds), **more1** (one fix and review round), or "
               "**release** (release the files and leave the PR open)")
    values = {"JOB": job["id"], "TITLE": untrusted(job.get("title") or "-"),
              "LINK": untrusted(job.get("pr_url") or job.get("compare_url") or "-"),
              "BRIEF": untrusted("\n".join(job.get("task", "").strip().splitlines()[:8])[:1000]),
              "ROUND": str(d["round"]), "MAX": str(dev_job_cards.review_rounds(job)), "KIND": d["kind"],
              "CHOICES": choices, "RELEASED": "yes" if d["state"] == "timeout" else "no",
              "HISTORY": untrusted("\n\n".join(rounds)), "FIXES": untrusted("\n\n".join(fixes)), "TAG": tag}
    return re.sub(r"\{([A-Z]+)\}", lambda m: values.get(m.group(1), m.group(0)), DECISION_PROMPT.read_text())


def card_reply(reply, kind):
    """Remove the final machine line even when its choice is invalid."""
    lines = reply.strip().splitlines()
    marker = lines[-1].strip() if lines else ""
    if not marker.lstrip("`*_").startswith("DECISION:"):
        return reply.strip(), None
    choice = marker.removeprefix("DECISION: ").strip()
    return "\n".join(lines[:-1]).rstrip(), choice if choice in dev_job_decision.CHOICES[kind] else None


def decision_buttons(job, recommendation=None):
    buttons = []
    for choice in dev_job_decision.CHOICES[job["decision"]["kind"]]:
        label = DECISION_BUTTONS[choice]
        buttons.append(CommandButton(f"⭐ {label}" if choice == recommendation else label,
                                     "decide_job", f"{job['id']}:{choice}"))
    return buttons


def decision_card(job, label, reply="", recommendation=None, profile=None, fallback_note=None):
    decision = job["decision"]
    findings = decision.get("findings") or []
    choices = ("Continue runs one more round. Accept records PR follow-ups. Stop releases the files."
               if decision["kind"] == "early" else
               "Choose up to three more rounds or one more round. Release frees the files and leaves the PR open.")
    status = ("Files already released." if decision["state"] == "timeout" else
              "Files are released after 4 h. You can still decide later.")
    current = job.get("decision_findings")
    blockers = sum(f.get("severity") == "blocker" for f in current or [])
    summary = notice(label, ("Repo", job.get("repo")), ("Review", decision["round"]),
                     ("Open findings", len(current if current is not None else findings)),
                     ("⚠️ Blockers", blockers) if blockers else None,
                     ("Link", job.get("pr_url") or job.get("compare_url")), choices, status,
                     fallback_note, ("Profile", profile), ("Agent recommendation", DECISION_BUTTONS.get(recommendation)) if reply
                     else "No recommendation: agent unavailable")
    detail = "Agent assessment (unverified):\n" + reply if reply else "\n".join(f"· {line}" for line in findings)
    return Detailed.build(summary, detail)


def subscribed_decision(tb, notices, agents, msg, job, prompt_text, trace, state, lock, allowed):
    """A subscribed PR's decision turn in the subscribing conversation (pr_subscriptions.take_decision): ->
    (result like unattended_turn.dispatch's, (conv id, subscription record, prompt, its chat)), or None (no
    subscription holds this decision turn). On failure send the usual digest and choices with one notice on
    the card. Never retry a subscribed decision under another profile."""
    from devjobs import pr_sub_turns
    taken = pr_subscriptions.take_decision(job["id"])
    if not taken:
        return None
    kept, sub, ev = taken
    ev["last"] = False  # only current_pr can establish a terminal no-PR decision
    trace.update(origin_trace_id=trace["trace_id"], trace_id=ev["trace_id"])
    if not kept:
        return None, (None, sub, "", msg["chat_id"], ev)
    chat = str(kept["origin"]["chat_id"])
    available = can_use_origin(notices, chat, msg.get("user_id"), allowed, cached=False)
    kept, pr, unavailable = pr_sub_turns.current_pr(sub, kept, ev, job)
    if not kept:
        pr_subscriptions.trace("turn", "skipped", "unverified", ev["trace_id"], sub=sub["id"])
        pr_subscriptions.note(sub, ev, "skipped", "unverified")
        return None, (None, sub, "", msg["chat_id"], ev)
    origin = available and pr_sub_turns.resumable(state, lock, chat, kept, agents)

    def session_gone():
        ended = pr_subscriptions.end(sub["id"], "session_gone", ev["trace_id"])
        ev["notice"] = "Session gone. Subscription ended." if ended else "Session gone. Cancellation pending."
        ev["last"] = False  # already ending, including when root has to be asked again
        pr_subscriptions.note(sub, ev, "notice", "session_gone")
        return None, (None, sub, "", chat if available else msg["user_id"], ev)

    if not origin:
        pr_subscriptions.trace("turn", "skipped", "not_resumable", ev["trace_id"], sub=sub["id"])
        return session_gone()
    cid, dest, session, options, _ = origin
    if unavailable:
        pr_subscriptions.trace("turn", "skipped", "github_error", ev["trace_id"], sub=sub["id"])
        pr_subscriptions.note(sub, ev, "failed", "github_error")
        ev["notice"] = "Assessment skipped (GitHub unavailable). " + pr_sub_turns.delivery_status(kept, ev)
        return None, (cid, sub, "", chat, ev)
    pr_subscriptions.trace("turn", "ok", "started", ev["trace_id"], sub=sub["id"], event="job", grant=False)
    text = pr_sub_turns.decision_context(kept, sub, ev, pr) + prompt_text
    reply = tb.run_agent(dest.agent, session, text, chat, msg.get("user_id"), account=dest.account,
                         trace=trace, task_kind=pr_subscriptions.KIND, conv_id=cid, model=dest.alias, **options)
    if reason := pr_sub_turns.failure_reason(reply[0], reply[2], trace):
        pr_subscriptions.trace("turn", "error", reason, ev["trace_id"], sub=sub["id"])
        if reason == "session_gone":
            return session_gone()
        pr_subscriptions.note(sub, ev, "failed", reason)
        ev["notice"] = f"Assessment skipped ({reason.replace('_', ' ')}). " + pr_sub_turns.delivery_status(kept, ev)
        return None, (cid, sub, text, chat, ev)
    selected = types.SimpleNamespace(agent=dest.agent, candidate=types.SimpleNamespace(id=dest.ref.id),
                                     destination=types.SimpleNamespace(account=dest.account))
    return (selected, reply, trace), (cid, sub, text, chat, ev)


def run_decision(tb, notices, agents, msg, job, label, trace, task, state, lock, allowed):
    """Deliver and index the decision reply, or deliver the digest when no profile can answer."""
    chat, owner = msg["chat_id"], msg.get("user_id")
    prompt_text = decision_prompt(job)
    transcript_prompt = f"{label}\n\n{job.get('task') or ''}"
    outcome = "refused"
    subscribed = subscribed_decision(tb, notices, agents, msg, job, prompt_text, trace, state, lock, allowed)
    if subscribed:
        result, subscribed = subscribed
        chat = subscribed[3]  # the card and its assessment go to the subscribing conversation's chat
        msg = dict(msg, chat_id=chat, decision_backup=None, delivery_fallback=None)
    run = Run(job, owner, msg.get("delivery_fallback"), chat, decide=True)
    if not subscribed:
        try:
            candidates = route_dispatch.plan("decision", tb.default_agent())
            result, _ = unattended_turn.dispatch(tb, agents, msg, run, prompt_text, trace, KIND, candidates)
        except job_routes.RouteError:
            job_routes.record(None, "error", "rules_unreadable", trace["trace_id"], task_id=task["id"])
            result = None
            outcome = "error"
    selected, session, reply, recommendation = None, None, "", None
    if result:
        selected, (session, raw_reply, limit), trace = result
        # The provider may already have used tools. Only replay-safe refusals advance the route.
        if trace.get("outcome") == "ok" and limit is None and session and raw_reply and not tb.no_update(raw_reply):
            reply, recommendation = card_reply(raw_reply, job["decision"]["kind"])
        outcome = "refused" if limit is not None else trace.get("outcome") or "refused"
        if outcome == "ok" and not reply:
            outcome = "no_update" if tb.no_update(raw_reply) else "error"
    delivery = dict(fallback=run.delivery_fallback, trace_id=trace["trace_id"], group_title=run.group_title,
                    report_what=(KIND, job["id"]))
    if msg.get("decision_backup"):
        def alternate(text, **options):
            backup, note = notices.dev_route(owner, owner)
            if str(backup) in (str(owner), str(chat)):
                return None
            # The route may rely on a cached answer. Only a fresh positive check sends the card to a group.
            if dev_chat.owner_in(notices.groups, backup, owner, follow_migration=False, cached=False) is not True:
                return None
            return notices.send_dev(backup, text, owner, run.what, note, trace_id=trace["trace_id"], **options)

        delivery["alternate"] = alternate
    buttons = decision_buttons(job, recommendation)
    if reply:
        reply = reply[:CARD_REPLY_CHARS].rstrip() + ("…" if len(reply) > CARD_REPLY_CHARS else "")
        agent = selected.agent
        card = decision_card(job, label, reply, recommendation, chat_selection.name(selected.candidate.id))
    else:
        card = decision_card(job, label, fallback_note=subscribed[4].get("notice") if subscribed else None)
    sent = chat_delivery.send(notices, chat, card, owner, run.what, buttons=buttons, **delivery)
    dev_job_gates.remember_card(job["id"], "decision", sent,
                                dev_job_decision.attestation(dev_job_decision.review_snapshot(job)),
                                {button.token: button.label for button in buttons}, card)
    if subscribed:
        pr_subscriptions.trace("turn", "ok" if sent.ids else "error", "delivered" if sent.ids else "delivery_failed",
                               trace["trace_id"], sub=subscribed[1]["id"])
        pr_subscriptions.note(subscribed[1], subscribed[4], "delivered" if sent.ids else "failed",
                              None if sent.ids else "delivery_failed")
        if subscribed[4]["last"]:
            pr_subscriptions.end(subscribed[1]["id"], "no_pr", trace["trace_id"])
    if reply and subscribed:
        cid, sub, text, sub_chat, _ = subscribed
        conv_id = unattended_turn.park_resumed(tb, state, lock, sub_chat, cid, sent, task, agent,
                                               selected.destination.account, session, text, reply) or cid
        unattended_turn.record_result(notices, chat, "decision", trace, transcript_prompt, agent=agent,
                                      profile_id=selected.candidate.id, conv_id=conv_id, sent=sent, reply=reply)
    elif reply:
        conv_id = unattended_turn.park_reply(tb, state, lock, sent, task, selected, session, prompt_text, reply)
        unattended_turn.record_result(notices, chat, "decision", trace, transcript_prompt, agent=agent,
                                      profile_id=selected.candidate.id, conv_id=conv_id, sent=sent, reply=reply)
    else:
        unattended_turn.record_result(notices, chat, "decision", trace, transcript_prompt, outcome=outcome,
                                      agent=selected.agent if selected else None,
                                      profile_id=selected.candidate.id if selected and selected.candidate else None)
    tracing.write_action("bridge", "bridge.job_decision_card", "ok" if sent.ids else "error",
                         None if sent.ids else "delivery_failed", trace["trace_id"],
                         fallback=not bool(reply), rerouted=sent.fell_back)


def tap_decision(notices, body):
    """Apply the owner's button command using the same submission checks as the typed choice."""
    trace_id = body["trace_id"]
    job_id, _, choice = str(body.get("token") or "").partition(":")
    if choice not in DECISION_BUTTONS or not body.get("message_id") or not body.get("card_text"):
        return "refused", "invalid_card"
    job = load(job_id)
    if not job or not job.get("decision") or not dev_job_gates.matches_card(
            job_id, "decision", body, dev_job_decision.attestation(dev_job_decision.review_snapshot(job))):
        notices.send_text(Origin(body["chat_id"]), notice("⚠️ Decision not recorded", ("Job", job_id),
                                                         "The card doesn't match. Check /job before deciding."))
        return "refused", "wrong_card"
    outcome, reason, message = dev_job_decision.submit(job_id, choice, trace_id=trace_id, verify_pr=True)
    if outcome == "ok":
        time_label = datetime.now(host_config.zone(host_config.owner_tz_name())).strftime("%H:%M")
        footer = f"✅ {DECISION_BUTTONS[choice]} ({time_label})"
    elif outcome == "refused":
        footer = f"⚠️ Card out of date: {shorten(message, 240)}"
    else:
        detail = message if reason == "pr_unverified" else None
        notices.send_text(Origin(body["chat_id"]),
                          notice("⚠️ Decision not recorded", detail, "Tap again in a minute."))
        return outcome, reason
    ref = notices.message_ref(Origin(body["chat_id"]), body["message_id"])
    edited = notices.finish_card(ref, body["card_text"], footer, presentation=body.get("card_presentation"))
    tracing.write_action("bridge", "bridge.job_decision_card_edit", "ok" if edited else "error",
                         None if edited else "edit_failed", trace_id)
    return outcome, reason


class Run:
    """unattended_turn's bookkeeping: a "❌ Not run" notice with the Retry button, no emails. owner: the owner's
    private chat, for a chat that's gone (lib/chat/chat_delivery.py)."""

    def __init__(self, job, owner=None, fallback=None, chat=None, decide=False):
        self.job, self.fallback_note, self.owner = job, None, owner
        self.buttons = None if decide else retry_buttons(job["id"])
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
    PR subscription's: lib/devjobs/pr_subscriptions.py resumable) and the agent is available; else None (switched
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


def run(tb, notices, agents, msg, state=None, lock=None, *, allowed=()):
    """The worker runs one investigation or decision turn (turn_core.handle)."""
    job_id = str((msg.get(KIND) or {}).get("job") or "")
    decide = bool((msg.get(KIND) or {}).get("decide"))
    job = load(job_id)
    why = why_not(job, int(time.time()), decide)
    if why:
        return log(f"{'decision turn' if decide else 'investigation'} of job {job_id} skipped: {why}")
    chat_id, owner, t = msg["chat_id"], msg.get("user_id"), task(job, decide)
    label = t["summary"]
    title = shorten(job.get("title")) if decide else job.get("title")
    label = f"🛠 {label}" + (f" · {title}" if title else "")
    trace = {"trace_id": tracing.new_trace_id(), "entry": KIND, "task_id": t["id"], "attachments": 0}
    if decide:
        trace["entry"] = "decision"
        trace["origin_trace_id"] = tracing.valid_trace_id(job.get("trace_id"))
        backup = msg.get("decision_backup")
        if isinstance(backup, tuple) and (str(chat_id) != str(job.get("chat_id") or "")
                                          or not can_use_origin(notices, str(chat_id), owner, allowed, cached=False)):
            chat_id, chat_note = backup
            msg = dict(msg, chat_id=chat_id, delivery_fallback=chat_note, decision_backup=None)
        return run_decision(tb, notices, agents, msg, job, label, trace, t, state, lock, allowed)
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
        if not kept.get("route_id") and not kept.get("expected_head"):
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
                         expected_head=kept.get("expected_head"), expected_repo=kept.get("expected_repo"),
                         max_rounds=kept.get("max_rounds"),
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

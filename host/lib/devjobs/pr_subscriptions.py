"""PR subscriptions: the owner tells a chat conversation to follow a PR; PR events and dev job results come back into
that conversation, which decides whether to act.

subscribe() records the binding, note, grant and origin from the owner's chat turn. Root keeps the signed
copy. The bridge pins a job or branch to one same-repo PR with root before delivery. Only the pinned PR
counts afterwards, even if another PR uses the branch.

observe() checks for PR changes on each pr_sync scan. Pushes during a job wait for the next event.
job_progress() queues a published step without taking responsibility for the job's result.
job_ended() records the result and assigns any decision to the oldest subscription following the PR.
pr_sub_turns handles activation, delivery and decision turns in the subscribing conversation. See
docs/architecture/pr-subscriptions.md for the lifecycle, tracing and activity records.

Accepted risks (owner decisions 2026-12-19): events lost or repeated on a restart, crash or webhook loss; nothing
beyond the notice for a session that can't be resumed; one event left unhandled when the provider fails or reaches a
usage limit.
"""

import contextlib
import fcntl
import json
import pathlib
import re
import secrets
import sys
import threading
import time

import host_config  # same directory
from chat import dev_chat
from devjobs import dev_job_git, dev_job_leases, dev_job_recovery, pr_sub_context
from devjobs.pr_sub_binding import (
    SHA, Refused, agent_pr_problem, binding, branch_pr, dev_jobs, job_failures, job_pr, lookup, pr_facts,
)
from ra_common import signed as ra_signed
from tracing import tracing, turn_record

STATE = pathlib.Path.home() / ".local/state/remote-agent/pr-subscriptions.json"
KIND = "prsub"  # the queued turn's body key, RA_TASK_KIND and root's turn kind (ra_common/turn.py)
REVOKE = "revoke_pr_sub"  # the Revoke button's bridge command (lib/chat/bridge_buttons.py)
NO_UPDATE = "NO_UPDATE"  # the whole reply, exactly (spaces around it aside): nothing is sent
ID = re.compile(r"[0-9a-f]{8}")
LIVE = ("new", "active")
REVIEW_EVENTS = ("push", "ready")  # events whose turn may use pr.review
PROGRESS_EVENTS = ("dev_completed", "review_completed")
ENDED_KEPT = 7 * 86400
log = host_config.log
_lock = threading.Lock()  # the bridge's threads (rescan, main, workers); the file lock covers the worker process
# Only the bridge can request a retry as the bridge. Never take this instruction from the agent's state file.
_ending = {}


def trace(step, outcome, reason, trace_id, **meta):
    tracing.write_action("pr_sub", f"pr_sub.{step}", outcome, reason, trace_id, **meta)


def note(sub, ev, step, reason=None, **meta):
    """One activity line for an event (root writes it: `ra-turn note sub`, the chat bridge only). Best effort."""
    if step == "delivered":
        try:
            with locked() as st:
                pr_sub_context.feed(st, sub, ev)
        except Exception as exc:  # noqa: BLE001 (Feed storage must not block activity or ending the Subscription)
            tracing.write_action("pr_sub", "elsewhere.add", "error", type(exc).__name__, ev.get("trace_id"),
                                 sub=sub["id"], item=ev.get("id"))
    _, problem, _ = turn_record.note_sub(sub["id"], ev["kind"], step, trace_id=ev.get("trace_id"), reason=reason,
                                         job=meta.get("job") or ev.get("job"), pr=meta.get("pr") or bound_pr(sub))
    if problem:
        log(f"PR subscription {sub['id']}: no activity line ({problem})")


def stderr_log(msg):
    print(msg, file=sys.stderr, flush=True)


# --- State -------------------------------------------------------------------------------------------------

def read_state():
    """Atomic replacements make a read-only snapshot safe without creating a lock or rewriting the file."""
    try:
        st = json.loads(STATE.read_text())
    except FileNotFoundError:
        return {"v": 1, "subs": {}}
    if not (isinstance(st, dict) and st.get("v") == 1 and isinstance(st.get("subs"), dict)
            and all(ID.fullmatch(sid) and isinstance(s, dict) and s.get("id") == sid
                    and s.get("status") in (*LIVE, "ended", "pending")
                    and isinstance(s.get("bind"), dict) and isinstance(s.get("repo"), str)
                    and isinstance(s.get("note"), str) and isinstance(s.get("events"), list)
                    for sid, s in st["subs"].items())):
        raise ValueError("invalid PR subscription state")
    return st


@contextlib.contextmanager
def locked():
    """`with locked() as st:` the state ({"v": 1, "subs": {id: record}}), written back when the block ends
    without an exception."""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    with _lock, STATE.with_suffix(".lock").open("a") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        st = read_state()
        yield st
        host_config.write_json(STATE, st, indent=1, mode=0o600)


def snapshot():
    """A copy of every record (no lock held afterwards)."""
    return read_state()["subs"]


def live(sub):
    return isinstance(sub, dict) and sub.get("status") in LIVE and sub.get("id") not in _ending


def bound_pr(sub):
    return (sub.get("pr") or {}).get("number")


def bind_label(bind):
    if "pr" in bind:
        return f"#{bind['pr']}"
    if "job" in bind:
        return f"the PR of job {bind['job']}"
    return f"the PR of branch {bind['branch']}"


def end_local(st, sub, ended, trace_id):
    """Apply root's recorded ending under the lock. A fresh confirmation allows another card edit."""
    if sub.get("status") == "active":
        pr_sub_context.feed(st, sub, {"kind": "end", "reason": ended["reason"], "trace_id": trace_id})
        pr_sub_context.board(sub, trace_id, close=True)
    # Dropping an undelivered result must not suppress the job's ordinary failure report.
    pending = {ev.get("job") for ev in sub["events"] if ev.get("kind") == "job"}
    sub["jobs"] = [jid for jid in sub.get("jobs", []) if jid not in pending]
    # The bridge still owes the owner any queued decision notices, now via the dev chat.
    sub.update(status="ended", ended=ended, events=[e for e in sub["events"] if e.get("kind") == "decision"])
    if (card := sub.get("card")) and card.get("open"):
        card.pop("close_failed", None)
        card["close_trace"] = trace_id


def prune(st, now):
    for sid in [k for k, s in st["subs"].items() if not isinstance(s, dict) or (
            s.get("status") == "ended" and (s.get("ended") or {}).get("at", 0) < now - ENDED_KEPT
            and not s.get("events") and not (s.get("card") or {}).get("open"))]:
        del st["subs"][sid]


# --- Setting one up (pr-sub, agent-dev; the agent user in the owner's chat turn) ------------------------------

def owner_turn(cmd="pr-sub"):
    """Refused unless this process runs in the owner's own chat turn (root re-checks when it signs)."""
    kind = turn_record.current(quiet=True)
    if kind is None and not turn_record.in_bridge_turn():
        kind = "outside"
    if kind == "unknown" and turn_record.sandboxed():
        raise Refused("sandboxed", turn_record.SANDBOXED.format(cmd=cmd))
    if kind is not None:
        raise Refused("not_owner_turn", "PR subscriptions are set, listed and cancelled only from the owner's own "
                      "chat turn (not a scheduled run, a check-in, a decision, event or investigation turn, a dev or "
                      "review job or a Remote Control session). Suggest it to the owner instead.")


def origin_from_env(env):
    """Where events come back: the subscribing chat (RA_CHAT_ID) and conversation with its agent and account, as
    job["origin"] records them (lib/devjobs/dev_job_recovery.py origin_from_env)."""
    origin = dev_job_recovery.origin_from_env(env) or {}
    origin.pop("kind", None)
    return {"chat_id": env.get("RA_CHAT_ID") or "", **origin}


def repo_identity(repo):
    try:
        return dev_job_git.subscription_repo(dev_jobs().WORKSPACE / repo)
    except dev_job_git.JobError:
        raise Refused("invalid_origin", "the clone needs a GitHub origin on the webhook allowlist") from None


def github(repo):
    """The repo's GitHub client, or Refused when it has none. Its diagnostics go to stderr (pr-sub's stdout is JSON)."""
    dj = dev_jobs()
    gh_repo = repo_identity(repo)
    auth = dj.GitHubAuth(gh_repo, stderr_log)
    if not auth.mode:
        raise Refused("not_setup", f"{repo} has no GitHub identity on this host")
    return dj.GitHub(auth, gh_repo)


def subscribe(repo, bind, note_text, grant_names=None, env=None, gh=None, now=None, job=None):
    """A new subscription (the module docstring). bind: {"pr": N} | {"job": ID} | {"branch": "agent/..."}. job: the
    job record for a {"job"} binding not saved yet (agent-dev start --subscribe signs the subscription before it
    queues the job). -> the stored record. Refused (nothing set) when this isn't the owner's chat turn, the repo or
    binding is wrong, or root refuses."""
    import os
    env = os.environ if env is None else env
    now = int(now or time.time())
    trace_id = tracing.current_trace_id() or tracing.new_trace_id()
    try:
        owner_turn()
        dj = dev_jobs()
        if not ra_signed.REPO_NAME(repo) or ".." in repo:
            raise Refused("invalid_repo", "invalid clone name")
        if not (dj.WORKSPACE / repo / ".git").exists():
            raise Refused("clone_missing", "no matching clone under ~/workspace")
        full_name = repo_identity(repo)
        facts, number, branch = None, bind.get("pr"), bind.get("branch")
        if "job" in bind:
            if job is None:
                try:
                    job = dj.load_job(bind["job"])
                except (OSError, ValueError):
                    raise Refused("unknown_job", f"no dev job {bind['job']}") from None
            if (job.get("repo") != repo or job.get("id") != bind["job"]
                    or (job.get("expected_repo") or full_name).lower() != full_name.lower()):
                raise Refused("wrong_repo", "the job belongs to a different repository")
            number = job_pr(job)  # already has a PR: bind it now, so its next change is an event
            branch = (job.get("continues") or {}).get("branch")
            if not number and job.get("status") in ("done", "failed", "cancelled"):
                raise Refused("no_pr", "that job ended without a PR")
        elif "branch" in bind and not bind["branch"].startswith(dj.JOB_BRANCH_PREFIX):
            raise Refused("not_agent_branch", f"only {dj.JOB_BRANCH_PREFIX}* branches send events here")
        if number or branch:
            gh = gh or github(repo)
            if gh.repo.lower() != full_name.lower():
                raise Refused("wrong_repo", "the GitHub repository changed")
            try:
                pr = gh.get_pr(number) if number else branch_pr(gh, branch)
            except Exception as e:  # noqa: BLE001  (GitHub down: nothing set, say so)
                raise Refused("github_error", f"couldn't check the PR on GitHub ({e.__class__.__name__})") from None
            if pr:
                facts = pr_facts(pr, gh.repo)
                if number and facts["number"] != number:
                    raise Refused("wrong_pr", "the PR number does not match")
                if why := agent_pr_problem(facts):
                    raise Refused("not_open_agent_pr", why)
            elif number:
                raise Refused("no_pr", f"no PR #{number} in {repo}")
        req = {"id": secrets.token_hex(4), "repo": repo, "full_name": full_name, "bind": bind,
               "note": (note_text or "").strip(),
               "grants": list(grant_names or []), "origin": origin_from_env(env)}
        if facts:
            req["initial"] = dict(pr=facts["number"], branch=facts["branch"])
        read_state()  # refuse a broken store before signing
        kept, problem, refused = turn_record.sign("sub", req, trace_id=trace_id)
        if problem:
            raise Refused("root_refused" if refused else "root_unavailable", problem)
    except Refused as e:
        trace("subscribe", "refused", e.reason, trace_id)
        raise
    record = {k: kept[k] for k in ("id", "repo", "full_name", "bind", "note", "grants", "origin")}
    record.update(created=now, status="new", trace_id=trace_id, pr=None, seen=None, shas=[], pushes=[], events=[],
                  jobs=[], card={})
    if facts:
        adopt(record, facts)
    with locked() as st:
        prune(st, now)
        st["subs"][record["id"]] = record
    trace("subscribe", "ok", None, trace_id, sub=record["id"], bound=bool(facts), grant=bool(record["grants"]))
    return record


def end_root(sid, reason, trace_id):
    """Root confirms the recorded reason, which may differ from this request."""
    reply, problem, refused = turn_record.end_sub(sid, reason, trace_id=trace_id)
    ended = reply.get("ended") if isinstance(reply, dict) else None
    if (problem or not isinstance(ended, dict) or reply.get("ok") is not True
            or not ended.get("reason") or type(ended.get("at")) is not int):
        raise Refused("root_refused" if refused else "root_unavailable",
                      f"couldn't confirm cancellation of subscription {sid}. Try pr-sub cancel {sid} again.")
    return reply


def discard(sid, trace_id=None):
    """agent-dev: the job of a subscription just signed couldn't be queued: end it (root's copy too) and drop it."""
    try:
        reply = end_root(sid, "cancelled", trace_id)
    except Refused as e:
        trace("cancel", "error", e.reason, trace_id, sub=sid)
        with locked() as st:
            sub = st["subs"].get(sid)
            if live(sub):
                sub["status"] = "pending"  # don't activate a job that never queued; pr-sub cancel still works
        raise ValueError(f"job not queued. {e}") from None
    with locked() as st:
        sub = st["subs"].get(sid)
        if sub and sub.get("card", {}).get("open"):
            end_local(st, sub, reply["ended"], trace_id)
        else:
            st["subs"].pop(sid, None)
    trace("cancel", "ok", "job_not_queued", trace_id, sub=sid)


def adopt(sub, facts, base=None):
    """Start at the job base when known. Only changed() consumes a merge or close, even on the first lookup."""
    baseline = base if SHA.fullmatch(base or "") else facts["head"]
    sub["pr"] = {k: facts[k] for k in ("number", "url", "branch", "author", "title", "created_at")}
    sub["seen"] = {"head": baseline, "draft": facts["draft"], "state": "open"}
    if baseline and baseline not in sub["shas"]:
        sub["shas"].append(baseline)


def public(sub):
    """A record as `pr-sub list` shows it."""
    return {"id": sub["id"], "repo": sub["repo"], "bind": sub["bind"], "pr": bound_pr(sub), "status": sub["status"],
            "note": sub["note"], "grants": sub.get("grants") or [], "created": sub.get("created"),
            "pending_events": len(sub.get("events") or []), "ended": sub.get("ended")}


def listing():
    """pr-sub list: every record, only in the owner's own chat turn (the notes are the owner's words)."""
    trace_id = tracing.current_trace_id() or tracing.new_trace_id()
    try:
        owner_turn()
    except Refused as e:
        trace("list", "refused", e.reason, trace_id)
        raise
    out = [public(s) for s in sorted(snapshot().values(), key=lambda s: s.get("created", 0)) if isinstance(s, dict)]
    trace("list", "ok", None, trace_id, count=len(out), live=sum(s["status"] in LIVE for s in out))
    return out


def cancel(sid):
    """pr-sub cancel: only root can confirm that an owner's subscription has already ended."""
    trace_id = tracing.current_trace_id() or tracing.new_trace_id()
    try:
        owner_turn()
        sub = snapshot().get(sid)
        if not sub:
            raise Refused("not_live", f"no live subscription {sid} (see pr-sub list)")
        reply = end_root(sid, "cancelled", trace_id)
    except Refused as e:
        trace("cancel", "refused", e.reason, trace_id)
        raise
    with locked() as st:
        sub = st["subs"].get(sid)
        if sub:
            end_local(st, sub, reply["ended"], trace_id)
    trace("cancel", "ok", None, trace_id, sub=sid)
    return sub


# --- Events: PR changes (the bridge's rescan thread) ------------------------------------------------------------

def new_event(kind, trigger, origin_trace_id, sub, **fields):
    """An event with its own trace id; its received and matched action events written."""
    trace_id = tracing.new_trace_id()
    trace("received", "ok", None, trace_id, trigger=trigger, origin_trace_id=tracing.valid_trace_id(origin_trace_id))
    trace("matched", "ok", None, trace_id, sub=sub["id"], event=kind, pr=bound_pr(sub))
    return {"id": secrets.token_hex(4), "kind": kind, "trace_id": trace_id, "at": int(time.time()), **fields}


def follows(repo, number, branch):
    """A job-like record for dev_job_leases.same_pr: a known PR number wins over the branch."""
    return {"repo": repo, "pr_number": number, "branch": branch}


def running_job(repo, number, branch, head=None, since=0):
    """The job responsible for a push. Its final head remains attributable across the terminal save."""
    me = follows(repo, number, branch)
    finished = queued = None
    active = dev_job_leases.active_ids(dev_jobs().JOBS_DIR)
    for j in dev_jobs().list_jobs():
        if not dev_job_leases.same_pr(j, me):
            continue
        if j.get("status") == "running" or (head and j["id"] in active):
            return j["id"]
        if j.get("status") == "queued":
            queued = queued or j["id"]
        # The final head is saved with terminal status. A scan between that save and job_ended
        # still attributes the push to the job. A later ready transition is independent.
        if (head and head == j.get("finished_head") and branch == j.get("branch")
                and job_failures().finished_at(j) >= since):
            finished = j["id"]
    return finished or queued


def finished_before_open(job, facts):
    """A job can account for the branch head without having seen the PR that later used it."""
    created = facts.get("created_at")
    return (type(created) is int and job is not None and job.get("status") in ("done", "failed", "cancelled")
            and 0 < job_failures().finished_at(job) < created)


def commit_count(repo, old, new):
    dj = dev_jobs()
    if not (old and new and SHA.fullmatch(old) and SHA.fullmatch(new)):
        return None
    try:
        return int(dj.git(dj.WORKSPACE / repo, "rev-list", "--count", f"{old}..{new}"))
    except (dj.JobError, ValueError, OSError):
        return None


def pinned(kept, facts, trace_id, *, job_head=None, defer_baseline=False):
    """Return (root's pinned copy or None, definitive refusal). An unavailable root can be asked again."""
    # A worker can beat the webhook, even for an existing pin. Record its live head without
    # authorizing a review. Never consume a different, later push on a job result.
    observation = None
    observed = kept.get("observed") or {}
    if (not observed and not defer_baseline) or (job_head == facts["head"] and observed.get("head") != job_head):
        observation = {k: facts[k] for k in ("head", "draft", "state")}
        if observed:
            # Suppress only the worker's push. A subsequent rescan still owns the ready transition.
            observation["draft"] = observed["draft"]
    elif kept.get("pin") == {"pr": facts["number"], "branch": facts["branch"]}:
        return kept, False
    out, problem, refused = turn_record.pin_sub(kept["id"], facts["number"], facts["branch"],
                                                 trace_id=trace_id, observation=observation)
    if (problem or not out or out.get("pin") != {"pr": facts["number"], "branch": facts["branch"]}
            or out.get("full_name") != kept["full_name"]):
        trace("matched", "refused" if refused else "error", "pin_refused" if refused else "root_unavailable",
              trace_id, sub=kept["id"], pr=facts["number"])
        return None, refused
    return out, False


def resolve(sub, repo, gh, trace_id):
    """(root's copy, the PR's facts now or None, end reason or None) for a live subscription, the PR pinned with
    root when it was just found. Raises for GitHub errors; (None, None, reason) when root has no valid copy."""
    kept, problem, refused = turn_record.verify_sub(sub["id"], trace_id=trace_id)
    if problem:
        return None, None, ("unverified" if refused else None)
    if kept["repo"] != repo:
        return None, None, None
    if gh.repo.lower() != kept["full_name"].lower() or repo_identity(repo).lower() != gh.repo.lower():
        raise Refused("wrong_repo", "the clone no longer matches the subscription")
    number, ended = binding(sub, kept, trace_id)
    if not number and "branch" in kept["bind"]:
        pr = branch_pr(gh, kept["bind"]["branch"])
        # The worker can finish while a scan is waiting for the branch list. Never let a stale
        # snapshot choose a replacement over the worker's earlier match.
        latest = snapshot().get(kept["id"])
        if latest and latest.get("pr"):
            number, _ = binding(latest, kept, trace_id)
    elif not number:
        return kept, None, ended
    if number:
        pr = lookup(kept, gh, number)
    facts = pr_facts(pr, gh.repo) if pr else None
    if facts and not agent_pr_problem(dict(facts, state="open")):
        # Pin the identity first. For a new match, changed() must record the first observation
        # with the event's trace ID, after checking whether a job owns this head.
        pinned_copy, refused = pinned(kept, facts, trace_id, defer_baseline=not sub.get("pr"))
        if pinned_copy is None:
            # A refused initial match cannot be replaced. A later candidate can simply be the wrong PR.
            return None, None, ("unverified" if refused and kept.get("initial") else None)
        kept = pinned_copy
    elif facts:
        facts = None  # a fork or another branch: never followed
    return kept, facts, ended


def startup_repos():
    """Subscriptions can add only root-verified clones to the bridge's startup scan."""
    repos = set()
    for sub in snapshot().values():
        if live(sub):
            kept, _, _ = turn_record.verify_sub(sub["id"], trace_id=sub.get("trace_id"))
            with contextlib.suppress(Refused):
                if kept and repo_identity(kept["repo"]).lower() == kept["full_name"].lower():
                    repos.add(kept["repo"])
    return repos


def observe(repo, gh, scan_trace=None, trigger="rescan"):
    """After a pr_sync scan of `repo` (its fetch done): each live subscription's PR against what it last saw
    (module docstring). Never raises."""
    try:
        subs = [s for s in snapshot().values() if live(s)]
    except Exception as e:  # noqa: BLE001
        return log(f"PR subscriptions of {repo}: {e!r}")
    for sub in subs:
        try:
            kept, facts, ended = resolve(sub, repo, gh, scan_trace)
        except Exception as e:  # noqa: BLE001  (GitHub down: the next rescan looks again)
            log(f"PR subscription {sub['id']}: {e!r}")
            trace("received", "error", "github_error", scan_trace, sub=sub["id"])
            continue
        if kept is None:
            if ended:
                end(sub["id"], ended, scan_trace)
            continue
        try:
            for record, ev, step, reason in changed(kept, facts, ended, trigger, scan_trace):
                note(record, ev, step, reason)
        except Exception as e:  # noqa: BLE001
            log(f"PR subscription {sub['id']}: {e!r}")


def changed(kept, facts, ended, trigger, scan_trace):
    """Compare and record, under the lock: a new event, a recorded push, a new binding or nothing.
    -> [(record copy, event, activity step, reason)] for note() once the lock is released."""
    sid, notes = kept["id"], []
    if ended:
        # Use the worker's normal matching and decision ownership even when this scan sees
        # the terminal save first. No activity is written until the bridge takes the event.
        job = job_failures().load(kept["bind"]["job"])
        if terminal_without_pr(kept, job):
            job_ended(job)
        return notes
    with locked() as st:
        sub = st["subs"].get(sid)
        if not live(sub):
            return notes
        sub.update(repo=kept["repo"], full_name=kept["full_name"], bind=kept["bind"])
        if facts is None:
            return notes
        head = facts["head"]
        busy = running_job(kept["repo"], facts["number"], facts["branch"],
                           head if head not in sub["shas"] else None, kept["iat"])
        if busy in sub["jobs"] and head in (kept.get("observed") or {}).get("shas", []) and head not in sub["shas"]:
            # A delivered result already carried this protected head, even if local history was rewound.
            sub["shas"].append(head)
        opened_ready = False
        newly_bound = not sub.get("pr") or bound_pr(sub) != facts["number"]
        if newly_bound:
            job = job_failures().load(busy) if busy else None
            opened_ready = ra_signed.opened_ready(kept, facts) and (not busy or finished_before_open(job, facts))
            adopt(sub, facts, job_base(job or {}))
        seen, changes = sub["seen"], []
        old = seen.get("head")
        pushes = []
        if head and head != old and head not in sub["shas"]:
            sub["shas"].append(head)
            push = {"job": busy, "commits": commit_count(sub["repo"], old, head), "old": old, "new": head}
            if busy:
                sub["pushes"].append(push)
                ev = new_event("push", trigger, scan_trace, sub, job=busy)
                trace("turn", "skipped", "job_running", ev["trace_id"], sub=sid, job_id=busy)
                notes.append((ev, "suppressed", "job_running"))
            else:
                changes.append("push")
                pushes = [push]
        if head:
            seen["head"] = head
        if opened_ready or (seen.get("draft") and not facts["draft"] and facts["state"] == "open"):
            changes.append("ready")
        draft_changed = seen.get("draft") != facts["draft"]
        seen["draft"] = facts["draft"]
        if facts["state"] in ("merged", "closed") and seen.get("state") == "open":
            changes.append(facts["state"])
        seen["state"] = facts["state"]
        sub["pr"].update(title=facts["title"], author=facts["author"] or sub["pr"].get("author") or "",
                         url=facts["url"] or sub["pr"].get("url") or "")
        event = None
        if changes:
            kind = next(k for k in ("merged", "closed", "ready", "push") if k in changes)
            ev = new_event(kind, trigger, scan_trace, sub, changes=changes, head=head, old=old,
                           pushes=sub["pushes"] + pushes, last=kind in ("merged", "closed"), noted=True)
            sub["pushes"] = []
            sub["events"].append(ev)
            notes.append((ev, "matched", None))
            event = ev
        if not kept.get("observed") or "pr.review" in kept["grants"] or (event and event["last"]):
            # Only the bridge's fresh GitHub observation reaches root. An event in the writable queue never
            # creates eligibility. Record baselines and suppressed pushes too, with no eligible event.
            observation = {k: facts[k] for k in ("head", "draft", "state", "created_at")}
            observation["event"] = event["kind"] if event and (not busy or opened_ready or event["last"]) else None
            _, problem, _ = turn_record.pin_sub(sid, facts["number"], facts["branch"], observation=observation,
                                                 trace_id=event["trace_id"] if event else scan_trace)
            if problem:
                raise Refused("pin_refused", "root could not verify the PR observation")
        if sub["status"] == "active" and (newly_bound or draft_changed or notes):
            latest = notes[-1][0] if notes else None
            pr_sub_context.board(sub, latest["trace_id"] if latest else scan_trace, latest)
        record = json.loads(json.dumps(sub))
    return [(record, *n) for n in notes]


# --- Events: dev jobs (the worker) ------------------------------------------------------------------------------

def job_result(job):
    """approved | findings | failed | decision for a job that just ended, or None (cancelled, waiting for a PR)."""
    from devjobs.dev_job_decision import ACCEPTED, NEEDS_DECISION
    if job.get("status") == "failed":
        return "failed"
    if job.get("status") != "done" or str(job.get("verdict") or "").startswith("waiting for"):
        return None
    if job.get("verdict") == NEEDS_DECISION:
        return "decision"
    return "approved" if job.get("verdict") in ("approve", ACCEPTED, "clean") else "findings"


def terminal_without_pr(kept, job):
    """Only the signed job binding can end without a PR. Never take finality from a queued event."""
    return bool(job and kept["bind"].get("job") == job.get("id") and job.get("repo") == kept["repo"]
                and (job.get("expected_repo") or kept["full_name"]).lower() == kept["full_name"].lower()
                and not (ra_signed.bound_pr(kept) or kept.get("initial") or job_pr(job))
                and job.get("status") in ("done", "cancelled", "failed"))


def job_base(job):
    return job.get("initial_head") if job.get("continues") else job.get("base_sha")


def covers(sub, job, *, progress=False):
    """sub follows the PR `job` worked on: the job it was set for, or the same PR (a known number on both sides
    wins over the branch: dev_job_leases.same_pr). An unbound --branch subscription matches by the branch only once
    its PR is found (resolve_branch()). Progress can queue a candidate for the bridge to verify first."""
    if not live(sub) or sub.get("repo") != job.get("repo"):
        return False
    if job.get("expected_repo") and job["expected_repo"].lower() != sub["full_name"].lower():
        return False
    number = bound_pr(sub) or sub["bind"].get("pr")
    if sub["bind"].get("job") == job.get("id"):
        return not number or not job_pr(job) or job_pr(job) == number
    if progress and not number:
        return bool(job.get("branch") and sub["bind"].get("branch") == job["branch"])
    # The bridge may already have adopted a PR that opened after this job's terminal save.
    if not number or (not job_pr(job) and finished_before_open(job, sub.get("pr") or {})):
        return False
    return dev_job_leases.same_pr(job, follows(sub["repo"], number, (sub.get("pr") or {}).get("branch")))


def branch_head(job):
    """The job branch's head on origin as this clone last saw it (after the job's own pushes), or None."""
    dj = dev_jobs()
    branch = job.get("branch")
    if not branch:
        return None
    try:
        head = dj.git(dj.WORKSPACE / job["repo"], "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}")
    except (dj.JobError, OSError, KeyError):
        return None
    return head if SHA.fullmatch(head or "") else None


def capture_head(job):
    """Publish the job's last remote head in the same save as its terminal status."""
    if not job.get("branch"):
        return
    try:
        # A later Subscription needs the failed fix's head even when the last review is older.
        failed_pr = job.get("status") == "failed" and job_pr(job)
        if failed_pr or any(live(s) and s["repo"] == job["repo"] for s in snapshot().values()):
            job["finished_head"] = branch_head(job)
    except Exception as e:  # noqa: BLE001  (a subscription cannot prevent finishing the job)
        log(f"PR subscriptions: couldn't record the job head ({type(e).__name__})")


def resolve_branch(job):
    """Unbound --branch subscriptions on the branch `job` worked on: bind each to the one open same-repo PR with
    exactly that head (branch_pr), as a rescan would. The worker: no pin with root (the bridge pins it later)."""
    branch = job.get("branch") or (job.get("continues") or {}).get("branch")
    waiting = [s for s in snapshot().values() if live(s) and s.get("repo") == job.get("repo") and not s.get("pr")
               and s["bind"].get("branch") == branch]
    if not (branch and waiting):
        return
    gh = github(job["repo"])
    pr = branch_pr(gh, branch)
    if not pr:
        return
    facts = pr_facts(pr, gh.repo)
    if agent_pr_problem(facts) or (job_pr(job) and job_pr(job) != facts["number"]) or finished_before_open(job, facts):
        return
    with locked() as st:
        for s in waiting:
            rec = st["subs"].get(s["id"])
            if live(rec) and not rec.get("pr"):
                adopt(rec, facts, job_base(job))
                rec["pr"]["job"] = job["id"]


def job_ended(job):
    """job_queue.finish_job: a dev job reached its end. For each subscription following its PR: one event (for a
    decision, the oldest subscription's event is the one its decision turn takes), with the job's pushes. Never
    raises."""
    try:
        result = job_result(job)
        no_pr = not job_pr(job) and job.get("status") in ("done", "cancelled", "failed")
        if not result and not no_pr:
            return
        with contextlib.suppress(Exception):
            resolve_branch(job)
        if not any(covers(s, job) for s in snapshot().values()):
            return
        head = job["finished_head"] if "finished_head" in job else branch_head(job)
        with locked() as st:
            covering = sorted((s for s in st["subs"].values() if covers(s, job)), key=lambda s: s.get("created", 0))
            for i, sub in enumerate(covering):
                if result:
                    add_job_event(sub, job, result, head, decision_turn=result == "decision" and i == 0)
                elif sub["bind"].get("job") == job["id"] and not bound_pr(sub) and not any(
                        e.get("last") for e in sub["events"]):
                    ev = new_event("ended", "job_end", job.get("trace_id"), sub,
                                   reason="no_pr", last=True, job=job["id"])
                    sub["events"].append(ev)
                    if sub["status"] == "active":
                        pr_sub_context.board(sub, ev["trace_id"], ev)
    except Exception as e:  # noqa: BLE001  (the worker goes on)
        log(f"PR subscriptions: job {job.get('id')}: {e!r}")


def record_job_head(sub, job, head):
    """Share the first PR match and push accounting across progress, rescans and the final result."""
    if not sub.get("pr") and sub["bind"].get("job") == job.get("id") and job_pr(job):
        sub["pr"] = {"number": job_pr(job), "url": job.get("pr_url") or "", "branch": job.get("branch") or "",
                     "author": "", "title": job.get("title") or ""}
        sub["seen"] = {"head": None, "draft": False, "state": "open"}
    seen = sub.get("seen") or {}
    old = seen.get("head") or job_base(job) or (head if job.get("continues") else None)
    if head and head not in sub["shas"]:
        sub["shas"].append(head)
        if head != old:
            sub["pushes"].append({"job": job["id"], "commits": commit_count(sub["repo"], old, head), "old": old,
                                  "new": head})
    if head and sub.get("seen"):
        sub["seen"]["head"] = head
    return old


def job_progress(job, kind, *, dev_dir=None, fix_round=None, summary=None, check=None):
    """Worker only. Snapshot the published step before the next turn replaces the report or advances HEAD."""
    try:
        if not job.get("pr_number") or not any(covers(s, job, progress=True) for s in snapshot().values()):
            return
        if kind == "dev_completed":
            head = dev_jobs().git(dev_dir, "rev-parse", "HEAD")
            fields = {"stage": "dev" if fix_round is None else "fix", "round": fix_round,
                      "summary": summary, "check": check}
            fixes = job.get("fix_summaries") or []
            if fixes and fixes[-1]["stage"] == fields["stage"] + "_check":
                fields["check_fix"] = fixes[-1]["summary"]
        else:
            report = job["review_reports"][-1]
            head = report["head"]
            fields = {"report": report, **pr_sub_context.job_summary(job)}
        if not SHA.fullmatch(head):
            raise ValueError("missing step commit")
        with locked() as st:
            for sub in st["subs"].values():
                if not covers(sub, job, progress=True):
                    continue
                # An unverified branch hint must not claim the PR, its pushes or its terminal result.
                waiting = not sub.get("pr") and "branch" in sub["bind"]
                old = job_base(job) if waiting else record_job_head(sub, job, head)
                ev = new_event(kind, "job_step", job.get("trace_id"), sub, job=job["id"], pr=job_pr(job),
                               head=head, old=old, pushes=[] if waiting else sub["pushes"], **fields)
                if not waiting:
                    sub["pushes"] = []
                sub["events"].append(ev)
                if not waiting and sub["status"] == "active":
                    pr_sub_context.board(sub, ev["trace_id"], ev)
    except Exception as exc:  # noqa: BLE001 (a failed progress update never stops the job)
        trace("progress", "error", type(exc).__name__, job.get("trace_id"), job_id=job["id"], event=kind)
        log(f"PR subscriptions: job {job['id']} progress failed ({type(exc).__name__})")


def add_job_event(sub, job, result, head, decision_turn=False):
    if job["id"] in sub["jobs"]:
        return
    old = record_job_head(sub, job, head)
    no_pr = not sub.get("pr") and sub["bind"].get("job") == job.get("id") and job.get("status") in ("done", "failed")
    ev = new_event("job", "job_end", job.get("trace_id"), sub, result=result, job=job["id"], head=head or old,
                   old=old, pushes=sub["pushes"], last=no_pr, decision_turn=decision_turn,
                   **pr_sub_context.job_summary(job))
    sub["pushes"] = []
    sub["jobs"].append(job["id"])
    sub["events"].append(ev)
    if sub["status"] == "active":
        pr_sub_context.board(sub, ev["trace_id"], ev)


def queue_decision_outcome(job, text):
    """Only the subscription that took the decision turn gets its notices, including retries and late choices."""
    try:
        with locked() as st:
            outcome = {"kind": "decision", "decision": (job.get("decision") or {}).get("state"), "job": job["id"]}
            target = next((s for s in st["subs"].values() if live(s) and job["id"] in s.get("decisions", [])), None)
            trace_id = job.get("trace_id")
            if target:
                ev = new_event(trigger="job_decision", origin_trace_id=trace_id, sub=target, text=text, **outcome)
                target["events"].append(ev)
                trace_id = ev["trace_id"]
            # Every conversation following this decision should stop showing it as pending.
            for sub in st["subs"].values():
                if sub["status"] == "active" and sub.get("loop_decision") == job["id"]:
                    pr_sub_context.board(sub, trace_id, outcome)
            return bool(target)
    except Exception:  # noqa: BLE001  (a broken store must not suppress the ordinary notice)
        trace("decision", "error", "queue_failed", job.get("trace_id"), job_id=job["id"])
    return False


def send_dev_outcome(job, notices, owner, text):
    """The usual job destination, also used if the bridge can't deliver a subscribed notice."""
    trace_id = job.get("trace_id")
    try:
        sent = notices and dev_chat.send(notices, job.get("chat_id") or owner, text, owner, job["id"],
                                        trace_id=trace_id)
        ok = bool(sent and sent.complete)
    except Exception:  # noqa: BLE001  (keep the worker and bridge running)
        ok = False
    trace("decision", "ok" if ok else "error", None if ok else "delivery_failed", trace_id,
          destination="dev_chat", job_id=job["id"])


def reported(job_id):
    """An activated subscription owns the result, including one already delivered or left silent."""
    try:
        return any(s.get("card") and job_id in (s.get("jobs") or []) for s in snapshot().values())
    except Exception:  # noqa: BLE001
        return False


def awaiting_delivery(job_id, decide):
    """A pending subscription cannot yet take responsibility for a failure or decision."""
    try:
        for sub in snapshot().values():
            events = [ev for ev in sub["events"] if ev.get("job") == job_id]
            if not decide and any(ev.get("result") == "failed" for ev in events):
                return True
            if decide and any(ev.get("decision_turn") for ev in events):
                # The decision has its own spool. Don't let it overtake this subscriber's earlier steps.
                if (sub["status"] == "new" or pending_end(sub["id"])
                        or any(ev["kind"] in PROGRESS_EVENTS for ev in events)):
                    return True
        return False
    except (OSError, ValueError):
        return False  # a broken subscription store must not stall the normal failure spool


# --- Ending a subscription (the bridge) -------------------------------------------------------------------

def pending_end(sid):
    return _ending.get(sid)


def end(sid, reason, trace_id=None):
    """Pause delivery while ending a subscription. Keep its card and events until root confirms."""
    _ending[sid] = (reason, trace_id)
    try:
        reply = end_root(sid, reason, trace_id)
    except Refused as e:
        trace("end", "error", e.reason, trace_id, sub=sid)
        return False
    with locked() as st:
        sub = st["subs"].get(sid)
        if sub:
            end_local(st, sub, reply["ended"], trace_id)
    _ending.pop(sid, None)
    trace("end", "ok", reply["ended"]["reason"], trace_id, sub=sid)
    return reply

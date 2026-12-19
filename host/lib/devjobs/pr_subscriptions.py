"""PR subscriptions: the owner tells a chat conversation to follow a PR; PR events and dev job results come back into
that conversation, which decides whether to act.

Set, only from the owner's own chat turn: `pr-sub subscribe` or `agent-dev start --subscribe` -> subscribe(). Root
signs it and keeps its own copy, the one that counts for the binding, the note, the grant and where events go
(`sudo ra-turn sign sub`, ra_common/signed.py sign_sub: refused in any recorded turn kind, a deploy decision turn
included, a dev or review job, a Remote Control session or anything outside a chat bridge turn). STATE gets the
record with status "new"; the bridge (pr_sub_turns.tick) reads root's copy back and sends the FYI card ("📡 PR
subscription <id>", a Revoke button) to the chat root recorded. Only once the card is out is it "active"; a card that
can't go out ends it (like a follow-up whose FYI failed). `pr-sub cancel ID` or a tap on Revoke ends it.

Binding (bind(), deterministic, from root's copy): --pr N as given; --job ID the PR that job opens or continues (its
record's PR, once it has one; a job that ends without one ends the subscription); --branch agent/... the one open
same-repo PR whose head ref is exactly that branch (GitHub's head filter). The chat bridge pins what it found for a
--job or --branch binding with root (`ra-turn pin sub`): root checks it against the branch it signed for that job or
binding and keeps it; afterwards only that PR counts. Any repo cloned in ~/workspace whose GitHub webhook reaches the
host and is on its allowlist (docs/setup/pr-subscriptions.md). Same-repo agent/* PRs only.

Events, one trace id each: pr_sub.received, pr_sub.matched, pr_sub.turn (started, or skipped with a reason code),
pr_sub.action (the review job a pr.review turn queued, from agent-dev). Metadata only; silent events too. Root writes
the activity lines (`ra-turn note sub`, from the bridge: matched, a push recorded while a job runs, delivered,
NO_UPDATE, failed, a notice; `ra-turn sign job`: a review the grant started).
  - PR changes (observe(), after every pr_sync scan in the bridge: the webhook's pr_rescan and the bridge start):
    GitHub's PR (head SHA, draft, state) against what the subscription last saw. A new head SHA, ready for review,
    merged or closed is one event (what one rescan finds together is one event). Each SHA counts once for the
    subscription's life. A push while a dev job for that PR is queued or running starts no turn: it is recorded
    (job id, commit count, old -> new head) and listed in the next event's prompt. Merged or closed is the last
    event; the subscription ends after it.
  - A dev job for a subscribed PR ends (job_ended(), from job_queue.finish_job in the worker): approved, findings
    left or failed is one event, with the job's own pushes. A failed job's event takes the place of its
    investigation turn (job_failures.why_not: reported()) and carries the Retry button. A job that needs the
    owner's decision: the oldest subscription following the PR gets its decision turn, which resumes that
    conversation instead of a fresh one (job_failures.run_decision -> take_decision()), with the same card, buttons
    and choices; any other subscription gets an ordinary event saying the card is elsewhere.
Delivery (lib/devjobs/pr_sub_turns.py): the FYI card, then one "prsub" turn per waiting event in the subscribing
conversation (lib/prompts/pr-subscription.md: the stored note, repo, PR, event, head SHA, author, compare link; the
PR's title and description from GitHub in an untrusted-data block), read-only except for the pr.review grant on a
new-head or ready event whose head GitHub still shows (`agent-dev start --continue <that PR> --review-only`, once
per head; ra_common/signed.py review_grant). A reply of exactly NO_UPDATE sends nothing. A conversation that can't
be resumed (gone, no session, switched to another agent or account, its profile unavailable): gone(), one notice
("#N changed, session gone, subscription ended"), then it ends (end(): root's copy first). A usage limit or a
provider error: failed(), one short notice; the subscription stays for the next event.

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
import named_profiles
from chat import chat_selection, conversations
from chat.notice_format import notice
from chat.owner_notice import Origin
from devjobs import dev_job_leases, dev_job_recovery
from ra_common import signed as ra_signed
from tracing import tracing, turn_record

STATE = pathlib.Path.home() / ".local/state/remote-agent/pr-subscriptions.json"
KIND = "prsub"  # the queued turn's body key, RA_TASK_KIND and root's turn kind (ra_common/turn.py)
REVOKE = "revoke_pr_sub"  # the Revoke button's bridge command (lib/chat/bridge_buttons.py)
NO_UPDATE = "NO_UPDATE"  # the whole reply, exactly (spaces around it aside): nothing is sent
ID = re.compile(r"[0-9a-f]{8}")
GITHUB_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?")
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
LIVE = ("new", "active")
REVIEW_EVENTS = ("push", "ready")  # events whose turn may use pr.review
EVENT_WORDS = {"push": "new commits", "ready": "ready for review", "merged": "merged",
               "closed": "closed without merging"}
JOB_WORDS = {"approved": "approved", "findings": "ended with findings left", "failed": "failed",
             "decision": "needs your decision"}
ENDED_KEPT = 7 * 86400
log = host_config.log
_lock = threading.Lock()  # the bridge's threads (rescan, main, workers); the file lock covers the worker process


class Refused(Exception):
    """Nothing done: reason is a fixed code (traces), the message says why."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def dev_jobs():
    from devjobs import dev_jobs as dj  # lazily: heavy, and dev_jobs (job_queue) calls job_ended()
    return dj


def job_failures():
    from devjobs import job_failures as jf  # lazily: it imports this module
    return jf


def trace(step, outcome, reason, trace_id, **meta):
    tracing.write_action("pr_sub", f"pr_sub.{step}", outcome, reason, trace_id, **meta)


def note(sub, ev, step, reason=None, **meta):
    """One activity line for an event (root writes it: `ra-turn note sub`, the chat bridge only). Best effort."""
    _, problem, _ = turn_record.note_sub(sub["id"], ev["kind"], step, trace_id=ev.get("trace_id"), reason=reason,
                                         job=meta.get("job") or ev.get("job"), pr=meta.get("pr") or bound_pr(sub))
    if problem:
        log(f"PR subscription {sub['id']}: no activity line ({problem})")


def stderr_log(msg):
    print(msg, file=sys.stderr, flush=True)


# --- State -------------------------------------------------------------------------------------------------

@contextlib.contextmanager
def locked():
    """`with locked() as st:` the state ({"v": 1, "subs": {id: record}}), written back when the block ends
    without an exception."""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    with _lock, STATE.with_suffix(".lock").open("a") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        try:
            st = json.loads(STATE.read_text())
        except (OSError, ValueError):
            st = {}
        if not isinstance(st, dict) or not isinstance(st.get("subs"), dict):
            st = {"v": 1, "subs": {}}
        yield st
        host_config.write_json(STATE, st, indent=1, mode=0o600)


def snapshot():
    """A copy of every record (no lock held afterwards)."""
    with locked() as st:
        return json.loads(json.dumps(st["subs"]))


def live(sub):
    return isinstance(sub, dict) and sub.get("status") in LIVE


def bound_pr(sub):
    return (sub.get("pr") or {}).get("number")


def bind_label(bind):
    if "pr" in bind:
        return f"#{bind['pr']}"
    if "job" in bind:
        return f"the PR of job {bind['job']}"
    return f"the PR of branch {bind['branch']}"


def end_local(sub, reason, now=None):
    """Mark the record ended (the caller holds the lock and ends root's copy)."""
    sub.update(status="ended", ended={"at": int(now or time.time()), "reason": reason}, events=[])


def prune(st, now):
    for sid in [k for k, s in st["subs"].items() if not isinstance(s, dict) or (
            s.get("status") == "ended" and (s.get("ended") or {}).get("at", 0) < now - ENDED_KEPT
            and not (s.get("card") or {}).get("open"))]:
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


def github(repo):
    """The repo's GitHub client, or Refused when it has none. Its diagnostics go to stderr (pr-sub's stdout is JSON)."""
    dj = dev_jobs()
    gh_repo = dj.github_repo(dj.WORKSPACE / repo)
    auth = dj.GitHubAuth(gh_repo, stderr_log)
    if not auth.mode:
        raise Refused("not_setup", f"{repo} has no GitHub identity on this host")
    return dj.GitHub(auth, gh_repo)


def pr_facts(pr, gh_repo):
    """What a subscription keeps of a GitHub PR: number, url, branch, author, title, head, draft, state."""
    head = pr.get("head") or {}
    author = str((pr.get("user") or {}).get("login") or "")
    state = "merged" if pr.get("merged") or pr.get("merged_at") else str(pr.get("state") or "")
    return {"number": pr["number"], "url": pr.get("html_url") or "", "branch": head.get("ref") or "",
            "author": author if GITHUB_LOGIN.fullmatch(author) else "", "title": str(pr.get("title") or ""),
            "same_repo": ((head.get("repo") or {}).get("full_name") or "").lower() == gh_repo.lower(),
            "head": head.get("sha") or "", "draft": bool(pr.get("draft")), "state": state}


def agent_pr_problem(facts):
    prefix = dev_jobs().JOB_BRANCH_PREFIX
    if not facts["same_repo"] or not facts["branch"].startswith(prefix):
        return f"#{facts['number']} isn't a same-repo {prefix}* PR (only those send events here)"
    if facts["state"] != "open":
        return f"#{facts['number']} is already {facts['state']}"
    return None


def job_pr(job):
    """The PR a job opened or continues, or None."""
    return job.get("pr_number") or (job.get("continues") or {}).get("pr") or None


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
        if not (dj.WORKSPACE / repo / ".git").exists():
            have = ", ".join(sorted(p.parent.name for p in dj.WORKSPACE.glob("*/.git"))) or "none"
            raise Refused("clone_missing", f"no clone at ~/workspace/{repo} (have: {have})")
        facts, number = None, bind.get("pr")
        if "job" in bind:
            if job is None:
                try:
                    job = dj.load_job(bind["job"])
                except (OSError, ValueError):
                    raise Refused("unknown_job", f"no dev job {bind['job']}") from None
            if job.get("repo") != repo or job.get("id") != bind["job"]:
                raise Refused("wrong_repo", f"job {bind['job']} is in {job.get('repo')}, not {repo}")
            number = job_pr(job)  # already has a PR: bind it now, so its next change is an event
        elif "branch" in bind and not bind["branch"].startswith(dj.JOB_BRANCH_PREFIX):
            raise Refused("not_agent_branch", f"only {dj.JOB_BRANCH_PREFIX}* branches send events here")
        if number or "branch" in bind:
            gh = gh or github(repo)
            try:
                pr = gh.get_pr(number) if number else branch_pr(gh, bind["branch"])
            except Exception as e:  # noqa: BLE001  (GitHub down: nothing set, say so)
                raise Refused("github_error", f"couldn't check the PR on GitHub ({e.__class__.__name__})") from None
            if pr:
                facts = pr_facts(pr, gh.repo)
                if why := agent_pr_problem(facts):
                    raise Refused("not_open_agent_pr", why)
            elif number:
                raise Refused("no_pr", f"no PR #{number} in {repo}")
        req = {"id": secrets.token_hex(4), "repo": repo, "bind": bind, "note": (note_text or "").strip(),
               "grants": list(grant_names or []), "origin": origin_from_env(env)}
        kept, problem, refused = turn_record.sign("sub", req, trace_id=trace_id)
        if problem:
            raise Refused("root_refused" if refused else "root_unavailable", problem)
    except Refused as e:
        trace("subscribe", "refused", e.reason, trace_id)
        raise
    record = {k: kept[k] for k in ("id", "repo", "bind", "note", "grants", "origin")}
    record.update(created=now, status="new", trace_id=trace_id, pr=None, seen=None, shas=[], pushes=[], events=[],
                  jobs=[], card={})
    if facts:
        adopt(record, facts)
    with locked() as st:
        prune(st, now)
        st["subs"][record["id"]] = record
    trace("subscribe", "ok", None, trace_id, sub=record["id"], bound=bool(facts), grant=bool(record["grants"]))
    return record


def discard(sid, trace_id=None):
    """agent-dev: the job of a subscription just signed couldn't be queued: end it (root's copy too) and drop it."""
    turn_record.end_sub(sid, "cancelled", trace_id=trace_id)
    with locked() as st:
        st["subs"].pop(sid, None)
    trace("cancel", "ok", "job_not_queued", trace_id, sub=sid)


def adopt(sub, facts):
    """Bind `sub` to the PR `facts` describe and take what it shows now as what it has seen (no event)."""
    sub["pr"] = {k: facts[k] for k in ("number", "url", "branch", "author", "title")}
    sub["seen"] = {"head": facts["head"], "draft": facts["draft"], "state": facts["state"]}
    if facts["head"] and facts["head"] not in sub["shas"]:
        sub["shas"].append(facts["head"])


def branch_pr(gh, branch):
    """The one open same-repo PR whose head ref is exactly `branch` (GitHub's head filter), or None (none, or more
    than one)."""
    found = [pr for pr in gh.open_prs_with_head(branch) if (pr.get("head") or {}).get("ref") == branch
             and ((pr.get("head") or {}).get("repo") or {}).get("full_name", "").lower() == gh.repo.lower()]
    return found[0] if len(found) == 1 else None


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
    """pr-sub cancel: end it (root first). -> the record. Refused when it isn't live or isn't the owner's turn."""
    trace_id = tracing.current_trace_id() or tracing.new_trace_id()
    try:
        owner_turn()
        sub = snapshot().get(sid)
        if not live(sub):
            raise Refused("not_live", f"no live subscription {sid} (see pr-sub list)")
        _, problem, refused = turn_record.end_sub(sid, "cancelled", trace_id=trace_id)
        if problem:
            raise Refused("root_refused" if refused else "root_unavailable", problem)
    except Refused as e:
        trace("cancel", "refused", e.reason, trace_id)
        raise
    with locked() as st:
        sub = st["subs"].get(sid)
        if live(sub):
            end_local(sub, "cancelled")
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


def running_job(repo, number, branch):
    """The id of a dev job queued or running on PR `number` (or, while either number is unknown, its branch) of
    `repo`, or None."""
    me = follows(repo, number, branch)
    for j in dev_jobs().list_jobs():
        if j.get("status") in ("queued", "running") and dev_job_leases.same_pr(j, me):
            return j["id"]
    return None


def commit_count(repo, old, new):
    dj = dev_jobs()
    if not (old and new and SHA.fullmatch(old) and SHA.fullmatch(new)):
        return None
    try:
        return int(dj.git(dj.WORKSPACE / repo, "rev-list", "--count", f"{old}..{new}"))
    except (dj.JobError, ValueError, OSError):
        return None


def bind(kept, gh):
    """The PR facts the subscription (root's copy) follows now, or None (nothing to follow yet).
    -> (facts, end reason or None). A pinned or --pr number wins; else the job's record or the branch's one open PR."""
    number = ra_signed.bound_pr(kept)
    if number is None and "job" in kept["bind"]:
        try:
            job = dev_jobs().load_job(kept["bind"]["job"])
        except (OSError, ValueError):
            return None, "no_pr"
        number = job_pr(job)
        if not number:
            return None, ("no_pr" if job.get("status") in ("done", "failed", "cancelled") else None)
    if number is None and "branch" in kept["bind"]:
        pr = branch_pr(gh, kept["bind"]["branch"])
        return (pr_facts(pr, gh.repo), None) if pr else (None, None)
    return pr_facts(gh.get_pr(number), gh.repo), None


def pinned(kept, facts, trace_id):
    """Root's copy with the PR `facts` describe pinned (a --job or --branch binding's first PR), or None when root
    refused it (another PR than the one it was set for) or couldn't be asked."""
    if "pr" in kept["bind"] or (kept.get("pin") or {}).get("pr") == facts["number"]:
        return kept
    out, problem, refused = turn_record.pin_sub(kept["id"], facts["number"], facts["branch"], trace_id=trace_id)
    if problem:
        trace("matched", "refused" if refused else "error", "pin_refused" if refused else "root_unavailable",
              trace_id, sub=kept["id"], pr=facts["number"])
        return None
    return out


def resolve(sub, gh, trace_id):
    """(root's copy, the PR's facts now or None, end reason or None) for a live subscription, the PR pinned with
    root when it was just found. Raises for GitHub errors; (None, None, reason) when root has no valid copy."""
    kept, problem, refused = turn_record.verify_sub(sub["id"], trace_id=trace_id)
    if problem:
        return None, None, ("unverified" if refused else None)
    facts, ended = bind(kept, gh)
    if facts and not agent_pr_problem(dict(facts, state="open")):
        kept = pinned(kept, facts, trace_id)
        if kept is None:
            return None, None, None
    elif facts:
        facts = None  # a fork or another branch: never followed
    return kept, facts, ended


def observe(repo, gh, scan_trace=None, trigger="rescan"):
    """After a pr_sync scan of `repo` (its fetch done): each live subscription's PR against what it last saw
    (module docstring). Never raises."""
    try:
        subs = [s for s in snapshot().values() if live(s) and s.get("repo") == repo]
    except Exception as e:  # noqa: BLE001
        return log(f"PR subscriptions of {repo}: {e!r}")
    for sub in subs:
        try:
            kept, facts, ended = resolve(sub, gh, scan_trace)
        except Exception as e:  # noqa: BLE001  (GitHub down: the next rescan looks again)
            log(f"PR subscription {sub['id']}: {e!r}")
            trace("received", "error", "github_error", scan_trace, sub=sub["id"])
            continue
        if kept is None:
            if ended:
                end(sub["id"], ended, scan_trace)
            continue
        try:
            for record, ev, step, reason in changed(sub["id"], facts, ended, trigger, scan_trace):
                note(record, ev, step, reason)
        except Exception as e:  # noqa: BLE001
            log(f"PR subscription {sub['id']}: {e!r}")


def changed(sid, facts, ended, trigger, scan_trace):
    """Compare and record, under the lock: a new event, a recorded push, a new binding or nothing.
    -> [(record copy, event, activity step, reason)] for note() once the lock is released."""
    notes = []
    with locked() as st:
        sub = st["subs"].get(sid)
        if not live(sub):
            return notes
        if ended:
            if not any(e.get("last") for e in sub["events"]):
                ev = new_event("ended", trigger, scan_trace, sub, reason=ended, last=True)
                sub["events"].append(ev)
                notes.append((ev, "matched", ended))
            return [(json.loads(json.dumps(sub)), *n) for n in notes]
        if facts is None:
            return notes
        if not sub.get("pr") or bound_pr(sub) != facts["number"]:
            adopt(sub, facts)
            if facts["state"] == "open":
                return notes
            sub["seen"]["state"] = "open"  # bound to an already merged or closed PR: report it below
        seen, changes = sub["seen"], []
        busy = running_job(sub["repo"], facts["number"], facts["branch"])
        head, old = facts["head"], seen.get("head")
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
        if seen.get("draft") and not facts["draft"] and facts["state"] == "open":
            changes.append("ready")
        seen["draft"] = facts["draft"]
        if facts["state"] in ("merged", "closed") and seen.get("state") == "open":
            changes.append(facts["state"])
        seen["state"] = facts["state"]
        sub["pr"].update(title=facts["title"], author=facts["author"] or sub["pr"].get("author") or "",
                         url=facts["url"] or sub["pr"].get("url") or "")
        if changes:
            kind = next(k for k in ("merged", "closed", "ready", "push") if k in changes)
            ev = new_event(kind, trigger, scan_trace, sub, changes=changes, head=head, old=old,
                           pushes=sub["pushes"] + pushes, last=kind in ("merged", "closed"), noted=True)
            sub["pushes"] = []
            sub["events"].append(ev)
            notes.append((ev, "matched", None))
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


def covers(sub, job):
    """sub follows the PR `job` worked on: the job it was set for, or the same PR (a known number on both sides
    wins over the branch: dev_job_leases.same_pr). An unbound --branch subscription matches by the branch only once
    its PR is found (resolve_branch())."""
    if not live(sub) or sub.get("repo") != job.get("repo"):
        return False
    if sub["bind"].get("job") == job.get("id"):
        return True
    number = bound_pr(sub) or sub["bind"].get("pr")
    if not number:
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


def resolve_branch(job):
    """Unbound --branch subscriptions on the branch `job` worked on: bind each to the one open same-repo PR with
    exactly that head (branch_pr), as a rescan would. The worker: no pin with root (the bridge pins it later)."""
    branch = job.get("branch") or (job.get("continues") or {}).get("branch")
    waiting = [s for s in snapshot().values() if live(s) and s.get("repo") == job.get("repo") and not s.get("pr")
               and s["bind"].get("branch") == branch]
    if not (branch and waiting):
        return
    pr = branch_pr(github(job["repo"]), branch)
    if not pr:
        return
    facts = pr_facts(pr, pr.get("base", {}).get("repo", {}).get("full_name") or job["repo"])
    facts["same_repo"] = True  # branch_pr checked it
    if job_pr(job) and job_pr(job) != facts["number"]:
        return
    with locked() as st:
        for s in waiting:
            rec = st["subs"].get(s["id"])
            if live(rec) and not rec.get("pr"):
                adopt(rec, facts)


def job_ended(job):
    """job_queue.finish_job: a dev job reached its end. For each subscription following its PR: one event (for a
    decision, the oldest subscription's event is the one its decision turn takes), with the job's pushes. Never
    raises."""
    try:
        result = job_result(job)
        if not result:
            return
        with contextlib.suppress(Exception):
            resolve_branch(job)
        if not any(covers(s, job) for s in snapshot().values()):
            return
        head = branch_head(job)
        with locked() as st:
            covering = sorted((s for s in st["subs"].values() if covers(s, job)), key=lambda s: s.get("created", 0))
            for i, sub in enumerate(covering):
                add_job_event(sub, job, result, head, decision_turn=result == "decision" and i == 0)
    except Exception as e:  # noqa: BLE001  (the worker goes on)
        log(f"PR subscriptions: job {job.get('id')}: {e!r}")


def add_job_event(sub, job, result, head, decision_turn=False):
    if not sub.get("pr") and sub["bind"].get("job") == job.get("id") and job.get("pr_number"):
        sub["pr"] = {"number": job["pr_number"], "url": job.get("pr_url") or "", "branch": job.get("branch") or "",
                     "author": "", "title": job.get("title") or ""}
        sub["seen"] = {"head": None, "draft": False, "state": "open"}
    seen = sub.get("seen") or {}
    old = seen.get("head")
    if head and head != old and head not in sub["shas"]:
        sub["shas"].append(head)
        sub["pushes"].append({"job": job["id"], "commits": commit_count(sub["repo"], old, head), "old": old,
                              "new": head})
        if sub.get("seen"):
            sub["seen"]["head"] = head
    no_pr = not sub.get("pr") and sub["bind"].get("job") == job.get("id") and job.get("status") in ("done", "failed")
    ev = new_event("job", "job_end", job.get("trace_id"), sub, result=result, job=job["id"], head=head or old,
                   old=old, pushes=sub["pushes"], last=no_pr, decision_turn=decision_turn)
    sub["pushes"] = []
    if job["id"] not in sub["jobs"]:
        sub["jobs"].append(job["id"])
    sub["events"].append(ev)


def reported(job_id):
    """A live subscription reports this job's end (its failure event replaces the investigation turn)."""
    try:
        return any(live(s) and job_id in (s.get("jobs") or []) for s in snapshot().values())
    except Exception:  # noqa: BLE001
        return False


def take_decision(job_id):
    """For job_failures.run_decision: (root's copy of the subscription, the record, its decision event) when a live
    subscription waits to hold this job's decision turn, the event taken; else None."""
    with locked() as st:
        for sub in st["subs"].values():
            ev = next((e for e in sub.get("events") or [] if e.get("kind") == "job" and e.get("decision_turn")
                       and e.get("job") == job_id), None)
            if live(sub) and ev:
                sub["events"].remove(ev)
                record = json.loads(json.dumps(sub))
                break
        else:
            return None
    kept, problem, _ = turn_record.verify_sub(record["id"], trace_id=ev["trace_id"])
    if problem:
        trace("turn", "skipped", "unverified", ev["trace_id"], sub=record["id"])
        end(record["id"], "unverified", ev["trace_id"])
        return None
    return kept, record, ev


# --- Ending, resuming (the bridge; lib/devjobs/pr_sub_turns.py delivers and writes the prompts) ------------------------------------

def end(sid, reason, trace_id=None):
    """The bridge ends a subscription: root's copy first (best effort), then the record."""
    _, problem, _ = turn_record.end_sub(sid, reason, trace_id=trace_id)
    if problem:
        log(f"PR subscription {sid}: root didn't end it: {problem}")
    with locked() as st:
        sub = st["subs"].get(sid)
        if live(sub):
            end_local(sub, reason)
    trace("end", "ok" if not problem else "error", reason if not problem else "root_unavailable", trace_id, sub=sid)


def gone(notices, chat, sub, ev):
    """The conversation can't be resumed: one short notice in `chat` (root's, or the owner's when the bridge may not
    use root's), then the subscription ends."""
    number = bound_pr(sub)
    text = notice(f"📡 {f'#{number}' if number else 'PR'} changed, session gone, subscription ended",
                  ("Repo", sub.get("repo")), ("Subscription", sub["id"]))
    try:
        notices.send_text(Origin(str(chat)), text, trace_id=ev["trace_id"])
    except Exception as e:  # noqa: BLE001
        log(f"PR subscription {sub['id']}: notice not sent: {e!r}")
    note(sub, ev, "notice", "session_gone")
    end(sub["id"], "session_gone", ev["trace_id"])


def failed(notices, kept, sub, ev, reason):
    """A usage limit or a provider error: one short notice; the subscription stays for the next event (accepted:
    this event is left unhandled)."""
    number = bound_pr(sub)
    why = "usage limit" if reason == "usage_limit" else "provider error"
    text = notice(f"📡 {f'#{number}' if number else 'PR'} changed, not handled ({why})", ("Repo", sub.get("repo")),
                  ("Event", event_words(ev)), ("Subscription", sub["id"]), "The subscription stays on.")
    try:
        notices.send_text(Origin(str(kept["origin"]["chat_id"])), text, trace_id=ev["trace_id"])
    except Exception as e:  # noqa: BLE001
        log(f"PR subscription {sub['id']}: notice not sent: {e!r}")
    note(sub, ev, "failed", reason)


def resumable(state, lock, chat_id, kept, agents):
    """(conv_id, dest, session, options, profile_id) of the subscribing conversation when it can be resumed as root
    recorded it (the same agent and account: job_failures.origin_identity), else None."""
    origin = kept.get("origin") or {}
    cid = origin.get("conv_id")
    with lock:
        conv = conversations.get(state.get(str(chat_id)) or {}, cid) if cid else None
        dest = chat_selection.current(conv) if conv else None
        if not dest or not conv.get("session") or conv.get("gateway_work") or \
                job_failures().origin_identity(conv, origin, agents) is None:
            return None
        session, profile_id = conv["session"], conv.get("profile_id")
    try:
        options = named_profiles.launch_options(profile_id, dest.agent)
    except ValueError:
        return None
    return cid, dest, session, options, profile_id


def event_words(ev):
    if ev["kind"] == "job":
        return f"dev job {ev['job']} {JOB_WORDS.get(ev.get('result'), 'ended')}"
    if ev["kind"] == "ended":
        return "its job ended without a PR"
    return ", ".join(EVENT_WORDS[c] for c in ev.get("changes") or [ev["kind"]])

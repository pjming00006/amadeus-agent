"""PR subscriptions: the owner tells a chat conversation to follow a PR; PR events and dev job results come back into
that conversation, which decides whether to act.

subscribe() records the binding, note, grant and origin from the owner's chat turn. Root keeps the signed
copy. The bridge pins a job or branch to one same-repo PR with root before delivery. Only the pinned PR
counts afterwards, even if another PR uses the branch.

observe() checks for PR changes on each pr_sync scan. Pushes during a job wait for the next event.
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
from devjobs import dev_job_git, dev_job_leases, dev_job_recovery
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
ENDED_KEPT = 7 * 86400
log = host_config.log
_lock = threading.Lock()  # the bridge's threads (rescan, main, workers); the file lock covers the worker process
# Only the bridge can request a retry as the bridge. Never take this instruction from the agent's state file.
_ending = {}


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


def end_local(sub, ended, trace_id):
    """Apply root's recorded ending under the lock. A fresh confirmation allows another card edit."""
    # Dropping an undelivered result must not suppress the job's ordinary failure report.
    pending = {ev.get("job") for ev in sub["events"] if ev.get("kind") == "job"}
    sub["jobs"] = [jid for jid in sub.get("jobs", []) if jid not in pending]
    sub.update(status="ended", ended=ended, events=[])
    if (card := sub.get("card")) and card.get("open"):
        card.pop("close_failed", None)
        card["close_trace"] = trace_id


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


def pr_facts(pr, gh_repo):
    """What a subscription keeps of a GitHub PR: number, url, branch, author, title, head, draft, state."""
    head = pr.get("head") or {}
    author = str((pr.get("user") or {}).get("login") or "")
    state = "merged" if pr.get("merged") or pr.get("merged_at") else str(pr.get("state") or "")
    base = ((pr.get("base") or {}).get("repo") or {}).get("full_name")
    return {"number": pr["number"], "url": f"https://github.com/{gh_repo}/pull/{pr['number']}",
            "branch": head.get("ref") or "",
            "author": author if GITHUB_LOGIN.fullmatch(author) else "", "title": str(pr.get("title") or ""),
            "same_repo": ((head.get("repo") or {}).get("full_name") or "").lower() == gh_repo.lower()
                         and (base or "").lower() == gh_repo.lower(),
            "head": head.get("sha") or "", "draft": bool(pr.get("draft")), "state": state}


def agent_pr_problem(facts):
    prefix = dev_jobs().JOB_BRANCH_PREFIX
    if not facts["same_repo"] or not facts["branch"].startswith(prefix) or not SHA.fullmatch(facts["head"]):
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
            end_local(sub, reply["ended"], trace_id)
        else:
            st["subs"].pop(sid, None)
    trace("cancel", "ok", "job_not_queued", trace_id, sub=sid)


def adopt(sub, facts, base=None):
    """Use the job base for a newly opened PR so the first push reaches the next prompt."""
    baseline = base if SHA.fullmatch(base or "") else facts["head"]
    sub["pr"] = {k: facts[k] for k in ("number", "url", "branch", "author", "title")}
    sub["seen"] = {"head": baseline, "draft": facts["draft"], "state": facts["state"]}
    if baseline and baseline not in sub["shas"]:
        sub["shas"].append(baseline)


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
            end_local(sub, reply["ended"], trace_id)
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


def commit_count(repo, old, new):
    dj = dev_jobs()
    if not (old and new and SHA.fullmatch(old) and SHA.fullmatch(new)):
        return None
    try:
        return int(dj.git(dj.WORKSPACE / repo, "rev-list", "--count", f"{old}..{new}"))
    except (dj.JobError, ValueError, OSError):
        return None


def verify_branch_job(kept, candidate, job, trace_id):
    """A worker match is a hint. Check the saved result and the original job before trusting the association."""
    branch, number = kept["bind"]["branch"], candidate.get("number")
    if (not job or job.get("status") not in ("done", "failed", "cancelled")
            or job.get("repo") != kept["repo"] or candidate.get("branch") != branch
            or (job.get("expected_repo") or kept["full_name"]).lower() != kept["full_name"].lower()
            or (job.get("branch") or (job.get("continues") or {}).get("branch")) != branch
            or type(number) is not int or not 0 < number < 10**9 or (job_pr(job) and job_pr(job) != number)):
        raise Refused("wrong_pr", "the worker match does not belong to this job and branch")
    # Only the signed fields matter. Completed jobs may contain large assessments and logs.
    signed, problem, _ = turn_record.verify_job({k: job[k] for k in ra_signed.RETRY_FIELDS if k in job},
                                               trace_id=trace_id)
    if problem or not signed:
        raise Refused("unverified", "could not verify the worker job")
    cont = signed.get("continues") or {}
    if ((job_pr(signed) and job_pr(signed) != number) or (cont.get("branch") and cont["branch"] != branch)
            or (not cont.get("pr") and not cont.get("branch") and ra_signed.job_branch(signed) != branch)):
        raise Refused("wrong_pr", "the signed job does not match the PR")


def waiting_branch(kept):
    return "branch" in kept["bind"] and not (kept.get("initial") or kept.get("pin"))


def binding(sub, kept, trace_id, event_job=None):
    """Return the exact number to check on GitHub and any end reason. Only a waiting branch may search by ref."""
    number = ra_signed.bound_pr(kept) or (kept.get("initial") or {}).get("pr")
    if number is None and "job" in kept["bind"]:
        try:
            job = dev_jobs().load_job(kept["bind"]["job"])
        except (OSError, ValueError):
            return None, None  # start --subscribe signs before queueing
        if job.get("repo") != kept["repo"] or job.get("id") != kept["bind"]["job"]:
            raise Refused("wrong_repo", "the job does not match this subscription")
        number = job_pr(job)
        if not number:
            return None, ("no_pr" if job.get("status") in ("done", "failed", "cancelled") else None)
    if waiting_branch(kept) and (candidate := sub.get("pr")):
        jid = candidate.get("job")
        if not isinstance(jid, str) or not ra_signed.JOB_ID(jid):
            raise Refused("unverified", "the worker match has no job")
        if not event_job or event_job["id"] != jid:
            verify_branch_job(kept, candidate, job_failures().load(jid), trace_id)
        if event_job:  # A second result can arrive before the bridge pins the first match.
            verify_branch_job(kept, candidate, event_job, trace_id)
        number = candidate["number"]
    return number, None


def lookup(kept, gh, number):
    """Check the exact PR last so a closure during the branch search wins over branch reuse."""
    worker = waiting_branch(kept)
    match = branch_pr(gh, kept["bind"]["branch"]) if worker else None
    pr = gh.get_pr(number)
    if pr is None:
        raise OSError("GitHub returned no PR")
    if pr.get("number") != number:
        raise Refused("wrong_pr", "the PR number does not match")
    if worker and pr.get("state") == "open" and (not match or match["number"] != number):
        raise Refused("wrong_pr", "the worker match is not the unique open PR on this branch")
    return pr


def pinned(kept, facts, trace_id, *, job_head=None):
    """Return (root's pinned copy or None, definitive refusal). An unavailable root can be asked again."""
    # A worker can beat the webhook, even for an existing pin. Record its live head without
    # authorizing a review. Never consume a different, later push on a job result.
    observation = None
    observed = kept.get("observed")
    if not observed or (job_head == facts["head"] and observed["head"] != job_head):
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
        pinned_copy, refused = pinned(kept, facts, trace_id)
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
        if not sub.get("pr") or bound_pr(sub) != facts["number"]:
            job = job_failures().load(busy) if busy else None
            adopt(sub, facts, job_base(job or {}))
            sub["seen"]["state"] = "open"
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
        if seen.get("draft") and not facts["draft"] and facts["state"] == "open":
            changes.append("ready")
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
        if "pr.review" in kept["grants"] or (event and event["last"]):
            # Only the bridge's fresh GitHub observation reaches root. An event in the writable queue never
            # creates eligibility. Record baselines and suppressed pushes too, with no eligible event.
            observation = dict(head=head, draft=facts["draft"], state=facts["state"],
                               event=event["kind"] if event and (not busy or event["last"]) else None)
            _, problem, _ = turn_record.pin_sub(sid, facts["number"], facts["branch"], observation=observation,
                                                 trace_id=event["trace_id"] if event else scan_trace)
            if problem:
                raise Refused("pin_refused", "root could not verify the PR observation")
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


def covers(sub, job):
    """sub follows the PR `job` worked on: the job it was set for, or the same PR (a known number on both sides
    wins over the branch: dev_job_leases.same_pr). An unbound --branch subscription matches by the branch only once
    its PR is found (resolve_branch())."""
    if not live(sub) or sub.get("repo") != job.get("repo"):
        return False
    if job.get("expected_repo") and job["expected_repo"].lower() != sub["full_name"].lower():
        return False
    number = bound_pr(sub) or sub["bind"].get("pr")
    if sub["bind"].get("job") == job.get("id"):
        return not number or not job_pr(job) or job_pr(job) == number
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


def capture_head(job):
    """Publish the job's last remote head in the same save as its terminal status."""
    try:
        if job.get("branch") and any(live(s) and s["repo"] == job["repo"] for s in snapshot().values()):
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
    if agent_pr_problem(facts) or (job_pr(job) and job_pr(job) != facts["number"]):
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
                    sub["events"].append(new_event("ended", "job_end", job.get("trace_id"), sub,
                                                   reason="no_pr", last=True, job=job["id"]))
    except Exception as e:  # noqa: BLE001  (the worker goes on)
        log(f"PR subscriptions: job {job.get('id')}: {e!r}")


def add_job_event(sub, job, result, head, decision_turn=False):
    if job["id"] in sub["jobs"]:
        return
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
    no_pr = not sub.get("pr") and sub["bind"].get("job") == job.get("id") and job.get("status") in ("done", "failed")
    ev = new_event("job", "job_end", job.get("trace_id"), sub, result=result, job=job["id"], head=head or old,
                   old=old, pushes=sub["pushes"], last=no_pr, decision_turn=decision_turn)
    sub["pushes"] = []
    sub["jobs"].append(job["id"])
    sub["events"].append(ev)


def reported(job_id):
    """An activated subscription owns the result, including one already delivered or left silent."""
    try:
        return any(s.get("card") and job_id in (s.get("jobs") or []) for s in snapshot().values())
    except Exception:  # noqa: BLE001
        return False


def awaiting_delivery(job_id, decide):
    """A pending subscription cannot yet take responsibility for a failure or decision."""
    try:
        return any((not decide or sub["status"] == "new" or pending_end(sub["id"]))
                   and any(ev.get("job") == job_id and (ev.get("decision_turn") if decide else ev.get("result") == "failed")
                           for ev in sub["events"])
                   for sub in snapshot().values())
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
            end_local(sub, reply["ended"], trace_id)
    _ending.pop(sid, None)
    trace("end", "ok", reply["ended"]["reason"], trace_id, sub=sid)
    return reply

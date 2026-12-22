"""PR subscriptions: the owner tells a chat conversation to follow a PR; PR events and dev job results come back into
that conversation, which decides whether to act.

subscribe() records the binding, note, grant and origin from the owner's chat turn. Root keeps the signed
copy. The bridge pins a job or branch to one same-repo PR with root before delivery. Only the pinned PR
counts afterwards, even if another PR uses the branch.

observe() logs the PR facts of each pr_sync scan (lib/devjobs/loop_facts.py) and keeps each subscription's PR
binding and root's observation up to date. job_progress() logs a published step or a finished review as a fact
whether or not anything follows the PR. job_ended() binds waiting --branch subscriptions to the job's PR.
A subscription keeps no events of its own: pr_sub_feed consumes the facts from the activity log (a cursor, one
delivery at a time) and pr_sub_turns handles activation and delivery in the subscribing conversation. See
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
from devjobs import dev_job_git, dev_job_leases, dev_job_recovery, loop_content, loop_facts, pr_sub_context
from devjobs.pr_sub_binding import (
    SHA, Refused, adopt, agent_pr_problem, binding, bound_pr, branch_pr, dev_jobs, finished_before_open, follows,
    job_base, job_failures, job_pr, lookup, pr_facts, running_job,
)
from ra_common import loop_events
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
    """One activity line for an event (root writes it: `ra-turn note sub`, the chat bridge only). The Feed reads
    the delivered ones, the start (event "subscribed") and the ending from the log. Best effort: logged and traced."""
    verdict = loop_events.verdict_code(ev.get("outcome")) if ev.get("kind") in ("job", "review_completed") else None
    _, problem, refused = turn_record.note_sub(
        sub["id"], ev["kind"], step, trace_id=ev.get("trace_id"), reason=reason, job=meta.get("job") or ev.get("job"),
        pr=meta.get("pr") or bound_pr(sub), round=ev.get("round"), verdict=verdict, findings=ev.get("findings"))
    if problem:
        log(f"PR subscription {sub['id']}: no activity line ({problem})")
        trace("note", "refused" if refused else "error", "root_refused" if refused else "root_unavailable",
              ev.get("trace_id"), sub=sub["id"], event=loop_events.sub_event_code(ev.get("kind")), stage=step)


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
                    and isinstance(s.get("note"), str)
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
        for sub in st["subs"].values():
            sub.pop("events", None)  # the event queue of older records: facts are read from the activity log now
        yield st
        host_config.write_json(STATE, st, indent=1, mode=0o600)


def snapshot():
    """A copy of every record (no lock held afterwards)."""
    return read_state()["subs"]


def queued(sub):
    """The subscription's delivery waiting for its turn or in it ({"fact", "kind", "job", "at", "state": pending |
    running, ...}), or None."""
    d = sub.get("delivery") if isinstance(sub, dict) else None
    return d if isinstance(d, dict) and d.get("state") in ("pending", "running") else None


def live(sub):
    return isinstance(sub, dict) and sub.get("status") in LIVE and sub.get("id") not in _ending


def bind_label(bind):
    if "pr" in bind:
        return f"#{bind['pr']}"
    if "job" in bind:
        return f"the PR of job {bind['job']}"
    return f"the PR of branch {bind['branch']}"


def end_local(st, sub, ended, trace_id):
    """Apply root's recorded ending under the lock. A fresh confirmation allows another card edit."""
    if sub.get("status") == "active":  # root's `end sub` puts the ending in the log (and so in the Feed)
        pr_sub_context.board(sub, trace_id, close=True)
    # Dropping an undelivered result must not suppress the job's ordinary failure report.
    if (waiting := queued(sub)) and waiting.get("kind") == "job" and waiting["state"] == "pending":
        sub["jobs"] = [jid for jid in sub.get("jobs", []) if jid != waiting.get("job")]
    sub.update(status="ended", ended=ended, delivery=None)
    if (card := sub.get("card")) and card.get("open"):
        card.pop("close_failed", None)
        card["close_trace"] = trace_id


def prune(st, now):
    for sid in [k for k, s in st["subs"].items() if not isinstance(s, dict) or (
            s.get("status") == "ended" and (s.get("ended") or {}).get("at", 0) < now - ENDED_KEPT
            and not queued(s) and not (s.get("card") or {}).get("open"))]:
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
    record.update(created=now, status="new", trace_id=trace_id, pr=None, seen=None, shas=[], pushes=[], jobs=[],
                  card={}, cursor=loop_facts.position(), delivery=None)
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


def public(sub):
    """A record as `pr-sub list` shows it."""
    return {"id": sub["id"], "repo": sub["repo"], "bind": sub["bind"], "pr": bound_pr(sub), "status": sub["status"],
            "note": sub["note"], "grants": sub.get("grants") or [], "created": sub.get("created"),
            "pending_events": waiting_count(sub), "ended": sub.get("ended")}


def waiting_count(sub):
    """How many events the subscription hasn't delivered (its delivery and what the log holds for it)."""
    from devjobs import pr_sub_feed  # lazily: it imports this module
    try:
        return len(pr_sub_feed.pending_of(sub))
    except Exception:  # noqa: BLE001 (a listing never fails on the log)
        return 1 if queued(sub) else 0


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


# --- PR facts and bindings (the bridge's rescan thread) ------------------------------------------------------------

PR_ORDER = ("merged", "closed", "ready", "push")  # an event's kind when one observation saw more than one change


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


def pr_busy(repo):
    """busy(pr) for loop_facts.observe_prs: the job queued or running on that PR (a push's job)."""
    return lambda p: running_job(repo, p["number"], p.get("branch"), p.get("head"))


def observe(repo, gh, scan_trace=None, trigger="rescan", open_prs=None):
    """After a pr_sync scan of `repo` (its fetch done): the facts of every PR it saw (open_prs: the open agent PRs it
    listed, each {"number", "head", "draft", "state", "branch"}; and each live subscription's PR), logged whether or
    not anything follows them; then each live subscription's binding and root's observation. Never raises."""
    scan_pos = loop_facts.position()  # a match made now: the facts before this scan are its baseline
    try:
        subs = [s for s in snapshot().values() if live(s)]
    except Exception as e:  # noqa: BLE001
        log(f"PR subscriptions of {repo}: {e!r}")
        subs = []
    seen = {p["number"]: p for p in open_prs or [] if p.get("head")}
    resolved = []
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
        resolved.append((kept, facts))
        if facts:
            seen[facts["number"]] = facts
    lookup = (lambda n: pr_facts(gh.get_pr(n), gh.repo)) if open_prs is not None else None
    found = loop_facts.observe_prs(repo, list(seen.values()), scan_trace, busy=pr_busy(repo), lookup=lookup)
    for kept, facts in resolved:
        try:
            changed(kept, facts, found.get(facts["number"], []) if facts else [], scan_trace, scan_pos)
        except Exception as e:  # noqa: BLE001
            log(f"PR subscription {kept['id']}: {e!r}")


def observe_one(kept, facts, trace_id):
    """The bridge found a subscription's PR outside a scan (its FYI card): its facts, then the binding."""
    scan_pos = loop_facts.position()
    found = loop_facts.observe_prs(kept["repo"], [facts], trace_id, busy=pr_busy(kept["repo"]))
    changed(kept, facts, found.get(facts["number"], []), trace_id, scan_pos)


def scan_event(sub, facts, scan_facts, replay, opened_ready):
    """(kind, trace id, busy) of the event this observation starts for the subscription, as pr_sub_feed will group
    it from the same facts (root checks the transition against its own baseline)."""
    kinds, busy = {}, False
    for f in scan_facts:
        kind = loop_events.PR_FACTS[f["kind"]]
        if f["id"] in sub.get("baseline", []):
            continue
        if kind == "push" and f.get("job"):
            busy = busy or f["head"] not in sub["shas"]  # a head it already reported isn't busy
            continue
        if kind == "ready" and f.get("opened"):
            continue
        kinds.setdefault(kind, f["id"])
    if opened_ready:
        kinds.setdefault("ready", replay[0])
    if facts["state"] in ("merged", "closed") and replay:
        kinds.setdefault(facts["state"], replay[-1])
    kind = next((k for k in PR_ORDER if k in kinds), None)
    return kind, loop_events.event_trace(kinds[kind], sub["id"]) if kind else None, busy


def changed(kept, facts, scan_facts, scan_trace, scan_pos=None):
    """Under the lock: the subscription's binding (a new match takes this observation as its baseline: its facts
    before it are skipped, a ready PR opened after the subscription and a merge or close are replayed) and root's
    observation of the PR. Events come from the facts (pr_sub_feed), never from here."""
    sid = kept["id"]
    with locked() as st:
        sub = st["subs"].get(sid)
        if not live(sub):
            return
        sub.update(repo=kept["repo"], full_name=kept["full_name"], bind=kept["bind"])
        if facts is None:
            return
        head, repo, number = facts["head"], kept["repo"], facts["number"]
        opened_ready, replay = False, []
        newly_bound = not sub.get("pr") or bound_pr(sub) != number
        busy = None
        if newly_bound:
            busy = running_job(repo, number, facts["branch"], head if head not in sub["shas"] else None, kept["iat"])
            job = job_failures().load(busy) if busy else None
            opened_ready = ra_signed.opened_ready(kept, facts) and (not busy or finished_before_open(job, facts))
            adopt(sub, facts, job_base(job or {}))
            if busy:
                sub["pr"]["job"] = busy  # the job on this PR: its facts from before this match still count
            replay = [loop_events.fact_id("pr_ready", repo, number, head)] if opened_ready else []
            if facts["state"] in ("merged", "closed"):
                replay.append(loop_events.fact_id(f"pr_{facts['state']}", repo, number, head))
            sub.update(bound_at=scan_pos or loop_facts.position(), replay=replay,
                       baseline=[f["id"] for f in scan_facts if f["kind"] in ("pr_push", "pr_ready")] + replay)
        draft_changed = sub["seen"].get("draft") != facts["draft"]
        sub["seen"]["draft"] = facts["draft"]
        sub["pr"].update(title=facts["title"], author=facts["author"] or sub["pr"].get("author") or "",
                         url=facts["url"] or sub["pr"].get("url") or "")
        kind, event_trace, pushed_busy = scan_event(sub, facts, scan_facts, replay, opened_ready)
        last = kind in ("merged", "closed")
        if not kept.get("observed") or "pr.review" in kept["grants"] or last:
            # Only the bridge's fresh GitHub observation reaches root. A fact or the writable state never creates
            # eligibility. Record baselines and pushes during a job too, with no eligible event.
            observation = {k: facts[k] for k in ("head", "draft", "state", "created_at")}
            observation["event"] = kind if kind and (not (busy or pushed_busy) or opened_ready or last) else None
            _, problem, _ = turn_record.pin_sub(sid, number, facts["branch"], observation=observation,
                                                 trace_id=event_trace or scan_trace)
            if problem:
                raise Refused("pin_refused", "root could not verify the PR observation")
        if sub["status"] == "active" and (newly_bound or draft_changed or kind or pushed_busy):
            # The board follows the PR as the scan saw it (the event itself is delivered from the facts).
            shown = {"kind": kind} if kind else {"kind": "push"} if pushed_busy else None
            pr_sub_context.board(sub, event_trace or scan_trace, shown)


# --- Facts: dev jobs (the worker) -------------------------------------------------------------------------------

def job_result(job):
    """approved | findings | failed for a job that just ended, or None (cancelled, waiting for a PR)."""
    if job.get("status") == "failed":
        return "failed"
    if job.get("status") != "done" or str(job.get("verdict") or "").startswith("waiting for"):
        return None
    return "approved" if job.get("verdict") in ("approve", "clean") else "findings"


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
    """A job ended: bind waiting --branch subscriptions to its PR, and try its facts still waiting once more. Its
    result reaches subscriptions through its `job finish` line (pr_sub_feed). Never raises."""
    loop_facts.flush()
    try:
        if job_result(job) or (not job_pr(job) and job.get("status") in ("done", "cancelled", "failed")):
            resolve_branch(job)
        if job_result(job):
            board_job(job, {"kind": "job", "job": job["id"], **loop_content.summary(job)})
    except Exception as e:  # noqa: BLE001  (the worker goes on)
        log(f"PR subscriptions: job {job.get('id')}: {e!r}")


def record_job_head(sub, job, head):
    """Share the first PR match and push accounting across progress, rescans and the final result."""
    if not sub.get("pr") and sub["bind"].get("job") == job.get("id") and job_pr(job):
        sub["pr"] = {"number": job_pr(job), "url": job.get("pr_url") or "", "branch": job.get("branch") or "",
                     "author": "", "title": job.get("title") or ""}
        sub["seen"] = {"head": None, "draft": False, "state": "open"}
    if not sub.get("pr") and "branch" in sub["bind"]:
        # Keep the candidate's history separate until a lookup confirms this PR. The bridge can
        # already have taken the previous event for verification when the worker publishes again.
        shas = sub.setdefault("candidate_heads", {}).setdefault(str(job_pr(job)), [])
        previous = shas[-1] if shas else None
        pushes = []
    else:
        shas = sub["shas"]
        previous = (sub.get("seen") or {}).get("head")
        pushes, sub["pushes"] = sub["pushes"], []
    old = previous or job_base(job) or (head if job.get("continues") else None)
    if head and head not in shas:
        shas.append(head)
        if head != old:
            pushes.append({"job": job["id"], "commits": commit_count(sub["repo"], old, head), "old": old, "new": head})
    if head and sub.get("seen"):
        sub["seen"]["head"] = head
    return old, pushes


def job_progress(job, kind, *, dev_dir=None, fix_round=None, summary=None, check=None, check_fix=None):
    """Worker only. A published step (dev_completed: its summary and check kept in job["step_reports"], read with
    loop_content.step) or a finished review (review_completed: loop_content.report) becomes one fact, whether or not
    anything follows the PR. Never stops the job."""
    try:
        if not job.get("pr_number"):
            return
        if kind == "dev_completed":
            head = dev_jobs().git(dev_dir, "rev-parse", "HEAD")
            if not SHA.fullmatch(head):
                raise ValueError("missing step commit")
            report = {"round": fix_round, "stage": "dev" if fix_round is None else "fix", "head": head,
                      "summary": summary, "check": check}
            if check_fix:
                report["check_fix"] = check_fix
            job["step_reports"] = [*(job.get("step_reports") or []), report]
            dev_jobs().save_job(job)
            fields = {"round": fix_round}
        else:
            # The findings stay in the job's record: the fact points at them (job, round, head; loop_content).
            head = job["review_reports"][-1]["head"]
            if not SHA.fullmatch(head):
                raise ValueError("missing step commit")
            summary_ = loop_content.summary(job)
            rnd = summary_["round"] if summary_["round"] is not None else job["review_reports"][-1].get("round")
            fields = {"round": rnd, "verdict": loop_events.verdict_code(summary_["outcome"]),
                      "findings": summary_["findings"]}
        loop_facts.job_fact(job, kind, pr=job_pr(job), head=head, **fields)
        board_job(job, dict(fields, kind=kind, outcome=fields.get("verdict") and fields["verdict"].replace("_", " ")),
                  progress=True)
    except Exception as exc:  # noqa: BLE001 (a failed progress update never stops the job)
        trace("progress", "error", type(exc).__name__, job.get("trace_id"), job_id=job["id"], event=kind)
        log(f"PR subscriptions: job {job['id']} progress failed ({type(exc).__name__})")


def board_job(job, shown, progress=False):
    """Open loops: each active subscription following the job's PR shows its step or result now (the event itself
    is delivered from the facts). Best effort."""
    try:
        if not any(covers(s, job, progress=progress) for s in snapshot().values()):
            return
        with locked() as st:
            for sub in st["subs"].values():
                if covers(sub, job, progress=progress) and sub.get("pr") and sub["status"] == "active":
                    pr_sub_context.board(sub, job.get("trace_id"), shown)
    except Exception as e:  # noqa: BLE001
        log(f"PR subscriptions: job {job.get('id')}: board not updated ({e!r})")


def job_linked(job):
    """Worker only: the job opened or adopted its PR (one job_pr fact). Never raises."""
    if job_pr(job):
        loop_facts.job_fact(job, "job_pr", pr=job_pr(job))


def reported(job_id):
    """A carded subscription has taken the result or can still read its finish line from the log."""
    from devjobs import pr_sub_feed  # lazily: it imports this module
    try:
        subs = [s for s in snapshot().values() if s.get("card")]
        if any(job_id in (s.get("jobs") or []) for s in subs):
            return True
        job = job_failures().load(job_id)
        return bool(job and job_result(job) and any(
            covers(s, job) and pr_sub_feed.unread_finish(s, job) for s in subs))
    except Exception:  # noqa: BLE001
        return False


def awaiting_delivery(job_id):
    """A pending subscription (its card not out yet) that follows a failed job cannot yet take responsibility."""
    try:
        job = job_failures().load(job_id)
        if not job or job_result(job) != "failed":
            return False
        return any(live(s) and not s.get("card") and job_id not in (s.get("jobs") or []) and covers(s, job)
                   for s in snapshot().values())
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

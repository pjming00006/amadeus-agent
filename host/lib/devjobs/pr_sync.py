"""Open agent/* PRs that stop merging cleanly while they wait for the owner: one card at a time, Sync on a tap.

Full scans (no timer, nothing that wakes the host or counts as activity for idle stop, lib/idle_stop.py):
  - GitHub says something changed: the repo's webhook -> the wake-bot Lambda (src/github_webhook.py: signature,
    allowlist, push to the default branch or an agent PR opened / reopened / ready_for_review / closed /
    synchronize / converted_to_draft) -> {"command": "pr_rescan", "repo": "owner/name", "trace_id"} on the chat
    queue, delayed a little -> the bridge -> request_rescan(): the repo must be a clone in ~/workspace; requests
    for a repo already waiting are coalesced, one scan runs at a time on one thread. While the host is off, the
    message waits in SQS (up to a day);
    A submitted PR review comes the same way, with its PR, id and commit under "review" (kept in STATE before the
    message is acknowledged, like an unmerged close). The scan then takes it (take_reviews, lib/devjobs/outside_review.py);
  - the chat bridge starts, e.g. after a host wake (scan_all(): repos with jobs, live subscriptions or waiting reviews):
    the safety net for missed webhooks and for repos without one (make github-webhook);
  - the owner taps Ignore on a card (the next PR's card follows).
The card goes to the dev chat when the owner set one (/devchat, lib/chat/dev_chat.py route() + deliver(): a migrated
group is followed, a gone one falls back to the owner's chat with a "↪️ Sent here" line, and so does a dev chat the
owner isn't in), else the owner's chat.
Dev jobs don't scan when they end: a sync job's push is a pull_request "synchronize" event, a merge a push to main.
The worker's 30 s fallback calls refresh_dependency_prs for queued dependencies only. It never runs a scan.

scan(repo): fetch origin, list the repo's open PRs on GitHub (same-repo agent/* heads only), order the ones that
aren't drafts by the time they became ready for review (the latest ready_for_review event, from the issue events
API, else created_at; kept in STATE per PR, dropped while it's a draft again), and check each with a local
`git merge-tree` of origin/<head> into the fresh origin/<default> (GitHub's "mergeable" is lazy, merge-tree
answers at once). Among the conflicting ones, walking from the oldest:
  - one with a dev job queued or running: stop, no card (its job syncs it; its push brings the next rescan);
  - one already handled at this main commit (Sync tapped, Ignore tapped): skip it;
  - else: that PR is the one card. Only one card per repo is live at a time.
A live card that isn't the one any more (PR clean, merged, closed, a draft, busy, main moved, an older PR comes
first) is edited to "🗑 Out of date: <why>" without buttons, then the new card (if any) goes out. A tap on a card
that isn't live gets "⚠️ Card out of date" and queues nothing. The card:

  ⚠️ PR conflicts with main
  Repo: remote-agent
  Base: main 4a1b28c

  #76 · Activity log: one read-only record…
    Conflicts: 2 files: AGENTS.md, README.md
    Validate: not run (conflicts)
    Likely cause: #75 Approvals go to the chat the owner asked from
    Overlaps: #77, #79 (same files; likely another sync after this one)

  2 more conflicting PRs wait for their turn.
  Sync merges main into the branch in a dev job, then reviews the merge.

  [Sync #76] [Ignore]

Likely cause: the newest first-parent commit on the default branch since the PR's merge-base that touches a
conflicting file. Overlaps: other open agent PRs (drafts too) whose changes touch a file this PR changes.

Taps (the wake-bot Lambda's chat callbacks: owner check, activity record; the bridge checks the user again):
  chat:sync:<card>:<N>      -> {"command": "sync_pr", "token": "<card>:<N>"} -> tap(): one sync job for the PR
                               (dev_job_sync.py run_sync_job: the sync turn against the default branch as it is
                               when the job runs, a review of only the merge resolution, done "PR #N synced" /
                               "needs attention"); sync jobs run before other queued jobs (dev_jobs.next_job)
  chat:syncignore:<card>    -> {"command": "sync_ignore", "token": "<card>"} (doesn't wake the host) -> ignore():
                               that PR is skipped at this main commit, then a rescan shows the next one
State: STATE under a file lock: "repos": {repo: {"live": card id, "done": {PR: base SHA}, "ready": {PR: time},
"reviews": {review id: {"number", "commit", optional "trace_id"}}}}, "cards": {id: {..., "status": open | queued |
busy | failed | ignored | outdated}}. Cards from before one-card-at-a-time (no "status") are out of date.
Pre-merge checks: after each scan its snapshot (SHAs, which PRs are clean, drafts, busy) goes to
lib/devjobs/pr_validate.py, which runs `make validate` on main + each clean PR on its own thread and keeps one
status message per repo in the same chat.
Loop facts: after each scan, pr_subscriptions.observe() logs each listed PR's push / ready / merge / close facts
(lib/devjobs/loop_facts.py) and updates the subscribed PRs' bindings.
Tracing: every scan writes one action event (pr_sync.scan: trigger, counts, what happened to the card, "delivered":
moved | fallback when it didn't land in the asked chat) under the
webhook's trace id (or a new one); taps, ignores and submitted reviews write theirs (pr_sync.sync, pr_sync.ignore,
pr_sync.review).
Metadata only.
"""

import fcntl
import json
import pathlib
import re
import secrets
import threading
import time

import accounts  # same directory
import named_profiles
from chat import chat_delivery, dev_chat, owner_notice
from devjobs import dev_job_gates, outside_review, pr_subscriptions, pr_validate
from devjobs.dev_job_git import vault_git_disabled
from devjobs.github_auth import GitHubRateLimited
import host_config  # same directory
from tracing import tracing
from chat.notice_format import BUTTON, Detailed, notice, sync_button
from ra_common import overrides
from ra_common.text import clip_units, one_line

STATE = pathlib.Path.home() / ".local/state/remote-agent/pr-sync.json"
CARD_ID = re.compile(r"[0-9a-f]{8}")
FULL_NAME = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}")
CARDS_KEPT = 30
REVIEWS_KEPT = 50  # submitted reviews waiting for a scan that reaches GitHub
TITLE_CHARS = 60
log = host_config.log
_tap_lock = threading.Lock()  # two taps at once queue one job
_scan_lock = threading.Lock()  # one scan at a time (bridge start, webhook rescans, ignores)
_rescans = {"pending": {}, "worker": None}  # request_rescan(): repo -> (trace id, trigger); the draining thread
_rescans_lock = threading.Lock()


def dev_jobs():
    from devjobs import dev_jobs as dj  # lazily: it's heavy, and the bridge only needs it once a scan runs
    return dj


# --- State -------------------------------------------------------------------------------------------------

def read_state():
    """Read a snapshot. Writers replace STATE atomically under locked_state()."""
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


class locked_state:
    """`with locked_state() as state:` the state, written back on exit (an exclusive lock meanwhile)."""

    def __enter__(self):
        STATE.parent.mkdir(parents=True, exist_ok=True)
        self.lockf = STATE.with_suffix(".lock").open("a")
        fcntl.flock(self.lockf, fcntl.LOCK_EX)
        self.state = read_state()
        self.state.pop("notified", None)  # from before one-card-at-a-time
        self.state.setdefault("repos", {})
        self.state.setdefault("cards", {})
        return self.state

    def __exit__(self, kind, *rest):
        try:
            if kind is None:
                host_config.write_json(STATE, self.state, indent=1)
        finally:
            fcntl.flock(self.lockf, fcntl.LOCK_UN)
            self.lockf.close()
        return False


def repo_state(state, repo):
    rs = state["repos"].setdefault(repo, {})
    for k in ("done", "ready"):
        rs.setdefault(k, {})
    rs.setdefault("live", None)
    return rs


# --- Scan --------------------------------------------------------------------------------------------------

def busy_prs(repo):
    """PR numbers and branches of `repo` that have a dev job queued or running."""
    out = set()
    for j in dev_jobs().list_jobs():
        if j.get("repo") == repo and j.get("status") in ("queued", "running"):
            cont = j.get("continues") or {}
            out |= {x for x in (j.get("pr_number"), j.get("branch"), cont.get("pr"), cont.get("branch")) if x}
    return out


def likely_cause(repo_dir, base_ref, head, files):
    """`#75 <PR title>` (or `<sha7> <subject>`) of the newest first-parent commit on base_ref since head's
    merge-base that touches one of `files`, or None."""
    dj = dev_jobs()
    try:
        mb = dj.git(repo_dir, "merge-base", base_ref, head)
        out = dj.git(repo_dir, "log", "--first-parent", "--max-count=1", "--format=%h%x1f%s%x1f%b",
                     f"{mb}..{base_ref}", "--", *files)
    except dj.JobError:
        return None
    if not out:
        return None
    sha, subject, body = (out.split("\x1f") + ["", ""])[:3]
    m = re.match(r"Merge pull request #(\d+)", subject)
    title = (body.strip().splitlines() or [""])[0] if m else subject
    return short(f"#{m[1]} {title}".strip() if m else f"{sha} {title}")


def short(text):
    return text if len(text) <= TITLE_CHARS else text[:TITLE_CHARS - 1] + "…"


def changed_files(repo_dir, base_ref, ref):
    """Files the branch changes since its merge-base with base_ref (empty set when git can't tell)."""
    dj = dev_jobs()
    try:
        return set(dj.git(repo_dir, "diff", "--name-only", f"{base_ref}...{ref}").splitlines())
    except dj.JobError:
        return set()


def agent_prs(gh):
    """The open same-repo agent/* PRs: [{"number", "title", "branch", "url", "draft", "created", "head", "state",
    "applied" (the owner override its body says was applied)}]."""
    prefix = dev_jobs().JOB_BRANCH_PREFIX
    out = []
    for pr in gh.open_prs():
        head = pr.get("head") or {}
        branch = head.get("ref") or ""
        if (head.get("repo") or {}).get("full_name") != gh.repo or not branch.startswith(prefix):
            continue
        out.append({"number": pr["number"], "title": pr.get("title") or "", "branch": branch,
                    "url": pr.get("html_url"), "draft": bool(pr.get("draft")), "created": pr.get("created_at") or "",
                    "head": head.get("sha") or "", "state": "open",
                    "applied": overrides.applied_in(pr.get("body"))})
    return out


def ready_time(gh, pr, known):
    """When `pr` became ready for review: known[str(N)] if kept, else asked once (the latest ready_for_review
    event, or created_at for a PR that never was a draft) and kept. A failed lookup uses created_at, unkept."""
    n = str(pr["number"])
    if known.get(n):
        return known[n]
    try:
        times = [t for t in gh.ready_for_review_times(pr["number"]) if t]
    except Exception as e:  # noqa: BLE001  (GitHub down: order by created_at this time)
        log(f"PR conflict check: ready time of #{n}: {e!r}")
        return pr["created"]
    known[n] = max(times) if times else pr["created"]
    return known[n]


def plan(repo_dir, gh, base_ref, busy, done, base_sha, ready):
    """What the repo's one card should be now.
    -> (prs by number, ordered ready PRs, {N: conflicting files}, target PR or None, PRs waiting after it)."""
    dj = dev_jobs()
    prs = agent_prs(gh)
    by_number = {p["number"]: p for p in prs}
    for p in prs:
        if p["draft"]:
            ready.pop(str(p["number"]), None)  # ready again later: its new ready_for_review time counts
    ordered = sorted((p for p in prs if not p["draft"]), key=lambda p: (ready_time(gh, p, ready), p["number"]))
    conflicts = {}
    for p in ordered:
        files = dj.merge_conflicts(repo_dir, base_ref, f"refs/remotes/origin/{p['branch']}")
        if files:
            conflicts[p["number"]] = files
    target, waiting = None, []
    for p in ordered:
        if p["number"] not in conflicts:
            continue
        if target:
            waiting.append(p["number"])
        elif p["number"] in busy or p["branch"] in busy:
            break  # its job syncs it; the next card waits for that
        elif done.get(str(p["number"])) != base_sha:
            target = p
    return by_number, ordered, conflicts, target, waiting


def out_of_date_reason(card, by_number, conflicts, busy, base, base_sha, target):
    """Why the live card isn't the one any more (one short phrase)."""
    n = card["prs"][0]["number"]
    p = by_number.get(n)
    if p is None:
        return f"#{n} was merged or closed"
    if p["draft"]:
        return f"#{n} is a draft now"
    if n in busy or p["branch"] in busy:
        return f"#{n} has a dev job now"
    if n not in conflicts:
        return f"#{n} merges cleanly now"
    if card.get("base_sha") != base_sha:
        return f"{base} moved to {base_sha[:7]}"
    return f"#{target['number']} comes first" if target else "nothing to sync now"


def refresh_job_prs(repo, gh, trace_id, *, required=None, recover_open_closures=False, polling=False):
    """Return successful and requested counts for this repo. Failed lookups leave gates in place."""
    state = dev_job_gates.load()
    terminal = ("merged", "closed") if polling else ("merged",)
    if required is None:
        required = dev_job_gates.tracked_prs(dev_jobs().list_jobs(), state)
    keys = {key for key in required if key[0] == repo and dev_job_gates.pr_status(state, key) not in terminal}
    statuses, closures = {}, {}
    limited = None
    observed = time.time()
    for name, number in sorted(keys):
        try:
            pr = gh.get_pr(number)
            status = dev_job_gates.github_status(pr)
            cached_closed = dev_job_gates.pr_status(state, (name, number)) == "closed"
            if status == "merged" or (status == "open" and (cached_closed or recover_open_closures)):
                # Recover closes that happened while the bridge was offline, including before a merge.
                closures[number] = gh.unmerged_closure_windows(number)
        except Exception as e:  # noqa: BLE001
            if polling and isinstance(e, GitHubRateLimited):
                limited = e
                break
            if not polling:
                log(f"job PR check for {repo} #{number}: {e!r}")
            tracing.write_action("pr_sync", "pr_sync.job_pr", "error", "github_error", trace_id, pr=number)
            continue
        if status:
            statuses[number] = status
    dev_job_gates.record_pr_states(repo, statuses, observed, trace_id, closures=closures)
    if limited:
        raise limited
    return len(statuses), len(keys)


def refresh_dependencies(ids, trace_id):
    """Check dependencies already merged or closed before this job was queued."""
    dj = dev_jobs()
    keys = {key for job in dj.list_jobs() if job["id"] in ids and (key := dev_job_gates.pr_key(job))}
    refresh_dependency_prs(keys, trace_id)


def refresh_dependency_prs(keys, trace_id, *, clients=None):
    """The worker keeps clients only for active waits. Enqueue uses a fresh identity."""
    dj = dev_jobs()
    polling = clients is not None
    repos = {name for name, _ in keys}
    if polling:
        for stale in clients.keys() - repos:
            del clients[stale]
    for repo in sorted(repos):
        try:
            repo_dir = dj.WORKSPACE / repo
            if polling and (dj.WORKSPACE.resolve() not in repo_dir.resolve().parents or vault_git_disabled(repo_dir)):
                tracing.write_action("pr_sync", "pr_sync.dependencies", "refused", "repo_disabled", trace_id)
                continue
            gh_repo = dj.github_repo(repo_dir)
            gh = clients.pop(repo, None) if polling else None
            if gh is None or gh.repo != gh_repo:
                auth = dj.GitHubAuth(gh_repo, log, polling=polling)
                if not auth.mode:
                    tracing.write_action("pr_sync", "pr_sync.job_pr", "refused", "not_setup", trace_id)
                    continue
                gh = dj.GitHub(auth, gh_repo)
            checked, total = refresh_job_prs(repo, gh, trace_id, required=keys, polling=polling)
            if polling:
                ok = checked == total
                if ok:
                    clients[repo] = gh
                tracing.write_action("pr_sync", "pr_sync.dependencies", "ok" if ok else "error",
                                     None if ok else "lookup_failed", trace_id, prs=total, checked=checked)
        except Exception as e:  # noqa: BLE001
            if polling and isinstance(e, GitHubRateLimited):
                raise
            if polling:
                tracing.write_action("pr_sync", "pr_sync.dependencies", "error", "refresh_failed", trace_id)
            else:
                log(f"dependency PR check for {repo}: {e!r}")
                tracing.write_action("pr_sync", "pr_sync.job_pr", "error", "refresh_failed", trace_id, repo=repo)


def scan(repo, notices, chat_id, gh=None, trigger="start", trace_id=None, owner=None, note=None):
    """Check `repo`'s open agent/* PRs and keep its one card right (module docstring). chat_id, note: dev_chat.route()'s
    answer; owner: the owner's chat (the fallback when the dev chat is gone). -> the PR number on a card sent now,
    else None. Never raises for a missing clone or GitHub identity (git/GitHub errors do)."""
    dj = dev_jobs()
    repo_dir = dj.WORKSPACE / repo
    if not (repo_dir / ".git").exists() or not (notices and chat_id):
        return None
    trace_id = tracing.valid_trace_id(trace_id) or tracing.new_trace_id()
    if vault_git_disabled(repo_dir):
        tracing.write_action("pr_sync", "pr_sync.scan", "refused", "vault_disabled", trace_id, trigger=trigger)
        return None
    if gh is None:
        gh_repo = dj.github_repo(repo_dir)
        auth = dj.GitHubAuth(gh_repo, log)
        if not auth.mode:
            tracing.write_action("pr_sync", "pr_sync.scan", "refused", "not_setup", trace_id, trigger=trigger)
            return None  # no GitHub identity: no PR list
        gh = dj.GitHub(auth, gh_repo)
    was_dev = str(chat_id) == str(dev_chat.get())
    with _scan_lock:
        try:
            refresh_job_prs(repo, gh, trace_id, recover_open_closures=trigger == "start")
            sent, meta, snap, listed = _scan(dj, repo, repo_dir, notices, chat_id, gh, owner, note, trace_id)
        except Exception as e:
            tracing.write_action("pr_sync", "pr_sync.scan", "error", e.__class__.__name__, trace_id, trigger=trigger)
            raise
    tracing.write_action("pr_sync", "pr_sync.scan", "ok", None, trace_id, trigger=trigger, **meta)
    # Every listed PR's facts (logged whether or not anything follows it), then subscribed PRs (never raises).
    pr_subscriptions.observe(repo, gh, trace_id, trigger, open_prs=listed)
    take_reviews(repo, repo_dir, gh, trace_id)  # after the push fact of the commit a review is on
    if was_dev:  # the card's send may have followed a migrated dev chat
        chat_id = dev_chat.get() or chat_id
    try:  # pre-merge checks of the clean PRs (own thread; lib/devjobs/pr_validate.py)
        pr_validate.request(snap, notices, chat_id, trace_id, owner, note)
    except Exception as e:  # noqa: BLE001  (never fails the scan)
        log(f"pre-merge check request for {repo}: {e!r}")
    return sent


def _scan(dj, repo, repo_dir, notices, chat_id, gh, owner=None, note=None, trace_id=None):
    dj.git(repo_dir, "fetch", "--quiet", "origin")
    base = dj.default_branch(repo_dir)
    base_ref = f"origin/{base}"
    base_sha = dj.git(repo_dir, "rev-parse", base_ref)
    busy = busy_prs(repo)
    with locked_state() as state:  # a copy to plan with: GitHub and git calls run without the lock
        rs = repo_state(state, repo)
        done, ready = dict(rs["done"]), dict(rs["ready"])
    by_number, ordered, conflicts, target, waiting = plan(repo_dir, gh, base_ref, busy, done, base_sha, ready)
    listed = list(by_number.values())
    extra = {}
    if target:
        ref = f"refs/remotes/origin/{target['branch']}"
        mine = changed_files(repo_dir, base_ref, ref)
        extra = {"files": conflicts[target["number"]],
                 "cause": likely_cause(repo_dir, base_ref, ref, conflicts[target["number"]]),
                 "overlaps": [p["number"] for p in sorted(by_number.values(), key=lambda p: p["number"])
                              if p["number"] != target["number"] and mine and mine & changed_files(
                                  repo_dir, base_ref, f"refs/remotes/origin/{p['branch']}")]}
    snap = pr_validate.snapshot(repo, repo_dir, base, base_sha, by_number, ordered, conflicts, busy)
    snap["github_repo"] = gh.repo
    meta = {"repo": repo, "open_prs": len(by_number), "ready_prs": len(ordered), "conflicting": len(conflicts),
            "card": "none", "outdated": False}
    with locked_state() as state:
        rs = repo_state(state, repo)
        rs["ready"] = {n: t for n, t in ready.items() if int(n) in by_number}
        rs["done"] = {n: b for n, b in rs["done"].items() if int(n) in by_number and b == base_sha}
        live = state["cards"].get(rs["live"] or "")
        same = bool(live and target and live["prs"][0]["number"] == target["number"]
                    and live.get("base_sha") == base_sha and live.get("status") in ("open", "queued"))
        if same:
            meta["card"] = "kept"
            return None, meta, snap, listed
        if live and live.get("status") == "open":
            why = out_of_date_reason(live, by_number, conflicts, busy, base, base_sha, target)
            mark_out_of_date(notices, live, why)
            meta["outdated"] = True
        rs["live"] = None
        if not target:
            return None, meta, snap, listed
        if rs.get("unconfirmed") == [target["number"], base_sha]:
            meta["card"] = "unconfirmed"
            return None, meta, snap, listed
        rs.pop("unconfirmed", None)
        card = secrets.token_hex(4)
        text, buttons = card_message(repo, base, base_sha, dict(target, **extra), card, len(waiting))
        sent = notices.send_dev(chat_id, text, owner, ("devchat", f"pr{target['number']}"), note,
                                buttons=buttons, trace_id=trace_id)
        ids = sent.ids
        if sent.may_have_arrived and not sent.complete:
            # A tap still needs a confirmed message ID. Suppress a duplicate for this pull request and base.
            rs["unconfirmed"] = [target["number"], base_sha]
            meta["card"] = "unconfirmed"
            return None, meta, snap, listed
        if ids == []:
            meta["card"] = "refused"
            return None, meta, snap, listed
        if sent.reason or note:
            meta["delivered"] = "moved" if sent.moved_to else "fallback"
        message = next(iter(sent.messages), None)
        landed = message.destination.chat_id if message else chat_id
        if len(sent.parts) == 1:
            text = sent.parts[0]["text"]
        elif sent.fallback:
            text = chat_delivery.with_note(text, chat_delivery.fallback_note(
                ("devchat", f"pr{target['number']}"), sent.fallback))
        state["cards"][card] = {"repo": repo, "chat_id": landed, "base": base, "base_sha": base_sha,
                                "created": int(time.time()), "status": "open", "text": text,
                                "message_id": message.message_id if message else None,
                                "prs": [{k: target[k] for k in ("number", "title", "branch")}]}
        rs["live"] = card
        for old in sorted(state["cards"], key=lambda c: state["cards"][c].get("created", 0))[:-CARDS_KEPT]:
            del state["cards"][old]
    meta["card"] = "sent"
    log(f"PR conflicts card {card} for {repo}: #{target['number']}" + (f", {len(waiting)} waiting" if waiting else ""))
    return target["number"], meta, snap, listed


def mark_out_of_date(notices, card, why):
    """Edit an open card to say why it's out of date, without buttons (state: the caller's, locked)."""
    card["status"], card["outdated"] = "outdated", why
    if card.get("message_id") and card.get("text"):
        try:
            message = notices.message_ref(owner_notice.Origin(card["chat_id"]), card["message_id"])
            original = Detailed.restore(card["text"])
            footer = f"\n🗑 Out of date: {why}."
            notices.edit_notice(message, original.with_footer(footer) if isinstance(original, Detailed)
                                else f"{original}\n{footer}")
        except Exception as e:  # noqa: BLE001  (a tap on it is still refused: the card isn't live)
            log(f"PR conflicts card: couldn't mark it out of date: {e!r}")


def card_message(repo, base, base_sha, pr, card, waiting=0):
    """(text, button rows) of the conflicts card for one PR ({"number", "title", "files", "cause", "overlaps"})."""
    from devjobs.dev_job_sync import files_line
    count = len(pr["files"])
    files = files_line([one_line(path, 256) for path in pr["files"]])
    detail = [f"Base: {base} {base_sha[:7]}", f"Conflicts: {files}"]
    if pr.get("cause"):
        detail.append(f"Likely cause: {one_line(pr['cause'])}")
    overlap = None
    if pr.get("overlaps"):
        overlap = f"Overlaps: {', '.join(f'#{n}' for n in pr['overlaps'][:5])} (same files; likely another sync after this one)"
    wait = (f"{waiting} more conflicting PRs wait for their turn." if waiting > 1 else
            "1 more conflicting PR waits for its turn." if waiting else None)
    summary = notice(f"⚠️ PR conflicts with {base}", ("Repo", repo), f"#{pr['number']} · {one_line(pr['title'], 200)}",
                     f"{count} conflicting file{'s' if count != 1 else ''} · Validate: not run (conflicts)",
                     f"Sync merges {base} into the branch in a dev job, then reviews the merge.",
                     "Ignore skips this PR at this base commit.", overlap, wait)
    text = Detailed.build(summary, clip_units("\n".join(detail), 2400))
    return text, [[(sync_button(pr["number"]), f"chat:sync:{card}:{pr['number']}"),
                   (BUTTON["ignore"], f"chat:syncignore:{card}")]]


def scan_all(notices, chat_id):
    """Bridge start: scan repos with jobs, live PR subscriptions or waiting reviews. Never raises."""
    try:
        chat, note = notices.dev_route(chat_id, chat_id) if notices else (chat_id, None)
        repos = {j.get("repo") for j in dev_jobs().list_jobs() if j.get("repo")}
        repos.update(repo for repo, rs in read_state().get("repos", {}).items() if rs.get("reviews"))
        try:
            repos.update(pr_subscriptions.startup_repos())
        except (OSError, ValueError):
            log("PR subscriptions could not be read for the startup scan")
        repos = sorted(repos)
    except Exception as e:  # noqa: BLE001
        log(f"PR conflict check: {e!r}")
        return
    for repo in repos:
        try:
            scan(repo, notices, chat, owner=chat_id, note=note)
        except Exception as e:  # noqa: BLE001  (GitHub or git down: the next event tries again)
            log(f"PR conflict check of {repo}: {e!r}")


# --- Rescans (GitHub webhook, Ignore) ----------------------------------------------------------------------

def local_repo(full_name):
    """The clone in ~/workspace whose origin is GitHub's `full_name` (owner/name), or None."""
    if not isinstance(full_name, str) or not FULL_NAME.fullmatch(full_name):
        return None
    dj = dev_jobs()
    for repo_dir in sorted(dj.WORKSPACE.glob("*/.git")):
        try:
            if dj.github_repo(repo_dir.parent).lower() == full_name.lower():
                return repo_dir.parent.name
        except Exception:  # noqa: BLE001,S112  (not a GitHub clone)
            continue
    return None


def record_webhook_close(full_name, closure, trace_id):
    """Persist the verified event before the bridge acknowledges it or coalesces the rescan."""
    repo = local_repo(full_name)
    if repo:
        dev_job_gates.record_unmerged_close(repo, closure["number"], closure["at"], trace_id)


def record_webhook_review(full_name, review, trace_id=None):
    """Keep the verified event before the bridge acknowledges it or coalesces the rescan."""
    if repo := local_repo(full_name):
        entry = {"number": review["number"], "commit": review["commit"]}
        if valid_id := tracing.valid_trace_id(trace_id):
            entry["trace_id"] = valid_id
        with locked_state() as state:
            waiting = repo_state(state, repo).setdefault("reviews", {})
            waiting[str(review["id"])] = entry
            dropped = [waiting.pop(old) for old in sorted(waiting, key=int)[:-REVIEWS_KEPT]]
        for old in dropped:
            tracing.write_action("pr_sync", "pr_sync.review", "refused", "queue_full",
                                 old.get("trace_id") or tracing.new_trace_id(), pr=old["number"])


def take_reviews(repo, repo_dir, gh, trace_id):
    """Hand each waiting review to outside_review.take(), oldest first. One that couldn't be checked (GitHub, git or
    root unavailable) waits for the next scan. Never raises."""
    with _scan_lock:
        try:
            with locked_state() as state:
                waiting = dict(repo_state(state, repo).get("reviews") or {})
            for rid in sorted(waiting, key=int):
                review = waiting[rid]
                pr = review["number"]
                review_trace = tracing.valid_trace_id(review.get("trace_id")) or trace_id
                try:
                    outcome, reason, meta = outside_review.take(repo, repo_dir, gh, pr, int(rid), review["commit"],
                                                                review_trace)
                except Exception as e:  # noqa: BLE001
                    log(f"PR review on {repo} #{pr}: {e!r}")
                    tracing.write_action("pr_sync", "pr_sync.review", "error", type(e).__name__, review_trace, pr=pr)
                    continue
                tracing.write_action("pr_sync", "pr_sync.review", outcome, reason, review_trace, pr=pr, **meta)
                with locked_state() as state:
                    repo_state(state, repo).get("reviews", {}).pop(rid, None)
        except Exception as e:  # noqa: BLE001  (never fails the scan)
            log(f"PR reviews of {repo}: {e!r}")


def request_rescan(full_name, notices, chat_id, trace_id=None):
    """The webhook's {"command": "pr_rescan"}: scan that repo on the rescan thread, coalescing requests that
    arrive while it waits. -> True when queued (or already waiting)."""
    repo = local_repo(full_name)
    trace_id = tracing.valid_trace_id(trace_id) or tracing.new_trace_id()
    if not repo:
        tracing.write_action("pr_sync", "pr_sync.rescan", "refused", "unknown_repo", trace_id)
        log("PR rescan for a repo that isn't cloned here: ignored")
        return False
    return queue_rescan(repo, notices, chat_id, trace_id, "webhook")


def queue_rescan(repo, notices, chat_id, trace_id=None, trigger="webhook"):
    with _rescans_lock:
        coalesced = repo in _rescans["pending"]
        if not coalesced:
            _rescans["pending"][repo] = (trace_id, trigger)
        if coalesced:
            tracing.write_action("pr_sync", "pr_sync.rescan", "ok", "coalesced", trace_id, repo=repo, trigger=trigger)
        worker = _rescans["worker"]
        if worker is None or not worker.is_alive():
            worker = threading.Thread(target=_drain, args=(notices, chat_id), name="pr-rescan", daemon=True)
            _rescans["worker"] = worker
            worker.start()
    return True


def _drain(notices, chat_id):
    while True:
        with _rescans_lock:
            if not _rescans["pending"]:
                _rescans["worker"] = None
                return
            repo = next(iter(_rescans["pending"]))
            trace_id, trigger = _rescans["pending"].pop(repo)
        try:
            chat, note = notices.dev_route(chat_id, chat_id) if notices else (chat_id, None)
            scan(repo, notices, chat, trigger=trigger, trace_id=trace_id, owner=chat_id, note=note)
        except Exception as e:  # noqa: BLE001  (GitHub or git down: the next event tries again)
            log(f"PR conflict rescan of {repo}: {e!r}")


def wait_for_rescans(timeout=30):
    """Tests: block until the rescan thread is done."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with _rescans_lock:
            worker = _rescans["worker"]
        if worker is None:
            return True
        worker.join(0.05)
    return False


# --- Taps --------------------------------------------------------------------------------------------------

def stale_reason(state, card_id, card):
    """Why a tap on `card` can't count (it isn't its repo's live, open card), or None."""
    if "status" not in card:
        return "it's from before one card at a time"
    if (state["repos"].get(card["repo"]) or {}).get("live") != card_id or card["status"] != "open":
        return {"queued": "a sync job was already queued from it", "ignored": "it was ignored",
                "failed": "its sync job wasn't queued", "busy": "its PR already has a dev job"}.get(card["status"]) or card.get("outdated") or \
            "a newer card replaced it"
    return None


def out_of_date(why):
    return notice("⚠️ Card out of date", ("Reason", why), "Nothing was queued. A new card comes if a PR still "
                  "conflicts.")


def matches_card(card, body):
    """The wake bot checks the unique fold and button. Match the delivered text and destination here."""
    label = BUTTON["ignore"] if body.get("command") == "sync_ignore" else sync_button(card["prs"][0]["number"])
    return (body.get("card_label") == label and card.get("message_id") and card.get("text")
            and str(body.get("message_id")) == str(card["message_id"])
            and str(body.get("chat_id")) == str(card["chat_id"]) and body.get("card_text") == card["text"]
            and (not body.get("card_folded") or isinstance(Detailed.restore(card["text"]), Detailed)))


def tap(body):
    """The owner tapped Sync #N on a conflicts card. Return the notice for the owner."""
    token, chat_id = body.get("token"), body.get("chat_id")
    card_id, _, which = str(token or "").partition(":")
    trace_id = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()
    if not CARD_ID.fullmatch(card_id) or not (which == "all" or which.isdigit()):
        tracing.write_action("pr_sync", "pr_sync.sync", "refused", "bad_token", trace_id)
        return notice("❓ Card not found", "Nothing was queued.")
    with _tap_lock:
        with locked_state() as state:
            card = state["cards"].get(card_id)
            why = card and (stale_reason(state, card_id, card) or ("Sync All is gone" if which == "all" else None))
        if not card:
            tracing.write_action("pr_sync", "pr_sync.sync", "refused", "not_found", trace_id)
            return notice("❓ Card not found", "It's too old. Nothing was queued.")
        if why:
            tracing.write_action("pr_sync", "pr_sync.sync", "refused", "out_of_date", trace_id, repo=card["repo"])
            return out_of_date(why)
        p = card["prs"][0]
        if str(p["number"]) != which:
            tracing.write_action("pr_sync", "pr_sync.sync", "refused", "not_on_card", trace_id, repo=card["repo"])
            return notice("❓ PR not on this card", ("PR", f"#{which}"), "Nothing was queued.")
        if not matches_card(card, body):
            tracing.write_action("pr_sync", "pr_sync.sync", "refused", "wrong_card", trace_id, repo=card["repo"])
            return out_of_date("The card changed")
        busy = busy_prs(card["repo"])
        if p["number"] in busy or p["branch"] in busy:
            set_status(card_id, "busy")
            tracing.write_action("pr_sync", "pr_sync.sync", "refused", "busy", trace_id, repo=card["repo"])
            return notice("⚠️ Nothing queued", ("Repo", card["repo"]), f"#{p['number']} · already has a job queued "
                          "or running")
        try:
            job = queue_sync(card, p, chat_id or card.get("chat_id"), trace_id)
        except ValueError as e:
            set_status(card_id, "failed")
            tracing.write_action("pr_sync", "pr_sync.sync", "refused", "not_logged_in", trace_id, repo=card["repo"])
            return notice("⚠️ Nothing queued", ("Repo", card["repo"]), f"#{p['number']} · not queued: {e}")
        set_status(card_id, "queued", done=True)
    tracing.write_action("pr_sync", "pr_sync.sync", "ok", None, trace_id, repo=card["repo"], job_id=job["id"])
    return notice("🛠 Sync job queued", ("Repo", card["repo"]), f"#{p['number']} · job {job['id']}",
                  "Sync jobs run next, ahead of other queued jobs; /jobs lists them.")


def set_status(card_id, status, done=False):
    """Card `card_id` -> status; done=True: its PR is handled at the card's main commit (scan skips it)."""
    with locked_state() as state:
        card = state["cards"].get(card_id)
        if not card:
            return None
        card["status"] = status
        if done:
            repo_state(state, card["repo"])["done"][str(card["prs"][0]["number"])] = card["base_sha"]
        return card


def ignore(body, notices=None, chat_id=None):
    """The owner tapped Ignore on card `token` (the Lambda already marked the message): skip its PR at this main
    commit and rescan, so the next conflicting PR gets its card. -> the repo rescanned, or None."""
    card_id = str(body.get("token") or "")
    trace_id = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()
    with _tap_lock:
        with locked_state() as state:
            card = state["cards"].get(card_id) if CARD_ID.fullmatch(card_id) else None
            why = card and stale_reason(state, card_id, card)
        if not card or why:
            tracing.write_action("pr_sync", "pr_sync.ignore", "refused", "out_of_date" if card else "not_found",
                                 trace_id)
            return None
        if not matches_card(card, body):
            tracing.write_action("pr_sync", "pr_sync.ignore", "refused", "wrong_card", trace_id, repo=card["repo"])
            return None
        set_status(card_id, "ignored", done=True)
    tracing.write_action("pr_sync", "pr_sync.ignore", "ok", None, trace_id, repo=card["repo"])
    if notices and (chat_id or card.get("chat_id")):
        queue_rescan(card["repo"], notices, chat_id or card.get("chat_id"), trace_id, "ignore")
    return card["repo"]


def card_origins(card_id, pr=None):
    """The chat conversations behind card `card_id`'s PRs (or PR #pr only): each PR's earlier dev job's origin
    (job["origin"], its chat), for the owner's Sync / Ignore tap (lib/chat/chat_decisions.py).
    -> [{"conv", "chat", "account", "prs": [N, ...]}], one per conversation."""
    if not CARD_ID.fullmatch(str(card_id or "")):
        return []
    with locked_state() as state:
        card = state["cards"].get(card_id)
    if not card:
        return []
    dj = dev_jobs()
    jobs, out = dj.list_jobs(), {}
    for p in card["prs"]:
        if pr is not None and p["number"] != pr:
            continue
        job = dj.find_earlier_job(jobs, card["repo"], {"pr": p["number"], "branch": p["branch"]}) or {}
        o = job.get("origin") if isinstance(job.get("origin"), dict) else {}
        chat = str(job.get("chat_id") or "")
        if not o.get("conv_id") and not chat:
            continue
        entry = out.setdefault(o.get("conv_id") or chat, {k: v for k, v in (
            ("conv", o.get("conv_id")), ("chat", chat), ("account", o.get("account"))) if v})
        entry.setdefault("prs", []).append(p["number"])
    return list(out.values())


def queue_sync(card, pr, chat_id, trace_id=None):
    """Queue one sync job for PR `pr` of the card: the earlier job's task and selected profile when there is one
    (else the host's default agent on the default account). ValueError when that account isn't logged in or root didn't sign
    the job (dev_jobs.queue_job). trace_id: the tap's, the job's origin_trace_id."""
    dj = dev_jobs()
    cont = {"pr": pr["number"], "branch": pr["branch"]}
    earlier = dj.find_earlier_job(dj.list_jobs(), card["repo"], cont) or {}
    profile_id = earlier.get("run_profile_id") or (earlier.get("route_id") if earlier.get("sync") else None)
    if profile_id:
        target = named_profiles.resolve_pin(profile_id)
        agent, account = target.agent, target.binding(accounts.default())
    else:
        agent = earlier.get("agent") or host_config.default_agent()
        account = dj.job_account(earlier) if earlier else accounts.default()
    accounts.require_logged_in(agent, account)
    task = earlier.get("task") or f"PR #{pr['number']}: {pr['title']}"
    # Its lease (lib/devjobs/dev_job_leases.py): the PR's changed files, glob characters escaped (none known:
    # the whole repo).
    from devjobs.dev_job_leases import literal
    files = changed_files(dj.WORKSPACE / card["repo"], f"origin/{card['base']}", f"refs/remotes/origin/{pr['branch']}")
    job = dj.new_job(card["repo"], task, f"Sync #{pr['number']} with {card['base']}", agent, account, chat_id,
                     continues=cont, sync=True, scope=sorted(literal(f) for f in files) or None,
                     route_id=profile_id, route_mode="none" if profile_id else None,
                     keep_hold=earlier.get("keep_hold"))
    dj.queue_job(job, trace_id=trace_id)
    log(f"sync job {job['id']} queued for {card['repo']} #{pr['number']}")
    return job

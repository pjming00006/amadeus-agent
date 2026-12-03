"""Open agent/* PRs that stop merging cleanly while they wait for the owner: one Telegram card, Sync on a tap.

When (only on events while the host is up anyway; no timer, nothing that wakes the host, nothing that counts
as activity for idle stop, lib/idle_stop.py):
  - a dev job ends, any outcome (dev_jobs.run_job -> scan(job's repo));
  - the chat bridge starts, e.g. after a host wake (telegram_bridge.main -> scan_all(): every repo a job ran on).
The card goes to the dev chat when the owner set one (/devchat, lib/dev_chat.py), else the job's or owner's chat.

scan(repo): fetch origin, list the repo's open PRs on GitHub (same-repo agent/* heads only), and check each
with a local `git merge-tree` of origin/<head> into the fresh origin/<default> (GitHub's own "mergeable" is
computed lazily and is often still null right after a push; merge-tree answers at once). Skipped: PRs with a
dev job queued or running on them. A PR is "new" unless the card already went out for that PR and that same
base commit (STATE "notified": repo -> PR -> base SHA; a PR that merges cleanly again is forgotten, so a later
conflict is new). New ones go out on ONE card:

  ⚠️ PRs conflict with main
  Repo: remote-agent
  Base: main 4a1b28c

  #76 · Activity log: one read-only record…
    Conflicts: 6 files: AGENTS.md, README.md, …
    Likely cause: #75 Approvals go to the chat the owner asked from

with a "Sync #N" button per PR, "Sync All" when there are 2 or more, and "Ignore". The likely cause is the
newest first-parent commit on the default branch since the PR's merge-base that touches a conflicting file.

Taps (the wake-bot Lambda's chat callbacks: owner check, activity record; the bridge checks the user again):
  chat:sync:<card>:<N|all>  -> {"command": "sync_pr", "token": "<card>:<N|all>"} -> tap(): one sync job per PR
                               (dev_job_sync.py run_sync_job: the sync turn, a review of only the merge
                               resolution, done "PR #N synced" / "needs attention"); sync jobs run before
                               other queued jobs, so they wait only for the running one (dev_jobs.next_job;
                               still one job at a time); a PR that already has a job queued or running is skipped
  chat:syncignore:<card>    the Lambda only: the card says Ignored; the same PR and base aren't sent again
State: STATE (cards and what was sent), under a file lock: the worker and the bridge both scan.
"""

import fcntl
import json
import pathlib
import re
import secrets
import threading
import time

import accounts  # same directory
import dev_chat  # same directory
import host_config  # same directory
from telegram_format import BUTTON, notice, sync_button  # same directory

STATE = pathlib.Path.home() / ".local/state/remote-agent/pr-sync.json"
CARD_ID = re.compile(r"[0-9a-f]{8}")
CARDS_KEPT = 30
TITLE_CHARS = 60
log = host_config.log
_tap_lock = threading.Lock()  # two taps at once queue one job per PR


def dev_jobs():
    import dev_jobs as dj  # same directory; lazily: dev_jobs calls this module after every job
    return dj


# --- State -------------------------------------------------------------------------------------------------

class locked_state:
    """`with locked_state() as state:` the state, written back on exit (an exclusive lock meanwhile)."""

    def __enter__(self):
        STATE.parent.mkdir(parents=True, exist_ok=True)
        self.lockf = STATE.with_suffix(".lock").open("a")
        fcntl.flock(self.lockf, fcntl.LOCK_EX)
        try:
            self.state = json.loads(STATE.read_text())
        except (OSError, ValueError):
            self.state = {}
        self.state.setdefault("notified", {})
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
    text = f"#{m[1]} {title}".strip() if m else f"{sha} {title}"
    return text if len(text) <= TITLE_CHARS else text[:TITLE_CHARS - 1] + "…"


def conflicting_prs(repo_dir, gh, base_ref, skip=()):
    """[{"number", "title", "branch", "url", "files", "cause"}] of the open same-repo agent/* PRs that conflict
    with base_ref (origin fetched by the caller)."""
    dj = dev_jobs()
    found = []
    for pr in gh.open_prs():
        head = pr.get("head") or {}
        branch = head.get("ref") or ""
        if (head.get("repo") or {}).get("full_name") != gh.repo or not branch.startswith(dj.JOB_BRANCH_PREFIX):
            continue
        if pr.get("number") in skip or branch in skip:
            continue
        ref = f"refs/remotes/origin/{branch}"
        files = dj.merge_conflicts(repo_dir, base_ref, ref)
        if files:
            found.append({"number": pr["number"], "title": pr.get("title") or "", "branch": branch,
                          "url": pr.get("html_url"), "files": files,
                          "cause": likely_cause(repo_dir, base_ref, ref, files)})
        elif files == []:
            found.append({"number": pr["number"], "clean": True})
    return found


def scan(repo, tg, chat_id, gh=None):
    """Check `repo`'s open agent/* PRs and send ONE card for the newly conflicting ones (module docstring).
    -> the PR numbers on the card ([] when none). Never raises for a missing clone or GitHub identity."""
    dj = dev_jobs()
    repo_dir = dj.WORKSPACE / repo
    if not (repo_dir / ".git").exists() or not (tg and chat_id):
        return []
    if gh is None:
        gh_repo = dj.github_repo(repo_dir)
        auth = dj.GitHubAuth(gh_repo, log)
        if not auth.mode:
            return []  # no GitHub identity: no PR list
        gh = dj.GitHub(auth, gh_repo)
    dj.git(repo_dir, "fetch", "--quiet", "origin")
    base = dj.default_branch(repo_dir)
    base_ref = f"origin/{base}"
    base_sha = dj.git(repo_dir, "rev-parse", base_ref)
    prs = conflicting_prs(repo_dir, gh, base_ref, busy_prs(repo))
    with locked_state() as state:
        seen = state["notified"].setdefault(repo, {})
        open_now = {str(p["number"]) for p in prs}
        for number in [n for n in seen if n not in open_now or any(
                p.get("clean") and str(p["number"]) == n for p in prs)]:
            del seen[number]  # merged, closed or clean again: a later conflict is new
        new = [p for p in prs if not p.get("clean") and seen.get(str(p["number"])) != base_sha]
        if not new:
            return []
        card = secrets.token_hex(4)
        text, buttons = card_message(repo, base, base_sha, new, card)
        ids = tg.send(chat_id, text, buttons=buttons)
        if ids == []:  # Telegram refused it: try again on the next event
            return []
        for p in new:
            seen[str(p["number"])] = base_sha
        state["cards"][card] = {"repo": repo, "chat_id": chat_id, "base": base, "base_sha": base_sha,
                                "created": int(time.time()),
                                "prs": [{k: p[k] for k in ("number", "title", "branch")} for p in new]}
        for old in sorted(state["cards"], key=lambda c: state["cards"][c].get("created", 0))[:-CARDS_KEPT]:
            del state["cards"][old]
    log(f"PR conflicts card {card} for {repo}: " + ", ".join(f"#{p['number']}" for p in new))
    return [p["number"] for p in new]


def card_message(repo, base, base_sha, prs, card):
    """(text, button rows) of the conflicts card."""
    from dev_job_sync import files_line  # same directory
    title = f"⚠️ PR{'s' if len(prs) > 1 else ''} conflict with {base}"
    blocks = []
    for p in prs:
        name = p["title"] if len(p["title"]) <= TITLE_CHARS else p["title"][:TITLE_CHARS - 1] + "…"
        lines = [f"#{p['number']} · {name}", f"  Conflicts: {files_line(p['files'])}"]
        if p.get("cause"):
            lines.append(f"  Likely cause: {p['cause']}")
        blocks.append("\n".join(lines))
    text = notice(title, ("Repo", repo), ("Base", f"{base} {base_sha[:7]}")) + "\n\n" + "\n\n".join(blocks) + \
        f"\n\nSync merges {base} into the branch in a dev job, then reviews the merge."
    rows = [[(sync_button(p["number"]), f"chat:sync:{card}:{p['number']}") for p in prs[i:i + 3]]
            for i in range(0, len(prs), 3)]
    last = ([(BUTTON["sync_all"], f"chat:sync:{card}:all")] if len(prs) > 1 else []) + \
        [(BUTTON["ignore"], f"chat:syncignore:{card}")]
    return text, rows + [last]


def scan_all(tg, chat_id):
    """Bridge start: scan every repo a dev job ran on (cards to the dev chat when one is set). Never raises."""
    try:
        chat_id = dev_chat.target(tg, chat_id, chat_id)
        repos = sorted({j.get("repo") for j in dev_jobs().list_jobs() if j.get("repo")})
    except Exception as e:  # noqa: BLE001
        log(f"PR conflict check: {e!r}")
        return
    for repo in repos:
        try:
            scan(repo, tg, chat_id)
        except Exception as e:  # noqa: BLE001  (GitHub or git down: the next event tries again)
            log(f"PR conflict check of {repo}: {e!r}")


# --- Sync taps ---------------------------------------------------------------------------------------------

def tap(token, chat_id=None):
    """The owner tapped Sync #N or Sync All on card `token` ("<card>:<N|all>"). -> the notice for the owner."""
    card_id, _, which = str(token or "").partition(":")
    if not CARD_ID.fullmatch(card_id) or not (which == "all" or which.isdigit()):
        return notice("❓ Card not found", "Nothing was queued.")
    with locked_state() as state:
        card = state["cards"].get(card_id)
    if not card:
        return notice("❓ Card not found", "It's too old. Nothing was queued.")
    prs = [p for p in card["prs"] if which == "all" or str(p["number"]) == which]
    if not prs:
        return notice("❓ PR not on this card", ("PR", f"#{which}"), "Nothing was queued.")
    lines, queued = [], 0
    with _tap_lock:
        busy = busy_prs(card["repo"])
        for p in prs:
            if p["number"] in busy or p["branch"] in busy:
                lines.append(f"#{p['number']} · already has a job queued or running")
                continue
            try:
                job = queue_sync(card, p, chat_id or card.get("chat_id"))
            except ValueError as e:
                lines.append(f"#{p['number']} · not queued: {e}")
                continue
            lines.append(f"#{p['number']} · job {job['id']}")
            queued += 1
    head = f"🛠 Sync job{'s' if queued > 1 else ''} queued" if queued else "⚠️ Nothing queued"
    return notice(head, ("Repo", card["repo"]), *lines,
                  "Sync jobs run next, ahead of other queued jobs; /jobs lists them." if queued else None)


def card_origins(card_id, pr=None):
    """The chat conversations behind card `card_id`'s PRs (or PR #pr only): each PR's earlier dev job's origin
    (job["origin"], its chat), for the owner's Sync / Ignore tap (lib/chat_decisions.py).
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


def queue_sync(card, pr, chat_id):
    """Queue one sync job for PR `pr` of the card: the earlier job's task, agent and account when there is one
    (else the host's default agent, personal). ValueError when that account isn't logged in."""
    dj = dev_jobs()
    cont = {"pr": pr["number"], "branch": pr["branch"]}
    earlier = dj.find_earlier_job(dj.list_jobs(), card["repo"], cont) or {}
    agent = earlier.get("agent") or host_config.default_agent()
    account = dj.job_account(earlier) if earlier else accounts.DEFAULT
    accounts.require_logged_in(agent, account)
    task = earlier.get("task") or f"PR #{pr['number']}: {pr['title']}"
    job = dj.new_job(card["repo"], task, f"Sync #{pr['number']} with {card['base']}", agent, account, chat_id,
                     continues=cont, sync=True)
    dj.save_job(job)
    log(f"sync job {job['id']} queued for {card['repo']} #{pr['number']}")
    return job

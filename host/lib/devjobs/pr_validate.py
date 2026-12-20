"""Pre-merge validation: the repo's check (`make validate`) on "latest default branch + PR" for every open agent PR.

What the owner sees: ONE silent status message per repo in the dev chat (lib/chat/dev_chat.py target, the same
chat as pr_sync.py's cards), edited in place whenever a line changes:

  🛠 Pre-merge checks
  Repo: remote-agent
  Base: main 4a1b28c

  #76 ✅ validate passed on main 4a1b28c
  #77 ❌ failed: test_pr_sync.ScanTest.test_one_card
  #78 ⏳ running
  #79 ⚠️ conflicts (see Sync card)

A PR whose result turns to failed also gets one normal (notifying) message. Nothing else: no GitHub check or
status (no GitHub write credential), no auto-merge, no auto-sync; the owner still merges on GitHub and taps Sync.

When: after every pr_sync.scan() (GitHub webhook rescans, bridge start, Ignore), which hands request() a snapshot:
the fetched origin/<default> SHA and each open same-repo agent/* PR's head SHA, draft flag, conflicts and dev job.
No timer, nothing that wakes the host, never the idle marker (lib/idle_stop.py). A sync job's push is a
"synchronize" webhook, so the synced PR is validated by the next rescan like any other.

What runs: per clean, ready (not draft), not busy PR, in ready-for-review order, one at a time on one worker thread
("pr-validate"; requests for a repo coalesce to its latest snapshot):
  - cache: results[PR] keeps the (head SHA, base SHA) it ran on; the same pair never runs twice. A new commit on
    main or on the PR changes the key, so it runs again;
  - checkout: `git merge-tree --write-tree base head` (the same merge GitHub would make), then a detached
    `--no-checkout` worktree at base under WORKTREES/pr-validate/ and `git read-tree -u --reset <tree>`: the
    merged files in ~0.1 s, no merge state, no commit, no identity needed. The clone's .venv is linked in
    (dev_jobs.share_venv), TF_PLUGIN_CACHE_DIR points at one shared cache (host_config.tf_plugin_cache; without it every run
    downloaded ~2.1 GB of Terraform providers). The worktree is removed after every run, and leftovers at the next run;
  - the check: dev_job_sync.repo_check (`make validate` when the base's Makefile has that target; a repo without
    one gets no status message), at nice 10, killed after TIMEOUT (15 min);
  - memory: while a dev job runs (a jobs/active/<id> marker, dev_jobs.active_ids()) and MemAvailable is under MIN_AVAILABLE_KB (1.5 GB) it
    waits (WAIT_POLL, at most WAIT_MAX) and the line says so. Measured 2026-12-04 on the 4 GB host for this repo:
    ~3 min, MemAvailable down ~520 MB at peak (the largest process ~540 MB: terraform validate), worktree 13 MB;
  - a newer snapshot that no longer wants the running pair (base or head moved) stops it at once.
Output: the end of each run's output in LOGS/<repo>-<N>.log (local only, for the agent to read on request).

State (STATE, written only by the worker thread): {"repos": {repo: {"status": {"chat_id", "message_id", "text"},
"results": {N: {"key": "<head>:<base>", "result": passed | failed | timeout, "summary", "at"}}}}}.
Tracing: one pr_validate.run action event per run (repo, PR, short SHAs, result, duration; never output or test
names), pr_validate.wait when memory holds a run, pr_validate.status per message sent / edited, and
pr_validate.notify for a newly failing PR; under the scan's trace id. No activity record: nothing here changes
anything the owner owns.
"""

import json
import os
import pathlib
import secrets
import shutil
import subprocess
import signal
import threading
import time

from chat import chat_delivery, owner_notice
from devjobs import ci_results
import host_config  # same directory
from tracing import tracing
from chat.notice_format import Detailed, notice
from ra_common.text import one_line

STATE = pathlib.Path.home() / ".local/state/remote-agent/pr-validate.json"
LOGS = pathlib.Path.home() / ".local/state/remote-agent/pr-validate"
TIMEOUT = 15 * 60  # s for one run of the check
MIN_AVAILABLE_KB = 1536 * 1024  # wait below this MemAvailable while a dev job runs (validate peaks ~520 MB)
WAIT_POLL = 60  # s between memory checks while waiting
WAIT_MAX = 3 * 3600  # s; then the PR is left "not run" until the next scan
NICE = 10
LOG_CHARS = 20000  # of a run's output kept in LOGS
SUMMARY_CHARS = 60
log = host_config.log
_lock = threading.Lock()
_pending = {}  # repo -> (snapshot, notices, chat_id, trace_id); the latest one wins
_worker = {"thread": None}


def dev_jobs():
    from devjobs import dev_jobs as dj  # lazily, like pr_sync
    return dj


# --- State -------------------------------------------------------------------------------------------------

def load_state():
    try:
        state = json.loads(STATE.read_text())
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    state.setdefault("repos", {})
    return state


def save_state(state):
    host_config.write_json(STATE, state, indent=1)


def repo_state(state, repo):
    rs = state["repos"].setdefault(repo, {})
    rs.setdefault("results", {})
    rs.setdefault("status", {})
    return rs


def cache_key(head, base_sha):
    """The pair a result belongs to: the PR's head commit and the default branch's commit."""
    return f"{head}:{base_sha}"


# --- Snapshot (built by pr_sync._scan) -----------------------------------------------------------------------

def snapshot(repo, repo_dir, base, base_sha, by_number, ordered, conflicts, busy):
    """What request() needs from a scan: [{"number", "title", "head", "kind"}] in run order (ready PRs by
    ready-for-review time, then drafts); kind: check | conflicts | busy | draft."""
    dj = dev_jobs()
    prs, seen = [], set()
    drafts = sorted((p for p in by_number.values() if p["draft"]), key=lambda p: p["number"])
    for p in list(ordered) + drafts:
        if p["number"] in seen:
            continue
        seen.add(p["number"])
        head = dj.git(repo_dir, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{p['branch']}",
                      check=False)
        kind = ("draft" if p["draft"] else "conflicts" if p["number"] in conflicts
                else "busy" if p["number"] in busy or p["branch"] in busy else "check")
        prs.append({"number": p["number"], "title": p.get("title") or "", "head": head,
                    "kind": kind, "branch": p["branch"]})
    return {"repo": repo, "repo_dir": str(repo_dir), "base": base, "base_sha": base_sha, "prs": prs}


def has_check(repo_dir, base_sha):
    """The default branch has a `validate` target in its Makefile (dev_job_sync.repo_check's rule)."""
    from devjobs.dev_job_sync import VALIDATE_TARGET
    dj = dev_jobs()
    for name in ("GNUmakefile", "makefile", "Makefile"):
        text = dj.git(repo_dir, "show", f"{base_sha}:{name}", check=False)
        if text:
            return bool(VALIDATE_TARGET.search(text))
    return False


# --- Queue + worker ------------------------------------------------------------------------------------------

def request(snap, notices, chat_id, trace_id=None, owner=None, fallback=None):
    """pr_sync.scan's hand-off: validate this snapshot on the worker thread (a repo's older waiting snapshot is
    replaced). owner: the owner's chat, the fallback for a dev chat that's gone (lib/chat/dev_chat.py deliver()).
    -> True when queued; False for a repo without a check or no chat."""
    if not (notices and chat_id and snap and snap.get("base_sha")):
        return False
    if not has_check(snap["repo_dir"], snap["base_sha"]):
        return False
    with _lock:
        _pending[snap["repo"]] = (snap, notices, chat_id, trace_id, owner, fallback)
        t = _worker["thread"]
        if t is None or not t.is_alive():
            t = threading.Thread(target=_drain, name="pr-validate", daemon=True)
            _worker["thread"] = t
            t.start()
    return True


def _drain():
    while True:
        with _lock:
            if not _pending:
                _worker["thread"] = None
                return
            repo = next(iter(_pending))
            snap, notices, chat_id, trace_id, owner, fallback = _pending.pop(repo)
        try:
            process(snap, notices, chat_id, trace_id, owner, fallback)
        except Exception as e:  # noqa: BLE001  (git or Telegram down: the next scan tries again)
            log(f"pre-merge check of {repo}: {e!r}")


def wait_idle(timeout=30):
    """Tests: block until the worker thread is done."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with _lock:
            t = _worker["thread"]
        if t is None:
            return True
        t.join(0.05)
    return False


def newer(snap):
    """The snapshot waiting for the same repo, if one came in meanwhile."""
    with _lock:
        hit = _pending.get(snap["repo"])
    return hit[0] if hit else None


def wanted(snap, number, key):
    """Does `snap` still want PR `number` checked at `key`?"""
    return any(p["number"] == number and p["kind"] == "check" and cache_key(p["head"], snap["base_sha"]) == key
               for p in snap["prs"])


def process(snap, notices, chat_id, trace_id=None, owner=None, fallback=None):
    """Show the repo's status, then run every PR that has no result for its (head, base) yet, one at a time,
    updating the status after each. Stops early when a newer snapshot for the repo is waiting. A send that landed
    elsewhere (a migrated or gone dev chat) moves the rest of the run there."""
    repo, trace_id = snap["repo"], tracing.valid_trace_id(trace_id) or tracing.new_trace_id()
    state = load_state()
    rs = repo_state(state, repo)
    open_prs = {str(p["number"]) for p in snap["prs"]}
    rs["results"] = {n: r for n, r in rs["results"].items() if n in open_prs}
    todo = [p for p in snap["prs"] if p["kind"] == "check" and p["head"]
            and (rs["results"].get(str(p["number"])) or {}).get("key") != cache_key(p["head"], snap["base_sha"])]
    running = {}
    where = {"chat": chat_id, "fallback": fallback}  # show() and notify_failed() move it when a send landed elsewhere

    def status():
        show(notices, where, snap, state, running, trace_id, owner)
    status()
    for p in todo:
        if newer(snap):
            break
        key = cache_key(p["head"], snap["base_sha"])
        running[p["number"]] = "running"
        if not memory_ok():
            running[p["number"]] = "memory"
            status()
            tracing.write_action("pr_validate", "pr_validate.wait", "ok", "low_memory", trace_id, repo=repo,
                                 pr=p["number"])
            if not wait_for_memory(snap):
                for q in todo[todo.index(p):]:
                    running[q["number"]] = "skipped"
                status()
                break
            running[p["number"]] = "running"
        status()
        result, summary = validate(snap, p, trace_id)
        running.pop(p["number"])
        if result == "error":
            running[p["number"]] = f"error:{summary}"
        if result in ("passed", "failed", "timeout"):
            before = (rs["results"].get(str(p["number"])) or {}).get("result")
            rs["results"][str(p["number"])] = {"key": key, "result": result, "summary": summary,
                                               "at": int(time.time())}
            save_state(state)
            if result != "passed" and before not in ("failed", "timeout"):
                notify_failed(notices, where, snap, p, summary, trace_id, owner)
        status()
    save_state(state)


def mem_available_kb():
    try:
        for line in pathlib.Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def memory_ok():
    """False while a dev job runs and MemAvailable is under MIN_AVAILABLE_KB."""
    if not dev_jobs().active_ids():
        return True
    kb = mem_available_kb()
    return kb is None or kb >= MIN_AVAILABLE_KB


def wait_for_memory(snap):
    """Poll until memory_ok() (True), or a newer snapshot came / WAIT_MAX passed (False)."""
    deadline = time.monotonic() + WAIT_MAX
    while time.monotonic() < deadline:
        time.sleep(WAIT_POLL)
        if newer(snap):
            return False
        if memory_ok():
            return True
    return False


# --- One run -------------------------------------------------------------------------------------------------

def cleanup_worktrees(repo_dir):
    """Remove every pre-merge check worktree (a run's own, or one a bridge restart left behind)."""
    root = dev_jobs().WORKTREES / "pr-validate"
    if root.exists():
        for d in root.iterdir():
            subprocess.run(["git", "worktree", "remove", "--force", str(d)], cwd=repo_dir, capture_output=True,
                           timeout=120)
            shutil.rmtree(d, ignore_errors=True)
    subprocess.run(["git", "worktree", "prune"], cwd=repo_dir, capture_output=True, timeout=120)


def checkout_merge(repo_dir, base_sha, head):
    """A temporary worktree holding the merge of `head` into base_sha. -> its path, or None when they conflict."""
    dj = dev_jobs()
    p = subprocess.run(["git", "merge-tree", "--write-tree", "--no-messages", base_sha, head], cwd=repo_dir,
                       capture_output=True, text=True, timeout=300)
    if p.returncode == 1:
        return None
    if p.returncode != 0:
        raise dj.JobError(f"git merge-tree: {(p.stderr or p.stdout).strip()[-300:]}")
    tree = p.stdout.split()[0]
    wt = dj.WORKTREES / "pr-validate" / secrets.token_hex(4)
    wt.parent.mkdir(parents=True, exist_ok=True)
    dj.git(repo_dir, "worktree", "add", "--quiet", "--no-checkout", "--detach", str(wt), base_sha)
    dj.git(wt, "read-tree", "-u", "--reset", tree)
    dj.share_venv(pathlib.Path(repo_dir), wt)
    return wt


def validate(snap, p, trace_id):
    """Run the check on main + PR `p`. -> (result, summary): passed | failed | timeout (cached), conflicts |
    superseded | error (not cached). Always removes the worktree; one pr_validate.run event."""
    from devjobs.dev_job_sync import repo_check
    repo_dir, started = snap["repo_dir"], time.monotonic()
    result, summary, out, code = "error", "couldn't start", "", None
    ci_status, tests = "summary_missing", None
    try:
        cleanup_worktrees(repo_dir)
        wt = checkout_merge(repo_dir, snap["base_sha"], p["head"])
        if wt is None:
            result, summary = "conflicts", "conflicts"
        else:
            cmd = repo_check(wt)
            if not cmd:
                result, summary = "error", "no make validate"
            else:
                result, out, code = run_check(cmd, wt, snap, p)
                ci_status, tests = ci_results.worktree_summary(wt)
                summary = None if result == "passed" else (
                    f"took longer than {TIMEOUT // 60} min" if result == "timeout" else first_failure(tests))
    except Exception as e:  # noqa: BLE001  (git refused: not cached, the next scan tries again)
        result, summary, out = "error", "couldn't set up the merge", str(e)
    finally:
        try:
            cleanup_worktrees(repo_dir)
        except Exception as e:  # noqa: BLE001
            log(f"pre-merge check cleanup: {e!r}")
    secs = time.monotonic() - started
    save_log(snap["repo"], p["number"], snap, p, result, out)
    log(f"pre-merge check {snap['repo']} #{p['number']}: {result} in {int(secs)} s")
    tracing.write_action("pr_validate", "pr_validate.run", "ok" if result == "passed" else "error",
                         None if result == "passed" else result, trace_id, repo=snap["repo"], pr=p["number"],
                         head=p["head"][:12], base=snap["base_sha"][:12], result=result, exit_code=code,
                         duration_ms=int(secs * 1000))
    if result != "conflicts":
        ci_results.record_host(snap, p, result, trace_id, secs, ci_status, tests)
    return result, summary


def run_check(cmd, wt, snap, p):
    """-> (passed | failed | timeout | superseded, output, exit code)."""
    env = {k: v for k, v in os.environ.items() if k != "RA_TRACE_ID"}
    env["TF_PLUGIN_CACHE_DIR"] = host_config.tf_plugin_cache()
    key = cache_key(p["head"], snap["base_sha"])
    proc = subprocess.Popen(["nice", "-n", str(NICE), *cmd], cwd=wt, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                            start_new_session=True)
    deadline, reason = time.monotonic() + TIMEOUT, None
    while True:
        try:
            out, _ = proc.communicate(timeout=2)
            break
        except subprocess.TimeoutExpired:
            pass
        later = newer(snap)
        if time.monotonic() > deadline:
            reason = "timeout"
        elif later and not wanted(later, p["number"], key):
            reason = "superseded"
        if reason:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                out, _ = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                out, _ = proc.communicate()
            return reason, out, None
    return ("passed" if proc.returncode == 0 else "failed"), out, proc.returncode


def first_failure(tests):
    ids = tests["failed"] + tests["errors"] if tests else []
    return clip(ids[0]) if ids else "make validate failed"


def clip(text):
    return text if len(text) <= SUMMARY_CHARS else text[:SUMMARY_CHARS - 1] + "…"


def save_log(repo, number, snap, p, result, out):
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        text = (out or "")[-LOG_CHARS:]
        (LOGS / f"{repo}-{number}.log").write_text(
            f"{repo} #{number}: {result} on {snap['base']} {snap['base_sha'][:7]} + {p['head'][:7]}\n\n{text}\n")
    except OSError as e:
        log(f"pre-merge check log: {e!r}")


# --- Telegram ------------------------------------------------------------------------------------------------

def line(snap, p, results, running, details):
    n, base = p["number"], f"{snap['base']} {snap['base_sha'][:7]}"
    if p["kind"] == "conflicts":
        return f"#{n} ⚠️ conflicts (see Sync card)"
    if p["kind"] == "draft":
        return f"#{n} ⏳ draft: checked once it's ready"
    if p["kind"] == "busy":
        return f"#{n} ⏳ dev job on it: checked after its push"
    if running.get(n) == "running":
        return f"#{n} ⏳ running"
    if running.get(n) == "memory":
        return f"#{n} ⏳ waits: a dev job is running and memory is low"
    if running.get(n) == "skipped":
        return f"#{n} ⏳ not run: memory stayed low; runs on the next rescan"
    if str(running.get(n, "")).startswith("error:"):
        return f"#{n} ⚠️ not checked: {running[n][6:]}"
    r = results.get(str(n)) or {}
    if r.get("key") != cache_key(p["head"], snap["base_sha"]):
        return f"#{n} ⏳ queued"
    if r["result"] == "passed":
        return f"#{n} ✅ validate passed on {base}"
    if r["result"] == "timeout":
        return f"#{n} ❌ timed out. Don't merge." + (f" {r['summary']}" if r.get("summary") else "")
    if r.get("summary") and r["summary"] != "make validate failed":
        details.append(f"#{n} failed: {one_line(r['summary'])}")
    return f"#{n} ❌ validate failed. Don't merge."


def status_text(snap, results, running):
    prs = sorted(snap["prs"], key=lambda p: p["number"])
    details = []
    body = "\n".join(line(snap, p, results, running, details) for p in prs) or "No open agent PRs."
    head = notice("🛠 Pre-merge checks", ("Repo", snap["repo"]), ("Base", f"{snap['base']} {snap['base_sha'][:7]}"))
    return Detailed.build(head + "\n\n" + body, "\n".join(details))


def chat_of(where):
    """process()'s chat: a {"chat": id} that show() and notify_failed() move, or a plain id."""
    return where["chat"] if isinstance(where, dict) else where


def send(notices, where, text, owner, **kw):
    """One message through lib/chat/dev_chat.py deliver() (a migrated dev chat: its new id; a gone one: the owner's
    chat with a "↪️ Sent here" line). A send that landed elsewhere moves `where` (a dict) there.
    Return the delivery with the destination of its message references."""
    fallback = where.get("fallback") if isinstance(where, dict) else None
    sent = notices.send_dev(chat_of(where), text, owner, ("devchat", "validate"), fallback, **kw)
    if isinstance(where, dict) and (sent.moved_to or (sent.fell_back and sent.messages)):
        where.update(chat=sent.chat_id, fallback=sent.fallback)
    return sent


def show(notices, where, snap, state, running, trace_id, owner=None):
    """Edit the repo's one status message in place (silent send if there's none in this chat yet, or the edit
    failed). Unchanged text: nothing sent. where: chat_of()."""
    chat_id = chat_of(where)
    rs = repo_state(state, snap["repo"])
    text = status_text(snap, rs["results"], running)
    st = rs["status"]
    fallback = where.get("fallback") if isinstance(where, dict) else None
    shown = chat_delivery.with_note(text, chat_delivery.fallback_note(("devchat", "validate"), fallback)) if fallback else text
    if st.get("unconfirmed") == text:
        return "unconfirmed"
    if st.get("text") == shown and str(st.get("chat_id")) == str(chat_id):
        return "kept"
    how = None
    if st.get("message_id") and str(st.get("chat_id")) == str(chat_id):
        try:
            message = notices.message_ref(owner_notice.Origin(chat_id), st["message_id"])
            edited = notices.edit_notice(message, shown)
        except Exception:  # noqa: BLE001
            edited = None
        if edited is None:
            tracing.write_action("pr_validate", "pr_validate.status", "error", "edit_unconfirmed", trace_id,
                                 repo=snap["repo"])
            return "unconfirmed"
        if edited:
            how = "edited"
    if how is None:
        sent = send(notices, where, text, owner, silent=True, trace_id=trace_id)
        if sent.may_have_arrived and not sent.complete:
            st["unconfirmed"] = text
            save_state(state)
            tracing.write_action("pr_validate", "pr_validate.status", "error", "send_unconfirmed", trace_id,
                                 repo=snap["repo"])
            return "unconfirmed"
        if sent.ids == []:
            tracing.write_action("pr_validate", "pr_validate.status", "error", "refused", trace_id,
                                 repo=snap["repo"])
            return "refused"
        message = next(iter(sent.messages), None)
        if message:
            chat_id = message.destination.chat_id
        st["message_id"], how = message.message_id if message else None, "sent"
        fallback = where.get("fallback") if isinstance(where, dict) else None
        shown = chat_delivery.with_note(text, chat_delivery.fallback_note(("devchat", "validate"), fallback)) if fallback else text
    st.pop("unconfirmed", None)
    st.update(chat_id=chat_id, text=shown)
    save_state(state)
    tracing.write_action("pr_validate", "pr_validate.status", "ok", how, trace_id, repo=snap["repo"],
                         prs=len(snap["prs"]))
    return how


def notify_failed(notices, where, snap, p, summary, trace_id, owner=None):
    """One normal (notifying) message for a PR whose check just started failing. where: chat_of()."""
    text = notice(f"❌ PR #{p['number']} fails validate", ("Repo", snap["repo"]),
                  ("Base", f"{snap['base']} {snap['base_sha'][:7]}"),
                  f"{snap['base']} + this PR doesn't pass. Don't merge it as is.")
    if summary and summary != "make validate failed":
        text = Detailed.build(text, f"Failed: {one_line(summary)}")
    sent = send(notices, where, text, owner, trace_id=trace_id)
    reason = None if sent.complete else "unconfirmed" if sent.may_have_arrived else "refused"
    tracing.write_action("pr_validate", "pr_validate.notify", "error" if reason else "ok",
                         reason, trace_id, repo=snap["repo"], pr=p["number"])

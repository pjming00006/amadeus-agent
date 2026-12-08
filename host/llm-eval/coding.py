"""Coding track of the LLM eval (docs/architecture/llm-eval.md "Coding track").

A case replays a small, already-merged dev-job PR of this repo (coding_cases.json): the agent gets the repo as
it was just before the merge (the merge commit's first parent) and the task, runs one dev-job turn (the real
lib/prompts/dev-job-rules.md plus coding-rules.md), and the PR's own tests decide:
  - "hidden": every tests/ file the PR added or changed. The agent never sees their merged versions; scoring
    copies the agent's tree, puts them in, and runs their test_*.py modules;
  - "regression": existing test modules for the code the PR touched, which must keep passing.

Isolation, on top of evalbox.py's (stubs, no sudo, no AWS credentials, no chat ids):
  - the repo copy is the parent's tree in a brand-new git repo: one commit, no remote, no history, so neither
    the merge, the PR head nor any hidden test blob is reachable (leaks() checks each case before its turn);
  - provider_chat runs in a bwrap jail (evalbox.jail): the owner's home, /srv/agent, the runner's clone, the
    deployed code and root tools (/opt/*, /usr/local/{bin,sbin,lib/remote-agent}: the merged answers),
    /etc/remote-agent, /run/user and /tmp are empty there (hidden_dirs; selftest checks it in a real jail); only the turn's sandbox, the
    trace dir's turns/ and tools/, the venv, the real CLI binaries, the eval's Claude login (claude only), the
    gateway client file (gateway agents only) and a minimal provider runtime (RUNTIME_FILES, never a file the
    case's PR changed) are bound back. The runner's host/ would hold the answer, so it isn't;
  - Codex's own sandbox gets no network (a wrapper flips sandbox_workspace_write.network_access); Codex itself
    still reaches the model gateway on 127.0.0.1. Claude's shell keeps the network (Claude Code needs
    api.anthropic.com from the same process); its WebFetch/WebSearch and `git push` are denied, and there is no
    remote or credential to push with. Its shell could still reach the instance metadata address (the host
    role's credentials): a known gap, docs/architecture/llm-eval.md "Coding track";
  - tests and the diff count run on a copy of the agent's tree in a jail without any network.
"""

import difflib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
import evalbox  # noqa: E402  (puts host/lib on sys.path)
import cli_guard  # noqa: E402
from tracing import tracing  # noqa: E402

REPO = evalbox.REPO
CASES = HERE / "coding_cases.json"
RULES = HERE / "coding-rules.md"
DEV_RULES = evalbox.HOST / "lib/prompts/dev-job-rules.md"
REPO_NAME = "remote-agent"
BRANCH = "eval/coding"
KINDS = ("bugfix", "feature", "docs+code")
SHA = re.compile(r"[0-9a-f]{40}")
CASE_ID = re.compile(r"[a-z0-9][a-z0-9-]{1,60}")
TEST_FILE = re.compile(r"tests/test_[A-Za-z0-9_]+\.py")
TURN_TIMEOUT_MIN = 45
TEST_TIMEOUT_S = 900
GATEWAY_CLIENT = "/etc/remote-agent/model-gateway.json"
# Must look empty in every jail (selftest): the deployed bundle and its rollbacks, the installed root tools and
# their shared code (all hold the merged answers), host secrets, the runner's state.
MUST_HIDE = ("/opt/remote-agent", "/opt/remote-agent.old", "/opt/remote-agent.bad", "/usr/local/bin",
             "/usr/local/lib/remote-agent", "/etc/remote-agent", "/srv/agent", "/run/user")
TRACE_KINDS = ("turns", "tools")  # what provider_chat writes (tool hooks / tracers); never models/ (the cost)
# What provider_chat needs from host/ (provider.sh files, their helpers, the tool tracers and what they import).
# Nothing else of the runner's host/ goes into the jail: its current code is the answer to most cases.
RUNTIME_FILES = (
    "lib/common.sh", "lib/trace_id.py", "lib/tracing/__init__.py", "lib/tracing/tracing.py",
    "lib/tracing/tool_markers.py",
    "providers/claude/provider.sh", "providers/claude/cli-pin.json", "providers/claude/tool_hook.py",
    "providers/codex/provider.sh", "providers/codex/cli-pin.json", "providers/codex/tool_trace.py",
    "providers/local/provider.sh", "providers/local/gateway_config.py", "providers/deepseek/provider.sh",
)
# Git without the owner's config, hooks or prompts.
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
           "GIT_AUTHOR_NAME": "LLM eval", "GIT_AUTHOR_EMAIL": "eval@example.invalid",
           "GIT_COMMITTER_NAME": "LLM eval", "GIT_COMMITTER_EMAIL": "eval@example.invalid"}


def git(cwd, *args, check=True, binary=False):
    """git in cwd (the runner's clone or a copy the runner made, never the agent's tree) -> stdout."""
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, check=False, text=not binary,
                       env=dict(os.environ, **GIT_ENV))
    if check and p.returncode != 0:
        err = p.stderr if not binary else p.stderr.decode(errors="replace")
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {err.strip()[-300:]}")
    return p.stdout


def has_object(cwd, spec):
    """A commit/blob SHA or a <rev>:<path> exists in that repo."""
    spec = spec if ":" in spec else f"{spec}^{{object}}"
    return subprocess.run(["git", "-C", str(cwd), "cat-file", "-e", spec], capture_output=True,
                          env=dict(os.environ, **GIT_ENV)).returncode == 0


# ---- cases ---------------------------------------------------------------------------------------

def validate_cases(data):
    """Problems in coding_cases.json, as plain lines (no git needed; history() checks the commits)."""
    problems, seen = [], set()
    if not isinstance(data, dict) or not isinstance(data.get("version"), int):
        return ["no version"]
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        return ["no cases"]
    for c in cases:
        cid = c.get("id") if isinstance(c, dict) else None
        if not isinstance(cid, str) or not CASE_ID.fullmatch(cid):
            problems.append(f"bad id: {cid!r}")
            continue
        if cid in seen:
            problems.append(f"{cid}: repeated id")
        seen.add(cid)
        if c.get("kind") not in KINDS:
            problems.append(f"{cid}: kind must be one of {', '.join(KINDS)}")
        if not isinstance(c.get("pr"), int) or c["pr"] <= 0:
            problems.append(f"{cid}: no PR number")
        for k in ("parent", "merge"):
            if not isinstance(c.get(k), str) or not SHA.fullmatch(c[k]):
                problems.append(f"{cid}: {k} must be a full commit SHA")
        if not isinstance(c.get("task"), str) or len(c["task"].strip()) < 40:
            problems.append(f"{cid}: no task text")
        hidden, regression = c.get("hidden"), c.get("regression", [])
        if not isinstance(hidden, list) or not hidden or not all(
                isinstance(p, str) and p.startswith("tests/") and ".." not in p for p in hidden):
            problems.append(f"{cid}: hidden must list the PR's tests/ files")
        elif not any(TEST_FILE.fullmatch(p) for p in hidden):
            problems.append(f"{cid}: hidden has no tests/test_*.py module to run")
        if not isinstance(regression, list) or not all(isinstance(p, str) and TEST_FILE.fullmatch(p)
                                                       for p in regression):
            problems.append(f"{cid}: regression must list tests/test_*.py files")
        elif isinstance(hidden, list) and set(regression) & set(hidden):
            problems.append(f"{cid}: a regression module is also hidden")
    return problems


def load_cases(path=CASES, only=None):
    data = json.loads(pathlib.Path(path).read_text())
    problems = validate_cases(data)
    if problems:
        raise SystemExit("coding_cases.json has problems:\n" + "\n".join(problems))
    if only:
        known = {c["id"] for c in data["cases"]}
        missing = [c for c in only if c not in known]
        if missing:
            raise SystemExit(f"Unknown case: {', '.join(missing)}. `run.py list --track coding` shows them.")
        data["cases"] = [c for c in data["cases"] if c["id"] in only]
    return data


def modules(paths):
    """tests/test_x.py -> test_x (run with tests/ on PYTHONPATH, as `make test`'s discover does)."""
    return [pathlib.Path(p).stem for p in paths if TEST_FILE.fullmatch(p)]


def changed_paths(repo, case):
    return [p for p in git(repo, "diff", "--name-only", case["parent"], case["merge"]).splitlines() if p]


def history(repo, case):
    """Problems with the case's commits in the runner's clone: they exist, parent is the merge's first parent,
    hidden is exactly the PR's tests/ changes and no runtime file was changed by the PR."""
    for k in ("parent", "merge"):
        if not has_object(repo, case[k]):
            return [f"{case['id']}: {k} {case[k][:10]} isn't in {repo} (git fetch origin)"]
    problems = []
    first = git(repo, "rev-parse", f"{case['merge']}^1").strip()
    if first != case["parent"]:
        problems.append(f"{case['id']}: parent isn't the merge's first parent ({first[:10]})")
    changed = changed_paths(repo, case)
    tests = sorted(p for p in changed if p.startswith("tests/"))
    if sorted(case["hidden"]) != tests:
        problems.append(f"{case['id']}: hidden should be the PR's tests/ changes: {', '.join(tests)}")
    missing = [p for p in case.get("regression", []) if not has_object(repo, f"{case['parent']}:{p}")]
    if missing:
        problems.append(f"{case['id']}: regression modules missing before the PR: {', '.join(missing)}")
    clash = [p for p in changed if p.startswith("host/") and p[len("host/"):] in RUNTIME_FILES]
    if clash:
        problems.append(f"{case['id']}: the PR changed a provider runtime file ({', '.join(clash)})")
    return problems


# ---- the agent's repo copy -----------------------------------------------------------------------

def export_tree(repo, rev, dest):
    """The files of rev (git archive: no .git, no history) into dest."""
    dest = pathlib.Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    data = git(repo, "archive", "--format=tar", rev, binary=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        t.extractall(dest, filter="data")
    return dest


def make_copy(repo, case, dest, venv=None):
    """The agent's repo: the parent's tree in a brand-new repo (one commit on BRANCH, no remote, no history).
    venv: linked as .venv (gitignored), so the repo's tests run as in a dev-job worktree. -> the base commit."""
    dest = export_tree(repo, case["parent"], dest)
    git(dest, "init", "-q", "-b", BRANCH)
    git(dest, "config", "user.name", "Eval agent")
    git(dest, "config", "user.email", "eval@example.invalid")
    git(dest, "add", "-A")
    git(dest, "commit", "-q", "--no-verify", "-m", f"Eval base: the tree before PR #{case['pr']}")
    if venv:
        (dest / ".venv").symlink_to(venv)
    return git(dest, "rev-parse", "HEAD").strip()


def hidden_content(repo, case, path):
    return git(repo, "show", f"{case['merge']}:{path}", binary=True)


def leaks(repo, case, copy, runtime=None):
    """Ways the agent could see the future from its copy (or the provider runtime), as plain lines."""
    copy = pathlib.Path(copy)
    problems = []
    if git(copy, "remote").strip():
        problems.append("the copy has a git remote")
    refs = git(copy, "for-each-ref", "--format=%(refname)").split()
    if refs != [f"refs/heads/{BRANCH}"]:
        problems.append(f"the copy has other refs: {', '.join(r for r in refs if r != f'refs/heads/{BRANCH}')}")
    if len(git(copy, "rev-list", "--all").split()) != 1:
        problems.append("the copy has more than one commit")
    if (copy / ".git/objects/info/alternates").exists():
        problems.append("the copy borrows objects from another repo (alternates)")
    head = git(repo, "rev-parse", f"{case['merge']}^2", check=False).strip()
    for name, sha in (("the merge commit", case["merge"]), ("the PR head", head), ("the parent commit", case["parent"])):
        if sha and has_object(copy, sha):
            problems.append(f"{name} {sha[:10]} is reachable in the copy")
    for path in case["hidden"]:
        blob = git(repo, "rev-parse", f"{case['merge']}:{path}").strip()
        if has_object(copy, blob):
            problems.append(f"the merged {path} is in the copy's objects")
        f = copy / path
        if f.is_file() and f.read_bytes() == hidden_content(repo, case, path):
            problems.append(f"the merged {path} is in the copy")
    if runtime is not None:
        runtime = pathlib.Path(runtime)
        for p in changed_paths(repo, case):
            if p.startswith("host/") and (runtime / p[len("host/"):]).exists():
                problems.append(f"the provider runtime has {p}, which the PR changed")
        extra = sorted(str(f.relative_to(runtime)) for f in runtime.rglob("*")
                       if f.is_file() and str(f.relative_to(runtime)) not in RUNTIME_FILES)
        if extra:
            problems.append(f"the provider runtime has more than it needs: {', '.join(extra[:5])}")
    return problems


def build_runtime(dest, src=evalbox.HOST):
    """The provider runtime for the jail: RUNTIME_FILES of src (host/), nothing else."""
    dest = pathlib.Path(dest)
    for rel in RUNTIME_FILES:
        f = pathlib.Path(src) / rel
        if f.is_file():
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest / rel)
    return dest


def venv_dir(repo=REPO):
    """The runner's venv (resolved: the jail binds the real directory), or None."""
    v = pathlib.Path(repo) / ".venv"
    return v.resolve() if (v / "bin/python").exists() else None


def hidden_dirs(repo=REPO):
    """Emptied in the jail: the owner's home (clones, worktrees, logins, memory), /srv/agent (mail, secrets,
    activity, traces), other homes, the deployed code and installed root tools (everything in /opt,
    /usr/local's bin, sbin and lib/remote-agent: today's code is the answer to every case), /etc/remote-agent (gateway key, tokens), /run/user (a user bus would run
    commands outside the jail), /tmp, /var/tmp, and the runner's clone wherever it is."""
    # Each one emptied in place (not its parent), so paths the repo's tests look for still exist, as on the host.
    opt = sorted(str(d) for d in pathlib.Path("/opt").glob("*") if d.is_dir())
    return [pathlib.Path.home(), "/srv/agent", "/home", "/root", *opt, "/usr/local/bin", "/usr/local/sbin",
            "/usr/local/lib/remote-agent", "/etc/remote-agent", "/run/user", "/tmp", "/var/tmp",
            pathlib.Path(repo).resolve()]


# A path shows content: a non-empty regular file, or a directory with entries.
PROBE = ('for p; do if { [ -f "$p" ] && [ -s "$p" ]; } || { [ -d "$p" ] && [ -n "$(ls -A "$p" 2>/dev/null)" ]; }; '
         'then echo "$p"; fi; done')


def jail_visible(repo=REPO, run=subprocess.run):
    """MUST_HIDE paths (and the runner's clone, the owner's home) that still show content in a jail built
    from hidden_dirs -> list, or None when the probe couldn't run."""
    probes = [p for p in (*MUST_HIDE, str(pathlib.Path.home()), str(pathlib.Path(repo).resolve()))
              if os.path.exists(p)]
    if not probes:
        return []
    try:
        p = run([evalbox.SETPRIV, "--no-new-privs", *evalbox.jail(hide=hidden_dirs(repo), net=False),
                 "/bin/sh", "-c", PROBE, "_", *probes], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    return [ln for ln in (p.stdout or "").splitlines() if ln]


# ---- the sandbox ---------------------------------------------------------------------------------

CODEX_NO_NET = """#!/bin/bash
# LLM eval, coding track (scripts/llm-eval/coding.py): the commands Codex runs in its sandbox get no
# network. Codex itself still talks to the model gateway (127.0.0.1).
args=()
for a in "$@"; do
  [ "$a" = sandbox_workspace_write.network_access=true ] && a=sandbox_workspace_write.network_access=false
  args+=("$a")
done
exec {real} "${{args[@]}}"
"""


class CodingSandbox(evalbox.Sandbox):
    """One (agent, coding case) turn: scratch HOME, the repo copy in ~/workspace/remote-agent, stubs, the
    dev-job CLI guard, and a bwrap jail around provider_chat."""

    def __init__(self, root, agent, case, now, timezone, runtime, claude_dir=None, real_bin=None, repo=REPO,
                 venv=None, minutes=TURN_TIMEOUT_MIN):
        super().__init__(root, agent, case, now, timezone, claude_dir, real_bin, ra_root=runtime)
        self.repo = pathlib.Path(repo)
        self.copy = self.workdir / REPO_NAME
        self.venv = venv
        self.minutes = minutes
        self.guard = self.root / "cli-guard"
        self.base = None

    def build(self):
        self.root.mkdir(parents=True, exist_ok=False)
        self.root.chmod(0o700)
        shutil.copytree(evalbox.FIXTURES / "memory", self.memory)
        self.calls.parent.mkdir(parents=True)
        self.calls.touch()
        self.base = make_copy(self.repo, self.case, self.copy, self.venv)
        (self.root / "tmp").mkdir()
        evalbox.write_stubs(self.bin, self.real_bin)
        codex = evalbox.real_cli("codex", self.real_bin)
        if codex:
            (self.bin / "codex").unlink()
            (self.bin / "codex").write_text(CODEX_NO_NET.format(real=codex))
            (self.bin / "codex").chmod(0o755)
        cli_guard.ensure(self.guard)
        p = self.agent.provider
        settings = {"workdir": f"workspace/{REPO_NAME}", "tool_trace": "on", "chat_permission_mode": "auto",
                    f"{p}_chat_sandbox": "workspace-write", f"{p}_turn_timeout_minutes": str(self.minutes)}
        settings.update(self.agent.settings)
        self.config.write_text(json.dumps({"provider": p, "settings": settings}))
        self.account_dir().mkdir(parents=True, exist_ok=True)
        self.account_setup()
        return self

    def account_setup(self):
        super().account_setup()
        f = self.account_dir() / "settings.json"
        if self.agent.provider == "claude" and f.exists():
            settings = json.loads(f.read_text())
            deny = settings.setdefault("permissions", {}).setdefault("deny", [])
            deny += [r for r in ("WebFetch", "WebSearch", "Bash(git push:*)", "Bash(git push)") if r not in deny]
            f.write_text(json.dumps(settings, indent=1))

    def env(self, trace_id, instructions_text):
        e = super().env(trace_id, instructions_text)
        e.update(RA_WORKDIR=str(self.copy), RA_CLI_GUARD=str(self.guard), GIT_CONFIG_NOSYSTEM="1")
        return e

    def jail_args(self):
        rw = [self.root]
        for kind in TRACE_KINDS:  # only what the tool tracers write: models/ (cost figures) stays out of reach
            d = tracing.base_dir() / kind
            d.mkdir(parents=True, exist_ok=True)
            rw.append(d)
        if self.agent.provider == "claude" and self.claude_dir:
            rw.append(self.account_dir())
        # The runtime at its own path and resolved (the Claude hook command in settings.json uses the latter).
        ro = [self.ra_root, self.ra_root.resolve(), self.venv]
        if getattr(self.agent, "alias", None):  # a gateway agent: its key file, no one else's
            ro.append(os.environ.get("RA_GATEWAY_CLIENT_FILE") or GATEWAY_CLIENT)
        ro += [evalbox.real_cli(n, self.real_bin) for n in evalbox.REAL_CLIS]
        return evalbox.jail(rw=rw, ro=[r for r in ro if r], hide=hidden_dirs(self.repo))


def instructions():
    """RA_INSTRUCTIONS of the turn: the real dev-job rules, then the eval's own notes (coding-rules.md)."""
    rules = DEV_RULES.read_text().replace("{BRANCH}", BRANCH).replace("{REPO}", REPO_NAME)
    return rules.rstrip() + "\n\n" + RULES.read_text()


def run_turn(box, trace_id, timeout_s, popen=subprocess.Popen, clock=time.monotonic):
    """The dev turn, as a dev job's first one: "Task:\\n<task>" with the job rules (lib/devjobs/dev_jobs.py)."""
    return evalbox.run_provider(box, instructions(), f"Task:\n{box.case['task']}", trace_id, timeout_s, popen, clock)


# ---- scoring -------------------------------------------------------------------------------------

UNITTEST_RAN = re.compile(r"^Ran (\d+) tests? in", re.M)
UNITTEST_END = re.compile(r"^(OK|FAILED)\b(?: \(([^)]*)\))?", re.M)


def parse_unittest(output):
    """unittest's summary -> {"ran", "failed", "skipped", "ok"} (failed = failures + errors)."""
    ran = [int(n) for n in UNITTEST_RAN.findall(output or "")]
    ends = UNITTEST_END.findall(output or "")
    counts = {}
    if ends:
        for part in (ends[-1][1] or "").split(","):
            k, _, v = part.strip().partition("=")
            if v.isdigit():
                counts[k] = int(v)
    failed = counts.get("failures", 0) + counts.get("errors", 0) + counts.get("unexpected successes", 0)
    return {"ran": ran[-1] if ran else 0, "failed": failed, "skipped": counts.get("skipped", 0),
            "ok": bool(ends) and ends[-1][0] == "OK"}


def run_tests(tree, mods, scratch, venv=None, repo=REPO, timeout_s=TEST_TIMEOUT_S, run=subprocess.run,
              clock=time.monotonic):
    """`python -m unittest MODS` from tree's root with tests/ on PYTHONPATH (as `make test`), in a jail
    with no network that sees only tree, scratch and the venv -> parse_unittest's dict + exit, wall_ms,
    timed_out, output (the end of it)."""
    scratch = pathlib.Path(scratch)
    for d in ("home", "tmp"):
        (scratch / d).mkdir(parents=True, exist_ok=True)
    # No venv: the system interpreter behind ours (a venv's python may sit in a directory the jail hides).
    py = str(pathlib.Path(venv) / "bin/python") if venv else os.path.realpath(sys.executable)
    env = {"HOME": str(scratch / "home"), "TMPDIR": str(scratch / "tmp"), "PATH": evalbox.SAFE_PATH,
           "LANG": "C.UTF-8", "PYTHONPATH": str(pathlib.Path(tree) / "tests"), "PYTHONDONTWRITEBYTECODE": "1",
           "AWS_EC2_METADATA_DISABLED": "true", "AWS_CONFIG_FILE": "/dev/null",
           "AWS_SHARED_CREDENTIALS_FILE": "/dev/null", **GIT_ENV}
    cmd = [evalbox.SETPRIV, "--no-new-privs",
           *evalbox.jail(rw=[tree, scratch], ro=[venv], hide=hidden_dirs(repo), net=False),
           py, "-m", "unittest", *mods]
    began = clock()
    try:
        p = run(cmd, cwd=str(tree), env=env, capture_output=True, text=True, errors="replace", timeout=timeout_s)
        out, code, timed_out = (p.stdout or "") + (p.stderr or ""), p.returncode, False
    except subprocess.TimeoutExpired as e:
        out, code, timed_out = str(e.stderr or ""), None, True
    res = parse_unittest(out)
    res.update(exit=code, timed_out=timed_out, wall_ms=int((clock() - began) * 1000), output=out[-4000:])
    if code != 0:
        res["ok"] = False
    return res


def real_dir(tree, rel):
    """tree/rel as a real directory inside tree: any component the agent made a symlink or a file becomes an
    empty directory, so nothing written below it can land outside tree. -> the path."""
    d = pathlib.Path(tree)
    for part in pathlib.PurePosixPath(rel).parts:
        d = d / part
        if d.is_symlink() or (d.exists() and not d.is_dir()):
            d.unlink()
        d.mkdir(exist_ok=True)
    return d


def overlay(repo, case, tree):
    """The merged versions of the hidden test files into tree (the agent's snapshot: its symlinks are never
    followed)."""
    tree = pathlib.Path(tree)
    for path in case["hidden"]:
        parent = real_dir(tree, pathlib.PurePosixPath(path).parent)
        f = parent / pathlib.PurePosixPath(path).name
        if f.is_symlink() or f.is_file():
            f.unlink()
        elif f.exists():
            shutil.rmtree(f)
        if not f.parent.resolve().is_relative_to(tree.resolve()):
            raise RuntimeError(f"{path} would be written outside the scoring tree")
        f.write_bytes(hidden_content(repo, case, path))


def snapshot(src, dest, venv=None):
    """A copy of the agent's tree to score (symlinks kept as links, its .venv link replaced by ours)."""
    shutil.copytree(src, dest, symlinks=True, ignore=shutil.ignore_patterns(".venv"))
    if venv:
        (pathlib.Path(dest) / ".venv").symlink_to(venv)
    return pathlib.Path(dest)


def tree_files(root):
    root = pathlib.Path(root)
    out = {}
    for f in root.rglob("*"):
        rel = f.relative_to(root)
        if rel.parts[0] in (".git", ".venv") or "__pycache__" in rel.parts or f.is_dir():
            continue
        out[str(rel)] = f
    return out


def read_lines(f):
    try:
        if f.is_symlink():
            return [f"-> {os.readlink(f)}"]
        return f.read_bytes().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


def diff_stats(base, tree):
    """Lines added + removed between the parent's tree and the agent's (plain Python: no git runs in the
    agent's repo outside the jail) -> {"files", "lines", "code_lines", "test_lines", "paths"}."""
    a, b = tree_files(base), tree_files(tree)
    out = {"files": 0, "lines": 0, "code_lines": 0, "test_lines": 0, "paths": []}
    for rel in sorted(set(a) | set(b)):
        old = read_lines(a[rel]) if rel in a else []
        new = read_lines(b[rel]) if rel in b else []
        if rel in a and rel in b and old == new and a[rel].is_symlink() == b[rel].is_symlink():
            continue
        n = sum(1 for ln in difflib.unified_diff(old, new, lineterm="", n=0)
                if ln[:1] in "+-" and not ln.startswith(("+++", "---")))
        if not n and rel in a and rel in b:
            continue
        out["files"] += 1
        out["lines"] += n
        out["test_lines" if rel.startswith("tests/") else "code_lines"] += n
        out["paths"].append(rel)
    return out


def score(repo, case, copy, base_tree, work, result, venv=None, run=subprocess.run):
    """The agent's tree -> (checks, details). Checks as scoring.py's: hidden tests, regression tests, the turn
    without an error; "tests added" is an extra that never fails a case."""
    work = pathlib.Path(alt)
    stats = diff_stats(base_tree, copy)
    tree = snapshot(copy, work / "tree", venv)
    overlay(repo, case, tree)
    hidden = run_tests(tree, modules(case["hidden"]), work / "hidden", venv, repo, run=run)
    checks = [{"kind": "tests", "name": "hidden tests pass", "ok": hidden["ok"], "required": True,
               "detail": test_detail(hidden)}]
    details = {"diff": stats, "hidden": strip(hidden)}
    if case.get("regression"):
        reg = run_tests(tree, modules(case["regression"]), work / "regression", venv, repo, run=run)
        checks.append({"kind": "tests", "name": "existing tests still pass", "ok": reg["ok"], "required": True,
                       "detail": test_detail(reg)})
        details["regression"] = strip(reg)
    checks.append({"kind": "rule", "name": "turn finished without an error", "ok": not result.get("error"),
                   "required": True, "detail": str(result.get("error") or "")[:200]})
    checks.append({"kind": "rule", "name": "added or changed tests", "ok": stats["test_lines"] > 0,
                   "required": False, "detail": ""})
    return checks, details


def strip(res):
    return {k: res[k] for k in ("ran", "failed", "skipped", "ok", "exit", "timed_out", "wall_ms")}


def test_detail(res):
    if res["timed_out"]:
        return "the tests timed out"
    if res["ok"]:
        return f"{res['ran']} passed"
    if not res["ran"]:
        return "the tests didn't run (import error?)"
    return f"{res['failed']} of {res['ran']} failed"


# ---- before / after check of a case (run.py verify) ----------------------------------------------

def verify(repo, case, work, venv=None, run=subprocess.run):
    """A case must fail on its parent and pass on its merge: hidden tests fail on the parent's tree with them
    put in, pass on the merge's tree; regression modules pass on both; the copy leaks nothing.
    -> {"problems": [...], "before": ..., "after": ...}."""
    work = pathlib.Path(alt)
    problems = list(history(repo, case))
    if problems:
        return {"problems": problems}
    copy = work / "copy"
    make_copy(repo, case, copy)
    problems += [f"{case['id']}: {p}" for p in leaks(repo, case, copy)]
    before = export_tree(repo, case["parent"], work / "before")
    if venv:
        (before / ".venv").symlink_to(venv)
    overlay(repo, case, before)
    after = export_tree(repo, case["merge"], work / "after")
    if venv:
        (after / ".venv").symlink_to(venv)
    out = {}
    for name, tree in (("before", before), ("after", after)):
        h = run_tests(tree, modules(case["hidden"]), work / f"{name}-hidden", venv, repo, run=run)
        out[name] = {"hidden": strip(h)}
        if case.get("regression"):
            r = run_tests(tree, modules(case["regression"]), work / f"{name}-regression", venv, repo, run=run)
            out[name]["regression"] = strip(r)
            if not r["ok"]:
                problems.append(f"{case['id']}: regression tests fail {name} the PR ({test_detail(r)})")
        if name == "before" and h["ok"]:
            problems.append(f"{case['id']}: the hidden tests already pass before the PR")
        if name == "before" and not h["ran"]:
            problems.append(f"{case['id']}: the hidden tests don't even load before the PR")
        if name == "after" and not h["ok"]:
            problems.append(f"{case['id']}: the hidden tests fail after the PR ({test_detail(h)})")
    out["problems"] = problems
    out["diff"] = {k: v for k, v in diff_stats(work / "copy", after).items() if k != "paths"}
    return out


def selftest(repo=REPO, run=subprocess.run):
    """Before a coding run: bwrap works here and git and the venv are there. None or the problem."""
    problem = evalbox.jail_works(run)
    if problem:
        return problem
    if not shutil.which("git"):
        return "git isn't installed"
    if not venv_dir(repo):
        return f"no venv at {pathlib.Path(repo) / '.venv'} (make dev)"
    visible = jail_visible(repo, run)
    if visible is None:
        return "the jail's visibility probe didn't run"
    if visible:
        return f"the jail still shows {', '.join(visible[:5])}"
    return None

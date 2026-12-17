#!/usr/bin/env python3
"""Install the repo's agent skills (host/skills/<name>/) into every provider that reads skills.

Run by `agentctl install` AS THE AGENT USER (like lib/mcp_host/mcp_sync.py); idempotent. The repo is the
source of truth: a skill edited on the host is overwritten (after a backup) by the next deploy, so
copy host edits back into host/skills/ first.

A provider opts in with `SKILLS_DIR=skills` in its provider.sh: the folder inside its account dir
(lib/accounts.py) where the CLI looks for <name>/SKILL.md. Targets, per provider:
  - the default account's <dir>/skills (created when missing);
  - another account's <dir>/skills only when it is a real directory: by default it is a symlink
    to the default one (lib/common.sh share_into), which is then covered already.
Per repo skill NAME in a target:
  - missing                      -> copied in;
  - a directory with the same files and contents -> left alone (file modes fixed to the repo's);
  - anything else of that name (a hand-made copy that differs, a symlink, a file)
                                 -> replaced; the old one is moved to <dir>/skills-backup/NAME-<UTC time>
                                    unless its contents are identical (e.g. a symlink to an
                                    identical copy), which is just dropped.
Entries not in the repo (other skills, claude.ai's synced/, codex's .system/) are never touched.
A repo skill can't be named like those (RESERVED, names starting with a dot).

  skills.py install PROVIDER...   agentctl passes the main + chat_fallback providers
  skills.py status PROVIDER...    "<name>: <target> ok|differs|missing" lines

Stdlib only.
"""

import filecmp
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager

sys.dont_write_bytecode = True  # no __pycache__ in the deployed bundle
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import accounts  # noqa: E402  (same directory)
import host_config  # noqa: E402
from mcp_host import mcp_registry  # noqa: E402
from tracing import tracing  # noqa: E402

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")
RESERVED = {"synced"}  # claude.ai's synced skills: <claude account dir>/skills/synced
SKILLS_DIR_RE = re.compile(r"^SKILLS_DIR=([A-Za-z0-9_.-]+)\s*$", re.M)
BACKUP_DIR = "skills-backup"
MCP_DEPENDENCIES = {
    "award-trip-search": {"seats-aero"},
    "flight-price-baseline": {"google-flights"},
    "web-ladder": {"browser", "laptop-browser"},
}
VAULT_SKILLS = {"flight-price-baseline"}


def log(msg):
    print(f"[skills] {msg}", file=sys.stderr, flush=True)


def repo_skills(root=RA_ROOT):
    """{name: path} of root/skills/<name>/ with a SKILL.md. Raises ValueError on a bad name."""
    base = pathlib.Path(root) / "skills"
    found = {}
    if not base.is_dir():
        return found
    for d in sorted(base.iterdir()):
        if not d.is_dir() or not (d / "SKILL.md").is_file():
            continue
        if not NAME_RE.fullmatch(d.name) or d.name in RESERVED:
            raise ValueError(f"skill name '{d.name}' not allowed (lowercase, digits, - or _; not {sorted(RESERVED)})")
        found[d.name] = d
    return found


def skills_subdir(provider, root=RA_ROOT):
    """SKILLS_DIR from providers/<name>/provider.sh, or None (provider doesn't read skills)."""
    if not re.fullmatch(r"[a-z0-9_-]+", provider or ""):
        return None
    try:
        text = (pathlib.Path(root) / "providers" / provider / "provider.sh").read_text()
    except OSError:
        return None
    m = SKILLS_DIR_RE.search(text)
    sub = m.group(1) if m else None
    return sub if sub and sub not in (".", "..") else None


def targets(providers, home=None, root=RA_ROOT, *, include_unselectable=False):
    """Skills dirs to install into (pathlib.Path, deduplicated, default accounts first)."""
    out, seen = [], set()
    for p in providers:
        sub = skills_subdir(p, root)
        if not sub:
            continue
        for acct in accounts.names() if include_unselectable else accounts.accounts_of(p, root):
            d = accounts.config_dir(p, acct, home=home, root=root)
            if d is None:
                continue
            t = d / sub
            if acct != accounts.default() and (t.is_symlink() or not t.is_dir()):
                continue  # linked to the default dir (share_into) or not set up: covered / skipped
            key = os.path.realpath(t)
            if key not in seen:
                seen.add(key)
                out.append(t)
    return out


def _files(top):
    """Sorted relative paths of every file/dir/link under top (not following links inside)."""
    out = []
    for dirpath, dirnames, filenames in os.walk(top):
        dirnames.sort()
        rel = os.path.relpath(dirpath, top)
        for n in dirnames + sorted(filenames):
            out.append(os.path.normpath(os.path.join(rel, n)))
    return sorted(out)


def same_content(a, b):
    """True when trees a and b (b may be a symlink to a dir) hold the same paths and bytes."""
    if not os.path.isdir(a) or not os.path.isdir(b):
        return False
    fa, fb = _files(a), _files(b)
    if fa != fb:
        return False
    for rel in fa:
        pa, pb = os.path.join(a, rel), os.path.join(b, rel)
        if os.path.islink(pa) or os.path.islink(pb):
            if not (os.path.islink(pa) and os.path.islink(pb) and os.readlink(pa) == os.readlink(pb)):
                return False
        elif os.path.isdir(pa) != os.path.isdir(pb):
            return False
        elif os.path.isfile(pa) and not filecmp.cmp(pa, pb, shallow=False):
            return False
    return True


def _sync_modes(src, dst):
    """Give dst's files and dirs the permission bits of src's (same tree). True if any changed."""
    changed = False
    for rel in ["."] + _files(src):
        ps, pd = os.path.join(src, rel), os.path.join(dst, rel)
        if os.path.islink(ps):
            continue
        want = os.stat(ps).st_mode & 0o7777
        if os.stat(pd).st_mode & 0o7777 != want:
            os.chmod(pd, want)
            changed = True
    return changed


def _backup_path(target_dir, name):
    base = target_dir.parent / BACKUP_DIR
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    cand, n = base / f"{name}-{stamp}", 1
    while os.path.lexists(cand):
        n += 1
        cand = base / f"{name}-{stamp}-{n}"
    return cand


def backup_skill(dst):
    bak = _backup_path(dst.parent, dst.name)
    bak.parent.mkdir(parents=True, exist_ok=True)
    os.rename(dst, bak)  # Move the symlink itself if the skill is linked.
    return bak


def install_one(src, target_dir, name):
    """Installs skill src as target_dir/name. Returns "unchanged", "modes", "installed" or
    "replaced[ (backup: PATH)]"."""
    dst = target_dir / name
    if dst.is_dir() and not dst.is_symlink() and same_content(src, dst):
        return "modes" if _sync_modes(src, dst) else "unchanged"
    target_dir.mkdir(parents=True, exist_ok=True)
    tmp = target_dir / f".{name}.ra-tmp-{os.getpid()}"
    if os.path.lexists(tmp):
        shutil.rmtree(tmp) if tmp.is_dir() and not tmp.is_symlink() else tmp.unlink()
    shutil.copytree(src, tmp, symlinks=True)
    _sync_modes(src, tmp)
    result = "installed"
    if os.path.lexists(dst):
        if same_content(src, dst):  # e.g. a symlink to an identical copy: nothing to keep
            if dst.is_symlink() or not dst.is_dir():
                dst.unlink()
            else:
                shutil.rmtree(dst)
            result = "replaced"
        else:
            result = f"replaced (backup: {backup_skill(dst)})"
    os.rename(tmp, dst)
    return result


@contextmanager
def skill_sources(root):
    """Prepare skill trees for this install. A None source removes the installed skill."""
    switches = host_config.instance_policy()
    policy = switches.load(root)
    allowed = switches.mcp_allowlist(policy)
    vault = switches.vault(policy)
    skills = repo_skills(root)
    disabled = {}
    # Skills use the install allowlist. Runtime install and registration separately
    # validate enabled entries, so a broken server build cannot block skill cleanup.
    with tempfile.TemporaryDirectory() as staging:
        for name in skills.keys() & (MCP_DEPENDENCIES.keys() | VAULT_SKILLS):
            if name in VAULT_SKILLS and not vault["enabled"]:
                disabled[name] = "vault.skill.disable"
            elif allowed is not None and name in MCP_DEPENDENCIES and not (MCP_DEPENDENCIES[name] & allowed):
                disabled[name] = "mcp.skill.disable"
            if name in disabled:
                skills[name] = None
                continue
            src = skills[name]
            raw = (src / "SKILL.md").read_text()
            rendered = raw if allowed is None else mcp_registry.filter_guidance(raw, allowed)
            if name in VAULT_SKILLS:
                rendered = rendered.replace("{VAULT_PATH}", vault["clone_path"]).replace(
                    "{VAULT_REPO}", vault["repo"].split("/")[1])
            if rendered != raw:
                dst = pathlib.Path(staging) / name
                shutil.copytree(src, dst, symlinks=True)
                (dst / "SKILL.md").write_text(rendered)
                skills[name] = dst
        reconcile = VAULT_SKILLS | (MCP_DEPENDENCIES.keys() if allowed is not None else set())
        yield skills, disabled, reconcile


def install(providers, home=None, root=RA_ROOT):
    """Install or remove managed skills. Returns the number of errors."""
    try:
        with skill_sources(root) as (skills, disabled, reconcile):
            return install_targets(skills, providers, home, root, disabled, reconcile)
    except (OSError, ValueError) as e:
        log(f"error: {e}")
        return 1


def install_targets(skills, providers, home, root, disabled, reconcile):
    active = targets(providers, home=home, root=root)
    old = targets(mcp_registry.known_providers(root), home=home, root=root, include_unselectable=True) if reconcile else []
    destinations = dict.fromkeys(active + old)
    errors = 0
    for t in destinations:
        for name, src in skills.items():
            dst = t / name
            if t not in active and name not in reconcile:
                continue
            if (src is None or t not in active) and not os.path.lexists(dst):
                continue
            try:
                r = f"disabled (backup: {backup_skill(dst)})" if src is None else install_one(src, t, name)
            except OSError as e:
                log(f"error: {name} -> {t}: {e}")
                errors += 1
                if src is None:
                    tracing.write_action("agentctl", disabled[name], "error", "skill_remove_failed")
                continue
            if src is None:
                tracing.write_action("agentctl", disabled[name], "ok")
            if r != "unchanged":
                log(f"{name} -> {t / name}: {r}")
    return errors


def status(providers, home=None, root=RA_ROOT):
    lines = []
    with skill_sources(root) as (skills, _, _):
        for name, src in skills.items():
            for t in targets(providers, home=home, root=root):
                dst = t / name
                if src is None:
                    state = "disabled"
                elif not os.path.lexists(dst):
                    state = "missing"
                elif dst.is_dir() and not dst.is_symlink() and same_content(src, dst):
                    state = "ok"
                else:
                    state = "differs (next install replaces it, with a backup)"
                lines.append(f"{name}: {dst} {state}")
    return lines


def main(argv):
    if len(argv) < 1 or argv[0] not in ("install", "status"):
        print("usage: skills.py install|status PROVIDER...", file=sys.stderr)
        return 2
    if argv[0] == "install":
        return 1 if install(argv[1:]) else 0
    try:
        print("\n".join(status(argv[1:])) or "no skills")
    except (OSError, ValueError) as e:
        log(f"error: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

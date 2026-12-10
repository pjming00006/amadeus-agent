"""Shared agent memory: one folder (~/agent-memory) for every agent on the host.

agentctl install (lib/shared-memory.sh) creates the folder, points Claude Code's
autoMemoryDirectory at it and links the shared instructions file. Providers whose
CLI has its own memory feature declare it in provider.sh:

    provider_native_memory() { :; }

and get nothing extra. Every other provider gets memory_section(): the rules and
file format (lib/prompts/agent-memory.md) plus the current MEMORY.md index, read fresh on
each turn by the Telegram bridge and writable dev turns, and at startup by interactive Codex-based sessions.
When shared memory is enabled, read-only reviews and the lean prompt guide point to the index on disk.
"""

from datetime import datetime
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
TEMPLATE = RA_ROOT / "lib/prompts/agent-memory.md"
README = TEMPLATE.with_name("agent-memory-readme.md")
VAULT_TEMPLATE = TEMPLATE.with_name("agent-memory-vault.md")
LEGACY_README_NOTES = re.compile(
    r"It is \*\*not\*\* the owner's personal knowledge base\. Diaries, learning notes, reflections, experiences and\n"
    r"reading notes belong in the owner's separate notes vault \(the `[\w.-]+` Obsidian repo\)\. Memory holds\n"
    r"at most a short pointer to such a note, never the note itself\."
)
INDEX_MAX_CHARS = 12000  # keeps a runaway index from swamping the prompt


def memory_dir():
    """Same default as lib/shared-memory.sh and common.sh's memory_dir."""
    return pathlib.Path(os.environ.get("RA_MEMORY_DIR") or pathlib.Path.home() / "agent-memory")


def render_vault(template, vault):
    return template.replace("{VAULT_REPO}", vault["repo"].split("/")[1]).replace("{VAULT_PATH}", vault["clone_path"])


def reconcile_readme(folder, vault):
    """Refresh the generated notes paragraph while preserving the rest of an existing README."""
    path = folder / "README.md"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        return False
    template = README.read_text()
    fallback = next(p for p in template.split("\n\n") if p.startswith("Keep diaries, learning notes"))
    notes = VAULT_TEMPLATE.read_text().removeprefix("- ").replace("\n  ", "\n").rstrip("\n")
    generated = re.compile(re.escape(notes).replace(re.escape("{VAULT_REPO}"), r"[\w.-]+")
                           .replace(re.escape("{VAULT_PATH}"), r"[^\n`]+"))
    desired = render_vault(notes, vault) if vault["enabled"] else fallback
    # Round-trip arbitrary bytes in the surrounding owner content.
    current = path.read_bytes().decode("utf-8", errors="surrogateescape") if path.exists() else None
    paragraphs = (current if current is not None else template).split("\n\n")
    for i, paragraph in enumerate(paragraphs):
        if paragraph == fallback or generated.fullmatch(paragraph) or LEGACY_README_NOTES.fullmatch(paragraph):
            paragraphs[i] = desired
            break
    updated = "\n\n".join(paragraphs)
    if current == updated:
        return False
    with tempfile.NamedTemporaryFile(mode="wb", dir=folder, delete=False) as output:
        tmp = pathlib.Path(output.name)
        try:
            output.write(updated.encode("utf-8", errors="surrogateescape"))
            output.flush()
            tmp.chmod(0o644 if current is None else stat.S_IMODE(path.stat().st_mode))
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
    return True


def backup_uses_vault(backup, vault, switches):
    if "repo" not in vault:
        return False
    if switches.paths_overlap(backup, vault["clone_path"]):
        return True
    if not (backup / ".git").is_dir():
        return False
    for flags in ([], ["--push"]):
        result = subprocess.run(["git", "remote", "get-url", "--all", *flags, "origin"], cwd=backup,
                                capture_output=True, text=True, check=False)
        if any(switches.matches_github_repo(remote, vault["repo"]) for remote in result.stdout.splitlines()):
            return True
    return False


def native_memory(agent):
    """True when providers/<agent>/provider.sh declares provider_native_memory."""
    from accounts import provider_text

    return re.search(r"^provider_native_memory\(\)", provider_text(agent, RA_ROOT), re.M) is not None


def memory_section(agent, profile=None):
    """Memory instructions for agents without native memory, or "" (native, or no template). An agent with the
    lean prompt profile (lib/prompt_profile.py) gets the short rules without the index (it reads MEMORY.md)."""
    if native_memory(agent):
        return ""
    from host_config import instance_policy

    switches = instance_policy()
    policy = switches.load()
    if not switches.memory(policy)["enabled"]:
        return ""
    import prompt_profile

    vault = switches.vault(policy)
    lean = (profile or prompt_profile.profile(agent)) == "lean"
    try:
        template = (prompt_profile.MEMORY["lean"] if lean else TEMPLATE).read_text()
    except OSError:
        return ""
    notes = ""
    if vault["enabled"]:
        notes = render_vault(VAULT_TEMPLATE.read_text(), vault)
    template = template.replace("{PERSONAL_NOTES}\n", notes)
    if lean:
        return template.replace("{MEMORY_DIR}", str(memory_dir())).replace("{FULL_RULES}", str(TEMPLATE))
    d = memory_dir()
    try:
        index = (d / "MEMORY.md").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        index = ""
    if len(index) > INDEX_MAX_CHARS:
        index = index[:INDEX_MAX_CHARS] + "\n… (index truncated; read the file for the rest)"
    return template.replace("{MEMORY_DIR}", str(d)).replace("{INDEX}", index or "(empty: no memories yet)")


def with_memory(agent, instructions):
    """instructions plus the memory section when the agent needs it."""
    section = memory_section(agent)
    return f"{instructions.rstrip()}\n\n{section}" if section else instructions


def prepare_memory(folder, backup=None):
    """Check the backup destination before touching it and reconcile the live README."""
    from host_config import instance_policy
    from tracing import tracing

    switches = instance_policy()
    tool = "memory-backup" if backup is not None else "agentctl"
    try:
        policy = switches.load()
        memory = switches.memory(policy)
        if not memory["enabled"] or (backup is not None and not memory["backup"]):
            tracing.write_action(tool, "memory_backup.prepare", "refused", "memory_disabled")
            print(f"{tool}: refused: shared memory or its backup is disabled on this install", file=sys.stderr)
            return 3
        vault = switches.vault(policy)
        if "clone_path" in vault and switches.paths_overlap(folder, vault["clone_path"]):
            tracing.write_action(tool, "memory_backup.prepare", "refused", "vault_source")
            print(f"{tool}: refused: the memory folder overlaps the configured personal knowledge vault",
                  file=sys.stderr)
            return 3
        if backup is not None and backup_uses_vault(backup, vault, switches):
            tracing.write_action(tool, "memory_backup.prepare", "refused", "vault_destination")
            print(f"{tool}: refused: the backup destination is the configured personal knowledge vault",
                  file=sys.stderr)
            return 3
        if backup is not None:
            if switches.paths_overlap(folder, backup):
                raise ValueError("The backup checkout overlaps the shared memory folder")
            if "repo" in memory:
                check_backup_clone(backup, memory["repo"])
                check_backup_privacy(memory["repo"])
        if reconcile_readme(folder, vault):
            tracing.write_action(tool, "memory_backup.readme", "ok")
    except (OSError, ValueError, RuntimeError) as exc:
        tracing.write_action(tool, "memory_backup.prepare", "error", "prepare_failed")
        print(f"{tool}: error: {exc}", file=sys.stderr)
        return 1
    return 0


def check_backup_clone(backup, repo):
    if backup.resolve() != backup:
        raise ValueError("The memory backup checkout path must not traverse symlinks")
    git_dir = backup / ".git"
    if not git_dir.is_dir() or git_dir.is_symlink():
        raise ValueError(f"Clone memory.repo with a write deploy key at {backup}")
    for flags in ([], ["--push"]):
        result = subprocess.run(["git", "remote", "get-url", "--all", *flags, "origin"], cwd=backup,
                                capture_output=True, text=True, check=False)
        if result.returncode or result.stdout.lower().splitlines() != [f"git@github.com:{repo.lower()}.git"]:
            raise ValueError("The backup checkout must fetch from and push only to memory.repo")


def check_backup_privacy(repo):
    from host_config import env_file_defaults

    # The service and sudo install check may lack the host name and AWS region.
    env_file_defaults()
    from devjobs.github_auth import GitHubAuth, github_request

    try:
        token = GitHubAuth(repo, note=lambda _: None).token()
        metadata = github_request("GET", f"/repos/{repo}", token) if token else None
    except Exception:  # noqa: BLE001  (SSM, GitHub API, network, or credential error)
        metadata = None
    if not isinstance(metadata, dict) or str(metadata.get("full_name", "")).lower() != repo.lower():
        raise ValueError("Could not verify memory.repo visibility. Give the host GitHub credential read access "
                         "to the repository metadata and check the connection")
    if metadata.get("visibility") != "private" or metadata.get("private") is not True:
        raise ValueError("memory.repo must be a private GitHub repository")


def export_memory(destination):
    """Write a private archive and publish its name only after tar succeeds."""
    from host_config import instance_policy
    from zoneinfo import ZoneInfo

    switches = instance_policy()
    try:
        memory = switches.memory(switches.load())
        if not memory["enabled"]:
            print("agentctl: refused: shared memory is disabled on this install", file=sys.stderr)
            return 3
        source = memory_dir().resolve(strict=True)
        if not source.is_dir() or source == source.parent:
            raise ValueError("The shared memory path must be a directory")
        destination = destination.resolve(strict=True)
        if destination.is_relative_to(source):
            raise ValueError("Choose an export directory outside shared memory")
        timezone = ZoneInfo(memory["timezone"]) if "timezone" in memory else None
        stamp = datetime.now(timezone).strftime("%Y-%m-%d_%H%M%S")
        archive = destination / f"agent-memory-{stamp}.tar.gz"
        with tempfile.NamedTemporaryFile(dir=destination) as output:
            env = os.environ.copy()
            env.pop("TAR_OPTIONS", None)
            result = subprocess.run(
                ["tar", "-czf", "-", "-C", str(source.parent), "--", source.name],
                stdout=output, stderr=subprocess.PIPE, text=True, env=env, check=False,
            )
            # Tar can report skipped entries, such as sockets, with a successful exit code.
            if result.returncode or result.stderr:
                raise ValueError(result.stderr.strip() or "Could not archive shared memory")
            os.link(output.name, archive)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"agentctl: error: {exc}", file=sys.stderr)
        return 1
    print(f"Exported shared memory to {archive}")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(TEMPLATE.parent.parent))
    if sys.argv[1:2] == ["instructions"]:
        print(memory_section(sys.argv[2]))
        sys.exit(0)
    if sys.argv[1:2] == ["export"]:
        sys.exit(export_memory(pathlib.Path(sys.argv[2])))
    sys.exit(prepare_memory(*(pathlib.Path(arg) for arg in sys.argv[1:])))

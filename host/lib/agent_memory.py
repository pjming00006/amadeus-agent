"""Shared agent memory: one folder (~/agent-memory) for every agent on the host.

agentctl install (lib/shared-memory.sh) creates the folder, points Claude Code's
autoMemoryDirectory at it and links the shared instructions file. Providers whose
CLI has its own memory feature declare it in provider.sh:

    provider_native_memory() { :; }

and get nothing extra. Every other provider gets memory_section(): the rules and
file format (lib/prompts/agent-memory.md) plus the current MEMORY.md index, read fresh on
each turn, appended to RA_INSTRUCTIONS by the Telegram bridge and dev jobs (the lean prompt profile:
lib/prompts/agent-memory-lean.md, no index; lib/prompt_profile.py).
"""

import os
import pathlib
import re
import stat
import subprocess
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
    current = path.read_bytes().decode("utf-8") if path.exists() else None
    paragraphs = (current if current is not None else template).split("\n\n")
    for i, paragraph in enumerate(paragraphs):
        if paragraph == fallback or generated.fullmatch(paragraph) or LEGACY_README_NOTES.fullmatch(paragraph):
            paragraphs[i] = desired
            break
    updated = "\n\n".join(paragraphs)
    if current == updated:
        return False
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as output:
        tmp = pathlib.Path(output.name)
        try:
            output.write(updated)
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
    repo = re.escape(vault["repo"])
    url = re.compile(rf"(?:git@github\.com:|ssh://git@github\.com/|https?://(?:[^/@]+@)?github\.com/)"
                     rf"{repo}(?:\.git)?/?", re.I)
    for flags in ([], ["--push"]):
        result = subprocess.run(["git", "remote", "get-url", "--all", *flags, "origin"], cwd=backup,
                                capture_output=True, text=True, check=False)
        if any(url.fullmatch(remote) for remote in result.stdout.splitlines()):
            return True
    return False


def native_memory(agent):
    """True when providers/<agent>/provider.sh declares provider_native_memory."""
    try:
        text = (RA_ROOT / "providers" / agent / "provider.sh").read_text()
    except OSError:
        return False
    return re.search(r"^provider_native_memory\(\)", text, re.M) is not None


def memory_section(agent, profile=None):
    """Memory instructions for agents without native memory, or "" (native, or no template). An agent with the
    lean prompt profile (lib/prompt_profile.py) gets the short rules without the index (it reads MEMORY.md)."""
    if native_memory(agent):
        return ""
    import prompt_profile  # same directory; imported here: host_config isn't needed for native agents
    from host_config import instance_policy

    switches = instance_policy()
    vault = switches.vault(switches.load())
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
        vault = switches.vault(switches.load())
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
        if reconcile_readme(folder, vault):
            tracing.write_action(tool, "memory_backup.readme", "ok")
    except (OSError, ValueError, RuntimeError) as exc:
        tracing.write_action(tool, "memory_backup.prepare", "error", "prepare_failed")
        print(f"{tool}: error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(TEMPLATE.parent.parent))
    sys.exit(prepare_memory(*(pathlib.Path(arg) for arg in sys.argv[1:])))

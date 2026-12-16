"""Which shared agent-memory files a tool call touched, for the tool event's meta (owner decision 2026-12-16).

    meta(paths_read, paths_written)      -> {"memory_files": [...], "memory_op": "read"|"write"} or {}
    for_file_tool(tool_name, tool_input) -> the same for Claude's file tools
    for_command(command)                 -> the same for a shell command line (Claude Bash, Codex exec)

Only basenames of files directly inside the memory folder (agent_memory.memory_dir(), and the folder
behind it if that is a symlink) that match NAME; the folder itself or a glob in it is "*", anything else
in it (a subfolder, an odd name) is "other". Paths elsewhere, command text and content are never kept.
A call that touches no memory file gets {} so its event is unchanged.

Shell: words that resolve into the folder as an absolute path, `~/...` or `$HOME/...` / `${HOME}/...`
count (also after `--opt=`); relative paths, variables and scripts that reach the folder indirectly are
missed (accepted risk, graded followup). The op is "write" when a known writer touches it (a redirection
into the folder, sed/perl -i, tee, the target of cp/install/rsync/ln, mv, rm, touch, truncate, ...), else "read".
"""

import functools
import os
import re

from tracing import tracing as tr

NAME = re.compile(r"[A-Za-z0-9._-]+\.md")
ALL, OTHER = "*", "other"
GLOB_CHARS = set("*?[")
LIMIT = 20  # names per event

READ_TOOLS = {"Read", "NotebookRead", "Grep", "Glob", "LS"}
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
WRITE_REDIRECTS = {">", ">>", ">|", "&>", "&>>", "<>", ">&"}
NO_TARGET = {"<<", "<<-", "<<<"}  # heredoc delimiter, here-string text: never a file
# Programs that change every file argument; programs whose last file argument is the one written.
WRITERS = {"tee", "mv", "rm", "touch", "truncate", "unlink", "chmod", "chown", "shred", "mkdir", "rmdir"}
TARGET_WRITERS = {"cp", "install", "rsync", "ln", "scp"}
IN_PLACE = {"sed", "perl"}
IN_PLACE_OPT = re.compile(r"-[pnlesEr]*i\S*|--in-place(=\S*)?")  # -i, -i.bak, -pi, -ni, --in-place
NOT_FILES = {"cd", "pushd", "popd", "echo", "printf", "export", "local", "set", "unset"}  # name, don't touch, paths


def _never_raises(fn):
    """A failure here must not cost the tool event its other fields: {} instead."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:  # noqa: BLE001
            return {}
    return wrapper


def memory_dirs():
    """The memory folder as configured and the folder it resolves to (normalised, no trailing slash)."""
    try:
        import agent_memory
        d = os.path.normpath(os.path.expanduser(str(agent_memory.memory_dir())))
    except Exception:  # noqa: BLE001 (a trace never breaks a call)
        return ()
    return tuple(dict.fromkeys(p for p in (d, os.path.realpath(d)) if p and p != "/"))


def _expand(word, home):
    if word == "~" or word.startswith("~/"):
        return home + word[1:]
    for var in ("$HOME", "${HOME}"):
        if word == var or word.startswith(var + "/"):
            return home + word[len(var):]
    return word


def classify(path, dirs, home=None):
    """"name.md", "*", "other" for a path in a memory folder, else None (relative paths: None)."""
    if not isinstance(path, str) or not path or not dirs:
        return None
    home = home if home is not None else os.path.expanduser("~")
    path = _expand(path, home)
    if not path.startswith("/"):
        return None
    norm = os.path.normpath(path)
    for d in dirs:
        if norm == d:
            return ALL
        if norm.startswith(d + "/"):
            rest = norm[len(d) + 1:]
            if "/" in rest:
                return OTHER
            if GLOB_CHARS & set(rest):
                return ALL
            return rest if NAME.fullmatch(rest) else OTHER
    return None


def meta(read=(), written=()):
    """{"memory_files", "memory_op"} from the classified names (None entries ignored), or {}."""
    r = {n for n in read if n}
    w = {n for n in written if n}
    if not r and not w:
        return {}
    return {"memory_files": sorted(r | w)[:LIMIT], "memory_op": "write" if w else "read"}


@_never_raises
def for_file_tool(tool_name, tool_input):
    """Claude's Read/Edit/Write/MultiEdit/NotebookEdit (file_path, notebook_path) and Grep/Glob/LS (path;
    a Glob pattern that is itself an absolute path in the folder counts as its glob)."""
    if tool_name not in READ_TOOLS | WRITE_TOOLS or not isinstance(tool_input, dict):
        return {}
    dirs = memory_dirs()
    names = [classify(tool_input.get(k), dirs) for k in ("file_path", "notebook_path", "path")]
    if tool_name == "Glob":
        names.append(classify(tool_input.get("pattern"), dirs))
    return meta(written=names) if tool_name in WRITE_TOOLS else meta(read=names)


def _candidates(word):
    """The word, and what follows `=` in `--opt=value` / `of=value`."""
    yield word
    if "=" in word:
        yield word.split("=", 1)[1]


def _is_option(word):
    """A command-line option such as -c or --in-place (a leading dash)."""
    return word[:1] == "-"


def _segment(words, redirects, dirs, home, read, written, depth):
    i = 0
    while i < len(words) and ((not words[i][1] and words[i][0] in tr.KEYWORDS) or tr.ASSIGNMENT.match(words[i][0])):
        i += 1
    args = [w for w, _ in words[i:]]
    for op, target in redirects:
        (written if op in WRITE_REDIRECTS else read).add(classify(target, dirs, home))
    while args:
        base = args[0].rpartition("/")[2]
        if base in tr.WRAPPERS:
            rest = tr._unwrap(base, args[1:])
            if rest is None:
                break
            args = rest
            continue
        break
    if not args:
        return
    base, rest = args[0].rpartition("/")[2], args[1:]
    if base in tr.SHELLS and depth < 2:
        for j, a in enumerate(rest):
            if not _is_option(a) or a[:2] == "--" or a == "-":
                break
            if "c" in a[1:] and j + 1 < len(rest):
                _command(rest[j + 1], dirs, home, read, written, depth + 1)
                return
    if base in NOT_FILES:
        return
    hits = [(k, n) for k, a in enumerate(rest) for n in {classify(c, dirs, home) for c in _candidates(a)} if n]
    if not hits:
        return
    files = [k for k, a in enumerate(rest) if not _is_option(a)]
    in_place = base in IN_PLACE and any(IN_PLACE_OPT.fullmatch(a) for a in rest)
    for k, n in hits:
        if base in WRITERS or in_place or (base in TARGET_WRITERS and files and k == files[-1]):
            written.add(n)
        else:
            read.add(n)


def _command(command, dirs, home, read, written, depth=0):
    try:
        toks = tr._scan(command)
    except tr._Unparsable:
        return  # fail closed: no names from text we can't parse
    words, redirects, pending = [], [], None
    for t in toks + [("op", ";")]:
        if t[0] == "op":
            if t[1] in tr.SEPARATORS or t[1] == ";":
                _segment(words, redirects, dirs, home, read, written, depth)
                words, redirects, pending = [], [], None
            else:  # a redirection: its target is the next word
                pending = "skip" if t[1] in NO_TARGET else t[1]
            continue
        if pending:
            if pending != "skip":
                redirects.append((pending, t[1]))
            pending = None
            continue
        words.append((t[1], t[2]))


@_never_raises
def for_command(command):
    """memory meta of a shell command line, {} if it names no memory file."""
    if not isinstance(command, str) or not command.strip():
        return {}
    dirs = memory_dirs()
    if not dirs:
        return {}
    read, written = set(), set()
    _command(command, dirs, os.path.expanduser("~"), read, written)
    return meta(read, written)


@_never_raises
def for_paths(paths, write=True):
    """memory meta of a list of file paths (Codex file_change items)."""
    dirs = memory_dirs()
    names = [classify(p, dirs) for p in paths or ()]
    return meta(written=names) if write else meta(read=names)

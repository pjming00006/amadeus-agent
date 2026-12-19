#!/usr/bin/env python3
"""The local provider's custom model provider in its account's Codex config.toml
(docs/architecture/local-provider.md):

    # remote-agent model gateway (host/providers/local; changes are overwritten)
    [model_providers.ra-gateway]
    name = "remote-agent model gateway"
    base_url = "http://127.0.0.1:39200/v1"         # the client file's base_url (loopback only)
    env_key = "RA_GATEWAY_API_KEY"                 # the key comes from the environment, never this file
    wire_api = "responses"                         # the only one Codex 0.173 accepts ("chat" is refused)
    env_http_headers = { "x-ra-trace-id" = "RA_TRACE_ID" }   # the turn's trace id on every model call
    request_max_retries = 1                        # a gateway that's down falls back fast instead of
    stream_max_retries = 1                         #   retrying for minutes

  python3 -I gateway_config.py CONFIG_TOML BASE_URL
  python3 -I gateway_config.py --inline BASE_URL  (one -c value for runs that ignore config.toml)

provider_chat picks it per run (-c model_provider="ra-gateway", -m <alias>), so the alias can change between
turns without touching the file. Only our table is rewritten; every other line stays,
including the MCP tables providers/local/mcp.py writes; ours stays where it was (else goes at the end). Ours: the marked table, or a same-named one without
the marker whose name is ours (an older MCP sync dropped the marker); every copy of it is replaced by one, so
a file that a second copy broke is repaired. A same-named table with another name is the owner's: nothing is
written (exit 1). The result is parsed and checked before it replaces the file: exactly the old file with our
table replaced. A symlinked file (another account's, lib/common.sh share_into) is
written through. Stdlib only.
"""

import json
import os
import pathlib
import re
import sys
import tempfile
import tomllib

PROVIDER_ID = "ra-gateway"
MARK = "# remote-agent model gateway (host/providers/local; changes are overwritten)"
HEADER_RE = re.compile(r"^\s*\[\[?\s*([^\]\[]+?)\s*\]\]?\s*(#.*)?$")
KEY_RE = re.compile(r"^[A-Za-z0-9_-]+\s*=")
NAME_RE = re.compile(r'name\s*=\s*"remote-agent model gateway"')
BASE_URL_RE = re.compile(r"^http://(127\.0\.0\.1|localhost):[0-9]{1,5}/v1$")


class ConfigError(Exception):
    pass


def provider(base_url):
    """Our table as a dict (what tomllib reads back)."""
    if not BASE_URL_RE.fullmatch(base_url or ""):
        raise ConfigError(f"base_url must be http://127.0.0.1:<port>/v1, got {base_url!r}")
    return {"name": "remote-agent model gateway", "base_url": base_url, "env_key": "RA_GATEWAY_API_KEY",
            "wire_api": "responses", "env_http_headers": {"x-ra-trace-id": "RA_TRACE_ID"},
            "request_max_retries": 1, "stream_max_retries": 1}


def val(v):
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{json.dumps(k)} = {val(x)}" for k, x in v.items()) + " }"
    return str(v) if isinstance(v, int) else json.dumps(v)  # a JSON string is a valid TOML string


def table(base_url):
    return "\n".join([MARK, f"[model_providers.{PROVIDER_ID}]"]
                     + [f"{k} = {val(v)}" for k, v in provider(base_url).items()])


def ours_at(lines, i):
    """(start, end) of our table if one starts at line i, else None: the marker + header, or the header alone
    when the table's name is ours (the marker lost, e.g. by an older MCP sync that dropped comments)."""
    marked = lines[i].strip() == MARK and i + 1 < len(lines)
    h = i + 1 if marked else i
    header = HEADER_RE.match(lines[h]) if h < len(lines) else None
    if not header or lines[h].lstrip().startswith("#"):
        return None
    if header.group(1).replace(" ", "").replace('"', "") != f"model_providers.{PROVIDER_ID}":
        return None
    end = h + 1
    while end < len(lines) and KEY_RE.match(lines[end]):
        end += 1
    if not marked and not any(NAME_RE.fullmatch(ln.strip()) for ln in lines[h + 1:end]):
        return None  # the owner's own table of that name
    return i, end


def strip_ours(lines):
    """(lines without our tables, index in them where the first one was or None). Every copy goes, so a
    duplicate is repaired."""
    out, at, i = [], None, 0
    while i < len(lines):
        span = ours_at(lines, i)
        if span:
            at = len(out) if at is None else at
            i = span[1]
            continue
        out.append(lines[i])
        i += 1
    return out, at


def place(rest, at, tbl):
    """Our table where it was (no churn between this and the MCP sync), else at the end, one blank line apart."""
    if at is None:
        at = len(rest)
    head, tail = rest[:at], rest[at:]
    while head and not head[-1].strip():
        head.pop()
    while tail and not tail[0].strip():
        tail.pop(0)
    lines = head + ([""] if head else []) + tbl + ([""] if tail else []) + tail
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines) + "\n"


def without_ours(parsed):
    parsed = dict(parsed)
    mp = dict(parsed.get("model_providers") or {})
    mp.pop(PROVIDER_ID, None)
    if mp:
        parsed["model_providers"] = mp
    else:
        parsed.pop("model_providers", None)
    return parsed


def render(text, base_url):
    """The new file text for old text. ConfigError when it can't be done safely."""
    want = provider(base_url)
    rest, at = strip_ours(text.splitlines())
    try:
        before = tomllib.loads("\n".join(rest))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"config.toml doesn't parse ({e})") from None
    if PROVIDER_ID in (before.get("model_providers") or {}):
        raise ConfigError(f"config.toml has its own [model_providers.{PROVIDER_ID}] (not ours): left alone")
    new = place(rest, at, table(base_url).splitlines())
    try:
        parsed = tomllib.loads(new)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"the new config.toml wouldn't parse ({e})") from None
    if (parsed.get("model_providers") or {}).get(PROVIDER_ID) != want or without_ours(parsed) != without_ours(before):
        raise ConfigError("the new config.toml didn't check out: left alone")
    try:
        old = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        old = None  # only our own tables broke it (a second copy): repaired by keeping one
    if old is not None and without_ours(old) != without_ours(before):
        raise ConfigError("the new config.toml didn't check out: left alone")
    return new


def write(path, base_url):
    """Writes the table into path if it differs. -> True when the file changed."""
    path = pathlib.Path(path)
    target = path.resolve() if path.is_symlink() else path
    try:
        text = target.read_text()
    except FileNotFoundError:
        text = ""
    new = render(text, base_url)
    if new == text:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".config.toml.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(new)
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except BaseException:
        pathlib.Path(tmp).unlink(missing_ok=True)
        raise
    return True


def main(argv):
    if len(argv) != 2:
        print("usage: gateway_config.py CONFIG_TOML BASE_URL", file=sys.stderr)
        return 2
    try:
        if argv[0] == "--inline":
            print(f"model_providers.{PROVIDER_ID}={val(provider(argv[1]))}")
        else:
            write(argv[0], argv[1])
    except (ConfigError, OSError) as e:
        print(f"local: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

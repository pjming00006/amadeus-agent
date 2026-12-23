"""The action event of one root-tool run (docs/ARCHITECTURE.md "Tracing"): metadata only.

Every root tool notes its action with trace() and main() appends it with trace_write(). The tools run as root
with `python3 -I`, so this is a copy of host/lib/tracing/tracing.py's event shape, not an import of it. Written by root
to TRACE_DIR (root:root 0755, files 0644: the agent can read them, not forge or delete them). RA_TRACE_ID
comes through sudo (env_keep in agentctl's sudoers) and only correlates (the agent could set any id); missing
or malformed -> null. Never content: no bodies, subjects, file names or full addresses. A write failure only
warns. TRACE_DIR is a constant: root never takes its log location from the environment.
"""

import datetime
import json
import os
import re
import sys

from ra_common import owner_tz
from ra_common.activity_event import valid_trace_id

TRACE_DIR = "/srv/agent/traces/actions"
_INHERIT_TRACE_ID = object()
TRACE_TZ = owner_tz.DEFAULT_TZ  # the fallback zone; day files use owner_tz.cached()
TRACE = {}  # this run's action: {"action", "outcome", "reason", "meta"}; main() writes it
# Coarse reason codes for refusals/errors, matched on the (never logged) message after paths, quoted values
# and addresses are blanked (so a file or address can't steer the code); first match wins.
TRACE_REASONS = (("read_only_turn", r"investigates a failed dev job"),  # ra_common.turn
                 ("followup_chain", r"no chains"),  # ra_common.signed
                 ("untrusted_turn", r"can't be proposed from a turn"),  # ra-routes
                 ("not_bridge", r"only the chat bridge|only the dev-job runner"),  # ra-turn
                 ("detached", r"detached from its chat turn"),  # ra-turn
                 ("daily_cap", r"daily cap"), ("box_stopping", r"still stopping"),  # ra-gpu
                 ("unsigned", r"no root signature|no signed copy|changed after it was queued|already ran"),  # signed
                 ("not_root", r"needs root"),
                 ("not_setup", r"is missing|--setup|approval-key|no owner address|is empty: the owner|"
                               r"gpu_model_enabled is false"),
                 ("not_owner", r"only for the owner"),
                 ("blocked_file", r"\(executables, scripts\)|an executable or script|looks like a secret|"
                                  r"files under .* are never|blocked"),
                 ("rate_limit", r"rate limit|already waiting"),
                 ("approval", r"signature|expired|already (applied|approved)|isn't pending|doesn't match|\btaps?\b"),
                 ("attachment", r"\battach"), ("recipient", r"\baddress|recipient|allowlist"),
                 ("subject", r"\bsubject\b"), ("body", r"\bbody\b"), ("not_verified", r"\bverified\b"),
                 ("too_large", r"larger than|too long|too large|at most"),
                 ("not_found", r"not found|no such|isn't a|no file|doesn't exist"),
                 ("network", r"can't reach|couldn't reach|timed out"), ("api", r"failed \(|refused it|didn't take"))
TRACE_BLANK = re.compile(r"(?<!\w)'[^'\n]*'(?!\w)|\"[^\"\n]*\"|(?<![\w-])/[^\s:;,)]+|\S+@\S+")
TRACE_DOMAIN = re.compile(r"(?=.{1,100}$)[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")


def trace(action=None, outcome=None, reason=None, **meta):
    """Note this run's action (later calls refine it); meta: counts, sizes, domains, ids only."""
    if action:
        TRACE["action"] = action
    if outcome:
        TRACE["outcome"] = outcome
    if reason:
        TRACE["reason"] = reason
    TRACE.setdefault("meta", {}).update(meta)


def current_trace_id():
    return valid_trace_id(os.environ.get("RA_TRACE_ID"))


def link_request_trace(request):
    """Link a root tool's execution to the persisted proposal after checking the request."""
    trace(request_id=request["id"], origin_trace_id=valid_trace_id(request.get("origin_trace_id")))


def trace_domains(addrs):
    """Recipient domains that look like hostnames (anything else, e.g. unvalidated input, is dropped)."""
    out = {a.rsplit("@", 1)[-1].lower() for a in addrs if isinstance(a, str) and "@" in a}
    return sorted(d for d in out if TRACE_DOMAIN.fullmatch(d))


def trace_ext(name):
    ext = os.path.splitext(name or "")[1].lower()
    return ext if re.fullmatch(r"\.[a-z0-9]{1,8}", ext) else None


def trace_reason(error):
    code = getattr(error, "trace_code", None)  # a refusal with its own fixed code (signed.ExtendRefused)
    if isinstance(code, str) and re.fullmatch(r"[a-z][a-z_]{0,39}", code):
        return code
    text = TRACE_BLANK.sub(" ", str(error)).lower()
    return next((code for code, pat in TRACE_REASONS if re.search(pat, text)), type(error).__name__.lower())


def trace_write(tool, code=0, error=None, *, action=None, outcome=None, meta=None, reason=None,
                trace_id=_INHERIT_TRACE_ID):
    """Append one action event. An explicit trace_id (even None) replaces the caller's environment."""
    try:
        event_data = TRACE if action is None else {"action": action, "outcome": outcome, "meta": meta, "reason": reason}
        if not event_data.get("action"):
            return
        outcome = event_data.get("outcome") or "ok"
        if code:
            outcome = "refused" if code == 3 else "error"
        reason = trace_reason(error) if error is not None else event_data.get("reason")
        try:
            import zoneinfo
            now = datetime.datetime.now(zoneinfo.ZoneInfo(owner_tz.cached()))
        except Exception:  # noqa: BLE001
            now = datetime.datetime.now().astimezone()
        event = {"v": 1, "ts": now.isoformat(timespec="milliseconds"),
                 "trace_id": current_trace_id() if trace_id is _INHERIT_TRACE_ID else valid_trace_id(trace_id),
                 "type": "action", "writer": "root",
                 "tool": tool, "action": event_data["action"], "outcome": outcome, "reason": reason,
                 "meta": event_data.get("meta") or {}}
        line = (json.dumps(event, ensure_ascii=True, separators=(",", ":"), default=str) + "\n").encode()
        if not os.path.isdir(TRACE_DIR):
            os.makedirs(TRACE_DIR, 0o755, exist_ok=True)
            os.chmod(TRACE_DIR, 0o755)
        fd = os.open(os.path.join(TRACE_DIR, f"{now:%Y-%m-%d}.jsonl"),
                     os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
        try:
            os.fchmod(fd, 0o644)  # whatever the caller's umask (sudo merges it in): the agent must read it
            os.write(fd, line)
        finally:
            os.close(fd)
    except Exception as e:  # noqa: BLE001 (tracing must never change what the tool did or its exit code)
        print(f"{tool}: warning: couldn't write the trace event ({e.__class__.__name__}: {e})", file=sys.stderr)

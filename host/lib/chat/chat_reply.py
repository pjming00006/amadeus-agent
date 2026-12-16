"""What the bridge makes of a provider_chat reply (host/lib/chat/turn_core.py re-exports these).

parse_reply: provider_chat's JSON line (or raw output when the CLI failed early) -> (session id,
reply text without echoed chat metadata, limit or None). limit: {"resets"} for a usage limit, or
{"resets": None, "unavailable": "<plain reason>"} when the provider couldn't reach its model (provider_chat's
"unavailable", e.g. providers/local: the gateway is off or the GPU box didn't start). Both go to the
fallback; an unavailable one in a chat without asking (lib/chat/turn_core.py chat_turn).

Owner chat turns run the provider with RA_REPLY_TEXTS=1, so a successful line also has "texts", every assistant
message of the turn in order; the reply is all of them (joined_reply), not only the final one. Other turns
(tasks, follow-ups, mail, decisions, dev jobs) don't ask for "texts" and keep the final message only.

NO_UPDATE: a scheduled run (task or agent-tasks follow-up) whose whole reply is NO_UPDATE has
nothing worth telling the owner; the bridge logs it and sends nothing (lib/prompts/agent-tasks.md).
"""

import json
import re

# The provider_chat replay contract. Capability refusals also use it at bridge preflight.
SAFE_RETRY_REASONS = ("quota", "auth", "capacity", "provider_preflight", "start_failed",
                      "missing_reasoning_control", "model_refused")

NOW_LINE = re.compile(
    r"\A(?:\s*(?:\[(?:Now|Chat): [^\n]*\]|\[Context: ~\d+K tokens per call\])[ \t]*(?:\n|\Z))+"
)


def usage_limit(text):
    """Extract a provider usage-limit signal from raw CLI error output.

    Some CLI versions put limit errors on stderr or fail before emitting their JSON result.
    Keep the patterns specific enough that normal assistant text mentioning a limit is ignored.
    """
    text = str(text or "")
    hit = re.search(
        r"(?:you['’]ve|you have)\s+(?:hit|reached)\s+your\s+(?:[\w-]+\s+){0,2}limit"
        r"|(?:usage|rate)\s+limit\s+(?:has\s+been\s+)?(?:reached|exceeded)",
        text, re.I,
    )
    if not hit:
        return None
    resets = None
    m = re.search(r"\b(?:resets?|try again)\s+(?:at\s+)?([^\n.]+)", text[hit.start():], re.I)
    if m:
        resets = m.group(1).strip().rstrip(" ,;") or None
    return {"resets": resets}


def joined_reply(final, texts):
    """The reply of a turn whose provider line has "texts": the non-empty texts in order, a blank line between
    them, without repeating a text right after itself. The final message is always last: added unless it is the
    last text or the whole joined body already (compared with whitespace collapsed, as a provider may join a
    message's text blocks differently). No texts: the final message alone."""
    final = final or ""
    body = []
    for t in texts if isinstance(texts, list) else ():
        if isinstance(t, str) and t.strip() and (not body or body[-1].strip() != t.strip()):
            body.append(t.strip("\n"))
    if not body:
        return final

    def flat(s):
        return " ".join(s.split())
    if flat(final) and flat(final) not in (flat(body[-1]), flat("\n\n".join(body))):
        body.append(final.strip("\n"))
    return "\n\n".join(body)


def parse_reply(agent, returncode, stdout, stderr):
    lines = [ln for ln in stdout.strip().splitlines() if ln.startswith("{")]
    raw = "\n".join(part for part in (stdout, stderr) if part)
    if not lines:
        tail = (stderr or stdout).strip()[-800:]
        return None, f"{agent} failed (exit {returncode}):\n{tail}", usage_limit(raw)
    try:
        out = json.loads(lines[-1])
    except (TypeError, ValueError):
        tail = raw.strip()[-800:]
        return None, f"{agent} returned invalid JSON (exit {returncode}):\n{tail}", usage_limit(raw)
    limit = {"resets": out.get("resets")} if out.get("limited") else None
    if limit is None and out.get("unavailable"):
        limit = {"resets": None, "unavailable": " ".join(str(out["unavailable"]).split())[:200]}
    if limit is None and out.get("error"):
        limit = usage_limit(out["error"])
    # Ordinary limit detection also accepts stderr. Replay requires the adapter's one complete
    # structured reply and a normal wrapper exit.
    if (limit is not None and out.get("error") and returncode in (0, 1)
            and len(stdout.strip().splitlines()) == 1 and out.get("safe_retry") in SAFE_RETRY_REASONS):
        limit["safe_retry"] = out["safe_retry"]
    if out.get("error"):
        return out.get("session_id"), f"{agent} error: {out['error']}", limit
    text = joined_reply(out.get("text"), out["texts"]) if "texts" in out else out.get("text")
    return out.get("session_id"), NOW_LINE.sub("", text or "", count=1), limit


def unavailable_before_dispatch(agent, why, ordered, reason="provider_preflight"):
    limit = {"resets": None, "unavailable": why}
    if ordered:
        limit["safe_retry"] = reason
    return None, f"{agent} error: {agent} isn't available: {why}", limit


def start_failure(agent, error, unattended, interactive_fallback):
    """A launch failed before the caller could write the prompt."""
    if unattended or interactive_fallback:
        reason = "start_failed" if unattended else "provider_preflight"
        reply = unavailable_before_dispatch(agent, "the provider couldn't start", True, reason=reason)
        return reply, "error", "start_failed" if unattended else "unavailable", ""
    return (None, f"{agent} couldn't start: {error}", None), "error", "start_failed", ""


def limit_note(agent, limit):
    if (limit or {}).get("safe_retry") == "model_refused":
        return f"{agent} · {limit['unavailable']}"
    if (limit or {}).get("unavailable"):
        return f"{agent} isn't available ({limit['unavailable']})"
    resets = (limit or {}).get("resets")
    return f"{agent} hit its usage limit{f' (resets {resets})' if resets else ''}"


def model_refusal(model):
    return f"This account can't use model {model}. Change or retire the profile."


def profile_error(profile, reason, model=None):
    """Turn a launch or runtime error into a notice without exposing raw adapter output."""
    why = {
        "timeout": "The reply took too long and was stopped.",
        "start_failed": "The profile could not start.",
        "cancellation_unverified": "The previous attempt's cancellation could not be verified.",
        "model_refused": model_refusal(model),
    }.get(reason, "The profile could not complete the reply.")
    from chat.notice_format import notice

    return notice("❌ Reply failed", ("Profile", profile), ("Reason", why))


NO_UPDATE = "NO_UPDATE"


def no_update(reply):
    """A scheduled run's "nothing worth telling": the whole reply is NO_UPDATE (spaces, backticks,
    a trailing period allowed). Error replies ("<agent> error: ...") never match."""
    return (reply or "").strip().strip("`*").strip().rstrip(".") == NO_UPDATE

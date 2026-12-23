"""What the bridge makes of a provider_chat reply (host/lib/chat/turn_core.py re-exports these).

parse_reply: provider_chat's JSON line (or raw output when the CLI failed early) -> (session id,
reply text without echoed chat metadata, limit or None). limit: {"resets"} for a usage limit, or
{"resets": None, "unavailable": "<plain reason>"} when the provider couldn't reach its model (provider_chat's
"unavailable", e.g. providers/local: the gateway is off or the GPU box didn't start). Both go to the
fallback; an unavailable one in a chat without asking (lib/chat/turn_core.py chat_turn).

Owner chat turns run the provider with RA_REPLY_TEXTS=1, so a successful line also has "texts", every assistant
message of the turn in order. The reply is structured (Reply): the final answer, plus the earlier messages that
add something (the process); the channel shows the process collapsed, or joined before the final
(turn_channel.TurnChannel.send_answer). Other turns (tasks, follow-ups, mail, decisions, dev jobs) don't ask for
"texts" and keep the final message only.

NO_UPDATE: a scheduled run (task or agent-tasks follow-up) whose whole reply is NO_UPDATE has
nothing worth telling the owner; the bridge logs it and sends nothing (lib/prompts/agent-tasks.md).
"""

import difflib
import html
import json
import re
import unicodedata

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


class Reply(str):
    """An owner chat turn's reply (provider_chat line with "texts"). Its string value is the joined text a channel
    without a collapsible block sends (the kept process texts, then the final answer, a blank line between);
    final: the turn's final answer, always shown in full; process: the earlier assistant messages kept, oldest
    first; stats: counts for the reply event (reply_event)."""

    def __new__(cls, final, process=(), stats=None):
        self = super().__new__(cls, "\n\n".join([*process, final]))
        self.final, self.process, self.stats = final, tuple(process), dict(stats or {})
        return self

    def __reduce__(self):
        return Reply, (self.final, self.process, self.stats)


SIMILAR = 0.9  # a process text this similar to the final (difflib ratio) is a draft of it
INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u2060\ufeff\ufffd]")
MARKUP_TAG = re.compile(r"</?[A-Za-z][^<>]*>")
MD_LINK = re.compile(r"!?\[([^\[\]\n]*)\]\([^()\s]*\)")
MD_LIST = re.compile(r"^\s*(?:[-*+\u2022]|\d+[.)])\s+", re.M)
MD_MARKS = re.compile(r"[*_~`#>|]")
LOOSE_SPACE = re.compile(r" (?=[^0-9A-Za-z ])|(?<=[^0-9A-Za-z ]) ")  # next to CJK or punctuation: layout only
# What NFKC leaves: CJK punctuation and curly quotes, as their ASCII counterparts.
PUNCT = str.maketrans({"\u3002": ".", "\u3001": ",", "\u300c": '"', "\u300d": '"', "\u300e": '"',
                       "\u300f": '"', "\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'",
                       "\u2014": "-", "\u2013": "-", "\u3010": "[", "\u3011": "]"})


def normalized(text):
    """A text as compared for dedupe: no Markdown or HTML markup, full-width punctuation as half-width, no
    zero-width or replacement characters, whitespace collapsed (and none next to CJK or punctuation)."""
    text = unicodedata.normalize("NFKC", text or "")
    text = INVISIBLE.sub("", text)
    text = html.unescape(MARKUP_TAG.sub("", text))
    text = MD_LIST.sub("", MD_LINK.sub(r"\1", text))
    text = MD_MARKS.sub("", text).translate(PUNCT)
    return LOOSE_SPACE.sub("", " ".join(text.split()))


def drop_rule(text, final):
    """Why a process text (both normalized) adds nothing to the final: "equal", "contained", "similar", or None."""
    if text == final:
        return "equal"
    if text in final:  # also an empty one (markup only)
        return "contained"
    match = difflib.SequenceMatcher(None, text, final, autojunk=False)
    if match.real_quick_ratio() >= SIMILAR and match.quick_ratio() >= SIMILAR and match.ratio() >= SIMILAR:
        return "similar"
    return None


def repaired(final, last):
    """The final message as the turn's last assistant text has it, when the final differs from it only where it
    has U+FFFD replacement characters. A CLI can cut a multi-byte character when it builds its result text (the
    claude "result" of 2026-12-16: three U+FFFD for one CJK character), which made the final look like a new text."""
    if "\ufffd" not in final or "\ufffd" in last:
        return None
    pattern = "".join(f"(?:.{{1,{len(piece)}}}?)" if piece.startswith("\ufffd") else re.escape(piece)
                      for piece in re.split("(\ufffd+)", final.strip()) if piece)
    return last if re.fullmatch(pattern, last.strip(), re.S) else None


def structured(final, texts):
    """The reply of a turn whose provider line has "texts" -> Reply, or the final text alone (str) when there are no
    texts. The final answer is the result's text (or the last text when the result has none, or a broken copy of
    it: repaired); the process is the earlier non-empty texts, in order, without the ones that add nothing: equal
    to, contained in or similar to the final once normalized, or a repeat of the text before."""
    final = final or ""
    texts = [t.strip("\n") for t in (texts if isinstance(texts, list) else ()) if isinstance(t, str) and t.strip()]
    if not texts:
        return final
    stats = dict.fromkeys(("process_kept", "process_dropped_equal", "process_dropped_contained",
                           "process_dropped_similar", "process_dropped_repeat", "process_chars"), 0)
    if not final.strip():
        final = texts[-1]
    elif (fixed := repaired(final, texts[-1])) is not None:
        final, stats["final_repaired"] = fixed, 1
    final = final.strip("\n")
    if " ".join(texts[-1].split()) == " ".join(final.split()):
        texts.pop()  # the final message itself
    target, process, previous = normalized(final), [], None
    for text in texts:
        if previous is not None and previous.strip() == text.strip():
            stats["process_dropped_repeat"] += 1
            continue
        previous = text
        rule = drop_rule(normalized(text), target)
        if rule:
            stats[f"process_dropped_{rule}"] += 1
        else:
            process.append(text)
    stats["process_kept"], stats["process_chars"] = len(process), sum(len(t) for t in process)
    return Reply(final, process, stats)


def joined_reply(final, texts):
    """structured() as one text: what a channel without a collapsible block sends."""
    return str(structured(final, texts))


def reply_event(trace_id, reply, *, truncated=False):
    """The bridge.reply action of an owner chat turn with earlier messages (kept or dropped) or a repaired final:
    counts only, never text. truncated: the channel showed only the newest part of the process."""
    stats = getattr(reply, "stats", None)
    if not stats or not any(v for k, v in stats.items() if k != "process_chars"):
        return
    from tracing import tracing

    tracing.write_action("bridge", "bridge.reply", "ok", None, trace_id, **stats,
                         process_truncated=bool(truncated) and bool(reply.process))


PROCESS_CAP = 1500  # characters of earlier messages a collapsible block shows (the newest part)


def capped_process(texts, limit=PROCESS_CAP):
    """The process texts as one Markdown text of about `limit` characters at most -> (text, cut). A cut keeps the
    newest part, from a line start when one is near. A cut inside a ``` block (an odd number of fence lines kept)
    starts after the first fence line, so the rest isn't shown inside out."""
    body = "\n\n".join(texts)
    if len(body) <= limit:
        return body, False
    tail = body[-limit:]
    line = tail.find("\n")
    if 0 <= line < limit // 3:
        tail = tail[line + 1:]
    lines = tail.split("\n")
    fences = [i for i, ln in enumerate(lines) if ln.lstrip().startswith("```")]
    if len(fences) % 2:
        tail = "\n".join(lines[fences[0] + 1:])
    return tail.strip("\n"), True


def final_text(stdout):
    """The provider's final text exactly as its last JSON line has it (before parse_reply's display cleanup, such as
    dropping echoed metadata lines), or None. For replies whose first line is a protocol (pr_sub_turns EXTEND_LOOP)."""
    lines = [ln for ln in (stdout or "").strip().splitlines() if ln.startswith("{")]
    try:
        out = json.loads(lines[-1]) if lines else None
    except (TypeError, ValueError):
        return None
    return out.get("text") if isinstance(out, dict) and isinstance(out.get("text"), str) else None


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
    if "texts" in out:
        texts = out["texts"] if isinstance(out["texts"], list) else []
        if texts and isinstance(texts[0], str):  # the echoed chat metadata is at the start of the first message
            texts = [NOW_LINE.sub("", texts[0], count=1), *texts[1:]]
        final = NOW_LINE.sub("", out.get("text") or "", count=1)
        recovery = out.get("recovery")
        # Only supply a missing last text if structured() will consume it as
        # the answer. An unrelated damaged result must never expand history.
        if (isinstance(recovery, str) and recovery.strip() and (not texts or texts[-1] != recovery)
                and (not final.strip() or repaired(final, recovery) is not None)):
            texts.append(recovery)
        return out.get("session_id"), structured(final, texts), limit
    return out.get("session_id"), NOW_LINE.sub("", out.get("text") or "", count=1), limit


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

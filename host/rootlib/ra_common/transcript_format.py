"""Shared transcript format for the writer and local readers."""

import datetime
import json

from ra_common import transcript_scrub

INPUT_BYTES = 2 * 1024 * 1024
RECORD_BYTES = 256 * 1024
TRUNCATED = "\n[truncated]"
TEXT_FIELDS = ("user_text", "reply_text")
KINDS = ("chat", "task", "followup", "mail", "jobfail", "decision", "prsub")  # a record's turn kind


def parse(line):
    """A store line -> the record with "at" (aware UTC datetime), or None when it isn't a usable record."""
    try:
        r = json.loads(line)
    except ValueError:
        return None
    if not isinstance(r, dict):
        return None
    if not all(isinstance(r.get(k), str) for k in ("ts", "chat_id", "kind", "user_text", "reply_text")):
        return None
    try:
        r["at"] = datetime.datetime.strptime(r["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None
    return r


def encode(record):
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()


def scrub_text(record):
    """Scrub the text fields in place -> the number of redactions."""
    total = 0
    for key in TEXT_FIELDS:
        record[key], n = transcript_scrub.scrub_counted(record[key])
        total += n
    return total


def truncate(text, budget):
    """Largest prefix that fits the JSON string budget, followed by a marker."""
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if len(encode(text[:mid] + TRUNCATED)) - 2 <= budget:
            low = mid
        else:
            high = mid - 1
    return text[:low] + TRUNCATED


def capped(record):
    """Encode a scrubbed record within the line limit, including space for the trailing newline."""
    payload = encode(record)
    if len(payload) < RECORD_BYTES:
        return payload
    lengths = {key: len(encode(record[key])) - 2 for key in TEXT_FIELDS}
    budget = RECORD_BYTES - len(payload) - 1 + sum(lengths.values())
    if budget < 2 * len(encode(TRUNCATED)):
        raise ValueError("Transcript metadata is too large.")
    out = record.copy()
    first, second = sorted(TEXT_FIELDS, key=lengths.__getitem__)
    first_budget = min(lengths[first], budget // 2)
    for key, share in ((first, first_budget), (second, budget - first_budget)):
        if lengths[key] > share:
            out[key] = truncate(record[key], share)
    return encode(out)

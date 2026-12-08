"""The owner's activity log, Lambda side: every button tap and every Telegram command that changes something
records one event here (docs/ARCHITECTURE.md "Activity log"; schema in activity_event.py, the same file as the
host's ra_common/activity_event.py).

Each event is one small JSON object in the activity bucket (ACTIVITY_BUCKET, activity.tf) under
events/YYYY/MM/DD/: this function may only put objects there, the host role may only list and read them, so
the agent on the host sees what the owner did but can't add, change or delete a record. record() never
raises and never changes what the caller does: a failed write is only printed (CloudWatch).

handler.handle_telegram calls begin() before a button's handler and checks RECORDED after it: a tap that
recorded nothing gets a plain "tap" event, so a new button can't go unlogged (tests/test_activity.py also
fails for a callback prefix without its own records).

push(): every event of a PUSHED source (the requests whose decisions the agent's conversation must know: tasks,
follow-ups, repos, deploys, PR cards) also goes to the host's chat bridge on the chat queue (handler.send_to_bridge,
the path emoji reactions use) as {"activity_event": ev}, so the asking conversation gets its line at once
(host/lib/chat/chat_decisions.py receive) instead of at the bridge's next read of the bucket. Never wakes the host:
while it's off the event waits in the queue; the bucket stays the record.
"""

import json
import os
import re
import secrets
import sys

from botocore.exceptions import ClientError

import activity_event

BUCKET = os.environ.get("ACTIVITY_BUCKET", "")
RECORDED = []  # the events of the update being handled (begin() clears it)
_client = []
# = host/lib/chat/chat_decisions.py REMOTE_SOURCES (tests/test_chat_decisions.py keeps them in step)
PUSHED = ("task", "followup", "repo", "deploy", "job")
PUSH_KEY = "activity_event"


def new_trace_id():
    return f"t_{secrets.token_hex(8)}"


def s3():
    if not _client:
        import boto3
        _client.append(boto3.client("s3"))
    return _client[0]


def put_json(key, document, *, conflict_is_stale=False, **condition):
    """Write JSON and return the S3 response, or None when the write condition fails.

    S3 can return 409 without storing an object. Callers that need a durable receipt must retry it.
    """
    try:
        return s3().put_object(Bucket=BUCKET, Key=key,
                               Body=json.dumps(document, ensure_ascii=True, separators=(",", ":")).encode(),
                               ContentType="application/json", **condition)
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code")
        if condition and (code in ("PreconditionFailed", "412")
                          or (conflict_is_stale and code in ("ConditionalRequestConflict", "409"))):
            return None
        raise


def event_key(ev):
    suffix = secrets.token_hex(4)
    if (ev["source"] in ("task", "followup") and ev["action"] == "cancel" and ev["outcome"] == "cancelled"
            and re.fullmatch(r"[tf][0-9a-f]{4}", ev["request_id"] or "")):
        # A running task can check for a cancellation before replay, without reading unrelated event bodies.
        suffix = f"cancelled-{ev['request_id']}-{suffix}"
    return activity_event.object_key(ev, suffix)


def write(ev):
    """Store one event (tests replace this)."""
    if not BUCKET:
        print(f"activity: no ACTIVITY_BUCKET, not stored: {ev['source']} {ev['action']} {ev['outcome']}")
        return
    key = event_key(ev)
    details = ev["details"]
    conditions = {}
    chat = str(details.get("chat") or "")
    if ev["action"] == "deliver" and details.get("daily_fallback") is True and re.fullmatch(r"-?[0-9]{1,20}", chat):
        day = ev["ts"][:10].replace("-", "/")
        # Host reports and Lambda sends share a slot. Readers use the actual timestamp in the body.
        key = f"events/{day}/000000-chat-fallback-{chat}.json"
        conditions["IfNoneMatch"] = "*"
    put_json(key, ev, **conditions)


def begin():
    RECORDED.clear()


def record(source, action, outcome, request_id=None, actor="owner", subject="", details=None):
    """One event (activity_event.make) -> the bucket. Returns it, or None if it was malformed."""
    try:
        ev = activity_event.make(source, action, outcome, request_id, actor, subject, details)
    except ValueError as e:
        print(f"activity: not recorded ({e})")
        return None
    RECORDED.append(ev)
    try:
        write(ev)
    except Exception as e:  # noqa: BLE001 (S3 trouble never breaks a tap or a command)
        print(f"activity: couldn't store {source} {action} {outcome} ({e.__class__.__name__}: {e})")
    push(ev)
    return ev


def push(ev):
    """A PUSHED source's event -> the bridge's chat queue (no wake). Never raises: the bridge also reads the
    bucket, so a lost push only means the line comes with its next read."""
    handler = sys.modules.get("handler")  # the Lambda's entry module, which owns the chat queue
    mail_tap = ev["source"] == "peer" and ev["details"].get("tap") is True
    mailchat_refusal = ev["source"] == "chat" and ev["action"] == "mailchat" and ev["outcome"] == "refused"
    if (ev["action"] == "fire" or not (ev["source"] in PUSHED or mail_tap or mailchat_refusal)
            or handler is None or not getattr(handler, "CHAT_QUEUE_URL", "")):
        return False
    try:
        handler.send_to_bridge({PUSH_KEY: ev})
    except Exception as e:  # noqa: BLE001 (a queue problem never breaks a tap or a command)
        print(f"activity: couldn't push {ev['source']} {ev['action']} {ev['outcome']} ({e.__class__.__name__}: {e})")
        return False
    return True

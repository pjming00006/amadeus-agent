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
"""

import json
import os
import secrets

import activity_event

BUCKET = os.environ.get("ACTIVITY_BUCKET", "")
RECORDED = []  # the events of the update being handled (begin() clears it)
_client = []


def s3():
    if not _client:
        import boto3
        _client.append(boto3.client("s3"))
    return _client[0]


def write(ev):
    """Store one event (tests replace this)."""
    if not BUCKET:
        print(f"activity: no ACTIVITY_BUCKET, not stored: {ev['source']} {ev['action']} {ev['outcome']}")
        return
    s3().put_object(Bucket=BUCKET, Key=activity_event.object_key(ev, secrets.token_hex(4)),
                    Body=json.dumps(ev, ensure_ascii=True, separators=(",", ":")).encode(),
                    ContentType="application/json")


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
    return ev

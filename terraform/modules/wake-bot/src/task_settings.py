"""Owner-approved task settings stored independently of Scheduler's full-record updates."""

import hashlib
import json
import secrets
import time

from botocore.exceptions import ClientError

import activity
from activity_event import valid_trace_id
import email_approval
import handler as h
import task_preferences
from tgfmt import BUTTON, notice, title_entities

PREFIX = "task-settings/"
TTL = 86400


def instance(schedule, task):
    """Bind approvals to the schedule's incarnation even if the short ID is reused."""
    created = schedule["CreationDate"].isoformat()
    return hashlib.sha256(f"{created}/{task.get('instance_id') or task.get('nonce', '')}".encode()).hexdigest()


def read(schedule, task):
    """Return approved overrides, pending proposal and compare-and-swap token."""
    if not activity.BUCKET:
        return {}, None
    current = {"instance": instance(schedule, task)}
    key = PREFIX + task["id"]
    s3 = activity.s3()
    # With a prefix-scoped ListBucket grant, a missing GetObject may return 403.
    # A successful exact-prefix listing distinguishes absence from access errors.
    found = s3.list_objects_v2(Bucket=activity.BUCKET, Prefix=key, MaxKeys=1)
    if not any(obj["Key"] == key for obj in found.get("Contents", [])):
        return current, None
    obj = s3.get_object(Bucket=activity.BUCKET, Key=key)
    stored = json.loads(obj["Body"].read())
    return (stored if stored["instance"] == current["instance"] else current), obj["ETag"]


def write(task_id, state, etag):
    """Return the new ETag, or None if another request won the write."""
    if not activity.BUCKET:
        raise ValueError("Task settings storage is unavailable.")
    condition = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
    state = dict(state, revision=secrets.token_hex(16))
    try:
        result = activity.s3().put_object(Bucket=activity.BUCKET, Key=PREFIX + task_id,
                                          Body=json.dumps(state, sort_keys=True).encode(),
                                          ContentType="application/json", **condition)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in {"PreconditionFailed", "ConditionalRequestConflict", "412", "409"}:
            return None
        raise
    return result["ETag"]


def effective(schedule, task, state=None):
    if state is None:
        state, _ = read(schedule, task)
    return task_preferences.validate(state.get("preferences", task.get("preferences", {})))


def preview(task, proposal):
    return notice("⏰ Change task settings?", ("Task", task["id"]), ("Summary", task.get("summary")),
                  ("Current settings", task_preferences.summary(proposal["previous"])),
                  ("Proposed settings", task_preferences.summary(proposal["preferences"])),
                  "Tap Confirm to apply these settings to future runs.")


def propose(schedule, task, req):
    prefs = task_preferences.validate(req.get("preferences"))
    try:
        state, etag = read(schedule, task)
    except ClientError:
        raise ValueError("Task settings storage is unavailable.") from None
    previous = effective(schedule, task, state)
    if prefs == previous:
        raise ValueError("The task already has those settings.")
    owner = email_approval.owner_chat()
    if not owner:
        raise ValueError("The owner's private chat is unavailable.")
    proposal = {"id": secrets.token_hex(16), "preferences": prefs, "previous": previous,
                "expires": int(time.time()) + TTL,
                "chat": str(owner), "trace_id": valid_trace_id(req.get("trace_id"))}
    try:
        staged_etag = write(task["id"], dict(state, proposal=proposal), etag)
    except ClientError:
        raise ValueError("Task settings storage is unavailable.") from None
    if not staged_etag:
        raise ValueError("Task settings changed. Ask again for a new confirmation.")
    task_id, nonce = task["id"], proposal["id"]
    text = preview(task, proposal)
    sent = h.telegram_answer("sendMessage", chat_id=owner, text=text, disable_web_page_preview=True,
                             entities=title_entities(text), reply_markup={"inline_keyboard": [[
                                 {"text": BUTTON["confirm"], "callback_data": f"task:ec:{task_id}:{nonce}"},
                                 {"text": BUTTON["cancel"], "callback_data": f"task:ex:{task_id}:{nonce}"}]]})
    if not sent or not sent.get("ok"):
        # A timeout or server error can leave a delivered card. Restore only after a definite rejection.
        if sent and sent.get("ok") is False and 400 <= sent.get("error_code", 400) < 500:
            try:
                write(task_id, state, staged_etag)
            except ClientError:
                raise ValueError("Task settings storage is unavailable.") from None
        raise ValueError("Telegram could not post the confirmation card.")
    return {"ok": True, "id": task_id, "state": "waiting for the owner to confirm in Telegram",
            "preferences": prefs, "card_id": f"{owner}:{sent.get('result', {}).get('message_id')}"}


def decide(cq, verb, task_id, nonce, get_task):
    user, msg, chat = h.callback_parts(cq)
    proposal = {}

    def finish(outcome, text, reason=None):
        activity.record("task", "edit", outcome, task_id, h.who(user), details={
            "reason": reason, "origin_trace_id": proposal.get("trace_id"),
            "card_id": f"{chat}:{msg.get('message_id')}"})
        if outcome not in ("confirmed", "discarded"):
            return h.answer_ok(cq, text)
        h.answer_callback(cq, text)
        return h.append_result(chat, msg, text)

    if not email_approval.is_owner(user):
        return finish("refused", "Not allowed.", "not_owner")
    try:
        schedule, task = get_task(task_id)
        state, etag = read(schedule, task)
        proposal = state.get("proposal") or {}
        text = msg.get("text")
        label = BUTTON["confirm" if verb == "ec" else "cancel"]
        labels = email_approval.tapped_labels(msg, cq.get("data"))
        if (proposal.get("id") != nonce or proposal.get("expires", 0) <= time.time()
                or str(chat) != proposal.get("chat") or not isinstance(text, str)
                or not labels or any(item != label for item in labels)
                or any(item not in title_entities(text) and item.get("type") not in email_approval.AUTO_ENTITIES
                       for item in msg.get("entities") or [])
                or email_approval.normalize(text) != email_approval.normalize(preview(task, proposal))):
            return finish("refused", "This confirmation is no longer valid.", "invalid_card")
        state.pop("proposal")
        if verb == "ec":
            state["preferences"] = proposal["preferences"]
        if not write(task_id, state, etag):
            return finish("refused", "Task settings changed. Ask again for a new confirmation.", "stale_card")
    except ValueError:
        return finish("noop", "This task is no longer active.", "inactive_task")
    except ClientError:
        return finish("failed", "Task settings could not be saved.", "storage_failed")
    return (finish("confirmed", "✅ Task settings updated") if verb == "ec"
            else finish("discarded", "🗑 Task settings discarded"))

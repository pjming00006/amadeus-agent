"""Owner-approved task settings stored independently of Scheduler's full-record updates."""

import hashlib
import json
import secrets
import time

from botocore.exceptions import ClientError

import activity
from activity_event import valid_trace_id
from destinations import legacy_task_pin, task_profile_id, task_profile_label, task_profile_name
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
    result = activity.put_json(PREFIX + task_id, state, conflict_is_stale=True, **condition)
    return result["ETag"] if result is not None else None


def effective(schedule, task, state=None):
    if state is None:
        state, _ = read(schedule, task)
    return task_preferences.validate(state.get("preferences", task.get("preferences", {})))


def routing(task, state):
    """Read an approved pin or the schedule's original routing fields."""
    if "profile_id" in state:
        return {"profile_id": state["profile_id"]}
    return {key: task[key] for key in ("profile_id", "agent", "account", "account_source") if key in task}


def profile_name(task, state):
    """Read display metadata from the same record as the pin."""
    return (state if "profile_id" in state else task).get("profile_name")


def preview(task, proposal):
    profiles = ()
    if "profile_id" in proposal:
        profiles = (("Current profile", task_profile_label(proposal["previous_profile"], proposal.get("previous_name"))),
                    ("Proposed profile", task_profile_label(proposal["profile_id"], proposal.get("profile_name"))))
    return notice("⏰ Change task settings?", ("Task", task["id"]), ("Summary", task.get("summary")), *profiles,
                  ("Current settings", task_preferences.summary(proposal["previous"])),
                  ("Proposed settings", task_preferences.summary(proposal["preferences"])),
                  "Tap Confirm to apply these settings to future runs.")


def propose(schedule, task, req):
    try:
        state, etag = read(schedule, task)
    except ClientError:
        raise ValueError("Task settings storage is unavailable.") from None
    previous = effective(schedule, task, state)
    prefs = task_preferences.validate(req["preferences"]) if "preferences" in req else previous
    pin_change = {}
    if "profile_id" in req:
        saved = routing(task, state)
        old_pin = saved["profile_id"] if "profile_id" in saved else legacy_task_pin(saved)
        new_pin = task_profile_id(req["profile_id"])
        if new_pin != old_pin or "profile_id" not in saved:
            pin_change = {"previous_profile": old_pin, "profile_id": new_pin,
                          "previous_name": task_profile_name(old_pin, profile_name(task, state)),
                          "profile_name": task_profile_name(new_pin, req.get("profile_name"))}
    if prefs == previous and not pin_change:
        raise ValueError("The task already has those settings.")
    owner = email_approval.owner_chat()
    if not owner:
        raise ValueError("The owner's private chat is unavailable.")
    proposal = {"id": secrets.token_hex(16), "preferences": prefs, "previous": previous,
                "expires": int(time.time()) + TTL,
                "chat": str(owner), "trace_id": valid_trace_id(req.get("trace_id")), **pin_change}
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
    out = {"ok": True, "id": task_id, "state": "waiting for the owner to confirm in Telegram",
           "preferences": prefs, "card_id": f"{owner}:{sent.get('result', {}).get('message_id')}"}
    if pin_change:
        out["profile"] = new_pin or "default"
        if pin_change["profile_name"]:
            out["profile_name"] = pin_change["profile_name"]
    return out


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
            if "profile_id" in proposal:
                state["profile_id"] = proposal["profile_id"]
                state["profile_name"] = proposal.get("profile_name")
        if not write(task_id, state, etag):
            return finish("refused", "Task settings changed. Ask again for a new confirmation.", "stale_card")
    except ValueError:
        return finish("noop", "This task is no longer active.", "inactive_task")
    except ClientError:
        return finish("failed", "Task settings could not be saved.", "storage_failed")
    return (finish("confirmed", "✅ Task settings updated") if verb == "ec"
            else finish("discarded", "🗑 Task settings discarded"))

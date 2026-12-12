"""Settings access to counts in the host's root-owned approval stores."""

import os
import re
import secrets
import time

import activity
from activity_event import valid_trace_id

import email_approval
import handler as h
import owner_decision
import settings_runtime
from ra_common import user_settings


def pending_count(scope):
    """The fixed SSM document returns a count while holding the tool's pending lock."""
    nonce = secrets.token_hex(16)
    h.ssm.send_command(InstanceIds=[h.INSTANCE_ID], DocumentName=os.environ["SETTINGS_COUNT_DOCUMENT"],
                       Parameters={"scope": [scope], "nonce": [nonce]}, TimeoutSeconds=30)
    store = settings_runtime.store()
    for _ in range(24):
        result, _ = store.read(f"user-settings/commitment-{scope}.json")
        if result.get("nonce") == nonce:
            return result["count"]
        time.sleep(.25)
    raise OSError("Host commitment count is unavailable.")


def report(request):
    signing_key = email_approval.approval_key()
    if not signing_key or not owner_decision.verify("settings_count", signing_key, request):
        return {"ok": False, "error": "The commitment count could not be verified."}
    scope, nonce, count, issued = (request.get(field) for field in ("key", "nonce", "count", "issued"))
    if (scope not in user_settings.HOST_PENDING or not isinstance(nonce, str) or not re.fullmatch("[0-9a-f]{32}", nonce)
            or type(count) is not int or count < 0 or type(issued) is not int or not -30 <= time.time() - issued < 60):
        return {"ok": False, "error": "The commitment count is invalid or expired."}
    activity.put_json(f"user-settings/commitment-{scope}.json", {"nonce": nonce, "count": count})
    return {"ok": True}


def admit(request):
    """Fence a host admission against concurrent settings writes using their existing ETag.

    Root holds the tool lock from before this call until its new pending record is stored.
    A settings reduction reads the ETag before querying that same lock on the host.
    """
    trace_id = None
    key = None
    outcome = "refused"
    try:
        signing_key = email_approval.approval_key()
        if not signing_key or not owner_decision.verify("settings_admission", signing_key, request):
            return {"ok": False, "error": "The quota request could not be verified."}
        key, issued = request.get("key"), request.get("issued")
        trace_id = valid_trace_id(request.get("trace_id"))
        if key not in user_settings.HOST_PENDING or type(issued) is not int or not -30 <= time.time() - issued < 60:
            return {"ok": False, "error": "The quota request is invalid or expired."}
        store = settings_runtime.store()
        for _ in range(4):
            state, etag = store.read()
            limits = [store.effective(f"{key}_{suffix}", state)[0] for suffix in ("pending", "proposals")]
            try:
                store.write(state, etag)
            except user_settings.Conflict:
                continue
            outcome = "done"
            return {"ok": True, "limits": limits}
        return {"ok": False, "error": "Settings changed. Try again."}
    except settings_runtime.ERRORS:
        outcome = "failed"
        return {"ok": False, "error": "Approval quotas are unavailable. Try again."}
    finally:
        activity.record("settings", "admit", outcome, None, "agent",
                        details={"setting": key if key in user_settings.HOST_PENDING else None,
                                 "trace_id": trace_id or activity.new_trace_id()})

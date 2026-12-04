"""The GPU model box's power (docs/architecture/gpu-model.md "Wake and stop"): {"gpu_request": {...}} from the host.

The host's agent user can invoke this function itself, so a request counts only when root on the host signed it
(host/bin/ra-gpu, ra_common/signed.py sign_gpu()): the shared approval key (email_approval.approval_key, an SSM
SecureString the host can't read; root keeps a copy), own signing domain, an expiry and a nonce. Root signs no
start for a read-only turn or a detached process, and the signed request never leaves root's process (ra-gpu
invokes this function itself), so the agent never holds one to replay.

Actions (GPU_INSTANCE_ID only; none when the box is off in Terraform):
  status  -> {"ok", "state", "launch_time", "transition", "reason_code"}
  start   -> the same, plus "changed": started from stopped (pending/running: nothing to do; stopping: refused)
  stop    -> the same, plus "changed": stopped from pending/running (stopped/stopping: nothing to do)
The activity log line and the trace event are ra-gpu's (root, on the host); this side only prints a log line.
"""

import hashlib
import hmac
import os
import re
import time

import email_approval
import handler as h
from tasks import canonical

SIGN_DOMAIN = "ra-gpu-request/v1"  # ra_common.signed.GPU_DOMAIN
ACTIONS = ("status", "start", "stop")
REQUEST_TTL = 300  # ra_common.signed.GPU_TTL
UNSIGNED = "not signed by the host's root (run sudo ra-gpu)"


def instance_id():
    return os.environ.get("GPU_INSTANCE_ID", "")


def verify(req, now=None):
    """ValueError unless req carries root's valid, unexpired signature over all of it, for a known action."""
    if not isinstance(req, dict):
        raise ValueError(UNSIGNED)
    key = email_approval.approval_key()
    if key is None:
        raise ValueError("the approval key isn't set up (make email-approval-key)")
    sig = req.get("sig")
    body = {k: v for k, v in req.items() if k != "sig"}
    want = hmac.new(key, f"{SIGN_DOMAIN}\n{canonical(body)}".encode("utf-8"), hashlib.sha256).hexdigest()
    if not (isinstance(sig, str) and re.fullmatch(r"[0-9a-f]{64}", sig) and hmac.compare_digest(sig, want)):
        raise ValueError(UNSIGNED)
    now = int(time.time()) if now is None else now
    if not (body.get("v") == 1 and type(body.get("exp")) is int and now < body["exp"] <= now + REQUEST_TTL + 60):
        raise ValueError("the signed request expired")
    if not (isinstance(body.get("nonce"), str) and re.fullmatch(r"[0-9a-f]{32}", body["nonce"])):
        raise ValueError(UNSIGNED)
    if body.get("action") not in ACTIONS:
        raise ValueError("unknown action")
    return body


def describe(iid):
    i = h.ec2.describe_instances(InstanceIds=[iid])["Reservations"][0]["Instances"][0]
    launch = i.get("LaunchTime")
    return {"state": i["State"]["Name"], "launch_time": launch.isoformat() if launch else None,
            "transition": str(i.get("StateTransitionReason") or "")[:200],
            "reason_code": str((i.get("StateReason") or {}).get("Code") or "")[:80]}


def handle_request(req, now=None):
    try:
        body = verify(req, now)
    except ValueError as e:
        print(f"gpu_request refused: {e}")
        return {"ok": False, "error": str(e)}
    iid = instance_id()
    if not iid:
        return {"ok": False, "error": "no GPU model box (gpu_model_enabled is false)"}
    action = body["action"]
    try:
        out = describe(iid)
        changed = False
        if action == "start":
            if out["state"] == "stopping":
                return dict(out, ok=False, error="the box is still stopping; try again in a minute")
            if out["state"] == "stopped":
                h.ec2.start_instances(InstanceIds=[iid])
                changed, out["state"] = True, "pending"
        elif action == "stop" and out["state"] in ("pending", "running"):
            h.ec2.stop_instances(InstanceIds=[iid])
            changed, out["state"] = True, "stopping"
    except Exception as e:  # noqa: BLE001
        print(f"gpu_request {action} failed: {e!r}")
        return {"ok": False, "error": f"EC2 call failed ({e.__class__.__name__})"}
    print(f"gpu_request {action}: {out['state']}{' (changed)' if changed else ''} via {body.get('via')}")
    return dict(out, ok=True, changed=changed)

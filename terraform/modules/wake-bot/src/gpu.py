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

import json
import math
import os
import re
import time

import email_approval
import handler as h
import owner_decision
import settings_runtime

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
    body = {k: v for k, v in req.items() if k != "sig"}
    if not owner_decision.verify("gpu_request", key, req):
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


def start(iid, runtime):
    with settings_runtime.admission("gpu"):
        out = describe(iid)
        if out["state"] == "stopping":
            return dict(out, ok=False, error="The GPU box is still stopping. Try again in a minute.")
        if out["state"] != "stopped":
            return dict(out, ok=True, changed=False)
        cap, = settings_runtime.values("gpu_runtime_hours")
        if runtime is not None and (type(runtime) not in (int, float) or not math.isfinite(runtime) or runtime < 0):
            return dict(out, ok=False, error="The GPU runtime check is invalid.")
        if cap > 0 and runtime is not None and runtime >= cap:
            return dict(out, ok=False, error=f"The GPU box reached its {cap:g} h limit in the past 24 h.")
        parameter = os.environ.get("GPU_RUNTIME_PARAMETER")
        if parameter:
            # Give this boot its admitted cap before starting EC2. The guest keeps it throughout that boot.
            h.ssm.put_parameter(Name=parameter, Type="String", Overwrite=True,
                                Value=json.dumps({"hours": cap, "issued": int(time.time())}))
        h.ec2.start_instances(InstanceIds=[iid])
        return dict(out, ok=True, state="pending", changed=True)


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
        if action == "start":
            out = start(iid, body.get("runtime"))
            if not out["ok"]:
                return out
            changed = out["changed"]
        else:
            out, changed = describe(iid), False
            if action == "stop" and out["state"] in ("pending", "running"):
                h.ec2.stop_instances(InstanceIds=[iid])
                changed, out["state"] = True, "stopping"
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as e:  # noqa: BLE001
        print(f"gpu_request {action} failed: {e!r}")
        return {"ok": False, "error": f"EC2 call failed ({e.__class__.__name__})"}
    print(f"gpu_request {action}: {out['state']}{' (changed)' if changed else ''} via {body.get('via')}")
    return dict(out, ok=True, changed=changed)

"""Send the first daily gateway budget refusal to the owner's private chat."""

import pathlib
import threading

import host_config
from chat import owner_notice
from chat.notice_format import notice
from gateway import gateway_budget
from ra_common import user_settings
from tracing import tracing

STATE = pathlib.Path.home() / ".local/state/remote-agent/gateway-budget-notice.json"
DELIVERY = threading.Lock()


def tick(bridge, background=True):
    if not bridge.owner or DELIVERY.locked():
        return
    delivered = set(host_config.load(STATE).get("days", []))
    for path in sorted(gateway_budget.notice_dir().glob("*.json")):
        if path.stem not in delivered:
            marker = host_config.load(path)
            if marker.get("day") == path.stem and isinstance(marker.get("alias"), str):
                break
    else:
        return
    if background:
        threading.Thread(target=send, args=(bridge, marker), daemon=True).start()
    else:
        send(bridge, marker)


def send(bridge, marker):
    if not DELIVERY.acquire(blocking=False):
        return
    try:
        day, alias = marker["day"], marker["alias"]
        delivered = set(host_config.load(STATE).get("days", []))
        if day in delivered:
            return
        trace_id = tracing.valid_trace_id(marker.get("trace_id")) or tracing.new_trace_id()
        limit = marker.get("limit")
        reason = (gateway_budget.cap_message(limit)
                  if type(limit) in (float, int) else "Daily model budget reached.")
        reset_at = marker.get("reset_at")
        reset = (user_settings.local_reset(reset_at, host_config.zone(host_config.owner_tz_name()))
                 if reset_at is not None else None)
        text = notice("❌ Hosted requests paused", ("Model", alias), ("Date", day), ("Reason", reason),
                      ("Resets", reset))
        sent = bridge.notices.send_text(owner_notice.Private(bridge.owner), text, trace_id=trace_id)
        tracing.write_action("bridge", "bridge.gateway_budget_notice", "ok" if sent.complete else "error",
                             None if sent.complete else "send_failed", trace_id, alias=alias)
        if sent.may_have_arrived:
            delivered.add(day)
            host_config.write_json(STATE, {"days": sorted(delivered)})
    finally:
        DELIVERY.release()

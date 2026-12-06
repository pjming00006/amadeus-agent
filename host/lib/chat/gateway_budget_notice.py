"""Send the first daily gateway budget refusal to the owner's private chat."""

import pathlib
import threading

import host_config
from chat.telegram_format import notice
from gateway import gateway_budget
from tracing import tracing

STATE = pathlib.Path.home() / ".local/state/remote-agent/gateway-budget-notice.json"


def tick(bridge, background=True):
    if not bridge.owner:
        return
    day = tracing.now().date().isoformat()
    marker = host_config.load(gateway_budget.notice_path())
    alias = marker.get("alias")
    if marker.get("day") != day or not isinstance(alias, str) or host_config.load(STATE).get("day") == day:
        return
    # Record the attempt before sending, so a restart cannot send the same notice twice.
    host_config.write_json(STATE, {"day": day})
    args = (bridge, alias, tracing.valid_trace_id(marker.get("trace_id")) or tracing.new_trace_id())
    if background:
        threading.Thread(target=send, args=args, daemon=True).start()
    else:
        send(*args)


def send(bridge, alias, trace_id):
    sent = bridge.tg.send(bridge.owner, notice("⚠️ Model budget reached", ("Model", alias),
                                             "Today's hosted requests for this model are paused."))
    tracing.write_action("bridge", "bridge.gateway_budget_notice", "ok" if sent else "error",
                         None if sent else "send_failed", trace_id, alias=alias)

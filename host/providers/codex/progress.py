"""Codex exec JSONL, including gateway profiles. Each completed item stands alone."""


def progress(event):
    if (event.get("type") != "item.completed" or event.get("parent_tool_use_id")
            or event.get("agent_id") or event.get("error")):
        return None
    item = event["item"]
    phase = item.get("phase")
    if (item.get("type") == "agent_message" and phase in (None, "commentary", "final_answer")
            and not item.get("agent_id") and not item.get("parent_tool_use_id") and not item.get("error")
            and isinstance(item.get("text"), str)):
        return None, item["text"], item["text"] if phase != "commentary" else None
    return None

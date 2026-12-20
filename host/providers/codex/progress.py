"""Codex exec JSONL, including gateway profiles. No reasoning, tools or partial items."""


def progress(event):
    if (event.get("type") != "item.completed" or event.get("parent_tool_use_id")
            or event.get("agent_id") or event.get("error")):
        return
    item = event["item"]
    if (item.get("type") == "agent_message" and item.get("phase") in (None, "commentary")
            and not item.get("agent_id") and not item.get("parent_tool_use_id") and not item.get("error")):
        yield item["text"]

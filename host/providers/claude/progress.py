"""Only top-level assistant text blocks from Claude Code stream-json."""


def progress(event):
    if (event.get("type") != "assistant" or event.get("parent_tool_use_id", False) is not None
            or event.get("agent_id") or event.get("error") or event.get("aborted") or event.get("isSynthetic")
            or event.get("is_error") or event.get("isMeta") or event.get("isApiErrorMessage")
            or event.get("is_api_error_message") or event.get("api_error")):
        return
    message = event["message"]
    if message.get("role") != "assistant" or message.get("model") == "<synthetic>":
        return
    # Screen the whole event together. A block boundary can fall inside a control tag or credential.
    yield "".join(block["text"] for block in message["content"] if block.get("type") == "text")

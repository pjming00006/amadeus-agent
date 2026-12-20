"""Select public Claude content. Multiple assistant events may share a message ID."""

from chat import public_text


def boundary(event):
    """A top-level tool result starts a new model call with a fresh assistant message."""
    if event.get("type") != "user" or event.get("parent_tool_use_id", False) is not None or event.get("agent_id"):
        return False
    message = event.get("message") or {}
    return message.get("role") == "user" and any(
        isinstance(block, dict) and block.get("type") == "tool_result" for block in message.get("content", ()))


def progress(event):
    if event.get("type") != "assistant":
        return None
    message = event["message"]
    key = message.get("id")
    if not key:
        raise ValueError("missing message identity")
    if (event.get("parent_tool_use_id", False) is not None or event.get("agent_id")
            or event.get("error") or event.get("aborted") or event.get("isSynthetic")
            or event.get("is_error") or event.get("isMeta") or event.get("isApiErrorMessage")
            or event.get("is_api_error_message") or event.get("api_error")
            or message.get("role") != "assistant" or message.get("model") == "<synthetic>"):
        return key, None, None
    blocks = message.get("content")
    if not isinstance(blocks, list) or not all(isinstance(b, dict) and isinstance(b.get("type"), str) for b in blocks):
        return key, None, None
    texts = [block.get("text") for block in blocks if block["type"] == "text"]
    if not all(isinstance(text, str) for text in texts):
        return key, None, None
    text = "".join(texts)
    # Joining neighboring words can erase a boundary recognized by the shared check.
    if len(texts) > 1 and any(public_text.blocked(block) for block in texts):
        if any(public_text.private_block(block) for block in texts):
            return key, None, None
        return key, None, text
    return key, text, text

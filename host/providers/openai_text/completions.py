"""Restricted text inference through a single fixed API endpoint."""

from http.client import HTTPException

from chat.json_http import request_json


class OpenAIText:
    def __init__(self, model, key):
        self.model = model
        self.key = key

    def reply(self, messages):
        # The remote model only receives these role/content pairs. There is no tool
        # schema, execution loop, server-side conversation ID or agent subprocess.
        try:
            status, _, data = request_json(
                "api.openai.com", "/v1/chat/completions", self.key, timeout=45,
                payload={"model": self.model, "messages": messages,
                         "store": False, "max_completion_tokens": 2048},
            )
            if status != 200:
                raise ValueError
            message = data["choices"][0]["message"]
            if message.get("tool_calls") or message.get("function_call"):
                raise ValueError
            reply = message.get("content") or message.get("refusal")
            if isinstance(reply, str) and (reply := reply.replace("\x00", "").strip()):
                return reply[:16000]
        except (OSError, ValueError, HTTPException, KeyError, IndexError, TypeError, AttributeError):
            pass
        raise ValueError("Text model request failed")

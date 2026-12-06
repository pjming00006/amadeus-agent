"""Run with the pinned gateway venv: python -m unittest discover -s tests -p test_model_gateway_proxy.py."""

import importlib.metadata
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

import support
from gateway import gateway_budget, model_gateway

PIN = json.loads((support.ROOT / "host/gateway/litellm.json").read_text())["requirement"].split("==")[1]
try:
    VERSION = importlib.metadata.version("litellm")
except importlib.metadata.PackageNotFoundError:
    VERSION = None


@unittest.skipUnless(VERSION == PIN, "requires the pinned LiteLLM gateway venv")
class ProxyBudget(unittest.TestCase):
    def test_no_log_request_is_charged_and_traced(self):
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        traces = tmp / "traces"
        config, aliases = tmp / "config.yaml", tmp / "aliases.json"
        client_key = "test-gateway-key"
        resolved = model_gateway.resolve(model_gateway.load_models(support.ROOT / "host"),
                                         {"model_gateway": "on"}, {"openai_api_key"})
        config.write_text(json.dumps(model_gateway.litellm_config(resolved)))
        aliases.write_text(json.dumps(model_gateway.hooks_config(resolved)))
        self.enterContext(mock.patch.dict(os.environ, {
            "CONFIG_FILE_PATH": str(config),
            "RA_GATEWAY_ALIASES": str(aliases),
            "RA_GATEWAY_CLIENT_KEY": client_key,
            "RA_TRACES": str(traces),
            "OPENAI_API_KEY": "fake-upstream-key",
            "LITELLM_MASTER_KEY": "test-master-key",
            "LITELLM_OFFLINE_MODE": "true",
            "LITELLM_LOCAL_MODEL_COST_MAP": "true",
            "LITELLM_TELEMETRY_DISABLED": "true",
            "LITELLM_DONT_SHOW_FEEDBACK_BOX": "true",
        }))
        self.enterContext(mock.patch.object(gateway_budget, "STATE_DIR", tmp))
        self.enterContext(mock.patch.object(sys, "path", [str(support.LIB / "gateway"), *sys.path]))

        import httpx
        from fastapi.testclient import TestClient
        from litellm.proxy.proxy_server import app

        async def fake_upstream(_client, request, **_kwargs):
            self.assertEqual(request.url.host, "api.openai.com")
            if request.url.path == "/v1/responses":
                body = {
                    "id": "resp-test", "model": "gpt-6-luna", "object": "response", "created_at": 1,
                    "status": "completed", "output": [{
                        "id": "msg-test", "type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": "PRIVATE ANSWER", "annotations": []}],
                    }],
                    "usage": {"input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500,
                              "input_tokens_details": {"cached_tokens": 0},
                              "output_tokens_details": {"reasoning_tokens": 0}},
                }
            else:
                self.assertEqual(request.url.path, "/v1/chat/completions")
                body = {
                    "id": "chatcmpl-test", "model": "gpt-6-luna", "object": "chat.completion", "created": 1,
                    "choices": [{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": "PRIVATE ANSWER"}}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
                }
            return httpx.Response(200, request=request, json=body)

        def events():
            return [json.loads(line) for path in (traces / "models").glob("*.jsonl")
                    for line in path.read_text().splitlines()]

        trace_id = "t_123456789abcdef0"
        requests = (
            ("/v1/responses", {"input": "PRIVATE PROMPT"}),
            ("/v1/chat/completions", {"messages": [{"role": "user", "content": "PRIVATE PROMPT"}]}),
        )
        with mock.patch.object(httpx.AsyncClient, "send", fake_upstream), TestClient(app) as proxy:
            for count, (path, payload) in enumerate(requests, 1):
                response = proxy.post(path, json={"model": "luna", "no-log": True, **payload}, headers={
                    "Authorization": f"Bearer {client_key}", "x-ra-trace-id": trace_id,
                })
                self.assertEqual(response.status_code, 200, response.text)
                deadline = time.monotonic() + 5
                while len(events()) < count and time.monotonic() < deadline:
                    time.sleep(0.02)
                recorded = events()
                self.assertEqual(len(recorded), count)
                event = recorded[-1]
                self.assertEqual((event["alias"], event["outcome"], event["trace_id"]), ("luna", "ok", trace_id))
                self.assertEqual(event["usage"], {"input_tokens": 1000, "output_tokens": 500})
                self.assertNotIn("PRIVATE", json.dumps(event))
                state = gateway_budget.read(tmp / "luna.json")
                self.assertNotIn("pending", state)
                self.assertGreater(state["spent"], 0)
                self.assertAlmostEqual(state["spent"], count * event["cost_usd"])

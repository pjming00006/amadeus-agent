"""Loaded by LiteLLM inside ra-gateway.service (config.yaml: custom_auth gateway_hooks.auth, callbacks
gateway_hooks.logger; PYTHONPATH = this directory). docs/architecture/model-gateway.md.

auth: the only key LiteLLM accepts is the harnesses' client key (RA_GATEWAY_CLIENT_KEY), and only on the
  routes a harness needs (ROUTES). Everything else, the master key and the admin routes included, gets a 401.
logger: before a call, refuses an alias that isn't in /etc/ra-gateway/aliases.json or isn't set up yet (with the
  reason, e.g. the GPU box's address isn't configured), and takes the caller's trace id from the x-ra-trace-id
  header; after it, one "model_call" event per request into /srv/agent/traces/models/ (lib/tracing/tracing.py):
  alias, backend, outcome, status, tokens in/out, latency, cost. Metadata only: never messages, completions,
  tool arguments, keys or URLs. Refusals write one too (outcome "refused", a fixed reason code).

The event and check logic is plain Python (tests/test_model_gateway.py runs it without LiteLLM); only the class
and the HTTP exception come from LiteLLM, imported lazily.
"""

import datetime
import hmac
import json
import os
import pathlib
import sys

_LIB = pathlib.Path(__file__).resolve().parent.parent
if str(_LIB) not in sys.path:
    sys.path.append(str(_LIB))  # appended: never shadows a package of LiteLLM's venv
from tracing import tracing  # noqa: E402

KIND = "models"
ALIASES_FILE = pathlib.Path(os.environ.get("RA_GATEWAY_ALIASES", "/etc/ra-gateway/aliases.json"))
TRACE_HEADER = "x-ra-trace-id"
# What a harness may call. Exact paths; anything else (admin, keys, config, UI, spend, files...) is refused.
ROUTES = frozenset({"/chat/completions", "/v1/chat/completions", "/responses", "/v1/responses",
                    "/models", "/v1/models", "/health/liveliness", "/health/liveness"})
OUTCOMES = ("ok", "error", "refused")
MARK = "ra-gateway"  # in our refusals' error body: LiteLLM's failure log of them is skipped (ours())
# Failure reasons: fixed codes from the status code / exception class, never the message.
STATUS_REASONS = {400: "bad_request", 401: "backend_auth", 403: "backend_auth", 404: "not_found", 408: "timeout",
                  413: "too_large", 422: "bad_request", 429: "rate_limit", 503: "unavailable", 504: "timeout"}
CLASS_REASONS = (("timeout", "timeout"), ("connect", "unreachable"), ("ratelimit", "rate_limit"),
                 ("contextwindow", "context_window"), ("authentication", "backend_auth"),
                 ("badrequest", "bad_request"), ("notfound", "not_found"), ("serviceunavailable", "unavailable"),
                 ("contentpolicy", "content_policy"))


# --- pure helpers --------------------------------------------------------------------------------

def load_aliases(path=None):
    try:
        v = json.loads(pathlib.Path(path or ALIASES_FILE).read_text())
        a = v.get("aliases") if isinstance(v, dict) else None
        return a if isinstance(a, dict) else {}
    except (OSError, ValueError):
        return {}


def key_ok(presented, expected):
    """Constant-time check of the presented key ("Bearer x" or "x") against the client key."""
    if not expected or not isinstance(presented, str):
        return False
    presented = presented.strip()
    if presented.lower().startswith("bearer "):
        presented = presented[7:].strip()
    return hmac.compare_digest(presented.encode(), expected.encode())


def route_ok(path):
    return isinstance(path, str) and path.rstrip("/") in ROUTES


def alias_refusal(model, aliases):
    """(status, reason code, message) refusing a request for `model`, or None when it may go ahead."""
    if not isinstance(model, str) or model not in aliases:
        return 400, "unknown_alias", f"unknown model {str(model)[:60]!r}: use one of {', '.join(sorted(aliases))}"
    err = (aliases[model] or {}).get("error")
    if err:
        return 503, "not_set_up", f"{model} isn't set up yet: {err}"
    return None


def trace_id_from(headers):
    if not isinstance(headers, dict):
        return None
    for k, v in headers.items():
        if isinstance(k, str) and k.lower() == TRACE_HEADER:
            return tracing.valid_trace_id(v)
    return None


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _secs(v):
    """A LiteLLM time (datetime or epoch float) as epoch seconds, or None."""
    if isinstance(v, datetime.datetime):
        return v.timestamp()
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def reason_for(status, error_class, normalized=None, provider=None):
    """A fixed reason code for a failed call: from LiteLLM's normalized error ("500_PROVIDER_CONNECTION_ERROR"),
    the status code or the exception class name; never from the message."""
    norm = normalized.upper() if isinstance(normalized, str) else ""
    for needle, code in (("CONNECTION", "unreachable"), ("TIMEOUT", "timeout"), ("RATE_LIMIT", "rate_limit"),
                         ("CONTEXT", "context_window")):
        if needle in norm:
            return code
    if not provider and status is None:
        return "rejected"  # refused by LiteLLM before any backend (e.g. api_base in the request body)
    if isinstance(status, int) and status in STATUS_REASONS:
        return STATUS_REASONS[status]
    name = (error_class or "").lower()
    for needle, code in CLASS_REASONS:
        if needle in name:
            return code
    return "backend_error"


def ours(error_information):
    """True for the failure LiteLLM logs after one of our own refusals (it already has its refusal event)."""
    e = error_information if isinstance(error_information, dict) else {}
    return e.get("error_class") == "HTTPException" and MARK in str(e.get("error_message") or "")


def cost_usd(alias_info, tokens_in, tokens_out):
    rates = (alias_info or {}).get("cost_per_mtok")
    if not (isinstance(rates, list) and len(rates) == 2) or tokens_in is None or tokens_out is None:
        return None
    return round((tokens_in * rates[0] + tokens_out * rates[1]) / 1_000_000, 8)


def call_event(slo, ok, aliases, trace_id=None):
    """The "model_call" event for LiteLLM's standard logging payload (slo). Metadata only."""
    slo = slo if isinstance(slo, dict) else {}
    alias = slo.get("model_group") if isinstance(slo.get("model_group"), str) else None
    info = aliases.get(alias) if alias else None
    tokens_in, tokens_out = _int(slo.get("prompt_tokens")), _int(slo.get("completion_tokens"))
    start, end, first = _secs(slo.get("startTime")), _secs(slo.get("endTime")), _secs(slo.get("completionStartTime"))
    err = slo.get("error_information") if isinstance(slo.get("error_information"), dict) else {}
    status = err.get("error_code")
    try:
        status = int(status) if status not in (None, "") else (200 if ok else None)
    except (TypeError, ValueError):
        status = None
    return {
        "v": tracing.V, "ts": tracing.stamp(), "trace_id": tracing.valid_trace_id(trace_id), "type": "model_call",
        "writer": "gateway", "alias": alias if info is not None else None,
        "backend": (info or {}).get("backend") or (slo.get("custom_llm_provider") if isinstance(
            slo.get("custom_llm_provider"), str) else None),
        "call_type": slo.get("call_type") if isinstance(slo.get("call_type"), str) else None,
        "stream": bool(slo.get("stream")), "outcome": "ok" if ok else "error",
        "reason": None if ok else reason_for(status, err.get("error_class"), err.get("normalized_error"),
                                             err.get("llm_provider")),
        "status": status,
        "usage": {"input_tokens": tokens_in, "output_tokens": tokens_out},
        "latency_ms": int((end - start) * 1000) if start and end and end >= start else None,
        "ttft_ms": int((first - start) * 1000) if slo.get("stream") and start and first and first >= start else None,
        "cost_usd": cost_usd(info, tokens_in, tokens_out) if ok else None,
    }


def refusal_event(reason, alias=None, aliases=None, status=None, trace_id=None):
    aliases = aliases or {}
    known = alias if isinstance(alias, str) and alias in aliases else None
    return {"v": tracing.V, "ts": tracing.stamp(), "trace_id": tracing.valid_trace_id(trace_id), "type": "model_call",
            "writer": "gateway", "alias": known, "backend": (aliases.get(known) or {}).get("backend"),
            "call_type": None, "stream": False, "outcome": "refused", "reason": reason, "status": status,
            "usage": {"input_tokens": None, "output_tokens": None}, "latency_ms": None, "ttft_ms": None,
            "cost_usd": None}


def write(event):
    return tracing.append(KIND, event)


# --- LiteLLM side ----------------------------------------------------------------------------------

def _http_error(status, message):
    from fastapi import HTTPException
    return HTTPException(status_code=status, detail={"error": message, "by": MARK})


async def auth(request, api_key):
    """general_settings.custom_auth: the client key on a harness route, else 401 (and a refusal event)."""
    from litellm.proxy._types import UserAPIKeyAuth
    path = request.url.path
    tid = trace_id_from(dict(request.headers))
    if not key_ok(api_key, os.environ.get("RA_GATEWAY_CLIENT_KEY", "")):
        write(refusal_event("bad_key", status=401, trace_id=tid))
        raise _http_error(401, "invalid gateway key")
    if not route_ok(path):
        write(refusal_event("route", status=401, trace_id=tid))
        raise _http_error(401, "route not allowed through the gateway")
    return UserAPIKeyAuth(api_key="ra-gateway-client", key_alias="harness", models=sorted(load_aliases()))


def _base():
    try:
        from litellm.integrations.custom_logger import CustomLogger
        return CustomLogger
    except ImportError:  # tests: no LiteLLM
        return object


class GatewayLogger(_base()):
    def __init__(self):
        super().__init__()
        self.aliases = load_aliases()

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        psr = data.get("proxy_server_request") if isinstance(data.get("proxy_server_request"), dict) else {}
        tid = trace_id_from(psr.get("headers"))
        model = data.get("model")
        refusal = alias_refusal(model, self.aliases)
        if refusal:
            status, code, message = refusal
            write(refusal_event(code, model, self.aliases, status, tid))
            raise _http_error(status, message)
        meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        data["metadata"] = dict(meta, ra_trace_id=tid)
        return data

    def _trace_id(self, kwargs):
        lp = kwargs.get("litellm_params") if isinstance(kwargs.get("litellm_params"), dict) else {}
        meta = lp.get("metadata") if isinstance(lp.get("metadata"), dict) else {}
        return meta.get("ra_trace_id")

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        write(call_event(kwargs.get("standard_logging_object"), True, self.aliases, self._trace_id(kwargs)))

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        slo = kwargs.get("standard_logging_object")
        if not ours((slo or {}).get("error_information") if isinstance(slo, dict) else None):
            write(call_event(slo, False, self.aliases, self._trace_id(kwargs)))

    async def async_log_failed_attempt(self, kwargs, start_time, end_time):
        return None  # one event per request: the final failure (retries are off anyway)


logger = GatewayLogger()

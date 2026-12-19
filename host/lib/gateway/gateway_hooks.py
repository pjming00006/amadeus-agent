"""Loaded by LiteLLM inside ra-gateway.service (config.yaml: custom_auth gateway_hooks.auth, callbacks
gateway_hooks.logger; PYTHONPATH = this directory). docs/architecture/model-gateway.md.

auth: the only key LiteLLM accepts is the harnesses' client key (RA_GATEWAY_CLIENT_KEY), and only on the
  routes a harness needs (ROUTES). Everything else, the master key and the admin routes included, gets a 401.
logger: before a call, refuses an alias that isn't in /etc/ra-gateway/aliases.json or isn't set up yet (with the
  reason, e.g. the GPU box's address isn't configured), and takes the caller's trace id from the x-ra-trace-id
  header; after it, one "model_call" event per request into /srv/agent/traces/models/ (lib/tracing/tracing.py):
  alias, backend, outcome, status, tokens in/out (+ cache-hit input tokens), request start, latency, cost. Metadata only: never messages, completions,
  tool arguments, keys or URLs. Refusals write one too (outcome "refused", a fixed reason code).

The event and check logic is plain Python (tests/test_model_gateway.py runs it without LiteLLM); only the class
and the HTTP exception come from LiteLLM, imported lazily.
"""

import asyncio
import datetime
import hmac
import json
import math
import os
import pathlib
import socket
import sys

_LIB = pathlib.Path(__file__).resolve().parent.parent
if str(_LIB) not in sys.path:
    sys.path.append(str(_LIB))  # appended: never shadows a package of LiteLLM's venv
from tracing import tracing  # noqa: E402
from gateway import gateway_budget  # noqa: E402
from gateway.gateway_pricing import cost_usd  # noqa: E402  (one price formula for the gateway and turn traces)

KIND = "models"
ALIASES_FILE = pathlib.Path(os.environ.get("RA_GATEWAY_ALIASES", "/etc/ra-gateway/aliases.json"))
TRACE_HEADER = "x-ra-trace-id"
ATTEMPT_HEADER = "x-ra-attempt-id"
# What a harness may call. Exact paths; anything else (admin, keys, config, UI, spend, files...) is refused.
ROUTES = frozenset({"/chat/completions", "/v1/chat/completions", "/responses", "/v1/responses",
                    "/models", "/v1/models", "/health/liveliness", "/health/liveness"})
# A request must stay on the alias that was admitted, with no retries or alternate routing.
ROUTING_OVERRIDES = frozenset({
    "api_base", "api_key", "custom_llm_provider", "user_config", "router_settings_override",
    "fallbacks", "context_window_fallbacks", "content_policy_fallbacks", "model_group_retry_policy",
    "num_retries", "max_retries", "timeout", "request_timeout", "extra_body", "litellm_params",
})
BUDGET_MESSAGES = {
    gateway_budget.CAP_REASON: "daily model budget reached",
    gateway_budget.BUSY_REASON: (f"every request slot for this model stayed busy for {gateway_budget.QUEUE_SECONDS} s; "
                                 "try again shortly"),
    "budget_unavailable": "model budget unavailable",
}
OUTCOMES = ("ok", "error", "refused")
LIMITS_INFLIGHT = "max_inflight"  # gateway_limits.py's key next to the per-alias budgets (no alias has this name)
MARK = "ra-gateway"  # in our refusals' error body: LiteLLM's failure log of them is skipped (ours())
# Failure reasons: fixed codes from the status code / exception class, never the message.
STATUS_REASONS = {400: "bad_request", 401: "backend_auth", 402: "payment_required", 403: "backend_auth",
                  404: "not_found", 408: "timeout",
                  413: "too_large", 422: "bad_request", 429: "rate_limit", 503: "unavailable", 504: "timeout"}
CLASS_REASONS = (("timeout", "timeout"), ("connect", "unreachable"), ("ratelimit", "rate_limit"),
                 ("contextwindow", "context_window"), ("authentication", "backend_auth"),
                 ("badrequest", "bad_request"), ("notfound", "not_found"), ("serviceunavailable", "unavailable"),
                 ("contentpolicy", "content_policy"))


# --- pure helpers --------------------------------------------------------------------------------

def runtime_limits(alias):
    """(daily budget, max in-flight calls) for alias from the owner's settings. The service behind the socket
    (gateway_limits.py) can read them without exposing AWS access to LiteLLM. max in-flight is None when the
    service doesn't send it (an older gateway_limits.py): the caller keeps the installed value."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as reader:
        reader.settimeout(8)
        reader.connect("/run/ra-gateway-limits.sock")
        with reader.makefile("rb") as response:
            values = json.loads(response.readline(4096))
    value, inflight = values[alias], values.get(LIMITS_INFLIGHT)
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise ValueError("Invalid model budget.")
    if inflight is not None and not gateway_budget.valid_inflight(inflight):
        raise ValueError("Invalid in-flight limit.")
    return value, inflight


def load_aliases(path=None):
    try:
        v = json.loads(pathlib.Path(path or ALIASES_FILE).read_text())
        a = v.get("aliases") if isinstance(v, dict) else None
        if not isinstance(a, dict):
            return {}
        for config in a.values():
            if v.get("runtime_limits") and isinstance(config, dict):
                config["runtime_limits"] = True
        return a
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


def trace_id_from(headers, header=TRACE_HEADER):
    if not isinstance(headers, dict):
        return None
    for k, v in headers.items():
        if isinstance(k, str) and k.lower() == header:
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
    if status == 402:
        return STATUS_REASONS[status]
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


def cache_hit_tokens(slo, tokens_in):
    """Prompt tokens the backend served from its cache, or None when it didn't say. LiteLLM 1.112.1 puts the
    call's usage dict in metadata.usage_object: chat usage (prompt_tokens_details.cached_tokens, DeepSeek's
    prompt_cache_hit_tokens) or, for a Responses call, the same after its usage is mapped to chat usage
    (input_tokens_details kept as a fallback)."""
    if tokens_in is None:
        return None
    meta = slo.get("metadata") if isinstance(slo.get("metadata"), dict) else {}
    usage = meta.get("usage_object") if isinstance(meta.get("usage_object"), dict) else {}
    for value in ((usage.get("prompt_tokens_details") or {}).get("cached_tokens")
                  if isinstance(usage.get("prompt_tokens_details"), dict) else None,
                  usage.get("prompt_cache_hit_tokens"),
                  (usage.get("input_tokens_details") or {}).get("cached_tokens")
                  if isinstance(usage.get("input_tokens_details"), dict) else None):
        n = _int(value)
        if n is not None:
            return min(n, tokens_in)
    return None


def http_status(value):
    if isinstance(value, str) and len(value) == 3 and value.isascii() and value.isdecimal():
        value = int(value)
    return value if type(value) is int and 100 <= value <= 599 else None


def failure_status(error, status, reason):
    """Use an original provider status when LiteLLM exposes it, then its provider error code."""
    for name in ("litellm_provider_origin_status", "provider_status_code"):
        explicit = http_status(getattr(error, name, None))
        if explicit is not None:
            return explicit
    response_status = http_status(getattr(getattr(error, "response", None), "status_code", None))
    if reason in ("unreachable", "timeout"):
        # LiteLLM can synthesize a 500 or a timeout when no HTTP response arrived.
        return response_status if response_status in (402, 504) else None
    return response_status or status


def metered_cost(slo, ok, info, tokens_in, tokens_out, cache_hit, start):
    has_usage = tokens_in or tokens_out or _int(slo.get("total_tokens"))
    reported = slo.get("response_cost")
    # LiteLLM sometimes substitutes zero for unknown cost. It marks finalized costs separately.
    if type(reported) not in (float, int) or not 0 <= reported < math.inf:
        reported = None
    if reported == 0 and slo.get("cost_finalized") is not True:
        reported = None
    if ok and (tokens_in or tokens_out):
        estimate = cost_usd(info, tokens_in, tokens_out, cache_hit, start)
        if estimate is not None:
            return estimate
    if reported is not None:
        return reported
    if not ok and not has_usage:
        return 0
    return None


def call_event(slo, ok, aliases, trace_id=None, admitted_alias=None, error=None, attempt_id=None, queue_ms=None):
    """The "model_call" event for LiteLLM's standard logging payload (slo). Metadata only. queue_ms: how long
    the request waited for a free slot of its alias (only on requests that waited)."""
    slo = slo if isinstance(slo, dict) else {}
    alias = admitted_alias or slo.get("model_group")
    alias = alias if isinstance(alias, str) else None
    info = aliases.get(alias) if alias else None
    tokens_in, tokens_out = _int(slo.get("prompt_tokens")), _int(slo.get("completion_tokens"))
    cache_hit = cache_hit_tokens(slo, tokens_in)
    start, end, first = _secs(slo.get("startTime")), _secs(slo.get("endTime")), _secs(slo.get("completionStartTime"))
    err = slo.get("error_information") if isinstance(slo.get("error_information"), dict) else {}
    status = 200 if ok else http_status(err.get("error_code"))
    provider = err.get("llm_provider")
    reason = None if ok else reason_for(status, err.get("error_class"), err.get("normalized_error"), provider)
    upstream_status = None if ok else failure_status(error, status if provider or status == 402 else None, reason)
    if upstream_status == 402:
        reason = "payment_required"
    return {
        **attempt_fields(trace_id, attempt_id), **queue_fields(queue_ms),
        "v": tracing.V, "ts": tracing.stamp(), "trace_id": tracing.valid_trace_id(trace_id), "type": "model_call",
        "writer": "gateway", "alias": alias if info is not None else None,
        "backend": (info or {}).get("backend") or (slo.get("custom_llm_provider") if isinstance(
            slo.get("custom_llm_provider"), str) else None),
        "call_type": slo.get("call_type") if isinstance(slo.get("call_type"), str) else None,
        "stream": bool(slo.get("stream")), "outcome": "ok" if ok else "error",
        "reason": reason, "status": status, "upstream_status": upstream_status,
        "usage": {"input_tokens": tokens_in, "output_tokens": tokens_out, "cache_hit_tokens": cache_hit},
        "start_epoch_s": start if start and 0 < start < math.inf else None,
        "latency_ms": int((end - start) * 1000) if start and end and end >= start else None,
        "ttft_ms": int((first - start) * 1000) if slo.get("stream") and start and first and first >= start else None,
        "cost_usd": metered_cost(slo, ok, info, tokens_in, tokens_out, cache_hit, start),
    }


def queue_fields(queue_ms):
    return {"queue_ms": queue_ms} if _int(queue_ms) is not None else {}


def attempt_fields(trace_id, attempt_id):
    attempt = tracing.valid_trace_id(attempt_id)
    return {"attempt_id": attempt} if attempt and tracing.valid_trace_id(trace_id) else {}


def refusal_event(reason, alias=None, aliases=None, status=None, trace_id=None, attempt_id=None, queue_ms=None):
    aliases = aliases or {}
    known = alias if isinstance(alias, str) and alias in aliases else None
    return {**attempt_fields(trace_id, attempt_id), **queue_fields(queue_ms),
            "v": tracing.V, "ts": tracing.stamp(), "trace_id": tracing.valid_trace_id(trace_id), "type": "model_call",
            "writer": "gateway", "alias": known, "backend": (aliases.get(known) or {}).get("backend"),
            "call_type": None, "stream": False, "outcome": "refused", "reason": reason, "status": status,
            "upstream_status": None,
            "usage": {"input_tokens": None, "output_tokens": None, "cache_hit_tokens": None}, "latency_ms": None, "ttft_ms": None,
            "cost_usd": None}


def write(event):
    return tracing.append(KIND, event)


# --- LiteLLM side ----------------------------------------------------------------------------------

def _http_error(status, message):
    from fastapi import HTTPException
    return HTTPException(status_code=status, detail={"error": message, "by": MARK})


def refuse(refusal, alias, aliases, trace_id, attempt_id=None, queue_ms=None):
    status, code, message = refusal
    write(refusal_event(code, alias, aliases, status, trace_id, attempt_id, queue_ms))
    raise _http_error(status, message)


async def auth(request, api_key):
    """general_settings.custom_auth: the client key on a harness route, else 401 (and a refusal event)."""
    from litellm.proxy._types import UserAPIKeyAuth
    path = request.url.path
    headers = dict(request.headers)
    tid = trace_id_from(headers)
    if not key_ok(api_key, os.environ.get("RA_GATEWAY_CLIENT_KEY", "")):
        write(refusal_event("bad_key", status=401, trace_id=tid))
        raise _http_error(401, "invalid gateway key")
    if not route_ok(path):
        write(refusal_event("route", status=401, trace_id=tid, attempt_id=trace_id_from(headers, ATTEMPT_HEADER)))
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
        attempt = trace_id_from(psr.get("headers"), ATTEMPT_HEADER)
        model = data.get("model")
        refusal = alias_refusal(model, self.aliases)
        if refusal:
            refuse(refusal, model, self.aliases, tid, attempt)
        if any(data.get(key) is not None for key in ROUTING_OVERRIDES):
            refuse((400, "routing_override", "routing overrides are unavailable through the gateway"),
                   model, self.aliases, tid, attempt)

        # Responses has provider-visible metadata and a separate internal LiteLLM metadata bucket.
        bucket = "litellm_metadata" if call_type == "aresponses" else "metadata"
        for name in ("metadata", "litellm_metadata"):
            metadata = data.get(name)
            if isinstance(metadata, dict):
                metadata.pop("ra_budget_id", None)
                metadata.pop("ra_budget_alias", None)
                metadata.pop("ra_trace_id", None)
                metadata.pop("ra_attempt_id", None)
                metadata.pop("ra_queue_ms", None)
        if not isinstance(data.get(bucket), dict):
            data[bucket] = {}
        meta = data[bucket]
        meta["ra_trace_id"] = tid
        meta["ra_attempt_id"] = attempt
        limit = self.aliases[model].get("daily_budget_usd")
        if limit is not None:
            if data.get("background"):
                refuse((400, "background", "background requests are unavailable for hosted models"),
                       model, self.aliases, tid, attempt)
            queue_ms, now = None, tracing.now()
            try:
                # The owner's setting through the limits socket; the default until that answers with it.
                inflight = self.aliases[model].get("max_inflight", gateway_budget.DEFAULT_MAX_INFLIGHT)
                if self.aliases[model].get("runtime_limits"):
                    limit, live = await asyncio.to_thread(runtime_limits, model)
                    inflight = inflight if live is None else live
                if not gateway_budget.valid_inflight(inflight):
                    raise ValueError("Invalid in-flight limit.")
                request_id, reason, queue_ms = await gateway_budget.admit_queued(model, limit, tracing.now, inflight)
                now = tracing.now()
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                print(f"gateway budget: {type(e).__name__}", file=sys.stderr)
                reason = "budget_unavailable"
            if reason:
                status = 503 if reason == "budget_unavailable" else 429
                message = BUDGET_MESSAGES[reason]
                if reason == gateway_budget.CAP_REASON:
                    midnight = (now + datetime.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                    try:
                        gateway_budget.flag_notice(now.date().isoformat(), model, tid, limit,
                                                   reset_at=midnight.timestamp() if limit else None)
                    except (OSError, ValueError, AttributeError) as e:
                        print(f"gateway budget notice: {type(e).__name__}", file=sys.stderr)
                    message = gateway_budget.cap_message(limit)
                    if limit:
                        message += f" Resets {midnight:%a %b %d %H:%M %Z}."
                refuse((status, reason, message), model, self.aliases, tid, attempt, queue_ms)
            meta.update(ra_budget_id=request_id, ra_budget_alias=model)
            if queue_ms is not None:
                meta["ra_queue_ms"] = queue_ms
        return data

    def _record(self, kwargs, ok):
        lp = kwargs.get("litellm_params") if isinstance(kwargs.get("litellm_params"), dict) else {}
        meta = {}
        for name in ("metadata", "litellm_metadata"):
            if isinstance(lp.get(name), dict):
                meta.update(lp[name])
        request_id, alias = meta.get("ra_budget_id"), meta.get("ra_budget_alias")
        admitted = isinstance(request_id, str) and isinstance(alias, str) and alias in self.aliases
        event = call_event(kwargs.get("standard_logging_object"), ok, self.aliases, meta.get("ra_trace_id"),
                           alias if admitted else None, kwargs.get("exception"), meta.get("ra_attempt_id"),
                           meta.get("ra_queue_ms") if admitted else None)
        if admitted:
            try:
                gateway_budget.settle(alias, request_id, event["cost_usd"])
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                print(f"gateway budget: {type(e).__name__}", file=sys.stderr)
        write(event)

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        self._record(kwargs, True)

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        slo = kwargs.get("standard_logging_object")
        if not ours((slo or {}).get("error_information") if isinstance(slo, dict) else None):
            self._record(kwargs, False)

    async def async_log_failed_attempt(self, kwargs, start_time, end_time):
        return None  # one event per request: the final failure (retries are off anyway)


logger = GatewayLogger()

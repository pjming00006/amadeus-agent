"""The USD cost of one agent turn, for every provider (docs/architecture/cost.md "Per-turn LLM cost").

turn_event() (tracing.py) calls cost() with the provider name, the model the turn reports, its usage tokens and
the turn time. Nothing here names a provider or a model: a provider's facts come from its own directory and
the prices from data.

1. The CLI reported a cost (metrics.total_cost_usd): kept, cost_kind "reported".
2. Else the provider's optional hook, host/providers/<name>/cost.py (loaded like usage.py), all names optional:
     COST_KIND                   "billed_estimate" (metered API) or "subscription_equivalent" (a subscription
                                 login: API list price for the same tokens; nobody is billed per token)
     INPUT_INCLUDES_CACHE_READS  True (default) when usage.input_tokens already counts the cache reads
     price(model, tokens, t)     USD for the turn, or None to use the price data. tokens: {"input" (all input,
                                 cache reads included), "cached" (cache reads), "output"}; t: an aware datetime
3. Else the price data: host/gateway/model_prices.json, then host/gateway/models.json's aliases (gateway models:
   same keys, one formula, gateway_pricing.cost_usd).
Without COST_KIND, a model priced from a gateway alias is "billed_estimate", any other "subscription_equivalent"
(agent CLIs log in with the owner's subscription, AGENTS.md requirement 3).

Returns {"total_cost_usd", "cost_kind", "cost_status"}; cost_status says why a cost is null. Never raises.
The tokens priced are the turn's usage, or metrics.cost_usage when the provider sets that key (same keys; for
a CLI whose usage is a running session total; null: the turn's own tokens are unknown). for_metrics() then
records them as cost_usage.
"""

import json
import math
import pathlib
import re

from gateway.gateway_pricing import cost_usd

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent  # host/
PRICES = pathlib.Path("gateway/model_prices.json")
GATEWAY_MODELS = pathlib.Path("gateway/models.json")
KINDS = ("reported", "billed_estimate", "subscription_equivalent")
# reported / priced: total_cost_usd set. unknown_model: the turn didn't say which model ran (null or the CLI's
# own default). unpriced_model: no hook price and no price data for it. no_usage: no token counts.
# price_error: the hook or the price data failed.
STATUSES = ("reported", "priced", "unknown_model", "unpriced_model", "no_usage", "price_error")
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
UNKNOWN_MODELS = (None, "", "CLI-managed")


def _count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _usd(v):
    return round(float(v), 8) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) \
        and v >= 0 else None


def hook(provider, root=None):
    """providers/<name>/cost.py as a module, or None."""
    if not isinstance(provider, str) or not NAME.fullmatch(provider):
        return None
    import accounts  # lazily: it pulls in the account helpers
    return accounts.load_provider_module(provider, "cost", root or ROOT)


def _entries(path, key):
    data = json.loads(path.read_text())
    found = data.get(key) if isinstance(data, dict) else None
    return found if isinstance(found, dict) else {}


def lookup(model, root=None):
    """(price entry, from_gateway) for a model id, or (None, False)."""
    root = pathlib.Path(root or ROOT)
    for path, key, gateway in ((root / PRICES, "models", False), (root / GATEWAY_MODELS, "aliases", True)):
        try:
            entry = _entries(path, key).get(model)
        except (OSError, ValueError):
            continue
        if isinstance(entry, dict) and isinstance(entry.get("cost_per_mtok"), list):
            return entry, gateway
    return None, False


def tokens_of(usage, includes_cache_reads=True):
    """{"input", "cached", "output"} from a turn's usage (tracing.USAGE_KEYS), or None without the counts."""
    usage = usage if isinstance(usage, dict) else {}
    tokens_in, tokens_out = _count(usage.get("input_tokens")), _count(usage.get("output_tokens"))
    if tokens_in is None or tokens_out is None:
        return None
    cached = _count(usage.get("cache_read_input_tokens")) or 0
    written = _count(usage.get("cache_creation_input_tokens")) or 0
    if not includes_cache_reads:
        tokens_in += cached
    return {"input": tokens_in + written, "cached": min(cached, tokens_in + written), "output": tokens_out}


def for_metrics(provider, model, metrics, usage, t, root=None):
    """cost() for a turn event: metrics from provider_chat, usage the event's (sanitized) usage."""
    if "cost_usage" not in metrics:
        return cost(provider, model, usage, t, metrics.get("total_cost_usd"), root)
    own = metrics["cost_usage"] if isinstance(metrics["cost_usage"], dict) else {}
    own = {k: _count(own.get(k)) for k in usage} if own else None
    return dict(cost(provider, model, own, t, metrics.get("total_cost_usd"), root), cost_usage=own)


def cost(provider, model, usage, t, reported=None, root=None):
    """{"total_cost_usd", "cost_kind", "cost_status"} for one turn. t: the turn time (an aware datetime)."""
    if (usd := _usd(reported)) is not None:
        return {"total_cost_usd": usd, "cost_kind": "reported", "cost_status": "reported"}
    out = {"total_cost_usd": None, "cost_kind": None, "cost_status": "price_error"}
    try:
        mod = hook(provider, root)
        kind = getattr(mod, "COST_KIND", None)
        out["cost_kind"] = kind if kind in KINDS[1:] else None
        if model in UNKNOWN_MODELS or not isinstance(model, str):
            out["cost_status"] = "unknown_model"
            return out
        tokens = tokens_of(usage, getattr(mod, "INPUT_INCLUDES_CACHE_READS", True) is not False)
        if tokens is None:
            out["cost_status"] = "no_usage"
            return out
        usd = None
        if callable(price := getattr(mod, "price", None)):
            usd = price(model, dict(tokens), t)
        if usd is None:
            entry, gateway = lookup(model, root)
            if entry is None:
                out["cost_status"] = "unpriced_model"
                return out
            out["cost_kind"] = out["cost_kind"] or ("billed_estimate" if gateway else "subscription_equivalent")
            usd = cost_usd(entry, tokens["input"], tokens["output"], tokens["cached"], t.timestamp())
        out["cost_kind"] = out["cost_kind"] or "subscription_equivalent"
        if (usd := _usd(usd)) is not None:
            out.update(total_cost_usd=usd, cost_status="priced")
    except Exception:  # noqa: BLE001 (a broken hook or price file costs the price, never the trace)
        out.update(total_cost_usd=None, cost_status="price_error")
    return out

"""Pricing shared by gateway metering, spend reports and turn traces (lib/tracing/turn_cost.py).

Stdlib only: the gateway service loads it too (model_gateway.GATEWAY_CODE).
"""

import datetime


def deepseek_offpeak_factor(started_at):
    utc = started_at.astimezone(datetime.timezone.utc)
    # Chinese public holidays are treated as ordinary weekdays.
    if utc.weekday() < 5 and (1 <= utc.hour < 4 or 6 <= utc.hour < 10):
        return 1.0
    return 0.5


DISCOUNT_SCHEDULES = {"deepseek_offpeak": deepseek_offpeak_factor}


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def cost_usd(alias_info, tokens_in, tokens_out, cache_hit=None, start=None):
    """Price a call using its start time in epoch seconds. Missing timing uses peak rates.
    alias_info: a models.json alias or a model_prices.json entry ({"cost_per_mtok": [input cache miss, output],
    optional "cost_per_mtok_cache_hit", "discount_schedule"}). tokens_in includes the cache hits."""
    alias_info = alias_info or {}
    rates = alias_info.get("cost_per_mtok")
    if not (isinstance(rates, list) and len(rates) == 2) or _int(tokens_in) is None or _int(tokens_out) is None:
        return None
    miss_rate, output_rate = rates
    hit_rate = alias_info.get("cost_per_mtok_cache_hit", miss_rate)
    hits = min(_int(cache_hit) or 0, tokens_in) if "cost_per_mtok_cache_hit" in alias_info else 0
    factor = 1.0
    schedule = DISCOUNT_SCHEDULES.get(alias_info.get("discount_schedule"))
    if schedule is not None and start is not None:
        try:
            factor = schedule(datetime.datetime.fromtimestamp(start, datetime.timezone.utc))
        except (ValueError, OverflowError, OSError):
            pass  # unusable timing also uses peak rates
    return round(((tokens_in - hits) * miss_rate + hits * hit_rate + tokens_out * output_rate) * factor / 1_000_000, 8)

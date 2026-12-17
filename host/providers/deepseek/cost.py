"""DeepSeek: how its turns are priced (contract in host/lib/tracing/turn_cost.py).

Metered API calls through the model gateway, priced by usage.py's price() (cache hit/miss/output rates, peak
vs off-peak). Codex CLI reports input_tokens with the cache hits included.
"""

import pathlib

import accounts

COST_KIND = "billed_estimate"
INPUT_INCLUDES_CACHE_READS = True

_usage = accounts.load_provider_module("deepseek", "usage", pathlib.Path(__file__).resolve().parent.parent.parent)


def price(model, tokens, t):
    """USD for a turn on a DeepSeek alias, or None for any other model (then the price data decides)."""
    if model not in _usage.PEAK_PER_MTOK:
        return None
    usd, _exact = _usage.price(model, t, tokens["input"], tokens["output"], tokens["cached"])
    return usd

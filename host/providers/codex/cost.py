"""Codex: how its turns are priced (contract in host/lib/tracing/turn_cost.py).

Codex logs in with a subscription plan, so a turn's cost is the API list price of its tokens
(host/gateway/model_prices.json), not a bill. codex exec reports input_tokens with the cached ones included.
"""

COST_KIND = "subscription_equivalent"
INPUT_INCLUDES_CACHE_READS = True

"""Claude: how its turns are priced (contract in host/lib/tracing/turn_cost.py).

The CLI reports each turn's cost itself (total_cost_usd, cost_kind "reported"); this only matters for a turn
without one. Its usage reports input_tokens without the cache reads.
"""

INPUT_INCLUDES_CACHE_READS = False

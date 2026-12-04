"""Local model: no plan and no usage limits (it runs on the model gateway), so Telegram /usage says
"not applicable" (contract in host/lib/usage_limits.py). Its cost shows in the gateway's model_call trace
events and, for the GPU box, in its hours."""

NAME = "Local"


def usage(fetch, config_dir, now):
    return {"not_applicable": "runs on the model gateway, no plan limits"}

"""DeepSeek: pay-as-you-go through the model gateway, no plan limits, so Telegram /usage says "not applicable"
(contract in host/lib/usage_limits.py). Its spend shows in the gateway's model_call trace events and is capped
by the gateway's daily budget per alias."""

NAME = "DeepSeek"


def usage(fetch, config_dir, now):
    return {"not_applicable": "runs on the model gateway, pay-as-you-go, no plan limits"}

"""DeepSeek backend facts and their limits at the current gateway launch boundary."""

from dataclasses import replace

from model_capabilities import Domain, Reading, Setting, adapter, known

API = "https://api-docs.deepseek.com/api/create-chat-completion/"
MODELS = "https://api-docs.deepseek.com/api/list-models/"


ADAPTER = replace(
    adapter("local"),
    alias_ids={"deepseek-flash": "deepseek-flash", "deepseek-pro": "deepseek-pro"},
    effort=Setting(
        Domain("unverified", API, ("none", "low", "high", "max")),
        known("high", API),
        Reading("unknown", "Codex and gateway request translation"),
        Reading("unknown", "Codex and gateway request translation"),
    ),
    model_limit=known(1_048_576, MODELS),
)

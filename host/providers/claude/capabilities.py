"""Claude Code capabilities. Upstream documentation is independent of the installed CLI."""

from model_capabilities import Domain, Reading, RunSettings, bridge_timeout, known, native

ENV = "https://code.claude.com/docs/en/env-vars"
MODELS = "https://code.claude.com/docs/en/model-config"


class Claude:
    login_ids = {"main": "claude-main", "alt": "claude-alt"}
    alias_ids = {}

    def describe(self, destination, cfg):
        return (
            Reading("unknown", MODELS),
            RunSettings(
                reasoning_effort=native(Domain("model_dependent", ENV, ("low", "medium", "high", "xhigh", "max"))),
                context_window_tokens=native(Domain("unverified", MODELS)),
                compaction_window_tokens=native(Domain("model_dependent", ENV, minimum=100_000)),
                compaction_threshold_tokens=native(Domain("unsupported", ENV)),
                compaction_threshold_percent=native(Domain("model_dependent", ENV, minimum=1, maximum=100)),
                turn_timeout_seconds=bridge_timeout(),
            ),
            known(("shell", "read_files", "image_input", "document_input"), "providers/claude/provider.sh"),
            None,
        )


ADAPTER = Claude()

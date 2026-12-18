"""Claude Code capabilities. Upstream documentation is independent of the installed CLI."""

from dataclasses import replace
import math

from model_capabilities import COMPACT_SETTING, Domain, Reading, RunSettings, bridge_timeout, known, native

ENV = "https://code.claude.com/docs/en/env-vars"
MODELS = "https://code.claude.com/docs/en/model-config"
# Auto-compaction at a percent of the window, honoured in -p --resume mode (verified with Claude Code 2.x).
# The CLI can compact later: 3% of a 1M window was observed at 54,000 to 67,000 tokens. See chat-compaction.md.
AUTOCOMPACT = "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"


def autocompact_percent(compact_at, window):
    """The requested compaction point as a percent of the window, rounded up and clamped to 1-95."""
    return max(1, min(95, math.ceil(compact_at * 100 / window)))


class Claude:
    def job_model(self, settings, model, review_model, readonly):
        """Mirror provider_chat model selection for the capability check."""
        if not readonly:
            return model
        default = settings.get("review_model") or "claude-opus-5-5"
        return review_model or (None if default == "default" else default)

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

    def launch_window(self, destination):
        return None  # the CLI reports it: result modelUsage.<model>.contextWindow (provider.sh claude_parse)

    def chat_launch(self, destination, compact_at, window, *, configured_window=None):
        """No window observed yet: the CLI's own default."""
        return [f"{AUTOCOMPACT}={autocompact_percent(compact_at, window)}"] if window else []

    def chat_settings(self, report, compact_at, window):
        settings = report.settings
        if not window:
            return settings
        percent = known(autocompact_percent(compact_at, window), COMPACT_SETTING)
        return replace(settings, compaction_threshold_percent=replace(
            settings.compaction_threshold_percent, runtime_override=percent, effective=percent))


ADAPTER = Claude()

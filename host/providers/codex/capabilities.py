"""Codex capabilities. The selected model and CLI config can refine the documented knobs."""

from dataclasses import replace

from model_capabilities import COMPACT_SETTING, Domain, Reading, RunSettings, bridge_timeout, known, native

CONFIG = "https://learn.chatgpt.com/docs/config-file/config-reference"
REPORTABLE_ALIASES = ("gpt-5.5", "gpt-6-luna", "gpt-6.1-terra", "gpt-6.2-astra", "gpt-6.2-sol")


def compact_args(compact_at):
    """Codex's auto-compaction threshold in tokens (checked in the pinned Codex config schema)."""
    return ["-c", f"model_auto_compact_token_limit={compact_at}"]


class Codex:
    # Reportable native overrides, from the Codex model guide and this bundle's trace fixtures.
    reportable_aliases = REPORTABLE_ALIASES

    def job_model(self, settings, model, review_model, readonly):
        """Mirror provider_chat model selection for the capability check."""
        model = model or settings.get("codex_model") or None
        return (review_model or settings.get("codex_review_model") or model) if readonly else model

    def describe(self, destination, cfg):
        return (
            Reading("unknown", CONFIG),
            RunSettings(
                reasoning_effort=native(Domain("model_dependent", CONFIG,
                                               ("low", "medium", "high", "xhigh", "max", "ultra"))),
                context_window_tokens=native(Domain("supported", CONFIG, minimum=1)),
                compaction_window_tokens=native(Domain("unsupported", CONFIG)),
                compaction_threshold_tokens=native(Domain("supported", CONFIG, minimum=1)),
                compaction_threshold_percent=native(Domain("unsupported", CONFIG)),
                turn_timeout_seconds=bridge_timeout(),
            ),
            known(("shell", "read_files", "image_input", "document_input"), "providers/codex/provider.sh"),
            None,
        )

    def launch_window(self, destination):
        return None  # the CLI reports it in the session's rollout (rollout.py)

    def chat_launch(self, destination, compact_at, window, *, configured_window=None):
        return compact_args(compact_at)

    def chat_settings(self, report, compact_at, window):
        settings = report.settings
        point = known(compact_at, COMPACT_SETTING)
        return replace(settings, compaction_threshold_tokens=replace(
            settings.compaction_threshold_tokens, runtime_override=point, effective=point))


ADAPTER = Codex()

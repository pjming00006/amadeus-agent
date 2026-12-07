"""Codex capabilities. The selected model and CLI config can refine the documented knobs."""

from model_capabilities import Domain, Reading, RunSettings, bridge_timeout, known, native

CONFIG = "https://learn.chatgpt.com/docs/config-file/config-reference"


class Codex:
    login_ids = {"main": "codex-main", "alt": "codex-alt"}
    alias_ids = {}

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
        )


ADAPTER = Codex()

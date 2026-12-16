"""Deepseek provider: it runs Codex, so its raw session logs are Codex's (providers/codex/retention.py, loaded here
under this provider's own CODEX_HOME by lib/raw_log_retention.py)."""

import pathlib

_CODEX = pathlib.Path(__file__).resolve().parent.parent / "codex" / "retention.py"
exec(compile(_CODEX.read_text(), str(_CODEX), "exec"))  # noqa: S102 (our own code, as the job loads it)

"""ra_common: code shared by the root-owned ra-* tools (ra-email, ra-mail, ra-drive, ra-app, ra-repo).

They run as root through sudo with `python3 -I`, so they never import host/lib. `agentctl install` copies
this package to /usr/local/lib/remote-agent/ra_common (root:root, dirs 0755, files 0644) before it
installs the tools; each tool imports it only after checking that path (the "shared root library" block
at the top of every tool). Stdlib only. Modules:
  trace   the metadata-only action event every run writes (docs/ARCHITECTURE.md "Tracing")
  files   root-only files under the secrets dir, the sudo caller's identity, dropping to it, the audit log
  text    hidden characters in untrusted text, sizes for people
"""


class Refused(Exception):
    """A policy refusal (allowlist, limits, bad input): exit 3, nothing done."""


class Failed(Exception):
    """Setup, file or API trouble: exit 1."""

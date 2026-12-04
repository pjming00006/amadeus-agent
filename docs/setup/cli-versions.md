Part of the setup and usage guides. Index: [README](../../README.md).

## Agent CLI versions

The host installs each agent CLI at the version pinned in `host/providers/<name>/cli-pin.json`, with the sha256 of
every file it downloads; a download that doesn't match is refused (`pinned_download` in `host/lib/common.sh`),
so nothing unverified runs (no `curl | bash`, no "latest").

- **Claude Code** updates itself: the pin is the version a new or rebuilt host installs (the checked binary runs
  `claude install <version>`, like Anthropic's install script). After that Claude Code's own auto-updater keeps it
  current, as Claude Code expects; it checks its release manifest itself. An existing install is left alone.
- **Codex** doesn't update itself here: the host runs exactly the pinned version. `agentctl install` (every
  deploy) reinstalls it whenever the installed version differs from the pin, with its `codex-code-mode-host`
  helper from the same release.

To upgrade (on the laptop or the host, no AWS needed):

```bash
make cli-pin CLI=codex                 # newest release; or VERSION=0.173.0
make cli-pin CLI=claude                # the "stable" channel; or VERSION=2.1.332
make validate                          # then PR, merge, /deploy <sha>
```

It downloads the release files, checks them against the publisher's own checksums (Claude Code's release
manifest, GitHub's asset digests) and writes `cli-pin.json`. `.github/workflows/cli-pin.yml` checks the pins
every Monday and opens one issue when one is behind.

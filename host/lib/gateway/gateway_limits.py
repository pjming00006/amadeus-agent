"""Read the shared settings for a sandboxed gateway via a local, read-only socket."""

import json
import pathlib
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import host_config  # noqa: E402
from ra_common import user_settings  # noqa: E402


def main():
    store = host_config.owner_settings_store()
    state, _ = store.read()
    print(json.dumps({alias: store.effective(f"model_gateway_daily_usd_{alias}", state)[0]
                      for alias in user_settings.HOSTED_ALIASES}))


if __name__ == "__main__":
    main()

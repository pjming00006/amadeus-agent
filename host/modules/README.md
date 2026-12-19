# Optional app modules

Each directory groups the setup guide, settings example, tests and `apps/<app>.json` manifests
for one integration. Open its README to choose which apps to enable.

Only a deploy can change these files. The host reads data from the manifests and never imports
module code. Each manifest names the `agent_settings` keys it requires. With those settings,
chat and scheduled turns get its short guidance and a link to `apps/<app>.md` if present.
To detach, remove its settings and deploy. You can also remove the directory.
The host keeps pins, run history, data and secrets.

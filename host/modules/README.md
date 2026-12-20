# Optional app modules

Each directory groups the setup guide, tests and `apps/<app>.json` manifests
for one integration. Open its README to see how to enable the apps.

Only a deploy can change these files. The host reads data from the manifests and never imports
module code. A manifest with `requires` names the `agent_settings` keys it needs.
Set those keys to enable the app or remove them to detach it, then deploy.
A manifest with a literal repository and no `requires` is enabled whenever it ships.

Chat and scheduled turns get each enabled app's short `guidance` and a link to
`apps/<app>.md` if present. Remove a module directory and deploy to detach all
its apps. The host keeps pins, run history, data and secrets.

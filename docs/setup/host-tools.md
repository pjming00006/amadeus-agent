Part of the [setup and usage guides](../../README.md).

## Optional host tools

On your laptop, add this line inside `agent_settings` in
`terraform/envs/prod/terraform.tfvars`. Run `make deploy` from the repo root.

```hcl
host_tools = ["latex", "pdf"]
```

Choose either bundle or both. The default is `[]`. Only
[listed bundle names](../../host/lib/host-tools.json) are accepted.

- `latex` installs `pdflatex`, extra LaTeX packages, recommended fonts and
  `pikepdf` for the system Python (`/usr/bin/python3`).
- `pdf` installs `pdfinfo` for document details, `pdftotext` for text and
  `pdftoppm` for rendering pages as images.

The agent can run the commands directly. Both bundles together take about
0.5 GB on the root disk. They survive stop/start. The first deploy after a
host replacement reinstalls them automatically.

To drop a bundle, remove its name and deploy again. The installer purges
its listed packages, including any that were already installed when you
enabled it. It keeps packages shared with the host or another enabled bundle.
It leaves dependencies in place, so you may recover less disk space.

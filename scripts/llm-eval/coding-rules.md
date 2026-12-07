# This job runs in an evaluation sandbox

Everything above holds, with these differences:

- The repo is a local copy with no remote and no network for your commands. Nothing is pushed or opened as
  a PR; the runner scores your working tree when your turn ends (committed or not).
- `make validate` can't run here (it needs Terraform and other tools). Run the Python tests instead, from the
  repo root: `.venv/bin/python -m unittest discover -s tests` for all of them, or
  `PYTHONPATH=tests .venv/bin/python -m unittest test_<name>` for one module.
- Add or update tests for your change, as the repo's AGENTS.md asks.
- Commit your work on the current branch if you can; if committing fails here, leave the changes in the
  working tree.

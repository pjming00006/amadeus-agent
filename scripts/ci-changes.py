"""Decide whether a scheduled Actions run can skip setup and validation."""

import json
import os
import re
import subprocess
import sys

TERRAFORM_FILES = {
    ".terraform-version", "Makefile", "scripts/dev-setup.sh", "scripts/validate-step.sh",
    ".github/workflows/terraform.yml",
}


def last_success(workflow):
    # Query each event separately so older push runs cannot hide a manual run.
    endpoint = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/workflows/{workflow}.yml/runs"
    runs = []
    for event in ("schedule", "workflow_dispatch"):
        url = f"{endpoint}?branch=main&status=success&event={event}&per_page=1"
        response = subprocess.check_output(["gh", "api", url], timeout=15)
        runs.extend(json.loads(response)["workflow_runs"])
    return max(runs, key=lambda run: run["run_number"])["head_sha"] if runs else None


def relevant(workflow, path):
    if workflow == "terraform":
        return path.startswith("terraform/") or path in TERRAFORM_FILES
    return not (path.startswith("docs/") or path.endswith((".md", ".markdown", ".rst")))


def can_skip(workflow):
    try:
        base = last_success(workflow)
        if not base or not re.fullmatch("[0-9a-f]{40}", base):
            return False
        if base == os.environ["GITHUB_SHA"]:
            return True
        # Compare complete trees locally. A rename must count at both the old and new paths.
        paths = subprocess.check_output(["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD", "--"])
        return not any(relevant(workflow, os.fsdecode(path)) for path in paths.split(b"\0") if path)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        print("Could not compare with the last successful run. Running all checks for this workflow.")
        return False


if __name__ == "__main__":
    if can_skip(sys.argv[1]):
        print("No relevant changes since the last successful run on main. Skipping checks.")
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print("skip=true", file=output)

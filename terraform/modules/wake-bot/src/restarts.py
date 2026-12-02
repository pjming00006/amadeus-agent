"""What a deploy will restart, from the files it changes (the /deploy overview, deploy.py).

The rules are docs/ARCHITECTURE.md §6 "What restarts after a host deploy" (agentctl install decides on the
host; this is the forecast the owner sees before tapping Deploy or Deploy … Now):
- the chat bridge restarts on every deploy; the job worker too, or after its running job;
- an MCP server (ra-mcp@<name>) when its registry dir changed, all of them for runtimes.json or the unit;
- the agent (remote-agent.service, Remote Control sessions) only when its unit or the active provider's
  provider.sh changed, or the host config (Terraform agent_settings) did. Only that restart waits for a
  quiet agent (10 min), and only that one is what "now" forces.
The deploy result (terraform/modules/deployer/deploy_notice.py) reports what really happened.
"""

import re

QUIET_MINUTES = 10  # agentctl RESTART_QUIET_MINUTES
AGENT_UNIT = "host/systemd/remote-agent.service"
MCP_ALL = ("host/mcp/runtimes.json", "host/systemd/ra-mcp@.service")
MCP_SERVER = re.compile(r"host/mcp/servers/([^/]+)/")
PROVIDER_SH = re.compile(r"host/providers/([^/]+)/provider\.sh")
CONFIG_PREFIXES = ("terraform/envs/prod/", "terraform/modules/agent-host/")
GITHUB_FILES_MAX = 300  # the compare API lists at most this many files


def classify(paths, provider="", complete=True):
    """paths: repo-relative files the deploy changes. provider: the host's agent_provider ("" if unknown).
    complete=False: the list may be cut short (GitHub's compare limit).
    -> {"mcp": [names] or ["all"], "agent": "yes" | "maybe" | None, "why": str}"""
    mcp, agent, why = set(), None, ""
    for p in paths:
        m = MCP_SERVER.match(p)
        if p in MCP_ALL:
            mcp.add("all")
        elif m:
            mcp.add(m[1])
        m = PROVIDER_SH.fullmatch(p)
        if p == AGENT_UNIT:
            agent, why = "yes", "its unit changed"
        elif m and agent != "yes" and (m[1] == provider or not provider):
            agent, why = ("yes", f"{m[1]}'s provider.sh changed") if provider else (
                "maybe", f"if {m[1]} is the agent's provider (its provider.sh changed)")
        elif p.startswith(CONFIG_PREFIXES) and agent is None:
            agent, why = "maybe", "if the host config changed (Terraform files changed)"
    if not complete and agent is None:
        agent, why = "maybe", "too many changed files to tell"
    return {"mcp": ["all"] if "all" in mcp else sorted(mcp), "agent": agent, "why": why}


def forecast(paths, provider="", complete=True):
    """[(label, value), ...] for the overview: what restarts and whether "now" is worth it."""
    c = classify(paths, provider, complete)
    now = ["chat bridge", "job worker (or after its running job)"]
    if c["mcp"]:
        now.append("all MCP servers" if c["mcp"] == ["all"] else "MCP " + ", ".join(c["mcp"]))
    if c["agent"] == "yes":
        agent = (f"restarts: {c['why']}. Plain Deploy waits until it's quiet for {QUIET_MINUTES} min; "
                 "Deploy … Now restarts it right away and ends an open Remote Control session")
        advice = "plain Deploy is fine unless you need this in the agent right away"
    elif c["agent"] == "maybe":
        agent = (f"restarts only {c['why']}; then plain Deploy waits until it's quiet for "
                 f"{QUIET_MINUTES} min")
        advice = "plain Deploy is fine; Now only matters if the agent must restart"
    else:
        agent = "keeps running (open sessions stay)"
        advice = "plain Deploy is fine; Now changes nothing here"
    return [("Restarts", ", ".join(now)), ("Agent", agent), ("Advice", advice)]

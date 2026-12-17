#!/usr/bin/env python3
"""MCP server registry: host/mcp/servers/<name>/server.json, one directory per server.

The one place that says which MCP servers this host offers its agents (docs/MCP.md is the guide).
Everything else reads it through this module:
  lib/mcp_host/mcp_runtime.py  installs and runs the local servers (root / the ra-mcp user)
  lib/mcp_host/mcp_sync.py     registers them in every provider account (the agent user)

server.json keys (unknown keys are an error, so typos fail `make validate`):
  name          [a-z][a-z0-9]* with single "_" or "-" between parts (seats-aero), = the directory
                name, at most 25 characters (its unit's user is ra-mcp-<name>). Agents see the tools as
                mcp__<name>__<tool>
  description   one line, for people (docs, `agentctl mcp status`)
  enabled       false: not installed, not registered, removed where it was registered
  runtime       node | python | remote
  -- local servers (node, python) --
  package       npm package / PyPI project;  version  exact version (no ranges, no "latest")
  integrity     node: the npm tarball's sha512 (== its entry in package-lock.json)
  bin           the package's executable (node: a key of its package.json "bin"; python: a console script)
  args          list of strings; placeholders {port} {files} {state} {python}
  transport     stdio (wrapped by the pinned bridge in runtimes.json) | http (the server itself listens
                on {port} at /mcp, which must work for many clients at once)
  port          127.0.0.1 port, 39100-39199, unique
  env           non-secret variables, inline
  secrets       NAMES of secret variables; values live in /srv/agent/secrets/mcp/<name>.env (root, 600)
  executables   files of this directory to mark executable in the install ({files}/<file>)
  memory_max    systemd MemoryMax (default 300M);  state  true: a writable {state} dir + HOME
  python        node servers only: {"packages": ["name==1.2.3", ...]}, a Python sidecar env of its
                own (e.g. a helper the server spawns), built from python-requirements.txt (every
                requirement == and --hash, from scripts/mcp-lock.sh); {python} in args is its
                interpreter. (A python server's {python} is its own venv's.)
  extras        python servers only: the package's extras to lock with it (["mcp"] locks
                package[mcp]==version)
  omit          python servers only: dependencies the package declares but never imports (or that
                the server's own code in this directory replaces), left out of requirements.txt
                (e.g. sdist-only ones, which a wheels-only install can't take; the install is
                --no-deps, so nothing pulls them back in)
  with          python servers only: more top-level packages locked into requirements.txt with the
                package (["mcp==1.30.0"]), e.g. for a server whose own code lives in this directory
                ("bin": "python", "args": ["{files}/server.py"])
  host_lib      stdlib-only modules of host/lib copied into the build next to the server's files
                (["sandbox_net.py"]): shared code, frozen with the build (part of its hash)
  downloads     {"<name>": {"arm64": {"url": "https://...zip", "sha256": "..."}, "x64": {...}}}: a
                pinned zip (e.g. a browser build), sha256-checked, unpacked once per hash into
                /opt/ra-mcp/downloads/ and linked as {downloads}/<name> (its single top folder dropped)
  chromium_sandbox  "{downloads}/<name>/<path>", or a list of them: the server runs this Chromium (each of them)
                with its own sandbox on (also in args). Install loads an AppArmor profile that lets exactly
                those binaries create user namespaces
                (Ubuntu's kernel.apparmor_restrict_unprivileged_userns=1, like Ubuntu's own chrome profile),
                and the drop-in allows what its namespace sandbox needs and nothing more:
                RestrictNamespaces=user pid net, SystemCallFilter=chroot seccomp (CHROMIUM_SANDBOX_UNIT)
  apt           Ubuntu packages the server needs (shared libraries, fonts), installed by root
  unit          extra systemd settings for its unit, from a fixed list (UNIT_SETTINGS): limits
                (CPUQuota, TasksMax, MemoryHigh), more IPAddressDeny ranges, SystemCallErrorNumber
  outbox        true: /run/ra-mcp/<name> ({outbox}), readable by every local user (e.g. screenshots
                for the agent's tg-send); tmpfs, emptied when the server stops
  -- remote servers (hosted MCPs: nothing runs here) --
  url           https://... streamable-HTTP endpoint;  headers  non-secret HTTP headers
  -- all --
  tools         {"allow": [...], "deny": [...]}: allow = only these are auto-approved (and the only
                ones codex loads); deny = never callable. Without allow, every tool is auto-approved.
  providers     default every provider; accounts  default every configured account (agent_settings.accounts)
  startup_timeout_sec  optional, for the CLIs' MCP client
  source, notes, _comment   free-form, for people

Node servers also have package-lock.json (scripts/mcp-lock.sh writes it), python servers a
requirements.txt with --hash on every requirement (node servers with "python": python-requirements.txt).

Stdlib only.
"""

import hashlib
import ipaddress
import json
import os
import pathlib
import re
import sys

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
MCP_DIR = "mcp"
PORTS = range(39100, 39200)
# "-" too: hosted servers keep their vendor's name (seats-aero), which is what their own setup
# instructions and OAuth logins use. Claude Code and Codex both accept it; no "__" (Claude splits
# mcp__<name>__<tool> on it) and no leading/trailing separator.
# At most 25: the server's user is ra-mcp-<name>, and Linux user names stop at 32.
NAME_RE = re.compile(r"^(?=.{1,25}$)[a-z][a-z0-9]*([_-][a-z0-9]+)*$")
ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
TOOL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
EXACT_VERSION_RE = re.compile(r"^\d+(\.\d+){0,3}([-+][0-9A-Za-z.-]+)?$")
SECRETISH_RE = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|CREDENTIAL|COOKIE", re.I)
MEMORY_RE = re.compile(r"^\d+[KMG]$")
PLACEHOLDER_RE = re.compile(r"\{([a-z]+)\}")
PLACEHOLDERS = {"port", "files", "state", "python", "downloads", "outbox"}
DEFAULT_MEMORY = "300M"
PYTHON_REQUIREMENTS = "python-requirements.txt"
SYSTEM_PYTHON = "/usr/bin/python3"  # what every venv here is made with (mcp_runtime.pip_install)
PIN_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+)$")
PROJECT_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$")
ARCHES = ("arm64", "x64")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DOWNLOAD_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
APT_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{1,62}$")
HOST_LIB_RE = re.compile(r"^[a-z][a-z0-9_]*\.py$")
# The only systemd settings a server.json may add to its unit, each with the values it accepts:
# limits and more network denies, nothing that loosens the template's sandbox.
UNIT_SETTINGS = {
    "CPUQuota": re.compile(r"^[1-9]\d{0,2}%$"),
    "TasksMax": re.compile(r"^[1-9]\d{0,4}$"),
    "MemoryHigh": MEMORY_RE,
    "IPAddressDeny": None,  # space-separated networks (checked with ipaddress)
    "SystemCallErrorNumber": re.compile(r"^(EPERM|EACCES|ENOSYS)$"),
}

# What Chromium's namespace sandbox needs beyond the template (strace of chrome-headless-shell 159): its zygote
# and renderers clone into new user, PID and network namespaces, chroot into an empty dir and install their
# own seccomp-bpf filters. Only for a server with "chromium_sandbox" (mcp_runtime.dropin_text).
CHROMIUM_SANDBOX_UNIT = ("RestrictNamespaces=user pid net", "SystemCallFilter=chroot seccomp")
CHROMIUM_SANDBOX_RE = re.compile(r"^\{downloads\}/([a-z][a-z0-9-]{0,30})/((?:[A-Za-z0-9_][A-Za-z0-9._-]*/)*"
                                 r"[A-Za-z0-9_][A-Za-z0-9._-]*)$")

COMMON_KEYS = {"name", "description", "enabled", "runtime", "tools", "providers", "accounts",
               "startup_timeout_sec", "source", "notes", "_comment"}
LOCAL_KEYS = {"package", "version", "integrity", "bin", "args", "transport", "port", "env",
              "secrets", "executables", "memory_max", "state", "python", "extras", "omit", "with",
              "host_lib", "downloads", "apt", "unit", "outbox", "chromium_sandbox"}
REMOTE_KEYS = {"url", "headers"}


class RegistryError(ValueError):
    pass


def servers_dir(root=RA_ROOT):
    return pathlib.Path(root) / MCP_DIR / "servers"


def runtimes(root=RA_ROOT):
    return json.loads((pathlib.Path(root) / MCP_DIR / "runtimes.json").read_text())


def known_providers(root=RA_ROOT):
    return sorted(p.parent.name for p in (pathlib.Path(root) / "providers").glob("*/provider.sh"))


def _strings(v):
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def validate(entry, directory, root=RA_ROOT):
    """Problems with one server.json (list of strings; empty = fine)."""
    errs = []
    if not isinstance(entry, dict):
        return ["server.json must be a JSON object"]
    name = entry.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name):
        errs.append(f"name {name!r}: [a-z][a-z0-9]* parts joined by one _ or -, max 25 "
                    "(it becomes mcp__<name>__<tool> and the user ra-mcp-<name>)")
    elif name != directory.name:
        errs.append(f"name {name!r} must match its directory ({directory.name})")
    if not isinstance(entry.get("description"), str) or not entry["description"].strip():
        errs.append("description: required")
    if not isinstance(entry.get("enabled"), bool):
        errs.append("enabled: true or false")
    runtime = entry.get("runtime")
    if runtime not in ("node", "python", "remote"):
        return errs + [f"runtime {runtime!r}: node, python or remote"]
    allowed = COMMON_KEYS | (REMOTE_KEYS if runtime == "remote" else LOCAL_KEYS)
    extra = sorted(set(entry) - allowed)
    if extra:
        errs.append(f"unknown keys for runtime {runtime}: {', '.join(extra)}")

    if runtime == "remote":
        url = entry.get("url")
        if not isinstance(url, str) or not re.match(r"^https://[^\s/]+(/\S*)?$", url):
            errs.append("url: an https:// streamable-HTTP endpoint")
        headers = entry.get("headers", {})
        if not isinstance(headers, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items()):
            errs.append("headers: an object of strings")
        elif any(SECRETISH_RE.search(k) or k.lower() == "authorization" for k in headers):
            errs.append("headers: no secrets in the repo (log the CLI in to the server instead, docs/MCP.md)")
    else:
        for key in ("package", "bin"):
            if not isinstance(entry.get(key), str) or not entry[key]:
                errs.append(f"{key}: required")
        version = entry.get("version")
        if not isinstance(version, str) or not EXACT_VERSION_RE.match(version):
            errs.append(f"version {version!r}: an exact version (no ranges, no latest)")
        if entry.get("transport") not in ("stdio", "http"):
            errs.append("transport: stdio or http")
        port = entry.get("port")
        if not isinstance(port, int) or isinstance(port, bool) or port not in PORTS:
            errs.append(f"port {port!r}: {PORTS.start}-{PORTS.stop - 1}")
        args = entry.get("args", [])
        if not _strings(args):
            errs.append("args: a list of strings")
        else:
            bad = {m for a in args for m in PLACEHOLDER_RE.findall(a)} - PLACEHOLDERS
            if bad:
                errs.append(f"args: unknown placeholders {sorted(bad)} (known: {sorted(PLACEHOLDERS)})")
            if any("{state}" in a for a in args) and not entry.get("state"):
                errs.append("args use {state}: set \"state\": true")
            if any("{python}" in a for a in args) and runtime == "node" and "python" not in entry:
                errs.append("args use {python}: add \"python\": {\"packages\": [...]} (a node server has no Python)")
            if any("{downloads}" in a for a in args) and not entry.get("downloads"):
                errs.append("args use {downloads}: add \"downloads\"")
            if any("{outbox}" in a for a in args) and not entry.get("outbox"):
                errs.append("args use {outbox}: set \"outbox\": true")
        env = entry.get("env", {})
        if not isinstance(env, dict) or not all(isinstance(k, str) and ENV_RE.match(k) and isinstance(v, str)
                                                for k, v in env.items()):
            errs.append("env: an object of UPPER_CASE names to strings")
        else:
            secretish = sorted(k for k in env if SECRETISH_RE.search(k))
            if secretish:
                errs.append(f"env {secretish}: looks secret; list the name in \"secrets\" instead")
        secrets = entry.get("secrets", [])
        if not _strings(secrets) or not all(ENV_RE.match(s) for s in secrets):
            errs.append("secrets: a list of UPPER_CASE variable names (values never go in the repo)")
        elif isinstance(env, dict) and set(secrets) & set(env):
            errs.append("a variable can't be both in env and secrets")
        execs = entry.get("executables", [])
        if not _strings(execs):
            errs.append("executables: a list of file names")
        else:
            for f in execs:
                if "/" in f or f.startswith(".") or not (directory / f).is_file():
                    errs.append(f"executables: {f!r} is not a file in {directory.name}/")
        if not MEMORY_RE.match(str(entry.get("memory_max", DEFAULT_MEMORY))):
            errs.append("memory_max: like 300M or 1G")
        if not isinstance(entry.get("state", False), bool):
            errs.append("state: true or false")
        if not isinstance(entry.get("outbox", False), bool):
            errs.append("outbox: true or false")
        errs += extra_errors(entry, directory, root)
        if "python" in entry:
            errs += python_errors(entry, directory)
        errs += lock_option_errors(entry)
        errs += _check_pins(entry, directory)

    tools = entry.get("tools", {})
    if not isinstance(tools, dict) or set(tools) - {"allow", "deny"}:
        errs.append("tools: {\"allow\": [...], \"deny\": [...]}")
    else:
        for k in ("allow", "deny"):
            if k in tools and (not _strings(tools[k]) or not all(TOOL_RE.match(t) for t in tools[k])):
                errs.append(f"tools.{k}: a list of tool names")
        if _strings(tools.get("allow", [])) and _strings(tools.get("deny", [])) and \
                set(tools.get("allow", [])) & set(tools.get("deny", [])):
            errs.append("tools: a tool can't be both allowed and denied")
    providers = entry.get("providers", known_providers(root))
    if not _strings(providers) or set(providers) - set(known_providers(root)):
        errs.append(f"providers: some of {known_providers(root)}")
    accounts = entry.get("accounts")
    if accounts is not None and (not _strings(accounts) or not accounts):
        errs.append("accounts: a list of account names (leave it out for every account)")
    t = entry.get("startup_timeout_sec")
    if t is not None and (not isinstance(t, int) or isinstance(t, bool) or not 1 <= t <= 300):
        errs.append("startup_timeout_sec: 1-300")
    return errs


def _check_pins(entry, directory):
    """The lock file pins exactly what server.json says."""
    errs = []
    if entry["runtime"] == "node":
        integrity = entry.get("integrity")
        if not isinstance(integrity, str) or not integrity.startswith("sha512-"):
            errs.append("integrity: the npm tarball's sha512-... (npm view <pkg>@<version> dist.integrity)")
        lock_path = directory / "package-lock.json"
        try:
            lock = json.loads(lock_path.read_text())
        except (OSError, ValueError):
            return errs + ["package-lock.json missing or invalid: run scripts/mcp-lock.sh " + directory.name]
        pkgs = lock.get("packages", {})
        root_deps = pkgs.get("", {}).get("dependencies", {})
        if root_deps != {entry.get("package"): entry.get("version")}:
            errs.append("package-lock.json is for other dependencies: run scripts/mcp-lock.sh " + directory.name)
        main = pkgs.get(f"node_modules/{entry.get('package')}", {})
        if main.get("version") != entry.get("version") or main.get("integrity") != integrity:
            errs.append("package-lock.json's version/integrity differ from server.json")
        unpinned = [k for k, v in pkgs.items() if k and not v.get("link") and not v.get("integrity")]
        if unpinned:
            errs.append(f"package-lock.json entries without integrity: {unpinned[:3]}")
    else:
        req = directory / "requirements.txt"
        errs += requirements_errors(req, entry.get("package"), entry.get("version"))
        if not errs and _strings(entry.get("with", [])):
            for p in entry.get("with", []):
                m = PIN_RE.match(p)
                if m:
                    errs += requirements_errors(req, m.group(1), m.group(2))
        if not errs and _strings(entry.get("omit", [])):
            pinned = set(requirement_names(req.read_text()))
            left = sorted(o for o in entry.get("omit", []) if canonical(o) in pinned)
            if left:
                errs.append(f"requirements.txt still pins omitted {left}: run scripts/mcp-lock.sh {directory.name}")
    return errs


def download_specs(entry):
    """[(name, arch, url, sha256)] of a server's "downloads"; raises RegistryError."""
    dl = entry.get("downloads", {})
    if not isinstance(dl, dict) or not dl:
        raise RegistryError("downloads: {\"<name>\": {\"arm64\": {\"url\": ..., \"sha256\": ...}}}")
    out = []
    for name, per_arch in dl.items():
        if not DOWNLOAD_NAME_RE.match(name):
            raise RegistryError(f"downloads: name {name!r}: lowercase letters, digits and -")
        if not isinstance(per_arch, dict) or not per_arch or set(per_arch) - set(ARCHES):
            raise RegistryError(f"downloads.{name}: an object keyed by {', '.join(ARCHES)}")
        for arch, spec in per_arch.items():
            if not isinstance(spec, dict) or set(spec) != {"url", "sha256"}:
                raise RegistryError(f"downloads.{name}.{arch}: {{\"url\", \"sha256\"}}")
            if not isinstance(spec["url"], str) or not re.match(r"^https://[^\s/]+/\S+\.zip$", spec["url"]):
                raise RegistryError(f"downloads.{name}.{arch}.url: an https:// .zip URL")
            if not isinstance(spec["sha256"], str) or not SHA256_RE.match(spec["sha256"]):
                raise RegistryError(f"downloads.{name}.{arch}.sha256: 64 lowercase hex digits")
            out.append((name, arch, spec["url"], spec["sha256"]))
    return out


def chromium_sandbox_targets(entry):
    """[(download name, path inside it)] of a server's "chromium_sandbox" (a path or a list of them; [] without
    one); raises RegistryError."""
    v = entry.get("chromium_sandbox")
    if v is None:
        return []
    values = v if isinstance(v, list) and v else [v]
    out = []
    for item in values:
        m = CHROMIUM_SANDBOX_RE.match(item) if isinstance(item, str) else None
        if not m or ".." in item.split("/"):
            raise RegistryError("chromium_sandbox: \"{downloads}/<name>/<path to the Chromium executable>\" "
                                "or a list of them")
        if m.group(1) not in (entry.get("downloads") or {}):
            raise RegistryError(f"chromium_sandbox: no download named {m.group(1)!r}")
        if item not in (entry.get("args") or []):
            raise RegistryError("chromium_sandbox: the same path must be in args (the Chromium the server runs)")
        if (m.group(1), m.group(2)) in out:
            raise RegistryError(f"chromium_sandbox: {item} is listed twice")
        out.append((m.group(1), m.group(2)))
    return out


def extra_errors(entry, directory, root=RA_ROOT):
    """with, host_lib, downloads, chromium_sandbox, apt, unit (docstring above)."""
    errs = []
    if "with" in entry:
        if entry.get("runtime") != "python":
            errs.append("with: only for python servers")
        elif not _strings(entry["with"]) or not entry["with"]:
            errs.append("with: a non-empty list of \"name==version\"")
        else:
            for p in entry["with"]:
                m = PIN_RE.match(p)
                if not m or not EXACT_VERSION_RE.match(m.group(2)):
                    errs.append(f"with: {p!r} is not name==exact-version")
    libs = entry.get("host_lib", [])
    if not _strings(libs):
        errs.append("host_lib: a list of host/lib file names")
    else:
        for f in libs:
            if not HOST_LIB_RE.match(f) or not (pathlib.Path(root) / "lib" / f).is_file():
                errs.append(f"host_lib: {f!r} is not a module in host/lib")
            elif (directory / f).exists():
                errs.append(f"host_lib: {f!r} would replace {directory.name}/{f}")
    if "downloads" in entry:
        try:
            download_specs(entry)
        except RegistryError as e:
            errs.append(str(e))
    try:
        chromium_sandbox_targets(entry)
    except RegistryError as e:
        errs.append(str(e))
    apt = entry.get("apt", [])
    if not _strings(apt) or not all(APT_RE.match(p) for p in apt):
        errs.append("apt: a list of Ubuntu package names")
    unit = entry.get("unit", {})
    if not isinstance(unit, dict):
        errs.append("unit: an object of systemd settings")
    else:
        for k, v in unit.items():
            if k not in UNIT_SETTINGS:
                errs.append(f"unit: {k} is not allowed (only {', '.join(UNIT_SETTINGS)})")
            elif not isinstance(v, str):
                errs.append(f"unit.{k}: a string")
            elif k == "IPAddressDeny":
                try:
                    if not v.split():
                        raise ValueError(v)
                    for net in v.split():
                        ipaddress.ip_network(net)
                except ValueError:
                    errs.append(f"unit.IPAddressDeny: {v!r} is not a list of networks")
            elif not UNIT_SETTINGS[k].match(v):
                errs.append(f"unit.{k}: {v!r} is not allowed")
    return errs


def lock_option_errors(entry):
    """extras / omit: python servers only, plain project names."""
    errs = []
    for key in ("extras", "omit"):
        if key not in entry:
            continue
        v = entry[key]
        if entry.get("runtime") != "python":
            errs.append(f"{key}: only for python servers")
        elif not _strings(v) or not v or not all(PROJECT_RE.match(x) for x in v):
            errs.append(f"{key}: a non-empty list of names")
        elif key == "omit" and isinstance(entry.get("package"), str) and \
                canonical(entry["package"]) in {canonical(x) for x in v}:
            errs.append("omit: can't omit the package itself")
    return errs


def requirement_names(text):
    """PEP 503 names of the requirements in a pip requirements file."""
    out = []
    for chunk in re.sub(r"\\\n", " ", text).splitlines():
        line = chunk.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            out.append(canonical(re.split(r"[=<>!~\[;\s]", line, maxsplit=1)[0]))
    return out


def omit_requirements(text, omit, package):
    """A pip-compile output without the omitted requirements (each one's line, hashes and
    "# via" comments), each replaced by a one-line comment saying why it's missing."""
    drop = {canonical(o) for o in omit}
    out, skipping = [], False
    for line in text.splitlines(keepends=True):
        if line[:1] not in ("", " ", "\t", "#", "\n"):
            name = canonical(re.split(r"[=<>!~\[;\s]", line, maxsplit=1)[0])
            skipping = name in drop
            if skipping:
                pin = line.split()[0]
                out.append(f"# {pin} omitted (server.json \"omit\"): declared by {package}, left out of the install (server.json notes)\n")
                continue
        elif skipping and line[:1] in (" ", "\t"):
            continue
        else:
            skipping = False
        out.append(line)
    return "".join(out)


def python_packages(entry):
    """[(name, version)] of a "python" sidecar's top-level packages; raises RegistryError."""
    py = entry.get("python")
    if not isinstance(py, dict) or set(py) != {"packages"}:
        raise RegistryError("python: {\"packages\": [\"name==1.2.3\", ...]}")
    pkgs = py["packages"]
    if not _strings(pkgs) or not pkgs:
        raise RegistryError("python.packages: a non-empty list of \"name==version\"")
    out = []
    for p in pkgs:
        m = PIN_RE.match(p)
        if not m or not EXACT_VERSION_RE.match(m.group(2)):
            raise RegistryError(f"python.packages: {p!r} is not name==exact-version")
        out.append((m.group(1), m.group(2)))
    return out


def python_errors(entry, directory):
    """A node server's Python sidecar: well-formed, and its lock pins exactly those packages."""
    if entry.get("runtime") != "node":
        return ["python: only for node servers (a python server's {python} is its own venv)"]
    try:
        pkgs = python_packages(entry)
    except RegistryError as e:
        return [str(e)]
    path = directory / PYTHON_REQUIREMENTS
    errs = []
    for name, version in pkgs:
        errs += requirements_errors(path, name, version)
    if errs and not path.is_file():
        return [f"{PYTHON_REQUIREMENTS} missing: run scripts/mcp-lock.sh {directory.name}"]
    return errs


def requirements_errors(path, package=None, version=None):
    """A pip requirements file where every requirement is pinned (==) and hashed."""
    try:
        text = path.read_text()
    except OSError:
        return [f"{path.name} missing: run scripts/mcp-lock.sh"]
    reqs = []
    for chunk in re.sub(r"\\\n", " ", text).splitlines():
        line = chunk.split("#", 1)[0].strip()
        if not line:
            continue
        if "==" not in line or "--hash=sha256:" not in line:
            return [f"{path.name}: every requirement needs == and --hash ({line.split()[0]})"]
        req = canonical(line.split("==", 1)[0])
        reqs.append(req)
        if package and req == canonical(package):
            if line.split("==", 1)[1].split()[0] != version:
                return [f"{path.name}: {package} is not pinned to {version}"]
    if package and canonical(package) not in reqs:
        return [f"{path.name}: {package} missing"]
    return []


def canonical(project):
    """PyPI name normalization (PEP 503): curl_cffi == curl-cffi == Curl.CFFI."""
    return re.sub(r"[-_.]+", "-", project.strip()).lower()


def lock_input(name, root=RA_ROOT):
    """(package, version) of one node/python server, from its server.json alone: what
    scripts/mcp-lock.sh pins. Unlike load(), a missing or stale lock file is fine here (a new or
    upgraded server has none yet); raises RegistryError for what would make the lock wrong."""
    path = servers_dir(root) / name / "server.json"
    try:
        entry = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise RegistryError(f"{path}: {e}") from e
    if not isinstance(entry, dict) or entry.get("name") != name:
        raise RegistryError(f"{path}: \"name\" must be {name!r}")
    if entry.get("runtime") not in ("node", "python"):
        raise RegistryError(f"{name}: runtime {entry.get('runtime')!r} has nothing to lock")
    package, version = entry.get("package"), entry.get("version")
    if not isinstance(package, str) or not package:
        raise RegistryError(f"{name}: package: required")
    if not isinstance(version, str) or not EXACT_VERSION_RE.match(version):
        raise RegistryError(f"{name}: version {version!r}: an exact version (no ranges, no latest)")
    return entry["runtime"], package, version


def lock_requirement(name, root=RA_ROOT):
    """A python server's top-level requirements for scripts/mcp-lock.sh, one per line: the package
    with its extras ("flights[mcp]==0.11.1"), then its "with" packages; and its "omit" list. From
    its server.json alone, like lock_input()."""
    runtime, package, version = lock_input(name, root)
    if runtime != "python":
        raise RegistryError(f"{name}: runtime {runtime!r} isn't python")
    entry = json.loads((servers_dir(root) / name / "server.json").read_text())
    errs = lock_option_errors(entry)
    if errs:
        raise RegistryError(f"{name}: {'; '.join(errs)}")
    errs = extra_errors(entry, servers_dir(root) / name, root)
    if errs:
        raise RegistryError(f"{name}: {'; '.join(errs)}")
    extras = entry.get("extras", [])
    top = f"{package}[{','.join(extras)}]=={version}" if extras else f"{package}=={version}"
    return "\n".join([top] + list(entry.get("with", []))), entry.get("omit", [])


def lock_python_input(name, root=RA_ROOT):
    """The "python" sidecar packages of one server, from its server.json alone (for
    scripts/mcp-lock.sh, like lock_input()): ["name==version", ...], [] without a sidecar."""
    lock_input(name, root)
    entry = json.loads((servers_dir(root) / name / "server.json").read_text())
    if "python" not in entry:
        return []
    if entry["runtime"] != "node":
        raise RegistryError(f"{name}: python: only for node servers")
    return [f"{n}=={v}" for n, v in python_packages(entry)]


def load(root=RA_ROOT, *, allowlist=None):
    """Every server.json, validated, sorted by name. Raises RegistryError listing all problems."""
    root = pathlib.Path(root)
    out, errs = [], []
    for d in sorted(p for p in servers_dir(root).glob("*") if p.is_dir()):
        if allowlist is not None and d.name not in allowlist:
            continue
        try:
            entry = json.loads((d / "server.json").read_text())
        except (OSError, ValueError) as e:
            errs.append(f"{d.name}/server.json: {e}")
            continue
        problems = validate(entry, d, root)
        errs += [f"{d.name}: {p}" for p in problems]
        if not problems:
            out.append(normalize(entry, d, root))
    ports = {}
    for s in out:
        if s.get("port") is not None:
            if s["port"] in ports:
                errs.append(f"{s['name']}: port {s['port']} already used by {ports[s['port']]}")
            ports[s["port"]] = s["name"]
    if errs:
        raise RegistryError("; ".join(errs))
    return out


def instance_allowlist(root=RA_ROOT):
    """Load the root-owned switch file, reporting policy errors alongside registry errors."""
    import host_config

    switches = host_config.instance_policy()
    try:
        return switches.mcp_allowlist(switches.load(root))
    except switches.SwitchError as exc:
        raise RegistryError(str(exc)) from None


def excluded(root, allowlist):
    if allowlist is None:
        return set()
    import host_config

    return host_config.instance_policy().mcp_server_names(root) - allowlist


def filter_guidance(text, enabled_names):
    """Render Markdown blocks gated on individual shared MCP servers."""
    return re.sub(r"^<!-- mcp: ([a-z0-9_-]+) -->\n(.*?)^<!-- /mcp -->\n",
                  lambda m: m[2] if m[1] in enabled_names else "", text, flags=re.M | re.S)


def normalize(entry, directory, root=RA_ROOT):
    """server.json with defaults filled in, plus "dir"."""
    s = dict(entry)
    s["dir"] = str(directory)
    s.setdefault("tools", {})
    s["tools"] = {"allow": list(s["tools"].get("allow", [])), "deny": list(s["tools"].get("deny", []))}
    s.setdefault("providers", known_providers(root))
    s.setdefault("accounts", None)  # None: every configured account
    if s["runtime"] != "remote":
        s.setdefault("python", None)
        for k, v in (("args", []), ("env", {}), ("secrets", []), ("executables", []),
                     ("memory_max", DEFAULT_MEMORY), ("state", False), ("with", []), ("host_lib", []),
                     ("downloads", {}), ("apt", []), ("unit", {}), ("outbox", False),
                     ("chromium_sandbox", None)):
            s.setdefault(k, v)
    return s


def enabled(servers):
    return [s for s in servers if s["enabled"]]


def local(servers):
    return [s for s in servers if s["runtime"] != "remote"]


def url(server):
    """The streamable-HTTP URL agents connect to."""
    if server["runtime"] == "remote":
        return server["url"]
    return f"http://127.0.0.1:{server['port']}/mcp"


def wanted(server, provider, account):
    """Should (provider, account) have this server registered?"""
    return (server["enabled"] and provider in server["providers"]
            and (server["accounts"] is None or account in server["accounts"]))


def install_hash(server, root=RA_ROOT):
    """Content hash of what an install of this server is built from (its directory + the pinned
    runtimes): the install dir's name, so a changed pin builds a fresh dir instead of patching one."""
    h = hashlib.sha256()
    rt = runtimes(root)
    h.update(json.dumps({"node": rt.get("node"), "bridge": rt.get("bridge")}, sort_keys=True).encode())
    d = pathlib.Path(server["dir"])
    for f in sorted(p for p in d.rglob("*") if p.is_file()):
        h.update(str(f.relative_to(d)).encode() + b"\0" + f.read_bytes() + b"\0")
    for f in server.get("host_lib", []):  # copied into the build
        h.update(b"host_lib\0" + f.encode() + b"\0" + (pathlib.Path(root) / "lib" / f).read_bytes())
    if server.get("runtime") == "node":  # copied into every node build
        h.update((pathlib.Path(root) / MCP_DIR / "localhost.mjs").read_bytes())
    if server.get("transport") == "stdio":
        h.update((pathlib.Path(root) / MCP_DIR / rt["bridge"]["requirements"]).read_bytes())
    if has_venv(server):  # a venv only runs on the Python it was made with: an OS upgrade rebuilds
        h.update(b"python\0" + system_python().encode())
    return h.hexdigest()[:16]


def system_python():
    """Which Python SYSTEM_PYTHON is (e.g. /usr/bin/python3.12), whoever asks."""
    return os.path.realpath(SYSTEM_PYTHON)


def has_venv(server):
    """Does this server's install have a Python venv ({python})?"""
    return server.get("runtime") == "python" or bool(server.get("python"))


def main(argv):
    """mcp_registry.py check [ROOT]: validate the registry (exit 1 with the problems).
    mcp_registry.py python-packages NAME: a server's "python" packages, one per line (mcp-lock.sh).
    mcp_registry.py requirement NAME: a python server's requirements, with extras and "with" (mcp-lock.sh).
    mcp_registry.py omit NAME FILE: drop the server's "omit" packages from a lock file (mcp-lock.sh)."""
    try:
        if argv[:1] == ["python-packages"] and len(argv) == 2:
            print("\n".join(lock_python_input(argv[1])))
            return 0
        if argv[:1] == ["requirement"] and len(argv) == 2:
            print(lock_requirement(argv[1])[0])
            return 0
        if argv[:1] == ["omit"] and len(argv) == 3:
            omit = lock_requirement(argv[1])[1]
            if omit:
                path = pathlib.Path(argv[2])
                path.write_text(omit_requirements(path.read_text(), omit, lock_input(argv[1])[1]))
            return 0
    except RegistryError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if not argv or argv[0] != "check" or len(argv) > 2:
        print(main.__doc__, file=sys.stderr)
        return 2
    try:
        servers = load(pathlib.Path(argv[1]) if len(argv) == 2 else RA_ROOT)
    except RegistryError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    for s in servers:
        print(f"{s['name']}: {'enabled' if s['enabled'] else 'disabled'}, {s['runtime']}, {url(s)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

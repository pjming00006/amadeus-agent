#!/usr/bin/env python3
"""Local MCP servers: install (root), run (each as its own ra-mcp-NAME user, via systemd), probe. docs/MCP.md.

  mcp_runtime.py install        root, from `agentctl install`: the ra-mcp build user and one ra-mcp-NAME
                                user per server, the pinned Node and bridge, every enabled local server's
                                package, the ra-mcp@ unit + per-server drop-ins; (re)starts changed
                                servers, stops removed ones
  mcp_runtime.py exec NAME      ra-mcp@NAME.service's ExecStart: a clean environment, then exec the
                                server (stdio servers behind the bridge) on 127.0.0.1:<port>
  mcp_runtime.py status         any user: unit state, listener, MCP initialize + tools/list;
                                agentctl adds which accounts have it (lib/mcp_host/mcp_sync.py)
  mcp_runtime.py brief          one line for `agentctl status` and Telegram /host
  mcp_runtime.py package-json NAME   the package.json a node server's lock is made from (mcp-lock.sh)

Layout (MCP_HOME, root-owned, read-only to the servers):
  /opt/ra-mcp/node/<version>/          Node from nodejs.org, sha256-checked (host/mcp/runtimes.json)
  /opt/ra-mcp/bridge/<hash>/venv/      mcp-proxy and its deps, pip --require-hashes, wheels only
  /opt/ra-mcp/servers/<name>/<hash>/   one server: node_modules/ (npm ci --ignore-scripts from the
                                       committed package-lock.json) or venv/, files/ (its registry dir
                                       + its "host_lib" modules), pyenv/ (a node server's "python"
                                       sidecar, its own venv: {python}), downloads/<name> (links: {downloads})
  /opt/ra-mcp/downloads/<sha256>/      a server.json "downloads" zip, sha256-checked and unpacked
<hash> is mcp_registry.install_hash(): a changed pin builds a new dir; old ones are deleted.
Package managers run as ra-mcp (never root), with install scripts off; the result is then chowned
to root, so the running server can't modify its own code.

Chromium's sandbox (server.json "chromium_sandbox"): lib/mcp_host/mcp_apparmor.py loads an AppArmor userns profile for
that one pinned binary; the unit's drop-in adds mcp_registry.CHROMIUM_SANDBOX_UNIT.

Secrets: /srv/agent/secrets/mcp/<name>.env (root 600, KEY=value lines). systemd reads it as root
(EnvironmentFile); `exec` passes on only the names the server.json lists.

Stdlib only; no network except the downloads in `install`.
"""

import hashlib
import json
import os
import pathlib
import platform
import pwd
import shutil
import subprocess
import sys
import stat
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

sys.dont_write_bytecode = True  # no __pycache__ in the deployed bundle (root runs install)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import laptop_mcp_auth as laptop_auth  # noqa: E402
from mcp_host import mcp_apparmor  # noqa: E402
from mcp_host import mcp_registry as reg  # noqa: E402

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
MCP_HOME = pathlib.Path(os.environ.get("RA_MCP_HOME", "/opt/ra-mcp"))
SECRETS = pathlib.Path("/srv/agent/secrets/mcp")
USER = "ra-mcp"  # the build user: package managers run as it; no server runs as it
UNIT_TEMPLATE = "ra-mcp@.service"
CHECK_TEMPLATE = "remote-agent-mcp-check@.service"
SYSTEMD = pathlib.Path("/etc/systemd/system")
NODE_URL = "https://nodejs.org/dist/{v}/node-{v}-linux-{arch}.tar.xz"
PROTOCOL = "2025-06-18"
COMPLETE = ".complete"
OUTBOX = pathlib.Path("/run/ra-mcp")


def log(msg):
    print(f"[mcp] {msg}", file=sys.stderr, flush=True)


def deploy_note(what, unit_name):
    """One line of agentctl install's restart summary on stdout ("RA_DEPLOY <what> <unit>", agentctl deploy_note)."""
    print(f"RA_DEPLOY {what} {unit_name}", flush=True)


def unit(name):
    return f"ra-mcp@{name}.service"


def run_user(name):
    """The system user ra-mcp@NAME runs as (the unit template's User=ra-mcp-%i)."""
    return f"ra-mcp-{name}"


def arch():
    return {"aarch64": "arm64", "arm64": "arm64", "x86_64": "x64"}.get(platform.machine(), platform.machine())


# --- paths (shared by install and exec) -----------------------------------------------------

def node_dir(rt, home=MCP_HOME):
    return home / "node" / rt["node"]["version"]


def bridge_dir(root=RA_ROOT, home=MCP_HOME):
    rt = reg.runtimes(root)
    req = (root / reg.MCP_DIR / rt["bridge"]["requirements"]).read_bytes()
    return home / "bridge" / hashlib.sha256(req).hexdigest()[:16]


def server_dir(server, root=RA_ROOT, home=MCP_HOME):
    return home / "servers" / server["name"] / reg.install_hash(server, root)


def python_bin(server, inst):
    """The interpreter {python} stands for: a python server's venv, a node server's pyenv."""
    if server["runtime"] == "python":
        return inst / "venv/bin/python"
    if server.get("python"):
        return inst / "pyenv/bin/python"
    return None


def complete(d):
    return (d / COMPLETE).is_file()


def download_dir(sha256, home=MCP_HOME):
    return home / "downloads" / sha256[:16]


def downloads_for(server, a=None):
    """{name: (url, sha256)} of a server's downloads for this machine's architecture (a)."""
    a = a or arch()
    out = {}
    for name, spec_arch, url, sha in (reg.download_specs(server) if server.get("downloads") else []):
        if spec_arch == a:
            out[name] = (url, sha)
    missing = sorted(set(server.get("downloads") or {}) - set(out))
    if missing:
        raise RuntimeError(f"{server['name']}: downloads {missing} have no pin for {a}")
    return out


# --- exec: what ra-mcp@NAME runs ------------------------------------------------------------

def node_entry(inst, package, bin_name):
    """Absolute path of the package's bin script (package.json "bin": a string or {name: path})."""
    pkg_dir = inst / "node_modules" / package
    meta = json.loads((pkg_dir / "package.json").read_text())
    b = meta.get("bin")
    rel = b if isinstance(b, str) else (b or {}).get(bin_name)
    if not rel:
        raise SystemExit(f"{package} has no bin {bin_name!r}")
    return pkg_dir / rel


def command(server, environ=None, root=RA_ROOT, home=MCP_HOME):
    """(argv, env) for the server process. Raises SystemExit with a message when it can't run."""
    environ = os.environ if environ is None else environ
    if server["runtime"] == "remote":
        raise SystemExit(f"{server['name']} is a remote server: nothing runs on this host")
    inst = server_dir(server, root, home)
    if not complete(inst):
        raise SystemExit(f"{server['name']} is not installed at {inst} (run: sudo agentctl install)")
    rt = reg.runtimes(root)
    state = environ.get("STATE_DIRECTORY", "") if server["state"] else ""
    py = python_bin(server, inst)
    outbox = (environ.get("RUNTIME_DIRECTORY") or str(OUTBOX / server["name"])) if server["outbox"] else ""
    subst = {"port": str(server["port"]), "files": str(inst / "files"), "state": state,
             "python": str(py) if py else "", "downloads": str(inst / "downloads"), "outbox": outbox}
    args = [a.format(**subst) for a in server["args"]]
    path = ["/usr/bin", "/bin"]
    if server["runtime"] == "node":
        nbin = node_dir(rt, home) / "bin"
        path.insert(0, str(nbin))
        cmd = [str(nbin / "node"), f"--import=file://{inst / 'localhost.mjs'}",
               str(node_entry(inst, server["package"], server["bin"]))] + args
    else:
        vbin = inst / "venv" / "bin"
        path.insert(0, str(vbin))
        cmd = [str(vbin / server["bin"])] + args
    env = {"PATH": ":".join(path), "LANG": "C.UTF-8", "NODE_ENV": "production",
           # No state: a HOME that doesn't exist on a read-only root, so nothing can be saved
           # (e.g. a login token through a server's own web page).
           "HOME": state or "/nonexistent", "PORT": str(server["port"])}
    if state:
        env["XDG_CONFIG_HOME"] = env["XDG_CACHE_HOME"] = state
    if environ.get("CREDENTIALS_DIRECTORY"):  # systemd LoadCredential= from a root-written drop-in (the home line)
        env["CREDENTIALS_DIRECTORY"] = environ["CREDENTIALS_DIRECTORY"]
    env.update(server["env"])
    missing = [k for k in server["secrets"] if not environ.get(k)]
    if missing:
        raise SystemExit(f"{server['name']}: secrets {missing} not set; add them to "
                         f"{SECRETS}/{server['name']}.env (docs/MCP.md, Secrets)")
    env.update({k: environ[k] for k in server["secrets"]})
    if server["transport"] == "stdio":
        bridge = bridge_dir(root, home) / "venv" / "bin" / "mcp-proxy"
        cmd = [str(bridge), "--host", "127.0.0.1", "--port", str(server["port"]),
               "--pass-environment", "--"] + cmd
    return cmd, env


def find(name, root=RA_ROOT):
    for s in reg.load(root, allowlist={name}):
        if s["name"] == name:
            return s
    raise SystemExit(f"no MCP server {name!r} in {reg.servers_dir(root)}")


def cmd_exec(name):
    # The separate systemd prerequisite checks instance policy before credentials load.
    # This process runs in the service sandbox and can only read the registry.
    server = find(name)
    if not server["enabled"]:
        raise SystemExit(f"{name} is disabled in its server.json")
    argv, env = command(server)
    os.execve(argv[0], argv, env)


# --- install (root) -------------------------------------------------------------------------

def run(argv, **kw):
    subprocess.run(argv, check=True, **kw)


# needrestart lists services with stale libraries but never restarts them (an install here once restarted
# the dev-job worker mid-job); lib/needrestart.conf excludes our units too. Same env as agentctl's apt_get.
APT_ENV = {"NEEDRESTART_MODE": "l", "DEBIAN_FRONTEND": "noninteractive"}


def apt_get(*args, check=True):
    """apt-get args (root) with APT_ENV, output dropped; returns the exit code when check=False."""
    return subprocess.run(["apt-get", *args], check=check, stdout=subprocess.DEVNULL,
                          env=dict(os.environ, **APT_ENV)).returncode


def as_user(argv, cwd, extra_env=None):
    """argv as the ra-mcp user with a minimal environment (package managers: never as root)."""
    env = {"PATH": "/usr/bin:/bin", "HOME": str(cwd / ".home"), "LANG": "C.UTF-8"}
    env.update(extra_env or {})
    if os.geteuid() == 0:
        argv = ["runuser", "-u", USER, "--", "env", "-i"] + [f"{k}={v}" for k, v in env.items()] + argv
        env = None
    run(argv, cwd=cwd, env=env)


def ensure_user(name=USER, comment="remote-agent MCP server builds"):
    """A system user with its own group, no home and no login (the build user, or a server's run_user)."""
    try:
        pwd.getpwnam(name)
    except KeyError:
        run(["useradd", "--system", "--user-group", "--no-create-home", "--home-dir", "/nonexistent",
             "--shell", "/usr/sbin/nologin", "--comment", comment, name])
        log(f"created system user {name}")


def ensure_packages():
    """libatomic1: Node's arm64 build links it; Ubuntu's minimal images don't ship it."""
    if subprocess.run(["dpkg", "-s", "libatomic1"], capture_output=True).returncode != 0:
        apt_get("install", "-y", "-q", "libatomic1")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_node(rt, home=MCP_HOME):
    d = node_dir(rt, home)
    if complete(d):
        return d
    a = arch()
    want = rt["node"]["sha256"].get(a)
    if not want:
        raise RuntimeError(f"no pinned Node sha256 for {a} in runtimes.json")
    url = NODE_URL.format(v=rt["node"]["version"], arch=a)
    log(f"installing Node {rt['node']['version']} ({a})")
    with tempfile.TemporaryDirectory() as tmp:
        tarball = pathlib.Path(tmp) / "node.tar.xz"
        with urllib.request.urlopen(url, timeout=120) as r, open(tarball, "wb") as f:
            shutil.copyfileobj(r, f)
        got = sha256_file(tarball)
        if got != want:
            raise RuntimeError(f"Node tarball sha256 {got} != pinned {want}")
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
        run(["tar", "-xJf", str(tarball), "-C", str(d), "--strip-components=1", "--no-same-owner"])
    (d / COMPLETE).write_text(want + "\n")
    return d


def fresh_build_dir(d):
    """An empty dir owned by ra-mcp (where the package manager writes), at its final path: venv
    scripts hard-code their path, so builds are never moved."""
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    (d / ".home").mkdir()
    if os.geteuid() == 0:
        run(["chown", "-R", f"{USER}:{USER}", str(d)])


def seal(d):
    """Hand a finished build to root (read-only to ra-mcp) and mark it complete."""
    shutil.rmtree(d / ".home", ignore_errors=True)
    if os.geteuid() == 0:
        run(["chown", "-R", "root:root", str(d)])
    run(["chmod", "-R", "u+rwX,go+rX,go-w", str(d)])
    (d / COMPLETE).write_text(time.strftime("%Y-%m-%dT%H:%M:%SZ\n", time.gmtime()))


def pip_install(d, requirements, venv="venv"):
    """A new stdlib venv at d/<venv> (one per purpose, never shared, never system pip) with
    exactly the hash-locked wheels of requirements."""
    as_user([reg.SYSTEM_PYTHON, "-m", "venv", str(d / venv)], d)
    as_user([str(d / venv / "bin/pip"), "install", "--quiet", "--disable-pip-version-check", "--no-cache-dir",
             "--require-hashes", "--no-deps", "--only-binary=:all:", "-r", str(requirements)], d)


def ensure_apt(packages):
    """Ubuntu packages a server lists in "apt" (root; only the missing ones, one apt-get call;
    a failure refreshes the package lists once and retries)."""
    missing = [p for p in packages
               if subprocess.run(["dpkg", "-s", p], capture_output=True).returncode != 0]
    if not missing:
        return
    log(f"installing Ubuntu packages: {' '.join(missing)}")
    args = ("install", "-y", "-q", "--no-install-recommends", *missing)
    if apt_get(*args, check=False) != 0:
        apt_get("update", "-q")
        apt_get(*args)


def unpack_zip(zip_path, dest):
    """Unpack a zip into dest, dropping its single top folder (if it has one). Refuses absolute
    paths, "..", and links; keeps the executable bit, nothing else of the stored modes."""
    with zipfile.ZipFile(zip_path) as z:
        infos = [i for i in z.infolist() if i.filename.strip("/")]
        parts = [pathlib.PurePosixPath(i.filename).parts for i in infos]
        tops = {p[0] for p in parts}
        strip = 1 if len(tops) == 1 and all(len(p) > 1 or i.is_dir() for p, i in zip(parts, infos)) else 0
        for info, p in zip(infos, parts):
            if info.filename.startswith("/") or ".." in p or "\\" in info.filename:
                raise RuntimeError(f"{zip_path.name}: unsafe path {info.filename!r}")
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise RuntimeError(f"{zip_path.name}: links aren't allowed ({info.filename!r})")
            rel = p[strip:]
            if not rel:
                continue
            target = dest.joinpath(*rel)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            os.chmod(target, 0o755 if mode & 0o111 else 0o644)


def ensure_download(url, sha256, home=MCP_HOME):
    """A pinned zip, downloaded, checked and unpacked once into /opt/ra-mcp/downloads/<sha256>/
    (as root: it's only unpacked here, never run). Raises RuntimeError on a hash mismatch."""
    d = download_dir(sha256, home)
    if complete(d):
        return d
    log(f"downloading {url}")
    (home / "downloads").mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=home / "downloads") as tmp:
        zpath = pathlib.Path(tmp) / "download.zip"
        with urllib.request.urlopen(url, timeout=300) as r, open(zpath, "wb") as f:  # noqa: S310 (pinned https URL)
            shutil.copyfileobj(r, f)
        got = sha256_file(zpath)
        if got != sha256:
            raise RuntimeError(f"{url}: sha256 {got} != pinned {sha256}")
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
        unpack_zip(zpath, d)
    run(["chmod", "-R", "u+rwX,go+rX,go-w", str(d)])
    (d / COMPLETE).write_text(sha256 + "\n")
    return d


def ensure_bridge(root=RA_ROOT, home=MCP_HOME):
    d = bridge_dir(root, home)
    if complete(d):
        return d
    rt = reg.runtimes(root)
    log(f"installing the stdio bridge {rt['bridge']['package']} {rt['bridge']['version']}")
    fresh_build_dir(d)
    pip_install(d, root / reg.MCP_DIR / rt["bridge"]["requirements"])
    seal(d)
    return d


def package_json(server):
    """The package.json the committed package-lock.json was made from (scripts/mcp-lock.sh)."""
    return {"name": f"ra-mcp-{server['name']}", "private": True,
            "dependencies": {server["package"]: server["version"]}}


def lock_package_json(name, root=RA_ROOT):
    """package_json() for mcp-lock.sh, from the server's own server.json only (its lock may be
    missing or stale: that's why it is being locked)."""
    runtime, package, version = reg.lock_input(name, root)
    if runtime != "node":
        raise reg.RegistryError(f"{name} is a {runtime} server: no package.json")
    return package_json({"name": name, "package": package, "version": version})


def ensure_server(server, rt, root=RA_ROOT, home=MCP_HOME):
    d = server_dir(server, root, home)
    if complete(d):
        return d, False
    log(f"installing {server['name']}: {server['package']} {server['version']}")
    fresh_build_dir(d)
    src = pathlib.Path(server["dir"])
    shutil.copytree(src, d / "files")
    for f in server.get("host_lib", []):
        shutil.copy(root / "lib" / f, d / "files" / f)
    links = {name: ensure_download(url, sha, home) for name, (url, sha) in downloads_for(server).items()}
    if links:
        (d / "downloads").mkdir()
        for name, target in links.items():
            (d / "downloads" / name).symlink_to(target)
    if server["runtime"] == "node":
        (d / "package.json").write_text(json.dumps(package_json(server), indent=2) + "\n")
        shutil.copy(src / "package-lock.json", d / "package-lock.json")
        shutil.copy(root / reg.MCP_DIR / "localhost.mjs", d / "localhost.mjs")
        if os.geteuid() == 0:
            run(["chown", "-R", f"{USER}:{USER}", str(d)])
        nbin = node_dir(rt, home) / "bin"
        # npm ci: exactly the lock file, every tarball checked against its integrity hash;
        # --ignore-scripts: no package code runs at install time.
        as_user([str(nbin / "npm"), "ci", "--ignore-scripts", "--omit=dev", "--no-audit", "--no-fund",
                 "--no-update-notifier"], d,
                {"PATH": f"{nbin}:/usr/bin:/bin", "npm_config_cache": str(d / ".home/npm-cache")})
        lock = json.loads((d / "node_modules/.package-lock.json").read_text())
        got = lock["packages"].get(f"node_modules/{server['package']}", {})
        if got.get("version") != server["version"] or got.get("integrity") != server["integrity"]:
            raise RuntimeError(f"{server['name']}: installed {got.get('version')} {got.get('integrity')} "
                               "doesn't match server.json")
        if server.get("python"):
            log(f"installing {server['name']}'s Python env ({', '.join(server['python']['packages'])})")
            pip_install(d, d / "files" / reg.PYTHON_REQUIREMENTS, "pyenv")
    else:
        if os.geteuid() == 0:
            run(["chown", "-R", f"{USER}:{USER}", str(d)])
        pip_install(d, d / "files/requirements.txt")
    for f in server["executables"]:
        os.chmod(d / "files" / f, 0o755)  # the bundle zip doesn't keep file modes
    seal(d)
    return d, True


# --- Chromium's sandbox: an AppArmor userns profile for the pinned binary -------------------------

def chromium_binaries(server, home=MCP_HOME):
    """The real paths of a "chromium_sandbox" server's Chromiums (under their downloads' dirs); [] without."""
    dl = downloads_for(server) if server.get("downloads") else {}
    return [download_dir(dl[name][1], home) / rel for name, rel in reg.chromium_sandbox_targets(server)]


def ensure_chromium_profile(server, home=MCP_HOME):
    """mcp_apparmor.ensure() for a "chromium_sandbox" server's binaries (removes the profile without one);
    True if it changed (the unit then restarts)."""
    binaries = chromium_binaries(server, home)
    if not binaries:
        return mcp_apparmor.remove(server["name"], log)
    return mcp_apparmor.ensure(server["name"], binaries, write_if_changed, log)


def unit_text(root=RA_ROOT, template=UNIT_TEMPLATE):
    return (root / "systemd" / template).read_text().replace("@RA_ROOT@", str(root))


def dropin_text(server, root=RA_ROOT):
    lines = ["# Written by host/lib/mcp_host/mcp_runtime.py install from host/mcp/servers/"
             f"{server['name']}/server.json; changes are overwritten.",
             "[Service]",
             f"Environment=RA_MCP_HASH={reg.install_hash(server, root)}",
             f"MemoryMax={server['memory_max']}"]
    if server["name"] == laptop_auth.NAME:
        lines += [f"LoadCredential={laptop_auth.CREDENTIAL}:{laptop_auth.TOKEN_FILE}", "StateDirectoryMode=0755"]
    if server["state"]:
        lines.append(f"StateDirectory=ra-mcp/{server['name']}")
    if server.get("outbox"):  # readable by the agent user (e.g. screenshots for tg-send)
        lines += [f"RuntimeDirectory=ra-mcp/{server['name']}", "RuntimeDirectoryMode=0755"]
    if server.get("chromium_sandbox"):  # Chromium's own sandbox: what it needs, nothing more (mcp_registry)
        lines += list(reg.CHROMIUM_SANDBOX_UNIT)
    for k, v in server.get("unit", {}).items():  # only reg.UNIT_SETTINGS, checked by the registry
        lines.append(f"{k}={v}")
    if server["secrets"]:
        lines.append(f"EnvironmentFile=-{SECRETS}/{server['name']}.env")
    return "\n".join(lines) + "\n"


def write_if_changed(path, text):
    try:
        if path.read_text() == text:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)
    return True


def systemctl(*args, check=False):
    return subprocess.run(["systemctl", *args], capture_output=True, text=True, check=check)


def managed_units():
    """Names of ra-mcp@NAME units systemd knows (loaded or enabled)."""
    out = systemctl("list-units", "--all", "--plain", "--no-legend", "ra-mcp@*.service").stdout
    out += systemctl("list-unit-files", "--plain", "--no-legend", "ra-mcp@*.service").stdout
    names = set()
    for line in out.splitlines():
        u = line.split()[0] if line.split() else ""
        if u.startswith("ra-mcp@") and u.endswith(".service") and u != UNIT_TEMPLATE:
            names.add(u[len("ra-mcp@"):-len(".service")])
    names |= {p.name[len("ra-mcp@"):-len(".service.d")] for p in SYSTEMD.glob("ra-mcp@?*.service.d")}
    return names


def gc(servers, failed=(), root=RA_ROOT, home=MCP_HOME):
    """Delete builds nothing uses any more (old pins, removed servers, old runtimes). servers: every
    enabled local server; a failed one keeps all its builds (its unit may still run an old one)."""
    keep = {server_dir(s, root, home) for s in servers}
    for d in (home / "servers").glob("*/*"):
        if d not in keep and d.parent.name not in failed:
            shutil.rmtree(d, ignore_errors=True)
    for d in (home / "servers").glob("*"):
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    rt = reg.runtimes(root)
    need_node = any(s["runtime"] == "node" for s in servers)
    # An old runtime goes only once its replacement is complete (a failed download keeps it).
    current = node_dir(rt, home)
    for d in (home / "node").glob("*"):
        if d != current and (complete(current) or not need_node) or (d == current and not need_node):
            shutil.rmtree(d, ignore_errors=True)
    if not failed:  # a failed server may still run an old download
        try:
            used = {download_dir(sha, home) for s in servers for _, sha in downloads_for(s).values()}
        except RuntimeError:
            used = None
        if used is not None:
            for d in (home / "downloads").glob("*"):
                if d not in used:
                    shutil.rmtree(d, ignore_errors=True)
    need_bridge = any(s["transport"] == "stdio" for s in servers)
    current = bridge_dir(root, home)
    for d in (home / "bridge").glob("*"):
        if d != current and (complete(current) or not need_bridge) or (d == current and not need_bridge):
            shutil.rmtree(d, ignore_errors=True)


def stop_stale(wanted):
    from ra_common import trace

    failed = []
    for name in sorted(managed_units() - wanted):
        result = systemctl("disable", "--now", unit(name))
        trace.trace_write("agentctl", int(bool(result.returncode)), action="mcp.stop",
                          reason="systemctl_failed" if result.returncode else None)
        if result.returncode:
            failed.append(name)
            log(f"error: could not stop and disable {unit(name)}: {result.stderr.strip()}")
            continue
        shutil.rmtree(SYSTEMD / f"{unit(name)}.d", ignore_errors=True)
        mcp_apparmor.remove(name, log)
        log(f"stopped and disabled {unit(name)}")
        deploy_note("stopped", unit(name))
    return failed


def cmd_install(root=RA_ROOT, home=MCP_HOME):
    if os.geteuid() != 0:
        raise SystemExit("run as root (sudo agentctl install)")
    try:
        allowed = reg.instance_allowlist(root)
    except reg.RegistryError as exc:
        log(f"error: {exc}")
        return 1
    try:
        servers = reg.local(reg.enabled(reg.load(root, allowlist=allowed)))
    except reg.RegistryError as exc:
        if allowed is not None:
            stop_stale(allowed)
        log(f"error: {exc}")
        return 1
    failed = stop_stale({s["name"] for s in servers})
    rt = reg.runtimes(root)
    home.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o755)
    if servers or allowed is None:
        ensure_user()
    if servers:
        ensure_packages()
    write_if_changed(SYSTEMD / CHECK_TEMPLATE, unit_text(root, CHECK_TEMPLATE))
    changed_unit = write_if_changed(SYSTEMD / UNIT_TEMPLATE, unit_text(root))
    ready = []
    for s in servers:
        try:
            # Its own user (first: the new template needs it even if this build fails); systemd chowns an
            # existing StateDirectory to it on the next start.
            ensure_user(run_user(s["name"]), f"remote-agent MCP server {s['name']}")
            if s["runtime"] == "node":
                ensure_node(rt, home)
            if s["transport"] == "stdio":
                ensure_bridge(root, home)
            if s["apt"]:
                ensure_apt(s["apt"])
            _, built = ensure_server(s, rt, root, home)
            profile = ensure_chromium_profile(s, home)
            changed = write_if_changed(SYSTEMD / f"{unit(s['name'])}.d" / "50-registry.conf", dropin_text(s, root))
            credential = s["name"] == laptop_auth.NAME and laptop_auth.install_token()
            ready.append((s, built or changed or profile or credential))
        except (OSError, RuntimeError, subprocess.CalledProcessError, urllib.error.URLError, ValueError,
                zipfile.BadZipFile) as e:
            log(f"error: installing {s['name']} failed: {e}")
            failed.append(s["name"])
    if any(s["secrets"] for s in servers):
        SECRETS.mkdir(mode=0o700, exist_ok=True)  # under agentctl's root-only /srv/agent/secrets
    systemctl("daemon-reload", check=True)
    for s, changed in ready:
        u = unit(s["name"])
        enabled = systemctl("enable", u)
        if enabled.returncode and allowed is not None:
            failed.append(s["name"])
            log(f"error: could not enable {u}: {enabled.stderr.strip()}")
            continue
        active = systemctl("is-active", "--quiet", u).returncode == 0
        if changed or changed_unit or not active:
            r = systemctl("restart", u)
            log(f"{'re' if active else ''}started {u}" + (f": {r.stderr.strip()}" if r.returncode else ""))
            if r.returncode:
                failed.append(s["name"])
            else:
                deploy_note("restarted", u)
    gc(servers, set(failed), root, home)
    return 1 if failed else 0


# --- status ---------------------------------------------------------------------------------

def _post(url, msg, session=None, timeout=10, auth=None):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": PROTOCOL}
    if session:
        headers["Mcp-Session-Id"] = session
    req = urllib.request.Request(url, json.dumps(msg).encode(), headers)
    for key, value in (auth or {}).items():
        req.add_unredirected_header(key, value)
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (fixed http(s) URLs)
        body = r.read().decode("utf-8", "replace")
        sid = r.headers.get("Mcp-Session-Id") or session
        if "text/event-stream" in r.headers.get("Content-Type", ""):
            data = [ln[5:].strip() for ln in body.splitlines() if ln.startswith("data:")]
            body = data[-1] if data else ""
    return sid, (json.loads(body) if body.strip() else None)


def probe(url, timeout=10, auth=None):
    """MCP initialize + tools/list over streamable HTTP: (tool names, None) or (None, error)."""
    try:
        sid, init = _post(url, {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "agentctl-mcp-status", "version": "1"}}}, timeout=timeout, auth=auth)
        if not init or "result" not in init:
            return None, f"initialize failed: {(init or {}).get('error')}"
        _post(url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, sid, timeout, auth)
        _, listed = _post(url, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, sid, timeout, auth)
        tools = [t["name"] for t in (listed or {}).get("result", {}).get("tools", [])]
        if sid:  # end the session (stateful servers keep one per client otherwise)
            try:
                req = urllib.request.Request(url, method="DELETE", headers={
                    "Mcp-Session-Id": sid, "MCP-Protocol-Version": PROTOCOL})
                for key, value in (auth or {}).items():
                    req.add_unredirected_header(key, value)
                with urllib.request.urlopen(req, timeout=timeout):  # noqa: S310
                    pass
            except (urllib.error.URLError, OSError):
                pass
        return tools, None
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, str(getattr(e, "reason", e))


def listeners(port):
    """Local addresses something listens on for this TCP port (from `ss`)."""
    try:
        out = subprocess.run(["ss", "-Hltn", f"sport = :{port}"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return sorted({ln.split()[3].rsplit(":", 1)[0] for ln in out.splitlines() if len(ln.split()) >= 4})


def server_status(s, timeout=10):
    """Lines about one server (unit, listener, health)."""
    tools = s["tools"]
    out = [f"{s['name']}: {s['description']}"]
    if s["runtime"] == "remote":
        out.append(f"  remote {reg.url(s)} (hosted: no unit; the health check is anonymous, so tools that"
                   " only an account's OAuth login unlocks aren't listed: see them in claude /mcp)")
    else:
        via = " via the mcp-proxy bridge" if s["transport"] == "stdio" else ""
        out.append(f"  {s['runtime']} {s['package']} {s['version']}, {s['transport']}{via}, {reg.url(s)}")
    if not s["enabled"]:
        out.append("  disabled in server.json (not installed, not registered)")
        return out
    if s["runtime"] != "remote":
        state = systemctl("is-active", unit(s["name"])).stdout.strip() or "unknown"
        out.append(f"  unit {unit(s['name'])}: {state}")
        addrs = listeners(s["port"])
        if addrs is not None:
            bad = [a for a in addrs if a not in ("127.0.0.1", "[::ffff:127.0.0.1]")]
            out.append(f"  listening on {', '.join(addrs) or 'nothing'}"
                       + (f"  WARNING: not localhost-only ({', '.join(bad)})" if bad else ""))
    if s["name"] == laptop_auth.NAME and s["runtime"] != "remote":
        try:
            auth = laptop_auth.client_headers(s)
        except (OSError, ValueError):
            out.append("  health: FAILED (laptop-browser MCP credential unavailable)")
            return out
        names, err = probe(reg.url(s), timeout, auth=auth)
    else:
        names, err = probe(reg.url(s), timeout)
    if err:
        out.append(f"  health: FAILED ({err})")
    else:
        allowed = [n for n in names if (not tools["allow"] or n in tools["allow"]) and n not in tools["deny"]]
        out.append(f"  health: ok, {len(names)} tools, {len(allowed)} usable by agents: {', '.join(allowed)}")
        new = [n for n in names if tools["allow"] and n not in tools["allow"] and n not in tools["deny"]]
        if new:
            out.append(f"  note: tools neither allowed nor denied (not auto-approved): {', '.join(new)}")
    return out


def cmd_status(root=RA_ROOT):
    try:
        allowed = reg.instance_allowlist(root)
        servers = reg.load(root, allowlist=allowed)
    except reg.RegistryError as e:
        print(f"registry invalid: {e}")
        return 1
    disabled = reg.excluded(root, allowed)
    if not servers and not disabled:
        print("no MCP servers in the registry (host/mcp/servers/)")
    for name in sorted(disabled):
        print(f"{name}: disabled on this install")
    for s in servers:
        print("\n".join(server_status(s)))
    return 0


def brief(root=RA_ROOT):
    """One line for `agentctl status` and Telegram /host: unit state of every enabled server
    (no HTTP probe: /host must stay fast)."""
    try:
        servers = reg.enabled(reg.load(root, allowlist=reg.instance_allowlist(root)))
    except reg.RegistryError:
        return "MCP: registry invalid (agentctl mcp status)"
    parts = []
    for s in servers:
        if s["runtime"] == "remote":
            parts.append(f"{s['name']} remote")
        else:
            parts.append(f"{s['name']} {systemctl('is-active', unit(s['name'])).stdout.strip() or 'unknown'}")
    return "MCP: " + (", ".join(parts) if parts else "none")


def main(argv):
    if argv[:1] == ["install"] and len(argv) == 1:
        return cmd_install()
    if argv[:1] == ["exec"] and len(argv) == 2:
        cmd_exec(argv[1])
    if argv == ["status"]:
        return cmd_status()
    if argv[:1] == ["package-json"] and len(argv) == 2:  # for scripts/mcp-lock.sh
        try:
            print(json.dumps(lock_package_json(argv[1]), indent=2))
        except reg.RegistryError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        return 0
    if argv == ["brief"]:
        print(brief())
        return 0
    print("usage: mcp_runtime.py install | exec NAME | status | brief | package-json NAME", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

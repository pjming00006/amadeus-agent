"""`ra-sandbox review DIR`: a static checklist of a fetched third-party repo, before anything runs.

Nothing here executes or imports the repo's code: it only reads files (at most READ_LIMIT bytes
each, never following symlinks) and prints what a reviewer should look at, grouped:

  install/build hooks      package.json lifecycle scripts, setup.py, pyproject build backends,
                           Makefiles, *.sh, configure, CMake, build.rs, binding.gyp, Dockerfiles,
                           package-manager config that changes the registry (.npmrc, pip.conf...)
  URL/git dependencies     requirements with git+/URLs/-e/extra indexes, package.json git/URL/file
                           deps, PEP 508 "name @ url", Cargo git deps, go.mod replace
  download-and-execute     curl|sh, wget|bash, bash <(curl ...), iex/Invoke-WebRequest
  obfuscation              long base64 blobs, eval/exec of decoded data, hex-escape runs,
                           very long lines in source files
  binaries                 executables, libraries, archives, unknown binary files
  network endpoints        hosts named in URLs, raw IP literals
  symlinks                 absolute links or links leaving the repo (read on the host they could
                           point at ~/.ssh)
  submodules               .gitmodules (ra-sandbox fetch never fetches them)

It's a guide for the agent's own reading, not a verdict: an empty section proves nothing.
"""

import json
import os
import pathlib
import re
import stat
import tomllib

READ_LIMIT = 1024 * 1024
MAX_ITEMS = 30
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__"}

LIFECYCLE = {"preinstall", "install", "postinstall", "prepare", "preprepare", "postprepare",
             "prepublish", "prepack", "postpack", "dependencies"}
KNOWN_BACKENDS = {"setuptools.build_meta", "setuptools.build_meta:__legacy__", "hatchling.build",
                  "poetry.core.masonry.api", "poetry.masonry.api", "flit_core.buildapi", "pdm.backend",
                  "pdm.pep517.api", "maturin", "scikit_build_core.build", "mesonpy", "uv_build"}
HOOK_NAMES = {"setup.py": "runs arbitrary Python at build/install time",
              "setup.cfg": "setuptools config (check entry points / cmdclass)",
              "makefile": "Makefile targets run shell commands", "gnumakefile": "Makefile",
              "configure": "autoconf script", "cmakelists.txt": "CMake can run commands (execute_process)",
              "build.rs": "Cargo build script runs at build time", "binding.gyp": "node-gyp native build",
              "dockerfile": "Dockerfile", "justfile": "just recipes", "taskfile.yml": "task recipes",
              "noxfile.py": "nox sessions", "tox.ini": "tox commands", "conftest.py": "pytest runs it on collection",
              "gemfile": "Ruby deps", "rakefile": "Rake tasks", "build.gradle": "Gradle build script",
              "pom.xml": "Maven build (plugins)", ".envrc": "direnv runs it on cd",
              ".npmrc": "npm config (registry, scripts)", ".yarnrc": "yarn config", ".yarnrc.yml": "yarn config",
              "pip.conf": "pip config (index)", ".pypirc": "PyPI config", ".pre-commit-config.yaml": "pre-commit hooks"}
HOOK_SUFFIXES = {".sh": "shell script", ".bash": "shell script", ".mk": "Makefile fragment",
                 ".ps1": "PowerShell script", ".bat": "batch script", ".cmd": "batch script"}
REQ_RE = re.compile(r"(^|/)(requirements[^/]*\.(txt|in)|constraints[^/]*\.txt)$", re.I)
REQ_FLAGS = re.compile(r"(git\+|hg\+|svn\+|bzr\+|[a-z]+://|^\s*-e\s|^\s*--?(index-url|extra-index-url|"
                       r"trusted-host|find-links|f)\b|\s@\s)", re.I)
URL_DEP = re.compile(r"^(git(\+\w+)?:|git@|https?:|file:|link:|github:|gitlab:|bitbucket:|[\w.-]+/[\w.-]+(#.*)?$)")
PIPE_SH = re.compile(r"(curl|wget|fetch)\b[^\n|;]*\|\s*(sudo\s+)?(ba|z|da|k)?sh\b|(curl|wget)\b[^\n|;]*\|\s*"
                     r"(sudo\s+)?(python3?|perl|ruby|node)\b|(ba)?sh\s+<\(\s*(curl|wget)|\biex\b.*"
                     r"(irm|iwr|Invoke-WebRequest|DownloadString)|Invoke-Expression", re.I)
B64_RE = re.compile(r"[A-Za-z0-9+/]{200,}={0,2}")
DECODE_EXEC = re.compile(r"\b(eval|exec|Function|compile|execSync|spawnSync|system)\s*\(\s*[^)]{0,80}?(atob|b64decode|"
                         r"base64|Buffer\.from|fromCharCode|codecs\.decode|zlib\.decompress|marshal\.loads|"
                         r"bytes\.fromhex|unhexlify|rot13)", re.I)
HEX_RUN = re.compile(r"(\\x[0-9a-fA-F]{2}){24,}")
URL_RE = re.compile(r"\b(?:https?|wss?|ftp)://([A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\])(?::\d+)?", re.I)
IP_RE = re.compile(r"(?<![\w.])(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})(?![\w.])")
SOURCE_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".sh", ".rb", ".pl", ".php", ".go", ".rs", ".c", ".h",
                   ".cc", ".cpp", ".java", ".ps1", ".bash", ".lua", ".jsx", ".tsx"}
DATA_SUFFIXES = {".json", ".lock", ".svg", ".csv", ".min.js", ".map", ".ipynb", ".txt", ".md", ".rst", ".html"}
BENIGN_BINARY = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".bmp", ".pdf", ".woff", ".woff2", ".ttf",
                 ".otf", ".eot", ".mp3", ".mp4", ".wav", ".ogg", ".webm", ".icns"}
MAGIC = {b"\x7fELF": "ELF executable/library", b"MZ": "Windows executable", b"\xcf\xfa\xed\xfe": "Mach-O",
         b"\xca\xfe\xba\xbe": "Mach-O/Java class", b"PK\x03\x04": "zip/jar/wheel archive",
         b"\x1f\x8b": "gzip archive", b"\xfd7zXZ": "xz archive", b"BZh": "bzip2 archive", b"\x00asm": "WebAssembly"}
COMMON_HOSTS = {"github.com", "www.github.com", "raw.githubusercontent.com", "pypi.org", "files.pythonhosted.org",
                "registry.npmjs.org", "www.npmjs.com", "npmjs.com", "crates.io", "docs.rs", "pkg.go.dev",
                "proxy.golang.org", "example.com", "www.example.com", "localhost", "127.0.0.1",
                "www.apache.org", "opensource.org", "shields.io", "img.shields.io", "badge.fury.io",
                "readthedocs.org", "www.w3.org", "json-schema.org", "creativecommons.org", "spdx.org"}


class Report:
    def __init__(self):
        self.sections = {}

    def add(self, section, item):
        self.sections.setdefault(section, []).append(item)


def walk(root):
    """Yields (path, relative str) for every entry, symlinks included, never descending SKIP_DIRS."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames) + [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]:
            p = pathlib.Path(dirpath, name)
            yield p, str(p.relative_to(root))


def read_head(path, n=READ_LIMIT):
    # O_NONBLOCK: a FIFO swapped in after the is_file() check must not hang the review.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return b""
    with os.fdopen(fd, "rb") as f:
        return f.read(n)


def check_symlink(root, path, rel, report):
    target = os.readlink(path)
    resolved = os.path.realpath(os.path.join(os.path.dirname(path), target))
    if os.path.isabs(target) or not (resolved == str(root) or resolved.startswith(str(root) + os.sep)):
        report.add("symlinks", f"{rel} -> {target} (leaves the repo: never read it on the host)")


def check_binary(rel, data, size, report):
    suffix = pathlib.PurePath(rel).suffix.lower()
    if suffix in BENIGN_BINARY:
        report.add("_benign_binary", rel)
        return
    kind = next((v for k, v in MAGIC.items() if data.startswith(k)), "binary file")
    report.add("binaries", f"{rel}: {kind}, {size} bytes")


def check_package_json(rel, text, report):
    try:
        pkg = json.loads(text)
    except ValueError:
        return
    if not isinstance(pkg, dict):
        return
    scripts = pkg.get("scripts") or {}
    if isinstance(scripts, dict):
        for name, cmd in scripts.items():
            mark = "LIFECYCLE (runs on npm install)" if name in LIFECYCLE else "script"
            report.add("install/build hooks", f"{rel}: {mark} {name!r}: {str(cmd)[:200]}")
    if pkg.get("gypfile"):
        report.add("install/build hooks", f"{rel}: gypfile=true (native build on install)")
    for field in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        deps = pkg.get(field) or {}
        if isinstance(deps, dict):
            for name, spec in deps.items():
                if isinstance(spec, str) and URL_DEP.match(spec.strip()):
                    report.add("URL/git dependencies", f"{rel}: {field} {name} = {spec}")


def check_pyproject(rel, text, report):
    try:
        data = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError):
        report.add("install/build hooks", f"{rel}: unparsable TOML")
        return
    bs = data.get("build-system") or {}
    backend = bs.get("build-backend")
    if backend and backend not in KNOWN_BACKENDS:
        report.add("install/build hooks", f"{rel}: unusual build-backend {backend!r}")
    if bs.get("backend-path"):
        report.add("install/build hooks", f"{rel}: in-tree build backend (backend-path={bs['backend-path']})")
    if bs.get("requires"):
        report.add("install/build hooks", f"{rel}: build requires {bs['requires']}")
    deps = list((data.get("project") or {}).get("dependencies") or [])
    for extra in ((data.get("project") or {}).get("optional-dependencies") or {}).values():
        deps += list(extra or [])
    for dep in deps:
        if isinstance(dep, str) and ("://" in dep or " @ " in dep or "git+" in dep):
            report.add("URL/git dependencies", f"{rel}: {dep}")


def check_text(rel, text, report):
    lines = text.splitlines()
    low = rel.lower()
    suffix = pathlib.PurePath(low).suffix
    is_source = suffix in SOURCE_SUFFIXES and not low.endswith(".min.js")
    is_data = suffix in DATA_SUFFIXES or low.endswith(".min.js")
    req = bool(REQ_RE.search(rel))
    for no, line in enumerate(lines, 1):
        where = f"{rel}:{no}"
        if req and not line.lstrip().startswith("#") and REQ_FLAGS.search(line):
            report.add("URL/git dependencies", f"{where}: {line.strip()[:200]}")
        if low.endswith("cargo.toml") and re.search(r"\bgit\s*=|\bpath\s*=", line):
            report.add("URL/git dependencies", f"{where}: {line.strip()[:200]}")
        if low.endswith("go.mod") and line.strip().startswith("replace"):
            report.add("URL/git dependencies", f"{where}: {line.strip()[:200]}")
        if PIPE_SH.search(line):
            report.add("download-and-execute", f"{where}: {line.strip()[:200]}")
        if DECODE_EXEC.search(line):
            report.add("obfuscation", f"{where}: decode+execute: {line.strip()[:160]}")
        if HEX_RUN.search(line):
            report.add("obfuscation", f"{where}: long run of \\x escapes")
        if not is_data and B64_RE.search(line):
            report.add("obfuscation", f"{where}: base64-like blob ({len(B64_RE.search(line).group(0))} chars)")
        if is_source and len(line) > 2000:
            report.add("obfuscation", f"{where}: {len(line)}-char line (minified or obfuscated?)")
        for m in URL_RE.finditer(line):
            report.add("_hosts", (m.group(1).lower().strip("[]"), where))
        if not is_data or suffix == ".json":
            for m in IP_RE.finditer(line):
                parts = m.group(1).split(".")
                if all(int(p) <= 255 for p in parts) and m.group(1) not in ("0.0.0.0", "127.0.0.1"):
                    report.add("_ips", (m.group(1), where))


def scan(root):
    """Report of everything under root (a pathlib.Path)."""
    report = Report()
    root = root.resolve()
    files = size = 0
    for path, rel in walk(root):
        name = path.name.lower()
        if path.is_symlink():
            check_symlink(root, path, rel, report)
            continue
        if not path.is_file():
            continue
        files += 1
        st = path.stat()
        size += st.st_size
        if name in HOOK_NAMES:
            report.add("install/build hooks", f"{rel}: {HOOK_NAMES[name]}")
        elif path.suffix.lower() in HOOK_SUFFIXES:
            report.add("install/build hooks", f"{rel}: {HOOK_SUFFIXES[path.suffix.lower()]}")
        if st.st_mode & 0o111 and path.suffix.lower() not in HOOK_SUFFIXES and name not in HOOK_NAMES:
            report.add("_executable_bit", rel)
        try:
            data = read_head(path)
        except OSError:
            continue
        if b"\x00" in data[:8192] or any(data.startswith(k) for k in MAGIC):
            check_binary(rel, data, st.st_size, report)
            continue
        text = data.decode("utf-8", "replace")
        if name == "package.json":
            check_package_json(rel, text, report)
        elif name == "pyproject.toml":
            check_pyproject(rel, text, report)
        elif name == ".gitmodules":
            report.add("submodules", f"{rel} (not fetched):\n    " + "\n    ".join(text.strip().splitlines()))
        check_text(rel, text, report)
    report.files, report.size = files, size
    return report


def _hosts_summary(report):
    seen = {}
    for host, where in report.sections.pop("_hosts", []):
        seen.setdefault(host, [0, where])[0] += 1
    for ip, where in report.sections.pop("_ips", []):
        seen.setdefault(ip, [0, where])[0] += 1
    rows = sorted(seen.items(), key=lambda kv: (kv[0] in COMMON_HOSTS, -kv[1][0], kv[0]))
    for host, (count, where) in rows:
        note = " (common)" if host in COMMON_HOSTS else (" (IP literal)" if IP_RE.fullmatch(host) else "")
        report.add("network endpoints", f"{host}{note}: {count}x, first at {where}")


def render(report, meta=None):
    """The checklist as text."""
    _hosts_summary(report)
    benign = report.sections.pop("_benign_binary", [])
    execs = report.sections.pop("_executable_bit", [])
    if execs:
        report.add("install/build hooks", f"{len(execs)} other file(s) with the executable bit: " + ", ".join(execs[:15])
                   + (" ..." if len(execs) > 15 else ""))
    out = ["# ra-sandbox review", ""]
    if meta:
        out += [f"repo:    {meta.get('url')}", f"commit:  {meta.get('sha')}"
                + (f" (asked for {meta['ref']})" if meta.get("ref") else ""), f"fetched: {meta.get('fetched_at')}"]
        if re.fullmatch(r"[0-9a-f]{40}", meta.get("ref") or ""):
            out.append("warning: fetched by commit SHA; GitHub also serves commits that exist only in a fork of "
                       "this repo, so tell the owner the commit's origin wasn't verified")
    out += [f"files:   {report.files} ({report.size / 1024:.0f} KiB)"
            + (f", {len(benign)} images/fonts/media" if benign else ""), ""]
    order = ["install/build hooks", "URL/git dependencies", "download-and-execute", "obfuscation", "binaries",
             "symlinks", "submodules", "network endpoints"]
    for section in order:
        items = report.sections.get(section, [])
        out.append(f"## {section} ({len(items) or 'none found'})")
        for item in items[:MAX_ITEMS]:
            out.append(f"- [ ] {item}")
        if len(items) > MAX_ITEMS:
            out.append(f"- ... {len(items) - MAX_ITEMS} more")
        out.append("")
    out += ["## before the first run",
            "- [ ] read every install/build hook above that the run command will trigger",
            "- [ ] report these findings to the owner and wait for their OK",
            "- [ ] run only through `ra-sandbox run` (network off unless the step needs it)"]
    return "\n".join(out) + "\n"

#!/bin/sh
# Direct execution checks .venv first. Python reads this shell block as a string.
""":"
exec "$(dirname "$0")/../dev-python.sh" --run "$0" "$@"
":"""
__doc__ = """Pins for the GPU model box (laptop or agent host; stdlib, plus uv for `lock`).

  scripts/gpu-model/pins.py model REPO [REVISION] [--vllm-arg=ARG ...]
      Writes scripts/gpu-model/models/<org>--<name>.json: the full commit sha, every file's size and
      sha256 (Hugging Face's LFS sha256 for weights; small files are downloaded and hashed), and the
      model's own vllm serve flags. setup.sh downloads exactly these files and checks each hash.
  scripts/gpu-model/pins.py lock [VLLM_VERSION]
      Writes scripts/gpu-model/vllm-requirements.txt: vllm==VERSION and its whole dependency tree for
      Python 3.12 on x86_64 Linux (uv pip compile; uv from .venv), each package with the sha256 of only
      the wheels that platform can install (PyPI JSON). Installed with pip --require-hashes. Then the kernels
      block below.
  scripts/gpu-model/pins.py kernels
      Rewrites only the lock's last block: FlashInfer's prebuilt kernels for the locked flashinfer-python
      (flashinfer-cubin, flashinfer-jit-cache and flashinfer-jit-cache-GPU_ARCH for CUDA_TAG), as direct wheel
      URLs with the sha256 from FlashInfer's own wheel index (they're not on PyPI). KV_CACHE_DTYPE=fp8 needs
      them: the box has no nvcc to compile FlashInfer's kernels itself. flashinfer-jit-cache alone is a meta
      package without kernels: they're in the per-architecture package (pip check: "requires
      flashinfer-jit-cache-sm89"); setup.sh checks the installed one matches the box's GPU.
"""

import argparse
import hashlib
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
HF = "https://huggingface.co"
SKIP_FILES = {".gitattributes", "README.md"}
PYTHON = "3.12"
LOCK = HERE / "vllm-requirements.txt"
CUDA_TAG = "cu130"  # vLLM's PyTorch wheels are built for CUDA 13 (settings.env NVIDIA_DRIVER_MIN_MAJOR)
GPU_ARCH = "sm89"  # the g6.xlarge's NVIDIA L4 (compute capability 8.9); setup.sh checks it against nvidia-smi
KERNEL_INDEXES = (("flashinfer-cubin", "https://flashinfer.ai/whl/flashinfer-cubin/"),
                  ("flashinfer-jit-cache", f"https://flashinfer.ai/whl/{CUDA_TAG}/flashinfer-jit-cache/"),
                  (f"flashinfer-jit-cache-{GPU_ARCH}", f"https://flashinfer.ai/whl/{CUDA_TAG}/flashinfer-jit-cache-{GPU_ARCH}/"))
KERNELS_MARK = "# FlashInfer's prebuilt kernels (pins.py kernels; not on PyPI: FlashInfer's wheel index)"


def get_json(url):
    with urllib.request.urlopen(url, timeout=60) as r:
        return json.load(r)


def get_text(url):
    with urllib.request.urlopen(url, timeout=60) as r:
        return r.read().decode("utf-8", "replace")


def hash_url(url):
    h, size = hashlib.sha256(), 0
    with urllib.request.urlopen(url, timeout=120) as r:
        while chunk := r.read(1 << 20):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def pin_model(repo, revision, vllm_args):
    q = urllib.parse.quote
    info = get_json(f"{HF}/api/models/{repo}/revision/{q(revision or 'main', safe='')}?blobs=true")
    sha = info["sha"]
    files = []
    for s in sorted(info["siblings"], key=lambda s: s["rfilename"]):
        path = s["rfilename"]
        if path in SKIP_FILES or path.startswith("."):
            continue
        lfs = s.get("lfs") or {}
        if lfs.get("sha256"):
            digest, size = lfs["sha256"], int(lfs["size"])
        else:
            digest, size = hash_url(f"{HF}/{repo}/resolve/{sha}/{q(path)}")
        files.append({"path": path, "size": size, "sha256": digest})
    manifest = {
        "repo": repo,
        "revision": sha,
        "license": (info.get("cardData") or {}).get("license"),
        "vllm_args": vllm_args,
        "files": files,
    }
    out = HERE / "models" / (repo.replace("/", "--") + ".json")
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(manifest, indent=1) + "\n")
    total = sum(f["size"] for f in files) / 2**30
    print(f"Wrote {out.relative_to(HERE.parent.parent)}: {repo}@{sha[:12]}, {len(files)} files, {total:.1f} GiB")


def wheel_fits(filename, python=PYTHON):
    """True for a wheel pip can install on CPython `python` / x86_64 manylinux (or a pure-Python one)."""
    if not filename.endswith(".whl"):
        return False
    parts = filename[:-4].split("-")
    if len(parts) < 5:
        return False
    py_tags, abi_tags, plat_tags = (set(p.split(".")) for p in parts[-3:])
    minor = int(python.split(".")[1])
    cp = f"cp3{minor}"
    plat_ok = "any" in plat_tags or any("x86_64" in p and "manylinux" in p for p in plat_tags)
    if not plat_ok:
        return False
    if "none" in abi_tags and ({"py3", "py2.py3", cp} & py_tags or any(t.startswith("py3") for t in py_tags)):
        return True
    if cp in abi_tags and cp in py_tags:
        return True
    if "abi3" in abi_tags:
        return any(re.fullmatch(r"cp3(\d+)", t) and int(t[3:]) <= minor for t in py_tags)
    return False


def trim_lock(text, fetch=get_json):
    """uv's hashed requirements -> the same pins with only the hashes of installable wheels."""
    out, blocks = [], re.split(r"\n(?=[A-Za-z0-9])", text.strip())
    for block in blocks:
        first = block.splitlines()[0]
        m = re.match(r"([A-Za-z0-9_.\-]+)==(\S+)", first)
        if not m:
            out.append(block)
            continue
        name, version = m.groups()
        urls = fetch(f"https://pypi.org/pypi/{name}/{version}/json")["urls"]
        hashes = sorted({u["digests"]["sha256"] for u in urls if wheel_fits(u["filename"])})
        locked = set(re.findall(r"--hash=sha256:([0-9a-f]{64})", block))
        keep = [h for h in hashes if h in locked]
        if not keep:
            sys.exit(f"pins.py: no x86_64 wheel for {name}=={version} (Python {PYTHON})")
        comments = [ln for ln in block.splitlines() if ln.strip().startswith("#")]
        lines = [f"{name}=={version} \\"] + [f"    --hash=sha256:{h} \\" for h in keep]
        lines[-1] = lines[-1].removesuffix(" \\")
        out.append("\n".join(lines + comments))
    return "\n".join(out) + "\n"


def kernel_pins(lock_text, fetch_text=get_text):
    """The kernels block for the lock's flashinfer-python version: one `name @ url --hash` per package."""
    m = re.search(r"^flashinfer-python==(\S+)", lock_text, re.M)
    if not m:
        sys.exit("pins.py: no flashinfer-python in the lock")
    version = m.group(1)
    lines = [KERNELS_MARK]
    for name, index in KERNEL_INDEXES:
        stem = re.escape(name.replace("-", "_") + "-" + version)
        pat = rf'href="(https://[^"#\s]+/{stem}(?:\+{CUDA_TAG})?-[^"#/\s]+\.whl)#sha256=([0-9a-f]{{64}})"'
        found = sorted({(url, h) for url, h in re.findall(pat, fetch_text(index))
                        if wheel_fits(urllib.parse.unquote(url.rsplit("/", 1)[1]))})
        if len(found) != 1:
            sys.exit(f"pins.py: expected one x86_64 wheel of {name} {version} in {index}, found {len(found)}")
        url, digest = found[0]
        lines += [f"{name} @ {url} \\", f"    --hash=sha256:{digest}", f"    # for flashinfer-python=={version}"]
    return "\n".join(lines) + "\n"


def write_kernels(fetch_text=get_text, path=LOCK):
    text = path.read_text()
    base = text.split("\n" + KERNELS_MARK, 1)[0].rstrip("\n") + "\n"
    path.write_text(base + kernel_pins(base, fetch_text))
    print(f"Wrote the FlashInfer kernels block of {path.name}")


def lock(version):
    if not version:  # re-lock the pinned version (e.g. after a dependency's security fix)
        m = re.search(r"^vllm==(\S+)", LOCK.read_text() if LOCK.exists() else "", re.M)
        if not m:
            sys.exit("usage: pins.py lock VLLM_VERSION")
        version = m.group(1)
    uv = shutil.which("uv", path=str(HERE.parent.parent / ".venv/bin")) or shutil.which("uv")
    if not uv:
        sys.exit("pins.py: no uv: run make dev")
    with tempfile.TemporaryDirectory() as tmp:
        src, dst = pathlib.Path(tmp, "requirements.in"), pathlib.Path(tmp, "requirements.txt")
        src.write_text(f"vllm=={version}\n")
        subprocess.run([uv, "pip", "compile", str(src), "--python-version", PYTHON,
                        "--python-platform", "x86_64-manylinux_2_28", "--generate-hashes", "--no-header",
                        "--index-url", "https://pypi.org/simple", "--quiet", "-o", str(dst)], check=True)
        body = trim_lock(dst.read_text().replace(f"-r {src}", "-r requirements.in"))
    header = (f"# Generated by scripts/gpu-model/pins.py lock from vllm=={version}: Python {PYTHON}, x86_64 Linux,\n"
              "# hashes of the wheels that platform installs only. setup.sh: pip --require-hashes --only-binary :all:.\n"
              "# Don't edit by hand.\n")
    LOCK.write_text(header + body)
    print(f"Wrote {LOCK.relative_to(HERE.parent.parent)}: vllm=={version}, {body.count('==')} packages")
    write_kernels()


def main(argv=None):
    p = argparse.ArgumentParser(prog="pins.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("model", help="pin a Hugging Face model's files")
    m.add_argument("repo")
    m.add_argument("revision", nargs="?", help="commit sha, tag or branch (default: main, pinned to its sha)")
    m.add_argument("--vllm-arg", action="append", default=[], help="a vllm serve flag for this model (repeat)")
    lk = sub.add_parser("lock", help="pin vLLM and its dependencies with hashes")
    lk.add_argument("version", nargs="?")
    sub.add_parser("kernels", help="pin FlashInfer's prebuilt kernels for the locked flashinfer-python")
    a = p.parse_args(argv)
    if a.cmd == "model":
        pin_model(a.repo, a.revision, a.vllm_arg)
    elif a.cmd == "kernels":
        write_kernels()
    else:
        lock(a.version)


if __name__ == "__main__":
    main()

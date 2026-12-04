#!/usr/bin/python3
"""Downloads the pinned model files for MODEL and checks every sha256 (setup.sh runs it as root).

  fetch_model.py MANIFEST_DIR      e.g. /opt/gpu-model/src/models

Reads <org>--<name>.json for the MODEL setting, downloads each file at the pinned commit from Hugging Face
into /opt/gpu-model/models/<org>--<name>/ (resuming a partial file), checks size and sha256, removes files
the manifest doesn't list, and writes .vllm-args (the model's vllm serve flags, one per line) and .verified
(the manifest's own sha256) last. vllm-serve.sh refuses to start a model without a matching .verified.
"""

import hashlib
import json
import os
import pathlib
import sys
import time
import urllib.parse
import urllib.request

import gpu_settings

HF = "https://huggingface.co"
CHUNK = 8 << 20


def sha256_file(path, h=None):
    h = h or hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(CHUNK):
            h.update(chunk)
    return h


def download(url, dest, size, sha256, attempts=5, opener=urllib.request.urlopen):
    """dest ends up with exactly the pinned bytes, or this raises. A partial file is resumed (Range)."""
    part = dest.with_name(dest.name + ".part")
    for attempt in range(1, attempts + 1):
        have = part.stat().st_size if part.exists() else 0
        if have > size:
            part.unlink()
            have = 0
        try:
            if have < size:
                req = urllib.request.Request(url, headers={"Range": f"bytes={have}-"} if have else {})
                with opener(req, timeout=60) as r, open(part, "ab" if have else "wb") as f:
                    if have and getattr(r, "status", 206) != 206:  # server ignored Range: start over
                        f.truncate(0)
                    while chunk := r.read(CHUNK):
                        f.write(chunk)
            if part.stat().st_size == size and sha256_file(part).hexdigest() == sha256:
                os.replace(part, dest)
                return
            part.unlink()  # wrong bytes: never resume from them
            raise ValueError("size or sha256 mismatch")
        except (OSError, ValueError) as e:
            print(f"fetch_model: {dest.name}: attempt {attempt} failed: {e}", file=sys.stderr)
            if attempt == attempts:
                raise
            time.sleep(min(60, 5 * attempt))


def fetch(manifest_path, target, opener=urllib.request.urlopen):
    raw = manifest_path.read_bytes()
    manifest = json.loads(raw)
    stamp = hashlib.sha256(raw).hexdigest()
    target.mkdir(parents=True, exist_ok=True)
    verified = target / ".verified"
    if verified.exists() and verified.read_text().strip() == stamp:
        print(f"Model {manifest['repo']} already verified.")
        return
    verified.unlink(missing_ok=True)
    repo, rev = manifest["repo"], manifest["revision"]
    wanted = set()
    for entry in manifest["files"]:
        rel = pathlib.PurePosixPath(entry["path"])
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"bad path in manifest: {entry['path']}")
        dest = target / rel
        wanted.add(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and dest.stat().st_size == entry["size"] and sha256_file(dest).hexdigest() == entry["sha256"]:
            continue
        dest.unlink(missing_ok=True)
        url = f"{HF}/{repo}/resolve/{rev}/{urllib.parse.quote(entry['path'])}"
        print(f"Downloading {entry['path']} ({entry['size'] / 2**30:.2f} GiB)", flush=True)
        download(url, dest, entry["size"], entry["sha256"], opener=opener)
    for path in sorted(target.rglob("*"), reverse=True):
        if path.is_file() and path not in wanted:  # .vllm-args and .verified are rewritten below
            path.unlink()
    (target / ".vllm-args").write_text("".join(a + "\n" for a in manifest.get("vllm_args", [])))
    verified.write_text(stamp + "\n")
    print(f"Model {repo}@{rev[:12]} verified: {len(manifest['files'])} files.")


def main(argv):
    if len(argv) != 2:
        sys.exit("usage: fetch_model.py MANIFEST_DIR")
    model = gpu_settings.load().get("MODEL", "")
    slug = gpu_settings.model_slug(model)
    manifest = pathlib.Path(argv[1]) / f"{slug}.json"
    if not manifest.is_file():
        sys.exit(f"fetch_model: no manifest {manifest}: run scripts/gpu-model/pins.py model {model}")
    fetch(manifest, gpu_settings.model_dir(model))


if __name__ == "__main__":
    main(sys.argv)

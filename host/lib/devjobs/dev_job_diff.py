"""Build the numbered files and receipt list for one full review round."""

import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from devjobs.dev_job_git import JobError, git

MAX_PIECE_CHARS = 20_000
RECEIPT_BYTES = 12
DIFF_OPTIONS = (
    "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv", "--submodule=short", "--ignore-submodules=none",
)
LOCK_NAMES = {"npm-shrinkwrap.json", "bun.lockb", ".terraform.lock.hcl"}


@dataclass(frozen=True)
class DiffPiece:
    path: Path
    files: tuple[str, ...]
    receipt: str

    def label(self):
        return f"{self.path} ({', '.join(self.files)})"


def display_path(path):
    """Keep odd Git paths on one line in prompts and notices."""
    return path if path.isprintable() else json.dumps(path)


def sample_reason(path, binary):
    name = Path(path).name
    if path.startswith("tests/fixtures/"):
        return "fixture"
    if (name.endswith((".lock", ".lock.json", "-lock.json", "-lock.yaml", "-lock.yml")) or name in LOCK_NAMES
            or ("requirements" in name and name.endswith(".txt"))):
        return "lock file"
    if binary:
        return "binary"
    return None


def diff_files(checkout, revision):
    """Use Git's NUL-delimited raw paths, blob IDs, and numstat binary markers.

    Use add/delete patches for renames so both paths get their own coverage or sample entry.
    """
    output = git(checkout, "diff", *DIFF_OPTIONS, "--raw", "--numstat", "-z", "--no-abbrev",
                 revision, "--", raw=True)
    fields = output.split(b"\0")[:-1]
    # With renames disabled, each file has two raw fields and one numstat field.
    count, extra = divmod(len(fields), 3)
    if extra:
        raise JobError("Could not read the review diff's file list.")
    for index, stat in enumerate(fields[2 * count:]):
        old_mode, new_mode, old_blob, new_blob, _ = fields[2 * index].split(b" ")
        added, deleted, path = stat.split(b"\t", 2)
        if path != fields[2 * index + 1]:
            raise JobError("Could not match the review diff's paths to its file statistics.")
        mode, blob = (old_mode[1:], old_blob) if new_mode == b"000000" else (new_mode, new_blob)
        yield os.fsdecode(path), mode, blob.decode(), added == deleted == b"-"


def write_review_diff(checkout, revision, directory):
    """Return the pieces and sample labels. Keep every patch line, including trailing whitespace."""
    pieces, samples = [], []
    parts, files, length = [], [], 0
    # Reserve space for a separator newline, the footer, and its newline.
    capacity = MAX_PIECE_CHARS - len("\nReceipt: \n") - 2 * RECEIPT_BYTES

    def write_piece():
        nonlocal length
        receipt = secrets.token_hex(RECEIPT_BYTES)
        path = directory / f"piece-{len(pieces) + 1:03}.txt"
        path.write_text("".join(parts) + f"\nReceipt: {receipt}\n", encoding="utf-8")
        pieces.append(DiffPiece(path, tuple(files), receipt))
        parts.clear()
        files.clear()
        length = 0

    for path, mode, blob, binary in diff_files(checkout, revision):
        label = display_path(path)
        if reason := sample_reason(path, binary):
            size = "submodule" if mode == b"160000" else f"{git(checkout, 'cat-file', '-s', blob)} bytes"
            samples.append(f"{label} ({reason}, {size})")
            continue
        patch = git(checkout, "diff", *DIFF_OPTIONS, "--patch", revision, "--", f":(literal){path}", raw=True)
        contents = patch.decode("utf-8", errors="backslashreplace")
        if parts and length + len(contents) > capacity:
            write_piece()
        start = 0
        while len(contents) - start > capacity:
            # A single line longer than the piece limit has to continue in the next piece.
            end = contents.rfind("\n", start, start + capacity) + 1 or start + capacity
            parts.append(contents[start:end])
            files.append(label)
            write_piece()
            start = end
        remaining = contents[start:]
        if remaining:
            parts.append(remaining)
            files.append(label)
            length += len(remaining)
    if parts:
        write_piece()
    return pieces, samples

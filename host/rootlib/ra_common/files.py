"""File handling, the sudo caller and the audit log, shared by host tools.

The tools keep their own SECRETS_DIR, path() and is_root() (tests point them elsewhere) and pass them in;
nothing here reads a location from the environment.

Root-only files: a directory or file a tool reads or writes as root must be ours (root, or an allowed owner),
not a symlink and not writable by group or others (private=True: not readable either, ra-app's secrets):
otherwise the agent may have planted or changed it. Writes replace the file atomically and never leave it
readable by others first.
"""

import datetime
import errno
import json
import os
import pwd
import stat

from ra_common import Failed, Refused


def is_root():
    return os.geteuid() == 0


def check_private(p, kind, owners=None, private=False, *, exact_owner=None):
    """p is a `kind` ("dir" or "file") owned by root (our euid) or one of `owners`, not a symlink, not
    group/other-writable (private: not group/other-accessible at all). Failed otherwise."""
    _check_private_stat(p, os.lstat(p), kind, owners, private, exact_owner)


def _check_private_stat(p, st, kind, owners, private, exact_owner):
    ok_type = stat.S_ISDIR(st.st_mode) if kind == "dir" else stat.S_ISREG(st.st_mode)
    allowed = {os.geteuid()} | set(owners or ()) if exact_owner is None else {exact_owner}
    if not ok_type or st.st_uid not in allowed or st.st_mode & (0o077 if private else 0o022):
        if private:
            raise Failed(f"{p}: must be a private {kind} (0600/0700) owned by root or the app user; not using it")
        raise Failed(f"{p}: must be a {kind} owned by root and not writable by others; not using it")


def ensure_dir(p, owner=None, mode=0o700, private=False, chown=False):
    """The directory p (created with `mode` if missing; a missing parent first, as a root 0700 one), checked
    with check_private and set to `mode`. owner: (uid, gid) that may own it (chown: and is made its owner)."""
    if not os.path.lexists(p):
        parent = os.path.dirname(p)
        if parent and parent != p and not os.path.lexists(parent):
            ensure_dir(parent, private=private)
        os.mkdir(p, mode)
    if owner is not None and chown:
        os.chown(p, owner[0], owner[1], follow_symlinks=False)
    check_private(p, "dir", [owner[0]] if owner else None, private)
    os.chmod(p, mode)
    return p


def write_private(p, data, mode=0o600, owner=None):
    """Atomically replace p with data (str: UTF-8, or bytes), created with `mode` (never readable by others
    first) and fsynced. owner: (uid, gid) to chown it to (root only)."""
    tmp = f"{p}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        os.fchmod(fd, mode)
        if owner is not None:
            os.fchown(fd, owner[0], owner[1])
        with os.fdopen(fd, "wb") as f:
            f.write(data.encode("utf-8") if isinstance(data, str) else data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        os.unlink(tmp)
        raise
    os.replace(tmp, p)


def read_private(p, parent=None, owners=None, limit=None, private=False, text=False, *, exact_owner=None):
    """Read a checked file descriptor. With a parent, open the file relative to that checked directory.
    exact_owner replaces the usual allowed UID set for both descriptors. limit counts bytes."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    parent_fd = None
    try:
        if parent is not None:
            parent_fd = os.open(parent, flags | os.O_DIRECTORY)
            _check_private_stat(parent, os.fstat(parent_fd), "dir", None, private, exact_owner)
        name = os.path.basename(p) if parent_fd is not None and os.path.dirname(p) == os.fspath(parent) else p
        fd = os.open(name, flags, dir_fd=parent_fd)
        with os.fdopen(fd, "rb") as f:
            _check_private_stat(p, os.fstat(f.fileno()), "file", owners, private, exact_owner)
            data = f.read() if limit is None else f.read(limit + 1)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR):
            raise Failed(f"{p}: must be a regular file in a trusted directory; not using it") from None
        raise
    finally:
        if parent_fd is not None:
            os.close(parent_fd)
    if limit is not None and len(data) > limit:
        raise Failed(f"{p}: larger than {limit} bytes")
    return data.decode("utf-8") if text else data


class NotRegularFile(Exception):
    """The opened descriptor is not a regular file."""


class FileTooLarge(Exception):
    """The file or stream exceeds the byte limit."""


def open_regular(p, limit):
    """Open as the current user, following symlinks. The caller owns the returned descriptor.

    Use a nonblocking open so a FIFO cannot hang before fstat checks the type. Check the
    size again with read_limited, since the file may grow or report a size of zero (e.g. procfs).
    """
    fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise NotRegularFile
        if st.st_size > limit:
            raise FileTooLarge
        os.set_blocking(fd, True)
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_limited(stream, limit):
    """Read a buffered binary stream, raising FileTooLarge if it exceeds limit bytes."""
    chunks, remaining = [], limit
    while chunk := stream.read(min(1 << 16, remaining + 1)):
        remaining -= len(chunk)
        if remaining < 0:
            raise FileTooLarge
        chunks.append(chunk)
    return b"".join(chunks)


# ---- the user who ran sudo ----------------------------------------------------------------------------

class NotSudo(Refused):
    """SUDO_USER without SUDO_UID, or SUDO_UID/SUDO_GID that aren't numbers."""


def sudo_ids(environ=None, whose="whose files these are"):
    """(uid, gid) from SUDO_UID/SUDO_GID (sudo sets them itself; the agent's rule has no SETENV); None when
    root runs the tool directly (no sudo). NotSudo when they can't be trusted to name the caller."""
    env = os.environ if environ is None else environ
    if "SUDO_UID" not in env:
        if env.get("SUDO_USER"):
            raise NotSudo(f"SUDO_USER is set but SUDO_UID isn't; can't tell {whose}")
        return None
    try:
        return int(env["SUDO_UID"]), int(env.get("SUDO_GID", ""))
    except ValueError:
        raise NotSudo(f"SUDO_UID/SUDO_GID aren't numbers; can't tell {whose}") from None


def caller_identity(environ=None, whose="whose files these are", from_root="through sudo from root (SUDO_UID=0) "
                    "is refused", no_passwd="uid {uid} has no passwd entry"):
    """(uid, gid, groups, home) of the user who ran sudo; None without sudo (root itself). Refused (with the
    tool's own words) for sudo from root and for a uid without a passwd entry."""
    ids = sudo_ids(environ, whose)
    if ids is None:
        return None
    uid, gid = ids
    if uid <= 0 or gid < 0:
        raise Refused(from_root)
    try:
        pw = pwd.getpwuid(uid)
    except KeyError:
        raise Refused(no_passwd.format(uid=uid)) from None
    try:
        groups = os.getgrouplist(pw.pw_name, gid)
    except OSError:
        groups = [gid]
    return uid, gid, groups, pw.pw_dir


def drop_privileges(uid, gid, groups):
    """Become uid/gid with exactly `groups`, for good (real, effective and saved ids); OSError if any of it
    didn't take. Without root this can only confirm we already are uid (tests)."""
    was_root = os.geteuid() == 0
    if was_root:
        os.setgroups(groups)
        os.setresgid(gid, gid, gid)
        os.setresuid(uid, uid, uid)
    ok = os.getresuid() == (uid, uid, uid)
    if was_root:
        ok = ok and os.getresgid() == (gid, gid, gid) and set(os.getgroups()) == set(groups)
    if not ok:
        raise OSError(f"couldn't switch to uid {uid}")


def need_owner(what, agent_user, where):
    """Owner-only commands: refused when the agent user ran sudo. sudo sets SUDO_USER itself (the caller
    can't choose it); the owner's SSM shell is ssm-user or root."""
    if os.environ.get("SUDO_USER") == agent_user:
        raise Refused(f"{what} is only for the owner, from {where}")


# ---- audit log ----------------------------------------------------------------------------------------

def journal(tool, text):
    """syslog -> journald (journalctl -t <tool>). A bonus: the file log is the record."""
    try:
        import syslog
        syslog.openlog(tool)
        syslog.syslog(syslog.LOG_INFO, text)
    except Exception:  # noqa: BLE001
        pass


def log_line(event, fields):
    """One audit-log line: {"time", "event", **fields}, ASCII JSON."""
    return json.dumps({"time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                       "event": event, **fields}, ensure_ascii=True)


def append_log(p, line):
    """Append line to the root-only log p (O_APPEND, no symlink, 0600) and fsync it."""
    fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a", encoding="ascii") as f:
        f.write(line + "\n")
        f.flush()
        os.fsync(f.fileno())

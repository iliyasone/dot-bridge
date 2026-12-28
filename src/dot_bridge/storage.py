"""Local credentials are separate from the repository and the message checkpoints."""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path


class BridgeError(Exception):
    """User-facing error. Never include remote bodies, paths or credentials."""


def prepare_dir(path: Path):
    if path.is_symlink():
        raise BridgeError("Use a private directory, not a symbolic link.")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        st = path.stat()
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise BridgeError("The data directory must belong to you and have mode 0700.")


def write_private(path: Path, data: dict | str):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = data if isinstance(data, str) else json.dumps(data)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".write-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def read_object(path: Path):
    try:
        result = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise BridgeError(
            "Cannot read bridge settings or state. Check the data directory."
        ) from exc
    if not isinstance(result, dict):
        raise BridgeError("Invalid bridge settings or state.")
    return result


@contextmanager
def instance_lock(directory: Path):
    """One poller per data directory. The OS releases this lock on exit or crash."""
    prepare_dir(directory)
    with (directory / "bridge.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise BridgeError(
                "Could not lock the data directory. Is another bridge running?"
            ) from e
        yield

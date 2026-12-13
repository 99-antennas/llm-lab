"""Small POSIX file helpers: exclusive/shared locks, atomic 0600 writes, locked appends."""

from __future__ import annotations

import contextlib
import fcntl
import os
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from labcore.vault.paths import ensure_private_dir


class LockTimeout(RuntimeError):
    pass


@contextlib.contextmanager
def file_lock(
    target: Path, *, shared: bool = False, timeout: float = 10.0
) -> Iterator[None]:
    """Hold an advisory ``flock`` on ``<target>.lock`` (created 0600) for the duration.

    ``flock`` locks belong to the open file description, so they exclude other processes
    *and* other threads that opened the lock file separately.
    """
    lock_path = target.with_name(target.name + ".lock")
    ensure_private_dir(lock_path.parent)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    mode = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fd, mode)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockTimeout(
                        f"Timed out waiting for lock on {target}"
                    ) from None
                time.sleep(0.01)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Write ``data`` to a temp file in the same directory, fsync, then rename over ``path``."""
    ensure_private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def locked_append(path: Path, line: bytes, mode: int = 0o600) -> None:
    """Append one line to ``path`` (created ``mode``) under an exclusive lock."""
    ensure_private_dir(path.parent)
    with file_lock(path):
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, mode)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)

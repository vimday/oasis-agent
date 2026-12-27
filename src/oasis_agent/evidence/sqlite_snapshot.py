"""Check the original, closed rollback-format databases used for observation replay."""

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def _identity(path: Path) -> tuple[int, int, int, int]:
    if path.parent.is_symlink() or not path.is_file():
        raise ValueError("original observation database required")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("original observation database required")
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise ValueError("unexpected observation database sidecar")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@contextmanager
def original_rollback_file(path: Path) -> Iterator[None]:
    """Bracket a mode=ro transaction without disabling SQLite's writer locks."""
    # Even mode=ro may create WAL sidecars. Check the format before connecting.
    before = _identity(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if (opened.st_dev, opened.st_ino) != before[:2]:
            raise ValueError("observation database replaced")
        header = handle.read(20)
        if header[:16] != b"SQLite format 3\x00" or header[18:] != b"\x01\x01":
            raise ValueError("rollback format required")
    yield
    if _identity(path) != before:
        raise ValueError("observation database changed during replay")

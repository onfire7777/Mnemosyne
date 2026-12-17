"""Cross-platform file locks and atomic publication of private checkpoints."""

from __future__ import annotations

import errno
import json
import os
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from weakref import WeakValueDictionary


class _Hold:
    def __init__(self):
        self.gate = threading.Lock()
        self.count = 0
        self.release = ExitStack()


# Each active (or waiting) context holds a strong reference. Unused store
# paths must disappear even if opening their lock file failed.
_process_holds: WeakValueDictionary[str, _Hold] = WeakValueDictionary()
_process_holds_lock = threading.Lock()


FileStamp = tuple[int, int, int, int, int]


def file_stamp(file: Path | int, *, private: bool = False) -> FileStamp | None:
    """Compare atomic replacements and in-place writes using the path or the file we read."""
    try:
        stat = os.stat(file)
    except FileNotFoundError:
        return None
    if private and os.name != "nt" and stat.st_mode & 0o077:
        return None
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


@contextmanager
def atomic_writer(path: Path, *, binary: bool = False, locked: bool = False):
    """Publish one private file. Callers still own read-modify-write locking."""
    if locked:
        # A reserved path bounds crash residue only under an exclusive lock.
        # Never follow links or reuse a leftover file's permissions.
        temporary = path.with_name(path.name + ".tmp")
        temporary.unlink(missing_ok=True)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    else:
        fd, name = tempfile.mkstemp(prefix=".mnemosyne-", suffix=".tmp", dir=path.parent)
        temporary = Path(name)
    try:
        with os.fdopen(fd, "wb" if binary else "w", encoding=None if binary else "utf-8") as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def publish_locked_text(path: Path, payload: str) -> None:
    """Atomically publish a private checkpoint while the caller holds its file lock."""
    with atomic_writer(path, locked=True) as stream:
        stream.write(payload)


def write_private_json(path: Path, value, **options) -> None:
    with atomic_writer(path) as stream:
        json.dump(value, stream, **options)


@contextmanager
def process_shared_file_lock(path: Path) -> Iterator[None]:
    """exclusive_file_lock taken once per process: nested and concurrent entries by its threads share it.

    Two descriptors of one file conflict even inside one process, so a plain nested
    exclusive_file_lock on the same path would wait on itself.
    """
    key = os.path.realpath(path)
    with _process_holds_lock:
        hold = _process_holds.get(key)
        if hold is None:
            _process_holds[key] = hold = _Hold()
    with hold.gate:
        if not hold.count:
            hold.release.enter_context(exclusive_file_lock(path))
        hold.count += 1
    try:
        yield
    finally:
        with hold.gate:
            hold.count -= 1
            if not hold.count:
                hold.release.close()


@contextmanager
def exclusive_file_lock(path: Path, timeout: float | None = None) -> Iterator[None]:
    """Hold an exclusive lock on a persistent path until this context exits."""
    deadline = time.monotonic() + timeout if timeout is not None else None
    with path.open("a+b") as lock_file:
        if sys.platform == "win32":
            import msvcrt

            lock_file.seek(0)
            while True:
                try:
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno != errno.EACCES:
                        raise
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError("file lock deadline exceeded") from None
                    time.sleep(0.025)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            if deadline is None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            else:
                while True:
                    try:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("file lock deadline exceeded") from None
                        time.sleep(0.025)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

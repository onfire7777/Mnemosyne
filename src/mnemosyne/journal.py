"""Per-tenant append-only CID journal (spec §4.0).

Dual-durability copy of the evidence ledger: engine commit happens FIRST,
journal append SECOND; on divergence the engine ledger is authoritative and
journal segments are re-derived, while journal-only CIDs are an alarm.
``tombstone``/``purge`` are the Phase-2 erasure primitives (mode-aware:
tombstone_recompute keeps a tombstone line — salted hash + timestamps —
while hard_delete_legal removes the line entirely). As of Phase-2 Task 9
``SqliteEngine.forget`` drives them: a tombstone_recompute erasure rewrites
each affected cid's line to a ``salted_hash`` marker (no plaintext), and a
hard_delete_legal erasure purges the lines outright, so a post-erasure
journal-rebuild stays byte-equivalent to a ledger-rebuild. ``append`` is
repair-before-append: it truncates an unfsynced torn tail (Phase-0 T8) before
writing so a crash-torn final fragment can never wedge later appends.
Stdlib only. CIDs are never computed here.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from mnemosyne._file_lock import exclusive_file_lock


def _line(record: dict[str, Any]) -> bytes:
    return (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _fsync_dir(path: Path) -> None:
    """Best-effort directory fsync so a rename survives power loss.

    Some platforms/filesystems reject fsync on directories; ignore OSError.
    """
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass  # best-effort: directory fsync unsupported here
    finally:
        os.close(fd)


_SAFE_TENANT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_WINDOWS_DEVICE_NAME = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", re.IGNORECASE)
_LONGEST_SIDECAR = {".db": "-journal", ".journal": ".lock"}


def safe_tenant_filename(tenant_id: str, suffix: str) -> str:
    """Map a tenant id to a filesystem-safe filename ``<tenant_id><suffix>``.

    Filesystem-safe ASCII ids whose filename and sidecars fit in a single
    path component map verbatim to ``<tenant_id><suffix>``. Anything else
    (device names on Windows, long ids, path separators, traversal
    sequences, leading dots, empty strings, ...) maps to the stable hashed
    name ``t-<sha256(tenant_id)[:32]><suffix>`` so a hostile tenant id can
    never name a file outside the target directory. Shared by the per-tenant
    CID journals (``.journal``) and SqliteEngine tenant databases (``.db``).
    """
    # A device name is reserved even with an extension on Windows. Keep
    # existing POSIX stores for those ids reachable at their original path.
    max_id_length = 255 - len(suffix) - len(_LONGEST_SIDECAR.get(suffix, ""))
    reserved = sys.platform == "win32" and _WINDOWS_DEVICE_NAME.match(tenant_id)
    if len(tenant_id) <= max_id_length and _SAFE_TENANT_ID.fullmatch(tenant_id) and not reserved:
        return f"{tenant_id}{suffix}"
    return "t-" + hashlib.sha256(tenant_id.encode()).hexdigest()[:32] + suffix


def journal_filename(tenant_id: str) -> str:
    """Map a tenant id to a filesystem-safe journal filename.

    Thin wrapper over :func:`safe_tenant_filename` with the ``.journal``
    suffix; the containment rule and resulting filenames are unchanged.
    """
    return safe_tenant_filename(tenant_id, ".journal")


@dataclass
class JournalDivergence:
    missing_from_journal: list[str] = field(default_factory=list)
    journal_only: list[str] = field(default_factory=list)
    torn_tail: bool = False

    @property
    def diverged(self) -> bool:
        return bool(self.missing_from_journal or self.journal_only or self.torn_tail)


# Cache only hashes of verified, complete bytes bound to their owner. A same-size
# replacement with the original mtime must never bypass the ownership check.
_VERIFIED = deque[bytes](maxlen=64)


def _committed_end(stream: BinaryIO) -> int:
    """Locate the last complete LF-delimited record, even after a torn UTF-8 write."""
    end = stream.seek(0, os.SEEK_END)
    size = 1
    while end:
        start = max(0, end - size)
        stream.seek(start)
        last = stream.read(end - start).rfind(b"\n")
        if last >= 0:
            return start + last + 1
        end, size = start, 65536
    return 0


class CIDJournal:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _verified_prefix(self, tenant_id: str):
        seed = hashlib.sha256(json.dumps(tenant_id).encode() + b"\n")
        if _VERIFIED:
            try:
                with self.path.open("rb", buffering=0) as stream:
                    digest = seed.copy()
                    size = min(65536, os.fstat(stream.fileno()).st_size)
                    while block := stream.read(size):
                        digest.update(block)
            except FileNotFoundError:
                return seed
            if digest.digest() in _VERIFIED:
                return digest
        for row in self._records(digest=seed):
            if row.get("tenant_id") not in (None, tenant_id):
                raise ValueError("journal tenant ownership mismatch")
        return seed

    def validate_owner(self, tenant_id: str) -> None:
        """Reject filename aliases of an existing tenant, retaining legacy rows."""
        self._verified_prefix(tenant_id)

    def append(self, record: dict[str, Any]) -> None:
        record = dict(record)  # Bind the tenant and CID before waiting for the lock.
        if "cid" not in record:
            raise ValueError("journal records must carry a cid")
        with exclusive_file_lock(self.path.with_suffix(self.path.suffix + ".lock")):
            tenant = record.get("tenant_id")
            self._append_locked(record, self._verified_prefix(tenant) if tenant is not None else None)

    @contextmanager
    def owned_append(self, tenant_id: str) -> Iterator[Callable[[dict[str, Any]], None]]:
        """Hold tenant admission through an engine commit and its journal append."""
        with exclusive_file_lock(self.path.with_suffix(self.path.suffix + ".lock")):
            digest = self._verified_prefix(tenant_id)
            active = True

            def append_owned(record: dict[str, Any]) -> None:
                if not active:
                    raise RuntimeError("journal append scope is closed")
                record = dict(record)
                if record.get("tenant_id") != tenant_id:
                    raise ValueError("journal tenant ownership mismatch")
                self._append_locked(record, digest)

            try:
                yield append_owned
            finally:
                active = False

    def _append_locked(self, record: dict[str, Any], digest=None) -> None:
        if "cid" not in record:
            raise ValueError("journal records must carry a cid")
        line = _line(record)
        with self.path.open("a+b", buffering=8192) as stream:
            end = _committed_end(stream)
            if end != os.fstat(stream.fileno()).st_size:
                stream.truncate(end)
                os.fsync(stream.fileno())
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
        if not end:
            _fsync_dir(self.path.parent)
        if digest is not None:
            digest.update(line)
            _VERIFIED.append(digest.digest())

    def _records(self, *, report: JournalDivergence | None = None, digest=None) -> Iterator[dict[str, Any]]:
        try:
            stream = self.path.open("rb", buffering=8192)
        except FileNotFoundError:
            return
        with stream:
            remaining = _committed_end(stream)
            if report is not None:
                report.torn_tail = remaining != os.fstat(stream.fileno()).st_size
            stream.seek(0)
            while remaining:
                raw = stream.readline(remaining)
                if not raw.endswith(b"\n"):
                    raise OSError("journal truncated during read")
                remaining -= len(raw)
                if digest is not None:
                    digest.update(raw)
                if line := raw.decode("utf-8").strip():
                    yield json.loads(line)

    def records(self) -> Iterator[dict[str, Any]]:
        """Read the committed prefix, excluding any fragment without a final LF."""
        yield from self._records()

    def _rewrite(
        self, transform: Callable[[dict[str, Any]], dict[str, Any] | None],
        *, tenant_id: str | None = None,
    ) -> None:
        """Atomic rewrite-and-swap: write tmp, fsync, rename over original."""
        with exclusive_file_lock(self.path.with_suffix(self.path.suffix + ".lock")):
            if tenant_id is not None:
                self.validate_owner(tenant_id)
            self._rewrite_locked(transform)

    def _rewrite_locked(self, transform: Callable[[dict[str, Any]], dict[str, Any] | None]) -> None:
        fd, name = tempfile.mkstemp(dir=self.path.parent)
        tmp = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                for record in self.records():
                    if (out := transform(record)) is not None:
                        stream.write(_line(out))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
            _fsync_dir(self.path.parent)
        finally:
            tmp.unlink(missing_ok=True)

    def tombstone(
        self, cid: str, *, salted_hash: str, erased_at: str, tenant_id: str | None = None,
    ) -> None:
        def transform(record: dict[str, Any]) -> dict[str, Any] | None:
            if record.get("cid") != cid:
                return record
            return {
                "cid": cid,
                "erased": True,
                "salted_hash": salted_hash,
                "erased_at": erased_at,
                "tenant_id": record.get("tenant_id"),
                "kind": record.get("kind"),
            }

        self._rewrite(transform, tenant_id=tenant_id)

    def purge(self, cid: str, *, tenant_id: str | None = None) -> None:
        self._rewrite(lambda r: None if r.get("cid") == cid else r, tenant_id=tenant_id)

    def verify_against(self, ledger_cids: set[str]) -> JournalDivergence:
        report = JournalDivergence()
        journal_cids = {r["cid"] for r in self._records(report=report)}
        report.missing_from_journal = sorted(ledger_cids - journal_cids)
        report.journal_only = sorted(journal_cids - ledger_cids)
        return report

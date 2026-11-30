"""Regressions encountered when independent local clients share one store."""
from __future__ import annotations

import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from mnemosyne._file_lock import exclusive_file_lock
from mnemosyne.consolidation import _watermark_flock
from mnemosyne.journal import safe_tenant_filename
from mnemosyne.models import Evidence
from mnemosyne.sqlite_engine import SqliteEngine
from mnemosyne.sqlite_schema import configure_connection


def test_concurrent_first_open_recovers_from_busy_wal_upgrade(tmp_path: Path):
    path = tmp_path / "shared.db"
    observed_contention = threading.Event()

    class ObservedConnection(sqlite3.Connection):
        def execute(self, sql, *args):
            try:
                return super().execute(sql, *args)
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                    observed_contention.set()
                raise

    def connect():
        with closing(sqlite3.connect(path, timeout=0, factory=ObservedConnection)) as peer:
            configure_connection(peer)
            return peer.execute("PRAGMA journal_mode").fetchone()[0]

    with closing(sqlite3.connect(path)) as reader, ThreadPoolExecutor(max_workers=1) as pool:
        reader.execute("CREATE TABLE fixture(id INTEGER)")
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM fixture").fetchall()
        future = pool.submit(connect)
        try:
            assert observed_contention.wait(5), "client never tried the WAL transition"
        finally:
            reader.rollback()
        assert future.result(timeout=5) == "wal"


def test_consolidation_checkpoint_is_exclusive_on_this_platform(tmp_path: Path):
    checkpoint = tmp_path / "profiles" / "shared.json"
    lock_path = checkpoint.with_name(checkpoint.name + ".lock")
    with _watermark_flock(checkpoint):
        with pytest.raises(TimeoutError):
            with exclusive_file_lock(lock_path, timeout=0.1):
                pass
    with exclusive_file_lock(lock_path, timeout=0.1):
        pass


@pytest.mark.parametrize("tenant", ["NUL", "com1.personal", "LPT9"])
def test_reserved_windows_device_tenant_names_round_trip_on_this_platform(tmp_path: Path, tenant: str):
    filename = safe_tenant_filename(tenant, ".db")
    if sys.platform == "win32":
        assert filename.startswith("t-")
    else:
        assert filename == tenant + ".db"
    for _ in range(2):
        with closing(SqliteEngine(tmp_path)) as engine:
            assert engine.export_tenant(tenant)["evidence"] == []
    assert (tmp_path / filename).is_file()


def test_maximum_profile_tenant_length_survives_sqlite_and_journal_sidecars(tmp_path: Path):
    tenant = "a" * 256
    with closing(SqliteEngine(tmp_path / "store", journal_dir=tmp_path / "journals")) as writer:
        writer.append_evidence(
            Evidence(tenant_id=tenant, user_id="owner", actor="user", source_type="chat", content="hello")
        )
    with closing(SqliteEngine(tmp_path / "store")) as reader:
        assert [row["content"] for row in reader.export_tenant(tenant)["evidence"]] == ["hello"]
    assert (tmp_path / "journals" / safe_tenant_filename(tenant, ".journal")).is_file()

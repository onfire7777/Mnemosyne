"""Wave-4 durability and cache regressions."""

import sqlite3

from mnemosyne.sqlite_engine import SqliteEngine
from mnemosyne.sqlite_schema import configure_connection


def test_sqlite_engine_connection_truncates_wal_on_reset(tmp_path):
    engine = SqliteEngine(tmp_path / "store")
    try:
        assert engine._connect("t").execute("PRAGMA journal_size_limit").fetchone()[0] == 0
    finally:
        engine.close()


def test_forgotten_bytes_do_not_survive_in_the_wal_tail_after_a_held_snapshot(tmp_path):
    path = tmp_path / "t.db"
    writer = sqlite3.connect(path, isolation_level=None)
    configure_connection(writer)
    writer.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM t").fetchone()  # pins a snapshot, so the WAL grows past it
    for i in range(1500):
        writer.execute("INSERT INTO t (body) VALUES (?)", ("x" * 3000 + str(i),))
    writer.execute("INSERT INTO t (body) VALUES ('ZEBRA-SECRET-MARKER')")
    writer.execute("DELETE FROM t WHERE body = 'ZEBRA-SECRET-MARKER'")
    reader.execute("COMMIT")
    reader.close()
    for i in range(1200):  # cycle the WAL: autocheckpoint resets it and the limit truncates the stale tail
        writer.execute("INSERT INTO t (body) VALUES (?)", ("y" * 3000 + str(i),))
    wal = (tmp_path / "t.db-wal").read_bytes()
    writer.close()
    assert b"ZEBRA-SECRET-MARKER" not in wal

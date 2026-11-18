"""LearningStore.read reuses parsed state only while the learning revision is unchanged."""
import json
import sqlite3

from mnemosyne.experience.store import LearningStore
from mnemosyne.sqlite_engine import SqliteEngine


def _store(tmp_path):
    engine = SqliteEngine(tmp_path / "root")
    store = LearningStore(engine)
    store.read("t")  # creates the tenant database and schema
    return engine, store


def _write_other_connection(engine, key, payload):
    conn = sqlite3.connect(engine._tenant_db_path("t"))
    with conn:
        conn.execute(
            "INSERT INTO learning_receipts(tenant_id, record_key, payload) VALUES ('t', ?, ?) "
            "ON CONFLICT(tenant_id, record_key) DO UPDATE SET payload = excluded.payload",
            (key, json.dumps(payload)),
        )
    conn.close()


def test_read_sees_writes_from_other_connections(tmp_path):
    engine, store = _store(tmp_path)
    _write_other_connection(engine, "r1", {"v": 1})
    assert store.read("t")["receipts"] == {"r1": {"v": 1}}
    _write_other_connection(engine, "r1", {"v": 2})  # same key, same length: revision still moves
    assert store.read("t")["receipts"] == {"r1": {"v": 2}}


def test_read_hands_out_private_copies(tmp_path):
    engine, store = _store(tmp_path)
    _write_other_connection(engine, "r1", {"v": [1]})
    first = store.read("t")
    first["receipts"]["r1"]["v"].append(99)
    first["receipts"]["injected"] = {}
    assert store.read("t")["receipts"] == {"r1": {"v": [1]}}


def test_read_matches_transaction_state(tmp_path):
    engine, store = _store(tmp_path)
    for i in range(5):
        _write_other_connection(engine, f"r{i}", {"i": i})
    with store.transaction("t") as (state, _):
        expected = state
    assert store.read("t") == expected


def test_read_without_revision_triggers_falls_back(tmp_path):
    engine, store = _store(tmp_path)
    conn = sqlite3.connect(engine._tenant_db_path("t"))
    with conn:
        conn.execute("DROP TRIGGER learning_receipts_revision_update")
    conn.close()
    fresh = LearningStore(engine)
    _write_other_connection(engine, "r1", {"v": 1})
    assert fresh.read("t")["receipts"] == {"r1": {"v": 1}}
    _write_other_connection(engine, "r1", {"v": 2})  # untracked update must still be seen
    assert fresh.read("t")["receipts"] == {"r1": {"v": 2}}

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


def test_learning_read_cannot_skip_a_correction_during_trigger_replacement(tmp_path):
    engine, store = _store(tmp_path)
    with engine:
        _write_other_connection(engine, "r", {"v": 1})
        assert store.read("t")["receipts"]["r"]["v"] == 1
        conn = engine._connect("t")
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='learning_receipts_change_update'").fetchone()[0]
        conn.execute("DROP TRIGGER learning_receipts_change_update")
        _write_other_connection(engine, "r", {"v": 2})
        _write_other_connection(engine, "unrelated", {"v": 3})
        assert store.read("t")["receipts"]["r"]["v"] == 2
        _write_other_connection(engine, "r", {"v": 4})
        conn.execute(sql)
        _write_other_connection(engine, "later", {"v": 5})
        assert store.read("t")["receipts"] == {"r": {"v": 4}, "unrelated": {"v": 3}, "later": {"v": 5}}


def test_legacy_cache_cannot_label_one_writers_state_with_the_next_commit(tmp_path, monkeypatch):
    from mnemosyne.experience.writer import LearningWriter

    with SqliteEngine(tmp_path) as engine:
        writer = LearningWriter(engine)
        # Simulate a legacy store without learning revisions. Both writes are real.
        monkeypatch.setattr(writer.store, "_sqlite_counter", lambda *args: None)
        writer.read("t")
        conn = engine._connect("t")
        commit = conn.commit

        def commit_then_peer():
            commit()
            _write_other_connection(engine, "another", {"v": 2})

        with monkeypatch.context() as patch:
            patch.setattr(conn, "commit", commit_then_peer)
            writer.apply("t", "observe", lambda state: state["policy"].update(enabled=True))
        assert writer.read("t")["receipts"] == {"another": {"v": 2}}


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


def test_retaining_one_tool_argument_releases_unrelated_history():
    import gc
    import weakref
    from copy import copy

    from mnemosyne.experience.store import _CowDict

    class Payload:
        pass

    unrelated = Payload()
    check = weakref.ref(unrelated)
    original = {"tool_events": [{"args": {"count": 1}}]}
    history = _CowDict({"selected": original, "older": {"data": unrelated}})
    args = history["selected"]["tool_events"][0]["args"]
    saved = copy(args)
    del history, unrelated
    gc.collect()
    assert check() is None
    args["count"] = 2
    assert args == {"count": 2}
    assert saved == {"count": 1}
    assert original["tool_events"][0]["args"] == {"count": 1}


def test_large_records_do_not_need_a_second_full_size_sql_text_copy(tmp_path):
    engine, store = _store(tmp_path)
    conn = engine._connect("t")
    original = conn.text_factory
    largest = 0

    def decode(raw):
        nonlocal largest
        largest = max(largest, len(raw))
        return raw.decode()

    conn.text_factory = decode
    try:
        for value in ("🚀", "漢", "\udfff"):
            record = {"events": [value * 300_000], "score": 0.0000123456789, "id": 2**65}
            _write_other_connection(engine, "big", record)
            assert store.read("t")["receipts"]["big"] == record
            store._cache.clear()
            assert store.read("t")["receipts"]["big"] == record
        if sqlite3.sqlite_version_info >= (3, 43):
            assert largest < 300_000
    finally:
        conn.text_factory = original

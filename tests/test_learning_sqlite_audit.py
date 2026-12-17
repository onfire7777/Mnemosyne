"""Learning history survives upgrades, independent writers and portable exports."""
from contextlib import closing
import json
import sqlite3

import pytest

from mnemosyne.experience.runtime import LearningRuntime
from mnemosyne.experience.store import LearningStore
from mnemosyne.sqlite_engine import SqliteEngine
from mnemosyne.store_migrate import _read_sqlite, _write_sqlite


def _envelope(identifier, key):
    event = {"id": identifier, "changes": [{"collection": "episodes", "key": key}]}
    return json.dumps({"source": "experience", "tenant_id": "t", "diff": event}, ensure_ascii=False)


@pytest.mark.parametrize("first", [{"target": "key-1"}, {"audit_id": "event-1"}])
def test_targeted_history_avoids_walking_unrelated_records_and_sees_external_edits(tmp_path, first):
    with SqliteEngine(tmp_path) as engine:
        state = LearningStore(engine)
        conn = engine._connect("t")

        with conn:
            conn.executemany("INSERT INTO audit_log(tenant_id,record) VALUES ('t',?)",
                             ((_envelope(f"event-{i}", f"key-{i}"),) for i in range(2500)))
        expected = state.history("t", **first)
        assert [event["id"] for event in expected] == ["event-1"]
        # A selective read must fit in a fraction of one VM instruction per
        # unrelated event. This bound is independent of machine speed.
        conn.set_progress_handler(lambda: 1, 1800)
        try:
            assert state.history("t", audit_id="event-1") == expected
            assert state.history("t", target="missing") == []
        finally:
            conn.set_progress_handler(None, 0)

        with closing(sqlite3.connect(engine._tenant_db_path("t"))) as peer, peer:
            peer.execute("UPDATE audit_log SET record=? WHERE seq=2", (_envelope("event-1", "项目"),))
            peer.execute("DELETE FROM audit_log WHERE seq=3")
            peer.execute("INSERT OR REPLACE INTO audit_log VALUES (4,'t',?)", (_envelope("event-3", "项目"),))
        assert state.history("t", target="key-1") == state.history("t", audit_id="event-2") == []
        assert [e["id"] for e in state.history("t", target="项目")] == ["event-1", "event-3"]
        assert not state.history("t", audit_id="event-1", target="key-3")


def test_index_cannot_hide_rollback_read_only_or_concurrent_changes(tmp_path):
    with SqliteEngine(tmp_path) as engine, closing(sqlite3.connect(engine._tenant_db_path("t"))) as peer:
        reader = LearningStore(engine)
        conn = engine._connect("t")
        add = "INSERT INTO audit_log(tenant_id,record) VALUES('t',?)"
        with peer:
            peer.execute(add, (_envelope("a", "old"),))
        conn.execute("PRAGMA query_only=1")
        assert reader.history("t", target="old")
        conn.execute("PRAGMA query_only=0")
        conn.execute("BEGIN")
        conn.execute("SELECT seq FROM audit_log").fetchall()
        with peer:
            peer.execute("UPDATE audit_log SET record=?", (_envelope("b", "new"),))
        assert reader.history("t", target="old")
        conn.rollback()
        assert not reader.history("t", target="old")
        assert reader.history("t", target="new")
        conn.execute(add, (_envelope("c", "temporary"),))
        assert reader.history("t", target="temporary")
        conn.rollback()
        assert not reader.history("t", target="temporary")
        with peer:
            peer.execute("DROP TRIGGER learning_audit_dirty_update")
            peer.execute("UPDATE audit_log SET record=?", (_envelope("d", "changed"),))
        assert reader.history("t", target="changed")
    with SqliteEngine(tmp_path) as reopened:
        assert LearningStore(reopened).history("t", audit_id="d")


def _legacy(store, *, malformed=False):
    engine = SqliteEngine(store)
    runtime = LearningRuntime(engine)
    runtime.prepare_context("t", "u", "one", "When is the review?")
    before = runtime.writer.read("t")
    events = runtime.writer.store.history("t")
    path = engine._tenant_db_path("t")
    engine.close()
    # Reproduce the v1 on-disk layout, including a real encrypted event.
    db = sqlite3.connect(path)
    with db:
        db.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
        for key in ("audit_keys", "audit_key_slots"):
            db.execute(f"DROP TABLE IF EXISTS learning_{key}")
            payload = [] if malformed and key == "audit_key_slots" else before["policy"][key]
            db.execute("UPDATE learning_policy_state SET payload=? WHERE tenant_id='t' AND record_key=?",
                       (json.dumps(payload), key))
        db.execute("DELETE FROM meta WHERE key='schema_fast_stamp'")
    db.close()
    return path, before, events


def test_upgrade_preserves_history_and_an_append_only_touches_new_keys(tmp_path):
    store = tmp_path / "old"
    _, before, events = _legacy(store)
    assert events and _read_sqlite(store)["learning_state"]["t"] == before
    engine, peer = SqliteEngine(store), SqliteEngine(store)
    try:
        reader = LearningStore(peer)
        assert reader.read("t") == before
        assert reader.history("t") == events
        conn = engine._connect("t")
        seq = conn.execute("SELECT max(seq) FROM learning_changes").fetchone()[0]
        runtime = LearningRuntime(engine)
        receipt = runtime.prepare_context("t", "u", "two", "What changed since yesterday?")
        after = runtime.writer.read("t")
        assert receipt["receipt_id"] in after["receipts"] and reader.read("t") == after
        changes = [(table, key) for table, key in conn.execute(
            "SELECT record_table, record_key FROM learning_changes WHERE seq>?", (seq,))]
        assert not any(key in {"audit_keys", "audit_key_slots"} for _, key in changes)
        for name in ("audit_keys", "audit_key_slots"):
            changed = {key for table, key in changes if table == f"learning_{name}"}
            assert changed and changed == after["policy"][name].keys() - before["policy"][name].keys()
        history = reader.history("t")
        assert history[:-1] == events and history[-1]["changes"]
        exported = _read_sqlite(store)
        assert exported["learning_state"]["t"] == after
    finally:
        engine.close()
        peer.close()
    restored = tmp_path / "restored"
    _write_sqlite(restored, exported)
    engine = SqliteEngine(restored)
    try:
        assert LearningStore(engine).read("t") == after
        assert LearningStore(engine).history("t") == history
    finally:
        engine.close()


def test_bad_key_map_rolls_back_upgrade_without_losing_the_other_map(tmp_path):
    path, before, _ = _legacy(tmp_path, malformed=True)
    with pytest.raises(ValueError, match="audit_key_slots"):
        SqliteEngine(tmp_path)._connect("t")
    db = sqlite3.connect(path)
    try:
        assert db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() == ("1",)
        keys = db.execute("SELECT payload FROM learning_policy_state WHERE record_key='audit_keys'").fetchone()[0]
        assert json.loads(keys) == before["policy"]["audit_keys"]
    finally:
        db.close()


def test_an_old_connection_cannot_confuse_moved_keys_with_an_empty_keyring(tmp_path):
    path, _, _ = _legacy(tmp_path)
    earlier = sqlite3.connect(path)
    engine = SqliteEngine(tmp_path)
    try:
        assert LearningStore(engine).read("t")["policy"]["audit_keys"]
        # A v1 writer that was already open does not repeat the version check.
        # Its code expects dictionaries, so an empty object would silently
        # start another keyring or skip revoking a key during erasure.
        rows = earlier.execute("SELECT payload FROM learning_policy_state "
                               "WHERE record_key IN ('audit_keys', 'audit_key_slots')").fetchall()
        assert len(rows) == 2 and all(json.loads(row[0]) is None for row in rows)
        with pytest.raises(sqlite3.IntegrityError, match="audit"):
            earlier.execute("UPDATE learning_policy_state SET payload='{}' WHERE record_key='audit_keys'")
    finally:
        engine.close()
        earlier.close()


def test_a_missing_key_table_cannot_silently_become_empty(tmp_path):
    with SqliteEngine(tmp_path) as engine:
        LearningRuntime(engine).prepare_context("t", "u", "one", "Keep this history")
        conn = engine._connect("t")
        with conn:
            conn.execute("DROP TABLE learning_audit_keys")
    with pytest.raises(RuntimeError, match="learning_audit_keys"):
        _read_sqlite(tmp_path)
    with SqliteEngine(tmp_path) as reopened, pytest.raises(RuntimeError, match="learning_audit_keys"):
        reopened._connect("t")


def test_v1_cannot_replace_a_missing_keyring_with_an_empty_one(tmp_path):
    path, _, _ = _legacy(tmp_path)
    db = sqlite3.connect(path)
    with db:
        db.execute("UPDATE learning_policy_state SET payload='null' WHERE record_key='audit_keys'")
    db.close()
    with SqliteEngine(tmp_path) as engine, pytest.raises(ValueError, match="audit_keys"):
        engine._connect("t")


def test_renamed_learning_row_disappears_from_a_warm_peer(tmp_path):
    with SqliteEngine(tmp_path) as engine, SqliteEngine(tmp_path) as peer:
        conn = engine._connect("t")
        with conn:
            conn.execute("""INSERT INTO learning_policy_state VALUES ('t','old','{"version":1}')""")
        reader = LearningStore(peer)
        assert reader.read("t")["policy"] == {"old": {"version": 1}}
        with conn:
            conn.execute("UPDATE learning_policy_state SET record_key='new' WHERE record_key='old'")
        assert reader.read("t")["policy"] == {"new": {"version": 1}}


def test_a_lost_marker_cannot_hide_keys_from_erasure_or_export(tmp_path):
    with SqliteEngine(tmp_path) as engine, SqliteEngine(tmp_path) as peer:
        LearningRuntime(engine).prepare_context("t", "u", "one", "Keep this history")
        reader = LearningStore(peer)
        assert reader.read("t")["policy"]["audit_keys"]
        conn = engine._connect("t")
        with conn:
            conn.execute("DELETE FROM learning_policy_state WHERE record_key='audit_keys'")
        with pytest.raises(ValueError, match="audit_keys"):
            reader.read("t")
        with pytest.raises(ValueError, match="audit_keys"):
            reader.history("t", target="missing")
        with pytest.raises(ValueError, match="audit_keys"):
            _read_sqlite(tmp_path)


def test_peer_drops_the_erased_key_but_can_still_read_independent_history(tmp_path):
    engine, other = SqliteEngine(tmp_path), SqliteEngine(tmp_path)
    try:
        reader = LearningStore(other)
        assert not reader.read("t")["receipts"]
        runtime = LearningRuntime(engine)
        episode = runtime.observe_turn("t", "u", "s", "Test the orange widget", "Done")
        source = runtime.episode("t", episode["episode_id"])["source_cids"][0]
        runtime.prepare_context("t", "u", "independent", "unrelated")
        before = reader.read("t")
        assert "orange widget" in str(reader.history("t"))
        assert engine.forget("t", source)["erased"]
        after = reader.read("t")
        assert before["policy"]["audit_keys"].keys() - after["policy"]["audit_keys"].keys()
        assert after == runtime.writer.read("t")
        history = reader.history("t")
        assert "orange widget" not in str(history)
        assert any(event["op"] == "learning.capture" and not event.get("erased") for event in history)
    finally:
        engine.close()
        other.close()



def test_cold_lookup_opens_only_the_requested_record_and_keys(tmp_path):
    with SqliteEngine(tmp_path) as engine:
        runtime = LearningRuntime(engine)
        runtime.prepare_context("t", "u", "one", "When is the review?")
        runtime.prepare_context("t", "u", "two", "Where is the meeting?")
        history = runtime.writer.store.history("t")
        expected = history[0]
        assert expected["changes"] and not expected.get("erased")

    with SqliteEngine(tmp_path) as engine:
        conn, reader = engine._connect("t"), LearningStore(engine)
        reads = set()

        def observe(op, table, *_):
            if op == sqlite3.SQLITE_READ:
                reads.add(table)
            return sqlite3.SQLITE_OK

        conn.set_authorizer(observe)
        try:
            assert reader.history("t", audit_id=expected["id"]) == [expected]
            assert reader.history("t", target="not-a-memory") == []
        finally:
            conn.set_authorizer(None)
        assert "learning_audit_keys" in reads
        assert not reads.intersection({"learning_episodes", "learning_receipts", "learning_artifacts",
                                       "learning_stats", "learning_credit", "learning_defects"})
        assert reader.history("t") == history
        assert reader.read("t")["receipts"]


def test_large_audit_diff_reads_exactly_the_selected_revision(tmp_path):
    with SqliteEngine(tmp_path) as engine:
        store = LearningStore(engine)
        conn = engine._connect("t")
        original = json.loads(_envelope("earlier", "项目"))
        latest = json.loads(_envelope("updated", "项目"))
        for i, event in enumerate((original, latest)):
            event["diff"]["changes"][0]["after"] = {"text": "雪"*120000, "rank": i, "score": 0.12345678912345678}
        with conn:
            conn.executemany("INSERT INTO audit_log VALUES (?,'t',?)",
                             ((seq, json.dumps(row, ensure_ascii=False)) for seq, row in [(81, latest), (7, original)]))
        assert store.history("t", audit_id="updated") == [latest["diff"]]
        assert store.history("t", target="项目") == store.history("t") == [original["diff"], latest["diff"]]
        with conn:
            conn.execute("UPDATE audit_log SET record=? WHERE seq=7", (_envelope("replacement", "other"),))
        assert store.history("t", target="项目") == [latest["diff"]]

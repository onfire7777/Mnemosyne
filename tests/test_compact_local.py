"""Run the operator's maintenance command against real SQLite files."""

from __future__ import annotations

import gzip
import json
import sqlite3
from hashlib import sha256
from pathlib import Path

import pytest

from mnemosyne.cli import compact_local_store
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import seed_evidence


@pytest.fixture
def store(tmp_path):
    engine = SqliteEngine(tmp_path / "store")
    try:
        conn = engine._connect("t")
        yield engine, conn, engine._tenant_db_path("t")
    finally:
        engine.close()


def _index(conn):
    return dict(conn.execute("SELECT cid, content FROM evidence_fts"))


def _audit(conn, op, *, when="2000-01-01T00:00:00Z", actor="jane", diff=None):
    record = json.dumps(dict(op=op, actor=actor, at=when, target_id="a", diff=diff))
    conn.execute("INSERT INTO audit_log(tenant_id,record) VALUES ('t',?)", (record,))
    return record


@pytest.mark.parametrize("vacuum", [False, True])
def test_rebuild_restores_live_search_and_future_updates(store, vacuum):
    engine, conn, path = store
    removed = seed_evidence(engine, "t", "u", "retired search term")
    cid = seed_evidence(engine, "t", "u", "april")
    seed_evidence(engine, "t", "u", "internal", source_type="learning_host_amendment")
    with conn:
        conn.execute("UPDATE evidence SET erased=1 WHERE cid=?", (removed,))
        conn.execute("UPDATE evidence SET temporal_anchors='firstanchor' WHERE cid=?", (cid,))
        # An old index has a stale row and has lost a valid one.
        conn.execute("DELETE FROM evidence_fts")
        conn.execute("INSERT INTO evidence_fts(cid, content) VALUES ('orphan', 'stale')")
    report = compact_local_store(path, backup=False, vacuum=vacuum)
    assert report["quick_check"] == "ok"
    assert _index(conn) == {cid: "april\nfirstanchor"}
    with conn:
        conn.execute("UPDATE evidence SET temporal_anchors='nextanchor' WHERE cid=?", (cid,))
        assert conn.execute("SELECT cid FROM evidence_fts WHERE evidence_fts MATCH 'nextanchor'").fetchone()[0] == cid
        conn.execute("UPDATE evidence SET erased=1 WHERE cid=?", (cid,))
        assert not _index(conn)
    live = seed_evidence(engine, "t", "u", "new after maintenance")
    assert _index(conn) == {live: "new after maintenance"}


def test_rebuild_restores_unicode_tokenizer_after_index_drift(store):
    engine, conn, path = store
    cid = seed_evidence(engine, "t", "u", "Résumé")
    with conn:
        conn.execute("DROP TABLE evidence_fts")
        conn.execute("CREATE VIRTUAL TABLE evidence_fts USING fts5(cid, tenant_id, branch, content, tokenize='ascii')")
    compact_local_store(path, backup=False, vacuum=False)
    found = conn.execute("SELECT cid FROM evidence_fts WHERE evidence_fts MATCH 'resume'")
    assert [r[0] for r in found] == [cid]


def test_late_failure_rolls_back_index_data_and_uncommitted_archive(store, tmp_path):
    engine, conn, path = store
    output = "repeated output " * 100
    seed_evidence(engine, "t", "u", output, source_type="learning_tool_result",
                  metadata={"tool_observation": {"output": output}})
    seed_evidence(engine, "t", "u", "still searchable")
    with conn:
        _audit(conn, "search")
        conn.execute("""CREATE TRIGGER fail_delete BEFORE DELETE ON audit_log
                        BEGIN SELECT RAISE(ABORT,'cannot delete'); END""")
    archive = tmp_path / "archive"

    def contents():
        return [list(map(tuple, conn.execute(f"SELECT * FROM {table}")))
                for table in ("evidence", "evidence_fts", "audit_log", "sqlite_master")]

    before = contents()
    with pytest.raises(sqlite3.IntegrityError, match="cannot delete"):
        compact_local_store(path, backup=False, archive_dir=archive)
    assert contents() == before
    assert not list(archive.glob("*"))


def test_archive_chain_matches_discarded_rows_and_cannot_be_overwritten(store, tmp_path):
    _, conn, path = store
    with conn:
        old = [_audit(conn, "search", diff={"tag": "é"}), _audit(conn, "add_relation")]
        kept = [_audit(conn, "add_relation", when="2999-01-01T00:00:00Z", actor=a)
                for a in ("jane", "jules")]
        old.append(_audit(conn, "add_relation", when="2999-01-01T00:00:00Z"))
    options = dict(archive_dir=tmp_path, backup=False, stamp="repeat")
    estimates = compact_local_store(path, dry_run=True, **options)["estimates"]["audit_log"]
    assert (estimates["rows_to_prune"], estimates["rows_to_dedup"]) == (2, 1)
    assert not list(tmp_path.glob("*.gz"))
    report = compact_local_store(path, **options)
    assert [row[0] for row in conn.execute("SELECT record FROM audit_log ORDER BY seq")] == kept
    archive = Path(report["archive"]["archive_path"])
    manifest = Path(report["archive"]["manifest_path"])
    data = json.loads(manifest.read_bytes())
    assert sha256(archive.read_bytes()).hexdigest() == data["archive_file_sha256"]
    previous = data["genesis_sha256"]
    for expected, line in zip(old, gzip.decompress(archive.read_bytes()).splitlines(), strict=True):
        row = json.loads(line)
        assert row["record"] == expected and row["prev_chain_sha256"] == previous
        digest = sha256(expected.encode()).hexdigest()
        previous = sha256(f"{previous}:{row['seq']}:{digest}".encode()).hexdigest()
        assert previous == row["chain_sha256"]
    assert previous == data["head_chain_sha256"]
    for file in (archive, manifest):
        assert file.stat().st_mode & 0o077 == 0
    with conn:
        _audit(conn, "search")
    with pytest.raises(FileExistsError):
        compact_local_store(path, **options)
    assert sha256(archive.read_bytes()).hexdigest() == data["archive_file_sha256"]
    assert json.loads(manifest.read_bytes()) == data
    assert conn.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 3


def test_open_repairs_missing_search_table_before_using_fast_path(store):
    engine, conn, path = store
    cid = seed_evidence(engine, "t", "u", "old full text match")
    conn.execute("DROP TABLE evidence_fts")
    engine.close()
    recovered = SqliteEngine(path.parent)
    try:
        assert _index(recovered._connect("t")) == {cid: "old full text match"}
    finally:
        recovered.close()


def test_future_schema_refused_before_any_maintenance(store, tmp_path):
    _, conn, path = store
    with conn:
        conn.execute("INSERT OR REPLACE INTO meta VALUES('schema_version','99999999')")
        record = _audit(conn, "search")
    for dry in (True, False):
        with pytest.raises(RuntimeError, match="newer Mnemosyne"):
            compact_local_store(path, dry_run=dry)
        assert conn.execute("SELECT record FROM audit_log").fetchone()[0] == record
        assert not list(path.parent.glob("*.bak-*"))


def test_backup_survives_a_repeat_and_forget_reaches_it(store):
    from contextlib import closing

    from mnemosyne.backup import list_backups, restore_store, verify_backup
    from mnemosyne.mcp_tools import MemoryTools

    engine, conn, path = store
    cid = seed_evidence(engine, "t", "u", "forget this copy as well")
    other = seed_evidence(engine, "t", "u", "independent")
    backup = Path(compact_local_store(path, stamp="backup")["backup_path"])

    def contents():
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as copy:
            return dict(copy.execute("SELECT cid,content FROM evidence WHERE erased=0"))

    assert contents() == {cid: "forget this copy as well", other: "independent"}
    seed_evidence(engine, "t", "u", "later")
    with pytest.raises(FileExistsError):
        compact_local_store(path, stamp="backup")
    assert len(contents()) == 2
    result = MemoryTools(engine).forget("t", cid, erasure_mode="hard_delete_legal")
    assert result["erased"] and result["backups"] == {"scrubbed": 1, "failed": 0}
    assert contents() == {other: "independent"}
    assert not list_backups("sqlite", path.parent)
    snapshot = backup.parent.parent
    assert verify_backup(snapshot)["files"]
    with pytest.raises(ValueError, match="single|partial"):
        restore_store("sqlite", path.parent, snapshot)


def test_dry_run_and_apply_use_the_exact_filename_and_skip_non_stores(tmp_path):
    from contextlib import closing

    path = tmp_path / "manual?#.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE audit_log(seq integer primary key, tenant_id text, record text)")
        _audit(conn, "search")
    before = path.read_bytes()
    for dry in (True, False):
        assert compact_local_store(path, dry_run=dry).get("skipped")
    assert path.read_bytes() == before and list(tmp_path.iterdir()) == [path]


def test_keep_provenance_and_undo_data_while_compacting_regular_events(store):
    _, conn, path = store
    diff = {"changes": [{"before": "able to undo " * 60, "after": "something new"}]}
    with conn:
        keep = [_audit(conn, op, diff=diff) for op in
                ("forget", "retier_evidence_trust", "erase", "privacy_backfill", "learning.rollback")]
        undo = json.dumps(dict(op="learning.amend", source="experience", diff=diff))
        conn.execute("INSERT INTO audit_log(tenant_id,record) VALUES ('t',?)", (undo,))
        raw = _audit(conn, "scan", diff=diff, when="2999-01-01")
    for changed in (1, 0):
        results = compact_local_store(path, backup=False, max_audit_record_bytes=60)
        rows = [r[0] for r in conn.execute("SELECT record FROM audit_log ORDER BY seq")]
        assert rows[:-1] == [*keep, undo]
        assert len(rows[-1]) < len(raw)
        assert json.loads(rows[-1])["diff"]["original_sha256"] == sha256(raw.encode()).hexdigest()
        assert results["stats"]["audit_log"]["compacted_rows"] == changed


def test_source_window_keeps_every_revision_a_reader_can_still_use(store):
    engine, conn, path = store
    with conn:
        conn.execute("INSERT OR REPLACE INTO memory_source_revisions VALUES('t', 5100)")
        conn.executemany("INSERT INTO memory_source_changes VALUES('t',?,'evidence','main',?)",
                         ((i, str(i % 3)) for i in range(1, 5101)))
    assert compact_local_store(path, dry_run=True)["estimates"]["memory_source_changes"]["rows_to_prune"] == 1004
    stats = compact_local_store(path, backup=False)["stats"]
    assert stats["memory_source_changes"]["rows_after"] == 4096
    assert engine.mental_model_source_revision("t") == 5100
    assert engine.mental_model_source_changes("t", "main", 1004) == [
        ("evidence", "main", cid) for cid in ("0", "1", "2")
    ]
    assert engine.mental_model_source_changes("t", "main", 1003) == [("*", "*", "*")]


def test_tool_output_and_episode_only_drop_recoverable_copies(store):
    engine, conn, path = store
    log = "unique diagnostic\n" * 90
    # The shorter diagnostic is also in the combined stream. A second pass
    # must not replace the full span with that substring.
    raw = "output — here\n" * 500 + log
    event = {"output": raw, "stdout": raw, "stderr": log, "command": "pytest", "source": "tool"}
    cid = seed_evidence(engine, "t", "u", "pytest\n" + raw, actor="tool", session_id="s",
                        source_type="learning_tool_result", metadata={"tool_observation": event})
    episode = {"tenant_id": "t", "user_id": "u", "session_id": "s", "source_cids": [cid],
               "tool_events": [{**event, "source_cid": cid}, {"output": log}]}
    with conn:
        conn.execute("INSERT INTO learning_episodes VALUES('t','key',?)", (json.dumps(episode),))
    for changed in (1, 0):
        blob = conn.execute("SELECT payload FROM learning_episodes").fetchone()[0]
        before = engine.get_evidence("t", cid)
        preview = compact_local_store(path, dry_run=True)["estimates"]
        assert before == engine.get_evidence("t", cid)
        assert conn.execute("SELECT payload FROM learning_episodes").fetchone()[0] == blob
        results = compact_local_store(path, backup=False)["stats"]
        source = engine.get_evidence("t", cid)
        meta = source.metadata["tool_observation"]
        assert source.content[slice(*meta["output_span"])] == raw
        assert meta["stderr"] == log and "output" not in meta and "stdout" not in meta
        first, second = json.loads(conn.execute("SELECT payload FROM learning_episodes").fetchone()[0])["tool_events"]
        assert first["excerpt_512"] == raw[:512] and first["output_sha256"] == sha256(raw.encode()).hexdigest()
        assert first["stderr"] == log and "output" not in first
        assert second == {"output": log}
        for key in ("evidence_tool_metadata", "learning_episodes"):
            assert preview[key]["rows_to_compact"] == results[key]["compacted_rows"] == changed
            assert preview[key]["estimated_saved_bytes"] == results[key]["saved_bytes"]


@pytest.mark.parametrize("dtype, code, width", [("f16", "e", 2), ("f32", "f", 4), ("f64", "d", 8)])
def test_cache_preview_only_counts_rows_the_provider_can_read(tmp_path, dtype, code, width):
    import struct
    from contextlib import closing

    from mnemosyne.cli import compact_embedding_cache
    from mnemosyne.retrieval import _unpack_embedding_cache_blob

    path = tmp_path / "legacy?#.sqlite"
    valid = [1.0, 0.125, -0.5, -0.0]
    invalid = ["not json", "[1]", "[1,2,false,4]", "[1,NaN,3,4]", "[0,0,0,0]", "[1,2,3,\"4\"]"]
    if dtype != "f64":
        invalid.extend(["[1,0,0,1e100]", "[0,0,0,1e-100]"])
    with closing(sqlite3.connect(path)) as conn:
        with conn:
            conn.execute("CREATE TABLE http_embedding_cache(scope_sha256, last_access_at, dims, vector_json)")
            conn.executemany("INSERT INTO http_embedding_cache VALUES ('a',1,4,?)",
                             ((r,) for r in [json.dumps(valid), *invalid]))
        preview = compact_embedding_cache(path, dtype=dtype, dry_run=True)
        assert preview["rows_to_migrate"] == 1 and preview["estimated_blob_bytes"] == 4 * width + 4
        assert len(conn.execute("PRAGMA table_info(http_embedding_cache)").fetchall()) == 4
        result = compact_embedding_cache(path, dtype=dtype)
        assert result["rows_migrated"] == 1 and result["rows_skipped_invalid"] == len(invalid)
        (raw, binary), *others = conn.execute("SELECT vector_json, vector_blob FROM http_embedding_cache ORDER BY rowid")
        assert not raw and binary == ("MN" + dtype[1:]).encode() + struct.pack("<4" + code, *valid)
        assert _unpack_embedding_cache_blob(binary, 4) == valid
        assert others == [(bad, None) for bad in invalid]
        assert compact_embedding_cache(path, dtype=dtype, dry_run=True)["rows_to_migrate"] == 0


def test_cache_migration_keeps_precision_by_default_and_late_failure_is_atomic(tmp_path):
    from contextlib import closing

    from mnemosyne.cli import compact_embedding_cache
    from mnemosyne.retrieval import _unpack_embedding_cache_blob

    path = tmp_path / "legacy.sqlite"
    original = [1.0000000000000002, -1e-45, 0.12345678901234566]
    count = 1100
    with closing(sqlite3.connect(path)) as conn:
        with conn:
            conn.execute("CREATE TABLE http_embedding_cache(scope_sha256, last_access_at, dims, vector_json)")
            conn.executemany("INSERT INTO http_embedding_cache VALUES ('a',1,3,?)", [(json.dumps(original),)] * count)
            conn.execute("""CREATE TRIGGER reject_last BEFORE UPDATE ON http_embedding_cache WHEN old.rowid=1100
                            BEGIN SELECT RAISE(ABORT,'late rejection'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="late rejection"):
            compact_embedding_cache(path, backup=False)
        assert conn.execute("SELECT COUNT(*) FROM http_embedding_cache WHERE vector_json != ''").fetchone()[0] == count
        assert len(conn.execute("PRAGMA table_info(http_embedding_cache)").fetchall()) == 4
        conn.execute("DROP TRIGGER reject_last")
        assert compact_embedding_cache(path, backup=False)["rows_migrated"] == count
        blob, = conn.execute("SELECT vector_blob FROM http_embedding_cache").fetchone()
        assert _unpack_embedding_cache_blob(blob, 3) == original


def test_legacy_page_vectors_migrate_without_replacing_conflicts(store):
    from mnemosyne.sqlite_schema import pack_embedding, unpack_embedding

    _, conn, path = store
    original = [0.5, 0.01, 0.2]
    other = pack_embedding([0.3, 0.4, 0.5])
    samples = [(original, None), (original, other), ([0, float("inf")], None), ([True, 1], None)]
    with conn:
        conn.executemany(
            """INSERT INTO knowledge_pages(tenant_id,page_id,path,title,content_markdown,created_at,updated_at,maintenance,embedding)
               VALUES('t',?,?,'Title','body','2000-01-01','2000-01-01',?,?)""",
            ((str(i), str(i), json.dumps({"keep": i, "embedding": vec}), blob) for i, (vec, blob) in enumerate(samples)),
        )
    summary = compact_local_store(path, dry_run=True)
    assert summary["estimates"]["knowledge_pages_embeddings"]["rows_to_migrate"] == 1
    report = compact_local_store(path, backup=False)
    assert report["stats"]["knowledge_pages_embeddings"]["migrated_rows"] == 1
    for i, (metadata, blob) in enumerate(conn.execute("SELECT maintenance,embedding FROM knowledge_pages ORDER BY page_id")):
        if not i:
            assert unpack_embedding(blob) == original and json.loads(metadata) == {"keep": 0}
        else:
            assert json.loads(metadata) == {"keep": i, "embedding": samples[i][0]}
            assert blob == samples[i][1]

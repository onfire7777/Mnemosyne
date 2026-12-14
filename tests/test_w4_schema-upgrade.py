"""Focused regressions for the schema-upgrade batch (store migrations)."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from mnemosyne import Evidence
from mnemosyne._temporal_anchors import TEMPORAL_ANCHOR_VERSION
from mnemosyne._temporal_anchors import extract_write_time_temporal_anchors as anchors
from mnemosyne._temporal_anchors import format_temporal_anchor_index_text
from mnemosyne.sqlite_engine import SqliteEngine
from mnemosyne.sqlite_schema import configure_connection

LA = ZoneInfo("America/Los_Angeles")


def _evidence(content: str, identity: str) -> Evidence:
    return Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="chat", source_identity=identity,
        content=content, created_at=datetime(2026, 12, 3, 20, 30, tzinfo=LA),
        metadata={"source_timezone": "America/Los_Angeles"}, access_policy={"tenant": "t"},
    )


def _raw(path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    configure_connection(conn)
    return conn


def test_sqlite_anchor_backfill_is_batched_resumable_and_never_locks_out(tmp_path):
    engine = SqliteEngine(tmp_path / "sq")
    seed = engine.append_evidence(_evidence("I went to the dentist yesterday.", "seed"))
    gone = engine.append_evidence(_evidence("I flew home yesterday.", "gone"))
    engine.forget("t", gone)
    path = engine._tenant_db_path("t")
    engine.close()
    raw = _raw(path)
    cols = [row[1] for row in raw.execute("PRAGMA table_info(evidence)")]
    picked = ", ".join(
        "cid || '-' || n" if c == "cid" else "'stale'" if c == "temporal_anchors" else c for c in cols
    )
    with raw:
        raw.execute(
            f"WITH RECURSIVE s(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM s WHERE n < 1199) "
            f"INSERT INTO evidence({', '.join(cols)}) SELECT {picked} FROM evidence, s WHERE cid = ?",
            (seed,),
        )
        # What an older resolver left behind: stale text and no per-row version.
        raw.execute("UPDATE evidence SET temporal_anchors = 'stale' WHERE cid = ?", (seed,))
        raw.execute("UPDATE evidence SET anchor_version = 0")
    changes = raw.execute("SELECT count(*) FROM memory_source_changes").fetchone()[0]

    def stale() -> int:
        return raw.execute("SELECT count(*) FROM evidence WHERE anchor_version < ?", (TEMPORAL_ANCHOR_VERSION,)).fetchone()[0]

    # One batch only: its progress is committed, the rest waits for later opens.
    SqliteEngine._backfill_temporal_anchors(raw, "t", budget_s=0, batch=500)
    assert stale() == 1201 - 500

    # Another client reads and writes meanwhile; its open resumes the backfill.
    other = SqliteEngine(tmp_path / "sq")
    other.append_evidence(_evidence("Lunch with Ana tomorrow.", "other"))
    assert other.lexical_search("dentist", 3, {"tenant_id": "t", "branch": "main"})
    other.close()
    for _ in range(10):
        SqliteEngine._backfill_temporal_anchors(raw, "t", budget_s=0, batch=500)
    assert stale() == 0

    fresh = format_temporal_anchor_index_text(
        anchors("I went to the dentist yesterday.", created_at=datetime(2026, 12, 3, 20, 30, tzinfo=LA),
                tz="America/Los_Angeles")
    )
    rows = raw.execute("SELECT cid, erased, temporal_anchors FROM evidence WHERE cid LIKE ?", (f"{seed}%",)).fetchall()
    assert len(rows) == 1200 and {r["temporal_anchors"] for r in rows} == {fresh}
    assert raw.execute("SELECT temporal_anchors FROM evidence WHERE cid = ?", (gone,)).fetchone()[0] == ""
    # One wildcard change per batch (3) plus the other client's insert, not two per row.
    assert raw.execute("SELECT count(*) FROM memory_source_changes").fetchone()[0] - changes <= 4
    raw.close()


def test_sqlite_anchor_freshness_is_per_row_and_never_downgrades(tmp_path):
    engine = SqliteEngine(tmp_path / "sq")
    old = engine.append_evidence(_evidence("Yesterday I adopted a cat named Miso.", "old"))
    newer = engine.append_evidence(_evidence("I went to the dentist yesterday.", "newer"))
    same = engine.append_evidence(_evidence("The weather was nice.", "same"))
    gone = engine.append_evidence(_evidence("I flew home yesterday.", "gone"))
    engine.forget("t", gone)
    conn = engine._connect("t")
    with conn:
        # An older release wrote `old` after this store was already stamped and open.
        conn.execute("UPDATE evidence SET temporal_anchors = '', anchor_version = 0 WHERE cid = ?", (old,))
        # A newer release wrote `newer` with its own anchors.
        conn.execute(
            "UPDATE evidence SET temporal_anchors = 'custom', anchor_version = ? WHERE cid = ?",
            (TEMPORAL_ANCHOR_VERSION + 1, newer),
        )
        conn.execute("UPDATE evidence SET anchor_version = 0 WHERE cid IN (?, ?)", (same, gone))
    changes = conn.execute("SELECT count(*) FROM memory_source_changes").fetchone()[0]
    engine.close()

    engine = SqliteEngine(tmp_path / "sq")
    conn = engine._connect("t")
    stored = {r["cid"]: r for r in conn.execute("SELECT cid, temporal_anchors, anchor_version FROM evidence")}
    assert stored[old]["temporal_anchors"] == format_temporal_anchor_index_text(
        anchors("Yesterday I adopted a cat named Miso.", created_at=datetime(2026, 12, 3, 20, 30, tzinfo=LA),
                tz="America/Los_Angeles")
    ) != ""
    assert (stored[newer]["temporal_anchors"], stored[newer]["anchor_version"]) == ("custom", TEMPORAL_ANCHOR_VERSION + 1)
    assert stored[gone]["temporal_anchors"] == "" and stored[gone]["anchor_version"] == TEMPORAL_ANCHOR_VERSION
    assert stored[same]["anchor_version"] == TEMPORAL_ANCHOR_VERSION
    # One wildcard change for the re-anchored row; version-only stamps add none.
    assert conn.execute("SELECT count(*) FROM memory_source_changes").fetchone()[0] - changes == 1
    engine.close()


def _store_shape() -> str:
    """Field names of every persisted row type, the policy, and _persist's top-level keys."""
    import dataclasses
    import hashlib
    import inspect
    import json
    import re

    from mnemosyne import engine as local
    from mnemosyne.policy import OperatingPolicy

    models = (local.Evidence, local.Assertion, local.Relation, local.Preference, local.Justification,
              local.Contradiction, local.CalibrationSet, local.Intention, local.WorkingMemoryItem, OperatingPolicy)
    source = inspect.getsource(local.LocalMemoryEngine._persist)
    shape = {m.__name__: sorted(f.name for f in dataclasses.fields(m)) for m in models}
    shape["_persist"] = sorted(set(re.findall(r'^\s+"(\w+)": ', source, re.M)) | set(re.findall(r'data\["(\w+)"\]', source)))
    return hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()


def test_local_store_shape_is_pinned_to_its_format_version():
    from mnemosyne.engine import STORE_FORMAT_VERSION

    # Format 3 stores the model source revision and optional relation history.
    # A persisted field or store key changed: bump STORE_FORMAT_VERSION, then re-pin this hash.
    assert (STORE_FORMAT_VERSION, _store_shape()) == (3, "10ec6778a745a5213e6a7847dd8e8ad5eb76d2153a9b0cb4bc47be4d4228db04")


def test_format_2_model_upgrades_only_on_write_and_never_reuses_a_source_revision(tmp_path, monkeypatch):
    import json

    import pytest

    from mnemosyne import engine as local
    from tests.test_mental_model_storage import record

    store = tmp_path / "store.json"
    old = {**record(), "source_revision": 17, "version": 1}
    store.write_text(json.dumps({"format_version": 2, "mental_models": [old]}))
    original = store.read_bytes()
    with local.LocalMemoryEngine(store, read_only=True) as reader:
        assert reader.get_mental_model_record("t", "m") == old
        assert reader.mental_model_source_revision("t") > 17
    assert store.read_bytes() == original

    with local.LocalMemoryEngine(store) as writer:
        writer.append_evidence(_evidence("Launch moved to November.", "move"))
        revision = writer.mental_model_source_revision("t")
    upgraded = store.read_bytes()
    data = json.loads(upgraded)
    assert data["format_version"] == 3 and data["model_source_revision"] == revision > 17
    assert data["mental_models"] == [old] and "source_change_events" not in data
    with local.LocalMemoryEngine(store) as reader:
        assert reader.mental_model_source_revision("t") == revision
    monkeypatch.setattr(local, "STORE_FORMAT_VERSION", 2)
    with pytest.raises(RuntimeError, match=r"newer Mnemosyne \(format 3 > 2\)"):
        local.LocalMemoryEngine(store)
    assert store.read_bytes() == upgraded


def test_format_1_store_upgrades_and_a_format_1_reader_refuses_it_cleanly(tmp_path):
    import json

    import pytest

    from mnemosyne import LocalMemoryEngine
    from mnemosyne.engine import STORE_FORMAT_VERSION
    from mnemosyne.policy import OperatingPolicy

    added = ("learning_ratified_proposals", "host_injection_byte_budget", "workspace_mismatch_factor",
             "relative_score_cutoff", "currency_stale_after_days", "learning_retention_days")
    store = tmp_path / "store.json"
    engine = LocalMemoryEngine(store_path=store)
    engine.append_evidence(_evidence("I went to the dentist yesterday.", "seed"))
    engine.close()
    data = json.loads(store.read_text())
    # What a format-1 release wrote: no format-2 policy fields.
    data["format_version"] = 1
    data["policy"] = {k: v for k, v in data["policy"].items() if k not in added}
    store.write_text(json.dumps(data))

    engine = LocalMemoryEngine(store_path=store)
    assert {k: getattr(engine.policy, k) for k in added} == {k: getattr(OperatingPolicy(), k) for k in added}
    engine.append_evidence(_evidence("Lunch with Ana tomorrow.", "other"))
    engine.close()
    upgraded = json.loads(store.read_text())
    assert upgraded["format_version"] == STORE_FORMAT_VERSION and set(added) <= set(upgraded["policy"])

    # A format-1 reader gets the clean format refusal before it ever parses the new policy fields.
    import mnemosyne.engine as local

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(local, "STORE_FORMAT_VERSION", 1)
        with pytest.raises(RuntimeError, match=rf"newer Mnemosyne \(format {STORE_FORMAT_VERSION} > 1\)"):
            LocalMemoryEngine(store_path=store)


def test_local_store_refuses_newer_format_and_stamps_older(tmp_path):
    import hashlib
    import json

    import pytest

    from mnemosyne import LocalMemoryEngine
    from mnemosyne.engine import STORE_FORMAT_VERSION

    store = tmp_path / "store.json"
    engine = LocalMemoryEngine(store_path=store)
    engine.append_evidence(_evidence("I went to the dentist yesterday.", "seed"))
    engine.close()
    data = json.loads(store.read_text())
    assert data["format_version"] == STORE_FORMAT_VERSION

    # Unstamped (pre-version) stores still open, and their next write stamps them.
    del data["format_version"]
    store.write_text(json.dumps(data))
    engine = LocalMemoryEngine(store_path=store)
    engine.append_evidence(_evidence("Lunch with Ana tomorrow.", "other"))
    engine.close()
    assert json.loads(store.read_text())["format_version"] == STORE_FORMAT_VERSION

    data = json.loads(store.read_text())
    store.write_text(json.dumps({**data, "format_version": STORE_FORMAT_VERSION + 1}))
    before = hashlib.sha256(store.read_bytes()).hexdigest()
    for read_only in (False, True):
        with pytest.raises(RuntimeError, match="newer Mnemosyne"):
            LocalMemoryEngine(store_path=store, read_only=read_only)
    assert hashlib.sha256(store.read_bytes()).hexdigest() == before
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("store.json")) == ["store.json", "store.json.lock"]


def test_sqlite_store_refuses_newer_schema_version(tmp_path):
    import hashlib

    import pytest

    from mnemosyne.sqlite_schema import SCHEMA_VERSION

    engine = SqliteEngine(tmp_path / "sq")
    engine.append_evidence(_evidence("I went to the dentist yesterday.", "seed"))
    path = engine._tenant_db_path("t")
    engine.close()
    raw = _raw(path)
    with raw:
        raw.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(SCHEMA_VERSION + 1),))
    raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    raw.close()
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(RuntimeError, match="newer Mnemosyne"):
        SqliteEngine(tmp_path / "sq")._connect("t")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before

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
        raw.execute("UPDATE evidence SET temporal_anchors = 'stale' WHERE cid = ?", (seed,))
        raw.execute("DELETE FROM meta WHERE key = 'temporal_anchor_version'")
    changes = raw.execute("SELECT count(*) FROM memory_source_changes").fetchone()[0]
    eligible = [r[0] for r in raw.execute("SELECT rowid FROM evidence WHERE erased = 0 ORDER BY rowid")]

    # One batch only: progress is committed and the version is not yet claimed.
    SqliteEngine._backfill_temporal_anchors(raw, "t", budget_s=0, batch=500)
    meta = dict(raw.execute("SELECT key, value FROM meta").fetchall())
    assert meta["temporal_anchor_backfill"] == f"{TEMPORAL_ANCHOR_VERSION}:{eligible[499]}"
    assert "temporal_anchor_version" not in meta

    # Another client reads and writes meanwhile; its open resumes the backfill.
    other = SqliteEngine(tmp_path / "sq")
    other.append_evidence(_evidence("Lunch with Ana tomorrow.", "other"))
    assert other.lexical_search("dentist", 3, {"tenant_id": "t", "branch": "main"})
    other.close()
    for _ in range(10):
        SqliteEngine._backfill_temporal_anchors(raw, "t", budget_s=0, batch=500)

    fresh = format_temporal_anchor_index_text(
        anchors("I went to the dentist yesterday.", created_at=datetime(2026, 12, 3, 20, 30, tzinfo=LA),
                tz="America/Los_Angeles")
    )
    rows = raw.execute("SELECT cid, erased, temporal_anchors FROM evidence WHERE cid LIKE ?", (f"{seed}%",)).fetchall()
    assert len(rows) == 1200 and {r["temporal_anchors"] for r in rows} == {fresh}
    assert raw.execute("SELECT temporal_anchors FROM evidence WHERE cid = ?", (gone,)).fetchone()[0] == ""
    meta = dict(raw.execute("SELECT key, value FROM meta").fetchall())
    assert meta["temporal_anchor_version"] == str(TEMPORAL_ANCHOR_VERSION)
    assert "temporal_anchor_backfill" not in meta
    # One wildcard change per batch (3) plus the other client's insert, not two per row.
    assert raw.execute("SELECT count(*) FROM memory_source_changes").fetchone()[0] - changes <= 4
    raw.close()

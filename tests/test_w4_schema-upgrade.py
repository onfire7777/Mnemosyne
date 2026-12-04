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

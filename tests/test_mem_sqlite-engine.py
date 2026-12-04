"""Focused regressions for the sqlite-engine improvement batch."""

from __future__ import annotations

import sqlite3
import struct
import time
from pathlib import Path

import pytest

from mnemosyne.retrieval import HashingEmbeddingProvider
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Assertion, Evidence
from mnemosyne.sqlite_engine import SqliteEngine

TENANT = "tenant-mem-sqlite"
USER = "user-mem-sqlite"
FILT = {"tenant_id": TENANT, "branch": "main"}


def _evidence(text: str, **kwargs) -> Evidence:
    return Evidence(
        tenant_id=TENANT,
        user_id=USER,
        actor="user",
        source_type="chat",
        content=text,
        trust_tier=0,
        access_policy={"tenant": TENANT},
        **kwargs,
    )


def _seed(engine, count: int = 12) -> list[str]:
    return [
        engine.append_evidence(
            _evidence(f"Note {i}: the helios launch checklist item {i} covers topic{i % 4}.")
        )
        for i in range(count)
    ]


def _sig(hits) -> list[tuple]:
    return [(h.id, struct.pack("<d", h.score), h.channel) for h in hits]


def test_live_copy_probe_uses_index_and_old_stores_gain_it(tmp_path: Path) -> None:
    engine = SqliteEngine(tmp_path)
    conn = engine._connect(TENANT)
    plan = " ".join(
        row[3]
        for row in conn.execute(
            "EXPLAIN QUERY PLAN SELECT 1 FROM evidence WHERE tenant_id = 't' AND cid = 'x' "
            "AND erased = 0 LIMIT 1"
        )
    )
    assert "evidence_tenant_cid_live_idx" in plan, plan
    with conn:
        conn.execute("DROP INDEX evidence_tenant_cid_live_idx")
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_fast_stamp', '20261122:1')"
        )
    engine.close()
    reopened = SqliteEngine(tmp_path)
    try:
        assert reopened._connect(TENANT).execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'evidence_tenant_cid_live_idx'"
        ).fetchone()
    finally:
        reopened.close()


@pytest.mark.parametrize("async_mode", ["0", "1"])
def test_contended_read_neither_stalls_nor_loses_access_marks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, async_mode: str
) -> None:
    from mnemosyne.sqlite_schema import pack_embedding

    monkeypatch.setenv("MNEMOSYNE_ASYNC_ACCESS_TRACKING", async_mode)
    engine = SqliteEngine(tmp_path)
    try:
        _seed(engine)
        conn = engine._connect(TENANT)
        blob = pack_embedding([0.25, 0.5, 0.75], dtype="f32")
        with conn:
            conn.execute("UPDATE evidence SET embedding = ?", (blob,))
        db_file = conn.execute("PRAGMA database_list").fetchone()[2]
        holder = sqlite3.connect(db_file, isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        try:
            for _ in range(2):  # the second call proves no worker parks on the engine lock
                started = time.monotonic()
                result = engine.retrieve("helios launch checklist", TENANT)
                assert result.hits
                assert time.monotonic() - started < 1.0
        finally:
            holder.rollback()
            holder.close()
        engine.flush_access_tracking()
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        counts = [
            row[0]
            for row in conn.execute(
                "SELECT json_extract(metadata, '$.lifecycle.access_count') FROM evidence "
                "WHERE json_extract(metadata, '$.lifecycle.access_count') IS NOT NULL"
            )
        ]
        assert counts and set(counts) == {2}
        assert {row[0] for row in conn.execute("SELECT embedding FROM evidence")} == {blob}
    finally:
        engine.close()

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


class _RecordingFilter(dict):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.read: set[str] = set()

    def get(self, key, default=None):
        self.read.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.read.add(key)
        return super().__getitem__(key)

    def __contains__(self, key) -> bool:
        self.read.add(key)
        return super().__contains__(key)


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_ranking_only_filter_keys_share_the_candidate_memo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from mnemosyne.engine import _CANDIDATE_CONTEXT_IGNORED

    engine = LocalMemoryEngine() if kind == "local" else SqliteEngine(tmp_path)
    _seed(engine, 4)
    oracle = engine if kind == "local" else engine._scan_oracle(dict(FILT))
    scans = []
    real = LocalMemoryEngine._candidate_hits_uncached

    def counting(self, filt, **kwargs):
        scans.append(filt)
        return real(self, filt, **kwargs)

    monkeypatch.setattr(LocalMemoryEngine, "_candidate_hits_uncached", counting)
    base = oracle._candidate_templates(dict(FILT))
    for key in sorted(_CANDIDATE_CONTEXT_IGNORED):
        assert oracle._candidate_templates({**FILT, key: "variant"}) is base, key
    assert len(scans) == 1
    for key, value in [("role", "admin"), ("user_id", "u2"), ("max_sensitivity", 0),
                       ("include_quarantined", True), ("query_mode", "passages"),
                       ("include_synthesized", True), ("_exclude_operational_evidence", True)]:
        oracle._candidate_templates({**FILT, key: value})
    assert len(scans) == 8
    recorder = _RecordingFilter(FILT)
    real(oracle, recorder)
    assert not recorder.read & _CANDIDATE_CONTEXT_IGNORED


def _dense_engine(root: Path) -> SqliteEngine:
    from dataclasses import replace

    engine = SqliteEngine(root)
    engine.adapters = replace(
        engine.adapters, embedding=HashingEmbeddingProvider(dims=64), embed_missing_on_read=False
    )
    return engine


def test_filter_variants_share_one_packed_dense_buffer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mnemosyne import text as text_kernels

    if text_kernels.NATIVE is None:
        pytest.skip("packed dense cache is native-only")
    engine = _dense_engine(tmp_path)
    _seed(engine, 30)
    variants = [dict(FILT), {**FILT, "session_id": "s1"}, {**FILT, "session_id": "s2"},
                {**FILT, "agent_id": "x"}]
    got = [_sig(engine.vector_search("helios checklist topic2", 10, f)) for f in variants]
    oracle = engine._scan_oracle(dict(FILT))
    buffers = {id(v[3]) for v in oracle._packed_dense_cache.values() if v[0] == "packed"}
    assert len(oracle._packed_dense_cache) == len(variants) and len(buffers) == 1
    engine.close()
    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "0")
    fresh = _dense_engine(tmp_path)
    try:
        assert got == [_sig(fresh.vector_search("helios checklist topic2", 10, f)) for f in variants]
    finally:
        fresh.close()


def test_sqlite_passage_search_clones_only_the_returned_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mnemosyne.sqlite_engine as sqlite_module

    engine = SqliteEngine(tmp_path)
    try:
        _seed(engine, 40)
        filt = {**FILT, "query_mode": "passages"}
        first = engine.lexical_search("helios launch checklist", 5, filt)
        clones = []
        real_clone = sqlite_module._clone_candidate_hit
        monkeypatch.setattr(
            sqlite_module, "_clone_candidate_hit", lambda hit: clones.append(hit) or real_clone(hit)
        )
        again = engine.lexical_search("helios launch checklist", 5, filt)
        assert first and len(clones) <= 5
        again[0].metadata["poisoned"] = True
        assert "poisoned" not in engine.lexical_search("helios launch checklist", 5, filt)[0].metadata
        assert _sig(again) == _sig(first)
    finally:
        engine.close()


def test_entity_context_skips_rows_that_name_no_entity_before_reading_evidence() -> None:
    from mnemosyne.entity_context import build_entity_context

    engine = LocalMemoryEngine()
    cid = engine.append_evidence(_evidence("I like quiet mornings."))
    source = engine.get_evidence(TENANT, engine.append_evidence(_evidence("Sounds good.")))
    row = {
        "id": "a1", "user_id": USER, "branch": "main", "status": "active", "predicate": "likes",
        "subject": "user", "object": "quiet mornings", "source_evidence_cids": [cid],
        "access_policy": {"tenant": TENANT}, "sensitivity": 0,
        "calibration": {"epistemic_class": "direct_user", "entity_mentions": [],
                        "source_spans": [{"cid": cid, "start": 0, "end": 6, "quote": "I like"}]},
    }
    reads = []
    real = engine.get_evidence
    engine.get_evidence = lambda *a, **kw: reads.append(a) or real(*a, **kw)
    context = build_entity_context(
        engine, source, {"assertions": [row], "evidence": []}, eligible=lambda _ev: True
    )
    assert reads == [] and context["entities"] == {} and context["focus"] == []

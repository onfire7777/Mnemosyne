"""Regression tests for the derived-hygiene batch."""

import sqlite3

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience.runtime import LearningRuntime
from mnemosyne.models import Evidence
from mnemosyne.policy import OperatingPolicy
from mnemosyne.sqlite_engine import SqliteEngine


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_host_amendment_tool_rows_stay_out_of_default_recall(tmp_path, backend):
    policy = OperatingPolicy(top_k=3, rerank_width=8)
    engine = SqliteEngine(tmp_path / "db", policy=policy) if backend == "sqlite" else LocalMemoryEngine(policy=policy)
    query = "where is the project release checklist"
    answer = engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat",
        content="The project release checklist is in docs/release.md.", trust_tier=1,
        access_policy={"tenant": "t"}))
    traces = [engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="tool",
        source_type="learning_host_amendment", content=f'{{"query": "{query}", "at": "2026-01-0{i % 9 + 1}"}}',
        trust_tier=1, access_policy={"tenant": "t"})) for i in range(40)]
    result = engine.retrieve(query, tenant_id="t", filt={"user_id": "u"}, record_access=False)
    assert answer in {hit.id for hit in result.hits}
    assert not set(traces) & {hit.id for hit in result.hits}
    assert all(engine.get_evidence("t", cid) is not None for cid in traces)
    assert LearningRuntime(engine)._sources_live("t", traces, "u")
    explicit = engine.retrieve(query, tenant_id="t", filt={"user_id": "u", "include_operational": True},
                               record_access=False)
    assert set(traces) & {hit.id for hit in explicit.hits}
    engine.close()


def test_sqlite_reopen_purges_host_amendments_from_legacy_fts(tmp_path):
    engine = SqliteEngine(tmp_path / "db")
    keep = engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat",
        content="keep me indexed", access_policy={"tenant": "t"}))
    amend = engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="tool",
        source_type="learning_host_amendment", content='{"tool": "fetch", "at": "2026-01-01T10:00:00Z"}',
        access_policy={"tenant": "t"}))
    engine.close()
    db = tmp_path / "db" / "t.db"
    conn = sqlite3.connect(db)
    # Simulate a store indexed by the legacy trigger that only knew learning_tool_result.
    conn.execute("DROP TRIGGER evidence_fts_ai")
    conn.execute(
        "CREATE TRIGGER evidence_fts_ai AFTER INSERT ON evidence "
        "WHEN new.source_type != 'learning_tool_result' AND new.erased = 0 BEGIN "
        "INSERT INTO evidence_fts(rowid, cid, tenant_id, branch, content) "
        "VALUES (new.rowid, new.cid, new.tenant_id, new.branch, new.content); END"
    )
    conn.execute("INSERT INTO evidence_fts(rowid, cid, tenant_id, branch, content) "
                 "SELECT rowid, cid, tenant_id, branch, content FROM evidence WHERE cid = ?", (amend,))
    conn.commit()
    # Stamp it as fully migrated by the previous release, as a live store would be.
    version = conn.execute("PRAGMA schema_version").fetchone()[0]
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_fast_stamp', ?)", (f"20261122:{version}",))
    conn.commit()
    conn.close()
    engine = SqliteEngine(tmp_path / "db")
    assert engine.get_evidence("t", amend) is not None  # opens the tenant store, which migrates it
    engine.close()
    conn = sqlite3.connect(db)
    indexed = {row[0] for row in conn.execute("SELECT cid FROM evidence_fts")}
    trigger_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'evidence_fts_ai'").fetchone()[0]
    anchors = conn.execute("SELECT temporal_anchors FROM evidence WHERE cid = ?", (amend,)).fetchone()[0]
    conn.close()
    assert indexed == {keep}
    assert "learning_host_amendment" in trigger_sql
    assert not anchors

"""Wave-3 erasure regressions: derived layers must not keep erased text."""

from __future__ import annotations

import hashlib
import sqlite3

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.knowledge_pages import KnowledgePage
from mnemosyne.models import Evidence, dt_to_json, utc_now
from mnemosyne.observations import Observation, ProofQuote
from mnemosyne.sqlite_engine import SqliteEngine

TENANT = "tenant"
MARKER = "zebra-cardiology-7731"


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    if request.param == "local":
        return LocalMemoryEngine(store_path=tmp_path / "memory.json")
    return SqliteEngine(tmp_path / "sqlite")


def _evidence(engine, text):
    return engine.append_evidence(Evidence(TENANT, "alice", "user", "chat", text, trust_tier=1))


def test_forget_retracts_observations_and_retires_manual_pages(engine, tmp_path):
    secret = _evidence(engine, f"My diagnosis code is {MARKER}.")
    other = _evidence(engine, "I like hiking on weekends.")
    quote = f"diagnosis code is {MARKER}"
    engine.observation_upsert(Observation(
        tenant_id=TENANT, user_id="alice", subject="alice", topic="health", observation_id="obs-quoted",
        content=f"Alice has {MARKER}.", source_evidence_cids=[secret],
        proof_quotes=[ProofQuote(cid=secret, quote=quote, sha256=hashlib.sha256(quote.encode()).hexdigest())],
    ))
    engine.observation_upsert(Observation(
        tenant_id=TENANT, user_id="alice", subject="alice", topic="health2", observation_id="obs-plain",
        content=f"Alice mentioned {MARKER}.", source_evidence_cids=[secret, other],
    ))
    engine.observation_upsert(Observation(
        tenant_id=TENANT, user_id="alice", subject="alice", topic="hobby", observation_id="obs-other",
        content="Alice hikes.", source_evidence_cids=[other],
    ))
    page_id = engine.knowledge_page_create(KnowledgePage(
        tenant_id=TENANT, user_id="alice", path="people/alice", title=f"Alice {MARKER}",
        content_markdown=f"Alice has {MARKER}.", source_evidence_cids=[secret, other],
    ))

    report = engine.forget(TENANT, secret)

    assert report["erased"] is True
    assert sorted(report["propagated"]["retracted_observations"]) == ["obs-plain", "obs-quoted"]
    assert report["propagated"]["erased_knowledge_pages"] == [page_id]
    assert [o.observation_id for o in engine.observation_list(TENANT)] == ["obs-other"]
    for obs in engine.observation_list(TENANT, status="all"):
        if obs.observation_id != "obs-other":
            assert obs.status == "retracted" and obs.content == "[erased]" and not obs.proof_quotes
    assert MARKER not in repr(engine.observation_list(TENANT, status="all"))
    assert engine.knowledge_page_list(TENANT) == []
    pages = engine.knowledge_page_list(TENANT, status="all")
    assert [p.status for p in pages] == ["stale"]
    assert MARKER not in repr(pages)
    assert MARKER not in repr(engine.knowledge_page_get(TENANT, page_id=page_id))
    if isinstance(engine, SqliteEngine):
        for db in (tmp_path / "sqlite").rglob("*.db"):
            with sqlite3.connect(db) as conn:
                for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
                    for row in conn.execute(f'SELECT * FROM "{table}"'):
                        assert MARKER not in repr(row), table


def test_active_listings_hide_rows_whose_sources_were_lost(engine):
    gone = _evidence(engine, "Temporary note about the migration.")
    engine.observation_upsert(Observation(
        tenant_id=TENANT, user_id="alice", subject="ops", topic="migration", observation_id="obs-legacy",
        content="Migration note.", source_evidence_cids=[gone],
    ))
    engine.knowledge_page_create(KnowledgePage(
        tenant_id=TENANT, user_id="alice", path="ops/migration", title="Migration",
        content_markdown="Migration note.", source_evidence_cids=[gone],
    ))
    # Simulate a source lost without the cascade (e.g. rows written before it existed).
    now = utc_now()
    if isinstance(engine, LocalMemoryEngine):
        engine.evidence[engine._evidence_key(TENANT, "main", gone)].retired_at = now
    else:
        with engine._lock:
            conn = engine._connect(TENANT)
            conn.execute("UPDATE evidence SET retired_at = ? WHERE cid = ?", (dt_to_json(now), gone))
            conn.commit()
    assert engine.observation_list(TENANT) == []
    assert engine.knowledge_page_list(TENANT) == []

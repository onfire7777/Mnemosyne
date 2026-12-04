"""Postgres parity: NUL bytes, oversized text and assertion-hit status behave as on Local/SQLite.

The Postgres half runs only when MNEMOSYNE_POSTGRES_DSN is set (and psycopg is installed).
"""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.frameworks import AutoMemorySession
from mnemosyne.ingestion import IngestionPipeline, IngestRequest
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Evidence
from mnemosyne.queue import InProcessQueue
from mnemosyne.sqlite_engine import SqliteEngine
from mnemosyne.storage import LocalObjectStore


@pytest.fixture(params=["local", "sqlite", "postgres"])
def engine(request, tmp_path):
    if request.param == "local":
        value = LocalMemoryEngine()
    elif request.param == "sqlite":
        value = SqliteEngine(tmp_path / "db")
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("live PostgreSQL DSN not configured")
        pytest.importorskip("psycopg")
        from mnemosyne.postgres_engine import PostgresEngine

        value = PostgresEngine(dsn)
    yield value
    if hasattr(value, "close_connections"):
        value.close_connections()
    else:
        value.close()


def _tools(engine, tmp_path):
    pipeline = IngestionPipeline(engine, LocalObjectStore(tmp_path / "objects"), queue=InProcessQueue())
    return MemoryTools(engine=engine, ingestion=pipeline), pipeline


def test_nul_bytes_are_stored_as_replacement_char_with_predicted_cids(engine, tmp_path):
    tenant = f"nul-{uuid4().hex[:10]}"
    tools, pipeline = _tools(engine, tmp_path)

    captured = tools.capture(tenant, "owner", "tool", "tool_output", "build ok\x00\x00 done",
                             metadata={"tool": "cat\x00x"})
    assert captured["created"]
    row = engine.get_evidence(tenant, captured["cid"])
    assert row.content == "build ok�� done" and row.metadata["tool"] == "cat�x"

    ingested = pipeline.ingest(IngestRequest(tenant_id=tenant, user_id="owner", actor="user",
                                             source_type="chat", content="ingest a\x00b"))
    assert ingested.stored and ingested.created

    session = AutoMemorySession(engine, tenant_id=tenant, user_id="owner", auto_consolidate=False)
    turn = session.post_turn_capture("Please read config.bin", "header is 'CFG\x00\x01' and the port is 8443")
    asst = engine.get_evidence(tenant, turn["assistant_cid"])
    assert asst is not None and asst.content == "header is 'CFG�\x01' and the port is 8443"

    receipt = tools.document_create(tenant_id=tenant, user_id="owner", document_id="doc-nul",
                                    content="doc a\x00b", operation_id="op-nul")
    assert receipt["created"] == 1
    view = tools.document_get(tenant_id=tenant, user_id="owner", document_id="doc-nul")
    assert view["content"] == "doc a�b"


def test_legacy_nul_tombstone_still_blocks_replay(engine):
    tenant = f"nul-erase-{uuid4().hex[:10]}"
    if not isinstance(engine, (LocalMemoryEngine, SqliteEngine)):
        pytest.skip("only Local and SQLite could ever store raw NUL bytes")
    # A preset cid skips normalisation, so this stores raw NUL bytes as an old release did.
    legacy = Evidence(tenant_id=tenant, user_id="owner", actor="user", source_type="chat",
                      content="secret a\x00b", access_policy={"tenant": tenant}, cid="legacy")
    legacy_cid = engine.append_evidence(legacy)
    engine.forget(tenant, legacy_cid)
    replay = Evidence(tenant_id=tenant, user_id="owner", actor="user", source_type="chat",
                      content="secret a\x00b", access_policy={"tenant": tenant})
    assert replay.content == "secret a�b"
    assert engine.append_evidence(replay) == legacy_cid
    assert engine.get_evidence(tenant, legacy_cid) is None


def test_oversized_distinct_token_text_is_storable(engine):
    if isinstance(engine, (LocalMemoryEngine, SqliteEngine)):
        pytest.skip("the 1 MB tsvector limit exists only on Postgres")
    tenant = f"big-{uuid4().hex[:10]}"
    text = " ".join(f"tok{i:07d}" for i in range(120_000))  # ~1.3 MB of distinct tokens
    cid = engine.append_evidence(Evidence(tenant_id=tenant, user_id="owner", actor="user",
                                          source_type="chat", content=text, access_policy={"tenant": tenant}))
    assert engine.get_evidence(tenant, cid) is not None


def test_assertion_hits_carry_status_on_every_engine(engine):
    from mnemosyne.models import Assertion

    tenant = f"status-{uuid4().hex[:10]}"
    cid = engine.append_evidence(Evidence(tenant_id=tenant, user_id="owner", actor="user", source_type="chat",
                                          content="The garnet lantern is in the attic; the garnet kettle is too.",
                                          access_policy={"tenant": tenant}))
    for subject, status in (("garnet lantern", "active"), ("garnet kettle", "contested")):
        engine.upsert_assertion(Assertion(tenant_id=tenant, user_id="owner", subject=subject,
                                          predicate="located_in", object="attic", status=status, confidence=0.9,
                                          source_evidence_cids=[cid], access_policy={"tenant": tenant}))
    filt = {"tenant_id": tenant, "branch": "main", "max_trust_tier": 3, "max_sensitivity": 2}
    for search in (engine.lexical_search, engine.vector_search):
        hits = [hit for hit in search("garnet lantern kettle attic", 10, filt) if hit.kind == "assertion"]
        statuses = {hit.text.split(" located_in")[0]: hit.metadata.get("status") for hit in hits}
        assert statuses == {"garnet lantern": "active", "garnet kettle": "contested"}
        for hit in hits:
            signals = engine._standing_signals_for_hit(hit, hit.metadata.get("reality_class", "unknown"))
            assert signals["contradiction_pressure"] == (1.0 if hit.metadata["status"] == "contested" else 0.0)


def test_learning_observe_turn_matches_nul_sources_and_episode_text(engine, tmp_path):
    from mnemosyne.experience.integration import build_learning_runtime

    tenant = f"nul-learn-{uuid4().hex[:10]}"
    runtime = build_learning_runtime(engine)
    source = engine.append_evidence(Evidence(tenant_id=tenant, user_id="owner", actor="user", source_type="chat",
                                             session_id="s1", content="read cfg\x00bin",
                                             access_policy={"tenant": tenant}))
    observed = runtime.observe_turn(tenant, "owner", "s1", "read cfg\x00bin", "header CFG\x00 ok",
                                    source_cids=[source])
    episode = runtime.episode(tenant, observed["episode_id"])
    assert episode["user_text"] == "read cfg�bin"
    assert source in episode["source_cids"]

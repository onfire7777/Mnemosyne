"""Wave-4 erasure residue: what a forget used to leave behind outside the evidence text."""

from __future__ import annotations

import json
import sqlite3
from contextlib import nullcontext
from pathlib import Path

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.ingestion import IngestionPipeline
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.residue import residue_cleanup
from mnemosyne.sqlite_engine import SqliteEngine
from mnemosyne.storage import EncryptedLocalObjectStore, LocalObjectStore
from tests.records import seed_evidence

CANARY = "ZEPHYRQUOKKA7731"
BIG = f"{CANARY} " + "filler words for an externalized payload. " * 500


def _engine(kind: str, tmp_path: Path):
    if kind == "sqlite":
        return SqliteEngine(tmp_path / "db")
    return LocalMemoryEngine(store_path=tmp_path / "m.json")


def _tools(kind: str, tmp_path: Path, encrypted: bool = True) -> MemoryTools:
    engine = _engine(kind, tmp_path)
    store = EncryptedLocalObjectStore(tmp_path / "obj") if encrypted else LocalObjectStore(tmp_path / "obj")
    return MemoryTools(engine, ingestion=IngestionPipeline(engine, object_store=store))


def _ingest(tools: MemoryTools, tenant: str = "t", source_type: str = "chat") -> tuple[str, str]:
    result = tools.ingest(tenant, "u", "user", source_type, content=BIG, trust_tier=0)
    cid = result.get("cid") or result["evidence"]["cid"]
    pointer = tools.engine.get_evidence(tenant, cid, "main").content_pointer
    assert pointer
    return cid, pointer


@pytest.mark.parametrize("kind", ["sqlite", "local"])
@pytest.mark.parametrize("encrypted", [True, False])
def test_default_forget_shreds_externalized_payload_and_keeps_replay_guard(kind, encrypted, tmp_path) -> None:
    tools = _tools(kind, tmp_path, encrypted)
    store = tools.ingestion.object_store
    cid, pointer = _ingest(tools)

    result = tools.forget("t", cid)

    assert result["erased"] is True
    assert result["object_shred"]["shredded"] is True
    assert not store.exists(pointer)
    with pytest.raises(KeyError if encrypted else FileNotFoundError, match="shredded" if encrypted else None):
        store.read_bytes(pointer)
    assert tools.engine.evidence_is_erased("t", cid)
    # Re-ingesting the forgotten payload still maps back to the tombstone.
    again = tools.ingest("t", "u", "user", "chat", content=BIG, trust_tier=0)
    assert tools.engine.get_evidence("t", again.get("cid") or again["evidence"]["cid"], "main") is None


@pytest.mark.parametrize("kind", ["sqlite", "local"])
def test_forget_keeps_object_another_live_row_still_references(kind, tmp_path) -> None:
    tools = _tools(kind, tmp_path)
    store = tools.ingestion.object_store
    first, pointer = _ingest(tools, source_type="chat")
    second, other_pointer = _ingest(tools, source_type="mcp-upload")
    assert first != second and pointer == other_pointer

    result = tools.forget("t", first)

    assert result["object_shred"] == {"shredded": False, "reason": "shared_live_reference"}
    assert CANARY.encode() in store.read_bytes(pointer)


def test_forget_in_one_tenant_keeps_the_other_tenants_identical_object(tmp_path) -> None:
    tools = _tools("sqlite", tmp_path)
    store = tools.ingestion.object_store
    _ingest(tools, tenant="a")
    cid_b, pointer = _ingest(tools, tenant="b")  # b wrote last, so the envelope is b's

    tools.forget("b", cid_b)

    assert CANARY.encode() in store.read_bytes(pointer)


@pytest.mark.parametrize("kind", ["sqlite", "local"])
def test_residue_shreds_objects_only_tombstones_reference(kind, tmp_path) -> None:
    tools = _tools(kind, tmp_path)
    store = tools.ingestion.object_store
    cid, pointer = _ingest(tools)
    # An older forget: tombstone only, object left behind.
    tools.engine.forget("t", cid, "main", requested_by="user")
    assert store.exists(pointer)

    dry = residue_cleanup(tools.engine, object_store=store)
    assert dry["counts"]["erased_objects"] == 1
    assert store.exists(pointer)
    applied = residue_cleanup(tools.engine, object_store=store, apply=True)
    assert applied["after"]["erased_objects"] == 0
    assert not store.exists(pointer)


def _raw_metadata(engine, tenant: str, cid: str) -> dict:
    if isinstance(engine, SqliteEngine):
        for path in Path(engine.root_dir).glob("*.db"):
            conn = sqlite3.connect(path)
            try:
                row = conn.execute("SELECT metadata FROM evidence WHERE cid = ?", (cid,)).fetchone()
            except sqlite3.OperationalError:
                continue
            finally:
                conn.close()
            if row:
                return json.loads(row[0] or "{}")
        raise AssertionError("row missing")
    return next(ev.metadata for ev in engine.evidence.values() if ev.cid == cid)


@pytest.mark.parametrize("kind", ["sqlite", "local"])
def test_tombstone_drops_free_text_metadata(kind, tmp_path) -> None:
    tools = _tools(kind, tmp_path)
    image = tools.ingest(
        "t", "u", "user", "photo", data=b"\x89PNG fake image bytes", modality="image", media_type="image/png",
        metadata={"ocr_text": f"door pin {CANARY}", "caption": f"note {CANARY}"}, trust_tier=0,
    )
    tool = tools.ingest(
        "t", "u", "user", "learning_tool_result", content="ran a command",
        metadata={"tool_observation": {"command": f"echo {CANARY}"}, "embedding_partition": "public"}, trust_tier=0,
    )
    image_cid = image.get("cid") or image["evidence"]["cid"]
    tool_cid = tool.get("cid") or tool["evidence"]["cid"]
    assert CANARY in str(_raw_metadata(tools.engine, "t", image_cid))

    for cid in (image_cid, tool_cid):
        assert tools.forget("t", cid)["erased"] is True
        assert CANARY not in str(_raw_metadata(tools.engine, "t", cid))
    assert _raw_metadata(tools.engine, "t", tool_cid).get("embedding_partition") == "public"
    assert residue_cleanup(tools.engine)["counts"]["erased_rows"] == 0


def test_residue_rescrubs_tombstone_metadata_an_older_forget_left(tmp_path) -> None:
    tools = _tools("local", tmp_path)
    result = tools.ingest("t", "u", "user", "chat", content="short note", trust_tier=0)
    cid = result.get("cid") or result["evidence"]["cid"]
    tools.forget("t", cid)
    ev = next(ev for ev in tools.engine.evidence.values() if ev.cid == cid)
    ev.metadata = {"derived_text": CANARY}  # what an older tombstone kept

    assert residue_cleanup(tools.engine)["counts"]["erased_rows"] == 1
    assert residue_cleanup(tools.engine, apply=True)["after"]["erased_rows"] == 0
    assert CANARY not in str(_raw_metadata(tools.engine, "t", cid))


@pytest.mark.parametrize("kind", ["sqlite", "local"])
def test_forget_purges_embedding_cache_after_commit_only(kind, tmp_path) -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    tools = _tools(kind, tmp_path)
    engine = tools.engine
    cids = [
        (r.get("cid") or r["evidence"]["cid"])
        for r in (tools.ingest("t", "u", "user", "chat", content=f"note {n}", trust_tier=0) for n in (1, 2))
    ]
    calls: list[int] = []
    engine.adapters = replace(engine.adapters, embedding=SimpleNamespace(purge_cache=lambda: calls.append(1)))

    with pytest.raises(ValueError, match="rollback"):
        with engine.source_transaction("t"):
            engine.forget("t", cids[0])
            raise ValueError("rollback")
    assert calls == []
    with engine.source_transaction("t"):
        engine.forget("t", cids[1])
        assert calls == []
    assert calls == [1]


def test_sqlite_forget_empties_the_durable_http_embedding_cache(tmp_path, monkeypatch) -> None:
    from dataclasses import replace

    from mnemosyne import retrieval
    from mnemosyne.retrieval import HttpEmbeddingProvider

    monkeypatch.setattr(retrieval, "_post_json", lambda url, payload, api_key, timeout: {"embedding": [1.0, 0.0, 0.0, 0.0]})
    provider = HttpEmbeddingProvider(
        url="http://embedder.test/embed", dims=4, cache_path=str(tmp_path / "c.sqlite3"), cache_scope="w4-erasure-purge"
    )
    tools = _tools("sqlite", tmp_path)
    result = tools.ingest("t", "u", "user", "chat", content=f"door pin {CANARY}", trust_tier=0)
    tools.engine.adapters = replace(tools.engine.adapters, embedding=provider)
    provider.embed(f"door pin {CANARY}")
    assert provider.cache_report()["durable_entries"] == 1

    tools.forget("t", result.get("cid") or result["evidence"]["cid"])

    assert provider.cache_report()["durable_entries"] == 0
    with retrieval._HTTP_EMBEDDING_CACHE_LOCK:
        assert not [key for key in retrieval._HTTP_EMBEDDING_CACHE if key[0] == "w4-erasure-purge"]


@pytest.mark.parametrize("kind", ["sqlite", "local"])
def test_forget_and_residue_remove_passage_bm25_sidecars(kind, tmp_path) -> None:
    from mnemosyne.passages import passage_sidecar_files

    tools = _tools(kind, tmp_path)
    result = tools.ingest("t", "u", "user", "chat", content=f"door pin {CANARY}", trust_tier=0)
    base = Path(tools.engine.root_dir) if kind == "sqlite" else tmp_path
    # What a passages search (or a crashed write) leaves next to the store.
    sidecars = [base / ".passage_bm25_0123456789abcdef.mnpb", base / ".passage_bm25_0123456789abcdef.mnpb.1.2.tmp"]
    for path in sidecars:
        path.write_bytes(CANARY.encode())
    assert passage_sidecar_files(tools.engine) == sorted(sidecars)

    tools.forget("t", result.get("cid") or result["evidence"]["cid"])

    assert not any(path.exists() for path in sidecars)
    sidecars[0].write_bytes(CANARY.encode())  # an older forget left one behind
    assert residue_cleanup(tools.engine)["counts"]["passage_sidecars"] == 1
    assert residue_cleanup(tools.engine, apply=True)["after"]["passage_sidecars"] == 0
    assert not sidecars[0].exists()


def test_codex_host_state_drops_observed_prompt_text(tmp_path) -> None:
    from tests.test_codex_lifecycle import LocalHost

    host = LocalHost(tmp_path)
    prompt = f"Also note the door pin is {CANARY} too."
    host.event("UserPromptSubmit", turn_id="t1", prompt=prompt)
    host.event("Stop", last_assistant_message="noted")
    states = list((tmp_path / "state").glob("session-*.json"))
    state = json.loads(states[0].read_text())
    assert "t1" in state["observed_turns"]
    assert not any(CANARY in path.read_text() for path in states)

    # The same turn resubmitted is recognised by digest: no second prepare.
    receipts = host.runtime.writer.read("t")["receipts"]
    assert host.event("UserPromptSubmit", turn_id="t1", prompt=prompt) == {}
    assert host.runtime.writer.read("t")["receipts"] == receipts
    assert json.loads(states[0].read_text())["receipt_id"] == state["receipt_id"]

    # A late tool event for the observed turn still reaches native reconciliation.
    host.event("PostToolUse", turn_id="t1", tool_name="Bash", tool_input={"command": "ls"},
               tool_response="ok", tool_use_id="late-1")
    after = json.loads(states[0].read_text())
    assert "t1" in after["late_tool_events"]

    # Without a turn id the same text after observation is a new turn.
    host.event("UserPromptSubmit", prompt=prompt)
    assert json.loads(states[0].read_text())["turn_id"] != "t1"


def _pg_engine():
    import os

    pytest.importorskip("psycopg")
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
    from mnemosyne.postgres_engine import PostgresEngine

    return PostgresEngine(dsn)


def test_postgres_forget_scrubs_metadata_and_page_vectors_and_retract_drops_vector() -> None:
    from uuid import uuid4

    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.models import Evidence
    from mnemosyne.observations import Observation
    from mnemosyne.postgres_engine import _cid_to_bytes, _stable_uuid

    engine = _pg_engine()
    tenant = f"w4-erasure-{uuid4().hex[:8]}"
    erased = engine.append_evidence(Evidence(
        tenant_id=tenant, user_id="u", actor="user", source_type="chat", content=f"wifi {CANARY}",
        metadata={"caption": CANARY, "embedding_partition": "public"},
    ))
    kept = engine.append_evidence(Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat",
                                           content="The cabin is at the lake."))
    page_id = engine.knowledge_page_create(KnowledgePage(
        tenant_id=tenant, page_id=f"kp-{uuid4().hex[:8]}", path="topics/cabin", title="Cabin",
        content_markdown=f"wifi {CANARY}", source_evidence_cids=[erased, kept],
        maintenance={"schema": "mnemosyne.automatic-knowledge/v1", "topic_key": "cabin"},
    ))
    assert engine.set_knowledge_page_embedding(tenant, page_id, [0.1, 0.2, 0.3])
    obs_id = engine.observation_upsert(Observation(
        tenant_id=tenant, user_id="u", subject="Cabin", topic="Cabin", content="The cabin is at the lake.",
        observation_id=f"obs-{uuid4().hex[:8]}", source_evidence_cids=[kept], independent_source_count=1,
    ))
    assert engine.set_observation_embedding(tenant, obs_id, [0.1, 0.2, 0.3])

    assert engine.forget(tenant, erased)["erased"] is True
    assert engine.observation_retract(tenant, obs_id)

    db_tenant = _stable_uuid("tenant", tenant)
    with engine.connect() as conn, conn.cursor() as cur:
        engine._set_tenant(cur, db_tenant)
        cur.execute("SELECT metadata FROM evidence WHERE tenant_id = %s AND cid = %s",
                    (db_tenant, _cid_to_bytes(erased)))
        metadata = cur.fetchone()[0]
        cur.execute("SELECT embedding FROM knowledge_pages WHERE tenant_id = %s AND page_id = %s", (db_tenant, page_id))
        page_embedding = cur.fetchone()[0]
        cur.execute("SELECT embedding FROM observations WHERE tenant_id = %s AND observation_id = %s",
                    (db_tenant, obs_id))
        observation_embedding = cur.fetchone()[0]
    assert CANARY not in str(metadata) and metadata.get("embedding_partition") == "public"
    assert page_embedding is None
    assert observation_embedding is None
    assert engine.has_live_pointer_reference("local-object://sha256/" + "0" * 64) is False

    # The replay guard rebuilds a user-scoped cid from the tombstone's _external_user_id:
    # replaying forgotten sensitive text at a lower sensitivity must stay blocked.
    sensitive = Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat",
                         content=f"pin {CANARY}", sensitivity=2)
    scoped = engine.append_evidence(sensitive)
    assert engine.forget(tenant, scoped)["erased"] is True
    sensitive.sensitivity = 0
    assert engine.append_evidence(sensitive) == scoped

@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_forget_discards_cached_results_before_next_read(kind, tmp_path, monkeypatch):
    from mnemosyne import pipeline

    monkeypatch.setenv("MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE", "4")
    monkeypatch.setattr(pipeline, "_RESULT_CACHE", pipeline.OrderedDict())
    with _engine(kind, tmp_path) as engine:
        cid = seed_evidence(engine, "t", "u", CANARY, trust_tier=0)
        result = engine.retrieve(CANARY, "t", record_access=False)
        assert [hit.id for hit in result.hits] == [cid]
        key = next(key for key, value in pipeline._RESULT_CACHE.items()
                   if any(hit.id == cid for hit in value.hits))
        assert engine.forget("t", cid)["erased"]
        assert key not in pipeline._RESULT_CACHE
        assert all(CANARY not in hit.text for value in pipeline._RESULT_CACHE.values() for hit in value.hits)


@pytest.mark.parametrize("kind", ["local", "sqlite"])
@pytest.mark.parametrize("during_scan", [False, True], ids=["warm", "cold-race"])
def test_forget_revokes_scan_rows_even_if_a_cold_scan_finishes_late(kind, during_scan, tmp_path, monkeypatch):
    with _engine(kind, tmp_path) as writer, (
        _engine(kind, tmp_path) if kind == "sqlite" else nullcontext(writer)
    ) as reader:
        cid = seed_evidence(writer, "t", "u", CANARY, trust_tier=0, embedding=[1, 0],
                            metadata={"embedding_space": "test"})
        keep = seed_evidence(writer, "t", "u", "orchard", trust_tier=0)
        filt = {"tenant_id": "t", "user_id": "u"}
        if kind == "sqlite":
            assert writer.set_evidence_segment_vectors("t", cid, [(0, 4, [1, 0])], space="test")
            assert reader._segment_vector_map("t", "main")
            reader._graph_oracle("t", "main", filt)
            assert reader._graph_oracle_memo
        if during_scan:
            name = "_hydrate_scan_oracle" if kind == "sqlite" else "_candidate_hits_uncached"
            scan = getattr(reader, name)

            def finish_late(*args, **kwargs):
                rows = scan(*args, **kwargs)
                monkeypatch.setattr(reader, name, scan)
                assert writer.forget("t", cid)["erased"]
                return rows

            monkeypatch.setattr(reader, name, finish_late)
        hits = reader.lexical_search(CANARY, 1, filt)
        if not during_scan:
            assert [hit.id for hit in hits] == [cid]
            assert reader._scan_oracle_memo if kind == "sqlite" else reader._candidate_memo
            assert writer.forget("t", cid)["erased"]
        if kind == "sqlite":
            assert not (reader._scan_oracle_memo or reader._graph_oracle_memo or reader._segment_vector_memo)
        else:
            assert not reader._candidate_memo
        assert reader.lexical_search(CANARY, 1, filt) == []
        assert [hit.id for hit in reader.lexical_search("orchard", 1, filt)] == [keep]

def test_forget_clears_shared_text_memos_and_blocks_late_result_publication(monkeypatch):
    from mnemosyne import pipeline, text

    monkeypatch.setenv("MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE", "4")
    monkeypatch.setattr(pipeline, "_RESULT_CACHE", pipeline.OrderedDict())
    with LocalMemoryEngine() as engine:
        cid = seed_evidence(engine, "t", "u", CANARY, trust_tier=0)
        put = pipeline._result_cache_put

        def late_put(*args):
            assert engine.forget("t", cid)["erased"]
            return put(*args)

        monkeypatch.setattr(pipeline, "_result_cache_put", late_put)
        # The global fallback scorers retain complete source text as their keys.
        for fn in (text._document_term_stats, text._bm25_doc_stats):
            fn(CANARY)
        text._hashing_embedding_cached(CANARY, 64)
        result = engine.retrieve(CANARY, "t", record_access=False)
        assert not result.explain["retrieval_result_cache"]["stored"]
        assert not pipeline._RESULT_CACHE
        for fn in (text._document_term_stats, text._bm25_doc_stats, text._hashing_embedding_cached):
            assert fn.cache_info().currsize == 0

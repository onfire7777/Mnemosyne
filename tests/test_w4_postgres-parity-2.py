"""Postgres parity: NUL bytes, oversized text and assertion-hit status behave as on Local/SQLite.

The Postgres half runs only when MNEMOSYNE_POSTGRES_DSN is set (and psycopg is installed).
"""

from __future__ import annotations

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


def test_nested_nul_in_metadata_does_not_rewrite_the_callers_input():
    events = [{"tool": "read"}, {"o\x00ut": [0, None, "a\x00b"]}]
    row = Evidence("t", "owner", "tool", "tool_output", "build ok", metadata={"events": events})
    assert row.metadata == {"events": [{"tool": "read"}, {"o�ut": [0, None, "a�b"]}]}
    assert events[1] == {"o\x00ut": [0, None, "a\x00b"]}
    events[0]["tool"] = "write"
    assert row.metadata["events"][0]["tool"] == "read"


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


def test_sdk_reopens_only_its_own_live_working_context(engine):
    tenant = f"sdk-{uuid4().hex[:10]}"

    def session(user="owner", **scope):
        return AutoMemorySession(engine, tenant, user, session_id="shared", auto_consolidate=False, **scope)

    session().post_turn_capture("I need to restore Atlas. Always test storage.", "Scheduled for Friday.")
    session("other").post_turn_capture("I need to inspect Orion.", "Monday.")
    session(agent_id="other").post_turn_capture("I need to inspect Prism.", "Tuesday.")
    session(task_id="other").post_turn_capture("I need to inspect Helix.", "Wednesday.")
    context = session().pre_turn_retrieve("")
    assert context["active_goals"] == ["I need to restore Atlas"]
    assert context["active_constraints"] == ["Always test storage"]
    text = context["context_text"]
    assert "Scheduled for Friday." in text
    assert text.index("I need to restore Atlas.") < text.index("Scheduled for Friday.")
    assert all(word not in text for word in ("Orion", "Prism", "Helix", "Monday", "Tuesday", "Wednesday"))


def test_sdk_forget_also_retracts_open_session_directives(engine):
    tenant = f"sdk-{uuid4().hex[:10]}"
    session = AutoMemorySession(engine, tenant, "owner", auto_consolidate=False)
    turn = session.post_turn_capture("I need to restore Atlas. Always test storage.", "Understood.")
    assert session.pre_turn_retrieve("")["active_goals"] == ["I need to restore Atlas"]
    engine.forget(tenant, turn["user_cid"])
    context = session.pre_turn_retrieve("")
    assert not context["active_goals"]
    assert not context["active_constraints"]
    assert "restore Atlas" not in context["context_text"]
    assert not session.consolidate()["observations_created"]


def test_forget_blanks_stored_observations_and_pages_before_any_read(engine):
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.observations import Observation, ProofQuote

    tenant = f"forget-{uuid4().hex[:10]}"
    text = "Atlas has a green vault."
    cid = engine.append_evidence(Evidence(tenant_id=tenant, user_id="owner", actor="user",
                                          source_type="chat", content=text))
    obs = Observation(tenant_id=tenant, user_id="owner", subject="Atlas", topic="vault",
                      content=text, proof_quotes=[ProofQuote(cid=cid, quote=text)])
    engine.observation_upsert(obs)
    for path, sources in (("direct", {"source_evidence_cids": [cid]}),
                          ("indirect", {"source_observation_ids": [obs.observation_id]}),
                          ("unrelated", {})):
        engine.knowledge_page_create(KnowledgePage(tenant_id=tenant, user_id="owner", path=path,
            title=path, content_markdown="Other" if path == "unrelated" else text, **sources))
    engine.forget(tenant, cid)
    # Inspect the underlying rows. A read-time status filter can conceal residual plaintext.
    erased = engine.observation_get(tenant, obs.observation_id, validate_custody=False)
    assert erased.status == "retracted"
    assert erased.content == "[erased]" and not erased.proof_quotes
    for path in ("direct", "indirect"):
        page = engine.knowledge_page_get(tenant, path=path, user_id="owner", validate_custody=False)
        assert page.status == "stale" and page.title == "Unavailable page"
        assert page.content_markdown == "" and not page.source_observation_ids and not page.source_evidence_cids
    remaining, = engine.knowledge_page_list(tenant, user_id="owner")
    assert remaining.path == "unrelated" and remaining.content_markdown == "Other"


@pytest.mark.parametrize("keep_support", [False, True])
def test_knowledge_page_citing_assertion_loses_text_when_a_source_is_forgotten(engine, keep_support):
    from mnemosyne.knowledge_pages import KnowledgePage, render_knowledge_page_markdown
    from mnemosyne.models import Assertion

    tenant = f"page-{uuid4().hex[:10]}"
    cids = [engine.append_evidence(Evidence(tenant_id=tenant, user_id="owner", actor="user",
        source_type="chat", content=text)) for text in ("Atlas is in Athens.", "I visited Atlas in Athens.")]
    assertion_id = engine.upsert_assertion(Assertion(tenant_id=tenant, user_id="owner", subject="Atlas",
        predicate="located_in", object="Athens", status="active", source_evidence_cids=cids if keep_support else cids[:1]))
    page_id = engine.knowledge_page_create(KnowledgePage(tenant_id=tenant, user_id="owner", path="atlas",
        title="Atlas", content_markdown="Atlas is in Athens.", source_assertion_ids=[assertion_id]))
    page, = engine.knowledge_page_list(tenant, user_id="owner")
    page.content_markdown = "The Athens office is Atlas."
    engine.knowledge_page_update(page, expected_version=page.version)
    live = engine.knowledge_page_get(tenant, page_id=page_id, user_id="owner")
    assert live.status == "active" and live.content_markdown == page.content_markdown
    ledger = render_knowledge_page_markdown(live)
    assert assertion_id in ledger and "No sources cited" not in ledger
    engine.forget(tenant, cids[0])
    stale = engine.knowledge_page_get(tenant, page_id=page_id, user_id="owner", validate_custody=False)
    assert stale.status == "stale" and stale.content_markdown == "" and not stale.source_assertion_ids
    assert not engine.knowledge_page_list(tenant, user_id="owner")


def test_sdk_and_mcp_recheck_access_to_proof_only_sources(engine):
    from mnemosyne.knowledge_pages import CustodyNotFoundError, KnowledgePage
    from mnemosyne.observations import Observation, ProofQuote

    tenant = f"read-{uuid4().hex[:10]}"
    tools = MemoryTools(engine)
    # The denied row sorts first by both path and recency.
    for name, authorized in (("Orion", "owner"), ("Atlas", "other")):
        cid = engine.append_evidence(Evidence(tenant_id=tenant, user_id="owner", actor="user",
            source_type="chat", content=name, access_policy={"allow_principals": [authorized]}))
        obs = Observation(tenant_id=tenant, user_id="owner", subject=name, topic="archive", content=name,
                          proof_quotes=[ProofQuote(cid=cid, quote=name)])
        engine.observation_upsert(obs)
        page_id = engine.knowledge_page_create(KnowledgePage(tenant_id=tenant, user_id="owner", path=name.lower(),
            title=name, content_markdown=f"Warehouse {name}", source_observation_ids=[obs.observation_id]))
        if authorized == "other":
            assert tools.observation_get(tenant, "owner", obs.observation_id) is None
            assert tools.knowledge_page_get(tenant, "owner", page_id) is None
            assert tools.knowledge_page_refresh(tenant, "owner", page_id) is None
            with pytest.raises(CustodyNotFoundError):
                tools.knowledge_page_render_markdown(tenant, "owner", page_id)
    assert [row["subject"] for row in tools.observation_list(tenant, "owner", limit=1)] == ["Orion"]
    assert [row["title"] for row in tools.knowledge_page_list(tenant, "owner", limit=1)] == ["Orion"]
    assert "Warehouse Orion" in tools.knowledge_page_render_markdown(tenant, "owner", path="orion")["markdown"]
    text = AutoMemorySession(engine, tenant, "owner").pre_turn_retrieve("")["context_text"]
    assert "Warehouse Orion" in text and "(Orion / archive)" in text
    assert "Atlas" not in text


@pytest.mark.parametrize("route", ["lexical", "vector", "retrieve"])
def test_synthesized_search_checks_indirect_citations_before_scoring(engine, route):
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.models import Assertion
    from mnemosyne.observations import Observation, ProofQuote

    tenant = f"cited-{uuid4().hex[:10]}"
    expected = {}
    for name, reader in (("Atlas", "other"), ("Orion", "owner")):
        text = f"Warehouse {name} is in Athens."
        cid = engine.append_evidence(Evidence(tenant_id=tenant, user_id="owner", actor="user",
            source_type="chat", content=text, access_policy={"allow_principals": [reader]}))
        obs = Observation(tenant_id=tenant, user_id="owner", subject=name, topic="warehouse", content=text,
                          proof_quotes=[ProofQuote(cid=cid, quote=text)])
        engine.observation_upsert(obs)
        aid = engine.upsert_assertion(Assertion(tenant_id=tenant, user_id="owner", subject=name,
            predicate="located_in", object="Athens", status="active", source_evidence_cids=[cid]))
        pages = [engine.knowledge_page_create(KnowledgePage(
            tenant_id=tenant, user_id="owner", path=f"{name}-{i}", title=name,
            content_markdown=text, **references)) for i, references in enumerate((
                {"source_observation_ids": [obs.observation_id]}, {"source_assertion_ids": [aid]}))]
        expected[reader] = (cid, {obs.observation_id, *pages})

    filt = {"tenant_id": tenant, "user_id": "owner", "include_synthesized": True}
    query = "Warehouse Athens"
    hits = (engine.retrieve(query, tenant_id=tenant, filt=filt).hits if route == "retrieve"
            else getattr(engine, f"{route}_search")(query, 20, filt))
    assert all("Atlas" not in hit.text for hit in hits)
    cid, allowed = expected["owner"]
    assert allowed <= {hit.id for hit in hits if cid in hit.provenance}


def test_chronological_search_dates_mixed_results_by_evidence(engine, monkeypatch):
    from datetime import UTC, datetime

    from mnemosyne.models import Assertion

    tenant = f"chronology-{uuid4().hex[:10]}"
    cids = []
    for month, place in enumerate(("attic", "kitchen"), 1):
        cid = engine.append_evidence(Evidence(
            tenant_id=tenant, user_id="owner", actor="user", source_type="chat",
            content=f"The garnet lantern was in the {place}.",
            created_at=datetime(2025, month, 10, tzinfo=UTC), access_policy={"tenant": tenant},
        ))
        cids.append(cid)
    aid = engine.upsert_assertion(Assertion(
        tenant_id=tenant, user_id="owner", subject="garnet lantern", predicate="located_in",
        object="kitchen", status="active", confidence=0.9, source_evidence_cids=[cids[-1]],
        access_policy={"tenant": tenant},
    ))
    lookups = set()
    read_dates = engine.evidence_created_at_many

    def dates(tenant_id, ids, branch="main"):
        lookups.update(ids)
        return read_dates(tenant_id, ids, branch)

    monkeypatch.setattr(engine, "evidence_created_at_many", dates)
    result = MemoryTools(engine).search(tenant, "Where was the garnet lantern most recently?", user_id="owner")
    assert not result["abstained"]
    assert lookups <= set(cids)
    assert any(h["id"] == aid and cids[-1] in h["provenance"] for h in result["hits"])
    assert [h["id"] for h in result["hits"] if h["kind"] == "evidence"] == cids[::-1]


def test_timestamp_reads_see_transaction_and_skip_non_live_ids(engine):
    from datetime import UTC, datetime

    tenant = f"timestamp-{uuid4().hex[:10]}"
    when = datetime(2025, 5, 1, tzinfo=UTC)
    with engine.source_transaction(tenant):
        cid = engine.append_evidence(Evidence(
            tenant_id=tenant, user_id="owner", actor="user", source_type="chat",
            content="Walked the Ridge Trail.", created_at=when, access_policy={"tenant": tenant},
        ))
        assert engine.evidence_created_at(tenant, cid) == when
        assert engine.evidence_created_at_many(tenant, ["not-a-source", cid, cid]) == {cid: when}
    assert engine.evidence_created_at(tenant, "not-a-source") is None
    assert engine.retire_evidence(tenant, cid)
    assert engine.evidence_created_at(tenant, cid) is None
    assert engine.evidence_created_at_many(tenant, [cid]) == {}
    assert engine.get_evidence(tenant, cid).created_at == when  # history remains readable

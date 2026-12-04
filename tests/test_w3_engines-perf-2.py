from __future__ import annotations

import os
from uuid import uuid4

import pytest

from mnemosyne.models import Evidence


def _postgres_engine():
    pytest.importorskip("psycopg")
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
    from mnemosyne.postgres_engine import PostgresEngine

    return PostgresEngine(dsn)


def test_postgres_passage_search_and_capture_never_export_the_tenant() -> None:
    from mnemosyne.mcp_tools import MemoryTools

    engine = _postgres_engine()
    tenant, user = f"tenant-w3ep2-{uuid4()}", "user-w3ep2"

    def add(content: str, branch: str = "main", **extra) -> str:
        return engine.append_evidence(Evidence(
            tenant_id=tenant, user_id=user, actor="user", source_type="chat", content=content,
            trust_tier=0, access_policy={"tenant": tenant}, **extra,
        ), branch=branch)

    good = add("The kayak is stored in the blue garage.")
    quarantined = add("The kayak hides in the attic.", metadata={"quarantine_reason": "poison"})
    sensitive = add("The kayak lock code is private.", sensitivity=3)
    erased = add("The kayak was sold last spring.")
    engine.forget(tenant, erased)
    engine.ensure_tenant_and_branch(tenant, "side", "protected")
    foreign = add("The kayak on the side branch.", branch="side")

    calls: list[str] = []
    original = engine.export_tenant
    engine.export_tenant = lambda *a, **k: calls.append("export") or original(*a, **k)  # type: ignore[method-assign]

    ids = {hit.id for hit in engine.passage_candidates({"tenant_id": tenant, "branch": "main", "max_sensitivity": 1})}
    assert good in ids
    assert not ids & {quarantined, sensitive, erased, foreign}

    tools = MemoryTools(engine)
    tools.capture(tenant, user, "user", "chat", "I keep my canoe next to the kayak.")
    tools.search(tenant, "where is the kayak", user_id=user)
    assert calls == []


def _access_count(engine, tenant: str, cid: str) -> int:
    ev = engine.get_evidence(tenant, cid)
    return int(((ev.metadata or {}).get("lifecycle") or {}).get("access_count", 0))


def test_local_search_keeps_access_marks_in_memory_until_write_or_close(tmp_path) -> None:
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.mcp_tools import MemoryTools

    store = tmp_path / "store.json"
    engine = LocalMemoryEngine(store_path=store)
    tools = MemoryTools(engine)
    cid = tools.capture("t", "u", "user", "chat", "The kayak is stored in the blue garage.")["cid"]
    stamp = store.stat().st_mtime_ns
    tools.search("t", "where is the kayak stored", user_id="u")
    assert store.stat().st_mtime_ns == stamp  # a read no longer rewrites the whole store
    assert _access_count(engine, "t", cid) >= 1

    tools.capture("t", "u", "user", "chat", "The canoe is in the shed.")  # next real write persists the marks
    assert _access_count(LocalMemoryEngine(store_path=store, read_only=True), "t", cid) >= 1

    tools.search("t", "where is the kayak stored", user_id="u")
    marks = _access_count(engine, "t", cid)
    engine.close()
    assert _access_count(LocalMemoryEngine(store_path=store, read_only=True), "t", cid) == marks


def test_sqlite_graph_oracle_applies_relation_writes_incrementally_with_fresh_parity(tmp_path) -> None:
    from mnemosyne.models import Relation
    from mnemosyne.sqlite_engine import SqliteEngine

    from datetime import UTC, datetime

    filt = {"tenant_id": "t1"}

    def ppr(engine):
        return [(h.id, round(h.score, 9)) for h in engine.graph_ppr(["apollo"], 8, tenant_id="t1", branch="main", filt=filt)]

    def fresh():
        other = SqliteEngine(tmp_path / "store")
        try:
            return ppr(other)
        finally:
            other.close()

    def note(text: str) -> str:
        return eng.append_evidence(Evidence(tenant_id="t1", user_id="u1", actor="user", source_type="note", content=text))

    eng = SqliteEngine(tmp_path / "store")
    try:
        a = note("apollo connects to artemis")
        r1 = eng.add_relation(Relation(tenant_id="t1", source="apollo", predicate="connects_to", target="artemis", source_evidence_cids=[a]))
        before = eng._graph_oracle("t1", "main", filt)
        assert ppr(eng) == fresh()

        b = note("artemis orbits zeus")
        eng.add_relation(Relation(tenant_id="t1", source="artemis", predicate="orbits", target="zeus", source_evidence_cids=[b]))
        after = eng._graph_oracle("t1", "main", filt)
        assert after is not before and len(after.relations) == 2
        assert after.evidence[after._evidence_key("t1", "main", a)] is before.evidence[before._evidence_key("t1", "main", a)]
        assert ppr(eng) == fresh() and len(ppr(eng)) > 2

        eng.add_relation(Relation(id=r1, tenant_id="t1", source="apollo", predicate="connects_to", target="artemis",
                                  source_evidence_cids=[a], valid_to=datetime(2020, 1, 1, tzinfo=UTC)))
        assert ppr(eng) == fresh()

        eng.forget("t1", b)
        assert ppr(eng) == fresh()
    finally:
        eng.close()


def _engine(tmp_path, backend):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.sqlite_engine import SqliteEngine

    if backend == "postgres":
        return _postgres_engine()
    return LocalMemoryEngine() if backend == "local" else SqliteEngine(tmp_path / "db")


def _pending(engine, tenant: str) -> dict[str, set[str]]:
    targets = engine.list_unembedded_targets(tenant, "main", limit=64)
    key = {"assertions": "id", "observations": "observation_id", "knowledge_pages": "page_id", "preferences": "id"}
    return {kind: {str(t[field]) for t in targets[kind]} for kind, field in key.items()}


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_in_place_text_edit_drops_the_stale_vector_but_metadata_edit_keeps_it(tmp_path, backend) -> None:
    from dataclasses import replace

    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.models import Assertion, Preference
    from mnemosyne.observations import Observation
    from mnemosyne.retrieval_maintenance import maintain_retrieval_index

    engine = _engine(tmp_path, backend)
    tenant = f"t-{uuid4()}"
    cid = engine.append_evidence(Evidence(tenant, "u", "user", "chat", "The user drives a Honda Civic to work.", trust_tier=0,
                                          access_policy={"tenant": tenant}))
    obs = Observation(tenant, "u", "user", "commute", "The user drives a Honda Civic to work.", source_evidence_cids=[cid])
    engine.observation_upsert(tenant, obs)
    assertion = Assertion(tenant_id=tenant, user_id="u", subject="user", predicate="drives", object="Honda Civic",
                          source_evidence_cids=[cid], status="active", trust_tier=0, access_policy={"tenant": tenant})
    engine.upsert_assertion(assertion)
    page_id = engine.knowledge_page_create(tenant, KnowledgePage(tenant, "topics/commute", "Commute", "Drives a Honda Civic.",
                                                                  user_id="u", source_evidence_cids=[cid]))
    pref = Preference(tenant_id=tenant, user_id="u", category="workflow", statement="Prefers driving.",
                      source_evidence_cids=[cid], access_policy={"tenant": tenant})
    engine.add_preference(pref)
    for _ in range(3):
        maintain_retrieval_index(engine, tenant, "u")
    # Postgres lists preference owners by internal id, so maintenance skips them; index directly.
    engine.set_preference_embedding(tenant, pref.id, [1.0, 0.0], only_if_missing=True)
    assert _pending(engine, tenant) == {"assertions": set(), "observations": set(), "knowledge_pages": set(), "preferences": set()}

    engine.observation_upsert(tenant, replace(obs, salience=0.9))  # metadata only: vector kept
    assert _pending(engine, tenant)["observations"] == set()

    engine.observation_upsert(tenant, replace(obs, content="The user rides a bicycle to work; the car was sold."))
    engine.upsert_assertion(replace(assertion, object="bicycle"))
    page = engine.knowledge_page_get(tenant, page_id=page_id)
    engine.knowledge_page_update(tenant, replace(page, content_markdown="Rides a bicycle."))
    engine.add_preference(replace(pref, statement="Prefers cycling."))
    pending = _pending(engine, tenant)
    assert pending["observations"] == {obs.observation_id}
    assert pending["knowledge_pages"] == {page_id}
    assert pending["preferences"] == {pref.id}
    if backend != "postgres":  # Postgres upserts never rewrite an assertion's subject/predicate/object in place
        assert pending["assertions"] == {assertion.id}
    for _ in range(3):
        maintain_retrieval_index(engine, tenant, "u")
    assert _pending(engine, tenant)["observations"] == set()


@pytest.mark.parametrize("mode", ["quarantine", "fail"])
@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_rows_the_worker_always_skips_do_not_starve_later_rows(tmp_path, backend, mode) -> None:
    from dataclasses import replace

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.retrieval_maintenance import maintain_retrieval_index

    engine = _engine(tmp_path, backend)

    class Provider:
        dims = 2  # embeddings_writable compares a model's width with the stored vectors

        def embed(self, text):
            if text.startswith("Bad"):
                raise ValueError("Input is too large")
            return [1.0, 0.0]

    engine.adapters = replace(engine.adapters, embedding=Provider())
    meta = {"quarantine_reason": "poison"} if mode == "quarantine" else {}
    bad = [engine.append_evidence(Evidence("t", "u", "user", "chat", f"Bad row {i}.", metadata=dict(meta))) for i in range(140)]
    good = [engine.append_evidence(Evidence("t", "u", "user", "chat", f"Good row {i}.")) for i in range(50)]
    for cid in bad + good:  # writes may embed inline; start from an empty index
        if isinstance(engine, LocalMemoryEngine):
            engine.evidence[engine._evidence_key("t", "main", cid)].embedding = None
        else:
            with engine._connect("t") as conn:
                conn.execute("UPDATE evidence SET embedding = NULL WHERE cid = ?", (cid,))
    for _ in range(40):
        maintain_retrieval_index(engine, "t", "u", limit=16)
    assert all(engine.get_evidence("t", cid).embedding for cid in good)
    if mode == "quarantine":
        assert not any(engine.get_evidence("t", cid).embedding for cid in bad)


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_unreachable_http_embedder_stops_the_tick_without_backing_off_rows(tmp_path, backend, monkeypatch) -> None:
    import socket
    from dataclasses import replace

    from mnemosyne import retrieval
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.retrieval_maintenance import _provider_unavailable, maintain_retrieval_index

    with socket.socket() as sock:  # a port nothing listens on
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    engine = _engine(tmp_path, backend)
    cids = [engine.append_evidence(Evidence("t", "u", "user", "chat", f"Row {i}.")) for i in range(20)]
    for cid in cids:
        if isinstance(engine, LocalMemoryEngine):
            engine.evidence[engine._evidence_key("t", "main", cid)].embedding = None
        else:
            with engine._connect("t") as conn:
                conn.execute("UPDATE evidence SET embedding = NULL WHERE cid = ?", (cid,))
    calls = []
    original = retrieval._post_json
    monkeypatch.setattr(retrieval, "_post_json", lambda *a, **k: calls.append(1) or original(*a, **k))
    engine.adapters = replace(engine.adapters, embedding=retrieval.HttpEmbeddingProvider(
        url=f"http://127.0.0.1:{port}/e", cache_size=0, timeout_seconds=1, loopback_only=True))

    report = maintain_retrieval_index(engine, "t", "u")
    assert len(calls) == 1 and len(report["errors"]) == 1
    assert not any("retrieval_index_retry" in (engine.get_evidence("t", cid).metadata or {}) for cid in cids)
    assert _provider_unavailable(retrieval._ProviderHttpError("bad request", 400)) is False


def test_postgres_mixed_script_query_keeps_the_cjk_row_like_local_and_sqlite(tmp_path) -> None:
    pg = _postgres_engine()
    tenant = f"t-{uuid4()}"
    found = []
    for engine in (_engine(tmp_path / "l", "local"), _engine(tmp_path / "s", "sqlite"), pg):
        rows = {engine.append_evidence(Evidence(tenant, "u", "user", "chat", text, trust_tier=0, access_policy={"tenant": tenant})): text
                for text in ("我的猫叫小白，它三岁了。", "My Python project uses pytest.")}
        hits = engine.lexical_search("小白 Python", 5, {"tenant_id": tenant, "branch": "main"})
        found.append({rows[h.id] for h in hits if h.id in rows})
    assert found[0] == found[1] == found[2] == {"我的猫叫小白，它三岁了。", "My Python project uses pytest."}


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_forgetter_lifecycle_label_alone_does_not_make_a_verbatim_row_a_gist(tmp_path, backend) -> None:
    engine = _engine(tmp_path, backend)
    tenant = f"t-{uuid4()}"
    cid = engine.append_evidence(Evidence(tenant, "u", "user", "chat", "The kayak is stored in the blue garage.", trust_tier=0,
                                          access_policy={"tenant": tenant}))
    engine.update_evidence_metadata(tenant, cid, {"lifecycle": {"tier": "abstractive_gist", "confabulation_risk": True}})
    result = engine.retrieve("where is the kayak stored", tenant)
    assert result.hits and result.hits[0].id == cid
    assert result.explain["gist_support"]["applied"] is False
    assert result.abstained is False


def test_forgetter_demotes_a_row_at_most_one_tier_per_dwell_period() -> None:
    from datetime import UTC, datetime, timedelta

    from mnemosyne.lifecycle import FidelityTier, LifecycleState, demotion_decision, lifecycle_state_from_dict

    now = datetime(2026, 12, 1, tzinfo=UTC)
    state = LifecycleState("cid", FidelityTier.VERBATIM, salience=0.1, importance=0.1, access_count=0,
                           last_accessed=None, last_outcome_at=now - timedelta(days=400))
    tiers = []
    for _ in range(3):  # three passes at the same instant, round-tripped through the stored dict
        state, _ = demotion_decision(state, now)
        state = lifecycle_state_from_dict({"item_id": "cid", **state.to_dict()})
        tiers.append(state.tier)
    assert tiers == [FidelityTier.EXTRACTIVE_SUMMARY] * 3
    state, demoted = demotion_decision(state, now + timedelta(days=31))
    assert demoted and state.tier == FidelityTier.ABSTRACTIVE_GIST

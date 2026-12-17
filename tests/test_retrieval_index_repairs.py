"""Maintenance fairness, concurrent writers, and source-backed dense candidates."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Assertion, Evidence, Preference
from mnemosyne.retrieval import HashingEmbeddingProvider
from mnemosyne.retrieval_maintenance import maintain_retrieval_index
from mnemosyne.sqlite_engine import SqliteEngine


def _engine(tmp_path, backend):
    return LocalMemoryEngine() if backend == "local" else SqliteEngine(tmp_path / "db")


def _clear_vector(engine, cid):
    if isinstance(engine, LocalMemoryEngine):
        engine.evidence[engine._evidence_key("t", "main", cid)].embedding = None
    else:
        conn = engine._connect("t")
        with conn:
            conn.execute("UPDATE evidence SET embedding=NULL WHERE cid=?", (cid,))


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_bad_newest_record_does_not_starve_older_records_even_with_batch_one(tmp_path, backend):
    engine = _engine(tmp_path, backend)
    good = engine.append_evidence(Evidence("t", "u", "user", "chat", "Good source.",
        created_at=datetime.now(UTC) - timedelta(seconds=10)))
    bad = engine.append_evidence(Evidence("t", "u", "user", "chat", "Oversized input."))
    for cid in (good, bad):
        _clear_vector(engine, cid)
    class Provider:
        def embed(self, text):
            if text.startswith("Oversized"):
                raise ValueError("Input is too large")
            return [1., 0.]
    engine.adapters = replace(engine.adapters, embedding=Provider())
    first = maintain_retrieval_index(engine, "t", "u", limit=1)
    second = maintain_retrieval_index(engine, "t", "u", limit=1)
    assert len(first["errors"]) == 1 and first["indexed"] == 0
    assert second["indexed"] == 1 and second["deferred"] == 1
    assert engine.get_evidence("t", good).embedding == [1., 0.]
    assert not engine.get_evidence("t", bad).embedding
    engine.close()


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_maintenance_does_not_replace_vector_written_during_provider_io(tmp_path, backend):
    engine = _engine(tmp_path, backend)
    cid = engine.append_evidence(Evidence("t", "u", "user", "chat", "Concurrent source."))
    _clear_vector(engine, cid)
    other = engine if backend == "local" else SqliteEngine(tmp_path / "db")
    class Provider:
        def embed(self, text):
            assert other.set_evidence_embedding("t", cid, [0., 1.])
            return [1., 0.]
    engine.adapters = replace(engine.adapters, embedding=Provider())
    assert maintain_retrieval_index(engine, "t", "u")["indexed"] == 0
    assert engine.get_evidence("t", cid).embedding == [0., 1.]
    if other is not engine:
        other.close()
    engine.close()


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_atomic_only_if_missing_allows_exactly_one_concurrent_writer(tmp_path, backend):
    engine = _engine(tmp_path, backend)
    cid = engine.append_evidence(Evidence("t", "u", "user", "chat", "Concurrent source."))
    _clear_vector(engine, cid)
    other = engine if backend == "local" else SqliteEngine(tmp_path / "db")
    other.get_evidence("t", cid)
    barrier = Barrier(2)
    def write(target, value):
        barrier.wait(timeout=5)
        return target.set_evidence_embedding("t", cid, value, only_if_missing=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(write, target, value) for target, value in
                   ((engine, [1., 0.]), (other, [0., 1.]))]
        assert sorted(future.result(timeout=10) for future in futures) == [False, True]
    assert engine.get_evidence("t", cid).embedding in ([1., 0.], [0., 1.])
    if other is not engine:
        other.close()
    engine.close()


def test_inactive_dense_search_never_sends_a_query_to_the_provider(engine):
    class Disabled:
        def embed(self, text):
            pytest.fail("an inactive vector channel sent a query to the provider")

    scope = {"tenant_id": f"disabled-{uuid4()}", "user_id": "u"}
    engine.adapters = replace(engine.adapters, embedding=Disabled())
    assert engine.vector_search("private query", 0, scope) == []
    engine.adapters = replace(engine.adapters, reuse_stored_embeddings=False, embed_missing_on_read=False)
    assert engine.vector_search("private query", 3, scope) == []


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_proxy_uses_the_most_restrictive_source_even_when_a_sibling_matches(tmp_path, backend):
    engine = _engine(tmp_path, backend)
    public = engine.append_evidence(Evidence("t", "u", "user", "chat", "River crossing"))
    other = engine.append_evidence(Evidence("t", "u", "user", "chat", "Route via the ford",
                                            access_policy={"embed_ok": False}))
    assert engine.set_evidence_embedding("t", public, HashingEmbeddingProvider().embed("River crossing"))
    items = [
        Preference("t", "u", "workflow", "River crossing on foot", source_evidence_cids=[public]),
        Preference("t", "u", "workflow", "River crossing at the ford", source_evidence_cids=[public, other]),
    ]
    allowed, blocked = (engine.add_preference(item) for item in items)
    engine.adapters = replace(engine.adapters, embed_missing_on_read=False)
    filt = {"tenant_id": "t", "user_id": "u", "role": "reader"}
    assert blocked in {h.id for h in engine.lexical_search("ford", 5, filt)}
    hits = engine.vector_search("River crossing", 5, filt)
    assert {h.id for h in hits} == {public, allowed}
    engine.close()


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_projection_already_in_the_top_results_keeps_its_score_and_leaves_room(tmp_path, backend):
    class Query:
        def embed(self, text):
            return [1., 0.]

    engine = _engine(tmp_path, backend)
    source, guide = (
        engine.append_evidence(Evidence("t", "u", "user", "chat", text, embedding=vec))
        for text, vec in [("River routes", [1., 0.]), ("Trail guide", [0.6, 0.8])]
    )
    key = engine.add_preference(Preference("t", "u", "workflow", "Take the ferry", source_evidence_cids=[source]))
    assert engine.set_preference_embedding("t", key, [0.8, 0.6])
    engine.adapters = replace(engine.adapters, embedding=Query(), embed_missing_on_read=False)
    filt = {"tenant_id": "t", "user_id": "u"}
    hits = engine.vector_search("River routes", 3, filt)
    assert [hit.id for hit in hits] == [source, key, guide]
    assert hits[1].metadata["stored_embedding_used"] and hits[1].score == pytest.approx(0.8)
    assert engine.vector_search("River routes", 2, filt) == hits[:2]
    engine.close()


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_dense_projection_candidates_survive_without_embedding_them_on_read(tmp_path, backend):
    engine = _engine(tmp_path, backend)
    source = engine.append_evidence(Evidence("t", "u", "user", "chat", "Atlas hosts our services and runs Debian."))
    engine.set_evidence_embedding("t", source, HashingEmbeddingProvider().embed("Atlas hosts our services and runs Debian."))
    assertion = Assertion("t", "Atlas", "runs", "Debian", user_id="u", status="active", source_evidence_cids=[source])
    preference = Preference("t", "u", "tooling", "Use Atlas for deployment.", source_evidence_cids=[source])
    engine.upsert_assertion(assertion)
    engine.add_preference(preference)
    blocked = Assertion("t", "Atlas", "contains", "restricted data", user_id="u", status="active",
                        source_evidence_cids=[source], access_policy={"embed_ok": False})
    engine.upsert_assertion(blocked)
    calls = []
    class QueryOnly:
        def embed(self, text):
            calls.append(text)
            assert text == "Atlas"
            return HashingEmbeddingProvider().embed(text)
    engine.adapters = replace(engine.adapters, embedding=QueryOnly(), embed_missing_on_read=False)
    hits = engine.vector_search("Atlas", 8, {"tenant_id": "t", "user_id": "u", "principal": "u", "role": "reader"})
    assert calls == ["Atlas"]
    assert {source, assertion.id, preference.id} <= {hit.id for hit in hits}
    assert blocked.id not in {hit.id for hit in hits}
    assert all(hit.metadata["source_vector_proxy"] and hit.metadata["dense_source_cids"] == [source]
               for hit in hits if hit.kind != "evidence")
    engine.forget("t", source)
    assert not engine.vector_search("Atlas", 8, {"tenant_id": "t", "user_id": "u", "role": "reader"})
    engine.close()


@pytest.mark.parametrize("kind", ["scratch", "canary"])
def test_memory_fork_copies_assertion_vector_and_discard_releases_it(kind):
    engine = LocalMemoryEngine()
    aid = engine.upsert_assertion(Assertion("t", "station", "runs", "radio", user_id="u"))
    assert engine.set_assertion_embedding("t", aid, [1., 0.])
    engine.branch("trial", kind=kind, tenant_id="t")
    assert not engine.list_unembedded_targets("t", branch="trial")["assertions"]
    assert engine._item_embeddings["assertion", "t", "trial", aid] == [1., 0.]
    engine.discard("trial", tenant_id="t")
    assert ("assertion", "t", "trial", aid) not in engine._item_embeddings
    assert engine._item_embeddings["assertion", "t", "main", aid] == [1., 0.]


def _stored_assertion_vector(engine, tenant, key):
    if isinstance(engine, LocalMemoryEngine):
        index = "assertion", tenant, "main", key
        return engine._item_embeddings.get(index), engine._item_embedding_spaces.get(index)
    if isinstance(engine, SqliteEngine):
        from mnemosyne.sqlite_schema import unpack_embedding
        blob, space = engine._connect(tenant).execute(
            "SELECT embedding, embedding_space FROM assertions WHERE tenant_id=? AND branch='main' AND id=?",
            (tenant, key)).fetchone()
        return unpack_embedding(blob), space
    import json
    with engine._tenant_cursor(tenant) as (cur, db_tenant):
        cur.execute("SELECT embedding::text, embedding_space FROM assertions "
                    "WHERE tenant_id=%s AND branch='main' AND id=%s", (db_tenant, key))
        value, space = cur.fetchone()
        return json.loads(value) if value else None, space


@pytest.mark.parametrize("state", ["current", "changed_model", "source_retired"])
def test_newly_merged_fact_checks_destination_before_reusing_vector(engine, state):
    from mnemosyne.retrieval import embedding_space_id

    class Metered:
        name = "metered"
        dims = 1024
        calls = 0

        def embed(self, text):
            self.calls += 1
            return [1.0, *([0.0] * 1023)]

    model = Metered()
    engine.adapters = replace(engine.adapters, embedding=model)
    tenant = f"fact-vector-{uuid4()}"
    cid = engine.append_evidence(Evidence(tenant, "u", "user", "chat", "The studio opens Friday."))
    engine.branch("draft", tenant_id=tenant)
    fact = Assertion(tenant, "studio", "opens", "Friday", user_id="u", source_evidence_cids=[cid])
    aid = engine.upsert_assertion(fact, "draft")
    stamp = embedding_space_id(model)
    saved = "other@1024" if state == "changed_model" else stamp
    vector = model.embed(fact.statement())
    stored = vector[::-1] if state == "changed_model" else vector
    assert engine.set_assertion_embedding(tenant, aid, stored, "draft", space=saved)
    if state == "source_retired":
        assert engine.retire_evidence(tenant, cid)
    model.calls = 0
    report = engine.merge("draft", tenant_id=tenant)
    key = report.assertion_id_map[aid]
    actual = _stored_assertion_vector(engine, tenant, key)
    if state == "changed_model":
        # Stores may re-embed immediately, or queue the missing vector for maintenance.
        due = engine.list_unembedded_targets(tenant, space=stamp)["assertions"]
        assert (model.calls, actual, [item["id"] for item in due]) in [
            (1, (vector, stamp), []), (0, (None, None), [key]),
        ]
        return
    assert model.calls == 0
    if state == "source_retired":
        assert actual == (None, None)
        return
    assert actual == (vector, stamp)
    assert not engine.list_unembedded_targets(tenant, space=stamp)["assertions"]
    [due] = engine.list_unembedded_targets(tenant, space="different@1024")["assertions"]
    assert due["id"] == key
    assert engine.set_assertion_embedding(tenant, key, None)
    assert engine.merge("draft", tenant_id=tenant).assertions_added == 0
    [missing] = engine.list_unembedded_targets(tenant, space=stamp)["assertions"]
    assert missing["id"] == due["id"]


def test_existing_canaries_index_in_turn_and_keep_user_scope(tmp_path):
    engine = SqliteEngine(tmp_path)
    try:
        aid = engine.upsert_assertion(Assertion("t", "station", "runs", "radio", user_id="u"))
        for branch in ("trial-a", "trial-b"):
            engine.branch(branch, kind="canary", tenant_id="t")
        assert not engine.next_embedding_canary("t", "other")
        first, second = engine.next_embedding_canary("t", "u"), None
        assert first is not None
        second = engine.next_embedding_canary("t", "u", first[0])
        assert second and second[1] != first[1]
        assert engine.next_embedding_canary("t", "u", second[0]) == first
        assert maintain_retrieval_index(engine, "t", "u", branch=first[1])["assertions_indexed"] == 1
        assert engine.next_embedding_canary("t", "u") == second
        assert [row["id"] for row in engine.list_unembedded_targets("t", branch="main")["assertions"]] == [aid]
    finally:
        engine.close()


def test_canary_worker_does_not_schedule_withheld_evidence(tmp_path):
    engine = SqliteEngine(tmp_path)
    try:
        engine.branch("trial", kind="canary", tenant_id="t")
        for text, metadata, tier, policy in [
            ("Unreviewed observation.", {}, 5, {}),
            ("Quarantined observation.", {"quarantine_reason": "pending review"}, 0, {}),
            ("Text only.", {}, 0, {"embed_ok": False}),
        ]:
            cid = engine.append_evidence(Evidence("t", "u", "user", "chat", text,
                trust_tier=tier, metadata=metadata, access_policy=policy), branch="trial")
            with engine._connect("t") as conn:
                conn.execute("UPDATE evidence SET embedding=NULL WHERE branch='trial' AND cid=?", (cid,))
        assert engine.next_embedding_canary("t", "u") is None
    finally:
        engine.close()


def test_target_limit_counts_eligible_rows_across_rotation(engine):
    tenant = f"rotate-{uuid4()}"
    cids = [engine.append_evidence(Evidence(
        tenant, "u", "user", "chat", f"Record {i}", access_policy={"embed_ok": i == 0},
    )) for i in range(40)]
    # Force a second scan page or a wrap before the only eligible row.
    order = sorted(cids)
    start = order[(order.index(cids[0]) + 1) % len(order)]
    rows = engine.list_unembedded_targets(tenant, limit=1, start=start, space="replacement", restamp_unstamped=True)
    assert [row["cid"] for row in rows["evidence"]] == [cids[0]]


@pytest.mark.parametrize("policy", ["private_observation", "private_source", "no_embedding"])
def test_private_observation_bypasses_public_embedding_cache(engine, policy):
    from mnemosyne.observations import Observation

    public, private = [], []

    class Provider:
        name = "recording"
        dims = 1024

        def embed(self, text):
            public.append(text)
            return [1.] * self.dims

        def embed_sensitive(self, text):
            private.append(text)
            return [1.] * self.dims

    tenant = f"private-{uuid4()}"
    engine.adapters = replace(engine.adapters, embedding=Provider())
    private_rule = {"data_class": "health"}
    rule = {"embed_ok": False} if policy == "no_embedding" else private_rule
    source = "A meeting is confirmed."
    cid = engine.append_evidence(Evidence(tenant, "u", "user", "chat", source,
        access_policy={} if policy == "private_observation" else rule))
    summary = "The appointment was confirmed." + " Notes about the meeting." * 100
    derived = engine.append_evidence(Evidence(tenant, "u", "user", "consolidation-summary",
        summary, metadata={"summary": {"source_evidence_cids": [cid]}}))
    obs = Observation(tenant, "u", "user", "meeting", "Private appointment.", source_evidence_cids=[derived],
                      access_policy=private_rule if policy == "private_observation" else {})
    engine.observation_upsert(tenant, obs)
    if policy != "private_observation":
        engine.upsert_assertion(Assertion(tenant, "user", "has", "a meeting", user_id="u", status="active",
            source_evidence_cids=[derived]))
        engine.add_preference(Preference(tenant, "u", "workflow", "Book a meeting.", source_evidence_cids=[derived]))
        scope = {"tenant_id": tenant, "user_id": "u", "principal": "u", "include_synthesized": True}
        assert engine.lexical_search("meeting", 10, scope)
        hits = engine.vector_search("calendar", 10, scope)
        assert public == ["calendar"]
        if policy == "no_embedding":
            assert private == [] and hits == []
        else:
            assert private and hits
    public.clear()
    private.clear()
    report = maintain_retrieval_index(engine, tenant, "u")
    assert obs.content not in public
    if policy == "private_observation":
        assert private == [obs.content] and public
    else:
        assert public == []
        if policy == "no_embedding":
            assert private == [] and report["indexed"] == report["segments_indexed"] == 0
        else:
            assert obs.content in private and any("Notes about the meeting" in t for t in private)
            assert report["segments_indexed"] == 1
    assert report["observations_indexed"] == (policy != "no_embedding")


def _indirect_targets(engine, tenant):
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.observations import Observation, ProofQuote

    cid = engine.append_evidence(Evidence(tenant, "u", "user", "chat", "Atlas is in Athens.",
                                         access_policy={"embed_ok": False}))
    obs = Observation(tenant, "u", "Atlas", "office", "Withheld address",
                      proof_quotes=[ProofQuote(cid=cid, quote="Athens")])
    engine.observation_upsert(obs)
    aid = engine.upsert_assertion(Assertion(tenant, "Atlas", "located_in", "Athens",
                                            user_id="u", status="active", source_evidence_cids=[cid]))
    pages = [engine.knowledge_page_create(KnowledgePage(
        tenant, f"atlas-{i}", "Atlas", "Withheld office", user_id="u", **refs,
    )) for i, refs in enumerate(({"source_observation_ids": [obs.observation_id]},
                                {"source_assertion_ids": [aid]}))]
    return obs.observation_id, pages


def test_indexing_checks_proofs_and_indirect_pages_before_provider_calls(engine):
    tenant = f"indirect-{uuid4()}"
    _indirect_targets(engine, tenant)
    sent = []

    class Recorder:
        dims = 1024

        def embed(self, text):
            sent.append(text)
            return [1.] * self.dims

        embed_sensitive = embed

    engine.adapters = replace(engine.adapters, embedding=Recorder())
    # A positive control makes skipping all work observable.
    engine.append_evidence(Evidence(tenant, "u", "user", "chat", "Open note"))
    report = maintain_retrieval_index(engine, tenant, "u")
    assert not report["errors"] and sent == ["Open note"]
    assert report["observations_indexed"] == report["knowledge_pages_indexed"] == 0


def test_embedding_setters_recheck_proofs_and_indirect_pages(engine):
    tenant = f"setter-{uuid4()}"
    observation, pages = _indirect_targets(engine, tenant)
    vector = [1.] * 1024
    accepted = [engine.set_observation_embedding(tenant, observation, vector)]
    accepted.extend(engine.set_knowledge_page_embedding(tenant, page, vector) for page in pages)
    assert accepted == [False, False, False]


def test_model_switch_indexes_long_source_and_missing_segments_once(engine):
    from mnemosyne.retrieval import embedding_space_id

    tenant = f"long-{uuid4()}"
    model = HashingEmbeddingProvider(dims=1024)
    engine.adapters = replace(engine.adapters, embedding=model)
    text = "The orchard occupies the northern hillside. " * 60
    cid = engine.append_evidence(Evidence(tenant, "u", "user", "document", text))
    assert engine.set_evidence_embedding(tenant, cid, [1.] * model.dims, space="other-model")
    report = maintain_retrieval_index(engine, tenant, "u")
    assert (report["indexed"], report["segments_indexed"]) == (1, 1)
    assert engine.get_evidence(tenant, cid).metadata["embedding_space"] == embedding_space_id(model)
    again = maintain_retrieval_index(engine, tenant, "u")
    assert (again["indexed"], again["segments_indexed"]) == (0, 0)


def test_same_width_model_change_cannot_reuse_foreign_segments(engine):
    from mnemosyne.retrieval import embedding_space_id

    tenant = f"segment-{uuid4()}"
    model = HashingEmbeddingProvider(dims=1024)
    engine.adapters = replace(engine.adapters, embedding=model)
    text = "The orchard occupies the northern hillside. " * 60 + "garage workshop"
    cid = engine.append_evidence(Evidence(tenant, "u", "user", "document", text))
    assert maintain_retrieval_index(engine, tenant, "u")["segments_indexed"] == 1
    # An automatically generated Postgres vector is deliberately private to the store.
    # Inspect what a worker can reuse even when the public evidence omits the vector.
    stored = engine.get_evidence(tenant, cid)
    if stored.embedding:
        assert stored.metadata["embedding_space"] == embedding_space_id(model)
    else:
        assert "embedding_space" not in stored.metadata
    assert not engine.list_unembedded_targets(
        tenant, space=embedding_space_id(model), restamp_unstamped=True,
    )["evidence"]
    query = "garage workshop"
    scope = {"tenant_id": tenant, "user_id": "u", "branch": "main"}
    [hit] = engine.vector_search(query, 5, scope)
    assert hit.id == cid and hit.metadata["dense_segment"]["score"] > 0
    engine.adapters = replace(engine.adapters, embedding=replace(model, name="different-model"))
    due = engine.list_unembedded_targets(tenant, space=embedding_space_id(engine.adapters.embedding))
    assert [item["cid"] for item in due["evidence"]] == [cid]
    hits = engine.vector_search(query, 5, scope)
    for candidate in hits:
        assert "dense_segment" not in candidate.metadata
        assert not candidate.metadata.get("stored_embedding_used")


@pytest.mark.parametrize("kind", ["evidence", "assertion", "observation", "preference"])
def test_vector_writes_respect_indirect_source_opt_out(engine, kind):
    from mnemosyne.observations import Observation

    tenant = f"opt-out-{uuid4()}"
    root = engine.append_evidence(Evidence(tenant, "u", "user", "chat", "Meeting on Friday.",
        access_policy={"embed_ok": False}))
    cid = engine.append_evidence(Evidence(tenant, "u", "user", "note", "Friday meeting",
        metadata={"source_evidence_cids": [root]}))
    if kind == "evidence":
        item_id = cid
    elif kind == "assertion":
        item_id = engine.upsert_assertion(Assertion(tenant, "meeting", "on", "Friday", user_id="u",
            status="active", source_evidence_cids=[cid]))
    elif kind == "observation":
        obs = Observation(tenant, "u", "meeting", "date", "Friday meeting", source_evidence_cids=[cid])
        engine.observation_upsert(tenant, obs)
        item_id = obs.observation_id
    else:
        pref = Preference(tenant, "u", "workflow", "Meet on Friday.", source_evidence_cids=[cid])
        engine.add_preference(pref)
        item_id = pref.id
    submit = getattr(engine, f"set_{kind}_embedding")
    vector = engine.adapters.embedding.embed("Friday")
    assert submit(tenant, item_id, vector) is False
    assert not engine.vector_search("Friday", 10, {"tenant_id": tenant, "user_id": "u", "include_synthesized": True})


def test_indexer_skips_observation_edited_during_embedding_then_retries_current_text(engine):
    from mnemosyne.observations import Observation

    tenant = f"edit-{uuid4()}"
    original = Observation(tenant, "u", "Atlas", "office", "First floor")
    edited = replace(original, content="Second floor")
    engine.observation_upsert(original)
    seen = []

    class Provider:
        dims = 1024

        def embed(self, text):
            seen.append(text)
            if text == original.content:
                engine.observation_upsert(edited)
            return [1.] * self.dims

    engine.adapters = replace(engine.adapters, embedding=Provider())
    first = maintain_retrieval_index(engine, tenant, "u")
    second = maintain_retrieval_index(engine, tenant, "u")
    assert not first["errors"] and not second["errors"]
    assert (first["observations_indexed"], second["observations_indexed"]) == (0, 1)
    assert seen == [original.content, edited.content]
    assert not engine.list_unembedded_targets(tenant)["observations"]


@pytest.mark.parametrize("during_embedding", [True, False], ids=["replaced_parent", "identical_parent"])
def test_segment_vectors_belong_to_one_parent_model(engine, during_embedding):
    from mnemosyne.retrieval import embedding_space_id

    tenant = f"switch-{uuid4()}"
    cid = engine.append_evidence(Evidence(tenant, "u", "user", "document", "City of Athens. " * 200))
    parent = [1.] * 1024
    changed = []

    def switch():
        changed.append(engine.set_evidence_embedding(tenant, cid, parent, space="other-model@1024"))

    class Provider:
        dims = 1024

        def embed(self, text):
            if during_embedding and not changed:
                switch()
            return [0., 1.] * (self.dims // 2)

    engine.adapters = replace(engine.adapters, embedding=Provider())
    space = embedding_space_id(engine.adapters.embedding)
    assert engine.set_evidence_embedding(tenant, cid, parent, space=space)
    report = maintain_retrieval_index(engine, tenant, "u")
    if not during_embedding:
        switch()
    assert not report["errors"] and changed == [True]
    assert report["segments_indexed"] == int(not during_embedding)
    due = engine.list_unembedded_targets(tenant, space="other-model@1024")
    assert not due["evidence"] and [row["cid"] for row in due["evidence_segments"]] == [cid]


def test_vector_write_rejects_expired_lineage(engine):
    tenant = f"expired-{uuid4()}"
    cid = engine.append_evidence(Evidence(tenant, "u", "user", "chat", "Old key",
        metadata={"valid_until": "2000-01-01T00:00:00Z"}))
    aid = engine.upsert_assertion(Assertion(tenant, "key", "has", "expired", user_id="u",
        status="active", source_evidence_cids=[cid]))
    vector = [1.] * 1024
    assert [engine.set_evidence_embedding(tenant, cid, vector),
            engine.set_assertion_embedding(tenant, aid, vector)] == [False, False]


def test_reinforcing_a_fact_invalidates_only_a_changed_statement_vector(engine):
    from tests.records import seed_assertion

    tenant = f"restatement-{uuid4()}"
    first = seed_assertion(engine, tenant, "user", "residence", "berlin", user_id="u")
    assert engine.set_assertion_embedding(tenant, first, [0.0, 1.0] * 512, space="old")
    assert seed_assertion(engine, tenant, "user", "residence", "berlin", user_id="u") == first
    assert not engine.list_unembedded_targets(tenant)["assertions"]
    assert seed_assertion(engine, tenant, "user", "residence", "Berlin.", user_id="u") == first
    [due] = engine.list_unembedded_targets(tenant)["assertions"]
    assert (due["id"], due["object"]) == (first, "Berlin.")
    assert engine.set_assertion_embedding(tenant, first, [1.0, 0.0] * 512, only_if_missing=True)
    assert not engine.list_unembedded_targets(tenant)["assertions"]


def test_reinforced_fact_keeps_the_strictest_sensitivity(engine):
    from tests.records import seed_assertion

    tenant = f"restricted-{uuid4()}"
    first = seed_assertion(engine, tenant, "user", "office", "library", user_id="u")
    assert engine.set_assertion_embedding(tenant, first, [1.0] * 1024)
    for sensitivity in (4, 0):
        assert seed_assertion(engine, tenant, "user", "office", "library", user_id="u",
                              sensitivity=sensitivity) == first
        [row] = engine.export_tenant(tenant)["assertions"]
        assert row["sensitivity"] == 4
        assert not engine.set_assertion_embedding(tenant, first, [1.0] * 1024)
        assert not engine.lexical_search("library", 5, {"tenant_id": tenant, "user_id": "u", "max_sensitivity": 1})


def test_equal_time_conflicts_calibrate_both_alternatives(engine):
    from tests.records import seed_assertion

    tenant = f"contest-{uuid4()}"
    when = datetime(2026, 1, 1, tzinfo=UTC)
    for value, confidence in [("Paris", 0.2), ("Rome", 0.8)]:
        seed_assertion(engine, tenant, "user", "residence", value, user_id="u", confidence=confidence, valid_from=when)
    rows = engine.export_tenant(tenant)["assertions"]
    assert len(rows) == 2 and {r["status"] for r in rows} == {"contested"}
    assert {r["object"]: r["calibration"]["hypothesis_prob"] for r in rows} == pytest.approx(
        {"Paris": 0.2, "Rome": 0.8}
    )


def test_equivalent_predicate_spellings_reinforce_one_fact(engine):
    from tests.records import seed_assertion

    tenant = f"casefold-{uuid4()}"
    first = seed_assertion(engine, tenant, "office", "Straße", "Hauptplatz")
    assert seed_assertion(engine, tenant, "office", "STRASSE", "Hauptplatz") == first
    [row] = engine.export_tenant(tenant)["assertions"]
    assert row["id"] == first and row["predicate"] == "Straße"


def test_preference_embedding_is_invalidated_when_custody_changes(engine):
    tenant = f"pref-policy-{uuid4()}"
    pref = Preference(tenant, "u", "tone", "Concise")
    key = engine.add_preference(pref)
    vector = [0.0, 1.0] * 512
    assert engine.set_preference_embedding(tenant, key, vector, space="tone")
    engine.add_preference(replace(pref, confidence=0.92))
    assert not engine.set_preference_embedding(tenant, key, vector, space="tone", only_if_missing=True)
    engine.add_preference(replace(pref, access_policy={"embed_ok": False}))
    assert not engine.set_preference_embedding(tenant, key, vector)
    engine.add_preference(pref)
    assert engine.set_preference_embedding(tenant, key, vector, space="tone", only_if_missing=True)
    engine.add_preference(replace(pref, statement="Thorough"))
    [due] = engine.list_unembedded_targets(tenant, space="tone")["preferences"]
    assert (due["id"], due["text"]) == (key, "Thorough")


@pytest.mark.parametrize("proof_only", [False, True])
def test_observation_edited_to_a_nonembeddable_source_loses_its_vector(engine, proof_only):
    from mnemosyne.observations import Observation, ProofQuote

    tenant = f"observation-roots-{uuid4()}"
    source, private = [
        engine.append_evidence(Evidence(tenant, "u", "user", "chat", text, access_policy=policy))
        for text, policy in [("old note", {}), ("private note", {"embed_ok": False})]
    ]
    obs = Observation(tenant, "u", "work", "project", "same summary", source_evidence_cids=[source])
    key = engine.observation_upsert(obs)
    vector = [1.0, 0.0] * 512
    assert engine.set_observation_embedding(tenant, key, vector, space="summary")
    engine.observation_upsert(replace(obs, salience=0.7))
    assert not engine.set_observation_embedding(tenant, key, vector, space="summary", only_if_missing=True)
    restricted = (replace(obs, proof_quotes=[ProofQuote(cid=private, quote="private note")])
                  if proof_only else replace(obs, source_evidence_cids=[private]))
    engine.observation_upsert(restricted)
    assert not engine.set_observation_embedding(tenant, key, vector, space="summary")
    engine.observation_upsert(obs)
    assert engine.set_observation_embedding(tenant, key, vector, space="summary", only_if_missing=True)

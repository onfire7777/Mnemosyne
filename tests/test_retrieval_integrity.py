"""Regression checks for batch provenance and ranked passage custody."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from eval.harness.metrics import resolve_retrieved_doc_ids
from mnemosyne.consolidation import (
    ConsolidationWorker,
    _extract_simple_fact,
    _normalize_candidate,
)
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.policy import OperatingPolicy
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import sql_reads, seed_evidence


def test_batch_membership_is_not_fact_provenance(monkeypatch):
    engine = LocalMemoryEngine()
    cids = [engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="note",
        content=text, trust_tier=0, access_policy={"tenant": "t"},
    )) for text in ["Mars is red.", "Venus is hot."]]
    worker = ConsolidationWorker(engine, [])
    jobs = []

    def capture_jobs(batch, **kwargs):
        jobs.extend(batch)
        return [], {}

    monkeypatch.setattr(worker, "run_jobs", capture_jobs)
    worker.run_queue_payload({"tenant_id": "t", "source_evidence_cids": cids})
    assert jobs
    by_subject = {job.candidate_subject: job.source_evidence_cids for job in jobs}
    assert by_subject == {"Mars": [cids[0]], "Venus": [cids[1]]}


def test_model_extractor_preserves_explicit_citations_and_rejects_ambiguous_batch():
    evidence = [Evidence(tenant_id="t", user_id="u", actor="user",
                         source_type="note", content="Mars is red.", cid=cid)
                for cid in ["a", "b"]]
    row = {"signature": "mars", "query": "Mars", "candidate_subject": "Mars",
           "candidate_predicate": "is", "candidate_object": "red",
           "source_evidence_cids": ["a"]}
    assert _normalize_candidate(row, evidence, {})["source_evidence_cids"] == ["a"]
    for sources in [None, [], ["outside"]]:
        with pytest.raises(ValueError, match="source_evidence_cids"):
            _normalize_candidate({**row, "source_evidence_cids": sources}, evidence, {})


def test_name_cooccurrence_does_not_assert_a_relation():
    assert _extract_simple_fact("Mara, Helios. Mara and Helios.") == []
    assert _extract_simple_fact("Mara owns Helios.") == [("Mara", "owns", "Helios")]


def test_fact_extractor_rejects_the_junk_it_promoted_on_2wiki():
    # Shapes of the top hits seen on the 2Wiki probe of 7 Oct 2026.
    assert _extract_simple_fact("Suramarit's son and Monivong's heir ruled.") == []
    assert _extract_simple_fact("By the s Kim's own account it rained.") == []
    assert _extract_simple_fact("Lothair II of Lotharingia ruled.") == []
    assert _extract_simple_fact("Hladnik's early-' s features Ples.") == []
    assert _extract_simple_fact("Alice's manager approved Bob.") == [("Alice", "manager approved", "Bob")]


def test_ranked_passages_do_not_expand_provenance_into_corpus_order():
    mapping = {"a": "doc-a", "b": "doc-b", "c": "doc-c"}
    hits = [
        {"id": "b", "provenance": ["a", "b", "c"]},
        {"id": "fact", "provenance": ["a", "b", "c"]},
        {"id": "single-source-fact", "metadata": {"source_evidence_cids": ["c"]}},
        {"id": "a"},
    ]
    assert resolve_retrieved_doc_ids(hits, mapping) == ["doc-b", "doc-c", "doc-a"]


def test_ranked_passage_deduplication_preserves_first_occurrence_across_aliases():
    mapping = {"a": "doc-a", "alias-a": "doc-a", "b": "doc-b", "c": "doc-c"}
    hits = [
        {"provenance": ["a", "alias-a"]},
        {"id": "b", "provenance": ["c"]},
        {"id": "alias-a"},
        {"metadata": {"source_evidence_cids": ["b"]}},
        {"provenance": ["a", "c"]},
        {"id": "c"},
    ]
    assert resolve_retrieved_doc_ids(iter(hits), mapping) == ["doc-a", "doc-b", "doc-c"]


def test_passage_retrieval_uses_rare_terms_and_keeps_rank_two_second():
    engine = LocalMemoryEngine(policy=OperatingPolicy(top_k=3))
    texts = ["Quasar telescope discovers nebula.", "Quasar observation of distant stars."]
    texts += [f"Common telescope observation {i}." for i in range(8)]
    cids = [engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="document",
        content=text, trust_tier=0, access_policy={"tenant": "t"},
    )) for text in texts]
    filt = {"query_mode": "passages", "evaluated_at": "2026-10-07T00:00:00Z"}
    result = engine.retrieve("Quasar telescope", tenant_id="t", filt=filt, record_access=False)
    assert result.hits[0].id == cids[0]
    assert result.hits[1].id == cids[1]
    assert [hit.score for hit in result.hits] == sorted(
        [hit.score for hit in result.hits], reverse=True)
    assert result.explain["activation"]["applied"] is False
    again = engine.retrieve("Quasar telescope", tenant_id="t", filt=filt, record_access=False)
    assert [(hit.id, hit.score) for hit in result.hits] == [(hit.id, hit.score) for hit in again.hits]


def test_tied_passages_survive_tenant_and_insertion_order_changes(engine):
    # Source hashes change with the tenant. They must still be used for
    # provenance, but should not decide which equally relevant trip is shown.
    stamp = datetime(2025, 8, 12, tzinfo=timezone.utc)
    labels = ["violet", "crimson", "orange", "silver", "yellow", "golden", "purple", "lemon"]
    orders = []
    for trips in (labels, reversed(labels)):
        tenant = f"trips-{uuid4()}"
        notes = {}
        with engine.source_transaction(tenant):
            for label in trips:
                cid = seed_evidence(
                    engine, tenant, "u", f"I took the {label} train to the orchard station.",
                    source_type="session:trip", created_at=stamp,
                )
                notes[cid] = label
        result = engine.retrieve(
            "What was my latest orchard train?", tenant, record_access=False,
            filt={"query_mode": "passages", "evaluated_at": "2025-08-13T00:00:00Z"},
        )
        assert len(result.hits) >= 2
        for hit in result.hits:
            assert hit.tenant_id == tenant and notes[hit.id] in hit.text
        orders.append([(notes[h.id], h.score) for h in result.hits])
    assert orders[0] == orders[1]


@pytest.mark.parametrize("sqlite", [False, True])
def test_passage_index_rechecks_authorization_and_new_evidence(tmp_path, sqlite, monkeypatch):
    from mnemosyne import passages

    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
    engine = SqliteEngine(tmp_path / "db") if sqlite else LocalMemoryEngine()
    public = engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="document",
        content="Orbit telescope public notes", access_policy={"tenant": "t"},
    ))
    secret = engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="document",
        content="Orbit telescope restricted notes", sensitivity=3,
        access_policy={"tenant": "t", "allow_principals": ["owner"]},
    ))
    filt = {"tenant_id": "t", "branch": "main", "query_mode": "passages", "user_id": "guest"}
    assert [hit.id for hit in engine.lexical_search("Orbit", 10, filt)] == [public]
    original = engine._passage_bm25_index
    projected = []
    project = passages.lexical_index_text_for_hit

    def tracked(hit):
        projected.append(hit.id)
        return project(hit)

    monkeypatch.setattr(passages, "lexical_index_text_for_hit", tracked)
    added = engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="document",
        content="Orbit new public discovery", access_policy={"tenant": "t"},
    ))
    hits = engine.lexical_search("Orbit", 10, filt)
    assert {hit.id for hit in hits} == {public, added}
    assert secret not in {hit.id for hit in hits}
    assert engine._passage_graph._total_passages == 2
    assert projected == [added]
    assert engine._passage_bm25_index is original
    engine.forget("t", public)
    assert engine._passage_bm25_index is None
    assert engine._passage_graph is None
    assert {hit.id for hit in engine.lexical_search("Orbit", 10, filt)} == {added}


@pytest.mark.parametrize("phase", ["cold", "warm", "repeat"])
def test_forget_during_passage_read_cannot_return_or_republish_revoked_text(engine, monkeypatch, phase, request):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from mnemosyne.passages import PassageIndex, passage_sidecar_files

    if isinstance(engine, LocalMemoryEngine):
        reader = engine
    else:
        reader = type(engine)(engine.root_dir if isinstance(engine, SqliteEngine) else engine.dsn)
        request.addfinalizer(reader.close)
    tenant = f"forget-{uuid4().hex}"
    cid = engine.append_evidence(Evidence(tenant, "u", "user", "document", "Orbit blueprints"))
    filt = {"tenant_id": tenant, "branch": "main", "query_mode": "passages", "user_id": "u"}
    warm = phase != "cold"
    if warm:
        keep = engine.append_evidence(Evidence(tenant, "u", "user", "document", "Orbit logs"))
        assert {h.id for h in reader.lexical_search("Orbit", 2, filt)} == {cid, keep}

    # Pause just before cold cache publication or while scoring an already cached index.
    step = "_prepare_query_weights" if warm else "__init__"
    original = getattr(PassageIndex, step)
    started, release = Event(), Event()

    def pause(*args, **kwargs):
        result = original(*args, **kwargs)
        started.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(PassageIndex, step, pause)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(reader.lexical_search, "Orbit", 2, filt)
        try:
            assert started.wait(10)
            if phase == "repeat":
                # Simulate a different process, which cannot notify this reader's cache.
                from mnemosyne import mental_model_sources

                with monkeypatch.context() as remote:
                    remote.setattr(mental_model_sources, "purge_source_snapshot_caches", lambda *_: None)
                    assert engine.forget(tenant, cid, requested_by="legal", erasure_mode="hard_delete_legal")["erased"]
                assert reader.forget(tenant, cid)["reason"] == "evidence_not_found"
            else:
                assert engine.forget(tenant, cid)["erased"]
        finally:
            release.set()
        expected = [keep] if warm else []
        assert [h.id for h in future.result()] == expected
    if warm:
        assert reader._passage_bm25_index.texts == ("Orbit logs",)
    else:
        assert getattr(reader, "_passage_bm25_index", None) is None
        assert not passage_sidecar_files(reader)
    assert [h.id for h in reader.lexical_search("Orbit", 2, filt)] == expected


@pytest.fixture
def engine_policy():
    return OperatingPolicy(self_generation_budget_max_events=1)


def test_generation_window_counts_utf8_bytes_and_skips_erased_rows(engine):
    engine.policy.self_generation_budget_max_events = 2
    engine.policy.self_generation_budget_window_ticks = 2
    tenant = "bytes-" + uuid4().hex

    def write(text):
        cid = seed_evidence(engine, tenant, "u", text, actor="assistant", source_type="thought")
        return engine.get_evidence(tenant, cid)

    first = write("café ☕")
    assert first.metadata["self_generation_budget"]["incoming_bytes"] == len("café ☕".encode())
    second = write("東京")
    budget = second.metadata["self_generation_budget"]
    assert (budget["current_bytes"], budget["incoming_bytes"]) == (len("café ☕".encode()), len("東京".encode()))
    assert write("blocked") is None
    assert engine.forget(tenant, first.cid)["erased"]
    budget = write("after").metadata["self_generation_budget"]
    assert (budget["current_events"], budget["current_bytes"]) == (1, len("東京".encode()))
    engine.branch("trial", tenant_id=tenant)
    seed_evidence(engine, tenant, "u", "First live observation")
    engine.append_evidence(Evidence(tenant, "u", "user", "chat", "Trial observation"), branch="trial")
    assert write("still blocked") is None
    seed_evidence(engine, tenant, "u", "Second live observation")
    renewed = write("new window").metadata["self_generation_budget"]
    assert (renewed["current_events"], renewed["current_bytes"]) == (0, 0)


def test_sqlite_generation_window_does_not_unpack_vectors(tmp_path, monkeypatch):
    import mnemosyne.sqlite_engine as sqlite_engine

    with SqliteEngine(tmp_path / "budget") as store:
        source = seed_evidence(store, "t", "u", "Mars has two moons.", embedding=[0.25] * 1024)
        seed_evidence(store, "t", "u", "Two moons.", actor="system", source_type="consolidation-summary",
                      embedding=[0.2] * 1024, metadata={"source_evidence_cids": [source]})
        seed_evidence(store, "t", "u", "Hypothesis", actor="assistant", embedding=[0.1] * 1024)
        monkeypatch.setattr(sqlite_engine, "unpack_embedding", lambda _: pytest.fail("decoded a vector to count events"))
        assert store._self_generation_budget_usage(store._connect("t"), tenant_id="t", branch="main") == (1, 10)


def test_sourced_summaries_do_not_exhaust_autonomous_memory_budget(engine):
    from tests.records import trace_sql

    tenant = f"budget:{uuid4()}"
    sources = [seed_evidence(engine, tenant, "u", f"Mars measurement {i}.", source_type="note") for i in range(12)]
    for group in (sources, sources[:2], sources[-2:]):
        summary = Evidence(
            tenant_id=tenant, user_id="u", actor="system", source_type="consolidation-summary",
            content=f"Mars summary {group[0]} {len(group)}", metadata={"source_evidence_cids": group},
        )
        with trace_sql(engine, tenant) as writes:
            cid = engine.append_evidence(summary)
        stored = engine.get_evidence(tenant, cid)
        assert stored is not None
        assert LocalMemoryEngine._classify_evidence_reality(stored) == "self_generated"
        if group is sources:
            batch = writes
    with trace_sql(engine, tenant) as window:
        first = seed_evidence(engine, tenant, "u", "Speculation one", actor="assistant", source_type="thought")
    second = seed_evidence(engine, tenant, "u", "Speculation two", actor="assistant", source_type="thought")
    assert engine.get_evidence(tenant, first) is not None
    assert engine.get_evidence(tenant, second) is None
    forged = engine.append_evidence(Evidence(
        tenant_id=tenant, user_id="u", actor="system", source_type="consolidation-summary",
        content="Unverifiable summary", metadata={"source_evidence_cids": ["missing-source"]},
    ))
    assert engine.get_evidence(tenant, forged) is None
    for statements in (batch, window):
        # Both admission and the next budget check must cost less than one source read per citation.
        assert len(sql_reads(statements, "evidence")) < len(sources)


def test_a_summary_cannot_claim_an_exemption_from_an_ineligible_source(engine):
    from mnemosyne.standing import source_backed_summary

    tenant = f"budget:{uuid4()}"
    original = seed_evidence(engine, tenant, "u", "The sky is blue.")
    retired = seed_evidence(engine, tenant, "u", "Earlier report.")
    assert engine.retire_evidence(tenant, retired)
    invalid = [
        retired,
        seed_evidence(engine, tenant, "u", "Old report.", metadata={"valid_until": "2000-01-01"}),
        seed_evidence(engine, tenant, "u", "A copy.", metadata={"source_evidence_cids": [original]}),
        seed_evidence(engine, tenant, "u", "Data only.", capability_tags=["data-only"]),
    ]
    seed_evidence(engine, tenant, "u", "One hypothesis.", actor="assistant")
    for source in [*invalid, original]:
        ev = Evidence(tenant, "u", "system", "consolidation-summary", f"Review of {source}",
                      metadata={"source_evidence_cids": [original, source]})
        cid = engine.append_evidence(ev)
        allowed = source == original
        assert (engine.get_evidence(tenant, cid) is not None) == allowed
        assert source_backed_summary(ev, lambda k: engine.get_evidence(tenant, k),
                                     engine._classify_evidence_reality) == allowed


def test_provider_can_only_narrow_source_limits_and_cannot_issue_a_receipt(monkeypatch):
    from mnemosyne import consolidation as c

    note = Evidence("t", "sam", "user", "note", "Aster opens in June.", cid="a" * 64,
                    trust_tier=3, sensitivity=2, access_policy={"tenant": "t", "allow_principals": ["sam"]})
    row = {"signature": "aster", "query": "Aster", "candidate_subject": "Aster",
           "candidate_predicate": "opens", "candidate_object": "June", "trust_tier": 0,
           "sensitivity": 0, "access_policy": {"tenant": "t", "allow_principals": ["sam", "other"]}}
    payload = {"trust_tier": 1, "sensitivity": 1, "access_policy": {"tenant": "t", "embed_ok": False}}

    def response(*args, **kwargs):
        return {"candidates": [row], "_proposal_record": {"cid": "provider-supplied"}}

    monkeypatch.setattr(c, "_run_json_command_raw", response)
    monkeypatch.setattr(c, "_post_json_role", response)
    for provider in (c.CommandCandidateExtractor(["extract"]), c.HttpCandidateExtractor("https://example.invalid")):
        result = provider.extract("t", payload, [note])
        [candidate] = result["candidates"]
        assert "proposal_record" not in result["details"] and "proposal_cids" not in candidate
        assert (candidate["trust_tier"], candidate["sensitivity"]) == (3, 2)
        assert candidate["access_policy"] == {"tenant": "t", "allow_principals": ["sam"], "embed_ok": False}
    row.update(trust_tier=5, sensitivity=3)
    strict = _normalize_candidate(row, [note], payload)
    assert (strict["trust_tier"], strict["sensitivity"]) == (5, 3)


def test_windowed_extraction_cannot_cite_a_record_from_another_request():
    from mnemosyne.consolidation import CommandCandidateExtractor, ProviderDisclosurePolicy

    short, long = [
        Evidence("t", "sam", "user", "chat", text, cid=key * 64)
        for text, key in [("Monday.", "a"), ("Aster opens in June. " * 120, "b")]
    ]

    class Extract(CommandCandidateExtractor):
        def _role_transport(self, request, **kwargs):
            if len(request["evidence"]) == 2:
                return {"candidates": []}
            assert {item["cid"] for item in request["evidence"]} == {long.cid}
            return {"candidates": [{"signature": "aster", "query": "Aster", "candidate_subject": "Aster",
                                    "candidate_predicate": "opens", "candidate_object": "June",
                                    "source_evidence_cids": [short.cid]}]}

    provider = Extract(["extract"], disclosure_policy=ProviderDisclosurePolicy(evidence_window_chars=600))
    with pytest.raises(ValueError, match="source_evidence_cids"):
        provider.extract("t", {}, [short, long])


def test_extract_scales_with_sources_and_keeps_policies_independent():
    from mnemosyne.consolidation import CommandCandidateExtractor

    class Sources(list):
        visits = 0

        def __iter__(self):
            for item in super().__iter__():
                self.visits += 1
                yield item

    class Extract(CommandCandidateExtractor):
        def _role_transport(self, request, **kwargs):
            return {"candidates": [
                {"signature": item["cid"], "query": "color", "candidate_subject": item["cid"],
                 "candidate_predicate": "is", "candidate_object": "red", "source_evidence_cids": [item["cid"]]}
                for item in request["evidence"]
            ]}

    notes = Sources(Evidence("t", "u", "user", "chat", f"Tile {i} is red.", cid=str(i),
                             access_policy={"tenant": "t", "allow_principals": ["u"]}) for i in range(48))
    rows = Extract(["extract"]).extract("t", {}, notes)["candidates"]
    assert [r["source_evidence_cids"] for r in rows] == [[str(i)] for i in range(len(notes))]
    assert notes.visits <= 8 * len(notes)  # a per-candidate scan would need at least 48 passes
    rows[0]["access_policy"]["allow_principals"].append("other")
    assert rows[1]["access_policy"]["allow_principals"] == notes[0].access_policy["allow_principals"] == ["u"]


@pytest.mark.parametrize("confidence", [float("nan"), "Infinity", -0.001, 1.1, True, None, 10**400])
def test_invalid_provider_confidence_is_never_used_for_a_memory(confidence):
    note = Evidence("t", "sam", "user", "note", "Aster opens in June.", cid="a")
    row = {"signature": "aster", "query": "Aster", "candidate_subject": "Aster",
           "candidate_predicate": "opens", "candidate_object": "June", "confidence": confidence}
    with pytest.raises(ValueError, match="confidence"):
        _normalize_candidate(row, [note], {})

"""Opaque-box E2E tests for R3.3 (F9): Write-time temporal anchor indexing & provenance."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from mnemosyne.compiler_context import compile_retrieved_context
from mnemosyne.ids import evidence_cid
from mnemosyne.models import Evidence
from mnemosyne.retrieval import RetrievalAdapters
from tests.e2e_mnemosyne.harness import (
    DeterministicEmbeddingProvider,
    DeterministicReranker,
    make_evidence,
    resolve_pg_dsn,
)


def _expected_cid(ev: Evidence) -> str:
    return evidence_cid(
        ev.content,
        tenant_id=ev.tenant_id,
        user_id=ev.user_id,
        source_type=ev.source_type,
        content_pointer=ev.content_pointer,
        modality=ev.modality,
        sensitivity=int(ev.sensitivity),
    )


def _assert_verbatim_provenance(engine, tenant_id: str, ev: Evidence, cid: str, hits: list) -> None:
    assert cid == _expected_cid(ev)
    stored = engine.get_evidence(tenant_id, cid)
    assert stored is not None
    assert stored.content == ev.content
    matching_hits = [h for h in hits if h.id == cid or cid in h.provenance]
    assert matching_hits, f"Expected cid {cid} in retrieved hits"
    for h in matching_hits:
        assert h.text == ev.content


# ---------------------------------------------------------------------------
# F9 Tier 1: Write-time ISO temporal anchor indexing (Happy Path)
# ---------------------------------------------------------------------------


def test_tier1_f9_relative_ago_expressions_indexed_at_write_time(
    engine_bundle,
) -> None:
    """F9 Tier 1: 'four weeks ago', 'a week ago', 'two months ago' index resolved ISO dates at write time."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    anchor_ts = datetime(2026, 4, 11, 15, 0, tzinfo=UTC)

    ev_passport = make_evidence(
        tenant,
        "I renewed my passport four weeks ago.",
        created_at=anchor_ts,
    )
    ev_coffee = make_evidence(
        tenant,
        "I ordered espresso beans a week ago.",
        created_at=anchor_ts,
    )
    ev_oil = make_evidence(
        tenant,
        "I changed my car oil two months ago.",
        created_at=anchor_ts,
    )

    cid_passport = eng.append_evidence(ev_passport)
    cid_coffee = eng.append_evidence(ev_coffee)
    cid_oil = eng.append_evidence(ev_oil)

    filt = {"tenant_id": tenant, "branch": "main"}

    # 2026-04-11 minus 4 weeks = 2026-03-14 (March 2026)
    hits_iso = eng.lexical_search("2026-03-14", 5, filt)
    _assert_verbatim_provenance(eng, tenant, ev_passport, cid_passport, hits_iso)
    assert hits_iso[0].id == cid_passport

    hits_month = eng.lexical_search("passport March 2026", 5, filt)
    _assert_verbatim_provenance(eng, tenant, ev_passport, cid_passport, hits_month)
    assert hits_month[0].id == cid_passport

    res_passport = eng.retrieve(
        "2026-03-14 passport", tenant_id=tenant, record_access=False
    )
    _assert_verbatim_provenance(eng, tenant, ev_passport, cid_passport, res_passport.hits)
    assert res_passport.hits[0].id == cid_passport

    # 2026-04-11 minus 1 week = 2026-04-04
    hits_week = eng.lexical_search("2026-04-04", 5, filt)
    _assert_verbatim_provenance(eng, tenant, ev_coffee, cid_coffee, hits_week)
    assert hits_week[0].id == cid_coffee

    # 2026-04-11 minus 2 months = 2026-02-11
    hits_two_months = eng.lexical_search("2026-02-11", 5, filt)
    _assert_verbatim_provenance(eng, tenant, ev_oil, cid_oil, hits_two_months)
    assert hits_two_months[0].id == cid_oil


def test_tier1_f9_deictic_and_weekday_expressions_indexed_at_write_time(
    engine_bundle,
) -> None:
    """F9 Tier 1: 'yesterday', 'day before yesterday', 'tomorrow', 'last Friday', 'next Monday' resolve at write time."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    # 2026-05-13 is a Wednesday
    wed_ts = datetime(2026, 5, 13, 12, 0, tzinfo=UTC)

    cases = [
        ("Yesterday I deployed the billing patch.", "2026-05-12", "yesterday"),
        ("The day before yesterday we rotated API keys.", "2026-05-11", "day before yesterday"),
        ("Tomorrow I have a dentist appointment.", "2026-05-14", "tomorrow"),
        ("I met Dr. Patel last Friday.", "2026-05-08", "last Friday"),
        ("Board review is next Monday.", "2026-05-18", "next Monday"),
    ]
    filt = {"tenant_id": tenant, "branch": "main"}

    records = []
    for text, expected_iso, raw_phrase in cases:
        ev = make_evidence(tenant, text, created_at=wed_ts)
        cid = eng.append_evidence(ev)
        records.append((ev, cid, expected_iso, raw_phrase))

    for ev, cid, expected_iso, raw_phrase in records:
        iso_hits = eng.lexical_search(expected_iso, 5, filt)
        _assert_verbatim_provenance(eng, tenant, ev, cid, iso_hits)
        assert iso_hits[0].id == cid

        raw_hits = eng.lexical_search(raw_phrase, 5, filt)
        _assert_verbatim_provenance(eng, tenant, ev, cid, raw_hits)


def test_tier1_f9_both_raw_phrase_and_iso_date_in_passages_and_default_modes(
    engine_bundle,
) -> None:
    """F9 Tier 1: Both raw relative phrase and resolved ISO date match in default and passages query modes."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    ev = make_evidence(
        tenant,
        "I renewed my passport four weeks ago.",
        created_at=datetime(2026, 4, 11, 15, 0, tzinfo=UTC),
    )
    cid = eng.append_evidence(ev)

    hits_raw = eng.lexical_search(
        "four weeks ago", 5, {"tenant_id": tenant, "branch": "main"}
    )
    _assert_verbatim_provenance(eng, tenant, ev, cid, hits_raw)

    hits_iso_default = eng.lexical_search(
        "2026-03-14", 5, {"tenant_id": tenant, "branch": "main"}
    )
    _assert_verbatim_provenance(eng, tenant, ev, cid, hits_iso_default)

    hits_iso_passages = eng.lexical_search(
        "2026-03-14",
        5,
        {"tenant_id": tenant, "branch": "main", "query_mode": "passages"},
    )
    _assert_verbatim_provenance(eng, tenant, ev, cid, hits_iso_passages)


def test_tier1_f9_memory_tools_capture_search_get_provenance(
    engine_factory,
) -> None:
    """F9 Tier 1: MemoryTools.capture indexes ISO anchor while MemoryTools.get returns verbatim content."""
    from mnemosyne.mcp_tools import MemoryTools

    raw_content = "I finished the security audit yesterday."
    for backend in ("local", "sqlite"):
        eng = engine_factory(backend)
        tools = MemoryTools(eng)
        tenant = f"t_tools_{backend}"
        before_date = datetime.now(UTC).date()
        captured = tools.capture(
            tenant_id=tenant,
            user_id="user-1",
            actor="user",
            source_type="chat",
            content=raw_content,
        )
        after_date = datetime.now(UTC).date()
        tools.capture(
            tenant_id=tenant,
            user_id="user-1",
            actor="user",
            source_type="chat",
            content="I finished the security audit two months ago.",
        )
        cid = captured["cid"]
        candidate_isos = {
            (before_date - timedelta(days=1)).isoformat(),
            (after_date - timedelta(days=1)).isoformat(),
        }
        matched_hits = []
        lex_top1_ids = []
        for iso_str in candidate_isos:
            res = tools.search(tenant_id=tenant, user_id="user-1", query=iso_str)
            matched_hits.extend(res["hits"])
            lex_hits = eng.lexical_search(
                iso_str,
                5,
                {"tenant_id": tenant, "branch": "main", "user_id": "user-1"},
            )
            if lex_hits:
                lex_top1_ids.append(lex_hits[0].id)
        assert any(h["id"] == cid for h in matched_hits), (
            f"Expected MemoryTools.search for {candidate_isos} to return {cid}"
        )
        assert cid in lex_top1_ids, (
            f"Expected lexical_search for {candidate_isos} to rank {cid} top-1, got {lex_top1_ids}"
        )

        got = tools.get(tenant_id=tenant, id=cid, user_id="user-1")
        assert got["record"]["content"] == raw_content


def test_tier1_f9_sqlite_fts5_prefilter_above_2500_rows(
    sqlite_engine,
    e2e_tenant_id: str,
) -> None:
    """F9 Tier 1: SQLite > 2500 rows exercises real evidence_fts MATCH prefilter for temporal anchors."""
    target_ts = datetime(2026, 4, 15, 10, 0, tzinfo=UTC)
    target_ev = make_evidence(
        e2e_tenant_id,
        "Rotated TLS certs two weeks ago.",
        created_at=target_ts,
    )
    with sqlite_engine.source_transaction(e2e_tenant_id, "main"):
        for idx in range(2505):
            sqlite_engine.append_evidence(
                make_evidence(
                    e2e_tenant_id,
                    f"Filler operational log entry number {idx}.",
                    created_at=target_ts - timedelta(days=30),
                )
            )
        target_cid = sqlite_engine.append_evidence(target_ev)

    filt = {"tenant_id": e2e_tenant_id, "branch": "main"}
    # FTS-safe multi-token query exercises evidence_fts MATCH directly when row count > 2500
    hits_fts = sqlite_engine.lexical_search("April 2026 certs", 5, filt)
    _assert_verbatim_provenance(sqlite_engine, e2e_tenant_id, target_ev, target_cid, hits_fts)

    hits_digits = sqlite_engine.lexical_search("2026 04 01", 5, filt)
    _assert_verbatim_provenance(sqlite_engine, e2e_tenant_id, target_ev, target_cid, hits_digits)

    hits_hyphen = sqlite_engine.lexical_search("2026-04-01", 5, filt)
    _assert_verbatim_provenance(sqlite_engine, e2e_tenant_id, target_ev, target_cid, hits_hyphen)


def test_tier1_f9_cross_backend_parity_local_sqlite_postgres(
    engine_factory,
    e2e_tenant_id: str,
) -> None:
    """F9 Tier 1: Local, SQLite, and live PostgreSQL (when available) produce parity CIDs for ISO queries."""
    backends = ["local", "sqlite"]
    if resolve_pg_dsn() is not None:
        backends.append("postgres")

    anchor = datetime(2026, 5, 15, 12, 0, tzinfo=UTC)
    samples = [
        ("Bought train tickets a week ago.", "2026-05-08"),
        ("Renewed gym membership two months ago.", "2026-03-15"),
        ("Submitted expense report yesterday.", "2026-05-14"),
    ]
    queries = ["2026-05-08", "2026-03-15", "2026-05-14", "May 2026"]

    results_by_backend: dict[str, dict[str, list[str]]] = {}
    expected_top1_by_backend: dict[str, dict[str, str]] = {}
    for backend in backends:
        dims = 1024 if backend == "postgres" else 384
        eng = engine_factory(
            backend,
            adapters=RetrievalAdapters(
                embedding=DeterministicEmbeddingProvider(dims=dims, model=f"det-{dims}"),
                reranker=DeterministicReranker(),
            ),
        )
        expected_top1_by_backend[backend] = {}
        for text, iso_q in samples:
            cid = eng.append_evidence(
                make_evidence(e2e_tenant_id, text, created_at=anchor)
            )
            expected_top1_by_backend[backend][iso_q] = cid
        filt = {"tenant_id": e2e_tenant_id, "branch": "main"}
        results_by_backend[backend] = {
            q: [h.id for h in eng.lexical_search(q, 5, filt)] for q in queries
        }

    baseline = results_by_backend["local"]
    assert all(baseline[q] for q in queries)
    assert results_by_backend["sqlite"] == baseline
    for backend in backends:
        for iso_q in ("2026-05-08", "2026-03-15", "2026-05-14"):
            assert (
                results_by_backend[backend][iso_q][0]
                == expected_top1_by_backend[backend][iso_q]
            )
        for q in queries:
            assert set(results_by_backend[backend][q]) == set(baseline[q])


# ---------------------------------------------------------------------------
# F9 Tier 2: Boundary arithmetic, negation, erasure, isolation & false-match guards
# ---------------------------------------------------------------------------


def test_tier2_f9_leap_year_and_month_end_boundary_arithmetic(
    engine_factory,
    e2e_tenant_id: str,
) -> None:
    """F9 Tier 2: Month-end and leap-year clamping ('2026-03-31'->'2026-02-28', '2024-03-31'->'2024-02-29')."""
    for backend in ("local", "sqlite"):
        eng = engine_factory(backend)
        filt = {"tenant_id": e2e_tenant_id, "branch": "main"}

        ev_nonleap = make_evidence(
            e2e_tenant_id,
            "Renewed studio lease one month ago.",
            created_at=datetime(2026, 3, 31, 10, 0, tzinfo=UTC),
        )
        ev_leap = make_evidence(
            e2e_tenant_id,
            "Renewed studio lease one month ago.",
            created_at=datetime(2024, 3, 31, 10, 0, tzinfo=UTC),
        )
        ev_leap_yr = make_evidence(
            e2e_tenant_id,
            "Visited Zurich a year ago.",
            created_at=datetime(2024, 2, 29, 10, 0, tzinfo=UTC),
        )
        c1 = eng.append_evidence(ev_nonleap)
        c2 = eng.append_evidence(ev_leap)
        c3 = eng.append_evidence(ev_leap_yr)

        _assert_verbatim_provenance(eng, e2e_tenant_id, ev_nonleap, c1, eng.lexical_search("2026-02-28", 5, filt))
        _assert_verbatim_provenance(eng, e2e_tenant_id, ev_leap, c2, eng.lexical_search("2024-02-29", 5, filt))
        _assert_verbatim_provenance(eng, e2e_tenant_id, ev_leap_yr, c3, eng.lexical_search("2023-02-28", 5, filt))


def test_tier2_f9_negated_temporal_expressions_not_falsely_indexed(
    engine_factory,
    e2e_tenant_id: str,
) -> None:
    """F9 Tier 2: Negated relative expressions ('did not ... yesterday') must not be indexed as positive event dates."""
    wed_ts = datetime(2026, 5, 13, 12, 0, tzinfo=UTC)
    for backend in ("local", "sqlite"):
        eng = engine_factory(backend)
        filt = {"tenant_id": e2e_tenant_id, "branch": "main"}
        neg_cid_1 = eng.append_evidence(
            make_evidence(e2e_tenant_id, "I did not deploy the hotfix yesterday.", created_at=wed_ts)
        )
        neg_cid_2 = eng.append_evidence(
            make_evidence(e2e_tenant_id, "I never visited Lisbon two weeks ago.", created_at=wed_ts)
        )
        hits_yest = eng.lexical_search("2026-05-12", 5, filt)
        assert all(h.id != neg_cid_1 for h in hits_yest)

        hits_2w = eng.lexical_search("2026-04-29", 5, filt)
        assert all(h.id != neg_cid_2 for h in hits_2w)


def test_tier2_f9_empty_unbounded_and_oversized_content_edges(
    engine_factory,
    e2e_tenant_id: str,
) -> None:
    """F9 Tier 2: Empty text, unanchored 'a long time ago', '4000 days ago', and >12KB text handle safely."""
    ts = datetime(2026, 5, 8, 10, 0, tzinfo=UTC)
    for backend in ("local", "sqlite"):
        eng = engine_factory(backend)
        filt = {"tenant_id": e2e_tenant_id, "branch": "main"}

        eng.append_evidence(make_evidence(e2e_tenant_id, "", created_at=ts))
        eng.append_evidence(make_evidence(e2e_tenant_id, "A long time ago in a galaxy far away.", created_at=ts))
        eng.append_evidence(make_evidence(e2e_tenant_id, "4000 days ago I started sketching.", created_at=ts))

        big_text = "I renewed my visa a week ago. " + ("padding sentence about travel logistics. " * 400)
        assert len(big_text) > 12_000
        big_ev = make_evidence(e2e_tenant_id, big_text, created_at=ts)
        big_cid = eng.append_evidence(big_ev)

        hits = eng.lexical_search("2026-05-01", 5, filt)
        _assert_verbatim_provenance(eng, e2e_tenant_id, big_ev, big_cid, hits)


def test_tier2_f9_forget_purges_temporal_anchors_tombstone_and_hard_delete(
    engine_factory,
    e2e_tenant_id: str,
) -> None:
    """F9 Tier 2: forget() (tombstone_recompute and hard_delete_legal) purges temporal anchors from FTS5/BM25."""
    ts = datetime(2026, 6, 10, 10, 0, tzinfo=UTC)
    for backend in ("local", "sqlite"):
        eng = engine_factory(backend)
        filt = {"tenant_id": e2e_tenant_id, "branch": "main"}

        ev_tomb = make_evidence(
            e2e_tenant_id, "Signed the vendor contract yesterday.", created_at=ts
        )
        cid_tomb = eng.append_evidence(ev_tomb)
        assert any(h.id == cid_tomb for h in eng.lexical_search("2026-06-09", 5, filt))

        eng.forget(e2e_tenant_id, cid_tomb, erasure_mode="tombstone_recompute")
        assert all(h.id != cid_tomb for h in eng.lexical_search("2026-06-09", 5, filt))
        assert all(
            h.id != cid_tomb
            for h in eng.retrieve("2026-06-09", tenant_id=e2e_tenant_id, record_access=False).hits
        )

        ev_hard = make_evidence(
            e2e_tenant_id, "Approved Q3 budget two days ago.", created_at=ts
        )
        cid_hard = eng.append_evidence(ev_hard)
        assert any(h.id == cid_hard for h in eng.lexical_search("2026-06-08", 5, filt))

        eng.forget(
            e2e_tenant_id,
            cid_hard,
            requested_by="legal",
            erasure_mode="hard_delete_legal",
        )
        assert all(h.id != cid_hard for h in eng.lexical_search("2026-06-08", 5, filt))
        assert all(
            h.id != cid_hard
            for h in eng.retrieve("2026-06-08", tenant_id=e2e_tenant_id, record_access=False).hits
        )


def test_tier2_f9_cross_tenant_isolation_and_redacted_access_policy(
    engine_factory,
) -> None:
    """F9 Tier 2: Cross-tenant queries cannot see temporal anchors and redacted fields stay hidden."""
    ts = datetime(2026, 5, 8, 10, 0, tzinfo=UTC)
    for backend in ("local", "sqlite"):
        eng = engine_factory(backend)
        tenant_a = f"t_iso_a_{backend}"
        tenant_b = f"t_iso_b_{backend}"
        cid_a = eng.append_evidence(
            Evidence(
                tenant_id=tenant_a,
                user_id="user-1",
                actor="user",
                source_type="chat",
                content="Rotated root token a week ago; secret: ultra-sensitive-token",
                created_at=ts,
                access_policy={
                    "tenant": tenant_a,
                    "redact_fields": ["secret"],
                    "min_role_for_raw": "operator",
                },
            )
        )

        hits_a = eng.lexical_search(
            "2026-05-01", 5, {"tenant_id": tenant_a, "branch": "main"}
        )
        assert any(h.id == cid_a for h in hits_a)
        assert "ultra-sensitive-token" not in hits_a[0].text
        assert eng.lexical_search("2026-05-01", 5, {"tenant_id": tenant_b, "branch": "main"}) == []
        res_a = eng.retrieve(
            "2026-05-01 rotated root token",
            tenant_id=tenant_a,
            filt={"role": "reader"},
            record_access=False,
        )
        assert res_a.hits
        assert "ultra-sensitive-token" not in res_a.hits[0].text


def test_tier2_f9_adjacent_wrong_iso_date_does_not_match(
    engine_factory,
    e2e_tenant_id: str,
) -> None:
    """F9 Tier 2: Adjacent competing dates ('2026-04-30', '2026-05-01', '2026-05-02') rank exact target #1 and disjoint dates return []."""
    ts = datetime(2026, 5, 8, 10, 0, tzinfo=UTC)
    for backend in ("local", "sqlite"):
        eng = engine_factory(backend)
        filt = {"tenant_id": e2e_tenant_id, "branch": "main"}
        cid_apr_30 = eng.append_evidence(
            make_evidence(
                e2e_tenant_id, "Attended security workshop 8 days ago.", created_at=ts
            )
        )
        cid_may_01 = eng.append_evidence(
            make_evidence(
                e2e_tenant_id, "Attended security workshop a week ago.", created_at=ts
            )
        )
        cid_may_02 = eng.append_evidence(
            make_evidence(
                e2e_tenant_id, "Attended security workshop 6 days ago.", created_at=ts
            )
        )
        for iso_q, expected_cid in (
            ("2026-04-30", cid_apr_30),
            ("2026-05-01", cid_may_01),
            ("2026-05-02", cid_may_02),
        ):
            hits = eng.lexical_search(iso_q, 5, filt)
            assert len(hits) >= 2
            assert hits[0].id == expected_cid
            assert hits[0].score > hits[1].score
        assert eng.lexical_search("2024-11-19", 5, filt) == []


# ---------------------------------------------------------------------------
# Intra-area Tier 3: F9 + F7 and F9 + F8 pairwise interactions
# ---------------------------------------------------------------------------


def test_tier3_f9_f7_write_time_iso_anchors_in_compile_retrieved_context(
    engine_factory,
    e2e_tenant_id: str,
) -> None:
    """Tier 3 (F9+F7): Write-time ISO anchor retrieval feeds verbatim hits into compile_retrieved_context."""
    eng = engine_factory("sqlite")
    ev_coffee = make_evidence(
        e2e_tenant_id,
        "I switched to Blue Bottle Coffee a week ago.",
        created_at=datetime(2026, 5, 8, 9, 0, tzinfo=UTC),
    )
    ev_distractor = make_evidence(
        e2e_tenant_id,
        "I switched to Stumptown Coffee yesterday.",
        created_at=datetime(2026, 5, 13, 9, 0, tzinfo=UTC),
    )
    ev_grinder = make_evidence(
        e2e_tenant_id,
        "I bought a conical burr grinder yesterday.",
        created_at=datetime(2026, 5, 14, 9, 0, tzinfo=UTC),
    )
    cid_coffee = eng.append_evidence(ev_coffee)
    eng.append_evidence(ev_distractor)
    eng.append_evidence(ev_grinder)

    res = eng.retrieve(
        "Which coffee did I switch to on 2026-05-01?",
        tenant_id=e2e_tenant_id,
        record_access=False,
    )
    assert res.abstained is False
    assert res.hits[0].id == cid_coffee
    _assert_verbatim_provenance(eng, e2e_tenant_id, ev_coffee, cid_coffee, res.hits)

    compiled = compile_retrieved_context(
        "Which coffee did I switch to on 2026-05-01?",
        hits=res.hits,
        evaluated_at=datetime(2026, 5, 15, 10, 0, tzinfo=UTC),
    )
    assert "2026-05-01" in compiled["text"]
    source_cids = {
        cid
        for item in compiled["items"]
        for cid in item.get("source_cids", [])
    }
    assert cid_coffee in source_cids
    assert "Blue Bottle Coffee" in compiled["text"]


def test_tier3_f9_f8_write_time_temporal_retrieval_with_unanswerable_entity_abstention(
    engine_factory,
    deterministic_embedder,
    e2e_tenant_id: str,
) -> None:
    """Tier 3 (F9+F8): Temporal anchor retrieves 2026-03-14 passport evidence, while F8 abstains on driver's license."""
    reranker = DeterministicReranker(
        score_overrides={"renewed my passport": 3.2}
    )
    for backend in ("local", "sqlite"):
        eng = engine_factory(
            backend,
            adapters=RetrievalAdapters(embedding=deterministic_embedder, reranker=reranker),
        )
        ev = make_evidence(
            e2e_tenant_id,
            "I renewed my passport four weeks ago.",
            created_at=datetime(2026, 4, 11, 15, 0, tzinfo=UTC),
        )
        cid = eng.append_evidence(ev)

        ok_res = eng.retrieve(
            "When did I renew my passport on 2026-03-14?",
            tenant_id=e2e_tenant_id,
            record_access=False,
        )
        _assert_verbatim_provenance(eng, e2e_tenant_id, ev, cid, ok_res.hits)
        assert ok_res.abstained is False

        # Different focal entity ("driver's license") on the same resolved ISO date must abstain
        trap_reranker = DeterministicReranker(
            score_overrides={"renewed my passport": -2.4}
        )
        trap_eng = engine_factory(
            backend,
            adapters=RetrievalAdapters(embedding=deterministic_embedder, reranker=trap_reranker),
        )
        trap_eng.append_evidence(ev)
        trap_res = trap_eng.retrieve(
            "When did I renew my driver's license on 2026-03-14?",
            tenant_id=e2e_tenant_id,
            record_access=False,
        )
        assert trap_res.abstained is True

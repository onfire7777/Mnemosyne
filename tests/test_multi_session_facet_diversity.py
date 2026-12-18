from __future__ import annotations

from datetime import UTC, datetime, timedelta

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Hit
from mnemosyne.pipeline import _diversify_facets, _extract_query_facets, _fit_budget, _trim_hit_window
from mnemosyne.text import _tokenize_pure, approx_tokens, tokenize
from tests.records import sample_hit, seed_evidence


def _make_hit(
    id: str,
    text: str,
    score: float = 1.0,
    metadata: dict | None = None,
) -> Hit:
    return sample_hit(id, text, score, tenant_id="test-tenant", trust_tier=0, metadata=metadata or {})


def test_hyphenated_compound_token_expansion() -> None:
    tokens = tokenize("kayak-friendly accessories and state-of-the-art tools")
    assert "kayak-friendly" in tokens
    assert "kayak" in tokens
    assert "friendly" in tokens
    assert "state-of-the-art" in tokens
    assert "state" in tokens
    assert "art" in tokens

    pure = _tokenize_pure("cross-validation")
    assert pure == ["cross-validation", "cross", "validation"]

    # Retrieval matching
    engine = LocalMemoryEngine()
    try:
        e1 = seed_evidence(
            engine, "t1", "u", "I purchased several kayak-friendly components for the spring trip.",
            branch="main", source_type="conversation", metadata={},
        )
        res = engine.retrieve("What kayak components did I purchase?", tenant_id="t1", record_access=False)
        assert len(res.hits) >= 1
        assert res.hits[0].id == e1
    finally:
        engine.close()


def test_counting_requires_evidence_of_ownership():
    engine = LocalMemoryEngine()
    try:
        e1 = seed_evidence(
            engine, "t1", "u", "I ride a motorcycle to work most weekdays.",
            branch="main", source_type="conversation", metadata={},
        )
        # Query uses "vehicles", passage uses "motorcycle": no lexical link (the passage shares
        # only function words with the query), so the relevance floor returns no padding hit.
        res = engine.retrieve("How many vehicles do I own?", tenant_id="t1", record_access=False)
        assert res.abstained and res.hits == []
        direct = engine.retrieve("What do I ride to work most weekdays?", tenant_id="t1", record_access=False)
        assert not direct.abstained and [hit.id for hit in direct.hits] == [e1]
    finally:
        engine.close()


def test_facet_extraction_and_coverage_diversification() -> None:
    query = "Tell me about the hobbies of me, my teammates, and my roommates"
    facets = _extract_query_facets(query)
    assert len(facets) >= 3

    # Generate 6 hits: hits 0-3 about user, hit 4 about teammates, hit 5 about roommates
    hits = [
        _make_hit("h0", "I love playing guitar and writing code.", score=0.95),
        _make_hit("h1", "I spend my weekends hiking mountain trails.", score=0.90),
        _make_hit("h2", "I enjoy baking sourdough bread at home.", score=0.85),
        _make_hit("h3", "I play chess online every evening.", score=0.80),
        _make_hit("h4", "My teammates enjoy quilting and growing orchids.", score=0.75),
        _make_hit("h5", "My roommates love bouldering and landscape painting.", score=0.70),
    ]

    diversified = _diversify_facets(query, hits, k=5)
    diversified_ids = [h.id for h in diversified[:3]]
    # Facet diversification must ensure teammates (h4) and roommates (h5) are promoted
    # into the top slots alongside the user hit (h0)
    assert diversified_ids == ["h0", "h4", "h5"]


def test_multi_session_counts_cover_both_facets_without_restemming_every_pass(monkeypatch):
    from mnemosyne import pipeline

    engine = LocalMemoryEngine()
    try:
        ids = [seed_evidence(
            engine, "t", "u", f'I picked up {i+1} {"posters" if i%3 else "postcards"} during event {i} near Portland.',
            created_at=datetime(2025, 1, 1, tzinfo=UTC) + timedelta(days=30*i),
        ) for i in range(15)]
        stem = pipeline._norm_stem
        visits = 0

        def count(word):
            nonlocal visits
            visits += word == "portland"
            return stem(word)

        monkeypatch.setattr(pipeline, "_norm_stem", count)
        result = engine.retrieve("How many postcards and posters did I pick up?", tenant_id="t", record_access=False)
        assert not result.abstained and result.explain["temporal_bucket_spread"]["per_facet"]
        assert [h.id for h in result.hits[:4]] == [ids[i] for i in (12, 14, 9, 13)]
        assert visits <= 1
    finally:
        engine.close()


def test_temporal_spread_respects_the_same_instant_across_types_and_offsets():
    from mnemosyne.retrieval import spread_temporal_buckets

    when = "2026-01-02T02:00:00+03:00"
    hits = [_make_hit(str(i), "Trip", 3-i, {"created_at": value})
            for i, value in enumerate(("2026-01-01T23:00Z", datetime.fromisoformat(when), "2026-01-03"))]
    assert spread_temporal_buckets(hits, 2, "day") == [hits[0], hits[2]]


def test_undated_and_short_rankings_never_repeat_a_source():
    from mnemosyne.retrieval import spread_temporal_buckets

    first, other = _make_hit("one", "First"), _make_hit("two", "Another")
    for k in (2, 3):
        assert spread_temporal_buckets([first, first, other], k) == [first, other]


def test_comparison_diversifies_over_the_named_alternatives() -> None:
    query = "Who joined the choir earlier, Nora or Sam?"
    assert _extract_query_facets(query) == [{"nora"}, {"sam"}]
    hits = [
        _make_hit("nora", "Nora joined the choir in January.", score=0.95),
        _make_hit("other", "The choir joined the procession earlier.", score=0.9),
        _make_hit("sam", "Sam started singing in February.", score=0.7),
    ]
    assert {hit.id for hit in _diversify_facets(query, hits, k=2)[:2]} == {"nora", "sam"}


def test_diversification_only_reads_the_tail_if_a_partial_match_could_win():
    from mnemosyne import pipeline

    hits = [_make_hit("rain", "Rain boots."), _make_hit("sun", "Sun hat.")]
    tail = [_make_hit(str(i), f"Trip report {i}") for i in range(45)]
    terms = [{"rain", "boot"}, {"sun", "hat"}]
    coverage = pipeline._FacetCoverage(terms)
    assert coverage.diversify(hits + tail, 2) == hits + tail
    assert coverage.matches.keys() == {h.text for h in hits}

    # Only 40 candidates compete per slot, but a whole phrase anywhere in
    # this pool still blocks an earlier partial match for that subject.
    partial = _make_hit("partial", "Rain tomorrow.")
    start = [partial, hits[1], *tail]
    coverage = pipeline._FacetCoverage(terms)
    assert coverage.diversify(start, 1) == start
    assert coverage.diversify(start + [hits[0]], 1) == [hits[1], partial, *tail, hits[0]]


def test_facet_matches_keep_rewritten_initials_compound_parts_and_non_latin_text():
    from mnemosyne import pipeline

    for text in ("I ate crème-brûlée at the café.", "I ate crème at a café in 東京."):
        coverage = pipeline._FacetCoverage([{"eat", "creme"}, {"cafe"}, {"user_self"}], count_query="brûlée")
        assert coverage.match(text) == ({0, 1, 2}, {0, 1, 2})
        assert coverage.mentions_query(text) == ("brûlée" in text)


def test_trim_hit_window_preserves_salient_passage() -> None:
    # Build a long multi-turn text exceeding 600 tokens
    paragraphs = [
        "First turn: casual talk about the weather and coffee.",
        "Second turn: discussed plans for lunch at the cafeteria.",
        "Third turn: detailed discussion about the robotics project architecture and sensors.",
        "Fourth turn: robotics motor calibration and PID controller tuning specifications.",
        "Fifth turn: wrapped up the meeting and scheduled the next sync.",
    ]
    long_text = "\n\n".join(paragraphs * 10)
    hit = _make_hit("h1", long_text, score=0.8)
    initial_tokens = approx_tokens(hit.text)
    assert initial_tokens > 600

    trimmed = _trim_hit_window(hit, query="robotics project sensors and motor calibration", max_tokens=300)
    trimmed_tokens = approx_tokens(trimmed.text)
    assert trimmed_tokens <= 350
    assert "robotics" in trimmed.text
    assert hit.id == trimmed.id


def test_fit_budget_packed_ensures_distinct_sessions_fit() -> None:
    # 5 distinct sessions, each ~500 tokens (total ~2500 tokens)
    sessions: list[Hit] = []
    for i in range(5):
        text = f"Session {i} discussion.\n\n" + ("Detailed notes about system engineering and design.\n\n" * 15)
        sessions.append(_make_hit(f"sess_{i}", text, score=1.0 - i * 0.1))

    budget = 1200
    # Standard fitting would only fit at most 2 sessions
    kept = _fit_budget(sessions, budget=budget, min_distinct_hits=5, query="system engineering")
    assert len(kept) >= 4
    total_tokens = sum(approx_tokens(h.text) for h in kept)
    assert total_tokens <= budget


def test_family_query_expands_a_possessed_relative_without_expanding_relative_humidity():
    from mnemosyne.passages import PassageIndex

    index = PassageIndex(["I went to my cousin's ceremony.", "I measured the relative humidity."])
    weights, _ = index._prepare_query_weights("Which of my relatives attended the ceremony?")
    assert weights["cousin"] > 0
    humidity, _ = index._prepare_query_weights("What did my relative humidity sensor read?")
    assert "cousin" not in humidity


def test_temporal_spread_keeps_distinct_kinds_and_reaches_past_duplicate_rounds():
    from mnemosyne.retrieval import spread_temporal_buckets

    def dated(key, score, month, kind="evidence"):
        return sample_hit(key, key, score, kind=kind, metadata={"created_at": f"2026-{month:02d}-02"})

    hits = [dated("x", 1, 1), dated("x", .9, 2, "assertion"),
            dated("x", .8, 1), dated("x", .7, 2, "assertion"),
            dated("y", .6, 1), dated("z", .5, 2)]
    spread = spread_temporal_buckets(hits, k=4, bucket_granularity="month")
    assert [(h.kind, h.id) for h in spread] == [
        ("evidence", "x"), ("assertion", "x"), ("evidence", "y"), ("evidence", "z"),
    ]

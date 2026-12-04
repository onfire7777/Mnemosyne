"""Regression tests for the retrieval-leftovers sweep (time words, windows, bridge, cutoff, workspace)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mnemosyne._temporal_anchors import extract_write_time_temporal_anchors
from mnemosyne.retrieval import query_time_window

_NOW = datetime(2026, 12, 4, 15, tzinfo=UTC)


@pytest.mark.parametrize(
    ("question", "day"),
    [
        ("¿Qué hice ayer?", "2026-12-03"),
        ("Was habe ich gestern gemacht?", "2026-12-03"),
        ("Qu'est-ce que j'ai fait hier ?", "2026-12-03"),
        ("O que eu fiz ontem?", "2026-12-03"),
        ("Cosa ho fatto ieri?", "2026-12-03"),
        ("Что я делал вчера?", "2026-12-03"),
        ("我昨天做了什么？", "2026-12-03"),
        ("我前天做了什么？", "2026-12-02"),
        ("昨日は何をしましたか？", "2026-12-03"),
        ("我11月20日做了什么？", "2026-11-20"),
        ("我12月25日做了什么？", "2025-12-25"),  # a yearless day after today is last year's
    ],
)
def test_non_english_yesterday_words_and_yearless_cjk_days_name_a_span(question, day) -> None:
    window = query_time_window(question, _NOW, query_timezone="UTC")
    assert window is not None and window.start.date().isoformat() == day


@pytest.mark.parametrize(
    "question",
    ["Ich bin hier, was habe ich gemacht?", "¿Qué haré mañana?", "我明天做什么？", "Was mache ich morgen?",
     "目前天气怎么样？", "以前天气很好吗？"],
)
def test_colliding_and_future_foreign_words_name_no_span(question) -> None:
    assert query_time_window(question, _NOW, query_timezone="UTC") is None


@pytest.mark.parametrize(
    ("content", "anchors"),
    [
        ("Ayer arreglé el error.", ["2026-12-03"]),
        ("Gestern habe ich den Fehler behoben.", ["2026-12-03"]),
        ("Hier, j'ai corrigé le bug.", ["2026-12-03"]),
        ("我昨天修好了这个错误。", ["2026-12-03"]),
        ("Le déploiement est demain, j'ai vérifié.", ["2026-12-05"]),
        ("我明天去北京。", ["2026-12-05"]),
        ("11月20日に会議がありました。", ["2026-11-20"]),
        ("会议在1月5日。", ["2027-01-05"]),  # same year rule as "on January 5" said in December
        ("Ich bin hier.", []),
        ("après-demain on part", []),
        ("明日は休みです。", []),
        ("The player swapped the layer.", []),
    ],
)
def test_write_side_reads_the_same_closed_table(content, anchors) -> None:
    assert extract_write_time_temporal_anchors(content, created_at=_NOW, tz="UTC") == anchors


# --- sota-systems:5: a long hit returns its best window, centred on the passage ranker's best round.

_TOPICS = {
    "garden": ("We talked about the tomato beds and the drip irrigation timer in the back garden.",
               "The compost bin needs turning every week once the weather warms up."),
    "car": ("The sedan's brake pads squeal when it is cold in the morning.",
            "The mechanic suggested rotating the tyres at the next oil change."),
    "budget": ("The quarterly budget review moved to Friday after the finance sync.",
               "Travel expenses for the conference must be filed within thirty days."),
}
_FACT = "user: My locker combination at the climbing gym is 31-07-44, please remember it."


def _three_topic_session(position: str) -> str:
    lines = []
    for ti, topic in enumerate(_TOPICS):
        for r in range(12):
            lines.append(f"user: {_TOPICS[topic][r % 2]} Round {ti}-{r}.")
            lines.append(f"assistant: Noted about the {topic}. {_TOPICS[topic][(r + 1) % 2]}")
    at = {"head": 2, "mid": len(lines) // 2, "tail": len(lines) - 2}[position]
    lines[at:at] = [_FACT, "assistant: Saved, the climbing gym locker combination is noted."]
    return "\n".join(lines)


@pytest.mark.parametrize("position", ["head", "mid", "tail"])
def test_a_long_hit_is_capped_to_its_best_window_under_a_token_budget(position) -> None:
    from dataclasses import replace

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence
    from mnemosyne.text import approx_tokens

    engine = LocalMemoryEngine()
    try:
        content = _three_topic_session(position)
        cid = engine.append_evidence(
            Evidence(tenant_id="t", user_id="u", actor="user", source_type="conversation", content=content)
        )
        for i in range(80):
            engine.append_evidence(Evidence(
                tenant_id="t", user_id="u", actor="user", source_type="conversation",
                content=f"user: Short note {i}: the climbing gym was busy on errand day {i}.",
            ))
        query = "What is my locker combination at the climbing gym?"
        budgeted = engine.retrieve(query, tenant_id="t", filt={"token_budget": 4096}, record_access=False)
        assert len(budgeted.hits) >= 5  # five hits fit: the cap alone trims it
        hit = next(h for h in budgeted.hits if h.id == cid)
        cap = max(600, 4096 // 4)
        assert approx_tokens(hit.text) <= cap < approx_tokens(content)
        assert "31-07-44" in hit.text and hit.metadata["text_window"]["trimmed"] is True
        assert engine.get_evidence("t", cid).content == content
        # The benchmark runner's budget scales the cap past the item: the whole text, as before.
        engine.policy = replace(engine.policy, token_budget=262_144)
        large = engine.retrieve(query, tenant_id="t", filt={"token_budget": 262_144}, record_access=False)
        whole = next(h for h in large.hits if h.id == cid)
        assert whole.text == content and "text_window" not in whole.metadata
    finally:
        engine.close()


def test_the_window_is_centred_on_the_multi_granularity_best_round() -> None:
    from dataclasses import replace

    from mnemosyne.models import Hit
    from mnemosyne.pipeline import _trim_hit_window

    lines = []
    for r in range(40):
        lines.append(f"user: Status update {r} on the database migration and the deploy pipeline.")
        lines.append(f"assistant: Acknowledged update {r}, the migration plan stays the same.")
    lines[60:60] = ["user: The database migration owner is now Priya from the platform team.",
                    "assistant: Noted, Priya owns the migration."]
    text = "\n".join(lines)
    receipt = {"max_round_score": 3.2, "best_round_text": "User: " + lines[60][6:] + "\n" + lines[61]}
    hit = Hit(id="s", kind="evidence", tenant_id="t", branch="main", text=text, score=1.0, channel="lexical_bm25",
              metadata={"multi_granularity": receipt})
    query = "What is the status of the database migration?"
    centred = _trim_hit_window(hit, query, max_tokens=300)
    assert "Priya" in centred.text
    window = centred.metadata["text_window"]
    fact_at = text.index("Priya")
    assert window["char_start"] < fact_at < window["char_end"]
    # Context on both sides of the round, not the round at the window's edge.
    assert fact_at - window["char_start"] > 200 and window["char_end"] - fact_at > 200
    # Without the receipt the term-overlap window stays as before.
    plain = _trim_hit_window(replace(hit, metadata={}), query, max_tokens=300)
    assert "Priya" not in plain.text


# --- graph-multihop:3: deep_search on a source-only store takes the scoped BM25 route and its bridge.


def _source_only_chain_store():
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence

    engine = LocalMemoryEngine()
    when = datetime(2026, 1, 1, tzinfo=UTC)
    for text in ["Ilromisa reports to Vantorel.", "Vantorel moved to Lisbon last spring.",
                 *(f"The {w} note number {i} mentions the river and the lamp." for i, w in
                   enumerate(["apple", "stone", "cloud", "paper", "train", "garden"] * 20))]:
        engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="doc",
                                        content=text, created_at=when))
    return engine


def test_deep_search_on_a_source_only_store_reaches_hop_two_through_the_bm25_route() -> None:
    engine = _source_only_chain_store()
    try:
        result = engine.retrieve("Where does Ilromisa's manager live now?", "t", deep=True, record_access=False)
        assert result.explain["source_only_local_fallback"]
        assert result.explain["bridge_expansion"]["applied"]
        assert any("Lisbon" in hit.text for hit in result.hits[:5])
    finally:
        engine.close()


def test_an_embeddings_only_index_bridges_only_when_multi_hop_is_asked(tmp_path) -> None:
    pytest.importorskip("numpy")
    import hashlib
    import math
    import re

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.models import Evidence
    from mnemosyne.passages import PassageGraphIndex, PassageIndexStore
    from mnemosyne.retrieval import RetrievalAdapters

    class BagEmbedder:  # deterministic bag of words, no network
        name, model, dims = "test-bag", "bag", 64

        def embed(self, text: str) -> list[float]:
            vector = [0.0] * self.dims
            for word in re.findall(r"\w+", text.split("Query:")[-1].lower()):
                vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % self.dims] += 1.0
            norm = math.sqrt(sum(value * value for value in vector)) or 1.0
            return [value / norm for value in vector]

        def embed_many(self, texts: list[str]) -> list[list[float]]:
            return [self.embed(text) for text in texts]

    TENANT = "t"
    index = PassageGraphIndex(store=PassageIndexStore(tmp_path / "dense.sqlite"), extractor="", embedder=BagEmbedder())
    engine = LocalMemoryEngine(adapters=RetrievalAdapters(passage_graph=index))
    texts = ["Ilromisa's manager is Vantorel.", "Vantorel moved to Lisbon last spring.",
             *(f"The cafe on Elm street will live stream jazz night {i}." for i in range(20))]
    for text in texts:
        engine.append_evidence(Evidence(tenant_id=TENANT, user_id="u", actor="user", source_type="document",
                                        content=text, access_policy={"tenant": TENANT}))
    MemoryTools(engine).index_passages(TENANT)
    query = "Where does Ilromisa's manager live?"

    plain = engine.retrieve(query, tenant_id=TENANT, filt={"role": "reader"}, record_access=False)
    scores = [hit.score for hit in plain.hits]
    assert plain.explain["passage_graph"]["score_scale"] == "cosine" and "bridge_expansion" not in plain.explain
    assert scores == sorted(scores, reverse=True)
    assert not any("Lisbon" in hit.text for hit in plain.hits)

    bridged = engine.retrieve(query, tenant_id=TENANT, filt={"role": "reader", "multi_hop": True}, record_access=False)
    assert bridged.explain["bridge_expansion"]["applied"]
    hop2 = next(hit for hit in bridged.hits if "Lisbon" in hit.text)
    # Seated right after its seed, inside k, labelled, with its own (low) cosine; the others keep cosine order.
    seed_at = next(i for i, hit in enumerate(bridged.hits) if hit.id == hop2.metadata["bridged_from"])
    assert bridged.hits[seed_at + 1] is hop2 and hop2.channel == "entity_bridge"
    assert 0.0 <= hop2.score < bridged.hits[seed_at].score
    rest = [hit.score for hit in bridged.hits if hit is not hop2]
    assert rest == sorted(rest, reverse=True)


# --- sota-benchmarks:1: opt-in relative score cutoff, always shadowed in explain.


def _hit(hid: str, score: float, **metadata):
    from mnemosyne.models import Hit

    kind = metadata.pop("kind", "evidence")
    return Hit(id=hid, kind=kind, tenant_id="t", branch="main", text=hid, score=score, channel="x", metadata=metadata)


def test_score_cliff_is_shadow_only_by_default_and_never_cuts_protected_hits() -> None:
    from mnemosyne.pipeline import _score_cliff

    hits = [_hit("a", 5.2), _hit("b", 4.0), _hit("c", 0.35), _hit("d", 0.14), _hit("e", 0.13, required=True),
            _hit("f", 0.12, kind="intention")]
    same, shadow = _score_cliff(hits, None, None)
    assert same is hits and shadow["applied"] is False
    assert (shadow["cliff_after_rank"], shadow["would_keep"]) == (2, 6)
    kept, report = _score_cliff(hits, 0.5, None)
    assert [h.id for h in kept] == ["a", "b", "e", "f"] and report["applied"] and report["would_keep"] == 4
    # Guards: signed or non-finite scores, and the routes that list rather than look up.
    signed = [_hit("a", 2.0), _hit("b", -1.0)]
    assert _score_cliff(signed, 0.5, None) == (signed, {"applied": False, "ratio": 0.5,
                                                         "skipped": "non_positive_or_non_finite_score"})
    assert _score_cliff(hits, 0.5, "time_window")[0] is hits


def test_relative_score_cutoff_policy_trims_the_tail_and_defaults_to_shadow() -> None:
    from dataclasses import replace

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.policy import OperatingPolicy

    with pytest.raises(ValueError):
        OperatingPolicy(relative_score_cutoff=0.0)
    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    try:
        for text in ["My manager is Dana Whitfield.", "My sister lives in Denver.", "I drive a blue Subaru Outback.",
                     "I am allergic to penicillin.", "My cat is called Miso."]:
            tools.capture("t", "u", "user", "chat", text)
        query = "Where does my sister live?"
        default = tools.search("t", query, user_id="u")
        shadow = default["explain"]["score_cliff"]
        assert shadow["applied"] is False and shadow["ratio"] is None and shadow["cliff_after_rank"] >= 1
        assert shadow["would_keep"] == len(default["hits"])
        # The fact row scores close to its source since snake_case predicates index their parts.
        engine.policy = replace(engine.policy, relative_score_cutoff=0.99)
        cut = tools.search("t", query, user_id="u")
        assert cut["explain"]["score_cliff"]["applied"] is True
        assert [h["id"] for h in cut["hits"]] == [h["id"] for h in default["hits"]][: len(cut["hits"])]
        assert 1 <= len(cut["hits"]) < len(default["hits"])
        assert all(h["score"] >= 0.99 * cut["hits"][0]["score"] for h in cut["hits"])
    finally:
        engine.close()


# --- deeper-retrieval-ranking:4: a same-workspace hit is lifted inside the pipeline, boost only.

_TESTS_QUERY = "How do I run the tests for this project?"


@pytest.mark.parametrize("engine_kind", ["local", "sqlite"])
def test_the_asking_workspace_lifts_its_own_command_without_touching_confidence(engine_kind, tmp_path) -> None:
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = LocalMemoryEngine() if engine_kind == "local" else SqliteEngine(tmp_path)
    try:
        for text, where in [("Run the tests for this project with npm test.", "/work/web-app"),
                            ("Run the tests for this project with pytest -x -q.", "/work/api-server")]:
            engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat",
                                            content=text, metadata={"workspace": where}))
        seen: list[dict] = []
        search = engine.lexical_search

        def spy(query, k, filt=None):
            seen.append(dict(filt or {}))
            return search(query, k, filt)

        engine.lexical_search = spy

        def ask(workspace):
            return engine.retrieve(_TESTS_QUERY, "t", record_access=False,
                                   filt={"workspace_scope": workspace} if workspace else None)

        base, web, api, sub, web_again, nowhere = (
            ask(w) for w in (None, "/work/web-app", "/work/api-server", "/work/api-server/src", "/work/web-app",
                             "/elsewhere"))
        assert "npm test" in web.hits[0].text and "npm test" in web_again.hits[0].text  # no cache leak
        assert "pytest" in api.hits[0].text and "pytest" in sub.hits[0].text  # a subdirectory cwd counts
        assert api.explain["workspace_affinity"]["applied"] and "/work" not in str(api.explain["workspace_affinity"])
        for result in (web, api, sub, nowhere):
            assert (result.abstained, result.confidence) == (base.abstained, base.confidence)
        # No workspace, or one that matches nothing: the same hits as before, nothing boosted.
        assert [(h.id, h.score) for h in nowhere.hits] == [(h.id, h.score) for h in base.hits]
        assert "workspace_affinity" not in base.explain and not nowhere.explain["workspace_affinity"]["applied"]
        assert seen and all("workspace_scope" not in filt for filt in seen)  # candidate caches never split
    finally:
        engine.close()


def test_derived_hits_use_their_sources_and_erased_rows_are_never_read() -> None:
    from mnemosyne.models import Evidence
    from mnemosyne.pipeline import _boost_same_workspace

    rows = {
        "turn-b": Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat", content="x",
                           metadata={"workspace": "/work/api-server"}),
        "gone": Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat", content="x",
                         metadata={"workspace": "/work/api-server"}, erased=True),
    }

    class Ops:  # no evidence_metadata_many: the get_evidence fallback
        def get_evidence(self, tenant_id, cid, branch="main"):
            return rows.get(cid)

    hits = [_hit("plain", 3.0), _hit("erased-src", 2.95, kind="assertion"), _hit("fact", 2.9, kind="assertion"),
            _hit("signed", -1.0)]
    hits[1].provenance.append("gone")
    hits[2].provenance.extend(["missing", "turn-b"])
    lifted, report = _boost_same_workspace(Ops(), hits, "/work/api-server", tenant_id="t", branch="main", width=8)
    assert report["boosted_ids"] == ["fact"]
    assert [h.id for h in lifted] == ["fact", "plain", "erased-src", "signed"]
    assert lifted[0].score == pytest.approx(2.9 * 1.15)


# --- eval-dev-failures:2 part C: superlative "most"/"least" ("most recently") are not required query terms.
# "more"/"less" stay terms: they carry a comparison's direction (test_write_time_temporal_anchors c_less_more traps).


@pytest.mark.parametrize(
    ("question", "memory"),
    [
        ("What did I stream most recently?", "I streamed Severance on Apple TV yesterday."),
        ("What did I watch most recently?", "Yesterday I watched Severance on Apple TV."),
        ("Which city did I visit most recently?", "I visited Lisbon in October."),
        ("Who did I call least often?", "I called my aunt Rosa twice this year."),
    ],
)
def test_degree_adverbs_do_not_count_against_an_instance_named_memory(question, memory) -> None:
    from mnemosyne.models import Hit
    from mnemosyne.retrieval import QUERY_SUPPORT_THRESHOLD, query_support

    hit = Hit(id="e", kind="evidence", tenant_id="t", branch="main", text=memory, score=1.0, channel="x")
    report = query_support(question, [hit])
    assert report["score"] >= QUERY_SUPPORT_THRESHOLD
    assert not {"most", "least"} & set(report["query_terms"])


def test_relative_score_cutoff_never_cuts_an_abstained_result() -> None:
    from dataclasses import replace

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.mcp_tools import MemoryTools

    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    try:
        for text in ["My manager is Dana Whitfield.", "My sister lives in Denver.", "I drive a blue Subaru Outback.",
                     "I am allergic to penicillin.", "My cat is called Miso."]:
            tools.capture("t", "u", "user", "chat", text)
        query = "What is my manager allergic to?"  # abstains with four hits of falling score
        default = tools.search("t", query, user_id="u")
        engine.policy = replace(engine.policy, relative_score_cutoff=1.0)
        cut = tools.search("t", query, user_id="u")
        assert default["abstained"] and cut["abstained"]
        assert len(default["hits"]) > 1
        assert [h["id"] for h in cut["hits"]] == [h["id"] for h in default["hits"]]
        assert cut["explain"]["score_cliff"]["skipped"] == "abstained"
        assert cut["confidence"] == default["confidence"]
    finally:
        engine.close()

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
    ["Ich bin hier, was habe ich gemacht?", "¿Qué haré mañana?", "我明天做什么？", "Was mache ich morgen?"],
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

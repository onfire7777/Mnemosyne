"""Focused regressions for lexical query-support grounding."""

from __future__ import annotations

import pytest

from mnemosyne.models import Hit
from mnemosyne.retrieval import QUERY_SUPPORT_THRESHOLD, query_support


def _hit(text: str, hit_id: str = "h1") -> Hit:
    return Hit(
        id=hit_id, kind="evidence", tenant_id="t", branch="main", text=text, score=0.8, channel="lexical"
    )


# Answer-type slot: "which/what <type>" is answered by evidence naming an instance.
@pytest.mark.parametrize(
    ("query", "evidence"),
    [
        (
            "Which database does the billing service use?",
            "We met on Tuesday. The billing service uses Postgres 16 in production.",
        ),
        ("What editor do I use?", "I use Neovim for everything."),
        ("Which city did I move to?", "Last spring I moved to Denver with my family."),
        ("What car do I drive?", "I drive a Subaru Outback these days."),
    ],
)
def test_wh_type_slot_is_supported_by_a_named_instance(query: str, evidence: str) -> None:
    res = query_support(query, [_hit(evidence)])
    # The type noun is never literally confirmed, so support sits exactly at the threshold.
    assert res["score"] == pytest.approx(QUERY_SUPPORT_THRESHOLD)


@pytest.mark.parametrize(
    ("query", "evidence"),
    [
        ("What car do I drive?", "I drive to work on Tuesdays."),
        ("Which city did I move to?", "I moved to a standing desk."),
        ("What messages did Nora delete yesterday?", "Nora deleted a draft yesterday."),
        ("What conversations did I say Nora recorded yesterday?", "Nora recorded a video yesterday."),
    ],
)
def test_wh_type_slot_without_a_named_instance_still_abstains(query: str, evidence: str) -> None:
    assert query_support(query, [_hit(evidence)])["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(
    ("query", "evidence"),
    [
        ("What movie did I watch with Dana?", "I watched the hockey game with Dana."),
        ("Which song did Leo recommend?", "Leo recommended a ramen place near the station."),
        ("What language does Priya speak?", "Priya speaks at the conference on Friday."),
        ("What is the capital budget for the lab?", "The lab has a budget review on Monday."),
        ("How much did I travel in March?", "In March I repainted the kitchen."),
    ],
)
def test_content_words_off_the_stoplist_count_as_missing(query: str, evidence: str) -> None:
    res = query_support(query, [_hit(evidence)])
    assert res["score"] < 1.0
    assert res["missing_terms"]


def test_cached_term_matchers_equal_uncached_and_keep_support_reports_identical() -> None:
    from mnemosyne import retrieval

    vocab = ["running", "ran", "runs", "told", "tell", "v1.2", "api_port", "co2", "carbon", "owned", "own",
             "colour", "color", "re-run", "10:30", "studied", "study", "cats", "cat", "Denver"]
    for a in vocab:
        assert retrieval.normalise_query_term(a) == retrieval.normalise_query_term.__wrapped__(a)
        for b in vocab:
            assert retrieval.similar_query_terms(a, b) == retrieval.similar_query_terms.__wrapped__(a, b)

    hits = [_hit("I ran the staging api on port 8443 and told Dana about it on Friday.", "c1"),
            _hit("My cats studied the colour of the carbon filter.", "c2")]
    queries = ["What port did I run the staging api on?", "Who did I tell about the api?", "What color is the filter?"]
    warm = [retrieval._compute_query_support(q, hits) for q in queries]
    retrieval.similar_query_terms.cache_clear()
    retrieval.normalise_query_term.cache_clear()
    assert [retrieval._compute_query_support(q, hits) for q in queries] == warm

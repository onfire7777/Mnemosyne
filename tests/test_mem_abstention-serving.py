"""Abstention reaches the caller from the evidence, not from how much text fit the budget."""

from __future__ import annotations

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence, Hit
from mnemosyne.pipeline import _trim_hit_window
from mnemosyne.retrieval import similar_query_terms

TENANT = "abstention-serving"


def _engine(*texts: str) -> LocalMemoryEngine:
    engine = LocalMemoryEngine()
    for text in texts:
        engine.append_evidence(Evidence(
            tenant_id=TENANT, user_id="u", actor="user", source_type="conversation", content=text,
            access_policy={"tenant": TENANT},
        ))
    return engine


def _long_session() -> str:
    filler = [
        f"Paragraph {i}: we chatted about the garden, the weather, the neighbours and weekend plans."
        for i in range(80)
    ]
    return "\n\n".join([
        *filler[:5],
        "The quarterly budget review is scheduled with the finance director on Thursday.",
        *filler[5:70],
        "Approval for the vendor contract comes from the procurement committee.",
        *filler[70:],
    ])


def test_abstention_does_not_flip_with_token_budget() -> None:
    engine = _engine(_long_session(), "I like tea.", "We repainted the hallway blue.")
    for question, expected in [
        ("Is the quarterly budget review with the procurement committee?", False),
        ("What colour is the submarine engine room?", True),
    ]:
        outcomes = set()
        for budget in (512, 1024, 2048, 4096, 262144):
            result = engine.retrieve(question, tenant_id=TENANT, record_access=False, filt={"token_budget": budget})
            support = result.explain["confidence"]["query_support"]
            assert support["evaluated_on"] == "untrimmed_hit_text"
            outcomes.add((result.abstained, support["score"]))
        assert len(outcomes) == 1 and next(iter(outcomes))[0] is expected, (question, outcomes)


def test_trim_window_keeps_the_paragraph_with_the_rare_query_terms() -> None:
    noisy = "\n\n".join(f"Turn {i}: the project project project was mentioned again." for i in range(40))
    answer = "The project sponsor approved the telescope procurement in Lisbon."
    text = noisy + "\n\n" + answer + "\n\n" + noisy
    hit = Hit(tenant_id=TENANT, branch="main", id="h", kind="evidence", text=text, score=1.0, channel="lexical")
    trimmed = _trim_hit_window(hit, query="Where was the telescope procurement for the project?", max_tokens=200)
    assert answer in trimmed.text


@pytest.mark.parametrize(("left", "right"), [
    ("approve", "approval"), ("arrive", "arrival"), ("recommend", "recommendation"),
])
def test_derivational_word_forms_match(left: str, right: str) -> None:
    assert similar_query_terms(left, right) and similar_query_terms(right, left)


@pytest.mark.parametrize(("left", "right"), [
    ("station", "state"), ("portal", "port"), ("general", "generation"),
    ("organ", "organization"), ("apartment", "apart"), ("question", "quest"),
])
def test_unrelated_word_forms_do_not_match(left: str, right: str) -> None:
    assert not similar_query_terms(left, right)


def test_approval_wording_supports_an_approve_question() -> None:
    engine = _engine("Expense reports need approval from two directors.", "The office closes at six.")
    ask = lambda q: engine.retrieve(q, tenant_id=TENANT, record_access=False)  # noqa: E731
    assert ask("Who currently needs to approve expense reports?").abstained is False
    assert ask("Who approves vacation requests?").abstained is True

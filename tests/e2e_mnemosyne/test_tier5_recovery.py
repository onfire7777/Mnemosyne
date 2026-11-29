"""Grounding and context-boundary regressions from the interrupted repair."""

from datetime import UTC, datetime

import pytest

from mnemosyne.compiler_context import MemoryContextCompiler, SessionInput
from mnemosyne.retrieval import Hit, query_support


@pytest.mark.parametrize(
    ("source", "question", "supported"),
    [
        ("The chef cooks dark beans in May 2027.", "Did the chef cook dark beans in May 2027?", True),
        ("The chef cooks dark beans in May 2027?", "Did the chef cook dark beans in May 2027?", False),
        # This direct statement supports a grounded negative answer.
        ("The chef does not cook dark beans in May 2027.", "Did the chef cook dark beans in May 2027?", True),
        ("The metal clamps hold soup in May 2027.", "Did the metal clamp soup in May 2027?", False),
        ("Cooking soup in Paris helped the chefs in May 2027.",
         "Did cooking soup in Paris hurt the chefs in May 2027?", False),
        ("Walking improved stamina.", "Did walking ruin stamina?", False),
        ("My watch is a Swiss frame maker built in May 2027.", "What brand is my watch?", False),
        ("Alice visited Paris. Maya's friend Bob held loaves in May 2027.",
         "Did Alice hold loaves in May 2027?", False),
    ],
)
def test_grounding_preserves_subject_predicate_and_attribute(source, question, supported):
    hit = Hit(id="direct", tenant_id="tenant", kind="evidence", branch="main",
              text=source, score=1.0, channel="lexical", metadata={})
    score = query_support(question, [hit])["score"]
    if supported:
        assert score >= 0.7
    else:
        assert score <= 0.35


def test_personal_recall_attributes_concert_purchase_to_the_speaker():
    question = "Where did I buy the concert ticket?"
    suggested = "Assistant: You could buy the concert ticket at the theater."
    for text in (suggested, "User: I went to the park.\n" + suggested):
        hit = Hit(id="ticket", tenant_id="tenant", kind="evidence", branch="main",
                  text=text, score=1.0, channel="lexical")
        assert query_support(question, [hit])["score"] <= 0.35
    confirmed = Hit(id="ticket", tenant_id="tenant", kind="evidence", branch="main",
                    text="User: I bought the concert ticket at the theater.\nAssistant: Enjoy the show!",
                    score=1.0, channel="lexical")
    assert query_support(question, [confirmed])["score"] >= 0.7

    unrelated = Hit(id="instrument", tenant_id="tenant", kind="evidence", branch="main",
                    text="User: I initially thought my lamp was a vase. I borrowed a musical instrument.\nAssistant: Interesting!",
                    score=1.0, channel="lexical")
    result = query_support("What instrument did I initially think was a violin?", [unrelated])
    assert result["score"] < result["threshold"]


def test_external_rank_cannot_reintroduce_future_sessions_or_orphan_replies():
    now = datetime(2026, 11, 1, tzinfo=UTC)
    later = datetime(2026, 12, 1, tzinfo=UTC)
    sessions = [
        SessionInput(index=0, raw_date="2026/11/01", timestamp=now,
                     turns=(("user", "roaster " * 200), ("assistant", "orphan reply"),
                            ("user", "I switched my roaster from A to B."))),
        SessionInput(index=1, raw_date="2026/12/01", timestamp=later,
                     turns=(("user", "future roaster"),)),
    ]
    plan = MemoryContextCompiler().compile_memory(
        "Which roaster did I switch to?", "2026/11/01", now, sessions,
        retrieved_indices=[1, 0, 0, 99], round_token_budget=32,
    )
    assert plan.chunks == {0: [2]}
    assert "I switched my roaster from A to B." in plan.compiled_history_text
    assert "orphan reply" not in plan.compiled_history_text
    assert "future roaster" not in plan.compiled_history_text

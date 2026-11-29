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

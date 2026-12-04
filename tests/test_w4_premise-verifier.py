"""Regression tests for premise-verifier false alerts on tasks, promotions and repeat events."""

from datetime import UTC, datetime

import pytest

from mnemosyne.premise_verifier import PremiseConsistencyVerifier

STORE = [
    {"content": "User: The Payment Service calls the billing backend."},
    {"content": "User: We use Postgres for the Orders API and Redis for caching."},
    {"content": "User: The Auth Service was migrated to Kubernetes."},
    {"content": "User: I'm planning a trip to Spain in July."},
    {
        "content": "User: At the planning meeting on February 10, 2026 we decided to drop Kafka for Redpanda.",
        "created_at": datetime(2026, 2, 10, tzinfo=UTC),
    },
]


@pytest.mark.parametrize(
    "query",
    [
        "Fix the Payment Service timeout in staging.",
        "Deploy the Auth Service to the EU Cluster.",
        "As the Release Manager, draft the release notes for v2.4.",
        'Recommend books like "Clean Code Handbook".',
        "Book a hotel in Madrid for my trip to Spain.",
        "Rename the Payment Service to Payments Gateway in the Helm Chart.",
        "How do I configure Redis for the Orders API?",
    ],
)
def test_task_prompts_are_not_false_premises(query: str) -> None:
    assert PremiseConsistencyVerifier().verify(query, evidence_rows=STORE).is_consistent is True


@pytest.mark.parametrize(
    "query",
    [
        "Tell me about my trip to Portugal.",
        "Remind me what we decided about Kafka at the March 3, 2026 meeting.",
        'Please summarize my notes on "Clean Code Handbook".',
        "I want to know about my trip to Portugal.",
    ],
)
def test_recall_prompts_still_check_premises(query: str) -> None:
    assert PremiseConsistencyVerifier().verify(query, evidence_rows=STORE).is_consistent is False


@pytest.mark.parametrize(
    "promotion",
    [
        "I got promoted to Release Manager",
        "I've been promoted to Release Manager",
        "I'm now the Release Manager",
        "My new title is Release Manager",
    ],
)
@pytest.mark.parametrize(
    "query",
    [
        "What does my role as Release Manager involve?",
        "What should I focus on in my role as Release Manager?",
        "How should I celebrate my promotion to Release Manager?",
    ],
)
def test_role_check_accepts_newer_self_reported_title(promotion: str, query: str) -> None:
    rows = [
        {"content": "User: I started a new role as Software Engineer.", "created_at": datetime(2025, 1, 5, tzinfo=UTC)},
        {"content": f"User: {promotion}.", "created_at": datetime(2026, 3, 1, tzinfo=UTC)},
    ]
    assert PremiseConsistencyVerifier().verify(query, evidence_rows=rows).is_consistent is True


def test_role_conflict_quotes_only_the_title() -> None:
    rows = [{"content": "User: I started a new role as Software Engineer."}]
    res = PremiseConsistencyVerifier().verify("What does my role as Release Manager involve?", evidence_rows=rows)
    assert res.is_consistent is False
    assert res.mismatches[0].query_premise == "role as Release Manager"


UNQUOTED_STORE = [
    "The Payment Service calls the billing backend.",
    "We use Postgres for the Orders API and Redis for caching.",
    "The Auth Service was migrated to Kubernetes.",
]


@pytest.mark.parametrize(
    ("query", "missing"),
    [
        ("Fix the Payment Service timeout", None),
        ("Migrate the Orders API from Postgres to the new Aurora Cluster", None),
        ("How do I configure Redis for the Orders API?", None),
        ("Deploy the Auth Service to the EU Cluster", None),
        ("Fix the Pyment Service timeout", "Pyment Service"),
        ("How do I configure Redis for the Orders Gateway?", "Orders Gateway"),
    ],
)
def test_unquoted_entity_drops_leading_verbs_and_splits_prepositions(query: str, missing: str | None) -> None:
    # Called directly: verify() already skips imperative tasks before this detector runs.
    res = PremiseConsistencyVerifier()._check_unquoted_entity(query, UNQUOTED_STORE, UNQUOTED_STORE)
    assert (res.query_premise if res else None) == missing


def test_location_check_allows_a_further_trip() -> None:
    rows = [
        {"content": "User: I took a trip to Spain last spring."},
        {"content": "User: I took a trip to France in the autumn."},
    ]
    res = PremiseConsistencyVerifier().verify("What should I pack for my trip to Portugal?", evidence_rows=rows)
    assert res.is_consistent is True


def test_single_instance_conflicts_use_neutral_wording() -> None:
    verifier = PremiseConsistencyVerifier()
    trip = verifier.verify("What should I pack for my trip to Portugal?", evidence_rows=STORE)
    kafka = verifier.verify("What did we decide about Kafka on March 3, 2026?", evidence_rows=STORE)
    for res in (trip, kafka):
        assert res.is_consistent is False
        assert ", not " not in res.clean_abstention_text
        assert "your records refer to" not in res.clean_abstention_text


KAFKA_ROWS = [
    ("At the planning meeting on February 10, 2026 we decided to drop Kafka for Redpanda.", datetime(2026, 2, 10, tzinfo=UTC)),
    ("We met again about Kafka and chose Pulsar instead.", datetime(2026, 3, 3, tzinfo=UTC)),
]


def test_undated_mention_written_on_the_queried_day_is_compatible() -> None:
    rows = [{"content": f"User: {text}", "created_at": when} for text, when in KAFKA_ROWS]
    res = PremiseConsistencyVerifier().verify("What did we decide about Kafka on March 3, 2026?", evidence_rows=rows)
    assert res.is_consistent is True


def test_reflect_without_reader_answers_the_second_meeting() -> None:
    from mnemosyne.answering import AnswerReadContext, AnswerRequest, GroundedAnswerOrchestrator
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence
    from mnemosyne.providers.extractive_decomposer import ExtractiveQueryDecomposer

    engine = LocalMemoryEngine()
    for text, when in KAFKA_ROWS:
        engine.append_evidence(Evidence(
            tenant_id="t", user_id="u", actor="user", source_type="chat", content=text, created_at=when,
            access_policy={"tenant": "t", "allow_principals": ["u"]},
        ))
    result = GroundedAnswerOrchestrator(engine, ExtractiveQueryDecomposer()).answer(
        AnswerRequest("What did we decide about Kafka on March 3, 2026?", AnswerReadContext(tenant_id="t", user_id="u")),
        None,
    )
    assert result.abstained is False
    assert any("Pulsar" in claim.text for claim in result.claims)

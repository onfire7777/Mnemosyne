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


def test_a_stored_copy_of_the_question_does_not_support_its_own_answer() -> None:
    engine = _engine("I like tea.", "The cat sleeps on the sofa.", "We repainted the hallway blue.")
    question = "What is the name of my dentist in Porto?"
    before = engine.retrieve(question, tenant_id=TENANT, record_access=False)
    for _ in range(2):
        engine.append_evidence(Evidence(
            tenant_id=TENANT, user_id="u", actor="user", source_type="conversation", content=question,
            access_policy={"tenant": TENANT},
        ))
    after = engine.retrieve(question, tenant_id=TENANT, record_access=False)
    assert before.abstained is True and after.abstained is True
    assert after.confidence <= before.confidence
    assert after.explain["confidence"]["query_echo_excluded"] >= 1
    assert any(hit.text == question for hit in after.hits)  # still returned, just not support
    history = engine.retrieve("What did I ask about my dentist in Porto?", tenant_id=TENANT, record_access=False)
    assert history.explain["confidence"]["query_echo_excluded"] == 0


def test_a_stored_copy_of_the_question_does_not_trigger_the_semantic_rescue() -> None:
    from mnemosyne.retrieval import LocalSimilarityReranker, RetrievalAdapters

    class Embedder:
        name, dims = "echo-stub", 4

        def embed(self, text: str) -> list[float]:
            return [1.0, 0.0, 0.0, 0.0] if "dentist" in text.lower() else [0.0, 1.0, 0.0, 0.0]

    stub = Embedder()
    engine = LocalMemoryEngine(adapters=RetrievalAdapters(
        embedding=stub, reranker=LocalSimilarityReranker(embedding_provider=stub)
    ))
    question = "Who is my dentist?"
    for text in ["I like tea.", "The cat sleeps on the sofa.", "We repainted the hallway blue.", question, question]:
        engine.append_evidence(Evidence(TENANT, "u", "user", "conversation", text, trust_tier=1))
    result = engine.retrieve(question, tenant_id=TENANT, record_access=False)
    assert result.explain["confidence"]["query_echo_excluded"] >= 1
    assert "semantic" not in result.explain["confidence"]["query_support"]


def test_a_past_request_with_new_facts_still_counts_as_support() -> None:
    engine = _engine("Can you recommend a restaurant near my office in Lisbon?", "I like tea.")
    result = engine.retrieve("Where is my office?", tenant_id=TENANT, record_access=False)
    assert result.explain["confidence"]["query_echo_excluded"] == 0


def test_identical_projections_collapse_into_the_highest_ranked_hit() -> None:
    from mnemosyne.pipeline import _collapse_identical_projections

    def hit(hid: str, kind: str, text: str, provenance: list[str]) -> Hit:
        return Hit(id=hid, kind=kind, tenant_id=TENANT, branch="main", text=text, score=1.0,
                   channel="lexical", provenance=provenance)

    hits = [
        hit("a1", "assertion", "Ana lives in Porto.", ["c1"]),
        hit("e1", "evidence", "Ana lives in Porto.", ["c1"]),
        hit("r1", "relation", "ana  lives in porto.", ["c1"]),
        hit("a2", "assertion", "Ana lives in Porto.", ["c2"]),
    ]
    out = _collapse_identical_projections(hits)
    assert [h.id for h in out] == ["a1", "e1", "a2"]
    assert out[0].metadata["collapsed_ids"] == ["r1"] and out[0].score == 1.0
    assert "collapsed_ids" not in hits[0].metadata


def test_an_observation_sharing_one_word_with_a_multi_term_question_is_not_delivered() -> None:
    from mnemosyne.answering import AnswerReadContext
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.observations import Observation, ProofQuote

    engine = LocalMemoryEngine()
    quote = "The roses in the garden were pruned in March."
    cid = engine.append_evidence(Evidence(
        tenant_id=TENANT, user_id="u", actor="user", source_type="conversation", content=quote,
        access_policy={"tenant": TENANT},
    ))
    engine.observation_upsert(Observation(
        tenant_id=TENANT, user_id="u", subject="garden", topic="roses", content=quote, branch="main",
        proof_quotes=[ProofQuote(cid=cid, quote=quote, start=0, end=len(quote))],
        source_evidence_cids=[cid], independent_source_count=1, standing=0.85,
    ))
    ctx = AnswerReadContext(tenant_id=TENANT, user_id="u", role="reader")
    one_word, _ = MemoryTools._read_synthesized_context(engine, ctx, "Did the plumber fix the garden tap?")
    two_words, _ = MemoryTools._read_synthesized_context(engine, ctx, "When were the garden roses pruned?")
    assert one_word == [] and len(two_words) == 1


def _residence_engine(tmp_path=None):
    from datetime import datetime, timezone

    from mnemosyne.memory_formation import project_direct_user_memory
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = SqliteEngine(str(tmp_path)) if tmp_path is not None else LocalMemoryEngine()
    for text, when in [
        ("I live in Boston.", datetime(2025, 1, 10, 12, tzinfo=timezone.utc)),
        ("I adopted a cat named Miso.", datetime(2025, 2, 3, 12, tzinfo=timezone.utc)),
        ("I like tea.", datetime(2025, 3, 1, 12, tzinfo=timezone.utc)),
        ("I moved to Seattle.", datetime(2025, 6, 12, 12, tzinfo=timezone.utc)),
    ]:
        cid = engine.append_evidence(Evidence(
            tenant_id=TENANT, user_id="u", actor="user", source_type="conversation", content=text,
            created_at=when, access_policy={"tenant": TENANT},
        ))
        project_direct_user_memory(engine, TENANT, cid)
    return engine


@pytest.mark.parametrize("engine_kind", ["local", "sqlite"])
@pytest.mark.parametrize("month", ["March", "May"])
def test_a_state_asserted_before_the_span_answers_it(month: str, engine_kind: str, tmp_path) -> None:
    engine = _residence_engine(tmp_path if engine_kind == "sqlite" else None)
    result = engine.retrieve(
        f"Where did I live in {month} 2025?", tenant_id=TENANT, record_access=False,
        filt={"evaluated_at": "2025-12-01T12:00:00+00:00"},
    )
    assert result.abstained is False
    texts = [hit.text for hit in result.hits]
    assert texts[0] == "I live in Boston."
    assert result.hits[0].metadata["temporal_match"]["axis"] == "state"
    # The later value is still returned, after the one in force, marked as outside the span.
    seattle = next(hit for hit in result.hits if hit.text == "I moved to Seattle.")
    assert texts.index("I moved to Seattle.") > 0 and seattle.metadata["temporal_fallback"] is True


def test_an_event_before_the_span_does_not_answer_it() -> None:
    result = _residence_engine().retrieve(
        "What did I adopt in May 2025?", tenant_id=TENANT, record_access=False,
        filt={"evaluated_at": "2025-12-01T12:00:00+00:00"},
    )
    assert result.abstained is True

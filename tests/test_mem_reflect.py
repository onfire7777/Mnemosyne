from __future__ import annotations

from typing import Any

from mnemosyne.answering import (
    AnswerReadContext,
    AnswerRequest,
    GroundedAnswerOrchestrator,
)
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.observations import Observation, ProofQuote
from mnemosyne.providers.extractive_decomposer import ExtractiveQueryDecomposer


class RecordingReader:
    def __init__(self, quote: str | None = None):
        self.quote = quote
        self.reads: list[dict[str, Any]] = []

    def read(self, payload):
        self.reads.append(payload)
        for row in payload["evidence"]:
            if self.quote and self.quote in row["content"]:
                return {"claims": [{"spans": [{"cid": row["cid"], "quote": self.quote}]}],
                        "unresolved": False}
        return {"claims": [], "unresolved": True}


def _observe(engine, text: str, subject: str) -> str:
    cid = engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="chat", content=text,
        access_policy={"tenant": "t", "allow_principals": ["u"]},
    ))
    engine.observation_upsert(Observation(
        tenant_id="t", user_id="u", subject=subject, topic="note", content=text,
        branch="main", proof_quotes=[ProofQuote(cid=cid, quote=text, start=0, end=len(text))],
        source_evidence_cids=[cid], independent_source_count=2, standing=0.85,
    ))
    return cid


def _answer(engine, question: str, reader: RecordingReader):
    request = AnswerRequest(question, AnswerReadContext(tenant_id="t", user_id="u"))
    return GroundedAnswerOrchestrator(engine, ExtractiveQueryDecomposer()).answer(
        request, reader, hierarchy_first=True
    )


def test_hierarchy_observation_needs_reader_validation_and_is_capped():
    engine = LocalMemoryEngine()
    passport = _observe(engine, "My passport renewal took six weeks.", "passport")
    _observe(engine, "My dentist appointment is every six months.", "dentist")

    # Near miss sharing one term: the reader is consulted and the answer abstains.
    reader = RecordingReader()
    result = _answer(engine, "When does my gym membership renewal come up?", reader)
    assert reader.reads
    assert result.abstained is True and not result.claims

    # Paraphrase answered by a reader-selected span, cited to the observation source.
    reader = RecordingReader("six weeks")
    result = _answer(engine, "How long did the passport renewal take?", reader)
    assert result.abstained is False
    assert result.answer == "six weeks"
    assert result.claims[0].evidence_cids == (passport,)
    assert result.trace.hops[0].channels == ("hierarchy:observation",)

    # Many weak matches: the reader sees at most the per-layer cap, never all of them.
    for index in range(40):
        _observe(engine, f"Renewal reminder number {index} for item {index}.", f"item{index}")
    reader = RecordingReader()
    result = _answer(engine, "When does my gym membership renewal come up?", reader)
    assert len(reader.reads[0]["evidence"]) <= 5
    assert result.abstained is True


def _seed(engine, text: str, user: str = "u") -> str:
    return engine.append_evidence(Evidence(
        tenant_id="t", user_id=user, actor="user", source_type="chat", content=text,
        access_policy={"tenant": "t", "allow_principals": [user]},
    ))


def test_assembly_uses_the_question_and_truncates_instead_of_failing_on_busy_stores():
    engine = LocalMemoryEngine()
    owner = _seed(engine, "Ada owns project Zephyr.")
    launch = _seed(engine, "Project Zephyr launches Friday.")
    refund = _seed(engine, "Our refund policy allows returns within thirty days.")
    topics = ["painting", "hiking", "cooking", "chess", "running", "gardening", "jazz", "sailing"]
    for index in range(300):
        topic = topics[index % len(topics)]
        _seed(engine, f"Note {index}: she enjoys {topic} on weekends with friend number {index}.")
    context = AnswerReadContext(tenant_id="t", user_id="u")
    orchestrator = GroundedAnswerOrchestrator(engine, ExtractiveQueryDecomposer())

    two_hop = orchestrator.assemble(AnswerRequest("When does Ada's project launch?", context))
    assert two_hop.failure_kind is None and not two_hop.abstained
    assert {owner, launch} <= {row.cid for row in two_hop.evidence}
    assert len(two_hop.evidence) <= orchestrator.limits.max_evidence
    # Rank-ordered truncation is deterministic, so the replay reproduces it.
    assert orchestrator.assemble(AnswerRequest("When does Ada's project launch?", context)) == two_hop

    # A deny-term question with no hop-0 anchor still retrieves by the question itself.
    policy = orchestrator.assemble(AnswerRequest("What is our refund policy?", context))
    assert refund in {row.cid for row in policy.evidence}


def test_abstention_premise_check_does_not_scan_the_whole_tenant(monkeypatch):
    engine = LocalMemoryEngine()
    for index in range(400):
        _seed(engine, f"Entry {index} records a quiet afternoon walk number {index}.")
    calls = 0
    original = engine.get_evidence

    def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(engine, "get_evidence", counting)
    result = _answer(engine, "zqxv?", RecordingReader())
    assert result.abstained is True
    assert calls < 400

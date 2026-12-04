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

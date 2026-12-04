from __future__ import annotations

import pytest

from mnemosyne.answering import AnswerRequest, GroundedAnswerOrchestrator
from tests.test_grounded_answering import RecordingDecomposer, _context, _engine


class QuotingReader:
    """Quote the first row that contains the term, whatever its CID."""

    def __init__(self, term: str) -> None:
        self.term = term
        self.calls: list[dict[str, object]] = []

    def read(self, payload: dict[str, object]) -> object:
        self.calls.append(payload)
        cid = next(row["cid"] for row in payload["evidence"] if self.term in row["content"])  # type: ignore[index, union-attr]
        return {"claims": [{"spans": [{"cid": cid, "quote": self.term}]}], "unresolved": False}


def test_answer_runs_two_deep_retrievals_per_query_and_assemble_keeps_its_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _engine()
    original = engine.retrieve
    queries: list[str] = []

    def counting(query: str, *args: object, **kwargs: object):
        queries.append(query)
        return original(query, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(engine, "retrieve", counting)
    orchestrator = GroundedAnswerOrchestrator(engine, RecordingDecomposer({"queries": []}))
    request = AnswerRequest(question="Ada", context=_context())
    result = orchestrator.answer(request, QuotingReader("Ada"))
    assert not result.abstained
    distinct = set(queries)
    assert len(queries) == 2 * len(distinct)
    queries.clear()
    assert not orchestrator.assemble(request).abstained
    assert len(queries) == 2 * len(set(queries))  # public assemble still replays

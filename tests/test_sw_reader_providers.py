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


def _chat_engine(contents: list[str]):
    from datetime import UTC, datetime

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence

    engine = LocalMemoryEngine()
    for index, content in enumerate(contents):
        engine.append_evidence(
            Evidence(
                tenant_id="tenant-a", user_id="user-a", actor="user", source_type="chat",
                source_identity="chat-source", session_id=f"s{index}",
                created_at=datetime(2026, 7, 1 + index, tzinfo=UTC), content=content,
                metadata={"episode": {"session_id": f"s{index}", "source_identity": "chat-source", "turn_index": 0}},
                access_policy={"tenant": "tenant-a", "allow_principals": ["user-a"], "purposes": ["support"]},
            )
        )
    return engine


def _filler(seed: int, sentences: int) -> str:
    words = "the river walked morning coffee table window garden paper music quiet street lamp bridge city".split()
    return " ".join(
        " ".join(words[(seed + i * 7 + j * 3) % len(words)] for j in range(12)).capitalize() + "."
        for i in range(sentences)
    )


def test_evidence_pack_gives_a_long_record_up_to_three_cited_windows_and_exact_truncation() -> None:
    from mnemosyne.answering import AnswerLimits, reflect_evidence_pack

    passages = [
        "My sister Clara adopted a beagle named Biscuit.",
        "Clara later said the beagle Biscuit loves the beach.",
        "In June Clara entered Biscuit the beagle in a dog show.",
    ]
    long_record = " ".join(
        [_filler(1, 40), passages[0], _filler(2, 60), passages[1], _filler(3, 60), passages[2], _filler(4, 40)]
    )
    engine = _chat_engine([long_record, *(_filler(i, 3) for i in range(5, 9))])
    pack = reflect_evidence_pack(
        engine, AnswerRequest(question="What do I know about Clara's beagle Biscuit?", context=_context())
    )["evidence_pack"]
    for passage in passages:
        assert passage in pack["text"]
    cids = {item["id"].split("@")[0] for item in pack["items"] if "Biscuit" in " ".join(item.get("text", "").split())}
    assert len(cids) == 1 and len(pack["citation_map"]) == 5
    assert len(pack["text"]) <= AnswerLimits().max_characters
    assert pack["truncated"] is False and pack["omitted"] == 0

    visits = [f"I visited the aquarium with Mo on trip {n}." for n in range(6)]
    pack = reflect_evidence_pack(
        _chat_engine(visits),
        AnswerRequest(question="How many times did I visit the aquarium?", context=_context()),
        limits=AnswerLimits(max_evidence=4),
    )
    admitted = {cid for hop in pack["hops"] for cid in hop["retrieved_cids"]}
    assert 0 < len(admitted) <= 4
    assert pack["evidence_pack"]["truncated"] is True
    assert pack["evidence_pack"]["omitted"] == len(visits) - len(admitted)


def test_consolidated_fact_holds_from_its_source_time_with_engine_derived_event_time() -> None:
    from datetime import UTC, datetime

    from mnemosyne.consolidation import ConsolidationJob, _PreparedFact
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence

    engine = LocalMemoryEngine()

    def said(text: str, day: int) -> str:
        return engine.append_evidence(Evidence(
            "t", "u", "user", "chat", text, created_at=datetime(2026, 3, day, 12, tzinfo=UTC),
            access_policy={"tenant": "t"},
        ))

    def consolidate(obj: str, cid: str) -> None:
        job = ConsolidationJob("t", obj, "Ada lives in", "Ada", "lives in", obj, [cid])
        _PreparedFact(job, None, {"tenant": "t"}).apply(engine, "main")

    newer = said("Ada moved to Oslo yesterday.", 20)
    older = said("Ada lives in Lima.", 2)
    consolidate("Oslo", newer)
    consolidate("Lima", older)  # a late pass over an older statement
    state = {row["object"]: row for row in engine.export_tenant("t")["assertions"]}
    assert state["Oslo"]["status"] == "active"
    assert state["Oslo"]["valid_from"].startswith("2026-03-20T12:00")
    assert state["Oslo"]["calibration"]["qualifiers"]["temporal_precision"] == "day"
    assert str(state["Oslo"]["calibration"]["qualifiers"]["occurrence_start"]).startswith("2026-03-19")
    assert state["Lima"]["status"] == "superseded"
    assert state["Lima"]["valid_from"].startswith("2026-03-02T12:00")
    assert "qualifiers" not in state["Lima"]["calibration"]


def test_role_llm_extractor_sees_whole_dated_rows_and_cites_its_source_row(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_phase3_provider_profiles import _load_role_llm

    role_llm = _load_role_llm()
    long_row = "word " * 400 + "The decision: Ada moved to Oslo yesterday."
    evidence = [
        {"cid": "a" * 64, "created_at": "2026-03-20T12:00:00+00:00", "content": long_row},
        {"cid": "b" * 64, "created_at": "2026-03-21T09:00:00+00:00", "content": "Bo likes tea."},
    ]
    seen: list[str] = []

    def chat(_system: str, user: str, _key: str, **_: object) -> dict:
        seen.append(user)
        return {"candidates": [
            {"subject": "Ada", "predicate": "moved to", "object": "Oslo on 2026-03-19", "source": "a" * 12},
            {"subject": "Bo", "predicate": "likes", "object": "tea", "source": "(" + "b" * 12 + ")"},
            {"subject": "Cy", "predicate": "is", "object": "unsourced"},
        ]}

    monkeypatch.setattr(role_llm, "_chat", chat)
    result = role_llm.candidate_extractor({"evidence": evidence})
    assert "The decision: Ada moved to Oslo yesterday." in seen[0]
    assert f"({'a' * 12}, 2026-03-20)" in seen[0]
    assert [row["source_evidence_cids"] for row in result["candidates"]] == [["a" * 64], ["b" * 64]]

    monkeypatch.setattr(role_llm, "_chat", lambda *_a, **_k: {"candidates": [
        {"subject": "Bo", "predicate": "likes", "object": "tea"}]})
    [single] = role_llm.candidate_extractor({"evidence": evidence[1:]})["candidates"]
    assert "source_evidence_cids" not in single  # the engine attributes a one-row batch itself

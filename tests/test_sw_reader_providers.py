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


@pytest.mark.parametrize(
    ("operation", "quotes", "answer"),
    [("count", ["a", "b", "c"], "3"), ("date_diff", ["2026-03-01", "2026-02-20"], "9")],
)
def test_synthesizer_counts_spans_and_diffs_iso_days(operation: str, quotes: list[str], answer: str) -> None:
    from mnemosyne.providers.deterministic_synthesis import DeterministicSynthesizer

    spans = [{"cid": f"c{index}", "quote": quote} for index, quote in enumerate(quotes)]
    assert DeterministicSynthesizer().synthesize({"operation": operation, "spans": spans})["answer"] == answer


@pytest.mark.parametrize(
    "quotes", [["2026-03-01"], ["2026-03-01", "2026-03-02", "2026-03-03"], ["2026-3-01", "2026-03-02"], ["2026-02-30", "2026-03-01"]]
)
def test_date_diff_needs_exactly_two_strict_iso_days(quotes: list[str]) -> None:
    from mnemosyne.providers.deterministic_synthesis import DeterministicSynthesisError, DeterministicSynthesizer

    spans = [{"cid": f"c{index}", "quote": quote} for index, quote in enumerate(quotes)]
    with pytest.raises(DeterministicSynthesisError):
        DeterministicSynthesizer().synthesize({"operation": "date_diff", "spans": spans})


def _dated_store(rows: list[tuple[str, int, str]], *, project: bool = False):
    from datetime import UTC, datetime
    from hashlib import sha256

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.memory_formation import project_direct_user_memory
    from mnemosyne.models import Evidence

    engine = LocalMemoryEngine()
    cids = []
    for text, day, session in rows:
        cid = engine.append_evidence(Evidence(
            tenant_id="t", user_id="u", actor="user", source_type="chat", content=text,
            created_at=datetime(2026, 3, day, 9, tzinfo=UTC), trust_tier=1, session_id=session,
            document_segment_id=sha256(text.encode()).hexdigest(),
            access_policy={"tenant": "t", "allow_principals": ["u"]},
        ))
        if project:
            project_direct_user_memory(engine, "t", cid)
        cids.append(cid)
    return engine, cids


def _answer(engine, question: str, reader):
    from mnemosyne.answering import AnswerReadContext
    from mnemosyne.providers.extractive_decomposer import ExtractiveQueryDecomposer

    return GroundedAnswerOrchestrator(engine, ExtractiveQueryDecomposer()).answer(
        AnswerRequest(question, AnswerReadContext(tenant_id="t", user_id="u")), reader
    )


class ScriptedReader:
    def __init__(self, claim) -> None:
        self.claim = claim
        self.payloads: list[dict[str, object]] = []

    def read(self, payload):
        self.payloads.append(payload)
        return {"claims": [self.claim(payload["evidence"])], "unresolved": False}


@pytest.mark.parametrize("sessions", [("a", "z"), ("z", "a")])
def test_reader_rows_are_dated_flag_supersession_and_run_oldest_first(sessions: tuple[str, str]) -> None:
    engine, (old, new) = _dated_store(
        [("I live in Paris.", 1, sessions[0]), ("I moved to Berlin.", 9, sessions[1])], project=True
    )
    reader = ScriptedReader(lambda rows: {"spans": [{"cid": rows[-1]["cid"], "quote": "Berlin"}]})
    result = _answer(engine, "Where do I live?", reader)
    rows = reader.payloads[0]["evidence"]
    assert all(set(row) == {"cid", "content", "date", "superseded"} for row in rows)
    assert [(row["cid"], row["date"], row["superseded"]) for row in rows] == [
        (old, "2026-03-01", True), (new, "2026-03-09", False)
    ]
    assert result.answer == "Berlin"


def test_reader_uses_effective_time_keeps_ties_in_turn_order_and_puts_undated_last():
    from mnemosyne.answering import AnswerEvidence, _reader_rows

    rows = _reader_rows([
        AnswerEvidence("missing", "unknown", None, None, None, 0),
        AnswerEvidence("later", "later", None, None, None, 0, created_at="2026-03-01T09:00:01Z"),
        AnswerEvidence("z", "first", "chat", "s", 0, 0, created_at="2026-03-02",
                       valid_from="2026-03-01T10:00+01:00"),
        AnswerEvidence("a", "second", "chat", "s", 1, 0, created_at="2026-03-01T09:00Z"),
    ])
    assert [row["cid"] for row in rows] == ["z", "a", "later", "missing"]
    assert [row["date"] for row in rows] == ["2026-03-01"] * 3 + [None]


def test_record_date_operations_answer_when_and_how_long_between_rows() -> None:
    engine, (flight, dentist) = _dated_store(
        [("I flew to Lisbon today.", 20, "s2"), ("I had my dentist appointment today.", 2, "s1")]
    )

    def between(rows):
        spans = [{"cid": row["cid"], "quote": "today"} for row in rows if row["cid"] in (dentist, flight)]
        return {"synthesis": {"operation": "days_between_records", "spans": spans}}

    result = _answer(engine, "How many days between my dentist appointment and my Lisbon flight?", ScriptedReader(between))
    assert result.answer == "18" and result.claims[0].synthesis_operation == "days_between_records"
    result = _answer(engine, "When did I fly to Lisbon?", ScriptedReader(
        lambda rows: {"synthesis": {"operation": "recorded_date", "spans": [{"cid": flight, "quote": "Lisbon"}]}}
    ))
    assert result.answer == "2026-03-20"
    # Without recorded days the operations fail closed.
    with pytest.raises(ValueError):
        GroundedAnswerOrchestrator._claims(
            {"claims": [{"synthesis": {"operation": "recorded_date", "spans": [{"cid": "a", "quote": "x"}]}}],
             "unresolved": False},
            {"a": "x"},
        )


def test_role_llm_maps_flat_reader_claims_and_compact_reader_accepts_dated_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_compact_answering_provider import _FixtureTransport, _provider
    from tests.test_phase3_provider_profiles import _load_role_llm

    role_llm = _load_role_llm()
    monkeypatch.setattr(role_llm, "_model_content_digest", lambda: "a" * 64)
    evidence = [
        {"cid": "c1", "content": "I went to the aquarium.", "date": "2026-03-01", "superseded": False},
        {"cid": "c2", "content": "Aquarium again today.", "date": "2026-03-04", "superseded": False},
    ]
    monkeypatch.setattr(role_llm, "_chat_once", lambda *_a, **_k: {"claims": [
        {"operation": "count", "spans": [{"cid": "c1", "quote": "aquarium"}, {"cid": "c2", "quote": "Aquarium"}]},
        {"operation": "quote", "spans": [{"cid": "c2", "quote": "today"}]},
    ]})
    claims = role_llm.grounded_reader({"question": "How many?", "evidence": evidence})["claims"]
    assert claims == [
        {"synthesis": {"operation": "count", "spans": [{"cid": "c1", "quote": "aquarium"}, {"cid": "c2", "quote": "Aquarium"}]}},
        {"spans": [{"cid": "c2", "quote": "today"}]},
    ]
    monkeypatch.setattr(role_llm, "_chat_once", lambda *_a, **_k: {"claims": [{"operation": "guess", "spans": [{"cid": "c1", "quote": "I"}]}]})
    with pytest.raises(ValueError, match="schema"):
        role_llm.grounded_reader({"question": "q", "evidence": evidence})

    transport = _FixtureTransport()
    _provider(transport).read({"question": "What?", "evidence": [{"cid": "e1", "content": "Paris is sunny.", "date": None, "superseded": False}]})
    assert transport.requests[-1]["payload"]["evidence"] == [{"cid": "e1", "content": "Paris is sunny."}]


def test_mental_model_keeps_a_record_date_answer_ready(tmp_path) -> None:
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.mental_models import MentalModelService
    from tests.test_mental_models import CTX, Provider, source

    engine = LocalMemoryEngine(tmp_path / "store.json")
    cid = source(engine, "I flew to Lisbon today.")

    class DateReader(Provider):
        def read(self, payload):
            return {"claims": [{"synthesis": {"operation": "recorded_date", "spans": [{"cid": cid, "quote": "Lisbon"}]}}],
                    "unresolved": False}

    service = MentalModelService(engine, DateReader)
    model_id = service.create(CTX, "flight", "When did I fly to Lisbon?")["model_id"]
    result = service.refresh(CTX, model_id)
    assert result["status"] == "ready" and result["answer"] == engine.get_evidence("t", cid).created_at.date().isoformat()
    assert service.get(CTX, model_id)["status"] == "ready"

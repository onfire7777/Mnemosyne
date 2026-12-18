from __future__ import annotations

from typing import Any

import pytest

from mnemosyne.answering import (
    AgenticReflectController,
    AnswerReadContext,
    AnswerRequest,
    GroundedAnswerOrchestrator,
)
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.observations import Observation, ProofQuote
from mnemosyne.providers.extractive_decomposer import ExtractiveQueryDecomposer
from tests.records import seed_evidence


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
    cid = seed_evidence(engine, "t", "u", text, access_policy={"tenant": "t", "allow_principals": ["u"]})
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


@pytest.mark.parametrize("kind", ["observation", "knowledge_page"])
def test_assembly_rechecks_stale_synthesized_hits_after_access_is_withdrawn(kind, monkeypatch):
    from types import SimpleNamespace

    from mnemosyne.knowledge_pages import KnowledgePage

    engine = LocalMemoryEngine()
    text = "Atlas moves into the blue warehouse."
    cid = _observe(engine, text, "atlas")
    page = KnowledgePage("t", "atlas/move", "Atlas relocation", text, user_id="u", source_evidence_cids=[cid])
    engine.knowledge_page_create(page)
    ctx = AnswerReadContext(tenant_id="t", user_id="u")
    result = engine.lexical_search("Atlas", 10, {**ctx.to_filter(), "include_synthesized": True})
    hit, = [h for h in result if h.kind == kind]
    frozen = SimpleNamespace(hits=[hit], abstained=False, explain={})
    monkeypatch.setattr(engine, "retrieve", lambda *a, **kw: frozen)
    reader = GroundedAnswerOrchestrator(engine, ExtractiveQueryDecomposer())
    assert reader._retrieve("Atlas", ctx)[0] == [cid]
    if kind == "observation":
        row = engine.observation_get("t", hit.id)
        row.access_policy = {"allow_principals": ["bob"]}
        engine.observation_upsert(row)
    else:
        page.access_policy = {"allow_principals": ["bob"]}
        engine.knowledge_page_update(page)
    assert not reader._retrieve("Atlas", ctx)[0]


def test_reader_cannot_return_an_observation_withdrawn_during_synthesis():
    engine = LocalMemoryEngine()
    cid = _observe(engine, "My passport renewal took six weeks.", "passport")

    class Reader(RecordingReader):
        def read(self, payload):
            answer = super().read(payload)
            assert engine.forget("t", cid)["erased"]
            return answer

    reader = Reader("six weeks")
    result = _answer(engine, "How long did the passport renewal take?", reader)
    assert reader.reads and result.abstained and not result.evidence
    assert result.failure_kind == "replay_drift"


def test_decomposer_cannot_forward_withdrawn_evidence_to_the_reader():
    engine = LocalMemoryEngine()
    cid = seed_evidence(engine, "t", "u", "Reykjavik.")
    removed = []

    class Decomposer:
        def decompose(self, payload):
            if payload["evidence"] and not removed:
                removed.append(engine.forget("t", cid)["erased"])
            return {"queries": []}

    reader = RecordingReader("Reykjavik")
    request = AnswerRequest("Reykjavik", AnswerReadContext(tenant_id="t", user_id="u"))
    result = GroundedAnswerOrchestrator(engine, Decomposer()).answer(request, reader)
    assert removed == [True] and result.abstained
    assert not reader.reads
    assert result.failure_kind == "replay_drift"


@pytest.mark.parametrize("layer", ["observations", "knowledge_pages"])
@pytest.mark.parametrize("withdraw", [False, True])
def test_reflection_keeps_only_current_context_on_reader_abstention(withdraw, layer):
    from mnemosyne.knowledge_pages import KnowledgePage

    engine = LocalMemoryEngine()
    text = "My passport renewal took six weeks."
    if layer == "observations":
        cid = _observe(engine, text, "passport")
    else:
        cid = _seed(engine, text)
        page = KnowledgePage("t", "passport/renewal", "Passport renewal", text, user_id="u", source_evidence_cids=[cid])
        engine.knowledge_page_create(page)
    context = AnswerReadContext(tenant_id="t", user_id="u")
    request = AnswerRequest("How long did my passport renewal take?", context)

    class Reader(RecordingReader):
        def reflect_step(self, payload):
            if payload["iteration"] == 1:
                return {"tool": f"search_{layer}"}
            assert "six weeks" in payload["compiled_context"]
            if payload["iteration"] == 2:
                return {"tool": "recall_facts", "query": "six weeks"}
            return {"tool": "done"}

        def read(self, payload):
            if withdraw:
                if layer == "observations":
                    row, = engine.observation_list("t", branch="main", user_id="u")
                    row.access_policy = {"allow_principals": ["bob"]}
                    engine.observation_upsert(row)
                else:
                    page.access_policy = {"allow_principals": ["bob"]}
                    engine.knowledge_page_update(page)
            return super().read(payload)

    reader = Reader()
    result = AgenticReflectController(engine, reader=reader).reflect(request, adaptive_synthesis=False)
    assert reader.reads and result.answer.abstained
    assert engine.get_evidence("t", cid).content.endswith("six weeks.")
    if withdraw:
        assert result.answer.failure_kind == "replay_drift"
        assert "six weeks" not in str(result) and cid not in str(result)
    else:
        assert result.answer.failure_kind is None
        assert "six weeks" in result.compiled_context["text"]
        assert [step.tool for step in result.steps] == [f"search_{layer}", "recall_facts", "done"]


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


def test_hierarchy_fills_the_verified_window_after_denials_without_reading_the_tail(monkeypatch):
    from mnemosyne.answering import resolve_hierarchical_evidence

    engine = LocalMemoryEngine()
    texts = [f"Orion deployment number {i} completed." for i in range(40)]
    cids = [_observe(engine, text, "orion") for text in texts]
    ctx = AnswerReadContext("t", user_id="u")
    # Identical scores retain newest-first order. A denied source cannot take one of the five answer slots.
    denied = cids[-1]
    original = engine.export_tenant_filtered
    seen = set()

    def read(tenant, context, ids=None):
        result = original(tenant, context, ids)
        if ids:
            seen.update(ids)
        result["evidence"] = [ev for ev in result["evidence"] if ev["cid"] != denied]
        return result

    monkeypatch.setattr(engine, "export_tenant_filtered", read)
    result = resolve_hierarchical_evidence(engine, "Orion deployment", ctx)
    assert [row["content"] for row in result["observations"]] == texts[-2:-7:-1]
    assert set(result["evidence_cids"]) == set(cids[-6:-1])
    assert len(seen) <= 10 and denied in seen


def test_warm_observations_apply_expiry_per_reader_without_changing_storage(monkeypatch):
    import mnemosyne.access_policy as policy
    from mnemosyne.answering import cached_active_observations

    engine = LocalMemoryEngine()
    ctx = AnswerReadContext("t", user_id="u")
    expiry = "2099-01-15T12:00:00Z"
    for name, acl in (("permanent", {}), ("first", {"expires_at": expiry}),
                      ("other", {"allow_principals": ["v"]}), ("second", {"expires_at": expiry})):
        engine.observation_upsert(Observation("t", "u", name, "test", name, access_policy=acl))

    def available():
        return [row["subject"] for row, _, _ in cached_active_observations(engine, "t", "main", "u", ctx.to_filter())]

    assert available() == ["second", "first", "permanent"]
    monkeypatch.setattr(policy, "_expired", lambda value: value == expiry)
    assert available() == ["permanent"]


def _seed(engine, text: str, user: str = "u") -> str:
    return seed_evidence(engine, "t", user, text, access_policy={"tenant": "t", "allow_principals": [user]})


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


def test_reflect_without_a_configured_reader_returns_a_dated_evidence_pack(monkeypatch):
    from datetime import UTC, datetime

    from mnemosyne.mcp_tools import MemoryTools

    for key in ("MNEMOSYNE_GROUNDED_READER_PROVIDER", "MNEMOSYNE_QUERY_DECOMPOSER_PROVIDER",
                "MNEMOSYNE_GROUNDED_READER_COMMAND", "MNEMOSYNE_QUERY_DECOMPOSER_COMMAND"):
        monkeypatch.delenv(key, raising=False)
    engine = LocalMemoryEngine()
    visits = []
    for day in (20, 3, 11):
        visits.append(seed_evidence(
            engine, "t", "u", f"I visited the climbing gym on March {day}.",
            created_at=datetime(2026, 3, day, tzinfo=UTC),
            access_policy={"tenant": "t", "allow_principals": ["u"]},
        ))
    _seed(engine, "Other user's climbing gym visit.", user="other")

    result = MemoryTools(engine).reflect("t", "How many times did I visit the climbing gym?", user_id="u")
    pack = result["evidence_pack"]
    assert result["mode"] == "evidence_pack" and result["abstained"] is False
    assert result["claims"] == [] and result["reader"] == {}
    assert [item["id"] for item in pack["items"]] == [visits[1], visits[2], visits[0]]
    assert "Other user" not in pack["text"]
    assert set(pack["citation_map"].values()) == set(visits)


class QuoteEveryRowReader:
    disclosure = {"query_decomposer": {"model": "test"}, "grounded_reader": {"model": "test"}}

    def decompose(self, payload):
        return ExtractiveQueryDecomposer().decompose(payload)

    def read(self, payload):
        return {"claims": [{"spans": [{"cid": row["cid"], "quote": row["content"]}]}
                           for row in payload["evidence"]], "unresolved": False}


def test_same_day_correction_reaches_the_reader_last_and_replaces_saved_answer(engine):
    from datetime import datetime
    from uuid import uuid4
    from mnemosyne.mental_models import MentalModelService

    tenant = "correction-" + uuid4().hex
    context = AnswerReadContext(tenant_id=tenant, user_id="alice", role="agent")
    received = []

    class LatestStatement(QuoteEveryRowReader):
        def read(self, payload):
            rows = payload["evidence"]
            received.append([row["cid"] for row in rows])
            return super().read({"evidence": rows[-1:]})

    def record(day, session, at):
        return seed_evidence(
            engine, tenant, "alice", f"Project Zephyr launches {day}.",
            session_id=session, created_at=datetime.fromisoformat(at),
            access_policy={"tenant": tenant, "allow_principals": ["alice"]},
        )

    service = MentalModelService(engine, LatestStatement)
    original = record("Friday", "z", "2026-02-03T10:00:00+02:00")
    model = service.create(context, "Zephyr", "When does Project Zephyr launch?")["model_id"]
    assert service.refresh(context, model)["source_evidence_cids"] == [original]
    correction = record("Tuesday", "a", "2026-02-03T08:05:00+00:00")
    assert service.get(context, model)["status"] == "stale"
    current = service.get(context, model, refresh_if_stale=True)
    assert current["answer"] == "Project Zephyr launches Tuesday."
    assert [claim["evidence_cids"] for claim in current["claims"]] == [[correction]]
    assert set(current["source_evidence_cids"]) == {original, correction}
    assert received == [[original], [original, correction]]


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_reflect_flags_claims_citing_a_superseded_row(kind, tmp_path):
    from datetime import UTC, datetime, timedelta
    from hashlib import sha256

    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.memory_formation import project_direct_user_memory
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = LocalMemoryEngine() if kind == "local" else SqliteEngine(tmp_path / "memory")
    cids = []
    for day, text in enumerate(("I live in Paris.", "I moved to Berlin.")):
        cid = engine.append_evidence(Evidence(
            tenant_id="t", user_id="alice", actor="user", source_type="chat", content=text,
            created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=day), trust_tier=1,
            document_segment_id=sha256(text.encode()).hexdigest(),
            access_policy={"tenant": "t", "allow_principals": ["alice"]},
        ))
        project_direct_user_memory(engine, "t", cid)
        cids.append(cid)
    old, new = cids
    tools = MemoryTools(engine, grounded_provider_factory=QuoteEveryRowReader)
    result = tools.reflect("t", "Where do I live?", user_id="alice", hierarchy_first=False)
    by_cid = {claim["evidence_cids"][0]: claim for claim in result["claims"]}
    assert by_cid[old]["superseded_by"] == [new]
    assert by_cid[old]["evidence_dates"] == {old: "2026-01-01"}
    assert "superseded_by" not in by_cid[new]
    engine.close()


def test_half_configured_reader_commands_still_raise(monkeypatch):
    from mnemosyne.mcp_tools import MemoryTools

    for key in ("MNEMOSYNE_GROUNDED_READER_PROVIDER", "MNEMOSYNE_QUERY_DECOMPOSER_PROVIDER",
                "MNEMOSYNE_QUERY_DECOMPOSER_COMMAND"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MNEMOSYNE_GROUNDED_READER_COMMAND", "reader")
    engine = LocalMemoryEngine()
    _seed(engine, "I visited the climbing gym.")
    with pytest.raises(ValueError, match="reflect.*provider.*configur"):
        MemoryTools(engine).reflect("t", "Did I visit the climbing gym?", user_id="u")

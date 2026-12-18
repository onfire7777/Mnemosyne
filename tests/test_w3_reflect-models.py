from __future__ import annotations

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Evidence
from mnemosyne.sqlite_engine import SqliteEngine
from tests.test_reflect import FixtureProvider


def _seed(engine, content, *, actor="user", **extra):
    return engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor=actor, source_type="chat", content=content,
        branch="main", trust_tier=0, access_policy={"tenant": "t", "allow_principals": ["u"]},
        **extra,
    ))


def test_reflect_abstention_never_carries_uncited_premise_text():
    engine = LocalMemoryEngine()
    _seed(engine, "Book me a trip for the conference in May, please.")
    _seed(engine, "Your trip to Austin is booked; you stay at the Driskill hotel.", actor="assistant")
    _seed(engine, "I took a trip to Denver last spring for work.")
    tools = MemoryTools(engine, grounded_provider_factory=FixtureProvider)
    for question in ("Where did I stay on my trip to Austin?", "Which hotel do I stay at on my trip to Austin?"):
        result = tools.reflect("t", question, user_id="u")
        assert "does not mention" not in result["answer"]
        assert not result["answer"] or result["claims"]


ZEPHYR_Q = "When does Project Zephyr launch?"


def _mm_tools(engine):
    from tests.test_mental_models import Provider

    provider = Provider()
    return MemoryTools(engine, grounded_provider_factory=lambda: provider)


def _reader(engine):
    from mnemosyne.answering import AnswerReadContext

    return AnswerReadContext(tenant_id="t", user_id="u", role="reader",
                             max_trust_tier=engine.policy.max_trust_tier)


def _delivered(tools, engine, query=ZEPHYR_Q):
    return [m["model_id"] for m in tools._read_synthesized_context(engine, _reader(engine), query)[1]]


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_agent_created_mental_model_is_delivered_to_readers(kind, tmp_path):
    from mnemosyne.answering import AgenticReflectController, AnswerRequest

    engine = LocalMemoryEngine() if kind == "local" else SqliteEngine(tmp_path / "s")
    _seed(engine, "Project Zephyr launches Friday.")
    tools = _mm_tools(engine)
    mid = tools.mental_model_create("t", "u", "Zephyr launch", ZEPHYR_Q)["model_id"]
    refreshed = tools.mental_model_refresh("t", "u", mid)
    assert refreshed["status"] == "ready" and refreshed["refreshed_at"]
    assert _delivered(tools, engine) == [mid]
    result = AgenticReflectController(engine).reflect(AnswerRequest(ZEPHYR_Q, _reader(engine)))
    assert result.resolved_layer == "mental_model" and result.custody_verified
    assert result.answer.answer == "Friday"
    assert [step.tool for step in result.steps] == ["search_mental_models", "done"]
    # A model pinned to a past instant is not delivered to a present-time reader.
    pinned = tools.mental_model_create("t", "u", "Zephyr then", ZEPHYR_Q, as_of="2099-01-01T00:00:00+00:00")
    tools.mental_model_refresh("t", "u", pinned["model_id"], as_of="2099-01-01T00:00:00+00:00")
    assert _delivered(tools, engine) == [mid]


def test_mental_model_citing_evidence_above_reader_ceiling_is_withheld():
    engine = LocalMemoryEngine()
    _seed(engine, "Project Zephyr launches Tuesday.", sensitivity=2)
    tools = _mm_tools(engine)
    mid = tools.mental_model_create("t", "u", "Zephyr launch", ZEPHYR_Q)["model_id"]
    assert tools.mental_model_refresh("t", "u", mid)["answer"] == "Tuesday"
    assert _delivered(tools, engine) == []


def test_present_status_mental_model_question_needs_no_as_of():
    engine = LocalMemoryEngine()
    _seed(engine, "I use Helix as my editor.")
    tools = _mm_tools(engine)
    created = tools.mental_model_create("t", "u", "Editor", "What editor do I use now?")
    assert created["status"] == "pending"
    with pytest.raises(ValueError, match="as_of"):
        tools.mental_model_create("t", "u", "Recent", "What did I edit in the last 2 hours?")


def test_locate_quote_folds_whitespace_and_quote_marks_but_rejects_fabrication():
    from mnemosyne.answering import locate_quote

    content = "Project Zephyr launches Friday.\nThe launch  venue is the “Oakland” office."
    expected = {"The launch venue is": "The launch  venue is",
                'the "Oakland" office': "the \u201cOakland\u201d office",
                "Friday. The launch": "Friday.\nThe launch"}
    for quote, original in expected.items():
        start, end = locate_quote(content, quote)
        assert content[start:end] == original
    assert locate_quote(content, "launches Monday") is None
    assert locate_quote("a  b a\tb", "a b") is None  # folded match is ambiguous
    assert locate_quote("x a  b", "a b", unique=True) == (2, 6)


def test_reader_proposal_keeps_grounded_claims_and_reports_dropped():
    import hashlib

    import pytest as _pytest

    from mnemosyne.answering import GroundedAnswerOrchestrator

    content = "Project Zephyr launches Friday.\nThe launch  venue is the Oakland office."
    proposal = {"claims": [
        {"spans": [{"cid": "c", "quote": "Friday"}]},
        {"spans": [{"cid": "c", "quote": "The launch venue is the Oakland office."}]},
        {"spans": [{"cid": "c", "quote": "launches Monday"}]},
    ], "unresolved": False}
    with _pytest.raises(ValueError):
        GroundedAnswerOrchestrator._claims(proposal, {"c": content})
    claims = GroundedAnswerOrchestrator._claims(proposal, {"c": content}, partial=True)
    assert [c.text for c in claims] == ["Friday", "The launch  venue is the Oakland office."]
    for claim in claims:
        span = claim.spans[0]
        assert hashlib.sha256(content[span.start:span.end].encode()).hexdigest() == span.slice_sha256

    engine = LocalMemoryEngine()
    _seed(engine, "Ada owns project Zephyr.")
    cid = _seed(engine, "Project Zephyr launches Friday.")
    provider = FixtureProvider({"claims": [
        {"spans": [{"cid": cid, "quote": "Friday"}]},
        {"spans": [{"cid": cid, "quote": "launches Monday"}]},
    ], "unresolved": False})
    result = MemoryTools(engine, grounded_provider_factory=lambda: provider).reflect(
        "t", "When does project Zephyr launch?", user_id="u")
    assert result["answer"] == "Friday" and result["dropped_claims"] == 1


def test_role_llm_reader_drops_unplaceable_quotes_only(monkeypatch):
    from tests.test_phase3_provider_profiles import _load_role_llm

    role_llm = _load_role_llm()
    monkeypatch.setattr(role_llm, "_model_content_digest", lambda: "a" * 64)
    payload = {"question": "q", "evidence": [{"cid": "cid-1", "content": "Launch is on\nFriday."}]}
    monkeypatch.setattr(role_llm, "_chat_once", lambda *_a, **_k: {"claims": [
        {"operation": "quote", "spans": [{"cid": "cid-1", "quote": "Launch is on Friday."}]},
        {"operation": "quote", "spans": [{"cid": "cid-1", "quote": "Monday"}]},
    ]})
    assert role_llm.grounded_reader(payload)["claims"] == [
        {"spans": [{"cid": "cid-1", "quote": "Launch is on Friday."}]}]


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_reflect_as_of_skips_memories_written_later(kind, tmp_path):
    from datetime import UTC, datetime

    engine = LocalMemoryEngine() if kind == "local" else SqliteEngine(tmp_path / "s")
    _seed(engine, "Ada owns project Zephyr.", created_at=datetime(2026, 1, 1, tzinfo=UTC))
    _seed(engine, "Project Zephyr launches Friday.", created_at=datetime(2026, 1, 2, tzinfo=UTC))
    later = _seed(engine, "Project Zephyr launches Monday after the slip.",
                  created_at=datetime(2026, 6, 1, tzinfo=UTC))
    tools = MemoryTools(engine, grounded_provider_factory=FixtureProvider)
    question = "When does Ada's project launch?"
    assert tools.reflect("t", question, user_id="u")["answer"] == "Friday"
    past = tools.reflect("t", question, user_id="u", as_of="2026-03-01T00:00:00+00:00")
    assert past["abstained"] is False and past["answer"] == "Friday"
    assert all(later not in hop["retrieved_cids"] for hop in past["hops"])
    assert tools.reflect("t", question, user_id="u", as_of="2025-12-01T00:00:00+00:00")["abstained"] is True


def test_reflect_authorizes_by_keyed_export_never_full_tenant(monkeypatch):
    from tests.test_reflect import seeded_engine

    engine = seeded_engine()
    original, full = engine.export_tenant_filtered, []

    def export(tenant_id, context, ids=None):
        full.append(ids is None)
        return original(tenant_id, context, ids)

    monkeypatch.setattr(engine, "export_tenant_filtered", export)
    provider = FixtureProvider()
    result = MemoryTools(engine, grounded_provider_factory=lambda: provider).reflect(
        "tenant-a", "When does Ada's project launch?", user_id="user-a")
    assert result["answer"] == "Friday"
    assert full and not any(full)
    assert "PRIVATE" not in str(provider.reads) and "SECRET" not in str(provider.reads)


def test_hierarchy_runs_reader_scoped_currency_check_on_automatic_pages(monkeypatch):
    import mnemosyne.knowledge_maintenance as km
    from mnemosyne.answering import AnswerReadContext, resolve_hierarchical_evidence
    from tests.test_automatic_knowledge import seed as seed_atlas

    engine = LocalMemoryEngine()
    ctx = AnswerReadContext("tenant", user_id="alice", role="agent", source_trust_tier=1)
    seed_atlas(engine)
    assert km.KnowledgeMaintenanceWorker(engine, ctx).run_once()["created"] == 1
    question = "What does Atlas run and host?"
    assert resolve_hierarchical_evidence(engine, question, ctx)["resolved_layer"] == "knowledge_page"
    checked = []

    def not_current(_engine, page, context=None):
        checked.append(context)
        return context is None  # current for its saved context, not for this reader

    monkeypatch.setattr(km, "automatic_page_current", not_current)
    assert resolve_hierarchical_evidence(engine, question, ctx)["resolved_layer"] != "knowledge_page"
    assert ctx in checked


def test_as_of_skip_never_hides_an_erased_referenced_row(monkeypatch):
    from dataclasses import replace
    from datetime import UTC, datetime

    from mnemosyne.answering import AnswerReadContext, GroundedAnswerOrchestrator

    engine = LocalMemoryEngine()
    cid = _seed(engine, "Project Zephyr launches Monday.", created_at=datetime(2026, 6, 1, tzinfo=UTC))
    original = engine.get_evidence
    monkeypatch.setattr(engine, "get_evidence", lambda *a, **k: replace(original(*a, **k), erased=True))
    ctx = AnswerReadContext("t", user_id="u", as_of=datetime(2026, 3, 1, tzinfo=UTC))
    with pytest.raises(LookupError):
        GroundedAnswerOrchestrator(engine, None)._authorized_rows(ctx, {cid})

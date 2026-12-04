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
    from mnemosyne.answering import resolve_hierarchical_evidence

    engine = LocalMemoryEngine() if kind == "local" else SqliteEngine(tmp_path / "s")
    _seed(engine, "Project Zephyr launches Friday.")
    tools = _mm_tools(engine)
    mid = tools.mental_model_create("t", "u", "Zephyr launch", ZEPHYR_Q)["model_id"]
    refreshed = tools.mental_model_refresh("t", "u", mid)
    assert refreshed["status"] == "ready" and refreshed["refreshed_at"]
    assert _delivered(tools, engine) == [mid]
    assert resolve_hierarchical_evidence(engine, ZEPHYR_Q, _reader(engine))["resolved_layer"] == "mental_model"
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

from __future__ import annotations

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Evidence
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

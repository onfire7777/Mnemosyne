"""Regression checks for what reaches an agent prompt (injection-context batch)."""

from mnemosyne.context_composer import _content_free, compose_context, is_conversational_request
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.security import SessionIdentity


def _identity(session="session"):
    return SessionIdentity("t", "u", "agent", 1, agent_id="codex", session_id=session)


def test_content_free_prompts_inject_nothing_and_echoes_are_dropped():
    assert is_conversational_request("ok sounds good")
    assert not _content_free("PR?") and not _content_free("Biscuit") and not _content_free("merci")
    hit = {"id": "h", "kind": "evidence", "text": "hi", "provenance": ["c"], "metadata": {"dense_score": 0.99}}
    assert compose_context("hi", {"hits": [hit]}, 2048)["text"] == ""
    fact = {"id": "f", "kind": "evidence", "text": "Billing deploys on Tuesday.", "provenance": ["c"]}
    assert compose_context("billing deploys Tuesday?", {"hits": [fact]}, 2048)["packet"]["hits"]
    assert compose_context("Billing deploys on Tuesday!", {"hits": [fact]}, 2048)["text"] == ""
    required = {**fact, "required": True}
    assert compose_context("thanks", {"hits": [required]}, 2048)["packet"]["hits"]
    noisy = {"id": "n", "kind": "evidence", "text": "Thanks for sorting the billing deploy", "provenance": ["c"]}
    assert compose_context("thanks", {"hits": [noisy]}, 2048)["text"] == ""
    # A tool-gated artifact keeps the receipt envelope so the agent can refresh tools.
    assert compose_context("thanks", {"receipt_id": "r", "capability_gated": True}, 2048)["text"]


def test_host_skips_injection_for_acknowledgements_and_its_own_recent_turns(tmp_path):
    from tests.test_codex_lifecycle import LocalHost

    host = LocalHost(tmp_path)
    tools = MemoryTools(host.engine)
    host.adapter.invoke = lambda facade, name, args, session: getattr(tools, name)(
        "t", "u", **args, session_identity=_identity(session))
    for index, (user, reply) in enumerate([
        ("thanks", "You're welcome."),
        ("My dog is called Biscuit.", "Noted."),
        ("Now add a currency field to the invoice parser dataclasses.", "Added."),
    ]):
        tools.observe_turn("t", "u", "session", user, reply, observation_id=f"turn:{index}",
                           session_identity=_identity())
    out = host.event("UserPromptSubmit", turn_id="ack", prompt="thanks")
    assert "hookSpecificOutput" not in out and out["_mnemosyne_delivery"]["receipt_id"]
    out = host.event("UserPromptSubmit", turn_id="next",
                     prompt="Also make the invoice parser dataclasses frozen.")
    assert "currency field" not in str(out)
    # Raw MCP callers keep the working-memory session continuity.
    raw = tools.prepare_context("t", "u", "session", "Also make the invoice parser dataclasses frozen.",
                                session_identity=_identity())
    assert "currency field" in raw["_context_text"]
    # A history question still reaches the session's own turns.
    history = tools.prepare_context("t", "u", "session", "what did I ask earlier about the invoice parser?",
                                    session_identity=_identity(), exclude_recent_session_turns=8)
    assert "currency field" in history["_context_text"]
    host.engine.close()


def test_engine_without_memory_returns_empty_text():
    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    result = tools.prepare_context("t", "u", "s", "continue", session_identity=_identity("s"))
    assert result["_context_text"] == "" and result["receipt_id"]
    engine.close()

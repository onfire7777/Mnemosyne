"""Sweep surface-runtime: runtime and MCP surface leftovers."""
from __future__ import annotations

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.security import SessionIdentity
from mnemosyne.sqlite_engine import SqliteEngine


def _engine(kind, tmp_path):
    return LocalMemoryEngine() if kind == "local" else SqliteEngine(tmp_path / "db")


def _ident(session, agent="codex"):
    return SessionIdentity("t", "u", "agent", 1, agent_id=agent, session_id=session)


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_prepare_context_puts_normalized_workspace_scope_on_the_retrieval_filter(kind, tmp_path):
    engine = _engine(kind, tmp_path)
    tools = MemoryTools(engine)
    tools.capture("t", "u", "user", "chat", "We run the tests with make check.")
    seen = []
    retrieve = engine.retrieve

    def spy(query, *args, **kwargs):
        seen.append(dict(kwargs["filt"]))
        return retrieve(query, *args, **kwargs)

    engine.retrieve = spy
    for ws in ("/work/alpha/../alpha/src/", "relative/path", None):
        tools.prepare_context("t", "u", "s1", "how do we run the tests?", workspace=ws,
                              session_identity=_ident("s1"))
    assert seen[0]["workspace_scope"] == "/work/alpha/src"
    assert "workspace_scope" not in seen[1] and "workspace_scope" not in seen[2]
    # The controller key is not a row filter: the same hits come back with or without it.
    scoped = [h.id for h in retrieve("run the tests", tenant_id="t", filt=seen[0]).hits]
    assert scoped and scoped == [h.id for h in retrieve("run the tests", tenant_id="t", filt=seen[2]).hits]


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_prepare_context_record_false_is_a_read_only_preview(kind, tmp_path):
    import copy

    tools = MemoryTools(_engine(kind, tmp_path))
    tools.capture("t", "u", "user", "chat", "We run the tests with make check.")
    query = "how do we run the tests?"
    recorded = tools.prepare_context("t", "u", "s1", query, session_identity=_ident("s1"))
    runtime = tools._learning_runtime()
    before = copy.deepcopy(runtime.writer.read("t"))

    preview = tools.prepare_context("t", "u", "s1", query, session_identity=_ident("s1"), record=False)

    assert preview["receipt_id"] is None
    assert runtime.writer.read("t") == before  # no receipt, no trial draw, no state write
    assert "make check" in preview["compiled_context"]["text"]
    assert preview["compiled_context"]["text"] == recorded["compiled_context"]["text"]
    assert preview["_context_text"] == recorded["_context_text"].replace(
        '"' + recorded["receipt_id"] + '"', "null")


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_runtime_reminder_records_the_real_agent(kind, tmp_path):
    engine = _engine(kind, tmp_path)
    tools = MemoryTools(engine)
    engine._learning_configuration["source_timezone"] = "America/Los_Angeles"
    tools.observe_turn("t", "u", "s1", "I plan to meet Alex on 2099-01-10.", "Noted.",
                       session_identity=_ident("s1", agent="claude"))
    assert [(row.agent_id, row.status) for row in engine.list_intentions("t")] == [("claude", "scheduled")]


def test_reprojecting_an_old_codex_reminder_keeps_it_and_adds_no_duplicate():
    from mnemosyne.commitment_memory import project_commitment_memory
    from mnemosyne.memory_formation import direct_user_clauses
    from mnemosyne.models import Evidence

    engine = LocalMemoryEngine()
    cid = engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="chat", trust_tier=1,
        content="I plan to meet Alex on 2099-01-10.", metadata={"timezone": "America/Los_Angeles"},
        access_policy={"tenant": "t", "allow_principals": ["u"]}))
    source = engine.get_evidence("t", cid)
    clauses = direct_user_clauses(source.content, include_directives=True)
    upsert = engine.upsert_assertion

    def interrupted(_fact):
        raise RuntimeError("crash after the intention write")

    engine.upsert_assertion = interrupted
    with pytest.raises(RuntimeError):
        project_commitment_memory(engine, source, source.access_policy, clauses)  # legacy default: codex
    engine.upsert_assertion = upsert
    report = project_commitment_memory(engine, source, source.access_policy, clauses, agent_id="claude")
    assert report["intention_ids"]
    assert [(row.agent_id, row.status) for row in engine.list_intentions("t")] == [("codex", "scheduled")]


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_captured_constraint_reaches_a_cue_free_task_and_leaves_with_its_source(kind, tmp_path):
    tools = MemoryTools(_engine(kind, tmp_path))
    cid = tools.capture("t", "u", "user", "chat", "I am allergic to penicillin.")["cid"]
    tools.capture("t", "u", "user", "chat", "I like strawberry ice cream.")

    ctx = tools.prepare_context("t", "u", "s1", "Write a note asking my clinic for an antibiotic prescription.",
                                session_identity=_ident("s1"))
    statements = [row["statement"] for row in ctx["user_model"]["authoritative"]]
    assert any("allergic to penicillin" in text for text in statements)
    assert not any("strawberry" in text for text in statements)  # personal tastes stay relevance-gated
    assert "penicillin" in ctx["_context_text"]

    tools.forget("t", cid, user_id="u")
    ctx = tools.prepare_context("t", "u", "s2", "Write a note asking my clinic for an antibiotic prescription.",
                                session_identity=_ident("s2"))
    assert "penicillin" not in ctx["_context_text"]


def test_observed_constraint_turn_is_admitted_to_the_profile():
    tools = MemoryTools(LocalMemoryEngine())
    tools.observe_turn("t", "u", "s1", "I am allergic to penicillin.", "Noted.", session_identity=_ident("s1"))
    entries = tools.profile_context("t", "u", {"session_id": "s9"})["authoritative"]
    assert [row["statement"].rstrip(".") for row in entries] == ["I am allergic to penicillin"]
    assert entries[0]["source_evidence_cids"]

"""Workspace (project) scoping of recalled memory: demote and label, never drop."""
from __future__ import annotations

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.security import SessionIdentity
from mnemosyne.sqlite_engine import SqliteEngine

QUERY = "how do I run the tests here and which database do we use?"


def _ident(session):
    return SessionIdentity("t", "u", "agent", 1, agent_id="codex", session_id=session)


def _tools(kind, tmp_path):
    engine = LocalMemoryEngine() if kind == "local" else SqliteEngine(tmp_path / "db")
    tools = MemoryTools(engine)

    def turn(session, ws, user, assistant):
        prepared = tools.prepare_context("t", "u", session, user, workspace=ws, session_identity=_ident(session))
        tools.observe_turn("t", "u", session, user, assistant, receipt_ids=[prepared["receipt_id"]],
                           session_identity=_ident(session))

    turn("sA", "/work/alpha", "In this repo we run the tests with make check, never with pytest directly.", "Noted.")
    turn("sA", "/work/alpha", "The database for this project is Postgres 16.", "Noted.")
    turn("sB", "/work/beta", "In this repo the tests run with npm test.", "Noted.")
    turn("sB", "/work/beta", "This project's database is SQLite.", "Noted.")
    turn("sN", None, "The tests here need the docker daemon running.", "Noted.")
    return tools


def _ask(tools, ws, session):
    return tools.prepare_context("t", "u", session, QUERY, workspace=ws, session_identity=_ident(session))


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_other_project_turns_rank_below_and_are_labelled(kind, tmp_path):
    tools = _tools(kind, tmp_path)
    for ws, own, other in (("/work/alpha", "make check", "beta"), ("/work/beta/src", "npm test", "alpha")):
        result = _ask(tools, ws, "ask-" + other)
        texts = [hit["text"] for hit in result["hits"]]
        labels = {hit["text"]: (hit.get("metadata") or {}).get("other_project") for hit in result["hits"]}
        own_rank = next(i for i, text in enumerate(texts) if own in text)
        assert own_rank < min(i for i, text in enumerate(texts) if labels[text])
        assert {label for label in labels.values() if label} == {other}
        docker = next(text for text in texts if "docker" in text)
        assert labels[docker] is None  # unscoped memory stays global
        compiled = result["compiled_context"]["text"]
        assert f"other project: {other}" in compiled
        assert "other project" not in next(line for line in compiled.splitlines() if "docker" in line)


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_no_workspace_leaves_recall_unlabelled(kind, tmp_path):
    result = _ask(_tools(kind, tmp_path), None, "ask-none")
    assert result["hits"]
    assert not any((hit.get("metadata") or {}).get("other_project") for hit in result["hits"])
    assert "other project" not in result["compiled_context"]["text"]


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_other_project_observed_claims_are_demoted_and_labelled(kind, tmp_path):
    from datetime import timedelta

    from mnemosyne.models import Evidence, utc_now
    from mnemosyne.project_observations import project_observed_memory

    engine = LocalMemoryEngine() if kind == "local" else SqliteEngine(tmp_path / "db")
    for cwd, script in (("/work/alpha", "vitest run"), ("/work/beta", "jest --ci")):
        content = '{"name":"%s","scripts":{"test":"%s"}}' % (cwd.rsplit("/", 1)[1], script)
        event = {"name": "exec_command", "source": "tool", "command": "cat package.json", "cwd": cwd,
                 "exit_code": 0, "status": "completed", "output": content}
        cid = engine.append_evidence(Evidence(
            "t", "u", "tool", "learning_tool_result", content, trust_tier=3,
            created_at=utc_now() - timedelta(minutes=5), metadata={"tool_observation": event},
            access_policy={"allow_principals": ["u"]}))
        assert project_observed_memory(engine, "t", cid)["created_count"]
    tools = MemoryTools(engine)
    for ws, own, other, name in (("/work/beta", "jest --ci", "vitest", "alpha"), ("/work/alpha", "vitest", "jest --ci", "beta")):
        hits = tools.prepare_context("t", "u", "ask" + name, "vitest jest test script", workspace=ws,
                                     session_identity=_ident("ask" + name))["hits"]
        labels = [(hit.get("metadata") or {}).get("other_project") for hit in hits]
        mine = [i for i, hit in enumerate(hits) if own in hit["text"]]
        foreign = [i for i, hit in enumerate(hits) if other in hit["text"]]
        assert mine and foreign and max(mine) < min(foreign)
        assert all(labels[i] == name for i in foreign) and not any(labels[i] for i in mine)


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_scoped_project_facts_demoted_but_personal_facts_stay_global(kind, tmp_path):
    engine = LocalMemoryEngine() if kind == "local" else SqliteEngine(tmp_path / "db")
    tools = MemoryTools(engine)
    for session, ws, text in (("sA", "/repos/alpha", "Our database is Postgres."),
                              ("sB", "/repos/beta", "Our database is MongoDB."),
                              ("sA", "/repos/alpha", "I live in Paris."),
                              ("sB", "/repos/beta", "I moved to London.")):
        prepared = tools.prepare_context("t", "u", session, text, workspace=ws, session_identity=_ident(session))
        tools.observe_turn("t", "u", session, text, "Noted.", receipt_ids=[prepared["receipt_id"]],
                           session_identity=_ident(session))
    for ws in ("/repos/alpha", "/repos/alpha/src"):
        hits = tools.prepare_context("t", "u", "q" + ws, "Which database do we use?", workspace=ws,
                                     session_identity=_ident("q" + ws))["hits"]
        facts = [hit for hit in hits if hit["kind"] == "assertion"]
        assert "Postgres" in facts[0]["text"] and not (facts[0].get("metadata") or {}).get("other_project")
        mongo = next(hit for hit in facts if "MongoDB" in hit["text"])
        assert mongo["metadata"]["other_project"] == "beta"
    hits = tools.prepare_context("t", "u", "qres", "user residence London", workspace="/repos/alpha",
                                 session_identity=_ident("qres"))["hits"]
    london = next(hit for hit in hits if hit["kind"] == "assertion" and "London" in hit["text"])
    assert not (london.get("metadata") or {}).get("other_project")

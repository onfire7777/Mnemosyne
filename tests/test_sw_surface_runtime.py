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

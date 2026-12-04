"""Scope isolation: owner-scoped memories reach their owner (and only their owner)."""

from __future__ import annotations

import pytest

from mnemosyne.mcp_tools import MemoryTools

TENANT = "scope-tenant"


def test_owner_scoped_captures_reach_the_passage_index_but_not_other_readers(tmp_path) -> None:
    pytest.importorskip("numpy")
    from tests.test_passage_graph import _setup

    engine, graph, chat, _cids = _setup(tmp_path)
    tools = MemoryTools(engine)
    graph.live_index, graph.live_debounce_seconds = True, 0.01
    mine = tools.capture("graph-tenant", "alice", "user", "chat", "I live in Lisbon.")["cid"]
    assert graph.wait_idle(10)
    # The live index reads as the capturing owner, so a first-person passage is indexed.
    assert graph.store.vectors("graph-tenant", "passage", "bag|64", [mine])
    # Batch indexing as the owner sees it too; as nobody it does not.
    owner = tools.index_passages("graph-tenant", user_id="alice")["passages"]
    anonymous = tools.index_passages("graph-tenant")["passages"]
    assert owner == anonymous + 1
    bob = tools.search("graph-tenant", "Lisbon", user_id="bob", query_mode="passages")
    assert mine not in {hit["id"] for hit in bob["hits"]}


@pytest.fixture(params=["local", "sqlite"])
def tools(request, tmp_path):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "sqlite")
    return MemoryTools(engine)


def test_one_users_preference_never_reaches_another_users_reads(tools) -> None:
    pid = tools.preference(
        TENANT, "alice", "communication", "Reply to me in Portuguese", explicit=True, source_trust_tier=0
    )["id"]

    def found(user: str | None) -> bool:
        hits = tools.search(TENANT, "reply Portuguese", user_id=user)["hits"]
        return any("Portuguese" in str(hit.get("text")) for hit in hits)

    assert found("alice") and not found("bob") and not found(None)
    assert tools.get(TENANT, pid, user_id="alice")
    with pytest.raises(KeyError):
        tools.get(TENANT, pid, user_id="bob")
    bob = tools.prepare_context(TENANT, "bob", "s-bob", "which language should you reply to me in?")
    assert "Portuguese" not in str(bob)

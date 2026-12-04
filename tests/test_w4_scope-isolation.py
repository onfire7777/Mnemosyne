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

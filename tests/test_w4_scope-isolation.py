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


def test_observation_reconcile_is_keyed_per_owner(tools) -> None:
    tools.observation_reconcile(TENANT, "alice", "apollo", "hosting", "Apollo is hosted on AWS.")
    bob = tools.observation_reconcile(TENANT, "bob", "apollo", "hosting", "Apollo is hosted on GCP.")
    assert bob["is_contradiction"] is False and "AWS" not in str(bob)
    [alice] = tools.observation_list(TENANT, "alice")
    assert alice["content"] == "Apollo is hosted on AWS." and alice["status"] == "active"
    carol = tools.observation_reconcile(TENANT, "carol", "apollo", "hosting", "Apollo is hosted on GCP.")
    assert carol["observation"]["user_id"] == "carol"
    assert len(tools.observation_list(TENANT, "bob")) == 1


def test_consolidation_gives_a_second_user_their_own_observation(tools) -> None:
    from datetime import UTC, datetime, timedelta

    from mnemosyne.consolidation import ConsolidationWorker
    from mnemosyne.models import Evidence

    engine, start = tools.engine, datetime.now(UTC) - timedelta(minutes=5)
    worker = ConsolidationWorker(engine, gate_cases=[], consolidation_min_steps=0)
    for offset, (user, text) in enumerate((("alice", "Apollo uses PostgreSQL."), ("bob", "Apollo uses SQLite."))):
        cid = engine.append_evidence(Evidence(
            tenant_id=TENANT, user_id=user, actor="user", source_type="learning_turn", session_id=f"s-{user}",
            content=text, trust_tier=1, created_at=start + timedelta(seconds=offset),
        ))
        worker.run_queue_payload({
            "tenant_id": TENANT, "user_id": user, "branch": "main", "source_evidence_cids": [cid],
            "passes": ["extractor", "resolver", "observation_synthesizer"],
        })
    assert [o.content for o in engine.observation_list(TENANT, user_id="alice")] == ["Apollo uses PostgreSQL"]
    assert [o.content for o in engine.observation_list(TENANT, user_id="bob")] == ["Apollo uses SQLite"]


def test_consolidation_keeps_reconciling_an_alias_owned_observation() -> None:
    from datetime import UTC, datetime, timedelta

    from mnemosyne.consolidation import ConsolidationWorker, _pg_stable_uuid
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence

    engine, start = LocalMemoryEngine(), datetime.now(UTC) - timedelta(minutes=5)
    worker = ConsolidationWorker(engine, gate_cases=[], consolidation_min_steps=0)

    def consolidate(offset: int, text: str) -> None:
        cid = engine.append_evidence(Evidence(
            tenant_id=TENANT, user_id="alice", actor="user", source_type="learning_turn", session_id="s-alice",
            content=text, trust_tier=1, created_at=start + timedelta(seconds=offset),
        ))
        worker.run_queue_payload({
            "tenant_id": TENANT, "user_id": "alice", "branch": "main", "source_evidence_cids": [cid],
            "passes": ["extractor", "resolver", "observation_synthesizer"],
        })

    consolidate(0, "Apollo uses PostgreSQL.")
    [row] = [r for r in engine.observations.values() if r.get("status") == "active"]
    row["user_id"] = _pg_stable_uuid("user", "alice")  # a legacy row stored under the owner's alias
    consolidate(1, "Apollo uses SQLite.")
    assert [r["content"] for r in engine.observations.values() if r.get("status") == "active"] == ["Apollo uses SQLite"]

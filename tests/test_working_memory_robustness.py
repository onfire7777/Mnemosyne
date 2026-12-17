"""Comprehensive tests for Mnemosyne's short-term (working) memory overhaul (R1-R5).

Covers:
1. WorkingMemoryItem data model invariants, salience bounds, access_count, last_accessed_at, superseded_by, and serialization.
2. Atomic in-place replacement / supersession across Local, SQLite, and PostgreSQL engines.
3. Singleton-per-kind replacement ("active_goal", "current_plan").
4. Rehearsal keep-alive (touch_working), salience updates, and strict 24-hour TTL ceiling preservation.
5. Kind-aware per-session capacity eviction (pinned kinds protected, transient scratch kinds evicted).
6. MCP and CLI working_replace with HMAC signed-session auth and parameter parity.
7. MCP and CLI working_consolidate distilling eligible items into durable Assertions and Preferences citing evidence_ids.
8. Pre-expiry distillation mode: working_expire(..., consolidate=True).
9. capture turn auto-mirroring (mirror_turn=True) with authenticated session identity.
10. Dynamic task/content relevance re-normalization and priority token sub-budgeting.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

import mnemosyne.cli as cli
from mnemosyne.engine import (
    LocalMemoryEngine,
    WorkingMemoryItem,
)
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Evidence
from mnemosyne.postgres_engine import PostgresEngine
from mnemosyne.security import SessionIdentity, SessionTokenVerifier, TrustTier
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import sql_reads, seed_evidence, seed_orphan_receipt, trace_sql

SESSION = "test-robustness-session"
AGENT = "test-agent"
SECRET = "test-robustness-secret-key-32-chars-ok!"


@pytest.fixture(params=["local", "sqlite", "postgres"])
def engine_bundle(request: pytest.FixtureRequest, tmp_path: Path):
    param = request.param
    tenant = f"tenant-wm-{param}-{uuid4()}"
    user = f"user-wm-{param}"
    if param == "local":
        engine = LocalMemoryEngine(store_path=tmp_path / "local-store.json")
    elif param == "sqlite":
        engine = SqliteEngine(tmp_path / "sqlite-store")
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
        pytest.importorskip("psycopg")
        engine = PostgresEngine(dsn)
    request.addfinalizer(engine.close)
    return engine, tenant, user


def _identity(tenant: str, user: str, session: str = SESSION, agent: str = AGENT) -> SessionIdentity:
    return SessionIdentity(
        tenant_id=tenant,
        user_id=user,
        role="agent",
        source_trust_tier=int(TrustTier.NORMAL),
        agent_id=agent,
        session_id=session,
    )


def _seed_evidence(engine: Any, tenant: str, user: str, content: str = "Test evidence content", branch: str = "main", session_id: str = SESSION) -> str:
    ev = Evidence(
        tenant_id=tenant,
        user_id=user,
        actor="user",
        source_type="test",
        session_id=session_id,
        content=content,
        trust_tier=int(TrustTier.NORMAL),
        access_policy={"tenant": tenant},
    )
    return engine.append_evidence(ev, branch=branch)


# ==============================================================================
# 1. WorkingMemoryItem Model Invariants & Validation
# ==============================================================================


def test_working_memory_item_fields_and_validation() -> None:
    now = datetime.now(UTC)
    expires = now + timedelta(hours=2)

    # Valid item construction
    item = WorkingMemoryItem(
        item_id="item-valid-1",
        tenant_id="tenant-1",
        session_id="session-1",
        user_id="user-1",
        agent_id="agent-1",
        kind="active_goal",
        task_id="task-1",
        content="Achieve complete memory overhaul",
        created_at=now,
        expires_at=expires,
        evidence_ids=["cid-1"],
        salience=0.85,
        access_count=3,
        last_accessed_at=now + timedelta(minutes=15),
    )
    assert item.salience == 0.85
    assert item.access_count == 3
    assert item.last_accessed_at == now + timedelta(minutes=15)
    assert item.status == "active"
    assert item.superseded_by is None

    # Serialization roundtrip
    item_dict = item.to_dict()
    assert item_dict["salience"] == 0.85
    assert item_dict["access_count"] == 3
    assert item_dict["last_accessed_at"] is not None
    restored = WorkingMemoryItem.from_dict(item_dict)
    assert restored.item_id == item.item_id
    assert restored.salience == 0.85
    assert restored.access_count == 3

    # Salience bounds: must be between 0.0 and 1.0
    with pytest.raises(ValueError, match="salience must be between 0.0 and 1.0"):
        WorkingMemoryItem(
            item_id="item-inv-1", tenant_id="t", session_id="s", user_id="u",
            agent_id="a", kind="active_goal", task_id="tk", content="c",
            created_at=now, expires_at=expires, evidence_ids=["cid-1"],
            salience=1.5,
        )

    with pytest.raises(ValueError, match="salience must be between 0.0 and 1.0"):
        WorkingMemoryItem(
            item_id="item-inv-2", tenant_id="t", session_id="s", user_id="u",
            agent_id="a", kind="active_goal", task_id="tk", content="c",
            created_at=now, expires_at=expires, evidence_ids=["cid-1"],
            salience=-0.1,
        )

    # access_count: must be non-negative integer
    with pytest.raises(ValueError, match="access_count must be a non-negative integer"):
        WorkingMemoryItem(
            item_id="item-inv-3", tenant_id="t", session_id="s", user_id="u",
            agent_id="a", kind="active_goal", task_id="tk", content="c",
            created_at=now, expires_at=expires, evidence_ids=["cid-1"],
            access_count=-1,
        )

    # last_accessed_at: cannot precede created_at or exceed expires_at
    with pytest.raises(ValueError, match="last_accessed_at cannot precede created_at"):
        WorkingMemoryItem(
            item_id="item-inv-4", tenant_id="t", session_id="s", user_id="u",
            agent_id="a", kind="active_goal", task_id="tk", content="c",
            created_at=now, expires_at=expires, evidence_ids=["cid-1"],
            last_accessed_at=now - timedelta(seconds=10),
        )

    with pytest.raises(ValueError, match="last_accessed_at cannot exceed expires_at"):
        WorkingMemoryItem(
            item_id="item-inv-5", tenant_id="t", session_id="s", user_id="u",
            agent_id="a", kind="active_goal", task_id="tk", content="c",
            created_at=now, expires_at=expires, evidence_ids=["cid-1"],
            last_accessed_at=expires + timedelta(seconds=10),
        )

    # Active item cannot have superseded_by
    with pytest.raises(ValueError, match="active working-memory items cannot have superseded_by"):
        WorkingMemoryItem(
            item_id="item-inv-6", tenant_id="t", session_id="s", user_id="u",
            agent_id="a", kind="active_goal", task_id="tk", content="c",
            created_at=now, expires_at=expires, evidence_ids=["cid-1"],
            status="active", superseded_by="other-item",
        )

    # Expired item can have superseded_by
    expired_item = WorkingMemoryItem(
        item_id="item-exp-1", tenant_id="t", session_id="s", user_id="u",
        agent_id="a", kind="active_goal", task_id="tk", content="c",
        created_at=now, expires_at=expires, evidence_ids=["cid-1"],
        status="expired", expired_at=now + timedelta(minutes=30),
        superseded_by="item-valid-1",
    )
    assert expired_item.status == "expired"
    assert expired_item.superseded_by == "item-valid-1"


# ==============================================================================
# 2. Atomic Replacement & Supersession Across Backends
# ==============================================================================


def test_atomic_replacement_explicit_supersedes(engine_bundle: tuple[Any, str, str]) -> None:
    engine, tenant, user = engine_bundle
    cid = _seed_evidence(engine, tenant, user, "Initial plan evidence")
    now = datetime.now(UTC)

    # 1. Put initial item
    item_v1 = WorkingMemoryItem(
        item_id=f"plan-v1-{uuid4()}",
        tenant_id=tenant,
        session_id=SESSION,
        user_id=user,
        agent_id=AGENT,
        kind="tool_result",
        task_id="task-replace",
        content="Search returned 5 results",
        created_at=now,
        expires_at=now + timedelta(hours=1),
        evidence_ids=[cid],
        salience=0.6,
    )
    engine.put_working(item_v1)

    # Verify v1 is active
    active = engine.get_working(tenant, SESSION, item_v1.item_id, as_of=now + timedelta(minutes=5))
    assert active is not None
    assert active.status == "active"
    assert active.superseded_by is None

    # 2. Replace v1 with v2 explicitly
    v2_created = now + timedelta(minutes=10)
    item_v2 = WorkingMemoryItem(
        item_id=f"plan-v2-{uuid4()}",
        tenant_id=tenant,
        session_id=SESSION,
        user_id=user,
        agent_id=AGENT,
        kind="tool_result",
        task_id="task-replace",
        content="Refined search returned 10 results",
        created_at=v2_created,
        expires_at=v2_created + timedelta(hours=1),
        evidence_ids=[cid],
        salience=0.9,
    )
    replaced_id = engine.replace_working(item_v2, supersedes_item_id=item_v1.item_id)
    assert replaced_id == item_v2.item_id

    # 3. Verify old item transitioned to expired with superseded_by
    # Reading at v2_created: v1 is now expired
    active_now = engine.list_working(tenant, SESSION, as_of=v2_created)
    active_ids = {it.item_id for it in active_now}
    assert item_v2.item_id in active_ids
    assert item_v1.item_id not in active_ids

    # Query v1 directly: should be expired or superseded
    v1_stored = engine.get_working(tenant, SESSION, item_v1.item_id, as_of=v2_created)
    # get_working filters status='active' at as_of, so v1 is None at v2_created
    assert v1_stored is None

    # 4. Error: superseding an already expired item raises KeyError
    item_v3 = WorkingMemoryItem(
        item_id=f"plan-v3-{uuid4()}",
        tenant_id=tenant,
        session_id=SESSION,
        user_id=user,
        agent_id=AGENT,
        kind="tool_result",
        task_id="task-replace",
        content="Third search",
        created_at=v2_created + timedelta(minutes=5),
        expires_at=v2_created + timedelta(hours=1),
        evidence_ids=[cid],
    )
    with pytest.raises((KeyError, ValueError), match="not found"):
        engine.replace_working(item_v3, supersedes_item_id=item_v1.item_id)


def test_atomic_replacement_singleton_kind(engine_bundle: tuple[Any, str, str]) -> None:
    engine, tenant, user = engine_bundle
    cid = _seed_evidence(engine, tenant, user, "Goal evidence")
    now = datetime.now(UTC)

    # Put initial active_goal
    goal_v1 = WorkingMemoryItem(
        item_id=f"goal-v1-{uuid4()}",
        tenant_id=tenant,
        session_id=SESSION,
        user_id=user,
        agent_id=AGENT,
        kind="active_goal",
        task_id="task-singleton",
        content="Implement feature X",
        created_at=now,
        expires_at=now + timedelta(hours=1),
        evidence_ids=[cid],
        salience=0.7,
    )
    engine.put_working(goal_v1)

    # Replace active_goal without specifying supersedes_item_id (singleton replacement)
    v2_time = now + timedelta(minutes=15)
    goal_v2 = WorkingMemoryItem(
        item_id=f"goal-v2-{uuid4()}",
        tenant_id=tenant,
        session_id=SESSION,
        user_id=user,
        agent_id=AGENT,
        kind="active_goal",
        task_id="task-singleton",
        content="Implement feature X and verify tests",
        created_at=v2_time,
        expires_at=v2_time + timedelta(hours=1),
        evidence_ids=[cid],
        salience=0.95,
    )
    engine.replace_working(goal_v2, singleton_kind=True)

    # Verify only goal_v2 is active
    active = engine.list_working(tenant, SESSION, as_of=v2_time)
    goals = [it for it in active if it.kind == "active_goal"]
    assert len(goals) == 1
    assert goals[0].item_id == goal_v2.item_id
    assert goals[0].content == "Implement feature X and verify tests"


# ==============================================================================
# 3. Rehearsal Keep-Alive (touch_working) & Strict 24h Ceiling Preservation
# ==============================================================================


def test_working_list_shares_reads_but_derives_each_items_permissions(engine_bundle):
    engine, tenant, user = engine_bundle
    now = datetime.now(UTC)
    shared = _seed_evidence(engine, tenant, user)
    extra = seed_evidence(
        engine, tenant, user, "Sensitive", session_id=SESSION, sensitivity=2,
        capability_tags=["limited"], access_policy={"allow_roles": ["operator"]},
    )
    foreign = _seed_evidence(engine, tenant, user, "Other conversation", session_id="other")

    def put(name, *refs):
        engine.put_working(WorkingMemoryItem(
            name, tenant, SESSION, user, AGENT, "tool_result", "task", name,
            now, now + timedelta(minutes=1), [shared, *refs],
        ))

    put("public")
    put("restricted", extra)
    with pytest.raises(ValueError, match="session"):
        put("wrong-session", extra, foreign)

    with trace_sql(engine, tenant) as queries:
        public, restricted = engine.list_working(tenant, SESSION, as_of=now)
    assert public.item_id == "public" and restricted.item_id == "restricted"
    assert public.capability_tags == [] and public.sensitivity == 0
    assert "allow_roles" not in public.access_policy
    assert restricted.capability_tags == ["limited"] and restricted.sensitivity == 2
    assert restricted.access_policy["allow_roles"] == ["operator"]
    if not isinstance(engine, LocalMemoryEngine):
        assert len(sql_reads(queries, "evidence")) == 1


def test_working_get_never_treats_a_missing_item_key_as_a_list(engine_bundle):
    engine, tenant, user = engine_bundle
    now = datetime.now(UTC)
    item = WorkingMemoryItem(
        "only", tenant, SESSION, user, AGENT, "tool_result", "task", "specific",
        now, now + timedelta(minutes=1), [_seed_evidence(engine, tenant, user)],
    )
    engine.put_working(item)
    assert engine.get_working(tenant, SESSION, item.item_id, as_of=now) == item
    assert engine.get_working(tenant, SESSION, None, as_of=now) is None


@pytest.mark.parametrize("operation", ["query", "mask", "consolidate", "expire", "replace", "promote"])
def test_working_tools_enforce_the_items_own_policy(engine_bundle, operation):
    engine, tenant, user = engine_bundle
    tools = MemoryTools(engine)
    now = datetime.now(UTC)
    due = now + timedelta(minutes=1)
    cid = _seed_evidence(engine, tenant, user)
    policy = ({"redact_fields": ["secret"], "min_role_for_raw": "operator"}
              if operation == "mask" else {"allow_roles": ["consolidator"]})
    item = WorkingMemoryItem(
        "private", tenant, SESSION, user, AGENT, "current_plan", "task",
        '{"secret":"hidden-action","public":"useful"}', now, due, [cid],
        access_policy=policy, metadata={"branch": "main", "secret": "hidden-detail"},
    )
    engine.put_working(item)
    scope = dict(tenant_id=tenant, session_id=SESSION, user_id=user, agent_id=AGENT, task_id="task", branch="main")
    agent = _identity(tenant, user)
    operator = SessionIdentity(tenant, user, "operator", 0, session_id=SESSION, agent_id=AGENT)
    if operation == "query":
        assert tools.working_query(**scope, as_of=now, session_identity=agent)["items"] == []
        allowed = SessionIdentity(tenant, user, "consolidator", 1, session_id=SESSION, agent_id=AGENT)
        visible, = tools.working_query(**scope, as_of=now, session_identity=allowed)["items"]
        assert visible["content"] == item.content
    elif operation == "mask":
        masked, = tools.working_query(**scope, as_of=now, session_identity=agent)["items"]
        assert "hidden-" not in str(masked)
        assert "useful" in masked["content"] and masked["metadata"]["secret"] == "[REDACTED:secret]"
    elif operation == "consolidate":
        assert tools.working_consolidate(**scope, as_of=now, session_identity=agent)["item_ids"] == []
        with pytest.raises(KeyError, match="not found"):
            tools.working_consolidate(**scope, as_of=now, session_identity=agent, item_ids=[item.item_id])
    elif operation == "expire":
        result = tools.working_expire(**scope, expired_at=due, session_identity=operator, role="operator",
                                      source_trust_tier=0, consolidate=True)
        assert result["items"] == [] and not result["consolidated"]["assertions"]
    elif operation == "replace":
        with pytest.raises(KeyError, match="not found"):
            tools.working_replace(**scope, session_identity=agent, supersedes_item_id=item.item_id,
                                  content="new", evidence_ids=[cid], kind=item.kind, ttl_seconds=60, created_at=now)
        assert engine.get_working(tenant, SESSION, item.item_id, as_of=now) == item
    else:
        with pytest.raises(KeyError, match="not found"):
            tools.working_promote(**scope, session_identity=operator, role="operator", source_trust_tier=0,
                                  item_id=item.item_id, as_of=now,
                                  cases=[{"id": "pass", "signature": "task", "query": "useful",
                                          "expected_substring": "useful"}])
    assert engine.export_tenant(tenant)["assertions"] == []


@pytest.mark.parametrize("operation", ["put", "touch", "expire"])
def test_orphan_working_receipt_never_commits_a_new_transition(engine_bundle, operation):
    from mnemosyne._engine_working_memory import working_receipt
    from mnemosyne.ids import content_cid

    engine, tenant, user = engine_bundle
    now = datetime.now(UTC)
    deadline = now + timedelta(minutes=3)
    item = WorkingMemoryItem(
        "entry", tenant, SESSION, user, AGENT, "tool_result", "task", "report",
        now, deadline, [_seed_evidence(engine, tenant, user)],
        trust_tier=int(TrustTier.NORMAL), access_policy={"tenant": tenant},
    )
    backend = "sqlite" if isinstance(engine, SqliteEngine) else "local" if isinstance(engine, LocalMemoryEngine) else "postgres"
    if operation != "put":
        engine.put_working(item)
    if operation == "touch":
        key = dict(tenant_id=tenant, session_id=SESSION, item_id=item.item_id, access_count=1, op="touch_working")
        if backend == "postgres":
            key["clock"] = now.isoformat()
        event = content_cid("working_memory_audit", key)
    else:
        if operation == "expire":
            item.expired_at, item.status = deadline, "expired"
        event = working_receipt(item, backend)["event_id"]
    seed_orphan_receipt(engine, tenant, event)
    with pytest.raises(ValueError, match="existing audit"):
        if operation == "put":
            engine.put_working(item)
        elif operation == "touch":
            engine.touch_working(tenant, SESSION, item.item_id, accessed_at=now)
        else:
            engine.expire_working(tenant, expired_at=deadline)
    saved = engine.get_working(tenant, SESSION, item.item_id, as_of=now)
    if operation == "put":
        assert saved is None
    else:
        assert saved.status == "active" and saved.expired_at is None and saved.access_count == 0


def test_working_write_revalidates_the_mutable_item(engine_bundle):
    engine, tenant, user = engine_bundle
    cid = _seed_evidence(engine, tenant, user)
    now = datetime.now(UTC)
    item = WorkingMemoryItem(
        "changed", tenant, SESSION, user, AGENT, "tool_result", "task", "Too old.", now,
        now + timedelta(minutes=1), [cid],
    )
    item.expires_at = now + timedelta(days=2)
    with pytest.raises(ValueError, match="24 hours"):
        engine.put_working(item)
    assert not engine.list_working(tenant, SESSION, as_of=now)


def test_touch_ignores_clock_regression_and_rejects_nonfinite_ranking_inputs(engine_bundle):
    engine, tenant, user = engine_bundle
    now = datetime.now(UTC)
    item = WorkingMemoryItem(
        "entry", tenant, SESSION, user, AGENT, "tool_result", "task", "report",
        now, now + timedelta(minutes=1), [_seed_evidence(engine, tenant, user)],
    )
    engine.put_working(item)
    key = (tenant, SESSION, item.item_id)
    latest = now + timedelta(seconds=12)
    engine.touch_working(*key, accessed_at=latest, salience=0.75)
    delayed = engine.touch_working(*key, accessed_at=now)
    assert delayed.access_count == 2 and delayed.last_accessed_at == latest
    for bad in ({"salience": float("nan")}, {"salience_delta": float("inf")},
                {"extend_ttl_seconds": float("nan")}, {"salience": True}):
        with pytest.raises(ValueError, match="finite"):
            engine.touch_working(*key, accessed_at=latest, **bad)
    assert engine.get_working(*key, as_of=latest) == delayed
    audit = [r for r in engine.export_tenant(tenant)["audit_log"] if r["op"] == "touch_working"]
    assert len(audit) == 2 and {r["diff"]["last_accessed_at"] for r in audit} == {latest.isoformat()}


def test_late_touch_cannot_write_an_invalid_item_before_the_expiry_sweep(engine_bundle):
    engine, tenant, user = engine_bundle
    cid = _seed_evidence(engine, tenant, user)
    now = datetime.now(UTC)
    end = now + timedelta(minutes=1)
    item = WorkingMemoryItem(
        "stale", tenant, SESSION, user, AGENT, "tool_result", "task", "Already ended.", now, end, [cid],
    )
    engine.put_working(item)
    late = end + timedelta(seconds=1)
    assert engine.touch_working(tenant, SESSION, item.item_id, accessed_at=late) is None
    assert engine.get_working(tenant, SESSION, item.item_id, as_of=end) is None
    assert engine.touch_working(tenant, SESSION, item.item_id, touched_at=late, extend_ttl_seconds=60) is None
    assert engine.get_working(tenant, SESSION, item.item_id, as_of=late) is None
    assert engine.touch_working(tenant, SESSION, item.item_id, accessed_at=end) is None
    expired, = engine.expire_working(tenant, expired_at=late)
    assert expired.item_id == item.item_id and expired.access_count == 0
    assert not any(event["op"] == "touch_working" for event in engine.export_tenant(tenant)["audit_log"])


def test_rehearsal_keep_alive_and_ttl_ceiling(engine_bundle: tuple[Any, str, str]) -> None:
    engine, tenant, user = engine_bundle
    cid = _seed_evidence(engine, tenant, user, "Rehearsal evidence")
    now = datetime.now(UTC)
    hard_24h_ceiling = now + timedelta(hours=24)

    item = WorkingMemoryItem(
        item_id=f"rehearse-{uuid4()}",
        tenant_id=tenant,
        session_id=SESSION,
        user_id=user,
        agent_id=AGENT,
        kind="active_constraint",
        task_id="task-rehearse",
        content="Do not expose credentials",
        created_at=now,
        expires_at=now + timedelta(hours=1),  # initially 1 hour TTL
        evidence_ids=[cid],
        salience=0.5,
    )
    engine.put_working(item)

    # 1. First touch: increment access_count and bump salience
    t1 = now + timedelta(minutes=10)
    touched = engine.touch_working(
        tenant, SESSION, item.item_id, accessed_at=t1, salience=0.8, extend_ttl_seconds=3600
    )
    assert touched is not None
    assert touched.access_count == 1
    assert touched.salience == 0.8
    assert touched.last_accessed_at == t1
    # expires_at extended by 1 hour from t1
    assert touched.expires_at == t1 + timedelta(seconds=3600)

    # 2. Second touch: incremental salience delta
    t2 = now + timedelta(minutes=25)
    touched2 = engine.touch_working(
        tenant, SESSION, item.item_id, accessed_at=t2, salience_delta=0.15
    )
    assert touched2 is not None
    assert touched2.access_count == 2
    assert touched2.salience == pytest.approx(0.95, abs=1e-3)
    assert touched2.last_accessed_at == t2

    # 3. Third touch: attempt to extend beyond 24h hard ceiling
    t3 = now + timedelta(minutes=45)
    touched3 = engine.touch_working(
        tenant, SESSION, item.item_id, accessed_at=t3, extend_ttl_seconds=1e100  # clamp before timedelta can overflow
    )
    assert touched3 is not None
    # Must be strictly clamped to hard 24h ceiling from created_at
    assert touched3.expires_at == hard_24h_ceiling
    assert touched3.access_count == 3


# ==============================================================================
# 4. Kind-Aware Session Capacity Eviction
# ==============================================================================


def test_kind_aware_session_capacity_eviction(engine_bundle: tuple[Any, str, str]) -> None:
    engine, tenant, user = engine_bundle
    cid = _seed_evidence(engine, tenant, user, "Capacity eviction evidence")
    now = datetime.now(UTC)

    # We will enforce a tight session capacity of 3 items
    max_cap = 3

    # Seed 2 pinned items
    pinned_goal = WorkingMemoryItem(
        item_id=f"pinned-goal-{uuid4()}",
        tenant_id=tenant, session_id=SESSION, user_id=user, agent_id=AGENT,
        kind="active_goal", task_id="task-cap", content="Critical Goal",
        created_at=now, expires_at=now + timedelta(hours=2),
        evidence_ids=[cid], salience=0.5,
    )
    pinned_plan = WorkingMemoryItem(
        item_id=f"pinned-plan-{uuid4()}",
        tenant_id=tenant, session_id=SESSION, user_id=user, agent_id=AGENT,
        kind="current_plan", task_id="task-cap", content="Execution Plan",
        created_at=now + timedelta(seconds=1), expires_at=now + timedelta(hours=2),
        evidence_ids=[cid], salience=0.5,
    )
    engine.put_working(pinned_goal, max_working_items_per_session=max_cap)
    engine.put_working(pinned_plan, max_working_items_per_session=max_cap)

    # Seed 1 transient item with low salience
    scratch_1 = WorkingMemoryItem(
        item_id=f"scratch-1-{uuid4()}",
        tenant_id=tenant, session_id=SESSION, user_id=user, agent_id=AGENT,
        kind="tool_result", task_id="task-cap", content="Old scratch 1",
        created_at=now + timedelta(seconds=2), expires_at=now + timedelta(hours=2),
        evidence_ids=[cid], salience=0.2,
    )
    engine.put_working(scratch_1, max_working_items_per_session=max_cap)

    # Currently at capacity (3 items)
    active_items = engine.list_working(tenant, SESSION, as_of=now + timedelta(seconds=3))
    assert len(active_items) == 3

    # Seed a 4th item (new transient item with higher salience)
    scratch_2 = WorkingMemoryItem(
        item_id=f"scratch-2-{uuid4()}",
        tenant_id=tenant, session_id=SESSION, user_id=user, agent_id=AGENT,
        kind="conversation_turn", task_id="task-cap", content="User utterance",
        created_at=now + timedelta(seconds=4), expires_at=now + timedelta(hours=2),
        evidence_ids=[cid], salience=0.7,
    )
    engine.put_working(scratch_2, max_working_items_per_session=max_cap)

    # After eviction:
    # 1. Total active items must be <= max_cap (3)
    # 2. Both pinned items ("active_goal", "current_plan") MUST survive
    # 3. scratch_1 (lowest salience transient item) must have been evicted
    # 4. scratch_2 must be present
    active_after = engine.list_working(tenant, SESSION, as_of=now + timedelta(seconds=5))
    assert len(active_after) <= max_cap
    active_ids = {it.item_id for it in active_after}

    assert pinned_goal.item_id in active_ids, "Pinned active_goal was incorrectly evicted!"
    assert pinned_plan.item_id in active_ids, "Pinned current_plan was incorrectly evicted!"
    assert scratch_2.item_id in active_ids, "New item was not stored!"
    assert scratch_1.item_id not in active_ids, "Lowest-salience transient item should have been evicted!"


# ==============================================================================
# 5. MCP and CLI Transport: working_replace & HMAC Auth
# ==============================================================================


@pytest.mark.parametrize("field", ["user_id", "agent_id", "task_id", "branch"])
def test_working_replace_cannot_supersede_a_different_scope(engine_bundle, field):
    engine, tenant, user = engine_bundle
    tools = MemoryTools(engine)
    now = datetime.now(UTC)
    origin = dict(tenant_id=tenant, session_id=SESSION, user_id=user, agent_id=AGENT, task_id="agenda",
                  branch="main", kind="current_plan", content="Old plan", created_at=now, ttl_seconds=60,
                  evidence_ids=[_seed_evidence(engine, tenant, user)], session_identity=_identity(tenant, user))
    tools.working_seed(**origin, item_id="existing")
    other = {**origin, field: "other", "content": "Independent plan", "item_id": "independent"}
    if field == "user_id":
        other["evidence_ids"] = [_seed_evidence(engine, tenant, "other", "Different owner")]
    other["session_identity"] = _identity(tenant, other["user_id"], agent=other["agent_id"])
    with pytest.raises(KeyError, match="not found"):
        tools.working_replace(**other, supersedes_item_id="existing")
    result = tools.working_replace(**other)
    assert result["superseded_item_id"] is None
    assert "supersedes" not in result["item"]["metadata"]
    assert {row.item_id for row in engine.list_working(tenant, SESSION, as_of=now)} == {"existing", "independent"}


def test_working_singleton_replaces_only_its_scope_in_one_source_batch(engine_bundle):
    engine, tenant, user = engine_bundle
    tools = MemoryTools(engine)
    now = datetime.now(UTC)
    args = dict(tenant_id=tenant, session_id=SESSION, user_id=user, agent_id=AGENT, task_id="agenda",
                branch="main", kind="current_plan", content="Plan", ttl_seconds=60,
                evidence_ids=[_seed_evidence(engine, tenant, user)], session_identity=_identity(tenant, user))
    for i in range(6):
        tools.working_seed(**args, item_id=f"step-{i}", created_at=now + timedelta(seconds=i))
    tools.working_seed(**{**args, "branch": "draft"}, item_id="draft", created_at=now)
    clock = now + timedelta(seconds=10)
    with trace_sql(engine, tenant) as queries:
        saved = tools.working_replace(**args, item_id="new", created_at=clock, metadata={"supersedes": "draft"})
    assert saved["superseded_item_id"] == "step-5"
    expected = [f"step-{i}" for i in reversed(range(6))]
    assert saved["item"]["metadata"]["supersedes"] == expected
    current, draft = engine.list_working(tenant, SESSION, as_of=clock)
    assert (current.item_id, draft.item_id) == ("new", "draft")
    assert current.metadata["supersedes"] == expected
    if not isinstance(engine, LocalMemoryEngine):
        assert len(sql_reads(queries, "evidence")) == 1


def test_retired_working_source_does_not_block_live_session_items(engine_bundle):
    engine, tenant, user = engine_bundle
    now = datetime.now(UTC)
    due = now + timedelta(minutes=1)
    for name in ("current", "obsolete"):
        cid = _seed_evidence(engine, tenant, user, name)
        engine.put_working(WorkingMemoryItem(
            name, tenant, SESSION, user, AGENT, "tool_result", "task", name, now, due, [cid],
        ))
    assert engine.retire_evidence(tenant, cid)
    assert engine.get_working(tenant, SESSION, "obsolete", as_of=now) is None
    assert engine.touch_working(tenant, SESSION, "obsolete", accessed_at=now) is None
    assert [i.item_id for i in engine.list_working(tenant, SESSION, as_of=now)] == ["current"]
    assert [i.item_id for i in engine.expire_working(tenant, expired_at=due)] == ["current"]
    assert engine.expire_working(tenant, expired_at=due) == []


def test_mcp_working_replace_and_auth(engine_bundle: tuple[Any, str, str]) -> None:
    engine, tenant, user = engine_bundle
    tools = MemoryTools(engine)
    cid = _seed_evidence(engine, tenant, user, "MCP replace evidence")
    now = datetime.now(UTC)
    identity = _identity(tenant, user)

    # 1. Seed initial item via tools
    seed_res = tools.working_seed(
        tenant_id=tenant,
        session_id=SESSION,
        user_id=user,
        agent_id=AGENT,
        task_id="task-mcp",
        branch="main",
        kind="active_goal",
        content="Initial MCP Goal",
        evidence_ids=[cid],
        ttl_seconds=1200,
        created_at=now.isoformat(),
        session_identity=identity,
    )
    v1_id = seed_res["item"]["item_id"]

    # 2. working_replace without valid session identity raises PermissionError
    with pytest.raises(PermissionError, match="verified session identity is required"):
        tools.working_replace(
            tenant_id=tenant,
            session_id=SESSION,
            user_id=user,
            agent_id=AGENT,
            task_id="task-mcp",
            branch="main",
            kind="active_goal",
            content="Unauthorized Replace",
            evidence_ids=[cid],
            ttl_seconds=1200,
            created_at=(now + timedelta(minutes=5)).isoformat(),
            supersedes_item_id=v1_id,
            session_identity=None,
        )

    # 3. working_replace with valid session identity succeeds
    replace_res = tools.working_replace(
        tenant_id=tenant,
        session_id=SESSION,
        user_id=user,
        agent_id=AGENT,
        task_id="task-mcp",
        branch="main",
        kind="active_goal",
        content="Updated MCP Goal",
        evidence_ids=[cid],
        ttl_seconds=1200,
        created_at=(now + timedelta(minutes=5)).isoformat(),
        supersedes_item_id=v1_id,
        salience=0.88,
        session_identity=identity,
    )
    assert replace_res["superseded_item_id"] == v1_id
    assert replace_res["item"]["content"] == "Updated MCP Goal"
    assert replace_res["item"]["salience"] == 0.88
    assert replace_res["security"]["operation"] == "working_replace"


# ==============================================================================
# 6. Distillation & Consolidation: working_consolidate
# ==============================================================================


def test_working_consolidate_distillation_taxonomy(engine_bundle: tuple[Any, str, str]) -> None:
    engine, tenant, user = engine_bundle
    tools = MemoryTools(engine)
    cid = _seed_evidence(engine, tenant, user, "Consolidation ground truth")
    now = datetime.now(UTC)
    identity = _identity(tenant, user)

    # Seed 4 items:
    # 1. active_constraint -> task-scoped Assertion(predicate="constraint"); only a
    #    durable-marked constraint becomes a standing Preference
    # 2. intermediate_conclusion -> should become Assertion(predicate="conclusion")
    # 3. active_goal -> should become Assertion(predicate="active_goal")
    # 4. conversation_turn -> ineligible, should NOT become assertion/preference
    tools.working_seed(
        tenant_id=tenant, session_id=SESSION, user_id=user, agent_id=AGENT,
        task_id="task-distill", branch="main", kind="active_constraint",
        content="Never log raw session tokens", evidence_ids=[cid],
        ttl_seconds=1800, created_at=now.isoformat(), session_identity=identity,
    )
    tools.working_seed(
        tenant_id=tenant, session_id=SESSION, user_id=user, agent_id=AGENT,
        task_id="task-distill", branch="main", kind="intermediate_conclusion",
        content="The user prefers concise summaries", evidence_ids=[cid],
        ttl_seconds=1800, created_at=(now + timedelta(seconds=1)).isoformat(),
        session_identity=identity,
    )
    tools.working_seed(
        tenant_id=tenant, session_id=SESSION, user_id=user, agent_id=AGENT,
        task_id="task-distill", branch="main", kind="active_goal",
        content="Deliver milestone on time", evidence_ids=[cid],
        ttl_seconds=1800, created_at=(now + timedelta(seconds=2)).isoformat(),
        session_identity=identity,
    )
    tools.working_seed(
        tenant_id=tenant, session_id=SESSION, user_id=user, agent_id=AGENT,
        task_id="task-distill", branch="main", kind="conversation_turn",
        content="User: Can you summarize the proposal?", evidence_ids=[cid],
        ttl_seconds=1800, created_at=(now + timedelta(seconds=3)).isoformat(),
        session_identity=identity,
    )

    # Execute consolidation across all active items
    res = tools.working_consolidate(
        tenant_id=tenant,
        session_id=SESSION,
        user_id=user,
        agent_id=AGENT,
        task_id="task-distill",
        branch="main",
        as_of=(now + timedelta(seconds=10)).isoformat(),
        session_identity=identity,
    )

    assert res["consolidated_count"] == 3
    assert len(res["preferences"]) == 0
    assert len(res["assertions"]) == 3

    # Check the task-bound constraint
    constraint = next(a for a in res["assertions"] if a["predicate"] == "constraint")
    assert constraint["subject"] == "task-distill"
    assert constraint["object"] == "Never log raw session tokens"
    assert constraint["scope"] == {"task_id": "task-distill", "session_id": SESSION}
    assert constraint["valid_to"] is not None
    assert cid in constraint["source_evidence_cids"]

    # Check distilled Assertions
    predicates = {a["predicate"]: a["object"] for a in res["assertions"]}
    assert "conclusion" in predicates
    assert predicates["conclusion"] == "The user prefers concise summaries"
    assert "active_goal" in predicates
    assert predicates["active_goal"] == "Deliver milestone on time"


# ==============================================================================
# 7. Pre-Expiry Consolidation: working_expire(consolidate=True)
# ==============================================================================


def test_working_expire_with_consolidation_mode(engine_bundle: tuple[Any, str, str]) -> None:
    engine, tenant, user = engine_bundle
    tools = MemoryTools(engine)
    cid = _seed_evidence(engine, tenant, user, "Expiry consolidation evidence")
    now = datetime.now(UTC)
    identity = _identity(tenant, user)
    consolidator_identity = SessionIdentity(
        tenant_id=tenant,
        user_id=user,
        role="consolidator",
        source_trust_tier=0,
        agent_id=AGENT,
        session_id=SESSION,
    )

    # Seed short-lived conclusion
    tools.working_seed(
        tenant_id=tenant, session_id=SESSION, user_id=user, agent_id=AGENT,
        task_id="task-exp-cons", branch="main", kind="intermediate_conclusion",
        content="Database cache hits exceeded 99%", evidence_ids=[cid],
        ttl_seconds=60, created_at=now.isoformat(), session_identity=identity,
    )

    # Expire items at now + 120s with consolidate=True
    exp_res = tools.working_expire(
        tenant_id=tenant,
        session_id=SESSION,
        user_id=user,
        agent_id=AGENT,
        task_id="task-exp-cons",
        branch="main",
        expired_at=(now + timedelta(seconds=120)).isoformat(),
        role="consolidator",
        source_trust_tier=0,
        session_identity=consolidator_identity,
        consolidate=True,
    )

    assert len(exp_res["items"]) >= 1
    assert "consolidated" in exp_res
    assertions = exp_res["consolidated"]["assertions"]
    assert len(assertions) >= 1
    assert assertions[0]["object"] == "Database cache hits exceeded 99%"
    assert cid in assertions[0]["source_evidence_cids"]


# ==============================================================================
# 8. capture Turn Auto-Mirroring
# ==============================================================================


@pytest.mark.parametrize("mismatch", ["unverified", "tenant", "user", "session"])
def test_denied_mirror_never_records_or_projects_the_turn(engine_bundle, mismatch):
    engine, tenant, user = engine_bundle
    identity = {
        "unverified": None, "tenant": _identity("other", user),
        "user": _identity(tenant, "other"), "session": _identity(tenant, user, "other"),
    }[mismatch]
    with pytest.raises(PermissionError, match="mirroring"):
        MemoryTools(engine).capture(tenant, user, "user", "conversation", "I prefer green tea.",
                                    mirror_turn=True, session_id=SESSION, session_identity=identity)
    exported = engine.export_tenant(tenant)
    assert not exported["evidence"] and not exported["assertions"]
    assert not engine.list_working(tenant, SESSION, as_of=datetime.now(UTC))


@pytest.mark.parametrize("session", [SESSION, None])
def test_capture_turn_auto_mirroring(engine_bundle, session):
    engine, tenant, user = engine_bundle
    tools = MemoryTools(engine)

    def capture(text, mirror=True):
        return tools.capture(tenant, user, "assistant", "conversation", text,
                             session_id=session, mirror_turn=mirror, session_identity=_identity(tenant, user))

    single = capture("Hello Mnemosyne!", mirror=False)
    assert single["created"] and single["working_item_id"] is None
    turn = "I have updated your schedule for tomorrow."
    first, repeat = capture(turn), capture(turn)
    assert first["created"] and not first["idempotent"]
    assert repeat["idempotent"] and not repeat["created"]
    item, = engine.list_working(tenant, SESSION, as_of=datetime.now(UTC))
    assert first["working_item_id"] == repeat["working_item_id"] == item.item_id
    assert first["cid"] == repeat["cid"] and item.evidence_ids == [first["cid"]]
    assert item.kind == "conversation_turn" and item.content == turn and item.user_id == user


def test_replay_blocked_by_erasure_never_mirrors_the_plaintext(engine_bundle):
    engine, tenant, user = engine_bundle
    tools = MemoryTools(engine)
    args = tenant, user, "user", "conversation", "This violet notebook is private."
    cid = tools.capture(*args, session_id=SESSION)["cid"]
    engine.forget(tenant, cid)
    result = tools.capture(*args, session_id=SESSION, mirror_turn=True, session_identity=_identity(tenant, user))
    assert result["cid"] == cid and not result["created"] and not result["idempotent"]
    assert result["working_item_id"] is None
    assert engine.list_working(tenant, SESSION, as_of=datetime.now(UTC)) == []


# ==============================================================================
# 9. CLI End-to-End Execution with HMAC Signed Tokens
# ==============================================================================


def test_cli_working_replace_and_consolidate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = tmp_path / "cli-store.json"
    tenant, user = "tenant-cli-test", "user-cli-test"
    token = SessionTokenVerifier(SECRET).sign(_identity(tenant, user))

    # Ingest evidence for provenance
    capsys.readouterr()
    cli.main([
        "--store", str(store),
        "capture",
        "--tenant", tenant,
        "--user", user,
        "--source-type", "cli",
        "--source-identity", "cli-agent",
        "--session-id", SESSION,
        "--turn-index", "1",
        "--content", "Grounding evidence for CLI test",
    ])
    captured = json.loads(capsys.readouterr().out)
    cid = captured["cid"]

    now = datetime.now(UTC)

    # 1. working-replace without session-token fails
    with pytest.raises(SystemExit):
        cli.main([
            "--store", str(store),
            "working-replace",
            "--tenant", tenant,
            "--session-id", SESSION,
            "--user", user,
            "--agent-id", AGENT,
            "--task-id", "cli-task",
            "--branch", "main",
            "--kind", "active_goal",
            "--content", "Goal via CLI",
            "--evidence-cid", cid,
            "--ttl-seconds", "1200",
            "--created-at", now.isoformat(),
            "--source-trust-tier", "0",
        ])

    # 2. working-replace with session-token succeeds
    capsys.readouterr()
    rc = cli.main([
        "--store", str(store),
        "--session-secret", SECRET,
        "--session-token", token,
        "working-replace",
        "--tenant", tenant,
        "--session-id", SESSION,
        "--user", user,
        "--agent-id", AGENT,
        "--task-id", "cli-task",
        "--branch", "main",
        "--kind", "active_goal",
        "--content", "Goal via CLI with auth",
        "--evidence-cid", cid,
        "--ttl-seconds", "1200",
        "--created-at", now.isoformat(),
        "--source-trust-tier", "0",
    ])
    assert rc == 0
    replace_out = json.loads(capsys.readouterr().out)
    assert replace_out["item"]["content"] == "Goal via CLI with auth"

    # 3. working-consolidate with session-token succeeds
    capsys.readouterr()
    rc_cons = cli.main([
        "--store", str(store),
        "--session-secret", SECRET,
        "--session-token", token,
        "working-consolidate",
        "--tenant", tenant,
        "--session-id", SESSION,
        "--user", user,
        "--agent-id", AGENT,
        "--task-id", "cli-task",
        "--branch", "main",
        "--source-trust-tier", "0",
    ])
    assert rc_cons == 0
    cons_out = json.loads(capsys.readouterr().out)
    assert cons_out["consolidated_count"] >= 1
    assert len(cons_out["assertions"]) >= 1
    assert cons_out["assertions"][0]["object"] == "Goal via CLI with auth"


def test_completed_turn_replay_respects_a_retired_working_item(engine_bundle):
    engine, tenant, user = engine_bundle
    tools = MemoryTools(engine)

    def replay():
        return tools.observe_turn(
            tenant, user, SESSION, "Please finish the Atlas plan.", "OK.",
            observation_id="completed:same-turn", session_identity=_identity(tenant, user),
        )

    original = replay()
    item, = engine.list_working(tenant, SESSION, as_of=datetime.now(UTC))
    assert replay()["working_item_ids"] == original["working_item_ids"] == [item.item_id]
    assert engine.expire_working(tenant, expired_at=item.expires_at, session_id=SESSION)
    repeated = replay()
    assert repeated["episode_id"] == original["episode_id"]
    assert repeated["working_item_ids"] == []
    assert engine.list_working(tenant, SESSION, as_of=datetime.now(UTC)) == []


def test_mirror_retry_is_scoped_to_the_authorized_agent_and_task(engine_bundle):
    engine, tenant, user = engine_bundle
    tools = MemoryTools(engine)

    def capture(agent, task):
        return tools.capture(tenant, user, "assistant", "conversation", "Check the amber report",
                             metadata={"task_id": task}, session_id=SESSION, mirror_turn=True,
                             session_identity=_identity(tenant, user, agent=agent))

    items = [capture("red", "work"), capture("blue", "work"), capture("red", "leisure")]
    assert len({m["cid"] for m in items}) == 1
    assert len({m["working_item_id"] for m in items}) == 3
    assert capture("blue", "work")["working_item_id"] == items[1]["working_item_id"]
    assert {(w.agent_id, w.task_id) for w in engine.list_working(tenant, SESSION, as_of=datetime.now(UTC))} == {
        ("red", "work"), ("blue", "work"), ("red", "leisure"),
    }


def test_whole_second_ttl_orders_correctly_among_microsecond_items(engine_bundle):
    engine, tenant, user = engine_bundle
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(seconds=1)
    tick = timedelta(microseconds=1)
    source = _seed_evidence(engine, tenant, user)
    for name, delta in (("first", timedelta(0)), ("second", 2 * tick)):
        engine.put_working(WorkingMemoryItem(
            name, tenant, SESSION, user, AGENT, "tool_result", "task", name,
            start + delta, end + delta, [source],
        ))
    scope = (tenant, SESSION)
    assert engine.touch_working(*scope, "first", accessed_at=start + tick).access_count == 1
    assert [item.item_id for item in engine.list_working(*scope, as_of=start + 3 * tick)] == ["second", "first"]
    assert [item.item_id for item in engine.list_working(*scope, as_of=end + tick)] == ["second"]
    assert [item.item_id for item in engine.expire_working(tenant, expired_at=end + tick)] == ["first"]
    assert [item.item_id for item in engine.expire_working(tenant, expired_at=end + 2 * tick)] == ["second"]

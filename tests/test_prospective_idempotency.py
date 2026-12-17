"""Creation retries are durable, scoped, and cannot repeat a state transition."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from uuid import uuid4

import pytest

from mnemosyne.engine import (
    Intention,
    LocalMemoryEngine,
    ProspectiveOperatingPoint,
    TriggerEvaluationContext,
)
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.security import SessionIdentity
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import seed_evidence, seed_orphan_receipt, sql_reads, trace_sql


@pytest.fixture(params=["local", "sqlite", "postgres"])
def setup(request, tmp_path):
    tenant = f"retry-{uuid4().hex}"
    if request.param == "postgres":
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
        from mnemosyne.postgres_engine import PostgresEngine

        factory = partial(PostgresEngine, dsn, require_safe_role=False)
        close = PostgresEngine.close_connections
    elif request.param == "sqlite":
        factory = partial(SqliteEngine, tmp_path / "db")
        close = SqliteEngine.close
    else:
        factory = partial(LocalMemoryEngine, tmp_path / "store.json")
        close = LocalMemoryEngine.close
    engine = factory()
    identity = SessionIdentity(
        tenant_id=tenant,
        user_id="owner",
        agent_id="agent",
        role="agent",
        source_trust_tier=1,
        session_id="session",
    )
    cid = seed_evidence(
        engine, tenant, "owner", "Call the customer",
        source_type="episode", trust_tier=1, access_policy={"tenant": tenant},
    )
    due = "2026-10-04T12:00:00+00:00"
    arguments = dict(
        tenant_id=tenant,
        user_id="owner",
        agent_id="agent",
        trigger_type="exact_time",
        trigger_expression={"at": due},
        action={"kind": "notify", "message": "Call"},
        due_at=due,
        evidence_ids=[cid],
        session_identity=identity,
        idempotency_key="creation-1",
    )
    state = dict(
        engine=engine, arguments=arguments, factory=factory, close=close, tenant=tenant
    )
    try:
        yield state
    finally:
        engine = state["engine"]
        # Each case has a unique tenant in a disposable test database. Retain
        # its rows for diagnostics: runtime credentials deliberately cannot
        # perform the privileged cascades needed to delete an entire tenant.
        close(engine)


def _schedule(state, **changes):
    return MemoryTools(state["engine"]).schedule_intention(
        **{**state["arguments"], **changes}
    )


def test_owner_can_manage_reminders_without_exposing_restricted_source_text(setup, monkeypatch):
    from functools import wraps

    engine, tenant = setup["engine"], setup["tenant"]
    tools = MemoryTools(engine)
    identity = setup["arguments"]["session_identity"]
    operator = replace(identity, role="operator")
    hidden = seed_evidence(engine, tenant, "owner", "Call the private account",
                           access_policy={"allow_roles": ["operator"]})
    source = seed_evidence(engine, tenant, "owner", "Call", metadata={"source_evidence_cids": [hidden]})
    item = _schedule(setup, evidence_ids=[source], session_identity=operator)
    identifier = item["intention_id"]
    other = seed_evidence(engine, tenant, "second", "Second account")
    _schedule(setup, user_id="second", evidence_ids=[other], session_identity=replace(identity, user_id="second"))
    read = engine.list_intentions

    @wraps(read)
    def owner_only(*args, **kwargs):
        rows = read(*args, **kwargs)
        assert [row.user_id for row in rows] == ["owner"]
        return rows

    monkeypatch.setattr(engine, "list_intentions", owner_only)
    [visible] = tools.list_intentions(tenant, operator)["intentions"]
    assert visible["action"] == item["action"]
    assert tools.list_intentions(tenant, identity, include_revision=True)["intentions"] == []

    updated = tools.update_intention(tenant, identifier, "owner", "agent",
                                     due_at="2026-10-06T14:00:00Z", session_identity=identity)
    assert updated == {"intention_id": identifier, "status": "scheduled"}
    cancelled = tools.cancel_intention(tenant, identifier, cancelled_by="owner", session_identity=identity)
    assert cancelled == {"intention_id": identifier, "status": "cancelled"}
    [after] = tools.list_intentions(tenant, operator)["intentions"]
    assert after["status"] == "cancelled" and after["action"] == item["action"]


def test_legacy_reader_rejects_matching_id_and_owner_from_another_tenant(setup, monkeypatch):
    from mnemosyne._engine_prospective import find_intention

    engine, tenant = setup["engine"], setup["tenant"]
    identifier = _schedule(setup)["intention_id"]
    [item] = engine.list_intentions(tenant)
    foreign = replace(item, tenant_id="different", action={"message": "hidden"})
    monkeypatch.setattr(engine, "list_intentions", lambda tenant_id: [foreign, item])

    result = MemoryTools(engine).list_intentions(tenant, setup["arguments"]["session_identity"])
    assert result["intentions"] == [item.to_dict()]
    assert find_intention(engine, tenant, identifier) == item


def test_concurrent_retries_survive_reopening_without_duplicate_audit(setup):
    with ThreadPoolExecutor(max_workers=4) as pool:
        acknowledgements = list(pool.map(lambda _: _schedule(setup), range(8)))
    assert all(item == acknowledgements[0] for item in acknowledgements)
    before = setup["engine"].export_tenant(setup["tenant"])["audit_log"]
    assert len([row for row in before if row["op"] == "schedule_intention"]) == 1
    setup["close"](setup["engine"])
    setup["engine"] = setup["factory"]()
    assert _schedule(setup) == acknowledgements[0]
    assert setup["engine"].export_tenant(setup["tenant"])["audit_log"] == before
    assert len(setup["engine"].list_intentions(setup["tenant"])) == 1


@pytest.mark.parametrize("transition", ["update", "cancel", "fire"])
def test_retry_acknowledges_creation_without_reverting_later_state(setup, transition):
    original = _schedule(setup)
    engine, tenant = setup["engine"], setup["tenant"]
    if transition == "update":
        engine.update_intention(
            tenant,
            original["intention_id"],
            user_id="owner",
            agent_id="agent",
            session_id="session",
            action={"kind": "notify", "message": "Changed"},
        )
    elif transition == "cancel":
        engine.cancel_intention(
            tenant, original["intention_id"], cancelled_by="owner", session_id="session"
        )
    else:
        assert (
            len(
                engine.evaluate_due_intentions(
                    tenant,
                    evaluated_at=datetime(2026, 10, 4, 13, tzinfo=UTC),
                    trigger_context=TriggerEvaluationContext(
                        tenant_id=tenant,
                        infrastructure_available=True,
                        events=[],
                        conditions={},
                    ),
                    operating_point=ProspectiveOperatingPoint(
                        operating_point_id="test",
                        threshold=0.5,
                        measured_precision=0.9,
                        measured_recall=0.9,
                        measurement_cid="test-only",
                    ),
                )
            )
            == 1
        )
    before = engine.export_tenant(tenant)
    assert _schedule(setup) == original
    assert engine.export_tenant(tenant) == before


def test_key_conflict_is_nonmutating_and_session_scope_is_distinct(setup):
    first = _schedule(setup)
    before = setup["engine"].export_tenant(setup["tenant"])
    with pytest.raises(ValueError, match="idempotency conflict"):
        _schedule(setup, action={"kind": "notify", "message": "Different request"})
    assert setup["engine"].export_tenant(setup["tenant"]) == before
    second = _schedule(
        setup,
        session_identity=replace(
            setup["arguments"]["session_identity"], session_id="other"
        ),
    )
    assert second["intention_id"] != first["intention_id"]


def test_retry_rechecks_authority_and_cannot_restore_erased_intention(setup):
    _schedule(setup)
    with pytest.raises(PermissionError):
        _schedule(
            setup,
            session_identity=replace(
                setup["arguments"]["session_identity"], role="reader"
            ),
        )
    setup["engine"].forget(setup["tenant"], setup["arguments"]["evidence_ids"][0])
    with pytest.raises((ValueError, KeyError)):
        _schedule(setup)
    assert setup["engine"].list_intentions(setup["tenant"]) == []


@pytest.mark.parametrize("key", ["", "space key", "x" * 129, "é", 123, True])
def test_invalid_key_does_not_create_an_intention(setup, key):
    with pytest.raises(ValueError, match="idempotency_key"):
        _schedule(setup, idempotency_key=key)
    assert setup["engine"].list_intentions(setup["tenant"]) == []


def test_no_key_preserves_distinct_creation_behavior(setup):
    assert (
        _schedule(setup, idempotency_key=None)["intention_id"]
        != _schedule(setup, idempotency_key=None)["intention_id"]
    )


@pytest.mark.parametrize("missing", ["intention", "receipt"])
def test_incomplete_creation_history_fails_closed(setup, missing):
    original = _schedule(setup)
    engine, tenant = setup["engine"], setup["tenant"]
    retry = partial(_schedule, setup)
    if isinstance(engine, LocalMemoryEngine):
        if missing == "intention":
            del engine.intentions[(tenant, original["intention_id"])]
        else:
            engine.audit_log = [
                row for row in engine.audit_log if row["op"] != "schedule_intention"
            ]
        engine._persist()
    elif isinstance(engine, SqliteEngine):
        conn = engine._connect(tenant)
        if missing == "intention":
            conn.execute("DELETE FROM intentions WHERE tenant_id = ?", (tenant,))
        else:
            conn.execute("DELETE FROM audit_log WHERE tenant_id = ?", (tenant,))
        conn.commit()
    else:
        from mnemosyne.postgres_engine import _stable_uuid

        with engine.connect() as conn:
            with conn.cursor() as cur:
                engine._set_tenant(cur, _stable_uuid("tenant", tenant))
            if missing == "intention":
                changed = conn.execute(
                    "DELETE FROM intentions WHERE tenant_id = %s",
                    (_stable_uuid("tenant", tenant),),
                ).rowcount
            else:
                # Audit rows are append-only. Model an orphaned import without
                # disabling that production protection or deleting history.
                orphan = Intention.from_dict(original)
                orphan.intention_id = str(uuid4())
                changed = conn.execute(
                    "UPDATE intentions SET intention_id = %s WHERE tenant_id = %s",
                    (orphan.intention_id, _stable_uuid("tenant", tenant)),
                ).rowcount
                retry = partial(engine.schedule_intention, orphan, idempotent=True)
            assert changed == 1, "corruption fixture must mutate its one authorized intention"
    before = engine.export_tenant(tenant)
    with pytest.raises(ValueError, match="removed intention|missing creation receipt"):
        retry()
    assert engine.export_tenant(tenant) == before


def test_recurring_creation_retry_does_not_rewind_occurrence(setup):
    policy = {"type": "interval", "interval_seconds": 3600, "max_occurrences": 3}
    original = _schedule(setup, recurrence_policy=policy)
    engine, tenant = setup["engine"], setup["tenant"]
    engine.evaluate_due_intentions(
        tenant,
        evaluated_at=datetime(2026, 10, 4, 12, tzinfo=UTC),
        trigger_context=TriggerEvaluationContext(
            tenant_id=tenant, infrastructure_available=True, events=[], conditions={}
        ),
        operating_point=ProspectiveOperatingPoint(
            operating_point_id="test",
            threshold=0.5,
            measured_precision=0.9,
            measured_recall=0.9,
            measurement_cid="test-only",
        ),
    )
    before = engine.export_tenant(tenant)
    assert engine.list_intentions(tenant)[0].recurrence_state["occurrence"] == 1
    assert _schedule(setup, recurrence_policy=policy) == original
    assert engine.export_tenant(tenant) == before


def _update_arguments(state):
    original = _schedule(state)
    identity = state["arguments"]["session_identity"]
    tools = MemoryTools(state["engine"])
    assert (
        "revision"
        not in tools.list_intentions(state["tenant"], identity)["intentions"][0]
    )
    snapshot = tools.list_intentions(state["tenant"], identity, include_revision=True)[
        "intentions"
    ][0]
    return dict(
        tenant_id=state["tenant"],
        intention_id=original["intention_id"],
        user_id="owner",
        agent_id="agent",
        session_identity=identity,
        action={"kind": "notify", "message": "Revised"},
        expected_revision=snapshot["revision"],
        idempotency_key="update-1",
    )


def test_concurrent_update_retries_are_durable_and_audit_only_digests(setup):
    arguments = _update_arguments(setup)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda _: MemoryTools(setup["engine"]).update_intention(**arguments),
                range(8),
            )
        )
    assert all(item == results[0] for item in results)
    assert results[0]["revision"] != arguments["expected_revision"]
    before = setup["engine"].export_tenant(setup["tenant"])
    updates = [row for row in before["audit_log"] if row["op"] == "update_intention"]
    assert len(updates) == 1
    receipt = updates[0]["diff"]["update_request"]
    assert set(receipt) == {"key_digest", "request_digest", "result_revision"}
    assert all(len(value) == 64 for value in receipt.values())
    setup["close"](setup["engine"])
    setup["engine"] = setup["factory"]()
    assert MemoryTools(setup["engine"]).update_intention(**arguments) == results[0]
    assert setup["engine"].export_tenant(setup["tenant"]) == before


def test_concurrent_different_updates_cannot_both_use_stale_revision(setup):
    arguments = _update_arguments(setup)

    def attempt(number):
        try:
            return MemoryTools(setup["engine"]).update_intention(
                **{
                    **arguments,
                    "idempotency_key": f"update-{number}",
                    "action": {"kind": "notify", "message": f"Winner {number}"},
                }
            )
        except ValueError as error:
            assert "revision conflict" in str(error)
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(attempt, range(4)))
    winners = [result for result in results if result is not None]
    assert len(winners) == 1
    assert (
        setup["engine"].list_intentions(setup["tenant"])[0].action
        == winners[0]["action"]
    )


@pytest.mark.parametrize("later", ["update", "cancel", "fire"])
def test_old_update_retry_returns_current_state_without_reapplying(setup, later):
    arguments = _update_arguments(setup)
    tools = MemoryTools(setup["engine"])
    tools.update_intention(**arguments)
    engine, tenant = setup["engine"], setup["tenant"]
    if later == "update":
        tools.update_intention(
            **{
                **arguments,
                "idempotency_key": None,
                "expected_revision": None,
                "action": {"kind": "notify", "message": "Later edit"},
            }
        )
    elif later == "cancel":
        engine.cancel_intention(
            tenant,
            arguments["intention_id"],
            cancelled_by="owner",
            session_id="session",
        )
    else:
        engine.evaluate_due_intentions(
            tenant,
            evaluated_at=datetime(2026, 10, 4, 13, tzinfo=UTC),
            trigger_context=TriggerEvaluationContext(
                tenant_id=tenant,
                infrastructure_available=True,
                events=[],
                conditions={},
            ),
            operating_point=ProspectiveOperatingPoint(
                operating_point_id="test",
                threshold=0.5,
                measured_precision=0.9,
                measured_recall=0.9,
                measurement_cid="test-only",
            ),
        )
    before = engine.export_tenant(tenant)
    expected = tools.list_intentions(
        tenant, arguments["session_identity"], include_revision=True
    )["intentions"][0]
    assert tools.update_intention(**arguments) == expected
    assert engine.export_tenant(tenant) == before
    with pytest.raises(ValueError, match="idempotency conflict"):
        tools.update_intention(
            **{**arguments, "action": {"kind": "notify", "message": "Forged retry"}}
        )
    with pytest.raises(PermissionError):
        tools.update_intention(
            **{
                **arguments,
                "session_identity": replace(
                    arguments["session_identity"], session_id="wrong"
                ),
            }
        )


def test_keyed_noop_gets_durable_receipt_and_rejects_repurposed_key(setup):
    arguments = _update_arguments(setup)
    arguments["action"] = setup["engine"].list_intentions(setup["tenant"])[0].action
    tools = MemoryTools(setup["engine"])
    result = tools.update_intention(**arguments)
    assert result["revision"] == arguments["expected_revision"]
    before = setup["engine"].export_tenant(setup["tenant"])
    assert (
        len([row for row in before["audit_log"] if row["op"] == "update_intention"])
        == 1
    )
    assert tools.update_intention(**arguments) == result
    with pytest.raises(ValueError, match="idempotency conflict"):
        tools.update_intention(
            **{**arguments, "action": {"kind": "notify", "message": "Changed"}}
        )
    assert setup["engine"].export_tenant(setup["tenant"]) == before


@pytest.mark.parametrize(
    "overrides",
    [
        {"expected_revision": None},
        {"idempotency_key": None},
        {"expected_revision": "invalid"},
        {"idempotency_key": "space key"},
    ],
)
def test_update_retry_requires_both_valid_key_and_revision(setup, overrides):
    arguments = _update_arguments(setup)
    before = setup["engine"].export_tenant(setup["tenant"])
    with pytest.raises(ValueError):
        MemoryTools(setup["engine"]).update_intention(**{**arguments, **overrides})
    assert setup["engine"].export_tenant(setup["tenant"]) == before


@pytest.mark.parametrize("operation", ["update", "cancel"])
def test_failed_mutation_rolls_back_state_and_receipt_then_allows_retry(
    setup, monkeypatch, operation
):
    arguments = (
        _update_arguments(setup) if operation == "update" else _cancel_arguments(setup)
    )
    engine, tenant = setup["engine"], setup["tenant"]
    before = engine.export_tenant(tenant)
    method = "_audit_row" if isinstance(engine, SqliteEngine) else "_audit"
    original = getattr(engine, method)

    def fail_after_audit(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("injected before commit")

    with monkeypatch.context() as patch:
        patch.setattr(engine, method, fail_after_audit)
        with pytest.raises(RuntimeError, match="injected before commit"):
            getattr(MemoryTools(engine), f"{operation}_intention")(**arguments)
    assert engine.export_tenant(tenant) == before
    result = getattr(MemoryTools(engine), f"{operation}_intention")(**arguments)
    assert result["status"] == ("scheduled" if operation == "update" else "cancelled")


@pytest.mark.parametrize("operation", ["update", "cancel"])
def test_mutation_retry_rechecks_erased_provenance(setup, operation):
    arguments = (
        _update_arguments(setup) if operation == "update" else _cancel_arguments(setup)
    )
    mutate = getattr(MemoryTools(setup["engine"]), f"{operation}_intention")
    mutate(**arguments)
    setup["engine"].forget(setup["tenant"], setup["arguments"]["evidence_ids"][0])
    with pytest.raises((KeyError, ValueError)):
        mutate(**arguments)
    assert setup["engine"].list_intentions(setup["tenant"]) == []


def _cancel_arguments(state):
    update = _update_arguments(state)
    return {
        name: update[name]
        for name in (
            "tenant_id",
            "intention_id",
            "session_identity",
            "expected_revision",
        )
    } | {
        "cancelled_by": "owner",
        "idempotency_key": "cancel-1",
    }


def test_concurrent_cancel_retries_survive_reopening_and_reject_changed_precondition(
    setup,
):
    arguments = _cancel_arguments(setup)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda _: MemoryTools(setup["engine"]).cancel_intention(**arguments),
                range(8),
            )
        )
    assert all(result == results[0] for result in results)
    assert results[0]["status"] == "cancelled"
    assert results[0]["revision"] != arguments["expected_revision"]
    before = setup["engine"].export_tenant(setup["tenant"])
    cancellations = [
        row for row in before["audit_log"] if row["op"] == "cancel_intention"
    ]
    assert len(cancellations) == 1
    assert set(cancellations[0]["diff"]["cancel_request"]) == {
        "key_digest",
        "request_digest",
        "result_revision",
    }
    setup["close"](setup["engine"])
    setup["engine"] = setup["factory"]()
    tools = MemoryTools(setup["engine"])
    assert tools.cancel_intention(**arguments) == results[0]
    with pytest.raises(ValueError, match="idempotency conflict"):
        tools.cancel_intention(
            **{**arguments, "expected_revision": results[0]["revision"]}
        )
    with pytest.raises(PermissionError):
        tools.cancel_intention(
            **{
                **arguments,
                "session_identity": replace(
                    arguments["session_identity"], session_id="wrong"
                ),
            }
        )
    assert setup["engine"].export_tenant(setup["tenant"]) == before


def test_cancel_and_update_cannot_both_accept_the_same_prior_state(setup):
    cancel = _cancel_arguments(setup)
    update = {
        "tenant_id": cancel["tenant_id"],
        "intention_id": cancel["intention_id"],
        "user_id": "owner",
        "agent_id": "agent",
        "session_identity": cancel["session_identity"],
        "expected_revision": cancel["expected_revision"],
        "idempotency_key": "update-race",
        "action": {"kind": "notify", "message": "Changed before cancel"},
    }

    def attempt(operation):
        try:
            getattr(MemoryTools(setup["engine"]), f"{operation}_intention")(
                **(cancel if operation == "cancel" else update)
            )
            return operation
        except ValueError as error:
            assert "revision conflict" in str(error)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [
            result for result in pool.map(attempt, ("cancel", "update")) if result
        ]
    assert len(winners) == 1
    state = setup["engine"].list_intentions(setup["tenant"])[0]
    assert state.status == ("cancelled" if winners[0] == "cancel" else "scheduled")
    if winners[0] == "update":
        assert state.action == update["action"]


def _fire_due(engine, tenant):
    return engine.evaluate_due_intentions(
        tenant, evaluated_at=datetime(2026, 10, 4, 13, tzinfo=UTC),
        trigger_context=TriggerEvaluationContext(
            tenant_id=tenant, infrastructure_available=True, events=[], conditions={},
        ),
        operating_point=ProspectiveOperatingPoint(
            operating_point_id="test", threshold=0.5, measured_precision=0.9,
            measured_recall=0.9, measurement_cid="test-only",
        ),
    )


def test_a_conflicting_audit_identity_cannot_produce_a_second_delivery(setup):
    from mnemosyne.engine import intention_fire_receipt_id

    engine, tenant = setup["engine"], setup["tenant"]
    item = _schedule(setup)
    seed_orphan_receipt(engine, tenant, intention_fire_receipt_id(tenant, item["intention_id"]))
    with pytest.raises(RuntimeError, match="audit"):
        _fire_due(engine, tenant)
    current, = engine.list_intentions(tenant)
    assert current.status == "scheduled" and current.recurrence_state["occurrence"] == 0
    assert not [row for row in engine.export_tenant(tenant)["audit_log"] if row["op"] == "fire_intention"]
    with pytest.raises(RuntimeError, match="audit"):
        _fire_due(engine, tenant)


def test_retired_reminder_cannot_block_an_unrelated_delivery(setup):
    engine, tenant = setup["engine"], setup["tenant"]
    stale = _schedule(setup)
    live_cid = seed_evidence(engine, tenant, "owner", "Collect the package", trust_tier=1)
    live = _schedule(setup, evidence_ids=[live_cid], idempotency_key="package")
    assert engine.retire_evidence(tenant, stale["evidence_ids"][0])
    assert [i.intention_id for i in _fire_due(engine, tenant)] == [live["intention_id"]]
    assert _fire_due(engine, tenant) == []
    receipts = [a for a in engine.export_tenant(tenant)["audit_log"] if a["op"] == "fire_intention"]
    assert [r["target_id"] for r in receipts] == [live["intention_id"]]


def test_due_batch_checks_shared_citations_once_without_reading_bodies(setup, monkeypatch):
    engine, tenant = setup["engine"], setup["tenant"]
    cids = [seed_evidence(engine, tenant, "owner", f"Delivery {n}", trust_tier=1) for n in range(8)]
    expected = sorted(
        _schedule(setup, idempotency_key=f"ship-{n}", evidence_ids=cids[n:])["intention_id"]
        for n in range(6)
    )
    scans = []
    if isinstance(engine, LocalMemoryEngine):
        rows = engine.evidence
        read = type(rows).in_branch

        def observe(self, *args):
            if self is rows:
                scans.append(args)
            return read(self, *args)

        monkeypatch.setattr(type(rows), "in_branch", observe)
    with trace_sql(engine, tenant) as statements:
        assert [i.intention_id for i in _fire_due(engine, tenant)] == expected
    reads = sql_reads(statements, "evidence")
    assert not scans
    if not isinstance(engine, LocalMemoryEngine):
        assert len(reads) == 1
        assert "select *" not in reads[0] and "embedding" not in reads[0] and "content" not in reads[0]


def test_cancel_and_fire_have_one_winning_transition(setup):
    cancel = _cancel_arguments(setup)
    engine, tenant = setup["engine"], setup["tenant"]

    def attempt(operation):
        if operation == "fire":
            return len(_fire_due(engine, tenant))
        try:
            MemoryTools(engine).cancel_intention(**cancel)
            return True
        except ValueError as error:
            assert "fired intention" in str(error) or "revision conflict" in str(error)
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        cancelled, firings = list(pool.map(attempt, ("cancel", "fire")))
    assert int(cancelled) + firings == 1
    assert engine.list_intentions(tenant)[0].status == (
        "cancelled" if cancelled else "fired"
    )


def test_new_key_for_already_cancelled_state_is_an_audited_noop(setup):
    arguments = _cancel_arguments(setup)
    tools = MemoryTools(setup["engine"])
    first = tools.cancel_intention(**arguments)
    second_args = {
        **arguments,
        "expected_revision": first["revision"],
        "idempotency_key": "cancel-2",
    }
    assert tools.cancel_intention(**second_args) == first
    before = setup["engine"].export_tenant(setup["tenant"])
    assert (
        len([row for row in before["audit_log"] if row["op"] == "cancel_intention"])
        == 2
    )
    assert tools.cancel_intention(**second_args) == first
    assert setup["engine"].export_tenant(setup["tenant"]) == before


def test_shared_agent_name_is_not_an_owner_identity(setup):
    item = _schedule(setup)
    engine, tenant = setup["engine"], setup["tenant"]
    other = replace(setup["arguments"]["session_identity"], user_id="agent", agent_id="unrelated")
    before = engine.export_tenant(tenant)
    with pytest.raises(PermissionError):
        MemoryTools(engine).cancel_intention(
            tenant, item["intention_id"], cancelled_by=other.user_id, session_identity=other,
        )
    assert engine.export_tenant(tenant) == before


def test_cancel_result_comes_from_the_locked_transition(setup, monkeypatch):
    arguments = _cancel_arguments(setup)
    engine = setup["engine"]
    read = engine.list_intentions
    calls = []

    def observe(*args, **kwargs):
        calls.append(args)
        return read(*args, **kwargs)

    monkeypatch.setattr(engine, "list_intentions", observe)
    tools = MemoryTools(engine)
    result = tools.cancel_intention(**arguments)
    assert result["status"] == "cancelled"
    assert tools.cancel_intention(**arguments) == result
    assert calls == []
    assert read(setup["tenant"])[0].status == result["status"]


def test_explicit_uuid_reminder_owner_is_not_a_legacy_alias(setup):
    from mnemosyne.ids import stable_uuid

    engine, tenant = setup["engine"], setup["tenant"]
    identity = setup["arguments"]["session_identity"]
    owner = stable_uuid("user", identity.user_id)
    cid = seed_evidence(engine, tenant, owner, "Reminder for a different account", trust_tier=1)
    item = _schedule(
        setup, user_id=owner, session_identity=replace(identity, user_id=owner), evidence_ids=[cid],
    )
    before = engine.export_tenant(tenant)
    with pytest.raises(PermissionError):
        MemoryTools(engine).cancel_intention(
            tenant, item["intention_id"], cancelled_by=identity.agent_id, session_identity=identity,
        )
    assert engine.export_tenant(tenant) == before


@pytest.mark.parametrize("setup", ["sqlite"], indirect=True)
def test_old_creation_and_cancellation_still_replay_after_compaction(setup):
    from mnemosyne.cli import compact_local_store

    engine, tenant = setup["engine"], setup["tenant"]
    original = _schedule(setup)
    tools = MemoryTools(engine)
    cancel = _cancel_arguments(setup)
    cancelled = tools.cancel_intention(**cancel)
    with engine._connect(tenant) as conn:
        conn.execute("""UPDATE audit_log SET record=json_set(record,'$.at','2000-01-01T00:00:00Z')
                        WHERE json_extract(record,'$.op') LIKE '%intention%'""")
    before = engine.export_tenant(tenant)
    compact_local_store(engine._tenant_db_path(tenant), max_audit_record_bytes=80)
    assert _schedule(setup) == original
    assert tools.cancel_intention(**cancel) == cancelled
    assert engine.export_tenant(tenant) == before

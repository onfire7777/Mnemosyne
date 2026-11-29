"""Opaque-box E2E tests for R5.2 (F15) PostgreSQL locking/parity and R5.3 (F16) shared engine parity."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
import math
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

import mnemosyne.engine as engine_mod
from mnemosyne.engine import (
    Intention,
    MemoryEngine,
    ProspectiveOperatingPoint,
    TriggerEvaluationContext,
    WorkingMemoryItem,
    intention_revision,
)
from mnemosyne.knowledge_pages import (
    AcyclicCustodyViolation,
    CustodyNotFoundError,
    KnowledgePage,
    KnowledgePageConflict,
)
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Assertion, Evidence, Preference
from mnemosyne.observations import Observation, ObservationConflict, ProofQuoteValidationError
from mnemosyne.passages import OPENIE_PROMPT, PassageGraphIndex, PassageIndexStore
import mnemosyne.postgres_engine as postgres_engine_mod
from mnemosyne.postgres_engine import PostgresEngine
from mnemosyne.privacy import ErasureMode
from mnemosyne.retrieval import LocalSimilarityReranker
from mnemosyne.security import SystemPromptSinkError, TrustTier
import mnemosyne.sqlite_engine as sqlite_engine_mod
from tests.e2e_mnemosyne.harness import (
    DeterministicEmbeddingProvider,
    close_engine_safely,
    create_pg_engine,
    observation_upsert,
    unique_tenant_id,
)

_OPERATING_POINT = ProspectiveOperatingPoint(
    operating_point_id="e2e-op-v1",
    threshold=0.8,
    measured_precision=0.95,
    measured_recall=0.9,
    measurement_cid="cidv1:e2e-measurement",
)


def _seed_live_evidence(
    engine: Any,
    tenant_id: str,
    content: str = "PostgreSQL and SQLite shared custody verification source.",
    *,
    user_id: str = "user-1",
    actor: str = "user",
    source_type: str = "chat",
    trust_tier: int = 0,
    sensitivity: int = 0,
    session_id: str | None = None,
    source_identity: str | None = None,
    embedding: list[float] | None = None,
    branch: str = "main",
    metadata: dict[str, Any] | None = None,
) -> str:
    return engine.append_evidence(
        Evidence(
            tenant_id=tenant_id,
            user_id=user_id,
            actor=actor,
            source_type=source_type,
            content=content,
            trust_tier=trust_tier,
            sensitivity=sensitivity,
            session_id=session_id,
            source_identity=source_identity,
            embedding=embedding,
            access_policy={"tenant": tenant_id, "allow_principals": [user_id]},
            metadata=dict(metadata or {}),
        ),
        branch=branch,
    )


def _make_working_item(
    tenant_id: str,
    cid: str,
    *,
    item_id: str = "wm-1",
    session_id: str = "sess-1",
    user_id: str = "user-1",
    agent_id: str = "codex",
    kind: str = "active_goal",
    content: str = "Finish parity test suite.",
    now: datetime | None = None,
    ttl_hours: float = 2.0,
    salience: float = 0.6,
    trust_tier: int = 0,
    status: str = "active",
    metadata: dict[str, Any] | None = None,
) -> WorkingMemoryItem:
    base = now or datetime(2026, 7, 16, 12, 0, tzinfo=UTC)
    return WorkingMemoryItem(
        item_id=item_id,
        tenant_id=tenant_id,
        session_id=session_id,
        user_id=user_id,
        agent_id=agent_id,
        kind=kind,
        task_id="task-1",
        content=content,
        created_at=base,
        expires_at=base + timedelta(hours=ttl_hours),
        evidence_ids=[cid],
        trust_tier=trust_tier,
        access_policy={"tenant": tenant_id, "allow_principals": [user_id]},
        metadata=dict(metadata or {}),
        salience=salience,
        status=status,  # type: ignore[arg-type]
    )


def _make_intention(
    tenant_id: str,
    cid: str,
    *,
    intention_id: str = "int-1",
    user_id: str = "user-1",
    agent_id: str = "codex",
    session_id: str = "sess-1",
    trigger_type: str = "exact_time",
    trigger_expression: dict[str, Any] | None = None,
    due_at: datetime | None = None,
    dependencies: list[str] | None = None,
) -> Intention:
    due = due_at or datetime(2026, 7, 16, 12, 0, tzinfo=UTC)
    expr = trigger_expression if trigger_expression is not None else {"at": due.isoformat()}
    return Intention(
        intention_id=intention_id,
        tenant_id=tenant_id,
        user_id=user_id,
        agent_id=agent_id,
        trigger_type=trigger_type,
        trigger_expression=expr,
        action={"type": "remind", "message": "Check parity status."},
        due_at=due,
        dependencies=list(dependencies or []),
        evidence_ids=[cid],
        session_id=session_id,
        recurrence_policy={"type": "none"},
    )


# =============================================================================
# Feature F15 (R5.2): PostgreSQL Locking, Fencing & Live-PG Parity
# =============================================================================


@pytest.mark.live_pg
def test_tier1_f15_concurrent_forget_and_source_transaction_zero_deadlocks(
    pg_dsn: str,
    e2e_tenant_id: str,
) -> None:
    """Tier 1 (F15): Concurrent forget and source_transaction on the same tenant complete without PG deadlocks."""
    eng_a = create_pg_engine(pg_dsn)
    eng_b = create_pg_engine(pg_dsn)
    try:
        cids = [
            _seed_live_evidence(eng_a, e2e_tenant_id, f"Lock ordering seed item {i}")
            for i in range(6)
        ]

        barrier = threading.Barrier(2)

        def run_forgets() -> list[dict[str, Any]]:
            barrier.wait(timeout=5.0)
            out = []
            for cid in cids[:3]:
                out.append(eng_a.forget(e2e_tenant_id, cid, requested_by="user"))
            return out

        def run_transactions() -> list[str]:
            barrier.wait(timeout=5.0)
            added = []
            for idx in range(3):
                with eng_b.source_transaction(e2e_tenant_id):
                    cid = _seed_live_evidence(
                        eng_b,
                        e2e_tenant_id,
                        f"Concurrent tx evidence {idx}",
                        embedding=[0.1] * 1024,
                    )
                    added.append(cid)
            return added

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_forget = pool.submit(run_forgets)
            f_tx = pool.submit(run_transactions)
            forget_res = f_forget.result(timeout=20.0)
            tx_cids = f_tx.result(timeout=20.0)

        assert all(row["erased"] is True for row in forget_res)
        for cid in cids[:3]:
            assert eng_a.evidence_is_erased(e2e_tenant_id, cid) is True
        for cid in tx_cids:
            assert eng_a.get_evidence(e2e_tenant_id, cid) is not None
    finally:
        close_engine_safely(eng_a)
        close_engine_safely(eng_b)


@pytest.mark.live_pg
def test_tier1_f15_concurrent_merge_forget_and_source_transaction_serialize(
    pg_dsn: str,
    e2e_tenant_id: str,
) -> None:
    """Tier 1 (F15): Concurrent merge, forget, and source_transaction serialize cleanly preserving custody invariants."""
    eng_a = create_pg_engine(pg_dsn)
    eng_b = create_pg_engine(pg_dsn)
    try:
        main_cid = _seed_live_evidence(eng_a, e2e_tenant_id, "Main branch target for erasure")
        eng_a.branch("scratch-m", frm="main", tenant_id=e2e_tenant_id)
        branch_cid = _seed_live_evidence(
            eng_a, e2e_tenant_id, "Scratch branch memory to merge", branch="scratch-m"
        )

        barrier = threading.Barrier(2)

        def do_merge() -> Any:
            barrier.wait(timeout=5.0)
            return eng_a.merge("scratch-m", into="main", tenant_id=e2e_tenant_id)

        def do_forget_and_write() -> str:
            barrier.wait(timeout=5.0)
            eng_b.forget(e2e_tenant_id, main_cid)
            with eng_b.source_transaction(e2e_tenant_id):
                return _seed_live_evidence(
                    eng_b,
                    e2e_tenant_id,
                    "Post-forget tx evidence",
                    embedding=[0.1] * 1024,
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_merge = pool.submit(do_merge)
            f_other = pool.submit(do_forget_and_write)
            merge_report = f_merge.result(timeout=20.0)
            new_cid = f_other.result(timeout=20.0)

        assert merge_report is not None
        assert eng_a.get_evidence(e2e_tenant_id, branch_cid, branch="main") is not None
        assert eng_a.get_evidence(e2e_tenant_id, main_cid, branch="main") is None
        assert eng_a.evidence_is_erased(e2e_tenant_id, main_cid, branch="main") is True
        assert eng_a.get_evidence(e2e_tenant_id, new_cid, branch="main") is not None
    finally:
        close_engine_safely(eng_a)
        close_engine_safely(eng_b)


@pytest.mark.live_pg
def test_tier1_f15_mental_model_guard_tenant_scoped_fencing_unblocked_for_other_tenants(
    pg_dsn: str,
) -> None:
    """Tier 1 (F15): mental_model_guard fences same-tenant source writes while unrelated tenant writes and guards proceed immediately."""
    tenant_a = unique_tenant_id("e2e_f15_a")
    tenant_b = unique_tenant_id("e2e_f15_b")
    eng_a = create_pg_engine(pg_dsn)
    eng_b = create_pg_engine(pg_dsn)
    eng_c = create_pg_engine(pg_dsn)
    try:
        eng_a.ensure_tenant_and_branch(tenant_a)
        eng_b.ensure_tenant_and_branch(tenant_b)

        entered = threading.Event()
        release = threading.Event()
        guard_error: list[BaseException] = []

        def hold_guard_a() -> None:
            try:
                with eng_a.mental_model_guard(tenant_a):
                    entered.set()
                    release.wait(timeout=10.0)
            except BaseException as exc:
                guard_error.append(exc)
                entered.set()

        t_a = threading.Thread(target=hold_guard_a, daemon=True)
        t_a.start()
        assert entered.wait(timeout=5.0)
        assert not guard_error

        same_tenant_entered = threading.Event()
        same_tenant_done = threading.Event()
        same_tenant_cids: list[str] = []
        same_tenant_error: list[BaseException] = []

        def try_same_tenant_write() -> None:
            try:
                with eng_c.source_transaction(tenant_a):
                    same_tenant_entered.set()
                    same_tenant_cids.append(
                        _seed_live_evidence(
                            eng_c,
                            tenant_a,
                            "Tenant A fenced write after guard release",
                            embedding=[0.1] * 1024,
                        )
                    )
            except BaseException as exc:
                same_tenant_error.append(exc)
            finally:
                same_tenant_done.set()

        t_same = threading.Thread(target=try_same_tenant_write, daemon=True)
        try:
            # Same-tenant source_transaction must block while tenant_a holds mental_model_guard.
            t_same.start()
            assert same_tenant_entered.wait(timeout=0.3) is False
            assert not same_tenant_error

            # While tenant_a holds mental_model_guard, tenant_b writes and enters its own guard without blocking.
            t0 = time.monotonic()
            with eng_b.source_transaction(tenant_b):
                cid_b = _seed_live_evidence(
                    eng_b,
                    tenant_b,
                    "Tenant B unblocked write",
                    embedding=[0.1] * 1024,
                )
            eng_b.upsert_assertion(
                Assertion(
                    tenant_id=tenant_b,
                    user_id="user-1",
                    subject="TenantB",
                    predicate="status",
                    object="unblocked",
                    status="active",
                    source_evidence_cids=[cid_b],
                    access_policy={"tenant": tenant_b},
                )
            )
            with eng_b.mental_model_guard(tenant_b):
                assert eng_b.get_evidence(tenant_b, cid_b) is not None
            elapsed = time.monotonic() - t0
            assert elapsed < 3.0
            assert same_tenant_entered.is_set() is False
        finally:
            release.set()
            t_a.join(timeout=5.0)
            t_same.join(timeout=5.0)

        assert not guard_error
        assert not same_tenant_error
        assert same_tenant_done.is_set() is True
        assert same_tenant_entered.is_set() is True
        assert len(same_tenant_cids) == 1
        assert eng_a.get_evidence(tenant_a, same_tenant_cids[0]) is not None
    finally:
        close_engine_safely(eng_a)
        close_engine_safely(eng_b)
        close_engine_safely(eng_c)


@pytest.mark.live_pg
def test_tier1_f15_live_pg_observation_reconcile_corroboration_and_supersession(
    pg_engine: PostgresEngine,
    e2e_tenant_id: str,
) -> None:
    """Tier 1 (F15): Live-PG observation_reconcile merges corroborations and supersedes contradictions on one connection."""
    cid1 = _seed_live_evidence(
        pg_engine,
        e2e_tenant_id,
        "Atlas deploys with Helm charts.",
        source_identity="session-corrob-1",
    )
    cid2 = _seed_live_evidence(
        pg_engine,
        e2e_tenant_id,
        "Atlas deploys with Helm charts in staging too.",
        actor="user",
        source_type="chat",
        source_identity="session-corrob-2",
    )
    cid3 = _seed_live_evidence(
        pg_engine,
        e2e_tenant_id,
        "Atlas replaced Helm with Terraform modules.",
    )

    obs1 = Observation(
        observation_id="obs-pg-1",
        tenant_id=e2e_tenant_id,
        user_id="user-1",
        subject="Atlas",
        topic="deployment",
        content="Atlas deploys with Helm charts.",
        source_evidence_cids=[cid1],
        proof_quotes=[{"cid": cid1, "quote": "Atlas deploys with Helm charts."}],
    )
    oid1 = observation_upsert(pg_engine, obs1)
    assert oid1 == "obs-pg-1"

    # Corroborating merge
    obs_corrob = Observation(
        observation_id="obs-pg-corrob",
        tenant_id=e2e_tenant_id,
        user_id="user-1",
        subject="Atlas",
        topic="deployment",
        content="Atlas deploys with Helm charts.",
        source_evidence_cids=[cid2],
        proof_quotes=[{"cid": cid2, "quote": "Atlas deploys with Helm charts"}],
    )
    merged, created_new = pg_engine.observation_reconcile(
        e2e_tenant_id, branch="main", observation=obs_corrob
    )
    assert created_new is False
    assert merged.version >= 2
    assert cid2 in merged.source_evidence_cids
    assert merged.standing >= obs1.standing

    # Contradicting supersession
    obs_contra = Observation(
        observation_id="obs-pg-2",
        tenant_id=e2e_tenant_id,
        user_id="user-1",
        subject="Atlas",
        topic="deployment",
        content="Atlas replaced Helm with Terraform modules.",
        source_evidence_cids=[cid3],
        proof_quotes=[{"cid": cid3, "quote": "Atlas replaced Helm with Terraform modules."}],
        contradiction_history=[
            {
                "prior_observation_id": "obs-pg-1",
                "content": "Atlas deploys with Helm charts.",
                "superseding_evidence_cids": [cid3],
                "rationale": "Infrastructure tool migration",
            }
        ],
    )
    new_obs, created_contra = pg_engine.observation_reconcile(
        e2e_tenant_id, branch="main", observation=obs_contra
    )
    assert created_contra is True
    assert new_obs.status == "active"
    superseded = pg_engine.observation_get(e2e_tenant_id, "obs-pg-1", validate_custody=False)
    assert superseded is not None and superseded.status == "superseded"
    audit = pg_engine.export_tenant(e2e_tenant_id)["audit_log"]
    assert audit


@pytest.mark.live_pg
def test_tier1_f15_live_pg_semantic_correction_and_hard_delete_audit_custody(
    pg_engine: PostgresEngine,
    e2e_tenant_id: str,
) -> None:
    """Tier 1 (F15): Live-PG semantic correction supersedes prior assertion and HARD_DELETE_LEGAL redacts audit payloads."""
    start = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
    secret_text = "Confidential coffee preference secret 9988"
    cid = _seed_live_evidence(pg_engine, e2e_tenant_id, secret_text)

    first = pg_engine.upsert_assertion(
        Assertion(
            tenant_id=e2e_tenant_id,
            user_id="user-1",
            subject="user",
            predicate="like",
            object="coffee",
            status="active",
            valid_from=start,
            source_evidence_cids=[cid],
            trust_tier=0,
        )
    )
    second = pg_engine.upsert_assertion(
        Assertion(
            tenant_id=e2e_tenant_id,
            user_id="user-1",
            subject="user",
            predicate="do_not_like",
            object="coffee",
            status="active",
            valid_from=start + timedelta(days=1),
            trust_tier=0,
        )
    )
    rows = {r["id"]: r for r in pg_engine.export_tenant(e2e_tenant_id)["assertions"]}
    assert rows[first]["status"] == "superseded"
    assert rows[first]["superseded_by"] == second
    assert rows[second]["status"] == "active"

    # HARD_DELETE_LEGAL removes row and redacts audit_log secret payloads cleanly.
    erasure = pg_engine.forget(
        e2e_tenant_id,
        cid,
        requested_by="user",
        erasure_mode=ErasureMode.HARD_DELETE_LEGAL,
    )
    assert erasure["erased"] is True
    assert pg_engine.get_evidence(e2e_tenant_id, cid) is None
    exported = pg_engine.export_tenant(e2e_tenant_id)
    assert secret_text not in str(exported["audit_log"])


@pytest.mark.live_pg
def test_tier2_f15_guard_and_source_transaction_nesting_fails_closed(
    pg_engine: PostgresEngine,
    e2e_tenant_id: str,
) -> None:
    """Tier 2 (F15): Nesting mental_model_guard and source_transaction fails closed and cleans up pinned state."""
    pg_engine.ensure_tenant_and_branch(e2e_tenant_id)

    with pg_engine.mental_model_guard(e2e_tenant_id):
        with pytest.raises(RuntimeError):
            with pg_engine.source_transaction(e2e_tenant_id):
                pytest.fail("source_transaction must not open inside mental_model_guard")
    assert pg_engine._active_mental_model_connection(e2e_tenant_id) is None

    with pytest.raises(RuntimeError):
        with pg_engine.source_transaction(e2e_tenant_id):
            with pg_engine.mental_model_guard(e2e_tenant_id):
                pytest.fail("mental_model_guard must not open inside source_transaction")
    assert pg_engine._active_mental_model_connection(e2e_tenant_id) is None


@pytest.mark.live_pg
def test_tier2_f15_cross_tenant_guard_and_branch_tenant_requirements_fail_closed(
    pg_engine: PostgresEngine,
) -> None:
    """Tier 2 (F15): Cross-tenant calls inside mental_model_guard and missing tenant_id on merge/discard fail closed."""
    tenant_a = unique_tenant_id("e2e_guard_a")
    tenant_b = unique_tenant_id("e2e_guard_b")
    pg_engine.ensure_tenant_and_branch(tenant_a)
    pg_engine.ensure_tenant_and_branch(tenant_b)

    with pg_engine.mental_model_guard(tenant_a):
        with pytest.raises(ValueError, match="tenant scope"):
            pg_engine.get_evidence(tenant_b, "ab" * 32)
        with pytest.raises(ValueError, match="tenant scope"):
            pg_engine.export_tenant(tenant_b)
        with pytest.raises(ValueError, match="tenant scope"):
            with pg_engine.mental_model_guard(tenant_b):
                pytest.fail("cross-tenant mental_model_guard must not open")

    with pytest.raises(ValueError):
        pg_engine.merge("scratch", into="main", tenant_id=None)
    with pytest.raises(ValueError):
        pg_engine.discard("scratch", tenant_id=None)
    with pytest.raises(ValueError):
        pg_engine.discard("main", tenant_id=tenant_a)


@pytest.mark.live_pg
def test_tier2_f15_source_transaction_exception_rolls_back_atomically(
    pg_engine: PostgresEngine,
    e2e_tenant_id: str,
) -> None:
    """Tier 2 (F15): An exception mid-source_transaction rolls back all composed writes cleanly."""
    baseline_cid = _seed_live_evidence(pg_engine, e2e_tenant_id, "Baseline surviving evidence")

    with pytest.raises(RuntimeError, match="abort tx"):
        with pg_engine.source_transaction(e2e_tenant_id):
            _seed_live_evidence(
                pg_engine,
                e2e_tenant_id,
                "Should roll back completely",
                embedding=[0.1] * 1024,
            )
            pg_engine.forget(e2e_tenant_id, baseline_cid)
            raise RuntimeError("abort tx")

    assert pg_engine.get_evidence(e2e_tenant_id, baseline_cid) is not None
    assert pg_engine.evidence_is_erased(e2e_tenant_id, baseline_cid) is False
    all_ev = pg_engine.export_tenant(e2e_tenant_id)["evidence"]
    assert all(row["content"] != "Should roll back completely" for row in all_ev)


@pytest.mark.live_pg
def test_tier2_f15_mental_model_guard_rollback_leaves_pool_healthy(
    pg_engine: PostgresEngine,
    e2e_tenant_id: str,
) -> None:
    """Tier 2 (F15): Rollback inside mental_model_guard releases locks & connection pin so subsequent transactions succeed."""
    pg_engine.ensure_tenant_and_branch(e2e_tenant_id)

    with pytest.raises(ValueError, match="aborted guard"):
        with pg_engine.mental_model_guard(e2e_tenant_id):
            pg_engine.save_mental_model_record(
                e2e_tenant_id,
                "mm-rb-1",
                {
                    "tenant_id": e2e_tenant_id,
                    "branch": "main",
                    "model_id": "mm-rb-1",
                    "owner_id": "user-1",
                    "name": "Rollback test",
                    "question": "Will it roll back?",
                    "scope": {},
                    "created_at": "2026-07-16T12:00:00+00:00",
                    "updated_at": "2026-07-16T12:00:00+00:00",
                    "status": "pending",
                    "answer": None,
                    "corpus_fingerprint": None,
                    "source_evidence_cids": [],
                    "revisions": [],
                    "version": 1,
                },
            )
            raise ValueError("aborted guard")

    assert pg_engine._active_mental_model_connection(e2e_tenant_id) is None
    assert pg_engine.get_mental_model_record(e2e_tenant_id, "mm-rb-1") is None
    # Subsequent source write and guard must succeed cleanly.
    cid = _seed_live_evidence(pg_engine, e2e_tenant_id, "Post-rollback healthy write")
    assert pg_engine.get_evidence(e2e_tenant_id, cid) is not None


@pytest.mark.live_pg
def test_tier2_f15_postgres_engine_close_idempotent_and_context_manager(
    pg_dsn: str,
    e2e_tenant_id: str,
) -> None:
    """Tier 2 (F15): PostgresEngine.close() delegates to close_connections(), is idempotent, and works via context manager."""
    with create_pg_engine(pg_dsn) as eng:
        cid = _seed_live_evidence(eng, e2e_tenant_id, "Context manager PG lifecycle")
        assert eng.get_evidence(e2e_tenant_id, cid) is not None
        eng.close()
        eng.close()  # idempotent


# =============================================================================
# Feature F16 (R5.3): Shared Engine Factoring & Cross-Engine Parity
# =============================================================================


def test_tier1_f16_protocol_capabilities_reexports_and_lazy_import_guard(
    engine_bundle,
) -> None:
    """Tier 1 (F16): All engines satisfy MemoryEngine protocol, invoke shared methods, preserve backwards-compatible re-exports, and keep import mnemosyne lazy."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    assert isinstance(eng, MemoryEngine)
    for method_name in (
        "retrieve",
        "retrieve_with_route",
        "deep_search",
        "explain",
        "correct",
        "export_tenant_filtered",
        "to_json",
        "assemble_system_prompt",
        "close",
    ):
        assert callable(getattr(eng, method_name))

    # Lightweight parity smoke invocation of the shared _EngineCommonMixin methods.
    cid = eng.append_evidence(
        Evidence(
            tenant_id=tenant,
            user_id="user-1",
            actor="user",
            source_type="chat",
            content="Mnemosyne protocol smoke deployment uses blue-green.",
            access_policy={"tenant": tenant},
        )
    )
    routed = eng.retrieve_with_route("blue-green deployment", tenant_id=tenant, record_access=False)
    assert any(h.id == cid for h in routed.hits)
    deep = eng.deep_search("blue-green deployment", tenant_id=tenant)
    assert any(h.id == cid for h in deep.hits)
    explained = eng.explain("blue-green deployment", tenant_id=tenant)
    assert isinstance(explained, dict) and "hits" in explained and "explain" in explained
    corr_id = eng.correct(
        tenant,
        "user-1",
        "deployment",
        "strategy",
        "canary",
        "Switched deployment strategy to canary.",
    )
    assert isinstance(corr_id, str) and len(corr_id) > 0
    assert any(row["id"] == corr_id for row in eng.export_tenant(tenant)["assertions"])
    with pytest.raises(SystemPromptSinkError):
        eng.assemble_system_prompt(tenant_id=tenant, hits=routed.hits[:1])
    prompt_text = eng.assemble_system_prompt(tenant_id=tenant, hits=routed.hits[:1], sink="context")
    assert isinstance(prompt_text, str) and "blue-green" in prompt_text
    raw_json = eng.to_json()
    parsed_json = json.loads(raw_json)
    assert isinstance(parsed_json, dict) and "branches" in parsed_json

    # Backwards-compatible module-level re-exports across engine, sqlite_engine, and postgres_engine:
    for mod, names in (
        (
            engine_mod,
            (
                "LocalMemoryEngine",
                "MemoryEngine",
                "RoutePlan",
                "route",
                "WorkingMemoryItem",
                "Intention",
                "ProspectiveOperatingPoint",
                "TriggerEvaluationContext",
                "canonicalize_intention",
                "intention_audit_diff",
                "intention_fire_receipt_id",
                "select_working_items",
            ),
        ),
        (
            sqlite_engine_mod,
            (
                "SqliteEngine",
                "_evidence_from_row",
                "fts_safe_query",
                "sqlite_vec_available",
            ),
        ),
        (
            postgres_engine_mod,
            (
                "PostgresEngine",
                "PostgresUnavailableError",
                "WorkingMemoryItem",
                "_working_audit_diff",
                "_working_payload",
            ),
        ),
    ):
        for name in names:
            assert hasattr(mod, name), f"Missing backwards-compatible export {name!r} on {mod.__name__}"
            assert getattr(mod, name) is not None

    # Lazy import guard in pristine subprocess (run once per backend is fast and deterministic).
    if engine_bundle.backend == "local":
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, mnemosyne; "
                "assert 'mnemosyne.engine' not in sys.modules; "
                "assert mnemosyne.LocalMemoryEngine is not None",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr


def test_tier1_f16_custody_and_erasure_parity(engine_bundle) -> None:
    """Tier 1 (F16): append_evidence, get_evidence_for_read, backfill_evidence_privacy, forget, evidence_is_erased parity."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id

    cid_tomb = _seed_live_evidence(eng, tenant, "Tombstone erasure parity record")
    cid_legal = _seed_live_evidence(eng, tenant, "Legal erasure parity record")

    readable = eng.get_evidence_for_read(
        tenant,
        cid_legal,
        access_context={"tenant_id": tenant, "user_id": "user-1", "role": "reader", "max_sensitivity": 3},
    )
    assert readable is not None

    assert eng.backfill_evidence_privacy(tenant, cid_tomb, ["email"], pii_sensitivity=3) is True
    backfilled = eng.get_evidence(tenant, cid_tomb)
    assert backfilled is not None
    assert backfilled.sensitivity == 3
    assert backfilled.access_policy["data_class"] == "pii"
    blocked = eng.get_evidence_for_read(
        tenant,
        cid_tomb,
        access_context={"tenant_id": tenant, "user_id": "user-1", "role": "reader", "max_sensitivity": 2},
    )
    assert blocked is None

    res_tomb = eng.forget(tenant, cid_tomb, erasure_mode=ErasureMode.TOMBSTONE_RECOMPUTE)
    assert res_tomb["erased"] is True
    assert eng.evidence_is_erased(tenant, cid_tomb) is True
    assert eng.get_evidence(tenant, cid_tomb) is None

    res_legal = eng.forget(tenant, cid_legal, erasure_mode=ErasureMode.HARD_DELETE_LEGAL)
    assert res_legal["erased"] is True
    assert eng.evidence_is_erased(tenant, cid_legal) is False
    assert eng.get_evidence(tenant, cid_legal) is None

    # Replay blocking: re-appending erased content must remain hidden/blocked.
    replayed_cid = _seed_live_evidence(eng, tenant, "Tombstone erasure parity record")
    assert eng.get_evidence(tenant, replayed_cid) is None


def test_tier1_f16_structured_audit_log_write_and_erasure_parity(engine_bundle) -> None:
    """Tier 1 (F16): Structured audit_log records actor, source, trust_tier, capability_tags, and diff across writes and redacts on HARD_DELETE_LEGAL."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    secret_content = "AUDIT_LOG_SECRET_EVIDENCE_5150"

    cid = eng.append_evidence(
        Evidence(
            tenant_id=tenant,
            user_id="user-1",
            actor="tool",
            source_type="workflow-log",
            source_identity="git:audit-source-truth.md",
            content=secret_content,
            trust_tier=2,
            capability_tags=["tool-import", "signed"],
            access_policy={"tenant": tenant},
        )
    )
    corroborating_cid = eng.append_evidence(
        Evidence(
            tenant_id=tenant,
            user_id="user-1",
            actor="tool",
            source_type="workflow-log",
            source_identity="git:audit-corroborator.md",
            content="Corroborating audit contract evidence.",
            trust_tier=2,
            capability_tags=["tool-import", "signed"],
            access_policy={"tenant": tenant},
        )
    )
    assertion_id = eng.upsert_assertion(
        Assertion(
            tenant_id=tenant,
            user_id="user-1",
            subject="audit contract",
            predicate="records",
            object="source tier and diff",
            confidence=0.91,
            source_evidence_cids=[cid, corroborating_cid],
            status="active",
            trust_tier=2,
            access_policy={"tenant": tenant},
        )
    )
    preference_id = eng.add_preference(
        Preference(
            tenant_id=tenant,
            user_id="user-1",
            category="workflow",
            statement="Audit writes must retain source tier and diff metadata.",
            explicit=True,
            source_evidence_cids=[cid],
            access_policy={"tenant": tenant, "purpose": "audit-contract"},
        )
    )

    write_audit_log = eng.export_tenant(tenant)["audit_log"]
    evidence_audit = next(
        item for item in write_audit_log if item["op"] == "append_evidence" and item["target_id"] == cid
    )
    assert evidence_audit["actor"] == "tool"
    assert evidence_audit["source"] == "workflow-log"
    assert evidence_audit["trust_tier"] == 2
    assert sorted(evidence_audit["capability_tags"]) == ["signed", "tool-import"]
    assert evidence_audit["diff"]["source_identity"] == "git:audit-source-truth.md"

    assertion_audit = next(
        item for item in write_audit_log if item["op"] == "upsert_assertion" and item["target_id"] == assertion_id
    )
    assert assertion_audit["source"] == "assertion"
    assert assertion_audit["trust_tier"] == 2
    assert assertion_audit["diff"]["source_evidence_cids"] == [cid, corroborating_cid]

    preference_audit = next(
        item for item in write_audit_log if item["op"] == "add_preference" and item["target_id"] == preference_id
    )
    assert preference_audit["source"] == "preference"
    assert preference_audit["trust_tier"] == 0
    assert preference_audit["diff"]["source_evidence_cids"] == [cid]
    assert preference_audit["diff"]["access_policy"] == {"tenant": tenant, "purpose": "audit-contract"}

    erasure = eng.forget(
        tenant,
        cid,
        requested_by="auditor-1",
        erasure_mode=ErasureMode.HARD_DELETE_LEGAL,
    )
    assert erasure["erased"] is True

    audit_log = eng.export_tenant(tenant)["audit_log"]
    assert audit_log
    for item in audit_log:
        assert "actor" in item
        assert "source" in item
        assert "trust_tier" in item
        assert "capability_tags" in item
        assert isinstance(item["diff"], dict)

    assert secret_content not in str(audit_log)
    forget_audit = next(item for item in audit_log if item["op"] == "forget")
    assert forget_audit["target_id"] != cid
    assert forget_audit["actor"] == "auditor-1"
    assert forget_audit["source"] == "workflow-log"
    assert forget_audit["trust_tier"] == 2
    assert sorted(forget_audit["capability_tags"]) == ["signed", "tool-import"]


def test_tier1_f16_working_memory_lifecycle_parity(engine_bundle) -> None:
    """Tier 1 (F16): Working memory CRUD, touch, replace, expire, and transitive forget erasure match across engines."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    now = datetime(2026, 7, 16, 12, 0, tzinfo=UTC)

    cid1 = _seed_live_evidence(eng, tenant, "Working memory source one", session_id="sess-1")
    cid2 = _seed_live_evidence(eng, tenant, "Working memory source two", session_id="sess-1")

    item1 = _make_working_item(tenant, cid1, item_id="wm-1", now=now, ttl_hours=2.0)
    assert eng.put_working(item1) == "wm-1"
    fetched = eng.get_working(tenant, "sess-1", "wm-1", as_of=now + timedelta(minutes=5))
    assert fetched is not None and fetched.content == "Finish parity test suite."

    touched = eng.touch_working(
        tenant,
        "sess-1",
        "wm-1",
        accessed_at=now + timedelta(minutes=10),
        salience_delta=0.2,
        extend_ttl_seconds=600.0,
    )
    assert touched is not None
    assert touched.access_count == 1
    assert touched.salience == pytest.approx(0.8)

    replacement = _make_working_item(
        tenant,
        cid2,
        item_id="wm-2",
        now=now + timedelta(minutes=15),
        ttl_hours=1.0,
        content="Updated parity goal.",
    )
    assert eng.replace_working(replacement, supersedes_item_id="wm-1") == "wm-2"
    listed = eng.list_working(tenant, "sess-1", as_of=now + timedelta(minutes=20))
    assert [row.item_id for row in listed] == ["wm-2"]

    # Expire via TTL
    expired = eng.expire_working(tenant, expired_at=now + timedelta(hours=3), session_id="sess-1")
    assert any(row.item_id == "wm-2" for row in expired)
    assert eng.list_working(tenant, "sess-1", as_of=now + timedelta(hours=3)) == []

    # Transitive forget erasure on active item
    cid3 = _seed_live_evidence(eng, tenant, "Working memory source three", session_id="sess-1")
    item3 = _make_working_item(tenant, cid3, item_id="wm-3", now=now, ttl_hours=4.0)
    eng.put_working(item3)
    eng.forget(tenant, cid3)
    assert eng.get_working(tenant, "sess-1", "wm-3", as_of=now + timedelta(minutes=1)) is None


def test_tier1_f16_prospective_memory_lifecycle_parity(engine_bundle) -> None:
    """Tier 1 (F16): schedule_intention, update_intention, cancel_intention, evaluate_due_intentions parity."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    due = datetime(2026, 7, 16, 12, 0, tzinfo=UTC)
    cid = _seed_live_evidence(eng, tenant, "Prospective memory source")

    int_time = _make_intention(tenant, cid, intention_id="int-time", due_at=due)
    int_cancel = _make_intention(tenant, cid, intention_id="int-cancel", due_at=due + timedelta(hours=1))
    assert eng.schedule_intention(int_time) == "int-time"
    assert eng.schedule_intention(int_cancel) == "int-cancel"

    updated = eng.update_intention(
        tenant,
        "int-time",
        user_id="user-1",
        agent_id="codex",
        session_id="sess-1",
        action={"type": "remind", "message": "Updated reminder."},
    )
    assert updated.action["message"] == "Updated reminder."

    eng.cancel_intention(tenant, "int-cancel", cancelled_by="user-1", session_id="sess-1")
    fired = eng.evaluate_due_intentions(
        tenant,
        evaluated_at=due,
        trigger_context=TriggerEvaluationContext(
            infrastructure_available=True,
            tenant_id=tenant,
            events=[],
            conditions={},
        ),
        operating_point=_OPERATING_POINT,
    )
    assert [row.intention_id for row in fired] == ["int-time"]
    statuses = {row.intention_id: row.status for row in eng.list_intentions(tenant)}
    assert statuses["int-time"] == "fired"
    assert statuses["int-cancel"] == "cancelled"


def test_tier1_f16_observations_and_knowledge_pages_parity(engine_bundle) -> None:
    """Tier 1 (F16): Observations and Knowledge Pages CRUD, reconcile, render_markdown, refresh, and custody retraction match."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    cid = _seed_live_evidence(eng, tenant, "Mnemosyne enforces acyclic custody across engines.")

    obs = Observation(
        observation_id="obs-par-1",
        tenant_id=tenant,
        user_id="user-1",
        subject="Mnemosyne",
        topic="custody",
        content="Mnemosyne enforces acyclic custody across engines.",
        source_evidence_cids=[cid],
        proof_quotes=[{"cid": cid, "quote": "Mnemosyne enforces acyclic custody across engines."}],
    )
    assert observation_upsert(eng, obs) == "obs-par-1"

    kp = KnowledgePage(
        page_id="kp-par-1",
        tenant_id=tenant,
        user_id="user-1",
        path="architecture/acyclic-custody",
        title="Acyclic Custody",
        content_markdown="All engines validate Layer 0 custody.",
        source_observation_ids=["obs-par-1"],
        source_evidence_cids=[cid],
    )
    assert eng.knowledge_page_create(kp) == "kp-par-1"
    updated_kp = KnowledgePage(
        page_id="kp-par-1",
        tenant_id=tenant,
        user_id="user-1",
        path="architecture/acyclic-custody",
        title="Acyclic Custody Updated",
        content_markdown="Updated markdown body.",
        source_observation_ids=["obs-par-1"],
        source_evidence_cids=[cid],
        version=2,
    )
    saved_kp = eng.knowledge_page_update(updated_kp, expected_version=1)
    assert saved_kp.version == 2

    md = eng.knowledge_page_render_markdown(tenant, page_id="kp-par-1")
    assert "Acyclic Custody Updated" in md
    refreshed = eng.knowledge_page_refresh(tenant, page_id="kp-par-1")
    assert refreshed is not None and refreshed.page_id == "kp-par-1"

    # Forgetting source evidence causes validate_custody=True to retract/invalidate observation.
    eng.forget(tenant, cid)
    post_forget = eng.observation_get(tenant, "obs-par-1", validate_custody=True)
    assert post_forget is None or post_forget.status == "retracted"


def test_tier1_f16_passage_graph_index_retrieve_and_forget_parity(
    engine_bundle,
    tmp_path: Path,
) -> None:
    """Tier 1 (F16): PassageGraphIndex, MemoryTools.index_passages, passage_candidates, query_mode='passages', and forget/purge parity across engines."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    dims = 1024 if engine_bundle.backend == "postgres" else 384
    embedder = DeterministicEmbeddingProvider(dims=dims, model=f"deterministic-e2e-{dims}")

    passage_triples = {
        "Lothair II\nLothair II's mother was Ermengarde of Tours.": [
            ["Lothair II", "mother", "Ermengarde of Tours"],
        ],
        "Ermengarde of Tours\nErmengarde of Tours passed away on 20 March 851.": [
            ["Ermengarde of Tours", "passed away on", "20 March 851"],
        ],
        "Teutberga\nTeutberga was a queen of Lotharingia by marriage to Lothair II.": [
            ["Teutberga", "queen of", "Lotharingia"],
        ],
        "Victor Amadeus II\nThe mother of Victor Amadeus II died in Turin.": [
            ["Victor Amadeus II", "mother died in", "Turin"],
        ],
        "Turin\nTurin is a city in Piedmont where many people died of plague.": [
            ["Turin", "city in", "Piedmont"],
        ],
    }

    class _ScriptedPassageChat:
        model = "scripted-e2e"

        def json(self, prompt: str) -> dict[str, Any]:
            if prompt.startswith(OPENIE_PROMPT.split("{passage}")[0][:40]):
                passage = prompt.split("Passage:\n", 1)[1].strip()
                return {"named_entities": [], "triples": passage_triples.get(passage, [])}
            listed = [json.loads(line) for line in prompt.splitlines() if line.startswith("[")]
            return {"facts": listed}

    graph = PassageGraphIndex(
        store=PassageIndexStore(tmp_path / f"passage_{engine_bundle.backend}.sqlite"),
        extractor="scripted",
        chat=_ScriptedPassageChat(),  # type: ignore[arg-type]
        embedder=embedder,
        link_top_k=1,
        query_template="{query}",
    )
    eng.adapters = replace(eng.adapters, passage_graph=graph, reranker=LocalSimilarityReranker())
    try:
        cids: dict[str, str] = {}
        for text in passage_triples:
            cids[text.split("\n")[0]] = eng.append_evidence(
                Evidence(
                    tenant_id=tenant,
                    user_id="user-1",
                    actor="user",
                    source_type="document",
                    content=text,
                    embedding=embedder.embed(text),
                    access_policy={"tenant": tenant},
                )
            )
        secret_cid = eng.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="user-1",
                actor="user",
                source_type="document",
                content="Secret ledger\nErmengarde of Tours kept a secret ledger.",
                sensitivity=3,
                embedding=embedder.embed("Secret ledger\nErmengarde of Tours kept a secret ledger."),
                access_policy={"tenant": tenant},
            )
        )

        candidates = eng.passage_candidates({"tenant_id": tenant, "branch": "main", "role": "reader"})
        candidate_ids = {hit.id for hit in candidates}
        assert set(cids.values()).issubset(candidate_ids)
        assert secret_cid not in candidate_ids

        tools = MemoryTools(eng)
        report = tools.index_passages(tenant)
        assert report["configured"] is True
        assert report["passages"] == len(passage_triples)
        assert report["openie_failures"] == 0

        res = eng.retrieve(
            "When did Lothair II's mother pass away?",
            tenant_id=tenant,
            filt={"query_mode": "passages", "role": "reader"},
            record_access=False,
        )
        assert res.explain["passage_graph"]["route"] == "ppr"
        top_titles = [hit.text.split("\n")[0] for hit in res.hits[:2]]
        assert top_titles == ["Lothair II", "Ermengarde of Tours"]
        assert all("Secret ledger" not in hit.text for hit in res.hits)

        # Custody retraction via eng.forget removes the passage from candidates and passage retrieval.
        ermengarde_cid = cids["Ermengarde of Tours"]
        eng.forget(tenant, ermengarde_cid)
        after_forget_candidates = {
            hit.id for hit in eng.passage_candidates({"tenant_id": tenant, "branch": "main", "role": "reader"})
        }
        assert ermengarde_cid not in after_forget_candidates
        after_forget_res = eng.retrieve(
            "When did Lothair II's mother pass away?",
            tenant_id=tenant,
            filt={"query_mode": "passages", "role": "reader"},
            record_access=False,
        )
        assert all(hit.id != ermengarde_cid for hit in after_forget_res.hits)

        # MemoryTools.forget purges derived OpenIE and vector entries from PassageIndexStore.
        lothair_cid = cids["Lothair II"]
        outcome = tools.forget(tenant, lothair_cid)
        assert outcome.get("erased") or any(
            item.get("erased") for item in outcome.get("branches", {}).values()
        )
        assert graph.store.openie(tenant, graph.openie_model, [lothair_cid]) == {}
        assert (
            graph.store.vectors(tenant, "passage", f"{embedder.model}|{embedder.dims}", [lothair_cid])
            == {}
        )
    finally:
        graph.store.close()


def test_tier2_f16_working_memory_boundary_validation_parity(engine_bundle) -> None:
    """Tier 2 (F16): WorkingMemoryItem >24h TTL, naive datetime, NaN/Inf salience, non-JSON metadata, and expired status fail closed."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    cid = _seed_live_evidence(eng, tenant, "Working boundary source")
    now = datetime(2026, 7, 16, 12, 0, tzinfo=UTC)

    with pytest.raises(ValueError, match="24 hours"):
        _make_working_item(tenant, cid, now=now, ttl_hours=24.1)
    with pytest.raises(ValueError, match="timezone-aware"):
        WorkingMemoryItem(
            item_id="wm-naive",
            tenant_id=tenant,
            session_id="s",
            user_id="u",
            agent_id="codex",
            kind="active_goal",
            task_id="t",
            content="naive",
            created_at=datetime(2026, 7, 16, 12, 0),
            expires_at=datetime(2026, 7, 16, 13, 0),
            evidence_ids=[cid],
        )
    for bad_salience in (math.nan, math.inf, -0.1, 1.1):
        with pytest.raises(ValueError):
            _make_working_item(tenant, cid, now=now, salience=bad_salience)
    with pytest.raises(ValueError):
        _make_working_item(tenant, cid, now=now, metadata={"bad": object()})
    with pytest.raises(ValueError):
        eng.put_working(_make_working_item(tenant, cid, now=now, status="expired"))


def test_tier2_f16_prospective_boundary_validation_parity(engine_bundle) -> None:
    """Tier 2 (F16): Out-of-range operating point, dependency cycle, unauthorized cancel/update, and replay mismatch fail closed."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    due = datetime(2026, 7, 16, 12, 0, tzinfo=UTC)
    cid = _seed_live_evidence(eng, tenant, "Prospective boundary source")

    with pytest.raises(ValueError):
        ProspectiveOperatingPoint("op", threshold=1.2, measured_precision=0.9, measured_recall=0.9, measurement_cid="m")

    # Self-dependency and forward/missing dependency rejection prevents cycles at schedule time.
    with pytest.raises(ValueError):
        _make_intention(
            tenant,
            cid,
            intention_id="self-dep",
            due_at=due,
            trigger_type="dependency_completion",
            trigger_expression={"require": "all"},
            dependencies=["self-dep"],
        )
    missing_dep = _make_intention(
        tenant,
        cid,
        intention_id="cyc-1",
        due_at=due,
        trigger_type="dependency_completion",
        trigger_expression={"require": "all"},
        dependencies=["cyc-2"],
    )
    with pytest.raises(ValueError):
        eng.schedule_intention(missing_dep)

    guard_int = _make_intention(tenant, cid, intention_id="int-guard", due_at=due)
    eng.schedule_intention(guard_int)

    with pytest.raises(PermissionError):
        eng.update_intention(
            tenant,
            "int-guard",
            user_id="foreign-user",
            agent_id="codex",
            session_id="sess-1",
            action={"type": "noop"},
        )
    with pytest.raises(PermissionError):
        eng.cancel_intention(tenant, "int-guard", cancelled_by="foreign-user", session_id="sess-1")

    # Idempotency replay mismatch
    rev = intention_revision(guard_int)
    eng.update_intention(
        tenant,
        "int-guard",
        user_id="user-1",
        agent_id="codex",
        session_id="sess-1",
        action={"type": "remind", "message": "First"},
        expected_revision=rev,
        idempotency_key="idem-k1",
    )
    with pytest.raises(ValueError):
        eng.update_intention(
            tenant,
            "int-guard",
            user_id="user-1",
            agent_id="codex",
            session_id="sess-1",
            action={"type": "remind", "message": "Different"},
            expected_revision=rev,
            idempotency_key="idem-k1",
        )


def test_tier2_f16_observation_and_knowledge_page_custody_conflict_parity(engine_bundle) -> None:
    """Tier 2 (F16): Invalid proof quotes, acyclic custody violations, and version conflicts fail closed across all engines."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    cid = _seed_live_evidence(eng, tenant, "Verified source evidence sentence.")

    bad_quote_obs = Observation(
        observation_id="obs-bad-q",
        tenant_id=tenant,
        user_id="user-1",
        subject="S",
        topic="T",
        content="Fabricated quote",
        source_evidence_cids=[cid],
        proof_quotes=[{"cid": cid, "quote": "TEXT NOT IN EVIDENCE"}],
    )
    with pytest.raises((ProofQuoteValidationError, ValueError)):
        observation_upsert(eng, bad_quote_obs)
    assert eng.observation_get(tenant, "obs-bad-q", validate_custody=False) is None

    # KnowledgePage citing another kp-* or missing cid violates acyclic custody / custody not found.
    kp_cycle = KnowledgePage(
        page_id="kp-bad-cycle",
        tenant_id=tenant,
        user_id="user-1",
        path="bad/cycle",
        title="Bad Cycle",
        content_markdown="Invalid citation",
        source_evidence_cids=["kp-other-page"],
    )
    with pytest.raises((AcyclicCustodyViolation, CustodyNotFoundError, ValueError)):
        eng.knowledge_page_create(kp_cycle)

    # Version conflict on KnowledgePage update preserves existing version=1.
    kp_ok = KnowledgePage(
        page_id="kp-ver-1",
        tenant_id=tenant,
        user_id="user-1",
        path="good/versioned",
        title="Versioned Page",
        content_markdown="Original",
        source_evidence_cids=[cid],
    )
    eng.knowledge_page_create(kp_ok)
    with pytest.raises((KnowledgePageConflict, ValueError)):
        eng.knowledge_page_update(
            KnowledgePage(
                page_id="kp-ver-1",
                tenant_id=tenant,
                user_id="user-1",
                path="good/versioned",
                title="Conflict",
                content_markdown="Should fail",
                source_evidence_cids=[cid],
                version=2,
            ),
            expected_version=99,
        )
    assert eng.knowledge_page_get(tenant, page_id="kp-ver-1").version == 1

    # Version conflict on Observation update preserves existing version=1.
    obs_ok = Observation(
        observation_id="obs-ver-1",
        tenant_id=tenant,
        user_id="user-1",
        subject="S",
        topic="T",
        content="Verified source evidence sentence.",
        source_evidence_cids=[cid],
        proof_quotes=[{"cid": cid, "quote": "Verified source evidence sentence."}],
    )
    observation_upsert(eng, obs_ok)
    with pytest.raises((ObservationConflict, ValueError)):
        eng.save_observation_record(
            tenant,
            "obs-ver-1",
            {**obs_ok.to_dict(), "content": "Conflicting update", "version": 2},
            expected_version=99,
        )
    assert eng.observation_get(tenant, "obs-ver-1").version == 1


def test_tier2_f16_tainted_and_sensitive_fail_closed_parity(engine_bundle) -> None:
    """Tier 2 (F16): Untrusted external evidence cannot authorize working/prospective items; sensitive evidence excluded from filtered export."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    now = datetime(2026, 7, 16, 12, 0, tzinfo=UTC)

    untrusted_cid = _seed_live_evidence(
        eng,
        tenant,
        "Untrusted web snippet",
        actor="external",
        source_type="web",
        session_id="sess-1",
        trust_tier=int(TrustTier.UNTRUSTED_EXTERNAL),
    )
    with pytest.raises(PermissionError):
        eng.put_working(
            _make_working_item(
                tenant,
                untrusted_cid,
                item_id="wm-tainted",
                now=now,
                trust_tier=int(TrustTier.UNTRUSTED_EXTERNAL),
            )
        )
    with pytest.raises(PermissionError):
        eng.schedule_intention(
            _make_intention(
                tenant,
                untrusted_cid,
                intention_id="int-tainted",
                due_at=now,
            )
        )

    secret_cid = _seed_live_evidence(
        eng,
        tenant,
        "High sensitivity private secret",
        sensitivity=3,
    )
    filtered = eng.export_tenant_filtered(
        tenant,
        {"tenant_id": tenant, "user_id": "user-1", "max_sensitivity": 1},
    )
    assert all(row["cid"] != secret_cid for row in filtered["evidence"])


def test_tier2_f16_branch_merge_discard_boundary_parity(engine_bundle) -> None:
    """Tier 2 (F16): discard('main') raises ValueError; merge promotes branch evidence; discard removes scratch branch."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id

    with pytest.raises(ValueError):
        eng.discard("main", tenant_id=tenant)

    eng.branch("scratch-keep", frm="main", tenant_id=tenant)
    cid_keep = _seed_live_evidence(eng, tenant, "Branch memory to merge", branch="scratch-keep")
    eng.merge("scratch-keep", into="main", tenant_id=tenant)
    assert eng.get_evidence(tenant, cid_keep, branch="main") is not None

    eng.branch("scratch-drop", frm="main", tenant_id=tenant)
    cid_drop = _seed_live_evidence(eng, tenant, "Branch memory to discard", branch="scratch-drop")
    eng.discard("scratch-drop", tenant_id=tenant)
    assert "scratch-drop" not in eng.list_branches(tenant_id=tenant)
    assert eng.get_evidence(tenant, cid_drop, branch="main") is None


# =============================================================================
# Intra-Area Tier 3 Pairwise Tests (F15 + F16)
# =============================================================================


def test_tier3_r5_f15_f16_forget_hard_delete_cascades_across_all_planes(
    engine_bundle,
) -> None:
    """Tier 3 (F15 + F16): HARD_DELETE_LEGAL cascades erasure/retraction across evidence, working memory, intentions, observations, invalidates knowledge-page custody (status == 'stale' or None), and redacts audit_log."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    now = datetime(2026, 7, 16, 12, 0, tzinfo=UTC)
    secret = "CASCADE_SECRET_PAYLOAD_7744"

    cid = _seed_live_evidence(eng, tenant, secret, session_id="sess-1")
    eng.put_working(_make_working_item(tenant, cid, item_id="wm-cas", content=secret, now=now))
    eng.schedule_intention(_make_intention(tenant, cid, intention_id="int-cas", due_at=now + timedelta(hours=2)))
    observation_upsert(
        eng,
        Observation(
            observation_id="obs-cas",
            tenant_id=tenant,
            user_id="user-1",
            subject="Cascade",
            topic="erasure",
            content=secret,
            source_evidence_cids=[cid],
            proof_quotes=[{"cid": cid, "quote": secret}],
        ),
    )
    eng.knowledge_page_create(
        KnowledgePage(
            page_id="kp-cas",
            tenant_id=tenant,
            user_id="user-1",
            path="cascade/test",
            title="Cascade Test",
            content_markdown=secret,
            source_observation_ids=["obs-cas"],
            source_evidence_cids=[cid],
        )
    )

    erasure = eng.forget(tenant, cid, erasure_mode=ErasureMode.HARD_DELETE_LEGAL)
    assert erasure["erased"] is True
    assert eng.get_evidence(tenant, cid) is None
    assert eng.get_working(tenant, "sess-1", "wm-cas", as_of=now + timedelta(minutes=5)) is None
    assert eng.list_intentions(tenant) == []
    obs_after = eng.observation_get(tenant, "obs-cas", validate_custody=True)
    assert obs_after is None or obs_after.status == "retracted"
    kp_after = eng.knowledge_page_get(tenant, page_id="kp-cas", validate_custody=True)
    assert kp_after is None or kp_after.status == "stale"
    exported = eng.export_tenant(tenant)
    assert secret not in str(exported["audit_log"])


@pytest.mark.live_pg
def test_tier3_r5_f15_f16_live_pg_multitenant_concurrent_guard_merge_and_working(
    pg_dsn: str,
) -> None:
    """Tier 3 (F15 + F16): Tenant A runs merge + forget + observation_reconcile concurrently while Tenant B holds mental_model_guard + working/prospective writes."""
    tenant_a = unique_tenant_id("e2e_t3_a")
    tenant_b = unique_tenant_id("e2e_t3_b")
    eng_a = create_pg_engine(pg_dsn)
    eng_b = create_pg_engine(pg_dsn)
    try:
        eng_a.ensure_tenant_and_branch(tenant_a)
        eng_b.ensure_tenant_and_branch(tenant_b)

        cid_a1 = _seed_live_evidence(eng_a, tenant_a, "Tenant A initial deployment uses Docker.")
        cid_a2 = _seed_live_evidence(eng_a, tenant_a, "Tenant A migrated deployment to Podman.")
        eng_a.branch("feat-a", frm="main", tenant_id=tenant_a)
        cid_a_br = _seed_live_evidence(eng_a, tenant_a, "Tenant A branch note", branch="feat-a")
        observation_upsert(
            eng_a,
            Observation(
                observation_id="obs-t3-a",
                tenant_id=tenant_a,
                user_id="user-1",
                subject="TenantA",
                topic="deploy",
                content="Tenant A initial deployment uses Docker.",
                source_evidence_cids=[cid_a1],
                proof_quotes=[{"cid": cid_a1, "quote": "Tenant A initial deployment uses Docker."}],
            ),
        )

        cid_b = _seed_live_evidence(eng_b, tenant_b, "Tenant B private goal source", session_id="sess-1")
        now = datetime(2026, 7, 16, 12, 0, tzinfo=UTC)

        barrier = threading.Barrier(2)

        def workflow_a() -> None:
            barrier.wait(timeout=5.0)
            eng_a.merge("feat-a", into="main", tenant_id=tenant_a)
            eng_a.observation_reconcile(
                tenant_a,
                branch="main",
                observation=Observation(
                    observation_id="obs-t3-a2",
                    tenant_id=tenant_a,
                    user_id="user-1",
                    subject="TenantA",
                    topic="deploy",
                    content="Tenant A migrated deployment to Podman.",
                    source_evidence_cids=[cid_a2],
                    proof_quotes=[{"cid": cid_a2, "quote": "Tenant A migrated deployment to Podman."}],
                ),
            )
            eng_a.forget(tenant_a, cid_a1)

        def workflow_b() -> None:
            barrier.wait(timeout=5.0)
            with eng_b.mental_model_guard(tenant_b):
                assert eng_b.get_evidence(tenant_b, cid_b) is not None
            eng_b.put_working(_make_working_item(tenant_b, cid_b, item_id="wm-b", now=now))
            eng_b.schedule_intention(_make_intention(tenant_b, cid_b, intention_id="int-b", due_at=now + timedelta(hours=1)))

        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(workflow_a)
            fb = pool.submit(workflow_b)
            fa.result(timeout=20.0)
            fb.result(timeout=20.0)

        assert eng_a.get_evidence(tenant_a, cid_a_br, branch="main") is not None
        assert eng_a.evidence_is_erased(tenant_a, cid_a1, branch="main") is True
        assert eng_b.get_working(tenant_b, "sess-1", "wm-b", as_of=now + timedelta(minutes=5)) is not None
        assert [i.intention_id for i in eng_b.list_intentions(tenant_b)] == ["int-b"]
        # Strict cross-tenant isolation
        assert eng_a.get_evidence(tenant_a, cid_b) is None
        assert eng_b.get_evidence(tenant_b, cid_a_br) is None
    finally:
        close_engine_safely(eng_a)
        close_engine_safely(eng_b)

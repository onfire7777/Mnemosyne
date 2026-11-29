"""Opaque-box E2E tests for F6 (R2 Live host consolidation wiring) and intra-area Tier 3 pairs."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import importlib.util
import json
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any

import pytest

from mnemosyne.answering import AnswerReadContext
from mnemosyne.consolidation import (
    CONSOLIDATE_EVIDENCE_JOB,
    CONSOLIDATE_SLEEP_JOB,
    ConsolidationWorker,
    ContextualEntityResolver,
    build_sleep_payload,
    engine_unmerge_entity,
    get_engine_entity_resolver,
)
from mnemosyne.knowledge_maintenance import read_knowledge_context
from mnemosyne.knowledge_pages import KnowledgePage
from mnemosyne.models import Evidence
from mnemosyne.queue import InProcessQueue, QueueWorker, SqliteQueue
from tests.e2e_mnemosyne.harness import (
    DeterministicCandidateExtractor,
    DeterministicEmbeddingProvider,
    DeterministicEvidenceSummarizer,
    DeterministicGroundedStub,
    DeterministicLessonStub,
    DeterministicProcedureStub,
    DeterministicReranker,
    build_codex_hook_payload,
    build_host_config_dir,
    make_evidence,
    unique_tenant_id,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from mnemosyne.jobs import RuntimeJobHandlers

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CODEX_DIR = _REPO_ROOT / "integrations" / "codex"


def _load_isolated_module(module_name: str, file_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load module from {file_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@dataclass
class IsolatedCodexHost:
    """Isolated Codex host runtime + hook + worker wired under tmp_path."""

    tenant_id: str
    user_id: str
    root: Path
    state: Path
    runtime: Any
    hook: Any
    worker: Any

    def read_worker_status(self) -> dict[str, Any]:
        status_path = self.state / "worker-status.json"
        assert status_path.is_file(), f"Expected worker-status.json at {status_path}"
        return json.loads(status_path.read_text(encoding="utf-8"))

    def drive_turn(
        self,
        *,
        session_id: str,
        turn_id: str,
        prompt: str,
        assistant_text: str,
        tool_events: list[dict[str, Any]] | None = None,
        cwd: str | None = None,
    ) -> None:
        adapter = self.hook.adapter()
        if prompt:
            out = adapter.handle(
                build_codex_hook_payload(
                    "UserPromptSubmit",
                    session_id=session_id,
                    turn_id=turn_id,
                    prompt=prompt,
                    cwd=cwd or str(self.root),
                )
            )
            delivery = out.get("_mnemosyne_delivery") if isinstance(out, dict) else None
            if isinstance(delivery, dict):
                self.hook._log_delivery(delivery)
        for event in tool_events or []:
            adapter.handle(
                build_codex_hook_payload(
                    "PostToolUse",
                    session_id=session_id,
                    turn_id=turn_id,
                    tool_name=str(event.get("tool_name", "bash")),
                    tool_input=dict(event.get("tool_input") or {"command": "echo ok"}),
                    tool_response=dict(
                        event.get("tool_response") or {"exit_code": 0, "stdout": "ok"}
                    ),
                )
            )
        adapter.handle(
            build_codex_hook_payload(
                "Stop",
                session_id=session_id,
                turn_id=turn_id,
                last_assistant_message=assistant_text,
            )
        )


def _setup_isolated_codex_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    embedder: DeterministicEmbeddingProvider | None = None,
    reranker: DeterministicReranker | None = None,
    grounded_stub: DeterministicGroundedStub | None = None,
    tenant_id: str | None = None,
    user_id: str = "jake",
) -> IsolatedCodexHost:
    eff_tenant = tenant_id or unique_tenant_id("codex_r2")
    eff_embedder = embedder or DeterministicEmbeddingProvider()
    eff_reranker = reranker or DeterministicReranker()
    eff_stub = grounded_stub or DeterministicGroundedStub()

    host_cfg = build_host_config_dir(
        tmp_path,
        mode="local",
        agent_id="codex",
        dims=eff_embedder.dims,
        tenant_id=eff_tenant,
    )

    monkeypatch.setenv("MNEMOSYNE_HOST_ROOT", str(host_cfg["root"]))
    monkeypatch.setenv("MNEMOSYNE_HOST_STATE", str(host_cfg["state"]))
    monkeypatch.setenv("MNEMOSYNE_TENANT", eff_tenant)
    monkeypatch.setenv("MNEMOSYNE_USER", user_id)
    monkeypatch.setenv("MNEMOSYNE_AGENT_ID", "codex")
    monkeypatch.setenv("MNEMOSYNE_LOCAL_RECALL", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-e2e-isolated-dummy-key")
    monkeypatch.delenv("MNEMOSYNE_INTERNAL", raising=False)
    monkeypatch.setenv("MNEMOSYNE_FRAMEWORK_MODEL", "")
    monkeypatch.delenv("MNEMOSYNE_FRAMEWORK_MODEL", raising=False)

    runtime_mod = _load_isolated_module(
        "runtime", _CODEX_DIR / "runtime_template.py"
    )
    orig_open_facade = runtime_mod.open_facade

    @contextlib.contextmanager
    def _isolated_open_facade() -> Iterator[Any]:
        with orig_open_facade() as facade:
            facade.tools._grounded_provider_factory = lambda: eff_stub
            engine_cls = type(facade.engine)
            if hasattr(engine_cls, "vector_search"):
                facade.engine.vector_search = engine_cls.vector_search.__get__(
                    facade.engine, engine_cls
                )
            facade.engine.adapters = replace(
                facade.engine.adapters,
                embedding=eff_embedder,
                reranker=eff_reranker,
            )
            yield facade

    runtime_mod.open_facade = _isolated_open_facade
    monkeypatch.setitem(sys.modules, "runtime", runtime_mod)

    hook_mod = _load_isolated_module("hook", _CODEX_DIR / "hook.py")
    monkeypatch.setitem(sys.modules, "hook", hook_mod)

    auto_mod = _load_isolated_module(
        "automatic_learning", _CODEX_DIR / "automatic_learning.py"
    )
    monkeypatch.setitem(sys.modules, "automatic_learning", auto_mod)

    param_mod = _load_isolated_module("parametric", _CODEX_DIR / "parametric.py")
    monkeypatch.setitem(sys.modules, "parametric", param_mod)

    worker_mod = _load_isolated_module(
        f"_e2e_codex_worker_{eff_tenant}", _CODEX_DIR / "worker.py"
    )

    return IsolatedCodexHost(
        tenant_id=eff_tenant,
        user_id=user_id,
        root=host_cfg["root"],
        state=host_cfg["state"],
        runtime=runtime_mod,
        hook=hook_mod,
        worker=worker_mod,
    )


def _drain_worker_ticks(host: IsolatedCodexHost, *, max_ticks: int = 10) -> list[dict[str, Any]]:
    statuses: list[dict[str, Any]] = []
    for _ in range(max_ticks):
        host.worker.main()
        statuses.append(host.read_worker_status())
        with host.runtime.open_facade() as facade:
            pending = [
                job
                for job in facade.queue.list_jobs()
                if job.kind in {CONSOLIDATE_EVIDENCE_JOB, CONSOLIDATE_SLEEP_JOB}
                and job.status in {"queued", "leased", "retry"}
            ]
        if not pending:
            break
    return statuses


def _queue_for_engine(engine: Any, tenant_id: str) -> InProcessQueue | SqliteQueue:
    if hasattr(engine, "root_dir"):
        return SqliteQueue(engine.root_dir, tenant_id=tenant_id)
    return InProcessQueue()


def _make_runtime_handlers(
    engine: Any,
    queue: Any,
    *,
    candidate_extractor: Any | None = None,
) -> RuntimeJobHandlers:
    from mnemosyne.jobs import RuntimeJobHandlers

    return RuntimeJobHandlers(
        engine,
        queue,
        candidate_extractor=candidate_extractor,
        summarizer=DeterministicEvidenceSummarizer(),
        lesson_distiller=DeterministicLessonStub(),
        procedure_inducer=DeterministicProcedureStub(),
    )


def _make_consolidation_worker(
    engine: Any,
    *,
    candidate_extractor: Any | None = None,
    grounded_provider_factory: Any | None = None,
    min_steps: int = 0,
) -> ConsolidationWorker:
    return ConsolidationWorker(
        engine,
        gate_cases=[],
        candidate_extractor=candidate_extractor or DeterministicCandidateExtractor(),
        grounded_provider_factory=grounded_provider_factory,
        summarizer=DeterministicEvidenceSummarizer(),
        lesson_distiller=DeterministicLessonStub(),
        procedure_inducer=DeterministicProcedureStub(),
        consolidation_min_steps=min_steps,
    )


class _StructuredContextExtractor:
    """Test extractor preserving inline parentheticals and structured attributes for disambiguation."""

    strategy = "e2e_structured_context_extractor"

    def extract(
        self,
        tenant_id: str,
        payload: dict[str, Any],
        evidence: list[Evidence],
    ) -> dict[str, Any]:
        candidates: list[dict[str, Any]] = []
        for item in evidence:
            text = item.content.strip()
            if " uses " not in text:
                continue
            subj_part, obj_part = text.split(" uses ", 1)
            subj = subj_part.strip()
            obj = obj_part.strip().rstrip(".!")
            cand: dict[str, Any] = {
                "signature": f"{subj} uses {obj}".lower(),
                "query": subj,
                "candidate_subject": subj,
                "candidate_predicate": "uses",
                "candidate_object": obj,
                "trust_tier": item.trust_tier,
                "sensitivity": item.sensitivity,
                "access_policy": item.access_policy,
                "source_evidence_cids": [item.cid] if item.cid else [],
            }
            if isinstance(item.metadata, dict):
                for key in ("role", "department", "location", "city"):
                    if key in item.metadata:
                        cand[key] = item.metadata[key]
            candidates.append(cand)
        return {
            "candidates": candidates,
            "details": {"strategy": self.strategy, "tenant_id": tenant_id},
        }


# ---------------------------------------------------------------------------
# Tier 1 — Happy Path (6 Tests)
# ---------------------------------------------------------------------------


def test_tier1_live_host_turn_enqueues_and_populates_observations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder: DeterministicEmbeddingProvider,
    deterministic_reranker: DeterministicReranker,
    deterministic_grounded_stub: DeterministicGroundedStub,
) -> None:
    """Live Codex turns trigger consolidate_evidence and materialize grounded Observation records."""
    host = _setup_isolated_codex_host(
        tmp_path,
        monkeypatch,
        embedder=deterministic_embedder,
        reranker=deterministic_reranker,
        grounded_stub=deterministic_grounded_stub,
    )

    host.drive_turn(
        session_id="sess-t1-obs-1",
        turn_id="turn-1",
        prompt="Apollo uses PostgreSQL.",
        assistant_text="Understood, Apollo uses PostgreSQL.",
    )
    host.drive_turn(
        session_id="sess-t1-obs-1",
        turn_id="turn-2",
        prompt="Apollo runs on Kubernetes.",
        assistant_text="Noted that Apollo runs on Kubernetes.",
    )

    host.worker.main()
    status = host.read_worker_status()

    consolidate_processed = [
        item
        for item in status.get("processed", [])
        if item.get("kind") == CONSOLIDATE_EVIDENCE_JOB
    ]
    assert consolidate_processed, (
        "worker.main() must process at least one consolidate_evidence job for live host turns"
    )
    assert any(item.get("status") == "complete" for item in consolidate_processed)

    with host.runtime.open_facade() as facade:
        all_ev = facade.engine.export_tenant(host.tenant_id)["evidence"]
        user_cids = {
            row["cid"]
            for row in all_ev
            if row.get("actor") == "user"
            and row.get("source_type") == "learning_turn"
            and not row.get("erased")
        }
        assert len(user_cids) >= 2

        observations = facade.engine.observation_list(
            host.tenant_id, user_id=host.user_id, status="active"
        )
        assert observations, "Live consolidation must populate Observation records"
        assert any(
            obs.subject == "apollo"
            and ("postgresql" in obs.content.lower() or "kubernetes" in obs.content.lower())
            and obs.standing >= 0.51
            and bool(obs.proof_quotes)
            and set(obs.source_evidence_cids).issubset(user_cids)
            for obs in observations
        ), f"Expected grounded Apollo observation from user turns, got: {observations}"


def test_tier1_bounded_batching_and_watermark_checkpoint_idempotency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder: DeterministicEmbeddingProvider,
    deterministic_reranker: DeterministicReranker,
    deterministic_grounded_stub: DeterministicGroundedStub,
) -> None:
    """Worker batches >8 non-operational turns into bounded jobs and is idempotent on idle ticks."""
    host = _setup_isolated_codex_host(
        tmp_path,
        monkeypatch,
        embedder=deterministic_embedder,
        reranker=deterministic_reranker,
        grounded_stub=deterministic_grounded_stub,
    )

    total_turns = 18
    for idx in range(1, total_turns + 1):
        host.drive_turn(
            session_id=f"sess-batch-{idx % 3}",
            turn_id=f"turn-batch-{idx:02d}",
            prompt=f"Service{idx:02d} uses Postgres{idx:02d}.",
            assistant_text=f"Recorded Service{idx:02d}.",
        )

    host.worker.main()
    first_status = host.read_worker_status()
    assert any(
        item.get("kind") == CONSOLIDATE_EVIDENCE_JOB and item.get("status") == "complete"
        for item in first_status.get("processed", [])
    )

    with host.runtime.open_facade() as facade:
        jobs_tick1 = [
            j
            for j in facade.queue.list_jobs()
            if j.kind == CONSOLIDATE_EVIDENCE_JOB
        ]
        assert jobs_tick1, "Expected consolidate_evidence job(s) in queue"
        for job in jobs_tick1:
            cids = job.payload.get("source_evidence_cids") or []
            assert 1 <= len(cids) < total_turns, (
                f"Expected bounded batch size < {total_turns}, got {len(cids)}"
            )

    _drain_worker_ticks(host, max_ticks=12)

    with host.runtime.open_facade() as facade:
        jobs_before_idle = [
            (j.id, j.kind, j.status)
            for j in facade.queue.list_jobs()
            if j.kind == CONSOLIDATE_EVIDENCE_JOB
        ]
        obs_before_idle = [
            (o.observation_id, o.version, o.subject, o.content)
            for o in facade.engine.observation_list(
                host.tenant_id, user_id=host.user_id, status="all"
            )
        ]
        assert len(obs_before_idle) >= 1

    # Repeated idle ticks with no new turns must NOT re-enqueue or duplicate observations.
    host.worker.main()
    idle_status_1 = host.read_worker_status()
    host.worker.main()
    idle_status_2 = host.read_worker_status()

    for idle_status in (idle_status_1, idle_status_2):
        assert not any(
            item.get("kind") == CONSOLIDATE_EVIDENCE_JOB
            for item in idle_status.get("processed", [])
        ), "Idle worker tick must not re-run consolidate_evidence when watermark is caught up"

    with host.runtime.open_facade() as facade:
        jobs_after_idle = [
            (j.id, j.kind, j.status)
            for j in facade.queue.list_jobs()
            if j.kind == CONSOLIDATE_EVIDENCE_JOB
        ]
        obs_after_idle = [
            (o.observation_id, o.version, o.subject, o.content)
            for o in facade.engine.observation_list(
                host.tenant_id, user_id=host.user_id, status="all"
            )
        ]
        assert jobs_after_idle == jobs_before_idle
        assert obs_after_idle == obs_before_idle


def test_tier1_contextual_entity_resolver_merges_aliases_during_consolidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine: Any,
    e2e_tenant_id: str,
    deterministic_embedder: DeterministicEmbeddingProvider,
    deterministic_reranker: DeterministicReranker,
    deterministic_grounded_stub: DeterministicGroundedStub,
) -> None:
    """Live consolidation and queue workers merge nickname aliases (Bob/Robert) into canonical robert."""
    host = _setup_isolated_codex_host(
        tmp_path,
        monkeypatch,
        embedder=deterministic_embedder,
        reranker=deterministic_reranker,
        grounded_stub=deterministic_grounded_stub,
    )

    host.drive_turn(
        session_id="sess-alias-1",
        turn_id="turn-bob",
        prompt="Bob uses PostgreSQL.",
        assistant_text="Noted Bob uses PostgreSQL.",
    )
    host.drive_turn(
        session_id="sess-alias-2",
        turn_id="turn-robert",
        prompt="Robert uses PostgreSQL.",
        assistant_text="Noted Robert uses PostgreSQL.",
    )

    statuses = _drain_worker_ticks(host, max_ticks=6)
    assert any(
        item.get("kind") == CONSOLIDATE_EVIDENCE_JOB and item.get("status") == "complete"
        for st in statuses
        for item in st.get("processed", [])
    )

    with host.runtime.open_facade() as facade:
        observations = facade.engine.observation_list(
            host.tenant_id, user_id=host.user_id, status="active"
        )
        subjects = {obs.subject for obs in observations}
        assert "robert" in subjects, (
            f"Expected canonical merged subject 'robert' in observations, got {subjects}"
        )

    # Also verify ContextualEntityResolver merge_history ledger via QueueWorker on sqlite_engine.
    cid_bob = sqlite_engine.append_evidence(
        make_evidence(
            e2e_tenant_id,
            "Bob uses PostgreSQL.",
            session_id="sess-q-1",
            user_id="jake",
            trust_tier=1,
        )
    )
    cid_robert = sqlite_engine.append_evidence(
        make_evidence(
            e2e_tenant_id,
            "Robert uses PostgreSQL.",
            session_id="sess-q-2",
            user_id="jake",
            trust_tier=1,
        )
    )
    q = _queue_for_engine(sqlite_engine, e2e_tenant_id)
    handlers = _make_runtime_handlers(sqlite_engine, q)
    q.enqueue(
        CONSOLIDATE_EVIDENCE_JOB,
        {
            "tenant_id": e2e_tenant_id,
            "user_id": "jake",
            "branch": "main",
            "source_evidence_cids": [cid_bob, cid_robert],
        },
    )
    q_worker = QueueWorker(q, handlers.handlers())
    job = q_worker.run_once()
    assert job is not None and job.status == "complete"

    resolver = get_engine_entity_resolver(sqlite_engine, e2e_tenant_id)
    assert "robert" in resolver.merge_history
    merge_rec = resolver.merge_history["robert"]
    assert {"Bob", "Robert"} <= set(merge_rec["aliases"])
    assert {cid_bob, cid_robert} <= set(merge_rec["source_evidence_cids"])


def test_tier1_atms_contradiction_ledger_updated_on_conflicting_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder: DeterministicEmbeddingProvider,
    deterministic_reranker: DeterministicReranker,
    deterministic_grounded_stub: DeterministicGroundedStub,
) -> None:
    """Conflicting live turns supersede prior observations and record an open ATMS contradiction."""
    host = _setup_isolated_codex_host(
        tmp_path,
        monkeypatch,
        embedder=deterministic_embedder,
        reranker=deterministic_reranker,
        grounded_stub=deterministic_grounded_stub,
    )

    host.drive_turn(
        session_id="sess-contra-1",
        turn_id="turn-c1",
        prompt="Apollo uses PostgreSQL.",
        assistant_text="Apollo uses PostgreSQL.",
    )
    _drain_worker_ticks(host, max_ticks=6)

    with host.runtime.open_facade() as facade:
        initial_obs = facade.engine.observation_list(
            host.tenant_id, user_id=host.user_id, subject="apollo", status="active"
        )
        assert len(initial_obs) == 1
        assert "postgresql" in initial_obs[0].content.lower()

    host.drive_turn(
        session_id="sess-contra-2",
        turn_id="turn-c2",
        prompt="Apollo uses SQLite.",
        assistant_text="Apollo uses SQLite.",
    )
    statuses = _drain_worker_ticks(host, max_ticks=6)
    assert any(
        item.get("kind") == CONSOLIDATE_EVIDENCE_JOB and item.get("status") == "complete"
        for st in statuses
        for item in st.get("processed", [])
    )

    with host.runtime.open_facade() as facade:
        exported = facade.engine.export_tenant(host.tenant_id)
        contradictions = exported.get("contradictions", [])
        assert any(
            row.get("status") == "open" for row in contradictions
        ), f"Expected an open ATMS contradiction record, got {contradictions}"

        all_obs = facade.engine.observation_list(
            host.tenant_id, user_id=host.user_id, subject="apollo", status="all"
        )
        superseded = [o for o in all_obs if o.status == "superseded"]
        active = [o for o in all_obs if o.status == "active"]
        assert len(superseded) >= 1
        assert len(active) == 1
        assert "sqlite" in active[0].content.lower()
        assert active[0].contradiction_history, (
            "Superseding observation must retain contradiction_history from prior belief"
        )


def test_tier1_consolidation_triggers_mental_model_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local_engine: Any,
    e2e_tenant_id: str,
    deterministic_embedder: DeterministicEmbeddingProvider,
    deterministic_reranker: DeterministicReranker,
    deterministic_grounded_stub: DeterministicGroundedStub,
) -> None:
    """Live consolidation notifies mental models and refreshes scheduled models with new evidence."""
    host = _setup_isolated_codex_host(
        tmp_path,
        monkeypatch,
        embedder=deterministic_embedder,
        reranker=deterministic_reranker,
        grounded_stub=deterministic_grounded_stub,
    )

    with host.runtime.open_facade() as facade:
        created = facade.tools.mental_model_create(
            host.tenant_id,
            host.user_id,
            name="Apollo DB",
            question="What database does Apollo use?",
            role="operator",
            max_trust_tier=facade.engine.policy.max_trust_tier,
        )
        model_id = created["model_id"]
        facade.tools.mental_model_schedule(
            host.tenant_id,
            host.user_id,
            model_id,
            interval_seconds=60,
            enabled=True,
            role="operator",
            max_trust_tier=facade.engine.policy.max_trust_tier,
        )

    host.drive_turn(
        session_id="sess-mm-1",
        turn_id="turn-mm-1",
        prompt="Apollo uses PostgreSQL for ACID transactions.",
        assistant_text="Noted PostgreSQL for Apollo.",
    )
    statuses = _drain_worker_ticks(host, max_ticks=6)
    assert any(
        item.get("kind") == CONSOLIDATE_EVIDENCE_JOB and item.get("status") == "complete"
        for st in statuses
        for item in st.get("processed", [])
    )

    with host.runtime.open_facade() as facade:
        model = facade.tools.mental_model_get(
            host.tenant_id,
            host.user_id,
            model_id,
            role="operator",
            max_trust_tier=facade.engine.policy.max_trust_tier,
        )
        assert model["status"] == "ready"
        assert model["version"] >= 2
        assert "postgresql" in str(model.get("answer") or "").lower()
        assert model.get("source_evidence_cids"), "Refreshed mental model must cite source CIDs"

    # Also verify ConsolidationWorker emits PassResult("mental_model_refresh", "complete", ...)
    from mnemosyne.mental_models import MentalModelService

    svc = MentalModelService(local_engine, provider_factory=lambda: deterministic_grounded_stub)
    ctx = AnswerReadContext(
        tenant_id=e2e_tenant_id,
        user_id="jake",
        role="operator",
        max_trust_tier=local_engine.policy.max_trust_tier,
    )
    local_mm = svc.create(ctx, name="Storage Engine", question="What database does Orion use?")
    cid = local_engine.append_evidence(
        make_evidence(e2e_tenant_id, "Orion uses PostgreSQL.", user_id="jake", trust_tier=1)
    )
    worker = _make_consolidation_worker(
        local_engine, grounded_provider_factory=lambda: deterministic_grounded_stub
    )
    run_res = worker.run_queue_payload(
        {
            "tenant_id": e2e_tenant_id,
            "user_id": "jake",
            "branch": "main",
            "source_evidence_cids": [cid],
            "refresh_mental_models": True,
        }
    )
    mm_passes = [p for p in run_res.pass_results if p.get("name") == "mental_model_refresh"]
    assert mm_passes and mm_passes[0]["status"] == "complete"
    details = mm_passes[0]["details"]
    assert details["refreshed_count"] >= 1
    assert local_mm["model_id"] in details["affected_model_ids"]


def test_tier1_periodic_consolidate_sleep_runs_bounded_cadence_tiers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local_engine: Any,
    sqlite_engine: Any,
    e2e_tenant_id: str,
    deterministic_embedder: DeterministicEmbeddingProvider,
    deterministic_reranker: DeterministicReranker,
    deterministic_grounded_stub: DeterministicGroundedStub,
) -> None:
    """Periodic consolidate_sleep runs bounded fast/medium tiers with sleep_receipt and audit log."""
    # 1. Verify bounded consolidate_sleep across both local_engine and sqlite_engine.
    for tier, eng in (("fast", local_engine), ("medium", sqlite_engine)):
        tid = f"{e2e_tenant_id}_{tier}"
        cids = [
            eng.append_evidence(
                make_evidence(
                    tid,
                    f"Component{idx} uses Service{idx}.",
                    user_id="jake",
                    session_id=f"sess-sleep-{idx}",
                    trust_tier=1,
                )
            )
            for idx in range(1, 4)
        ]
        now = datetime.now(UTC)
        payload = build_sleep_payload(
            tenant_id=tid,
            source_evidence_cids=cids,
            requested_tier=tier,
            enqueued_at=now - timedelta(seconds=1),
            not_after=now + timedelta(minutes=10),
            item_limit=2,
            pass_limit=3,
            runtime_limit_seconds=30.0,
            now=now,
        )
        q = _queue_for_engine(eng, tid)
        handlers = _make_runtime_handlers(eng, q)
        q.enqueue(CONSOLIDATE_SLEEP_JOB, payload)
        q_worker = QueueWorker(q, handlers.handlers())
        job = q_worker.run_once()
        assert job is not None and job.status == "complete"

        direct_res = handlers.consolidator.run_sleep_payload(payload)
        receipt = direct_res.sleep_receipt
        assert receipt is not None
        assert receipt["requested_tier"] == tier
        assert receipt["item_limit"] == 2
        assert receipt["pass_limit"] == 3
        assert receipt["idempotency_fingerprint"] == payload["idempotency_fingerprint"]

        audit_log = eng.export_tenant(tid).get("audit_log", [])
        assert any(
            (entry.get("op") or entry.get("operation")) == "sleep_consolidation"
            for entry in audit_log
        ), f"Expected sleep_consolidation audit entry on {tier} tier"

    # 2. Verify live Codex worker drains periodic/queued consolidate_sleep cleanly without stalling.
    host = _setup_isolated_codex_host(
        tmp_path,
        monkeypatch,
        embedder=deterministic_embedder,
        reranker=deterministic_reranker,
        grounded_stub=deterministic_grounded_stub,
    )
    for idx in range(1, 5):
        host.drive_turn(
            session_id=f"sess-live-sleep-{idx}",
            turn_id=f"turn-live-sleep-{idx}",
            prompt=f"Module{idx} uses Postgres{idx}.",
            assistant_text=f"Recorded Module{idx}.",
        )

    statuses = _drain_worker_ticks(host, max_ticks=8)
    assert any(
        item.get("kind") == CONSOLIDATE_EVIDENCE_JOB and item.get("status") == "complete"
        for st in statuses
        for item in st.get("processed", [])
    )

    with host.runtime.open_facade() as facade:
        user_cids = [
            row["cid"]
            for row in facade.engine.export_tenant(host.tenant_id)["evidence"]
            if row.get("actor") == "user" and not row.get("erased")
        ]
        assert user_cids
        now = datetime.now(UTC)
        sleep_payload = build_sleep_payload(
            tenant_id=host.tenant_id,
            source_evidence_cids=user_cids,
            requested_tier="fast",
            enqueued_at=now - timedelta(seconds=1),
            not_after=now + timedelta(minutes=10),
            item_limit=2,
            pass_limit=3,
            runtime_limit_seconds=30.0,
        )
        facade.queue.enqueue(CONSOLIDATE_SLEEP_JOB, sleep_payload)

    host.worker.main()
    sleep_status = host.read_worker_status()
    assert any(
        item.get("kind") == CONSOLIDATE_SLEEP_JOB and item.get("status") == "complete"
        for item in sleep_status.get("processed", [])
    )


# ---------------------------------------------------------------------------
# Tier 2 — Boundary & Failure Cases (6 Tests)
# ---------------------------------------------------------------------------


def test_tier2_operational_tool_turns_excluded_from_consolidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder: DeterministicEmbeddingProvider,
    deterministic_reranker: DeterministicReranker,
    deterministic_grounded_stub: DeterministicGroundedStub,
) -> None:
    """Operational learning_tool_result turns must NOT be consolidated into Observation records."""
    host = _setup_isolated_codex_host(
        tmp_path,
        monkeypatch,
        embedder=deterministic_embedder,
        reranker=deterministic_reranker,
        grounded_stub=deterministic_grounded_stub,
    )

    host.drive_turn(
        session_id="sess-op-1",
        turn_id="turn-op-1",
        prompt="run tests",
        assistant_text="5 passed in 0.2s",
        tool_events=[
            {
                "tool_name": "bash",
                "tool_input": {"command": "pytest -q"},
                "tool_response": {"exit_code": 0, "stdout": "5 passed in 0.2s"},
            }
        ],
    )
    with host.runtime.open_facade() as facade:
        facade.tools.observe_turn(
            host.tenant_id,
            host.user_id,
            "sess-op-2",
            "",
            "pytest finished cleanly",
            tool_events=[
                {
                    "tool": "bash",
                    "command": "pytest -q tests/unit",
                    "exit_code": 0,
                    "output": "12 passed in 0.4s",
                }
            ],
        )

    _drain_worker_ticks(host, max_ticks=4)

    with host.runtime.open_facade() as facade:
        exported = facade.engine.export_tenant(host.tenant_id)
        op_cids = {
            row["cid"]
            for row in exported.get("evidence", [])
            if row.get("source_type") == "learning_tool_result"
            or (row.get("metadata") or {}).get("memory_role") == "operational"
        }
        assert op_cids, "Expected operational tool evidence to be recorded by observe_turn"

        for job in facade.queue.list_jobs():
            if job.kind == CONSOLIDATE_EVIDENCE_JOB:
                job_cids = set(job.payload.get("source_evidence_cids") or [])
                assert not (job_cids & op_cids), (
                    f"Operational tool CIDs {job_cids & op_cids} must not be batched into consolidate_evidence"
                )

        observations = facade.engine.observation_list(
            host.tenant_id, user_id=host.user_id, status="all"
        )
        assert not any(
            "pytest" in obs.content.lower() or "passed" in obs.content.lower()
            for obs in observations
        ), f"Operational tool output leaked into observations: {observations}"


def test_tier2_erased_evidence_fails_closed_on_consolidation_and_sleep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine: Any,
    e2e_tenant_id: str,
    deterministic_embedder: DeterministicEmbeddingProvider,
    deterministic_reranker: DeterministicReranker,
    deterministic_grounded_stub: DeterministicGroundedStub,
) -> None:
    """Erased live host turns produce no Observations and fail closed on consolidate_sleep."""
    host = _setup_isolated_codex_host(
        tmp_path,
        monkeypatch,
        embedder=deterministic_embedder,
        reranker=deterministic_reranker,
        grounded_stub=deterministic_grounded_stub,
    )

    host.drive_turn(
        session_id="sess-erase-1",
        turn_id="turn-erase-1",
        prompt="Atlas uses Redis for caching.",
        assistant_text="Noted Atlas uses Redis.",
    )

    with host.runtime.open_facade() as facade:
        ev_rows = facade.engine.export_tenant(host.tenant_id)["evidence"]
        target = next(
            row
            for row in ev_rows
            if row.get("actor") == "user" and "Atlas uses Redis" in row.get("content", "")
        )
        erased_cid = target["cid"]
        facade.engine.forget(host.tenant_id, erased_cid, requested_by="user")

    _drain_worker_ticks(host, max_ticks=4)

    with host.runtime.open_facade() as facade:
        observations = facade.engine.observation_list(
            host.tenant_id, user_id=host.user_id, status="all"
        )
        assert not any(
            "atlas" in obs.subject.lower() or "redis" in obs.content.lower()
            for obs in observations
        ), f"Erased evidence must not materialize observations: {observations}"

    # Verify consolidate_sleep fails closed when referencing an erased CID.
    cid = sqlite_engine.append_evidence(
        make_evidence(e2e_tenant_id, "Atlas uses Redis.", user_id="jake", trust_tier=1)
    )
    now = datetime.now(UTC)
    sleep_payload = build_sleep_payload(
        tenant_id=e2e_tenant_id,
        source_evidence_cids=[cid],
        requested_tier="fast",
        enqueued_at=now - timedelta(seconds=1),
        not_after=now + timedelta(minutes=10),
        item_limit=2,
        pass_limit=3,
        runtime_limit_seconds=30.0,
        now=now,
    )
    sqlite_engine.forget(e2e_tenant_id, cid, requested_by="user")
    q = _queue_for_engine(sqlite_engine, e2e_tenant_id)
    handlers = _make_runtime_handlers(sqlite_engine, q)
    q.enqueue(CONSOLIDATE_SLEEP_JOB, sleep_payload, max_attempts=1)
    q_worker = QueueWorker(q, handlers.handlers())
    job = q_worker.run_once()
    assert job is not None
    assert job.status in {"retry", "dead"}
    assert "erased source cannot be distilled" in str(job.last_error or "")
    assert sqlite_engine.observation_list(e2e_tenant_id, status="all") == []


def test_tier2_untrusted_or_data_only_turns_blocked_from_observation_synthesis(
    local_engine: Any,
    sqlite_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """Untrusted/data-only evidence is blocked by ConsolidationWorker and synthesizes zero observations."""
    for backend_idx, eng in enumerate((local_engine, sqlite_engine)):
        tid = f"{e2e_tenant_id}_untrusted_{backend_idx}"
        cid = eng.append_evidence(
            Evidence(
                tenant_id=tid,
                user_id="jake",
                actor="user",
                source_type="web_scrape",
                content="UntrustedSource uses MongoDB.",
                trust_tier=4,
                capability_tags=["data-only", "no-write-authority"],
                access_policy={"tenant": tid, "allow_principals": ["jake"]},
            )
        )
        worker = _make_consolidation_worker(eng)
        res = worker.run_queue_payload(
            {
                "tenant_id": tid,
                "user_id": "jake",
                "branch": "main",
                "source_evidence_cids": [cid],
            }
        )
        assert "source_marked_data_only" in res.skipped
        assert eng.observation_list(tid, status="all") == []
        assert eng.export_tenant(tid)["assertions"] == []

        q = _queue_for_engine(eng, tid)
        handlers = _make_runtime_handlers(eng, q)
        q.enqueue(
            CONSOLIDATE_EVIDENCE_JOB,
            {"tenant_id": tid, "user_id": "jake", "branch": "main", "source_evidence_cids": [cid]},
        )
        job = QueueWorker(q, handlers.handlers()).run_once()
        assert job is not None and job.status == "complete"
        assert eng.observation_list(tid, status="all") == []
        assert eng.export_tenant(tid)["assertions"] == []


def test_tier2_contextual_entity_resolver_disambiguates_conflicting_contexts(
    local_engine: Any,
    sqlite_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """Conflicting inline/structured disambiguators keep mentions separate without merging."""
    for idx, eng in enumerate((local_engine, sqlite_engine)):
        tid = f"{e2e_tenant_id}_disambig_{idx}"
        cid_eng = eng.append_evidence(
            make_evidence(
                tid,
                "Alex (Engineering, NYC) uses Go.",
                user_id="jake",
                session_id="sess-dis-1",
                trust_tier=1,
                metadata={"role": "engineering", "location": "nyc"},
            )
        )
        cid_fin = eng.append_evidence(
            make_evidence(
                tid,
                "Alex (Finance, London) uses Excel.",
                user_id="jake",
                session_id="sess-dis-2",
                trust_tier=1,
                metadata={"role": "finance", "location": "london"},
            )
        )

        # Direct ContextualEntityResolver check
        resolver = ContextualEntityResolver(tenant_id=tid, engine=eng)
        resolved = resolver.resolve(
            tid,
            [
                {
                    "candidate_subject": "Alex (Engineering, NYC)",
                    "candidate_predicate": "uses",
                    "candidate_object": "Go",
                    "source_evidence_cids": [cid_eng],
                },
                {
                    "candidate_subject": "Alex (Finance, London)",
                    "candidate_predicate": "uses",
                    "candidate_object": "Excel",
                    "source_evidence_cids": [cid_fin],
                },
            ],
        )
        assert len(resolved["entities"]) == 2
        assert {e["key"] for e in resolved["entities"]} == {
            "alex:engineering-nyc",
            "alex:finance-london",
        }
        assert resolved["candidates"][0]["entity_key"] != resolved["candidates"][1]["entity_key"]
        assert set(resolved["details"]["disambiguated_keys"]) == {
            "alex:engineering-nyc",
            "alex:finance-london",
        }
        for rec in resolved["merge_history"]:
            assert len(rec.get("components", [])) <= 1
            assert len(rec.get("aliases", [])) <= 1
            assert not ({cid_eng, cid_fin} <= set(rec.get("source_evidence_cids", [])))

        # QueueWorker + ConsolidationWorker end-to-end check
        extractor = _StructuredContextExtractor()
        q = _queue_for_engine(eng, tid)
        handlers = _make_runtime_handlers(eng, q, candidate_extractor=extractor)
        q.enqueue(
            CONSOLIDATE_EVIDENCE_JOB,
            {
                "tenant_id": tid,
                "user_id": "jake",
                "branch": "main",
                "source_evidence_cids": [cid_eng, cid_fin],
            },
        )
        job = QueueWorker(q, handlers.handlers()).run_once()
        assert job is not None and job.status == "complete"

        obs_subjects = {o.subject for o in eng.observation_list(tid, user_id="jake", status="active")}
        assert {"alex:engineering-nyc", "alex:finance-london"} <= obs_subjects
        engine_resolver = get_engine_entity_resolver(eng, tid)
        for rec in engine_resolver.merge_history:
            assert len(rec.get("components", [])) <= 1
            assert len(rec.get("aliases", [])) <= 1
            assert not ({cid_eng, cid_fin} <= set(rec.get("source_evidence_cids", [])))


def test_tier2_stale_and_clock_rollback_sleep_jobs_rejected_fail_closed(
    local_engine: Any,
    sqlite_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """Stale deadlines, tampered fingerprints, and clock rollback fail closed with zero mutations."""
    for idx, eng in enumerate((local_engine, sqlite_engine)):
        tid = f"{e2e_tenant_id}_sleep_fail_{idx}"
        cid = eng.append_evidence(
            make_evidence(tid, "Mercury uses Kafka.", user_id="jake", trust_tier=1)
        )
        base_now = datetime.now(UTC)

        stale_payload = build_sleep_payload(
            tenant_id=tid,
            source_evidence_cids=[cid],
            requested_tier="fast",
            enqueued_at=base_now - timedelta(minutes=10),
            not_after=base_now - timedelta(seconds=1),
            item_limit=2,
            pass_limit=2,
            runtime_limit_seconds=30.0,
            now=base_now,
        )

        tampered_payload = build_sleep_payload(
            tenant_id=tid,
            source_evidence_cids=[cid],
            requested_tier="fast",
            enqueued_at=base_now - timedelta(seconds=5),
            not_after=base_now + timedelta(minutes=10),
            item_limit=2,
            pass_limit=2,
            runtime_limit_seconds=30.0,
            now=base_now,
        )
        tampered_payload["idempotency_fingerprint"] = "0" * 64

        rollback_payload = build_sleep_payload(
            tenant_id=tid,
            source_evidence_cids=[cid],
            requested_tier="fast",
            enqueued_at=base_now + timedelta(minutes=5),
            not_after=base_now + timedelta(minutes=15),
            item_limit=2,
            pass_limit=2,
            runtime_limit_seconds=30.0,
            now=base_now,
        )

        q = _queue_for_engine(eng, tid)
        handlers = _make_runtime_handlers(eng, q)
        q_worker = QueueWorker(q, handlers.handlers())

        cases = [
            (stale_payload, "sleep job stale"),
            (tampered_payload, "fingerprint mismatch"),
            (rollback_payload, "clock rollback"),
        ]
        for payload, expected_err in cases:
            queued = q.enqueue(CONSOLIDATE_SLEEP_JOB, payload, max_attempts=1)
            finished = q_worker.run_once()
            assert finished is not None and finished.id == queued.id
            assert finished.status in {"retry", "dead"}
            assert expected_err in str(finished.last_error or "").lower()

        assert eng.observation_list(tid, status="all") == []
        assert eng.export_tenant(tid)["assertions"] == []


def test_tier2_sleep_item_and_pass_limits_and_unmerge_recovery(
    sqlite_engine: Any,
    e2e_tenant_id: str,
) -> None:
    """Sleep jobs enforce item_limit/pass_limit and entity unmerge prevents re-merging."""
    # Part (a): item_limit=2 and pass_limit=1 bounds on 5 eligible CIDs
    tid_sleep = f"{e2e_tenant_id}_sleep_bounds"
    cids = [
        sqlite_engine.append_evidence(
            make_evidence(
                tid_sleep,
                f"WorkerNode{i} uses Redis{i}.",
                user_id="jake",
                session_id=f"sess-bound-{i}",
                trust_tier=1,
            )
        )
        for i in range(1, 6)
    ]
    now = datetime.now(UTC)
    sleep_payload = build_sleep_payload(
        tenant_id=tid_sleep,
        source_evidence_cids=cids,
        requested_tier="medium",
        enqueued_at=now - timedelta(seconds=1),
        not_after=now + timedelta(minutes=10),
        item_limit=2,
        pass_limit=1,
        runtime_limit_seconds=30.0,
        now=now,
    )
    consolidator = _make_consolidation_worker(sqlite_engine)
    sleep_res = consolidator.run_sleep_payload(sleep_payload)
    assert sleep_res.sleep_receipt is not None
    assert len(sleep_res.sleep_receipt["input_cids"]) <= 2
    assert len(sleep_res.passes_run) <= 1

    # Part (b): engine_unmerge_entity reverses prior merge and blocks re-merging
    tid_unmerge = f"{e2e_tenant_id}_unmerge"
    cid_bob = sqlite_engine.append_evidence(
        make_evidence(tid_unmerge, "Bob uses PostgreSQL.", user_id="jake", session_id="s-u1", trust_tier=1)
    )
    cid_robert = sqlite_engine.append_evidence(
        make_evidence(tid_unmerge, "Robert uses PostgreSQL.", user_id="jake", session_id="s-u2", trust_tier=1)
    )
    merge_worker = _make_consolidation_worker(sqlite_engine)
    merge_worker.run_queue_payload(
        {
            "tenant_id": tid_unmerge,
            "user_id": "jake",
            "branch": "main",
            "source_evidence_cids": [cid_bob, cid_robert],
        }
    )
    resolver = get_engine_entity_resolver(sqlite_engine, tid_unmerge)
    assert "robert" in resolver.merge_history

    unmerge_res = engine_unmerge_entity(
        sqlite_engine,
        tid_unmerge,
        "robert",
        split_canonical_key="bob",
    )
    assert unmerge_res["unmerged"] is True

    re_resolved = resolver.resolve(
        tid_unmerge,
        [
            {
                "candidate_subject": "Bob",
                "candidate_predicate": "uses",
                "candidate_object": "PostgreSQL",
                "source_evidence_cids": [cid_bob],
            },
            {
                "candidate_subject": "Robert",
                "candidate_predicate": "uses",
                "candidate_object": "PostgreSQL",
                "source_evidence_cids": [cid_robert],
            },
        ],
    )
    resolved_keys = {c["entity_key"] for c in re_resolved["candidates"]}
    assert len(resolved_keys) == 2
    assert "bob" in resolved_keys
    assert any(k == "robert" or k.startswith("robert:") for k in resolved_keys)


# ---------------------------------------------------------------------------
# Intra-Area Tier 3 — Pairwise Combinations (2 Tests)
# ---------------------------------------------------------------------------


def test_tier3_f3_plus_f6_conversational_request_and_operational_filtered_across_live_consolidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder: DeterministicEmbeddingProvider,
    deterministic_reranker: DeterministicReranker,
    deterministic_grounded_stub: DeterministicGroundedStub,
) -> None:
    """F3 + F6: Bare questions and operational tool outputs are filtered while consolidated facts surface."""
    host = _setup_isolated_codex_host(
        tmp_path,
        monkeypatch,
        embedder=deterministic_embedder,
        reranker=deterministic_reranker,
        grounded_stub=deterministic_grounded_stub,
    )
    session_id = "sess-f3-f6"

    # Turn 1: bare conversational request
    host.drive_turn(
        session_id=session_id,
        turn_id="turn-q",
        prompt="What database does Apollo use?",
        assistant_text="Checking the architecture notes.",
    )
    # Turn 2: operational tool turn
    host.drive_turn(
        session_id=session_id,
        turn_id="turn-tool",
        prompt="Run pytest now.",
        assistant_text="All 5 tests passed.",
        tool_events=[
            {
                "tool_name": "bash",
                "tool_input": {"command": "pytest -q"},
                "tool_response": {"exit_code": 0, "stdout": "5 passed in 0.2s"},
            }
        ],
    )
    # Turn 3: declarative fact turn
    host.drive_turn(
        session_id=session_id,
        turn_id="turn-fact",
        prompt="Apollo uses PostgreSQL for persistence.",
        assistant_text="Recorded that Apollo uses PostgreSQL for persistence.",
    )

    statuses = _drain_worker_ticks(host, max_ticks=6)
    assert any(
        item.get("kind") == CONSOLIDATE_EVIDENCE_JOB and item.get("status") == "complete"
        for st in statuses
        for item in st.get("processed", [])
    )

    with host.runtime.open_facade() as facade:
        ev_rows = facade.engine.export_tenant(host.tenant_id)["evidence"]
        q_ev = next(
            row
            for row in ev_rows
            if row.get("actor") == "user" and row.get("content") == "What database does Apollo use?"
        )
        assert (q_ev.get("metadata") or {}).get("memory_role") == "conversational_request"

        observations = facade.engine.observation_list(
            host.tenant_id, user_id=host.user_id, status="active"
        )
        assert any(
            obs.subject == "apollo" and "postgresql" in obs.content.lower()
            for obs in observations
        ), f"Expected consolidated Apollo PostgreSQL observation, got {observations}"
        assert not any(
            "5 passed" in obs.content.lower() or "pytest" in obs.content.lower()
            for obs in observations
        )

        prepared = facade.tools.prepare_context(
            host.tenant_id,
            host.user_id,
            session_id,
            "Apollo database",
        )
        hit_texts = [str(h.get("text") or "") for h in prepared.get("hits", [])]
        assert "What database does Apollo use?" not in hit_texts
        assert "What database does Apollo use?" not in str(prepared.get("_context_text") or "")

        combined_surface = (
            str(prepared.get("_context_text") or "")
            + " "
            + " ".join(str(o.get("content") or "") for o in prepared.get("observations", []))
            + " "
            + " ".join(hit_texts)
        ).lower()
        assert "postgresql" in combined_surface


def test_tier3_f2_plus_f6_live_consolidation_with_knowledge_page_idf_gating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder: DeterministicEmbeddingProvider,
    deterministic_reranker: DeterministicReranker,
    deterministic_grounded_stub: DeterministicGroundedStub,
) -> None:
    """F2 + F6: Live consolidation populates observations/models while IDF KP gating blocks path-page noise."""
    host = _setup_isolated_codex_host(
        tmp_path,
        monkeypatch,
        embedder=deterministic_embedder,
        reranker=deterministic_reranker,
        grounded_stub=deterministic_grounded_stub,
    )

    with host.runtime.open_facade() as facade:
        path_text = "src/mnemosyne/foo.py contains minor string helpers."
        kp_text = "Postgres uses advisory locks for tenant serialization."
        cid_path_src = facade.engine.append_evidence(
            make_evidence(
                host.tenant_id,
                path_text,
                user_id=host.user_id,
                trust_tier=1,
            )
        )
        cid_kp_src = facade.engine.append_evidence(
            make_evidence(
                host.tenant_id,
                kp_text,
                user_id=host.user_id,
                trust_tier=1,
            )
        )
        policy_acl = {"tenant": host.tenant_id, "allow_principals": [host.user_id]}
        facade.engine.knowledge_page_create(
            KnowledgePage(
                tenant_id=host.tenant_id,
                user_id=host.user_id,
                path="topics/raw-foo-path",
                title="src/mnemosyne/foo.py",
                content_markdown="# src/mnemosyne/foo.py\n\nMinor string helpers.",
                page_id="kp-auto-raw-foo-path",
                source_evidence_cids=[cid_path_src],
                tags=["automatic-knowledge"],
                access_policy=policy_acl,
                maintenance={
                    "claims": [
                        {
                            "assertion_id": "assert-raw-foo-path-1",
                            "section": "Observed facts",
                            "subject": "src/mnemosyne/foo.py",
                            "predicate": "contains",
                            "object": "minor string helpers",
                            "text": path_text,
                            "spans": [
                                {
                                    "cid": cid_path_src,
                                    "start": 0,
                                    "end": len(path_text),
                                    "quote": path_text,
                                }
                            ],
                            "source_evidence_cids": [cid_path_src],
                        }
                    ]
                },
            )
        )
        facade.engine.knowledge_page_create(
            KnowledgePage(
                tenant_id=host.tenant_id,
                user_id=host.user_id,
                path="topics/postgres-advisory-locks",
                title="Postgres Advisory Locks",
                content_markdown=(
                    "# Postgres Advisory Locks\n\n"
                    "Postgres uses advisory locks for tenant serialization."
                ),
                page_id="kp-auto-postgres-advisory-locks",
                source_evidence_cids=[cid_kp_src],
                tags=["automatic-knowledge"],
                access_policy=policy_acl,
                maintenance={
                    "claims": [
                        {
                            "assertion_id": "assert-postgres-advisory-locks-1",
                            "section": "Established facts",
                            "subject": "Postgres",
                            "predicate": "uses",
                            "object": "advisory locks for tenant serialization",
                            "text": kp_text,
                            "spans": [
                                {
                                    "cid": cid_kp_src,
                                    "start": 0,
                                    "end": len(kp_text),
                                    "quote": kp_text,
                                }
                            ],
                            "source_evidence_cids": [cid_kp_src],
                        }
                    ]
                },
            )
        )
        mm = facade.tools.mental_model_create(
            host.tenant_id,
            host.user_id,
            name="Postgres Locking",
            question="How does Postgres handle advisory locks?",
            role="operator",
            max_trust_tier=facade.engine.policy.max_trust_tier,
        )
        facade.tools.mental_model_schedule(
            host.tenant_id,
            host.user_id,
            mm["model_id"],
            interval_seconds=60,
            enabled=True,
            role="operator",
            max_trust_tier=facade.engine.policy.max_trust_tier,
        )
        mm_id = mm["model_id"]

    host.drive_turn(
        session_id="sess-f2-f6",
        turn_id="turn-f2-f6",
        prompt="Postgres is using advisory locks for tenant serialization.",
        assistant_text="Noted Postgres advisory lock serialization.",
    )
    statuses = _drain_worker_ticks(host, max_ticks=6)
    assert any(
        item.get("kind") == CONSOLIDATE_EVIDENCE_JOB and item.get("status") == "complete"
        for st in statuses
        for item in st.get("processed", [])
    )

    with host.runtime.open_facade() as facade:
        observations = facade.engine.observation_list(
            host.tenant_id, user_id=host.user_id, status="active"
        )
        assert any(
            obs.subject == "postgres" and "advisory locks" in obs.content.lower()
            for obs in observations
        ), f"Expected Postgres advisory lock observation, got {observations}"

        read_ctx = AnswerReadContext(
            tenant_id=host.tenant_id,
            user_id=host.user_id,
            role="reader",
            max_trust_tier=facade.engine.policy.max_trust_tier,
        )
        kp_hits = read_knowledge_context(
            facade.engine,
            read_ctx,
            "How does mnemosyne handle postgres advisory locks?",
        )
        titles = [hit["title"] for hit in kp_hits]
        assert "Postgres Advisory Locks" in titles
        assert "src/mnemosyne/foo.py" not in titles

        refreshed_mm = facade.tools.mental_model_get(
            host.tenant_id,
            host.user_id,
            mm_id,
            role="operator",
            max_trust_tier=facade.engine.policy.max_trust_tier,
        )
        assert refreshed_mm["status"] == "ready"
        assert "advisory locks" in str(refreshed_mm.get("answer") or "").lower()

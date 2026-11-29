"""Opaque-box Tier 3 cross-track pairwise E2E tests across F1–F16.

Exercises genuine cross-track pairwise feature interactions without duplicating
the 19 intra-area Tier 3 tests in ``test_r*.py``:
1. F1 + F9: Git diff/log exclusion & TTL vs write-time ISO temporal anchors.
2. F2 + F8: Knowledge Page IDF/semantic gating vs premise/grounding abstention.
3. F3 + F14: Conversational request & copular tautology filtering vs outcome learning telemetry.
4. F4 + F8: Local neural reranker provenance & dense rescue vs negative-margin abstention.
5. F5 + F7: Compact compiled context handles & 64-char CID receipts vs LongMemEval dense compiler.
6. F6 + F15: Live consolidation vs PG advisory-lock ordering, observation_reconcile & mental_model_guard.
7. F9 + F16: Write-time ISO temporal anchor searchability across local/sqlite/postgres parity.
8. F11 + F5: Local Unix-socket embedding.sock retrieval vs compact Codex compiled context delivery.
9. F12 + F6: Multi-host HOST_AGENTS over recall.sock + live consolidation observation merges.
10. F13 + F4: Vector-space migration (reembed_store) + local neural reranker & dense rescue.
11. F7 + F14: Compiled multi-session retrieval + outcome learning applied -> verified telemetry.
12. F1 + F16: Volatile git diff exclusion/TTL & custody/erasure parity across engine_bundle.
13. F6 + F9: Live host consolidation over turns with relative temporal expressions preserving ISO anchors.
14. F11 + F16: Local Unix-socket embedding (384-d local/sqlite, 1024-d postgres) engine_factory parity.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
import importlib.util
import json
from pathlib import Path
import re
import socket
import sys
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
import uuid

import pytest

from eval.learning.probes import run_specialized_probe
from mnemosyne.answering import AnswerReadContext
from mnemosyne.calibration import CalibrationSet, IsotonicCalibrator
from mnemosyne.compiler_context import compile_retrieved_context
from mnemosyne.consolidation import (
    CONSOLIDATE_EVIDENCE_JOB,
    CONSOLIDATE_SLEEP_JOB,
    build_sleep_payload,
)
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.episodic_facts import extract_open_domain_facts
from mnemosyne.experience.runtime import LearningRuntime
from mnemosyne.hosts.codex import CodexAdapter
from mnemosyne.hosts.codex_learning import advance, learning_progress
from mnemosyne.hosts.query_embedding import (
    ScopedQueryEmbeddingProvider,
    UnixSocketEmbeddingProvider,
)
from mnemosyne.jobs import RuntimeJobHandlers
from mnemosyne.knowledge_maintenance import (
    KnowledgeMaintenanceWorker,
    read_knowledge_context,
)
from mnemosyne.knowledge_pages import KnowledgePage
from mnemosyne.models import Assertion, Hit, utc_now
from mnemosyne.observations import Observation
from mnemosyne.policy import OperatingPolicy
from mnemosyne.premise_verifier import PremiseConsistencyVerifier
from mnemosyne.privacy import ErasureMode
from mnemosyne.project_observations import project_observed_memory
from mnemosyne.quantized_vectors import discover_local_reranker
from mnemosyne.queue import InProcessQueue, QueueWorker, SqliteQueue
from mnemosyne.retrieval import (
    QUERY_SUPPORT_THRESHOLD,
    RetrievalAdapters,
    query_support,
)
from mnemosyne.security import SessionIdentity
from mnemosyne.sqlite_engine import SqliteEngine
from tests.e2e_mnemosyne.harness import (
    DeterministicCandidateExtractor,
    DeterministicEmbeddingProvider,
    DeterministicEvidenceSummarizer,
    DeterministicGroundedStub,
    DeterministicLessonStub,
    DeterministicProcedureStub,
    DeterministicReranker,
    LoopbackRerankerServer,
    build_codex_hook_payload,
    build_git_diff_payload,
    build_git_log_payload,
    build_git_show_payload,
    build_longmemeval_dataset,
    close_engine_safely,
    create_pg_engine,
    make_evidence,
    observation_upsert,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[2]
_EMBEDDING_SERVICE_PATH = _REPO_ROOT / "integrations" / "codex" / "embedding_service.py"
_RECALL_SERVER_PATH = _REPO_ROOT / "integrations" / "codex" / "recall_server.py"
_LME_RUNNER_PATH = _REPO_ROOT / "eval" / "longmemeval_s" / "run_bench_LongMemEval.py"

_HEX64_RE = re.compile(r"\b[0-9a-f]{64}\b", re.IGNORECASE)
_SHORT_HANDLE_RE = re.compile(r"\[(?:[A-Z]+\d+|#\d+|ref:[^\]]+)\]")


def _load_module(path: Path, alias: str) -> Any:
    spec = importlib.util.spec_from_file_location(alias, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _has_short_citation_handles(
    rendered_text: str,
    items: Sequence[Mapping[str, Any]] = (),
) -> bool:
    if _SHORT_HANDLE_RE.search(rendered_text):
        return True
    for item in items:
        for key in ("citation_handle", "handle", "short_id", "ref"):
            val = item.get(key)
            if isinstance(val, str) and val and val in rendered_text:
                return True
    return False


def _scoped_evidence(
    tenant_id: str,
    content: str,
    *,
    access_policy: dict[str, Any] | None = None,
    **kwargs: Any,
) -> Any:
    ev = make_evidence(tenant_id, content, **kwargs)
    if access_policy is not None:
        ev.access_policy = dict(access_policy)
    return ev


def _unix_rpc(
    sock_path: Path,
    payload: dict[str, Any],
    *,
    timeout: float = 3.0,
) -> dict[str, Any]:
    raw = (json.dumps(payload) + "\n").encode("utf-8")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(sock_path))
        client.sendall(raw)
        line = client.makefile("rb").readline()
    assert line, "Expected non-empty JSON reply from Unix socket server"
    return json.loads(line)


class _InProcessCodexToolsHost:
    """In-process CodexAdapter wired to MemoryTools(engine) and LearningRuntime."""

    def __init__(
        self,
        engine: Any,
        tmp_path: Path,
        tenant_id: str,
        user_id: str = "user-1",
    ) -> None:
        from mnemosyne.mcp_tools import MemoryTools

        self.engine = engine
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.runtime = LearningRuntime(engine)
        self.tools = MemoryTools(engine)
        self.adapter = CodexAdapter(
            state_dir=tmp_path / f"codex_state_{tenant_id}_{user_id}",
            tenant_id=tenant_id,
            user_id=user_id,
            open_facade=lambda: nullcontext(SimpleNamespace(engine=self.engine)),
            locked=nullcontext,
            invoke=self._invoke,
            transcript_root=tmp_path / "transcripts",
            report_command=["python", "report.py"],
        )

    def _invoke(
        self,
        facade: Any,
        name: str,
        arguments: Mapping[str, Any],
        session_id: str,
    ) -> Any:
        identity = SessionIdentity(
            tenant_id=self.tenant_id,
            user_id=self.user_id,
            role="operator",
            source_trust_tier=1,
            agent_id="codex",
            session_id=session_id,
        )
        args = dict(arguments)
        args.pop("session_id", None)
        if name == "prepare_context":
            return self.tools.prepare_context(
                self.tenant_id,
                self.user_id,
                session_id,
                session_identity=identity,
                **args,
            )
        if name == "observe_turn":
            return self.tools.observe_turn(
                self.tenant_id,
                self.user_id,
                session_id,
                session_identity=identity,
                **args,
            )
        if name == "record_signal":
            return self.tools.record_signal(
                self.tenant_id,
                self.user_id,
                session_id,
                session_identity=identity,
                **args,
            )
        if name == "end_session":
            return self.tools.end_session(
                self.tenant_id,
                self.user_id,
                session_id,
                session_identity=identity,
            )
        raise ValueError(f"Unexpected CodexAdapter tool invocation: {name}")


# =============================================================================
# 1. F1 + F9: Git diff/log exclusion & TTL vs write-time ISO temporal anchors
# =============================================================================


def test_tier3_f1_f9_git_diff_exclusion_vs_write_time_temporal_anchors(
    sqlite_engine: SqliteEngine,
    e2e_tenant_id: str,
    deterministic_grounded_stub: DeterministicGroundedStub,
) -> None:
    """Tier 3 (F1 + F9): Transient git diff/log noise stays excluded while write-time ISO anchors resolve in FTS5."""
    diff_payload = build_git_diff_payload(
        file_path="src/mnemosyne/retrieval.py", added_lines=18, deleted_lines=6
    )
    log_payload = build_git_log_payload()

    diff_cid = sqlite_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            diff_payload["content"],
            actor="tool",
            source_type="learning_tool_result",
            trust_tier=1,
            created_at=datetime(2026, 4, 11, 10, 0, tzinfo=UTC),
        )
    )
    log_cid = sqlite_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            log_payload["content"],
            actor="tool",
            source_type="learning_tool_result",
            trust_tier=1,
            created_at=datetime(2026, 4, 11, 10, 5, tzinfo=UTC),
        )
    )

    proj_diff = project_observed_memory(
        sqlite_engine,
        e2e_tenant_id,
        diff_cid,
        workspace=diff_payload["workspace"],
        event={"tool_name": "bash", "argv": diff_payload["argv"]},
        proposer=deterministic_grounded_stub,
        reviewer=deterministic_grounded_stub,
    )
    proj_log = project_observed_memory(
        sqlite_engine,
        e2e_tenant_id,
        log_cid,
        workspace=log_payload["workspace"],
        event={"tool_name": "bash", "argv": log_payload["argv"]},
        proposer=deterministic_grounded_stub,
        reviewer=deterministic_grounded_stub,
    )
    assert proj_diff.get("created_count", 0) == 0
    assert proj_log.get("created_count", 0) == 0

    # Durable decision written with relative temporal phrase ("four weeks ago" on 2026-04-11 -> 2026-03-14)
    decision_text = "Atlas migrated session storage to PostgreSQL four weeks ago."
    decision_ev = _scoped_evidence(
        e2e_tenant_id,
        decision_text,
        created_at=datetime(2026, 4, 11, 15, 0, tzinfo=UTC),
    )
    decision_cid = sqlite_engine.append_evidence(decision_ev)

    # Search by resolved write-time ISO anchor locates the durable decision cleanly
    iso_hits = sqlite_engine.lexical_search(
        "2026-03-14", 5, {"tenant_id": e2e_tenant_id, "branch": "main"}
    )
    assert iso_hits
    assert iso_hits[0].id == decision_cid
    assert iso_hits[0].text == decision_text

    res = sqlite_engine.retrieve(
        "PostgreSQL migration on 2026-03-14",
        tenant_id=e2e_tenant_id,
        record_access=False,
    )
    assert res.hits
    assert res.hits[0].id == decision_cid

    # Knowledge maintenance creates zero kp-auto-* pages from volatile diff/log paths
    writer_ctx = AnswerReadContext(
        tenant_id=e2e_tenant_id,
        branch="main",
        user_id="user-1",
        role="agent",
        source_trust_tier=1,
    )
    KnowledgeMaintenanceWorker(sqlite_engine, writer_ctx).run_once()
    pages = sqlite_engine.knowledge_page_list(e2e_tenant_id, "main", status="active")
    assert not any("src/mnemosyne/retrieval.py" in p.title for p in pages)


# =============================================================================
# 2. F2 + F8: Knowledge Page IDF/semantic gating vs abstention grounding
# =============================================================================


def test_tier3_f2_f8_knowledge_page_idf_gating_and_abstention_grounding(
    sqlite_engine: SqliteEngine,
    e2e_tenant_id: str,
) -> None:
    """Tier 3 (F2 + F8): IDF KP gating blocks path-page flood while F8 abstains on lexical-overlap traps."""
    policy_acl = {"tenant": e2e_tenant_id, "allow_principals": ["user-1"]}
    cid_path = sqlite_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            "src/mnemosyne/bicycle_helpers.py contains helper utilities.",
            trust_tier=1,
        )
    )
    cid_bike = sqlite_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            "I walked past a bike shop on my way to buy coffee.",
            trust_tier=0,
        )
    )
    sqlite_engine.knowledge_page_create(
        KnowledgePage(
            page_id="kp-auto-raw-bicycle-helpers",
            tenant_id=e2e_tenant_id,
            user_id="user-1",
            path="topics/raw-bicycle-helpers",
            title="src/mnemosyne/bicycle_helpers.py",
            content_markdown="# src/mnemosyne/bicycle_helpers.py\n\nHelper utilities.",
            source_evidence_cids=[cid_path],
            tags=["automatic-knowledge"],
            access_policy=policy_acl,
            maintenance={
                "claims": [
                    {
                        "assertion_id": "assert-raw-bike-1",
                        "section": "Observed facts",
                        "subject": "src/mnemosyne/bicycle_helpers.py",
                        "predicate": "contains",
                        "object": "helper utilities",
                        "text": "src/mnemosyne/bicycle_helpers.py contains helper utilities.",
                        "source_evidence_cids": [cid_path],
                    }
                ]
            },
        )
    )

    read_ctx = AnswerReadContext(
        tenant_id=e2e_tenant_id,
        branch="main",
        user_id="user-1",
        role="reader",
        max_trust_tier=sqlite_engine.policy.max_trust_tier,
    )
    # Query containing "mnemosyne" must NOT match raw path page src/mnemosyne/bicycle_helpers.py
    kp_hits = read_knowledge_context(
        sqlite_engine,
        read_ctx,
        "What is my favorite bicycle brand in mnemosyne?",
    )
    assert kp_hits == []

    # Unanswerable query with lexical entity overlap ("bike shop") fails F8 grounding / verifier
    trap_hit = Hit(
        id=cid_bike,
        kind="evidence",
        tenant_id=e2e_tenant_id,
        branch="main",
        text="I walked past a bike shop on my way to buy coffee.",
        score=0.8,
        channel="lexical",
        trust_tier=0,
    )
    supp = query_support("What is my favorite bicycle brand?", [trap_hit])
    assert (
        supp["anchor_grounding"]["satisfied"] is False
        or supp["score"] < QUERY_SUPPORT_THRESHOLD
    )

    pv = PremiseConsistencyVerifier().verify(
        "How many nights did I reserve the cabin in Missoula?",
        evidence_rows=[
            {
                "cid": cid_bike,
                "actor": "user",
                "content": "User: I booked a cabin in Asheville for two nights.",
            }
        ],
    )
    assert pv.is_consistent is False
    assert pv.abstention_recommended is True


# =============================================================================
# 3. F3 + F14: Conversational requests & tautologies vs learning telemetry
# =============================================================================


def test_tier3_f3_f14_conversational_requests_and_tautologies_with_learning_telemetry(
    tmp_path: Path,
    e2e_tenant_id: str,
) -> None:
    """Tier 3 (F3 + F14): Requests/tautologies stay out of recall and applied credit, while real memory use advances applied -> verified."""
    adapters = RetrievalAdapters(
        embedding=DeterministicEmbeddingProvider(),
        reranker=DeterministicReranker(),
    )
    policy = OperatingPolicy()
    policy.learning_modes["exploration"] = "off"
    engine = LocalMemoryEngine(
        store_path=tmp_path / "f3_f14.json",
        policy=policy,
        adapters=adapters,
    )
    try:
        host = _InProcessCodexToolsHost(engine, tmp_path, e2e_tenant_id, "user-1")

        # Turn 1: bare conversational request + copular tautology
        host.adapter.handle(
            build_codex_hook_payload(
                "UserPromptSubmit",
                session_id="sess-req",
                turn_id="t1",
                prompt="What database does Atlas use?",
            )
        )
        host.adapter.handle(
            build_codex_hook_payload(
                "Stop",
                session_id="sess-req",
                turn_id="t1",
                last_assistant_message="Mnemosyne is a memory.",
            )
        )

        # Copular tautology extracts zero open-domain facts
        taut_facts = extract_open_domain_facts("Mnemosyne is a memory.")
        assert taut_facts.assertions == []
        assert taut_facts.relations == []

        ev_rows = engine.main_evidence(e2e_tenant_id)
        req_ev = next(
            ev
            for ev in ev_rows
            if ev.actor == "user" and ev.content == "What database does Atlas use?"
        )
        assert req_ev.metadata.get("memory_role") == "conversational_request"

        # No applied or verified memory episodes accrued yet
        p_before = learning_progress(host.runtime.writer.read(e2e_tenant_id))
        assert p_before["applied_memory_episodes"] == 0
        assert p_before["verified_memory_episodes"] == 0

        # Seed durable fact with user ACL and verify it enters MemoryUse -> applied -> verified
        durable_cid = engine.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "Atlas uses PostgreSQL 16 for persistence.",
                user_id="user-1",
                trust_tier=1,
                access_policy={"tenant": e2e_tenant_id, "allow_principals": ["user-1"]},
            )
        )
        prep = host.adapter.handle(
            build_codex_hook_payload(
                "UserPromptSubmit",
                session_id="sess-use",
                turn_id="t2",
                prompt="Atlas persistence database engine",
            )
        )
        ctx_text = prep["hookSpecificOutput"]["additionalContext"]
        assert "Atlas uses PostgreSQL 16 for persistence." in ctx_text
        assert "What database does Atlas use?" not in ctx_text

        receipt_id = prep["_mnemosyne_delivery"]["receipt_id"]
        obs = host.tools.observe_turn(
            e2e_tenant_id,
            "user-1",
            "sess-use",
            "Atlas persistence database engine",
            "Atlas uses PostgreSQL 16.",
            receipt_ids=[receipt_id],
            tool_events=[
                {
                    "name": "schema_check",
                    "source": "tool",
                    "receipt_id": receipt_id,
                    "claims": [{"evidence_cids": [durable_cid]}],
                }
            ],
        )
        host.tools.record_signal(
            e2e_tenant_id,
            "user-1",
            "sess-use",
            kind="verifier",
            value=1.0,
            episode_id=obs["episode_id"],
            receipt_id=receipt_id,
            target_ids=[durable_cid],
            final=True,
        )
        host.tools.end_session(e2e_tenant_id, "user-1", "sess-use")

        facade = SimpleNamespace(
            runtime_state=SimpleNamespace(load_gate_cases=lambda: []),
            tools=host.tools,
        )
        adv = advance(facade, e2e_tenant_id, tmp_path / "ckpt-f3-f14.json")
        assert adv["progress"]["applied_memory_episodes"] >= 1
        assert adv["progress"]["verified_memory_episodes"] >= 1
    finally:
        close_engine_safely(engine)


# =============================================================================
# 4. F4 + F8: Local neural reranker provenance vs negative-margin abstention
# =============================================================================


def test_tier3_f4_f8_neural_reranker_provenance_rescue_vs_negative_margin_abstention(
    engine_factory: Callable[..., Any],
    deterministic_embedder: DeterministicEmbeddingProvider,
    e2e_tenant_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 3 (F4 + F8): discover_local_reranker sets rerank_is_neural=True rescuing positive hits while negative margins abstain."""

    def score_fn(query: str, doc: str) -> float:
        doc_l = doc.lower()
        if "orange tabby" in doc_l:
            return 3.8
        if "bike shop" in doc_l:
            return -2.8
        return -3.2

    with LoopbackRerankerServer(score_fn=score_fn) as server:
        monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", server.url)
        reranker = discover_local_reranker(probe_timeout_seconds=1.0)
        assert reranker.name.startswith("local-cross-encoder:")
        assert reranker.name != "http-reranker"

        eng = engine_factory(
            "sqlite",
            adapters=RetrievalAdapters(
                embedding=deterministic_embedder,
                reranker=reranker,
            ),
        )
        cal = IsotonicCalibrator.fit(
            [0.05, 0.15, 0.35, 0.65, 0.85, 0.95],
            [False, False, False, True, True, True],
        )
        assert cal.predict(0.06) < cal.predict(0.92)
        eng.set_calibration(
            CalibrationSet(
                tenant_id=e2e_tenant_id,
                memory_type="fact",
                scores=[0.65, 0.72, 0.80, 0.88],
                target_coverage=0.9,
            )
        )
        eng.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "I adopted an orange tabby named Mango from the downtown shelter.",
            )
        )
        eng.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "I walked past a bike shop on my way to get coffee.",
            )
        )

        # Positive paraphrase rescue with non-"http-reranker" adapter name via rerank_is_neural=True
        ok_res = eng.retrieve(
            "Which feline companion did I adopt?",
            tenant_id=e2e_tenant_id,
            record_access=False,
        )
        assert ok_res.hits
        assert ok_res.hits[0].metadata.get("rerank_is_neural") is True
        assert ok_res.abstained is False

        # Negative-margin lexical-overlap trap triggers calibrated abstention
        trap_res = eng.retrieve(
            "What is my favorite bicycle brand?",
            tenant_id=e2e_tenant_id,
            record_access=False,
        )
        assert trap_res.hits
        assert trap_res.hits[0].metadata.get("rerank_is_neural") is True
        assert trap_res.hits[0].metadata.get("rerank_raw_score") < 0
        assert trap_res.abstained is True


# =============================================================================
# 5. F5 + F7: Compact compiled context receipts vs LongMemEval dense compiler
# =============================================================================


def test_tier3_f5_f7_compact_compiled_context_receipts_and_longmemeval_dense_compiler(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder: DeterministicEmbeddingProvider,
    local_engine: LocalMemoryEngine,
    e2e_tenant_id: str,
) -> None:
    """Tier 3 (F5 + F7): LongMemEval --mode dense routes via engine.retrieve + MemoryContextCompiler, and Codex delivers compact handles with 64-char CID receipts."""
    runner = _load_module(_LME_RUNNER_PATH, f"_e2e_lme_f5_f7_{uuid.uuid4().hex[:6]}")
    monkeypatch.setattr(runner, "HERE", tmp_path / "lme_here")
    monkeypatch.setattr(runner, "EMBEDDER", deterministic_embedder)
    monkeypatch.setattr(runner, "READER_RULES", "")

    retrieve_calls: list[str] = []
    orig_retrieve = LocalMemoryEngine.retrieve

    def _spy_retrieve(self: LocalMemoryEngine, query: str, *args: Any, **kwargs: Any) -> Any:
        retrieve_calls.append(query)
        return orig_retrieve(self, query, *args, **kwargs)

    monkeypatch.setattr(LocalMemoryEngine, "retrieve", _spy_retrieve)

    items = [
        {
            "question_id": "e2e_t3_f5_f7",
            "question_type": "knowledge-update",
            "question": "Which coffee roaster do I currently buy espresso beans from?",
            "question_date": "2026/05/15 (Fri) 10:00",
            "answer": "Blue Bottle Coffee",
            "answer_session_ids": ["sess_2"],
            "haystack_session_ids": ["sess_1", "sess_2"],
            "haystack_dates": ["2026/04/01 (Wed) 09:00", "2026/05/08 (Fri) 09:30"],
            "haystack_sessions": [
                [
                    {
                        "role": "user",
                        "content": "My favorite coffee roaster is Stumptown for espresso beans.",
                        "has_answer": False,
                    }
                ],
                [
                    {
                        "role": "user",
                        "content": "I switched my coffee roaster from Stumptown to Blue Bottle Coffee.",
                        "has_answer": True,
                    }
                ],
            ],
        }
    ]
    cleaned_path, _ = build_longmemeval_dataset(tmp_path, items=items)
    row = json.loads(cleaned_path.read_text(encoding="utf-8"))[0]
    row["_evidence_turns"] = {("sess_2", 0)}

    with LoopbackRerankerServer(
        score_fn=lambda q, d: 4.0 if "Blue Bottle" in d else -1.5
    ) as server:
        monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", server.url)
        picked = runner.retrieve(row, top_k=2, mode="dense")
        assert retrieve_calls, "--mode dense must execute engine.retrieve()"
        assert 1 in picked

    plan = runner.compiled_memory_plan(row, top_k=2, mode="dense")
    assert "Blue Bottle Coffee" in plan.compiled_history_text

    # Also verify CodexAdapter + compile_retrieved_context compact delivery contract (F5)
    cid = local_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            "I switched my coffee roaster to Blue Bottle Coffee.",
            user_id="user-1",
            trust_tier=1,
            access_policy={"tenant": e2e_tenant_id, "allow_principals": ["user-1"]},
            created_at=datetime(2026, 5, 8, 9, 30, tzinfo=UTC),
        )
    )
    host = _InProcessCodexToolsHost(local_engine, tmp_path, e2e_tenant_id, "user-1")
    out = host.adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-f5-f7",
            turn_id="turn-1",
            prompt="Which coffee roaster Blue Bottle Coffee?",
        )
    )
    additional = out["hookSpecificOutput"]["additionalContext"]
    receipt_id = out["_mnemosyne_delivery"]["receipt_id"]
    assert "Blue Bottle Coffee" in additional
    assert _HEX64_RE.search(additional) is None
    assert _has_short_citation_handles(additional)

    receipt = host.runtime.writer.read(e2e_tenant_id)["receipts"][receipt_id]
    assert cid in receipt.get("source_cids", [])

    compiled = compile_retrieved_context(
        "Which coffee roaster?",
        hits=[Hit(id=cid, kind="evidence", tenant_id=e2e_tenant_id, branch="main", text="I switched to Blue Bottle Coffee.", score=0.9, channel="dense", provenance=[cid])],
        evaluated_at=datetime(2026, 5, 15, 10, 0, tzinfo=UTC),
    )
    assert _HEX64_RE.search(compiled["text"]) is None
    assert _has_short_citation_handles(compiled["text"], compiled["items"])
    assert cid in compiled["items"][0]["source_cids"]


# =============================================================================
# 6. F6 + F15: Live consolidation vs PG advisory locks, reconcile & guard
# =============================================================================


@pytest.mark.live_pg
def test_tier3_f6_f15_live_consolidation_with_pg_advisory_locks_reconcile_and_model_guard(
    pg_dsn: str,
    e2e_tenant_id: str,
) -> None:
    """Tier 3 (F6 + F15): Live consolidation runs concurrently with PG merge, forget, observation_reconcile & mental_model_guard without deadlocks."""
    eng_a = create_pg_engine(pg_dsn)
    eng_b = create_pg_engine(pg_dsn)
    try:
        eng_a.ensure_tenant_and_branch(e2e_tenant_id)
        cid_1 = eng_a.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "Atlas uses Redis for ephemeral session cache.",
                user_id="user-1",
                access_policy={"tenant": e2e_tenant_id},
            )
        )
        cid_2 = eng_a.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "Atlas prefers Valkey over Redis for session cache.",
                user_id="user-1",
                access_policy={"tenant": e2e_tenant_id},
            )
        )
        eng_a.branch("scratch-f6-f15", frm="main", tenant_id=e2e_tenant_id)
        cid_branch = eng_a.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "Branch note for PostgreSQL lock ordering.",
                user_id="user-1",
                access_policy={"tenant": e2e_tenant_id, "allow_principals": ["user-1"]},
            ),
            branch="scratch-f6-f15",
        )

        queue = InProcessQueue()
        handlers = RuntimeJobHandlers(
            eng_a,
            queue,
            candidate_extractor=DeterministicCandidateExtractor(),
            summarizer=DeterministicEvidenceSummarizer(),
            lesson_distiller=DeterministicLessonStub(),
            procedure_inducer=DeterministicProcedureStub(),
        )
        queue.enqueue(
            CONSOLIDATE_EVIDENCE_JOB,
            {
                "tenant_id": e2e_tenant_id,
                "user_id": "user-1",
                "branch": "main",
                "source_evidence_cids": [cid_1, cid_2],
            },
        )
        now_ts = utc_now()
        queue.enqueue(
            CONSOLIDATE_SLEEP_JOB,
            build_sleep_payload(
                tenant_id=e2e_tenant_id,
                source_evidence_cids=[cid_1, cid_2],
                requested_tier="slow",
                enqueued_at=now_ts,
                not_after=now_ts + timedelta(minutes=5),
                item_limit=64,
                pass_limit=2,
                runtime_limit_seconds=30.0,
                branch="main",
            ),
        )

        barrier = threading.Barrier(2)

        def run_consolidation() -> list[str]:
            barrier.wait(timeout=5.0)
            worker = QueueWorker(queue, handlers.handlers())
            statuses = []
            while True:
                job = worker.run_once()
                if job is None:
                    break
                statuses.append(f"{job.kind}:{job.status}")
            return statuses

        def run_pg_custody_ops() -> None:
            barrier.wait(timeout=5.0)
            eng_b.merge("scratch-f6-f15", into="main", tenant_id=e2e_tenant_id)
            eng_b.observation_reconcile(
                e2e_tenant_id,
                branch="main",
                observation=Observation(
                    observation_id="obs-pg-reconcile",
                    tenant_id=e2e_tenant_id,
                    user_id="user-1",
                    subject="Atlas",
                    topic="cache",
                    content="Atlas prefers Valkey over Redis for session cache.",
                    source_evidence_cids=[cid_2],
                    proof_quotes=[
                        {
                            "cid": cid_2,
                            "quote": "Atlas prefers Valkey over Redis for session cache.",
                        }
                    ],
                ),
            )
            with eng_b.mental_model_guard(e2e_tenant_id):
                assert eng_b.get_evidence(e2e_tenant_id, cid_branch) is not None
            eng_b.forget(e2e_tenant_id, cid_1)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_cons = pool.submit(run_consolidation)
            f_pg = pool.submit(run_pg_custody_ops)
            job_statuses = f_cons.result(timeout=25.0)
            f_pg.result(timeout=25.0)

        assert all(s.endswith(":complete") for s in job_statuses), (
            f"Expected all consolidation jobs to complete without retry/dead: {job_statuses}"
        )
        assert any("consolidate_evidence:complete" == s for s in job_statuses)
        assert any("consolidate_sleep:complete" == s for s in job_statuses)
        assert eng_a.evidence_is_erased(e2e_tenant_id, cid_1) is True
        assert eng_a.get_evidence(e2e_tenant_id, cid_branch, branch="main") is not None
        reconciled = eng_a.observation_get(e2e_tenant_id, "obs-pg-reconcile")
        assert reconciled is not None
    finally:
        close_engine_safely(eng_a)
        close_engine_safely(eng_b)


# =============================================================================
# 7. F9 + F16: Write-time ISO temporal anchors across engine_bundle parity
# =============================================================================


def test_tier3_f9_f16_write_time_iso_temporal_anchors_cross_engine_parity(
    engine_bundle: Any,
) -> None:
    """Tier 3 (F9 + F16): Relative expressions index ISO anchors and preserve observation_upsert + forget parity across local/sqlite/postgres."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    anchor = datetime(2026, 4, 11, 14, 0, tzinfo=UTC)

    ev = _scoped_evidence(
        tenant,
        "I rotated the primary signing certificate four weeks ago.",
        created_at=anchor,
        access_policy={"tenant": tenant, "allow_principals": ["user-1"]},
    )
    cid = eng.append_evidence(ev)
    # 2026-04-11 minus 4 weeks = 2026-03-14
    filt = {"tenant_id": tenant, "branch": "main", "user_id": "user-1"}
    iso_hits = eng.lexical_search("2026-03-14", 5, filt)
    assert any(h.id == cid for h in iso_hits)
    raw_hits = eng.lexical_search("four weeks ago", 5, filt)
    assert any(h.id == cid for h in raw_hits)

    stored = eng.get_evidence(tenant, cid)
    assert stored is not None
    assert stored.content == ev.content

    obs_id = observation_upsert(
        eng,
        Observation(
            observation_id="obs-f9-f16",
            tenant_id=tenant,
            user_id="user-1",
            subject="certificate",
            topic="rotation",
            content="I rotated the primary signing certificate four weeks ago.",
            source_evidence_cids=[cid],
            proof_quotes=[
                {
                    "cid": cid,
                    "quote": "I rotated the primary signing certificate four weeks ago.",
                }
            ],
        ),
        branch="main",
    )
    assert obs_id == "obs-f9-f16"

    erasure = eng.forget(tenant, cid, erasure_mode=ErasureMode.HARD_DELETE_LEGAL)
    assert erasure["erased"] is True
    assert eng.get_evidence(tenant, cid) is None
    obs_after = eng.observation_get(tenant, "obs-f9-f16", validate_custody=True)
    assert obs_after is None or obs_after.status == "retracted"


# =============================================================================
# 8. F11 + F5: Unix-socket embedding.sock retrieval + compact Codex delivery
# =============================================================================


def test_tier3_f11_f5_unix_socket_embedding_backing_compact_codex_context_delivery(
    tmp_path: Path,
    short_socket_dir: Path,
    e2e_tenant_id: str,
) -> None:
    """Tier 3 (F11 + F5): Local embedding.sock backs retrieval while CodexAdapter delivers compact handles and full 64-char CID receipt."""
    emb = _load_module(_EMBEDDING_SERVICE_PATH, f"_e2e_emb_f11_f5_{uuid.uuid4().hex[:6]}")
    emb_sock = short_socket_dir / "embedding.sock"
    backend = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384)
    server = emb.EmbeddingUnixServer(emb_sock, backend)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    provider = UnixSocketEmbeddingProvider(
        socket_path=str(emb_sock),
        model="BAAI/bge-small-en-v1.5",
        dims=384,
        timeout_seconds=2.0,
    )
    scoped = ScopedQueryEmbeddingProvider(provider, owner_query_cache=True)
    engine = SqliteEngine(
        tmp_path / "sqlite_f11_f5",
        adapters=RetrievalAdapters(embedding=scoped, reranker=DeterministicReranker()),
    )
    try:
        cid = engine.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "Local MPS socket embedder powers zero-egress Codex recall.",
                user_id="user-1",
                trust_tier=1,
                access_policy={"tenant": e2e_tenant_id, "allow_principals": ["user-1"]},
            )
        )
        assert len(cid) == 64

        host = _InProcessCodexToolsHost(engine, tmp_path, e2e_tenant_id, "user-1")
        out = host.adapter.handle(
            build_codex_hook_payload(
                "UserPromptSubmit",
                session_id="sess-f11-f5",
                turn_id="t1",
                prompt="zero-egress Codex recall MPS socket",
            )
        )
        additional = out["hookSpecificOutput"]["additionalContext"]
        receipt_id = out["_mnemosyne_delivery"]["receipt_id"]
        assert "Local MPS socket embedder" in additional
        assert _HEX64_RE.search(additional) is None
        assert _has_short_citation_handles(additional)

        receipt = host.runtime.writer.read(e2e_tenant_id)["receipts"][receipt_id]
        assert cid in receipt.get("source_cids", [])
    finally:
        server.shutdown()
        server.server_close()
        close_engine_safely(engine)


# =============================================================================
# 9. F12 + F6: Multi-host HOST_AGENTS over recall.sock + live consolidation
# =============================================================================


def test_tier3_f12_f6_multi_host_recall_socket_and_live_consolidation_merges(
    tmp_path: Path,
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    e2e_tenant_id: str,
) -> None:
    """Tier 3 (F12 + F6): Codex and Antigravity hosts share recall.sock over live consolidation observation merges & contradictions."""
    engine = SqliteEngine(
        tmp_path / "sqlite_f12_f6",
        adapters=RetrievalAdapters(
            embedding=DeterministicEmbeddingProvider(),
            reranker=DeterministicReranker(),
        ),
    )
    recall_sock = short_socket_dir / "recall.sock"
    try:
        cid_codex = engine.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "Project Orion uses SQLite WAL mode for local persistence.",
                user_id="jake",
                trust_tier=1,
                access_policy={"tenant": e2e_tenant_id},
            )
        )
        cid_ag = engine.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "Project Orion uses PostgreSQL for shared production storage.",
                user_id="jake",
                trust_tier=1,
                access_policy={"tenant": e2e_tenant_id},
            )
        )

        queue = SqliteQueue(engine.root_dir, tenant_id=e2e_tenant_id)
        handlers = RuntimeJobHandlers(
            engine,
            queue,
            candidate_extractor=DeterministicCandidateExtractor(),
            summarizer=DeterministicEvidenceSummarizer(),
            lesson_distiller=DeterministicLessonStub(),
            procedure_inducer=DeterministicProcedureStub(),
        )
        queue.enqueue(
            CONSOLIDATE_EVIDENCE_JOB,
            {
                "tenant_id": e2e_tenant_id,
                "user_id": "jake",
                "branch": "main",
                "source_evidence_cids": [cid_codex, cid_ag],
            },
        )
        now_ts = utc_now()
        queue.enqueue(
            CONSOLIDATE_SLEEP_JOB,
            build_sleep_payload(
                tenant_id=e2e_tenant_id,
                source_evidence_cids=[cid_codex, cid_ag],
                requested_tier="slow",
                enqueued_at=now_ts,
                not_after=now_ts + timedelta(minutes=5),
                item_limit=64,
                pass_limit=2,
                runtime_limit_seconds=30.0,
                branch="main",
            ),
        )
        worker = QueueWorker(queue, handlers.handlers())
        job_results: list[tuple[str, str, str | None]] = []
        while (job := worker.run_once()) is not None:
            job_results.append((job.kind, job.status, job.last_error))
        assert job_results
        assert all(status == "complete" for _, status, _ in job_results), (
            f"Expected all consolidation jobs to complete cleanly: {job_results}"
        )
        assert any(kind == CONSOLIDATE_EVIDENCE_JOB and status == "complete" for kind, status, _ in job_results)
        assert any(kind == CONSOLIDATE_SLEEP_JOB and status == "complete" for kind, status, _ in job_results)

        observations = engine.observation_list(e2e_tenant_id, user_id="jake", status="all")
        assert observations, "Expected live consolidation to create Observation records"

        def _invoke(
            fac: Any,
            tool: str,
            arguments: dict[str, Any],
            session_id: str | None = None,
            agent_id: str | None = None,
        ) -> dict[str, Any]:
            res = fac.engine.retrieve(
                str(arguments.get("query", "")),
                tenant_id=e2e_tenant_id,
                filt={"user_id": "jake"},
            )
            obs_rows = fac.engine.observation_list(e2e_tenant_id, user_id="jake", status="all")
            return {
                "agent_id": agent_id,
                "hit_ids": [h.id for h in res.hits],
                "observations": [o.content for o in obs_rows],
            }

        rt_stub = SimpleNamespace(
            AGENT="codex",
            ROOT=tmp_path,
            STATE=short_socket_dir,
            configure_retrieval=lambda fac: None,
            invoke=_invoke,
            open_facade=None,
        )
        monkeypatch.setitem(sys.modules, "runtime", rt_stub)
        rs = _load_module(_RECALL_SERVER_PATH, f"_e2e_rs_f12_f6_{uuid.uuid4().hex[:6]}")
        assert {"codex", "antigravity", "claude"} <= set(rs.HOST_AGENTS)

        rec_server = rs.Server(str(recall_sock), rs.Handler)
        rec_server.facade = SimpleNamespace(engine=engine)
        rec_server.lock = threading.Lock()
        rec_server.embedder = rs.HedgedEmbedder(DeterministicEmbeddingProvider(), 0.5, 1.5)
        rec_server.scoped_embedder = DeterministicEmbeddingProvider()
        rec_server.default_embed_timeout = 1.5
        rec_thread = threading.Thread(target=rec_server.serve_forever, daemon=True)
        rec_thread.start()
        try:
            for agent in ("codex", "antigravity"):
                reply = _unix_rpc(
                    recall_sock,
                    {
                        "tool": "search",
                        "arguments": {"query": "Project Orion persistence"},
                        "session_id": f"sess-{agent}",
                        "agent_id": agent,
                    },
                )
                assert reply["result"]["agent_id"] == agent
                assert reply["result"]["observations"]
                assert any(cid in reply["result"]["hit_ids"] for cid in (cid_codex, cid_ag))
        finally:
            rec_server.shutdown()
            rec_server.server_close()
    finally:
        close_engine_safely(engine)


# =============================================================================
# 10. F13 + F4: Vector-space migration (reembed_store) + local neural reranker
# =============================================================================


def test_tier3_f13_f4_reembed_migration_with_local_neural_reranker_and_dense_rescue(
    tmp_path: Path,
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    e2e_tenant_id: str,
) -> None:
    """Tier 3 (F13 + F4): Migrated 384-d reembed_store works with discover_local_reranker rerank_is_neural=True & dense rescue."""
    emb = _load_module(_EMBEDDING_SERVICE_PATH, f"_e2e_emb_f13_f4_{uuid.uuid4().hex[:6]}")
    store_dir = tmp_path / "migrated_store"
    legacy_eng = SqliteEngine(store_dir)
    try:
        cid = legacy_eng.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "Adopted an orange tabby named Mango from the shelter.",
                user_id="jake",
            )
        )
    finally:
        close_engine_safely(legacy_eng)

    emb_sock = short_socket_dir / "emb_f13_f4.sock"
    backend = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384)
    emb_server = emb.EmbeddingUnixServer(emb_sock, backend)
    emb_thread = threading.Thread(target=emb_server.serve_forever, daemon=True)
    emb_thread.start()

    try:
        provider = UnixSocketEmbeddingProvider(
            socket_path=str(emb_sock),
            model="BAAI/bge-small-en-v1.5",
            dims=384,
        )
        reembed_eng = SqliteEngine(store_dir)
        try:
            report = emb.reembed_store(
                reembed_eng,
                e2e_tenant_id,
                provider,
                model="BAAI/bge-small-en-v1.5",
                dims=384,
                confirm_reembed=True,
            )
            assert report["embedded_counts"]["evidence"] >= 1
            assert report["after_space"]["dimensions"] == [384]
        finally:
            close_engine_safely(reembed_eng)

        with LoopbackRerankerServer(
            score_fn=lambda q, d: 4.1 if "orange tabby" in d.lower() else -2.5
        ) as rerank_server:
            monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", rerank_server.url)
            reranker = discover_local_reranker(probe_timeout_seconds=1.0)
            verify_eng = SqliteEngine(
                store_dir,
                adapters=RetrievalAdapters(embedding=provider, reranker=reranker),
            )
            try:
                res = verify_eng.retrieve(
                    "Which feline pet did I adopt?",
                    tenant_id=e2e_tenant_id,
                    record_access=False,
                )
                assert any(h.id == cid for h in res.hits)
                target_hit = next(h for h in res.hits if h.id == cid)
                assert target_hit.metadata.get("rerank_is_neural") is True
                assert res.abstained is False
            finally:
                close_engine_safely(verify_eng)
    finally:
        emb_server.shutdown()
        emb_server.server_close()


# =============================================================================
# 11. F7 + F14: Compiled multi-session retrieval + outcome learning telemetry
# =============================================================================


def test_tier3_f7_f14_compiled_memory_retrieval_and_outcome_learning_telemetry(
    tmp_path: Path,
    e2e_tenant_id: str,
) -> None:
    """Tier 3 (F7 + F14): Compiled multi-session retrieval feeds MemoryTools outcome learning (applied -> verified) + learning probe smoke."""
    policy = OperatingPolicy()
    policy.learning_modes["exploration"] = "off"
    engine = LocalMemoryEngine(
        store_path=tmp_path / "f7_f14.json",
        policy=policy,
        adapters=RetrievalAdapters(
            embedding=DeterministicEmbeddingProvider(),
            reranker=DeterministicReranker(),
        ),
    )
    try:
        from mnemosyne.mcp_tools import MemoryTools

        tools = MemoryTools(engine)
        cid_old = engine.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "Initially used SQLite for event queue storage.",
                user_id="u1",
                trust_tier=1,
                access_policy={"tenant": e2e_tenant_id, "allow_principals": ["u1"]},
                created_at=datetime(2026, 4, 1, 9, 0, tzinfo=UTC),
            )
        )
        cid_new = engine.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "Switched event queue storage to PostgreSQL advisory locks.",
                user_id="u1",
                trust_tier=1,
                access_policy={"tenant": e2e_tenant_id, "allow_principals": ["u1"]},
                created_at=datetime(2026, 5, 1, 9, 0, tzinfo=UTC),
            )
        )

        prepared = tools.prepare_context(
            e2e_tenant_id,
            "u1",
            "sess-f7-f14",
            "Which database does event queue storage currently use?",
        )
        compiled = prepared.get("compiled_context")
        assert isinstance(compiled, dict)
        assert compiled["item_count"] >= 1
        assert "PostgreSQL" in compiled["text"]
        assert cid_old or cid_new

        rid = prepared["receipt_id"]
        obs = tools.observe_turn(
            e2e_tenant_id,
            "u1",
            "sess-f7-f14",
            "Which database does event queue storage currently use?",
            "Event queue storage uses PostgreSQL advisory locks.",
            receipt_ids=[rid],
            tool_events=[
                {
                    "name": "verify_queue",
                    "source": "tool",
                    "receipt_id": rid,
                    "claims": [{"evidence_cids": [cid_new]}],
                }
            ],
        )
        tools.record_signal(
            e2e_tenant_id,
            "u1",
            "sess-f7-f14",
            kind="verifier",
            value=1.0,
            episode_id=obs["episode_id"],
            receipt_id=rid,
            target_ids=[cid_new],
            final=True,
        )
        tools.end_session(e2e_tenant_id, "u1", "sess-f7-f14")

        facade = SimpleNamespace(
            runtime_state=SimpleNamespace(load_gate_cases=lambda: []),
            tools=tools,
        )
        report = advance(facade, e2e_tenant_id, tmp_path / "ckpt-f7-f14.json")
        assert report["progress"]["applied_memory_episodes"] >= 1
        assert report["progress"]["verified_memory_episodes"] >= 1

        # Bounded smoke check of eval.learning probe
        probe_res = run_specialized_probe(
            LearningRuntime(engine), family=23, seed=11, budget=4
        )
        assert probe_res["family"] == 23
        assert probe_res["supported"] is True
        assert probe_res["verified"] is True
        assert probe_res["operations"]
    finally:
        close_engine_safely(engine)


# =============================================================================
# 12. F1 + F16: Volatile git diff exclusion/TTL & custody erasure across engines
# =============================================================================


def test_tier3_f1_f16_volatile_git_diff_ttl_and_forget_parity_across_engines(
    engine_bundle: Any,
    deterministic_grounded_stub: DeterministicGroundedStub,
) -> None:
    """Tier 3 (F1 + F16): Volatile git show/diff exclusion, TTL expiry, and forget(HARD_DELETE_LEGAL) hold across local/sqlite/postgres."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id

    show_payload = build_git_show_payload(file_path="src/mnemosyne/engine.py")
    show_cid = eng.append_evidence(
        _scoped_evidence(
            tenant,
            show_payload["content"],
            actor="tool",
            source_type="learning_tool_result",
            trust_tier=1,
            access_policy={"tenant": tenant, "allow_principals": ["user-1"]},
        )
    )
    proj = project_observed_memory(
        eng,
        tenant,
        show_cid,
        workspace=show_payload["workspace"],
        event={"tool_name": "bash", "argv": show_payload["argv"]},
        proposer=deterministic_grounded_stub,
        reviewer=deterministic_grounded_stub,
    )
    assert proj.get("created_count", 0) == 0

    # Discriminating TTL parity: +2h active vs -1h expired across projection & retrieval
    now = utc_now()
    active_ttl_iso = (now + timedelta(hours=2)).isoformat()
    expired_ttl_iso = (now - timedelta(hours=1)).isoformat()

    active_cfg_json = '{"service_port": 9090, "mode": "local"}'
    active_cfg_cid = eng.append_evidence(
        _scoped_evidence(
            tenant,
            f"cat config.json\n{active_cfg_json}",
            actor="tool",
            source_type="learning_tool_result",
            trust_tier=1,
            metadata={
                "expires_at": active_ttl_iso,
                "tool_observation": {
                    "name": "bash",
                    "argv": ["cat", "config.json"],
                    "cwd": "/tmp/mnemosyne",
                    "workspace": "/tmp/mnemosyne",
                    "exit_code": 0,
                    "status": "completed",
                    "output": active_cfg_json,
                },
            },
            access_policy={
                "tenant": tenant,
                "allow_principals": ["user-1"],
                "expires_at": active_ttl_iso,
            },
        )
    )
    expired_cfg_json = '{"service_port": 9091, "mode": "ephemeral"}'
    expired_cfg_cid = eng.append_evidence(
        _scoped_evidence(
            tenant,
            f"cat config_expired.json\n{expired_cfg_json}",
            actor="tool",
            source_type="learning_tool_result",
            trust_tier=1,
            metadata={
                "expires_at": expired_ttl_iso,
                "tool_observation": {
                    "name": "bash",
                    "argv": ["cat", "config_expired.json"],
                    "cwd": "/tmp/mnemosyne",
                    "workspace": "/tmp/mnemosyne",
                    "exit_code": 0,
                    "status": "completed",
                    "output": expired_cfg_json,
                },
            },
            access_policy={
                "tenant": tenant,
                "allow_principals": ["user-1"],
                "expires_at": expired_ttl_iso,
            },
        )
    )
    proj_active = project_observed_memory(
        eng,
        tenant,
        active_cfg_cid,
        workspace="/tmp/mnemosyne",
        proposer=deterministic_grounded_stub,
        reviewer=deterministic_grounded_stub,
    )
    proj_expired = project_observed_memory(
        eng,
        tenant,
        expired_cfg_cid,
        workspace="/tmp/mnemosyne",
        proposer=deterministic_grounded_stub,
        reviewer=deterministic_grounded_stub,
    )
    assert proj_active.get("created_count", 0) >= 1
    assert proj_expired.get("created_count", 0) == 0

    active_chat_cid = eng.append_evidence(
        _scoped_evidence(
            tenant,
            "Active TTL note: ttl_probe_service_port_9090 uses mode local.",
            actor="user",
            source_type="chat",
            trust_tier=0,
            metadata={"expires_at": active_ttl_iso},
            access_policy={
                "tenant": tenant,
                "allow_principals": ["user-1"],
                "expires_at": active_ttl_iso,
            },
        )
    )
    expired_chat_cid = eng.append_evidence(
        _scoped_evidence(
            tenant,
            "Expired TTL note: ttl_probe_service_port_9090 uses mode local.",
            actor="user",
            source_type="chat",
            trust_tier=0,
            metadata={"expires_at": expired_ttl_iso},
            access_policy={
                "tenant": tenant,
                "allow_principals": ["user-1"],
                "expires_at": expired_ttl_iso,
            },
        )
    )
    assert eng.get_evidence(tenant, active_chat_cid) is not None
    assert eng.get_evidence(tenant, expired_chat_cid) is not None

    ttl_ret = eng.retrieve(
        "ttl_probe_service_port_9090",
        tenant_id=tenant,
        filt={"user_id": "user-1"},
        record_access=False,
    )
    ttl_hit_ids = [h.id for h in ttl_ret.hits]
    assert active_chat_cid in ttl_hit_ids
    assert expired_chat_cid not in ttl_hit_ids

    # Durable decision with active TTL + HARD_DELETE_LEGAL forget parity
    ttl_iso = (utc_now() + timedelta(hours=2)).isoformat()
    dec_cid = eng.append_evidence(
        _scoped_evidence(
            tenant,
            "src/mnemosyne/engine.py decision: unify advisory lock ordering across engines.",
            actor="user",
            source_type="chat",
            trust_tier=0,
            access_policy={
                "tenant": tenant,
                "allow_principals": ["user-1"],
                "expires_at": ttl_iso,
            },
        )
    )
    eng.upsert_assertion(
        Assertion(
            tenant_id=tenant,
            subject="src/mnemosyne/engine.py",
            predicate="decision",
            object="unify advisory lock ordering across engines",
            user_id="user-1",
            branch="main",
            source_evidence_cids=[dec_cid],
            status="active",
            trust_tier=0,
            access_policy={
                "tenant": tenant,
                "allow_principals": ["user-1"],
                "expires_at": ttl_iso,
            },
        ),
        branch="main",
    )

    writer_ctx = AnswerReadContext(
        tenant_id=tenant,
        branch="main",
        user_id="user-1",
        role="agent",
        source_trust_tier=1,
    )
    KnowledgeMaintenanceWorker(eng, writer_ctx).run_once()
    active_pages = eng.knowledge_page_list(tenant, "main", status="active")
    assert all("403dd9d0" not in p.title for p in active_pages)
    assert all(
        "config_expired.json" not in p.title
        and "config_expired.json" not in p.content_markdown
        and "9091" not in p.content_markdown
        for p in active_pages
    )

    erasure = eng.forget(
        tenant,
        dec_cid,
        branch="main",
        requested_by="legal",
        erasure_mode=ErasureMode.HARD_DELETE_LEGAL,
    )
    assert erasure["erased"] is True
    assert erasure.get("erasure_mode") == ErasureMode.HARD_DELETE_LEGAL.value
    assert eng.get_evidence(tenant, dec_cid) is None
    assert eng.evidence_is_erased(tenant, dec_cid) is False
    post_forget = eng.retrieve(
        "unify advisory lock ordering across engines",
        tenant_id=tenant,
        filt={"user_id": "user-1"},
        record_access=False,
    )
    assert all(h.id != dec_cid for h in post_forget.hits)


# =============================================================================
# 13. F6 + F9: Live consolidation preserves write-time ISO temporal anchors
# =============================================================================


def test_tier3_f6_f9_live_consolidation_preserves_write_time_iso_temporal_anchors(
    sqlite_engine: SqliteEngine,
    e2e_tenant_id: str,
) -> None:
    """Tier 3 (F6 + F9): Live consolidation over turns with relative dates preserves write-time ISO calendar anchors."""
    cid_week = sqlite_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            "Apollo uses billing workers migrated a week ago.",
            user_id="jake",
            trust_tier=1,
            access_policy={"tenant": e2e_tenant_id},
            created_at=datetime(2026, 4, 11, 12, 0, tzinfo=UTC),
        )
    )
    cid_month = sqlite_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            "Apollo prefers PgBouncer pooling added four weeks ago.",
            user_id="jake",
            trust_tier=1,
            access_policy={"tenant": e2e_tenant_id},
            created_at=datetime(2026, 4, 11, 12, 5, tzinfo=UTC),
        )
    )

    queue = SqliteQueue(sqlite_engine.root_dir, tenant_id=e2e_tenant_id)
    handlers = RuntimeJobHandlers(
        sqlite_engine,
        queue,
        candidate_extractor=DeterministicCandidateExtractor(),
        summarizer=DeterministicEvidenceSummarizer(),
        lesson_distiller=DeterministicLessonStub(),
        procedure_inducer=DeterministicProcedureStub(),
    )
    queue.enqueue(
        CONSOLIDATE_EVIDENCE_JOB,
        {
            "tenant_id": e2e_tenant_id,
            "user_id": "jake",
            "branch": "main",
            "source_evidence_cids": [cid_week, cid_month],
        },
    )
    now_ts = utc_now()
    queue.enqueue(
        CONSOLIDATE_SLEEP_JOB,
        build_sleep_payload(
            tenant_id=e2e_tenant_id,
            source_evidence_cids=[cid_week, cid_month],
            requested_tier="slow",
            enqueued_at=now_ts,
            not_after=now_ts + timedelta(minutes=5),
            item_limit=64,
            pass_limit=2,
            runtime_limit_seconds=30.0,
            branch="main",
        ),
    )
    worker = QueueWorker(queue, handlers.handlers())
    job_results: list[tuple[str, str, str | None]] = []
    while (job := worker.run_once()) is not None:
        job_results.append((job.kind, job.status, job.last_error))
    assert job_results
    assert all(status == "complete" for _, status, _ in job_results), (
        f"Expected all consolidation jobs to complete cleanly: {job_results}"
    )
    assert any(kind == CONSOLIDATE_EVIDENCE_JOB and status == "complete" for kind, status, _ in job_results)
    assert any(kind == CONSOLIDATE_SLEEP_JOB and status == "complete" for kind, status, _ in job_results)

    # 2026-04-11 minus 1 week = 2026-04-04; minus 4 weeks = 2026-03-14
    hits_week = sqlite_engine.lexical_search(
        "2026-04-04", 5, {"tenant_id": e2e_tenant_id, "branch": "main"}
    )
    assert any(h.id == cid_week for h in hits_week)

    hits_month = sqlite_engine.lexical_search(
        "2026-03-14", 5, {"tenant_id": e2e_tenant_id, "branch": "main"}
    )
    assert any(h.id == cid_month for h in hits_month)

    observations = sqlite_engine.observation_list(
        e2e_tenant_id, user_id="jake", status="active"
    )
    assert observations, "Expected consolidated Observation records alongside temporal anchors"
    assert any("billing" in o.content.lower() for o in observations)
    assert any("pgbouncer" in o.content.lower() for o in observations)


# =============================================================================
# 14. F11 + F16: Unix-socket embedding.sock parity across local/sqlite/postgres
# =============================================================================


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_tier3_f11_f16_unix_socket_embedding_cross_engine_parity(
    backend: str,
    engine_factory: Callable[..., Any],
    short_socket_dir: Path,
    e2e_tenant_id: str,
) -> None:
    """Tier 3 (F11 + F16): UnixSocketEmbeddingProvider (384-d local/sqlite, 1024-d postgres) achieves retrieval and custody parity."""
    emb = _load_module(_EMBEDDING_SERVICE_PATH, f"_e2e_emb_f11_f16_{backend}_{uuid.uuid4().hex[:6]}")
    if backend == "postgres":
        model = "Qwen/Qwen3-Embedding-0.6B"
        dims = 1024
        query_prefix = "Instruct: Retrieve relevant memory.\nQuery: "
    else:
        model = "BAAI/bge-small-en-v1.5"
        dims = 384
        query_prefix = ""

    sock_path = short_socket_dir / f"emb_{backend}.sock"
    backend_srv = emb.DeterministicTestBackend(model, dims, query_prefix=query_prefix)
    server = emb.EmbeddingUnixServer(sock_path, backend_srv)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        provider = UnixSocketEmbeddingProvider(
            socket_path=str(sock_path),
            model=model,
            dims=dims,
            query_prefix=query_prefix,
        )
        eng = engine_factory(
            backend,
            adapters=RetrievalAdapters(
                embedding=provider,
                reranker=DeterministicReranker(),
            ),
        )
        cid = eng.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "Unix socket embedding provider supports cross-engine parity.",
                access_policy={"tenant": e2e_tenant_id, "allow_principals": ["user-1"]},
            )
        )
        res = eng.retrieve(
            "Unix socket embedding parity",
            tenant_id=e2e_tenant_id,
            filt={"user_id": "user-1"},
            record_access=False,
        )
        assert any(h.id == cid for h in res.hits)

        obs_id = observation_upsert(
            eng,
            Observation(
                observation_id=f"obs-sock-{backend}",
                tenant_id=e2e_tenant_id,
                user_id="user-1",
                subject="socket",
                topic="parity",
                content="Unix socket embedding provider supports cross-engine parity.",
                source_evidence_cids=[cid],
                proof_quotes=[
                    {
                        "cid": cid,
                        "quote": "Unix socket embedding provider supports cross-engine parity.",
                    }
                ],
            ),
            branch="main",
        )
        assert obs_id == f"obs-sock-{backend}"

        erasure = eng.forget(e2e_tenant_id, cid, erasure_mode=ErasureMode.HARD_DELETE_LEGAL)
        assert erasure["erased"] is True
        assert eng.get_evidence(e2e_tenant_id, cid) is None
    finally:
        server.shutdown()
        server.server_close()

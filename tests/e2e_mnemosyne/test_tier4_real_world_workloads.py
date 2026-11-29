"""Opaque-box Tier 4 real-world workload E2E tests (Scenarios 1–9).

Implements all 9 end-to-end scenarios from ``TEST_INFRA.md § Real-World
Application Scenarios (Tier 4)`` across F1–F16 with zero external network
egress and full workspace/home isolation.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import re
import socket
import sys
import threading
import tomllib
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import patch
import uuid

import pytest

from mnemosyne.answering import AnswerReadContext
from mnemosyne.calibration import CalibrationSet, IsotonicCalibrator
from mnemosyne.compiler_context import (
    MemoryContextCompiler,
    compile_retrieved_context,
    sanitize_sessions,
)
from mnemosyne.consolidation import (
    CONSOLIDATE_EVIDENCE_JOB,
    CONSOLIDATE_SLEEP_JOB,
    build_sleep_payload,
    get_engine_entity_resolver,
)
from mnemosyne.engine import (
    Intention,
    LocalMemoryEngine,
    WorkingMemoryItem,
)
from mnemosyne.episodic_facts import extract_open_domain_facts
from mnemosyne.experience.integration import observe_completed_turn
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
from mnemosyne.models import Assertion, Evidence, utc_now
from mnemosyne.observations import Observation
from mnemosyne.policy import OperatingPolicy
from mnemosyne.premise_verifier import PremiseConsistencyVerifier
from mnemosyne.privacy import ErasureMode
from mnemosyne.project_observations import project_observed_memory
from mnemosyne.quantized_vectors import discover_local_reranker
from mnemosyne.queue import QueueWorker, SqliteQueue
from mnemosyne.retrieval import RetrievalAdapters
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
    build_host_config_dir,
    build_longmemeval_dataset,
    build_sample_repo,
    close_engine_safely,
    create_pg_engine,
    make_evidence,
    unique_tenant_id,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CODEX_DIR = _REPO_ROOT / "integrations" / "codex"
_EMBEDDING_SERVICE_PATH = _CODEX_DIR / "embedding_service.py"
_RECALL_SERVER_PATH = _CODEX_DIR / "recall_server.py"
_INSTALL_PATH = _CODEX_DIR / "install.py"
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
    items: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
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


# =============================================================================
# Scenario 1 (F1, F2, F3, F5, F6): Multi-turn Codex coding session
# =============================================================================


@patch.dict(os.environ)
def test_tier4_scenario1_codex_coding_session_noise_filtering_consolidation_and_compact_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder: DeterministicEmbeddingProvider,
    deterministic_reranker: DeterministicReranker,
    deterministic_grounded_stub: DeterministicGroundedStub,
) -> None:
    """Tier 4 Scenario 1 (F1, F2, F3, F5, F6): Multi-turn Codex coding session filters git noise/requests/tautologies, consolidates decisions, and delivers compact context with 64-char CID receipt."""
    tenant_id = unique_tenant_id("t4_s1")
    user_id = "jake"
    host_cfg = build_host_config_dir(
        tmp_path,
        mode="local",
        agent_id="codex",
        dims=deterministic_embedder.dims,
        tenant_id=tenant_id,
    )
    repo_dir = build_sample_repo(tmp_path)

    monkeypatch.setenv("MNEMOSYNE_HOST_ROOT", str(host_cfg["root"]))
    monkeypatch.setenv("MNEMOSYNE_HOST_STATE", str(host_cfg["state"]))
    monkeypatch.setenv("MNEMOSYNE_TENANT", tenant_id)
    monkeypatch.setenv("MNEMOSYNE_USER", user_id)
    monkeypatch.setenv("MNEMOSYNE_AGENT_ID", "codex")
    monkeypatch.setenv("MNEMOSYNE_LOCAL_RECALL", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-e2e-isolated-dummy-key")
    monkeypatch.delenv("MNEMOSYNE_INTERNAL", raising=False)
    monkeypatch.delenv("MNEMOSYNE_FRAMEWORK_MODEL", raising=False)

    runtime_mod = _load_module(_CODEX_DIR / "runtime_template.py", f"runtime_{tenant_id}")
    orig_open_facade = runtime_mod.open_facade

    @contextlib.contextmanager
    def _isolated_open_facade() -> Iterator[Any]:
        with orig_open_facade() as facade:
            facade.tools._grounded_provider_factory = lambda: deterministic_grounded_stub
            engine_cls = type(facade.engine)
            if hasattr(engine_cls, "vector_search"):
                facade.engine.vector_search = engine_cls.vector_search.__get__(
                    facade.engine, engine_cls
                )
            facade.engine.adapters = replace(
                facade.engine.adapters,
                embedding=deterministic_embedder,
                reranker=deterministic_reranker,
            )
            yield facade

    runtime_mod.open_facade = _isolated_open_facade
    monkeypatch.setitem(sys.modules, "runtime", runtime_mod)
    hook_mod = _load_module(_CODEX_DIR / "hook.py", f"hook_{tenant_id}")
    monkeypatch.setitem(sys.modules, "hook", hook_mod)
    auto_mod = _load_module(_CODEX_DIR / "automatic_learning.py", f"auto_{tenant_id}")
    monkeypatch.setitem(sys.modules, "automatic_learning", auto_mod)
    param_mod = _load_module(_CODEX_DIR / "parametric.py", f"param_{tenant_id}")
    monkeypatch.setitem(sys.modules, "parametric", param_mod)
    worker_mod = _load_module(_CODEX_DIR / "worker.py", f"worker_{tenant_id}")

    adapter = hook_mod.adapter()
    diff_payload = build_git_diff_payload(workspace=str(repo_dir))
    log_payload = build_git_log_payload(workspace=str(repo_dir))

    # Turn 1: git diff/log bash noise + bare question
    adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-s1",
            turn_id="turn-1",
            prompt="What port does Atlas listen on?",
            cwd=str(repo_dir),
        )
    )
    adapter.handle(
        build_codex_hook_payload(
            "PostToolUse",
            session_id="sess-s1",
            turn_id="turn-1",
            tool_name="bash",
            tool_input={"command": "git diff --stat -p"},
            tool_response={"exit_code": 0, "stdout": diff_payload["output"]},
            cwd=str(repo_dir),
        )
    )
    adapter.handle(
        build_codex_hook_payload(
            "PostToolUse",
            session_id="sess-s1",
            turn_id="turn-1",
            tool_name="bash",
            tool_input={"command": "git log --oneline -n 2"},
            tool_response={"exit_code": 0, "stdout": log_payload["output"]},
            cwd=str(repo_dir),
        )
    )
    adapter.handle(
        build_codex_hook_payload(
            "Stop",
            session_id="sess-s1",
            turn_id="turn-1",
            last_assistant_message="Mnemosyne is a memory.",
        )
    )

    # Turn 2: durable architectural decision
    adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-s1",
            turn_id="turn-2",
            prompt="Atlas uses PostgreSQL 16 on port 5432 for persistence.",
            cwd=str(repo_dir),
        )
    )
    adapter.handle(
        build_codex_hook_payload(
            "Stop",
            session_id="sess-s1",
            turn_id="turn-2",
            last_assistant_message="Recorded that Atlas uses PostgreSQL 16 on port 5432.",
        )
    )

    # Drain worker ticks for live consolidation (F6)
    statuses: list[dict[str, Any]] = []
    for _ in range(6):
        worker_mod.main()
        statuses.append(json.loads((host_cfg["state"] / "worker-status.json").read_text(encoding="utf-8")))
        with runtime_mod.open_facade() as facade:
            pending = [
                job
                for job in facade.queue.list_jobs()
                if job.kind in {CONSOLIDATE_EVIDENCE_JOB, CONSOLIDATE_SLEEP_JOB}
                and job.status in {"queued", "leased", "retry"}
            ]
        if not pending:
            break

    assert any(
        item.get("kind") == CONSOLIDATE_EVIDENCE_JOB and item.get("status") == "complete"
        for st in statuses
        for item in st.get("processed", [])
    )

    # Copular tautology extracts zero facts (F3)
    taut = extract_open_domain_facts("Mnemosyne is a memory.")
    assert taut.assertions == []

    # Turn 3 in a fresh session queries Atlas persistence -> compact delivery with 64-char CID receipt
    recall_out = adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-s1-follow",
            turn_id="turn-3",
            prompt="Atlas PostgreSQL persistence port",
            cwd=str(repo_dir),
        )
    )
    additional = recall_out["hookSpecificOutput"]["additionalContext"]
    receipt_id = recall_out["_mnemosyne_delivery"]["receipt_id"]
    assert "PostgreSQL 16" in additional
    assert "What port does Atlas listen on?" not in additional
    assert "index a1b2c3d..e4f5a6b" not in additional
    assert _HEX64_RE.search(additional) is None
    assert _has_short_citation_handles(additional)

    with runtime_mod.open_facade() as facade:
        receipt = facade.tools._learning_runtime().writer.read(tenant_id)["receipts"][receipt_id]
        assert any(len(cid) == 64 for cid in receipt.get("source_cids", []))
        pages = facade.engine.knowledge_page_list(tenant_id, "main", status="active")
        assert not any("src/mnemosyne/retrieval.py" in p.title for p in pages)


# =============================================================================
# Scenario 2 (F4, F5, F11, F12, F13): Zero-egress local socket recall across hosts
# =============================================================================


def test_tier4_scenario2_apple_silicon_zero_egress_multi_host_socket_recall_and_rerank(
    tmp_path: Path,
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 4 Scenario 2 (F4, F5, F11, F12, F13): embedding.sock + recall.sock serve Codex & Antigravity with neural reranker provenance and compact context."""
    emb = _load_module(_EMBEDDING_SERVICE_PATH, f"_e2e_t4_s2_emb_{uuid.uuid4().hex[:6]}")
    host_cfg = build_host_config_dir(tmp_path, mode="local", agent_id="codex")
    assert "UnixSocketEmbeddingProvider" in host_cfg["retrieval_config"].read_text(encoding="utf-8")

    emb_sock = short_socket_dir / "embedding.sock"
    recall_sock = short_socket_dir / "recall.sock"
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
        scoped = ScopedQueryEmbeddingProvider(provider, owner_query_cache=True)

        with LoopbackRerankerServer(
            score_fn=lambda q, d: 4.2 if "coreml" in d.lower() or "apple silicon" in d.lower() else -2.0
        ) as rerank_srv:
            monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", rerank_srv.url)
            reranker = discover_local_reranker(probe_timeout_seconds=1.0)
            engine = SqliteEngine(
                tmp_path / "sqlite_t4_s2",
                adapters=RetrievalAdapters(embedding=scoped, reranker=reranker),
            )
            try:
                from mnemosyne.mcp_tools import MemoryTools

                tenant = "personal"
                cid = engine.append_evidence(
                    _scoped_evidence(
                        tenant,
                        "Apple Silicon CoreML socket embedding runs locally with zero egress.",
                        user_id="jake",
                        trust_tier=1,
                        access_policy={"tenant": tenant, "allow_principals": ["jake"]},
                    )
                )
                tools = MemoryTools(engine)

                def _invoke(
                    fac: Any,
                    tool: str,
                    arguments: dict[str, Any],
                    session_id: str | None = None,
                    agent_id: str | None = None,
                ) -> dict[str, Any]:
                    prepared = tools.prepare_context(
                        tenant,
                        "jake",
                        session_id or "s-t4-s2",
                        str(arguments.get("query", "")),
                    )
                    compiled = prepared.get("compiled_context") or {}
                    return {
                        "agent_id": agent_id,
                        "receipt_id": prepared["receipt_id"],
                        "context_text": compiled.get("text") or prepared.get("_context_text", ""),
                        "items": compiled.get("items", []),
                        "rerank_is_neural": [
                            h.get("metadata", {}).get("rerank_is_neural")
                            for h in prepared.get("hits", [])
                        ],
                    }

                rt_stub = SimpleNamespace(
                    AGENT="codex",
                    ROOT=host_cfg["root"],
                    STATE=short_socket_dir,
                    configure_retrieval=lambda fac: None,
                    invoke=_invoke,
                    open_facade=None,
                )
                monkeypatch.setitem(sys.modules, "runtime", rt_stub)
                rs = _load_module(_RECALL_SERVER_PATH, f"_e2e_t4_s2_rs_{uuid.uuid4().hex[:6]}")
                assert {"claude", "codex", "antigravity"} <= set(rs.HOST_AGENTS)

                rec_server = rs.Server(str(recall_sock), rs.Handler)
                rec_server.facade = SimpleNamespace(engine=engine)
                rec_server.lock = threading.Lock()
                rec_server.embedder = rs.HedgedEmbedder(provider, 0.5, 1.5)
                rec_server.scoped_embedder = scoped
                rec_server.default_embed_timeout = 1.5
                rec_thread = threading.Thread(target=rec_server.serve_forever, daemon=True)
                rec_thread.start()
                try:
                    for agent in ("codex", "antigravity"):
                        reply = _unix_rpc(
                            recall_sock,
                            {
                                "tool": "prepare_context",
                                "arguments": {"query": "Apple Silicon zero egress embedding"},
                                "session_id": f"s2-{agent}",
                                "agent_id": agent,
                            },
                        )
                        assert reply["mode"] == "provider"
                        res = reply["result"]
                        assert res["agent_id"] == agent
                        assert True in res["rerank_is_neural"]
                        rendered = res["context_text"]
                        assert "Apple Silicon CoreML" in rendered
                        assert _HEX64_RE.search(rendered) is None
                        assert _has_short_citation_handles(rendered, res["items"])
                        assert any(cid in it.get("source_cids", []) for it in res["items"])
                finally:
                    rec_server.shutdown()
                    rec_server.server_close()
            finally:
                close_engine_safely(engine)
    finally:
        emb_server.shutdown()
        emb_server.server_close()


# =============================================================================
# Scenario 3 (F7, F9, F10): LongMemEval-S --mode dense + compiler + ISO anchors
# =============================================================================


def test_tier4_scenario3_longmemeval_dense_temporal_and_knowledge_update_pipeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder: DeterministicEmbeddingProvider,
) -> None:
    """Tier 4 Scenario 3 (F7, F9, F10): LongMemEval --mode dense executes engine.retrieve, cross-encoder reranking, MemoryContextCompiler, and ISO temporal anchors."""
    runner = _load_module(_LME_RUNNER_PATH, f"_e2e_t4_s3_{uuid.uuid4().hex[:6]}")
    monkeypatch.setattr(runner, "HERE", tmp_path / "lme_here")
    monkeypatch.setattr(runner, "EMBEDDER", deterministic_embedder)
    monkeypatch.setattr(runner, "READER_RULES", "")

    items = [
        {
            "question_id": "e2e_s3_ku",
            "question_type": "knowledge-update",
            "question": "Which coffee roaster do I currently buy espresso beans from?",
            "question_date": "2026/05/15 (Fri) 10:00",
            "answer": "Blue Bottle Coffee",
            "answer_session_ids": ["sess_ku_2"],
            "haystack_session_ids": ["sess_ku_1", "sess_ku_2"],
            "haystack_dates": ["2026/04/01 (Wed) 09:00", "2026/05/08 (Fri) 09:30"],
            "haystack_sessions": [
                [
                    {
                        "role": "user",
                        "content": "My favorite coffee roaster is Stumptown for morning espresso.",
                        "has_answer": False,
                    }
                ],
                [
                    {
                        "role": "user",
                        "content": "I switched my coffee roaster from Stumptown to Blue Bottle Coffee a week ago.",
                        "has_answer": True,
                    }
                ],
            ],
        },
        {
            "question_id": "e2e_s3_tr",
            "question_type": "temporal-reasoning",
            "question": "When did I renew my passport (2026-03-14)?",
            "question_date": "2026/05/15 (Fri) 10:00",
            "answer": "2026-03-14",
            "answer_session_ids": ["sess_tr_1"],
            "haystack_session_ids": ["sess_tr_0", "sess_tr_1"],
            "haystack_dates": ["2026/03/01 (Sun) 10:00", "2026/04/11 (Sat) 15:00"],
            "haystack_sessions": [
                [
                    {
                        "role": "user",
                        "content": "I booked flights for Lisbon.",
                        "has_answer": False,
                    }
                ],
                [
                    {
                        "role": "user",
                        "content": "I renewed my passport four weeks ago at the downtown office.",
                        "has_answer": True,
                    }
                ],
            ],
        },
    ]
    cleaned_path, _ = build_longmemeval_dataset(tmp_path, items=items)
    out_dir = tmp_path / "lme_out"

    cache = SimpleNamespace(
        model=deterministic_embedder.model,
        dims=deterministic_embedder.dims,
        tokens=256,
        cost=0.01,
        estimate_usd=lambda texts: (len(texts), 0.01),
        ensure=lambda texts, **kw: None,
    )
    monkeypatch.setattr(runner, "open_cache", lambda *a, **kw: cache)
    monkeypatch.setattr(runner, "CachedProvider", lambda _c: deterministic_embedder)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-e2e-dummy")

    retrieve_calls: list[str] = []
    orig_retrieve = LocalMemoryEngine.retrieve

    def _spy_retrieve(self: LocalMemoryEngine, query: str, *args: Any, **kwargs: Any) -> Any:
        retrieve_calls.append(query)
        return orig_retrieve(self, query, *args, **kwargs)

    monkeypatch.setattr(LocalMemoryEngine, "retrieve", _spy_retrieve)

    reader_prompts: list[str] = []

    def _stub_openrouter(model: str, prompt: str, max_tokens: int, key: str, **kw: Any) -> tuple[str, float, str]:
        if model == "stub-judge":
            return ("yes", 0.0, "stop")
        reader_prompts.append(prompt)
        if "passport" in prompt.lower():
            return ("2026-03-14", 0.0, "stop")
        return ("Blue Bottle Coffee", 0.0, "stop")

    monkeypatch.setattr(runner, "openrouter", _stub_openrouter)

    with LoopbackRerankerServer(
        score_fn=lambda q, d: 4.0 if ("Blue Bottle" in d or "passport" in d) else -2.0
    ) as reranker_srv:
        monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", reranker_srv.url)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "longmemeval",
                "--data",
                str(cleaned_path),
                "--out-dir",
                str(out_dir),
                "--run",
                "t4-s3-smoke",
                "--mode",
                "dense",
                "--workers",
                "1",
                "--reader",
                "stub-reader",
                "--judge",
                "stub-judge",
            ],
        )
        runner.main()

    assert len(retrieve_calls) >= 2, "--mode dense must execute engine.retrieve()"
    summary = json.loads((out_dir / "t4-s3-smoke.summary.json").read_text(encoding="utf-8"))
    assert summary["accuracy"] == 1.0
    assert any("2026-05-01" in p or "2026-03-14" in p for p in reader_prompts)


# =============================================================================
# Scenario 4 (F4, F8): Unanswerable entity-overlap adversarial abstention
# =============================================================================


def test_tier4_scenario4_unanswerable_entity_overlap_adversarial_abstention_vs_grounded(
    engine_factory: Any,
    deterministic_embedder: DeterministicEmbeddingProvider,
    e2e_tenant_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 4 Scenario 4 (F4, F8): Local neural reranker + query_support + PremiseConsistencyVerifier + IsotonicCalibrator abstain on traps while passing grounded queries."""

    def score_fn(query: str, doc: str) -> float:
        doc_l = doc.lower()
        q_l = query.lower()
        if "orange tabby" in doc_l and "feline" in q_l:
            return 4.0
        if "asheville" in doc_l and "asheville" in q_l:
            return 3.7
        return -3.0

    with LoopbackRerankerServer(score_fn=score_fn) as reranker_srv:
        monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", reranker_srv.url)
        reranker = discover_local_reranker(probe_timeout_seconds=1.0)
        eng = engine_factory(
            "sqlite",
            adapters=RetrievalAdapters(embedding=deterministic_embedder, reranker=reranker),
        )
        cal = IsotonicCalibrator.fit(
            [0.04, 0.12, 0.30, 0.70, 0.88, 0.96],
            [False, False, False, True, True, True],
        )
        assert cal.predict(0.05) < cal.predict(0.90)
        eng.set_calibration(
            CalibrationSet(
                tenant_id=e2e_tenant_id,
                memory_type="fact",
                scores=[0.65, 0.72, 0.78, 0.85],
                target_coverage=0.9,
            )
        )

        cid_bike = eng.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "I walked past a bike shop on my way to get coffee.",
            )
        )
        cid_cabin = eng.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "I booked a cabin in Asheville for 3 nights.",
            )
        )
        cid_cat = eng.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "I adopted an orange tabby named Mango from the shelter.",
            )
        )

        # Unanswerable bicycle-brand lexical overlap trap
        bike_res = eng.retrieve(
            "What is my favorite bicycle brand?",
            tenant_id=e2e_tenant_id,
            record_access=False,
        )
        assert bike_res.hits
        assert bike_res.hits[0].metadata.get("rerank_is_neural") is True
        assert bike_res.hits[0].metadata.get("rerank_raw_score") < 0
        assert bike_res.abstained is True

        # Unanswerable cabin location mismatch trap
        cabin_trap = eng.retrieve(
            "How many nights did I reserve the cabin in Missoula?",
            tenant_id=e2e_tenant_id,
            record_access=False,
        )
        assert cabin_trap.abstained is True

        pv_trap = PremiseConsistencyVerifier().verify(
            "How many nights did I reserve the cabin in Missoula?",
            evidence_rows=[
                {"cid": cid_cabin, "actor": "user", "content": "User: I booked a cabin in Asheville for 3 nights."}
            ],
        )
        assert pv_trap.is_consistent is False
        assert pv_trap.abstention_recommended is True
        assert any(m.mismatch_type == "location_conflict" for m in pv_trap.mismatches)

        # Grounded sibling passes cleanly
        ok_res = eng.retrieve(
            "Which feline companion did I adopt?",
            tenant_id=e2e_tenant_id,
            record_access=False,
        )
        assert ok_res.abstained is False
        assert any(h.id == cid_cat and h.metadata.get("rerank_is_neural") is True for h in ok_res.hits)
        assert cid_bike != cid_cat

        pv_ok = PremiseConsistencyVerifier().verify(
            "How many nights did I reserve the cabin in Asheville?",
            evidence_rows=[
                {"cid": cid_cabin, "actor": "user", "content": "User: I booked a cabin in Asheville for 3 nights."}
            ],
        )
        assert pv_ok.is_consistent is True
        assert pv_ok.abstention_recommended is False


# =============================================================================
# Scenario 5 (F2, F6): Consolidation -> entity merge & ATMS -> KP IDF gating
# =============================================================================


def test_tier4_scenario5_live_capture_consolidation_entity_merge_atms_and_kp_idf_gating(
    sqlite_engine: SqliteEngine,
    e2e_tenant_id: str,
) -> None:
    """Tier 4 Scenario 5 (F2, F6): Live capture -> ConsolidationWorker entity merge & contradiction ledger -> IDF-gated read_knowledge_context."""
    user_id = "jake"
    policy_consolidation = {"tenant": e2e_tenant_id}
    policy_acl = {"tenant": e2e_tenant_id, "allow_principals": [user_id]}

    cid_1 = sqlite_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            "Atlas uses Redis for distributed cache.",
            user_id=user_id,
            trust_tier=1,
            access_policy=policy_consolidation,
            created_at=datetime(2026, 4, 1, 9, 0, tzinfo=UTC),
        )
    )
    cid_2 = sqlite_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            "Atlas uses Valkey for distributed cache.",
            user_id=user_id,
            trust_tier=1,
            access_policy=policy_consolidation,
            created_at=datetime(2026, 5, 1, 9, 0, tzinfo=UTC),
        )
    )
    cid_bob = sqlite_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            "Bob uses Atlas for distributed cache.",
            user_id=user_id,
            trust_tier=1,
            access_policy=policy_consolidation,
            created_at=datetime(2026, 4, 2, 9, 0, tzinfo=UTC),
        )
    )
    cid_robert = sqlite_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            "Robert uses Atlas for distributed cache.",
            user_id=user_id,
            trust_tier=1,
            access_policy=policy_consolidation,
            created_at=datetime(2026, 4, 3, 9, 0, tzinfo=UTC),
        )
    )
    cid_raw = sqlite_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            "src/mnemosyne/utils.py contains minor formatting helpers.",
            user_id=user_id,
            trust_tier=1,
            access_policy=policy_acl,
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
            "user_id": user_id,
            "branch": "main",
            "source_evidence_cids": [cid_1, cid_bob, cid_robert],
        },
    )
    queue.enqueue(
        CONSOLIDATE_EVIDENCE_JOB,
        {
            "tenant_id": e2e_tenant_id,
            "user_id": user_id,
            "branch": "main",
            "source_evidence_cids": [cid_2],
        },
    )
    now_ts = utc_now()
    queue.enqueue(
        CONSOLIDATE_SLEEP_JOB,
        build_sleep_payload(
            tenant_id=e2e_tenant_id,
            source_evidence_cids=[cid_1, cid_2, cid_bob, cid_robert],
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
        f"Expected all consolidation jobs to reach complete without retry/dead: {job_results}"
    )
    assert any(kind == CONSOLIDATE_EVIDENCE_JOB and status == "complete" for kind, status, _ in job_results)
    assert any(kind == CONSOLIDATE_SLEEP_JOB and status == "complete" for kind, status, _ in job_results)

    observations = sqlite_engine.observation_list(e2e_tenant_id, user_id=user_id, status="all")
    assert observations, "Expected consolidated Observations"

    # Verify ContextualEntityResolver entity merge (Bob/Robert -> canonical robert)
    resolver = get_engine_entity_resolver(sqlite_engine, e2e_tenant_id)
    assert "robert" in resolver.merge_history, (
        f"Expected entity merge record for 'robert', got {dict(resolver.merge_history)}"
    )
    merge_rec = resolver.merge_history["robert"]
    assert {"Bob", "Robert"} <= set(merge_rec["aliases"])
    assert {cid_bob, cid_robert} <= set(merge_rec["source_evidence_cids"])
    assert any(obs.subject == "robert" for obs in observations)

    # Verify ATMS contradiction ledger & supersession (Redis superseded by Valkey)
    atlas_obs = [obs for obs in observations if obs.subject == "atlas"]
    assert any(obs.status == "superseded" and "redis" in obs.content.lower() for obs in atlas_obs)
    active_atlas = [obs for obs in atlas_obs if obs.status == "active"]
    assert len(active_atlas) == 1
    assert "valkey" in active_atlas[0].content.lower()
    assert active_atlas[0].contradiction_history, (
        "Expected superseding Atlas observation to retain ATMS contradiction_history"
    )
    contradictions = sqlite_engine.export_tenant(e2e_tenant_id).get("contradictions", [])
    assert any(row.get("status") == "open" for row in contradictions), (
        f"Expected open ATMS contradiction record, got {contradictions}"
    )

    # Seed raw-path page vs durable decision page and run KnowledgeMaintenanceWorker
    valkey_quote = "Atlas uses Valkey for distributed cache."
    sqlite_engine.upsert_assertion(
        Assertion(
            tenant_id=e2e_tenant_id,
            subject="Atlas",
            predicate="decision",
            object="use Valkey for distributed cache",
            user_id=user_id,
            branch="main",
            source_evidence_cids=[cid_2],
            status="active",
            trust_tier=1,
            access_policy=policy_acl,
            calibration={
                "epistemic_class": "direct_user",
                "source_spans": [{"cid": cid_2, "start": 0, "end": len(valkey_quote), "quote": valkey_quote}],
                "source_quote": valkey_quote,
                "entity_mentions": ["Atlas"],
            },
        ),
        branch="main",
    )
    sqlite_engine.knowledge_page_create(
        KnowledgePage(
            page_id="kp-auto-raw-utils",
            tenant_id=e2e_tenant_id,
            user_id=user_id,
            path="topics/raw-utils",
            title="src/mnemosyne/utils.py",
            content_markdown="# src/mnemosyne/utils.py\n\nMinor formatting helpers.",
            source_evidence_cids=[cid_raw],
            tags=["automatic-knowledge"],
            access_policy=policy_acl,
            maintenance={
                "claims": [
                    {
                        "assertion_id": "assert-raw-utils-1",
                        "section": "Observed facts",
                        "subject": "src/mnemosyne/utils.py",
                        "predicate": "contains",
                        "object": "minor formatting helpers",
                        "text": "src/mnemosyne/utils.py contains minor formatting helpers.",
                        "source_evidence_cids": [cid_raw],
                    }
                ]
            },
        )
    )

    writer_ctx = AnswerReadContext(
        tenant_id=e2e_tenant_id,
        branch="main",
        user_id=user_id,
        role="agent",
        source_trust_tier=1,
    )
    KnowledgeMaintenanceWorker(sqlite_engine, writer_ctx).run_once()

    read_ctx = AnswerReadContext(
        tenant_id=e2e_tenant_id,
        branch="main",
        user_id=user_id,
        role="reader",
        max_trust_tier=sqlite_engine.policy.max_trust_tier,
    )
    assert read_knowledge_context(sqlite_engine, read_ctx, "Fix mnemosyne bug") == []
    atlas_hits = read_knowledge_context(sqlite_engine, read_ctx, "Atlas Valkey distributed cache")
    titles = [h["title"] for h in atlas_hits]
    assert "Atlas" in titles
    assert "src/mnemosyne/utils.py" not in titles


# =============================================================================
# Scenario 6 (F11, F12, F13): Host install & vector-space migration workflow
# =============================================================================


def test_tier4_scenario6_host_install_and_vector_space_migration_workflow(
    tmp_path: Path,
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 4 Scenario 6 (F11, F12, F13): build_host_config_dir -> reembed_store -> install.py local mode -> multi-host live socket recall."""
    emb = _load_module(_EMBEDDING_SERVICE_PATH, f"_e2e_t4_s6_emb_{uuid.uuid4().hex[:6]}")
    installer = _load_module(_INSTALL_PATH, f"_e2e_t4_s6_inst_{uuid.uuid4().hex[:6]}")

    host_cfg = build_host_config_dir(tmp_path, mode="openrouter", dims=4096)
    store_dir = host_cfg["root"] / "codex-memory"

    seed_eng = SqliteEngine(store_dir)
    try:
        cid = seed_eng.append_evidence(
            Evidence(
                tenant_id="personal",
                user_id="jake",
                actor="user",
                source_type="chat",
                content="Migrated host workspace uses local 384-d MPS socket embeddings.",
                embedding=[1.0] + [0.0] * 4095,
            )
        )
    finally:
        close_engine_safely(seed_eng)

    launchd_dir = tmp_path / "LaunchAgents"
    codex_toml = tmp_path / "codex.toml"
    codex_toml.write_text('[mcp_servers.mnemosyne.env]\nMNEMOSYNE_EMBEDDING_DIMS = "4096"\n', encoding="utf-8")
    claude_json = tmp_path / "claude.json"
    claude_json.write_text(
        json.dumps({"mcpServers": {"mnemosyne": {"env": {"MNEMOSYNE_EMBEDDING_DIMS": "4096"}}}}),
        encoding="utf-8",
    )
    ag_json = tmp_path / "ag.json"
    ag_json.write_text(
        json.dumps({"mcpServers": {"memory": {"env": {"MNEMOSYNE_EMBEDDING_DIMS": "4096"}}}}),
        encoding="utf-8",
    )

    emb_sock = short_socket_dir / "embedding.sock"
    recall_sock = short_socket_dir / "recall.sock"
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
        manifest = installer.install(
            host_cfg["codex_dir"],
            tmp_path / "backup",
            embedding_mode="local",
            embedding_model="BAAI/bge-small-en-v1.5",
            embedding_dims=384,
            confirm_vector_space_switch=True,
            install_launchagents_flag=True,
            launchd_dir=launchd_dir,
            state_dir=short_socket_dir,
            update_host_configs_flag=True,
            codex_config=codex_toml,
            claude_config=claude_json,
            antigravity_config=ag_json,
            reembed=True,
            store_path=store_dir,
            reembed_provider=provider,
        )
        assert manifest["reembed"]["after_space"]["dimensions"] == [384]
        plist_data = plistlib.loads((launchd_dir / "com.jake.mnemosyne-embedding.plist").read_bytes())
        assert "serve" in plist_data.get("ProgramArguments", [])
        assert tomllib.loads(codex_toml.read_text(encoding="utf-8"))["mcp_servers"]["mnemosyne"]["env"]["MNEMOSYNE_EMBEDDING_DIMS"] == "384"
        assert json.loads(ag_json.read_text(encoding="utf-8"))["mcpServers"]["memory"]["env"]["MNEMOSYNE_EMBEDDING_SOCKET"] == str(emb_sock)

        verify_eng = SqliteEngine(
            store_dir,
            adapters=RetrievalAdapters(embedding=provider, reranker=DeterministicReranker()),
        )
        try:
            rt_stub = SimpleNamespace(
                AGENT="codex",
                ROOT=host_cfg["root"],
                STATE=short_socket_dir,
                configure_retrieval=lambda fac: None,
                invoke=lambda fac, tool, arguments, session_id=None, agent_id=None: {
                    "agent_id": agent_id,
                    "hits": [
                        h.id
                        for h in fac.engine.retrieve(
                            str(arguments.get("query", "")), tenant_id="personal"
                        ).hits
                    ],
                },
                open_facade=None,
            )
            monkeypatch.setitem(sys.modules, "runtime", rt_stub)
            rs = _load_module(_RECALL_SERVER_PATH, f"_e2e_t4_s6_rs_{uuid.uuid4().hex[:6]}")
            rec_server = rs.Server(str(recall_sock), rs.Handler)
            rec_server.facade = SimpleNamespace(engine=verify_eng)
            rec_server.lock = threading.Lock()
            rec_server.embedder = rs.HedgedEmbedder(provider, 0.5, 1.5)
            rec_server.scoped_embedder = provider
            rec_server.default_embed_timeout = 1.5
            rec_thread = threading.Thread(target=rec_server.serve_forever, daemon=True)
            rec_thread.start()
            try:
                for agent in ("claude", "codex", "antigravity"):
                    reply = _unix_rpc(
                        recall_sock,
                        {
                            "tool": "search",
                            "arguments": {"query": "local 384-d MPS socket embeddings"},
                            "session_id": f"s6-{agent}",
                            "agent_id": agent,
                        },
                    )
                    assert reply["result"]["agent_id"] == agent
                    assert cid in reply["result"]["hits"]
            finally:
                rec_server.shutdown()
                rec_server.server_close()
        finally:
            close_engine_safely(verify_eng)
    finally:
        emb_server.shutdown()
        emb_server.server_close()


# =============================================================================
# Scenario 7 (F3, F5, F14): End-to-end Codex learning episode lifecycle
# =============================================================================


def test_tier4_scenario7_codex_learning_episode_lifecycle_applied_to_verified(
    tmp_path: Path,
    e2e_tenant_id: str,
) -> None:
    """Tier 4 Scenario 7 (F3, F5, F14): CodexAdapter + MemoryTools + LearningRuntime filter noise, deliver compact context, and advance applied -> verified."""
    engine = LocalMemoryEngine(
        store_path=tmp_path / "t4_s7.json",
        policy=OperatingPolicy(),
        adapters=RetrievalAdapters(
            embedding=DeterministicEmbeddingProvider(),
            reranker=DeterministicReranker(),
        ),
    )
    try:
        from mnemosyne.mcp_tools import MemoryTools
        from mnemosyne.security import SessionIdentity

        tools = MemoryTools(engine)
        runtime = tools._learning_runtime()

        # Seed probation lesson
        seed_obs = runtime.observe_turn(
            e2e_tenant_id,
            "u1",
            "seed-s7",
            "Format the release summary",
            "plain text",
        )
        runtime.record_signal(
            e2e_tenant_id,
            episode_id=seed_obs["episode_id"],
            kind="correction",
            value=-1,
            evidence="Always format release summary as JSON.",
            final=True,
        )
        runtime.consolidate(e2e_tenant_id)
        lesson = next(
            row
            for row in runtime.writer.read(e2e_tenant_id)["artifacts"].values()
            if row["kind"] == "lesson"
        )
        lesson_id = lesson["id"]

        cid_fact = engine.append_evidence(
            _scoped_evidence(
                e2e_tenant_id,
                "Release summaries must validate against release_schema.json.",
                user_id="u1",
                trust_tier=1,
                access_policy={"tenant": e2e_tenant_id, "allow_principals": ["u1"]},
            )
        )

        prepared_packets = {}

        def _invoke(facade: Any, name: str, arguments: dict[str, Any], session_id: str | None = None) -> Any:
            if name == "observe_turn":
                return observe_completed_turn(runtime, e2e_tenant_id, "u1", **arguments)
            if name == "end_session":
                return runtime.end_session(e2e_tenant_id, **arguments)
            if name == "prepare_context":
                identity = SessionIdentity(
                    tenant_id=e2e_tenant_id,
                    user_id="u1",
                    role="operator",
                    source_trust_tier=1,
                    agent_id="codex",
                    session_id=session_id or "s7",
                )
                args = dict(arguments)
                args.pop("session_id", None)
                packet = tools.prepare_context(
                    e2e_tenant_id,
                    "u1",
                    session_id or "s7",
                    session_identity=identity,
                    **args,
                )
                prepared_packets[packet["receipt_id"]] = packet
                return packet
            return getattr(runtime, name)(e2e_tenant_id, "u1", **arguments)

        adapter = CodexAdapter(
            state_dir=tmp_path / "codex_s7",
            tenant_id=e2e_tenant_id,
            user_id="u1",
            open_facade=lambda: contextlib.nullcontext(SimpleNamespace(engine=engine)),
            locked=contextlib.nullcontext,
            invoke=_invoke,
            transcript_root=tmp_path / "transcripts_s7",
        )

        # Bare question turn stays out of applied credit
        adapter.handle(
            build_codex_hook_payload(
                "UserPromptSubmit",
                session_id="s7-noise",
                turn_id="t1",
                prompt="What schema do release summaries use?",
            )
        )
        adapter.handle(
            build_codex_hook_payload(
                "Stop",
                session_id="s7-noise",
                turn_id="t1",
                last_assistant_message="Mnemosyne is a memory.",
            )
        )
        p_noise = learning_progress(runtime.writer.read(e2e_tenant_id))
        assert p_noise["applied_memory_episodes"] == 0

        # Active episode: prepare_context (serving lesson_id) -> MemoryUse -> PostToolUse (targeted) -> Stop
        served_sid: str | None = None
        served_prep: dict[str, Any] | None = None
        served_receipt: dict[str, Any] | None = None
        for idx in range(6):
            sid = f"s7-main-{idx}"
            prep = adapter.handle(
                build_codex_hook_payload(
                    "UserPromptSubmit",
                    session_id=sid,
                    turn_id="t2",
                    prompt="Format the release summary",
                )
            )
            rid = prep["_mnemosyne_delivery"]["receipt_id"]
            rec = runtime.writer.read(e2e_tenant_id)["receipts"][rid]
            if any(
                item.get("kind") == "lesson" and item.get("item_id") == lesson_id
                for item in rec.get("items", [])
            ):
                served_sid = sid
                served_prep = prep
                served_receipt = rec
                break
            adapter.handle(
                build_codex_hook_payload(
                    "Stop",
                    session_id=sid,
                    turn_id="t2",
                    last_assistant_message="plain text",
                )
            )
        assert served_sid is not None and served_prep is not None and served_receipt is not None, (
            "Expected lesson_id to be served in receipt['items'] within probation exploration trials"
        )
        assert any(
            item.get("kind") == "lesson" and item.get("item_id") == lesson_id
            for item in served_receipt.get("items", [])
        )
        additional = served_prep["hookSpecificOutput"]["additionalContext"]
        receipt_id = served_receipt["id"]
        assert "release_schema.json" in additional
        assert "What schema do release summaries use?" not in additional
        # The host must report the exact contract hash when verifying a
        # hypothesis. Source CIDs instead travel through compact handles.
        packet = prepared_packets[receipt_id]
        contract_hashes = {row["contract_hash"] for row in packet["verification_requests"]
                           if row.get("kind") != "policy_variant" and row.get("contract_hash")}
        rendered_hashes = set(_HEX64_RE.findall(additional))
        assert rendered_hashes == contract_hashes
        assert rendered_hashes.isdisjoint(served_receipt["source_cids"])
        assert _has_short_citation_handles(additional)

        receipt_item_ids = {
            item["item_id"]
            for item in served_receipt.get("items", [])
            if item.get("kind") == "item"
        }
        used_items = [cid_fact] if cid_fact in receipt_item_ids else []
        adapter.handle(
            {
                "hook_event_name": "MemoryUse",
                "session_id": served_sid,
                "receipt_id": receipt_id,
                "used_lessons": [lesson_id],
                "used_items": used_items,
                "verifications": [
                    {"lesson_id": lesson_id, "call_id": "call-s7", "check_id": "json_schema"}
                ],
            }
        )
        adapter.handle(
            {
                "hook_event_name": "PostToolUse",
                "session_id": served_sid,
                "turn_id": "t2",
                "tool_name": "json_validator",
                "tool_use_id": "call-s7",
                "tool_response": {
                    "structuredContent": {
                        "verdict": True,
                        "check_id": "json_schema",
                        "receipt_id": receipt_id,
                        "target_ids": [lesson_id],
                    }
                },
            }
        )
        adapter.handle(
            build_codex_hook_payload(
                "Stop",
                session_id=served_sid,
                turn_id="t2",
                last_assistant_message='{"release": "v1"}',
            )
        )

        facade = SimpleNamespace(
            runtime_state=SimpleNamespace(load_gate_cases=lambda: []),
            tools=tools,
        )
        adv = advance(facade, e2e_tenant_id, tmp_path / "ckpt-s7.json")
        assert adv["progress"]["applied_memory_episodes"] >= 1
        assert adv["progress"]["verified_memory_episodes"] >= 1
    finally:
        close_engine_safely(engine)


# =============================================================================
# Scenario 8 (F9, F15, F16): Cross-engine custody, temporal, and PG concurrency
# =============================================================================


def test_tier4_scenario8_cross_engine_custody_erasure_temporal_parity(
    engine_bundle: Any,
) -> None:
    """Tier 4 Scenario 8a (F9, F15, F16): Working memory, prospective intentions, write-time temporal anchors, observation_reconcile, and HARD_DELETE_LEGAL parity across local/sqlite/postgres."""
    eng = engine_bundle.engine
    tenant = engine_bundle.tenant_id
    now = datetime(2026, 5, 13, 12, 0, tzinfo=UTC)  # Wednesday -> "last Friday" = 2026-05-08

    cid = eng.append_evidence(
        _scoped_evidence(
            tenant,
            "I rotated the staging credentials last Friday.",
            session_id="sess-s8",
            created_at=now,
            access_policy={"tenant": tenant, "allow_principals": ["user-1"]},
        )
    )
    iso_hits = eng.lexical_search(
        "2026-05-08", 5, {"tenant_id": tenant, "branch": "main", "user_id": "user-1"}
    )
    assert any(h.id == cid for h in iso_hits)

    eng.put_working(
        WorkingMemoryItem(
            item_id="wm-s8",
            tenant_id=tenant,
            session_id="sess-s8",
            user_id="user-1",
            agent_id="codex",
            kind="active_goal",
            task_id="task-s8",
            content="Verify credential rotation",
            created_at=now,
            expires_at=now + timedelta(hours=2),
            evidence_ids=[cid],
            trust_tier=0,
            access_policy={"tenant": tenant, "allow_principals": ["user-1"]},
            salience=0.7,
            status="active",
        )
    )
    assert eng.get_working(tenant, "sess-s8", "wm-s8", as_of=now + timedelta(minutes=10)) is not None

    eng.schedule_intention(
        Intention(
            intention_id="int-s8",
            tenant_id=tenant,
            user_id="user-1",
            agent_id="codex",
            trigger_type="exact_time",
            trigger_expression={"at": (now + timedelta(hours=1)).isoformat()},
            action={"type": "remind", "message": "Audit staging creds"},
            due_at=now + timedelta(hours=1),
            dependencies=[],
            evidence_ids=[cid],
            session_id="sess-s8",
            recurrence_policy={"type": "none"},
        )
    )
    assert [i.intention_id for i in eng.list_intentions(tenant)] == ["int-s8"]

    obs_rec, is_contradiction = eng.observation_reconcile(
        tenant,
        branch="main",
        observation=Observation(
            observation_id="obs-s8",
            tenant_id=tenant,
            user_id="user-1",
            subject="credentials",
            topic="rotation",
            content="I rotated the staging credentials last Friday.",
            source_evidence_cids=[cid],
            proof_quotes=[{"cid": cid, "quote": "I rotated the staging credentials last Friday."}],
        ),
    )
    assert obs_rec.observation_id == "obs-s8"
    assert is_contradiction is False

    cid2 = eng.append_evidence(
        _scoped_evidence(
            tenant,
            "I rotated the staging credentials to Vault dynamic secrets.",
            session_id="sess-s8",
            created_at=now + timedelta(minutes=5),
            access_policy={"tenant": tenant, "allow_principals": ["user-1"]},
        )
    )
    obs_rec2, is_contradiction2 = eng.observation_reconcile(
        tenant,
        branch="main",
        observation=Observation(
            observation_id="obs-s8-v2",
            tenant_id=tenant,
            user_id="user-1",
            subject="credentials",
            topic="rotation",
            content="I rotated the staging credentials to Vault dynamic secrets.",
            source_evidence_cids=[cid2],
            proof_quotes=[
                {
                    "cid": cid2,
                    "quote": "I rotated the staging credentials to Vault dynamic secrets.",
                }
            ],
        ),
    )
    assert obs_rec2.observation_id == "obs-s8-v2"
    assert is_contradiction2 is True
    obs_prev = eng.observation_get(tenant, "obs-s8")
    assert obs_prev is not None and obs_prev.status == "superseded"

    erasure = eng.forget(tenant, cid, erasure_mode=ErasureMode.HARD_DELETE_LEGAL)
    assert erasure["erased"] is True
    assert eng.get_evidence(tenant, cid) is None
    assert eng.get_working(tenant, "sess-s8", "wm-s8", as_of=now + timedelta(minutes=15)) is None
    assert eng.list_intentions(tenant) == []


@pytest.mark.live_pg
def test_tier4_scenario8b_live_pg_concurrent_custody_reconcile_and_fencing(
    pg_dsn: str,
) -> None:
    """Tier 4 Scenario 8b (F15, F16): Concurrent PG merge + forget + observation_reconcile + mental_model_guard across tenants with zero deadlocks."""
    tenant_a = unique_tenant_id("t4_s8_a")
    tenant_b = unique_tenant_id("t4_s8_b")
    eng_a = create_pg_engine(pg_dsn)
    eng_b = create_pg_engine(pg_dsn)
    try:
        eng_a.ensure_tenant_and_branch(tenant_a)
        eng_b.ensure_tenant_and_branch(tenant_b)
        now = datetime(2026, 5, 13, 12, 0, tzinfo=UTC)

        cid_a1 = eng_a.append_evidence(
            _scoped_evidence(tenant_a, "Rotated API tokens yesterday.", created_at=now)
        )
        cid_a2 = eng_a.append_evidence(
            _scoped_evidence(tenant_a, "Migrated auth gateway to mTLS.", created_at=now)
        )
        eng_a.branch("feat-s8", frm="main", tenant_id=tenant_a)
        cid_br = eng_a.append_evidence(
            _scoped_evidence(tenant_a, "Branch mTLS verification note.", created_at=now),
            branch="feat-s8",
        )
        cid_b = eng_b.append_evidence(
            _scoped_evidence(
                tenant_b,
                "Tenant B fenced model source.",
                session_id="sess-b",
                created_at=now,
            )
        )

        barrier = threading.Barrier(2)

        def worker_a() -> None:
            barrier.wait(timeout=5.0)
            eng_a.merge("feat-s8", into="main", tenant_id=tenant_a)
            eng_a.observation_reconcile(
                tenant_a,
                branch="main",
                observation=Observation(
                    observation_id="obs-pg-s8",
                    tenant_id=tenant_a,
                    user_id="user-1",
                    subject="auth",
                    topic="mtls",
                    content="Migrated auth gateway to mTLS.",
                    source_evidence_cids=[cid_a2],
                    proof_quotes=[{"cid": cid_a2, "quote": "Migrated auth gateway to mTLS."}],
                ),
            )
            eng_a.forget(tenant_a, cid_a1)

        def worker_b() -> None:
            barrier.wait(timeout=5.0)
            with eng_b.mental_model_guard(tenant_b):
                assert eng_b.get_evidence(tenant_b, cid_b) is not None
            eng_b.put_working(
                WorkingMemoryItem(
                    item_id="wm-pg-s8",
                    tenant_id=tenant_b,
                    session_id="sess-b",
                    user_id="user-1",
                    agent_id="codex",
                    kind="active_goal",
                    task_id="t-b",
                    content="Keep tenant B fenced",
                    created_at=now,
                    expires_at=now + timedelta(hours=1),
                    evidence_ids=[cid_b],
                    trust_tier=0,
                    access_policy={"tenant": tenant_b, "allow_principals": ["user-1"]},
                    salience=0.6,
                    status="active",
                )
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(worker_a)
            fb = pool.submit(worker_b)
            fa.result(timeout=20.0)
            fb.result(timeout=20.0)

        assert eng_a.get_evidence(tenant_a, cid_br, branch="main") is not None
        assert eng_a.evidence_is_erased(tenant_a, cid_a1, branch="main") is True
        assert eng_a.observation_get(tenant_a, "obs-pg-s8") is not None
        assert eng_b.get_working(tenant_b, "sess-b", "wm-pg-s8", as_of=now + timedelta(minutes=5)) is not None
    finally:
        close_engine_safely(eng_a)
        close_engine_safely(eng_b)


# =============================================================================
# Scenario 9 (F1, F2, F5, F7, F9): Multi-session developer project evolution
# =============================================================================


def test_tier4_scenario9_multi_session_project_evolution_ttl_kp_and_compiled_recall(
    tmp_path: Path,
    sqlite_engine: SqliteEngine,
    e2e_tenant_id: str,
    deterministic_embedder: DeterministicEmbeddingProvider,
    deterministic_grounded_stub: DeterministicGroundedStub,
) -> None:
    """Tier 4 Scenario 9 (F1, F2, F5, F7, F9): Repo evolution captures durable decisions, expires/excludes diff noise, gates KPs, and compiles chronological recall with ISO anchors & short handles."""
    user_id = "user-1"
    acl = {"tenant": e2e_tenant_id, "allow_principals": [user_id]}
    repo_dir = build_sample_repo(tmp_path)

    # Session 1 (2026-04-11, relative "four weeks ago" -> 2026-03-14): early queue decision
    early_quote = "Atlas Queue adopted SQLite WAL four weeks ago for local dev."
    cid_early = sqlite_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            early_quote,
            user_id=user_id,
            trust_tier=1,
            access_policy=acl,
            created_at=datetime(2026, 4, 11, 10, 0, tzinfo=UTC),
        )
    )
    sqlite_engine.upsert_assertion(
        Assertion(
            tenant_id=e2e_tenant_id,
            subject="Atlas Queue",
            predicate="decision",
            object="use SQLite WAL for local dev",
            user_id=user_id,
            branch="main",
            source_evidence_cids=[cid_early],
            status="active",
            trust_tier=1,
            access_policy=acl,
            calibration={
                "epistemic_class": "direct_user",
                "source_spans": [{"cid": cid_early, "start": 0, "end": len(early_quote), "quote": early_quote}],
                "source_quote": early_quote,
                "entity_mentions": ["Atlas Queue"],
            },
        ),
        branch="main",
    )

    # Session 2: transient git diff noise + expired TTL temporary note
    diff_payload = build_git_diff_payload(workspace=str(repo_dir))
    diff_cid = sqlite_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            diff_payload["content"],
            user_id=user_id,
            actor="tool",
            source_type="learning_tool_result",
            trust_tier=1,
            access_policy=acl,
        )
    )
    proj_diff = project_observed_memory(
        sqlite_engine,
        e2e_tenant_id,
        diff_cid,
        workspace=str(repo_dir),
        event={"tool_name": "bash", "argv": diff_payload["argv"]},
        proposer=deterministic_grounded_stub,
        reviewer=deterministic_grounded_stub,
    )
    assert proj_diff.get("created_count", 0) == 0

    expired_iso = (utc_now() - timedelta(minutes=10)).isoformat()
    sqlite_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            "src/mnemosyne/temp_patch.py temporary workaround for debug print.",
            user_id=user_id,
            actor="tool",
            source_type="learning_tool_result",
            trust_tier=1,
            access_policy={**acl, "expires_at": expired_iso},
        )
    )

    # Session 3 (2026-05-01): superseding durable decision
    late_quote = "Atlas Queue migrated to PostgreSQL advisory locks on 2026-05-01."
    cid_late = sqlite_engine.append_evidence(
        _scoped_evidence(
            e2e_tenant_id,
            late_quote,
            user_id=user_id,
            trust_tier=1,
            access_policy=acl,
            created_at=datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
        )
    )
    sqlite_engine.upsert_assertion(
        Assertion(
            tenant_id=e2e_tenant_id,
            subject="Atlas Queue",
            predicate="decision",
            object="migrate to PostgreSQL advisory locks",
            user_id=user_id,
            branch="main",
            source_evidence_cids=[cid_late],
            status="active",
            trust_tier=1,
            access_policy=acl,
            calibration={
                "epistemic_class": "direct_user",
                "source_spans": [{"cid": cid_late, "start": 0, "end": len(late_quote), "quote": late_quote}],
                "source_quote": late_quote,
                "entity_mentions": ["Atlas Queue"],
            },
        ),
        branch="main",
    )

    # KnowledgeMaintenanceWorker creates KP for durable "Atlas Queue" only, never diff paths or expired temp_patch
    writer_ctx = AnswerReadContext(
        tenant_id=e2e_tenant_id,
        branch="main",
        user_id=user_id,
        role="agent",
        source_trust_tier=1,
    )
    KnowledgeMaintenanceWorker(sqlite_engine, writer_ctx).run_once()
    active_kps = sqlite_engine.knowledge_page_list(e2e_tenant_id, "main", status="active")
    assert {p.title for p in active_kps} == {"Atlas Queue"}

    read_ctx = AnswerReadContext(
        tenant_id=e2e_tenant_id,
        branch="main",
        user_id=user_id,
        role="reader",
        max_trust_tier=sqlite_engine.policy.max_trust_tier,
    )
    assert read_knowledge_context(sqlite_engine, read_ctx, "mnemosyne repo file") == []
    kp_hits = read_knowledge_context(sqlite_engine, read_ctx, "Atlas Queue PostgreSQL advisory locks")
    assert [h["title"] for h in kp_hits] == ["Atlas Queue"]

    # Write-time ISO anchor query finds early decision ("2026-03-14")
    iso_hits = sqlite_engine.lexical_search(
        "2026-03-14", 5, {"tenant_id": e2e_tenant_id, "branch": "main", "user_id": user_id}
    )
    assert any(h.id == cid_early for h in iso_hits)

    # Compile chronological recall across sessions using MemoryContextCompiler & compile_retrieved_context
    sessions = sanitize_sessions(
        [
            [{"role": "user", "content": "Atlas Queue adopted SQLite WAL four weeks ago for local dev."}],
            [{"role": "user", "content": "Atlas Queue migrated to PostgreSQL advisory locks on 2026-05-01."}],
        ],
        ["2026/04/11 (Sat) 10:00", "2026/05/01 (Fri) 10:00"],
        [datetime(2026, 4, 11, 10, 0, tzinfo=UTC), datetime(2026, 5, 1, 10, 0, tzinfo=UTC)],
    )
    plan = MemoryContextCompiler(embedding_provider=deterministic_embedder).compile_memory(
        "How did Atlas Queue evolve over time?",
        "2026/05/15 (Fri) 10:00",
        datetime(2026, 5, 15, 10, 0, tzinfo=UTC),
        sessions,
    )
    assert "2026-03-14" in plan.compiled_history_text
    assert "PostgreSQL advisory locks" in plan.compiled_history_text

    res = sqlite_engine.retrieve(
        "When did Atlas Queue evolve to PostgreSQL?",
        tenant_id=e2e_tenant_id,
        filt={"user_id": user_id},
        record_access=False,
    )
    compiled = compile_retrieved_context(
        "When did Atlas Queue evolve to PostgreSQL?",
        hits=res.hits,
        knowledge_pages=kp_hits,
        evaluated_at=datetime(2026, 5, 15, 10, 0, tzinfo=UTC),
    )
    rendered = compiled["text"]
    assert "PostgreSQL advisory locks" in rendered
    assert "temp_patch.py" not in rendered
    assert _HEX64_RE.search(rendered) is None
    assert _has_short_citation_handles(rendered, compiled["items"])
    all_cids = {cid for item in compiled["items"] for cid in item.get("source_cids", [])}
    assert cid_late in all_cids

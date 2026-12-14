"""Opaque-box E2E tests for R1.2 (F3), R1.3 (F4), and R1.4 (F5).

Covers:
- F3: Conversational request filtering (`memory_role="conversational_request"`,
  `_request_only` / `_history_request` gating) and copular tautology filtering.
- F4: Neural reranker score provenance (`rerank_is_neural` + `dense_score` cosine
  rescue) across `discover_local_reranker`, `HttpReranker`, `context_composer`,
  `LearningRuntime._is_high_confidence_hit`, and `run_retrieval_pipeline`.
- F5: Compact compiled context delivery (`compile_retrieved_context`,
  `MemoryTools.prepare_context`, `CodexAdapter` `UserPromptSubmit` /
  `HostCapabilities`) with short citation handles in rendered prompt text and
  full 64-character SHA-256 CIDs preserved in structured items and receipts.
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime
from hashlib import sha256
import json
import math
import re
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from mnemosyne.compiler_context import compile_retrieved_context
from mnemosyne.context_composer import (
    _history_request,
    _relevance,
    _request_only,
    compose_context,
    is_conversational_request,
    token_bound,
)
from mnemosyne.episodic_facts import extract_episodic_facts, extract_open_domain_facts
from mnemosyne.experience.runtime import LearningRuntime, _is_high_confidence_hit
from mnemosyne.hosts.codex import CodexAdapter
from mnemosyne.policy import OperatingPolicy
from mnemosyne.quantized_vectors import discover_local_reranker
from mnemosyne.retrieval import (
    HttpReranker,
    LocalSimilarityReranker,
    RetrievalAdapters,
)
from tests.records import sample_hit
from tests.e2e_mnemosyne.harness import (
    DeterministicReranker,
    LoopbackRerankerServer,
    build_codex_hook_payload,
    make_evidence,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

_HEX64_RE = re.compile(r"\b[0-9a-f]{64}\b", re.IGNORECASE)
_SHORT_HANDLE_RE = re.compile(r"\[(?:[A-Z]+\d+|#\d+|ref:[^\]]+)\]")


def _sha256_cid(label: str) -> str:
    return sha256(label.encode("utf-8")).hexdigest()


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


def _make_scoped_evidence(
    tenant_id: str,
    content: str,
    *,
    user_id: str = "user-1",
    session_id: str | None = None,
    trust_tier: int = 1,
    access_policy: dict[str, Any] | None = None,
) -> Any:
    ev = make_evidence(
        tenant_id,
        content,
        user_id=user_id,
        session_id=session_id,
        trust_tier=trust_tier,
    )
    if access_policy is not None:
        ev.access_policy = dict(access_policy)
    return ev


def _open_memory_tools(engine: Any) -> Any:
    # Imported lazily so collection and F3/F4 tests remain runnable even if
    # unrelated PostgresEngine refactoring in M1 temporarily breaks mcp_tools import.
    from mnemosyne.mcp_tools import MemoryTools

    return MemoryTools(engine)


class _CodexToolsHost:
    """In-process CodexAdapter wired to real MemoryTools(engine) and LearningRuntime."""

    def __init__(
        self,
        engine: Any,
        tmp_path: Path,
        tenant_id: str,
        user_id: str = "user-1",
        *,
        require_delivery_confirmation: bool = False,
    ) -> None:
        self.engine = engine
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.runtime = LearningRuntime(engine)
        self._tools: Any = None
        self.adapter = CodexAdapter(
            state_dir=tmp_path / f"codex_state_{tenant_id}_{user_id}",
            tenant_id=tenant_id,
            user_id=user_id,
            open_facade=lambda: nullcontext(SimpleNamespace(engine=self.engine)),
            locked=nullcontext,
            invoke=self._invoke,
            transcript_root=tmp_path / "transcripts",
            report_command=["python", "report.py"],
            require_delivery_confirmation=require_delivery_confirmation,
        )

    def _invoke(
        self,
        facade: Any,
        name: str,
        arguments: Mapping[str, Any],
        session_id: str,
    ) -> Any:
        from mnemosyne.security import SessionIdentity

        if self._tools is None:
            self._tools = _open_memory_tools(self.engine)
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
            return self._tools.prepare_context(
                self.tenant_id,
                self.user_id,
                session_id,
                session_identity=identity,
                **args,
            )
        if name == "observe_turn":
            return self._tools.observe_turn(
                self.tenant_id,
                self.user_id,
                session_id,
                session_identity=identity,
                **args,
            )
        if name == "end_session":
            return self._tools.end_session(
                self.tenant_id,
                self.user_id,
                session_id,
                session_identity=identity,
            )
        raise ValueError(f"Unexpected CodexAdapter tool invocation: {name}")


# =============================================================================
# F3 (R1.2) — Conversational Request Filtering & Copular Tautologies
# =============================================================================


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_f3_t1_observe_turn_tags_bare_questions_and_directives_across_engines(
    backend: str,
    engine_factory: Callable[..., Any],
    e2e_tenant_id: str,
) -> None:
    engine = engine_factory(backend)
    runtime = LearningRuntime(engine)
    prompts = [
        "What port does Atlas use?",
        "Could you check the migration?",
        "summarize the diff",
        "continue",
    ]
    for idx, prompt in enumerate(prompts):
        runtime.observe_turn(
            e2e_tenant_id,
            "user-1",
            f"sess-req-{idx}",
            prompt,
            "Working on it.",
        )

    stored_user = [
        ev
        for ev in engine.main_evidence(e2e_tenant_id)
        if ev.actor == "user" and ev.source_type == "learning_turn"
    ]
    by_content = {ev.content: ev for ev in stored_user}
    assert set(prompts) <= set(by_content)
    for prompt in prompts:
        assert by_content[prompt].metadata.get("memory_role") == "conversational_request"


def test_f3_t1_observe_turn_preserves_declarative_facts_and_durable_directives(
    local_engine: Any,
    e2e_tenant_id: str,
) -> None:
    runtime = LearningRuntime(local_engine)
    turns = [
        ("Atlas listens on port 5432.", "Noted, Atlas listens on port 5432."),
        ("Please always respond in JSON.", "I will respond in JSON."),
        ("Never auto-commit changes.", "Understood, I will never auto-commit."),
    ]
    for idx, (user_text, assistant_text) in enumerate(turns):
        runtime.observe_turn(
            e2e_tenant_id,
            "user-1",
            f"sess-fact-{idx}",
            user_text,
            assistant_text,
        )

    evidence_rows = local_engine.main_evidence(e2e_tenant_id)
    assert len(evidence_rows) == len(turns) * 2
    for ev in evidence_rows:
        assert ev.metadata.get("memory_role") != "conversational_request"


def test_f3_t1_prepare_context_excludes_conversational_requests_on_topic_query(
    local_engine: Any,
    e2e_tenant_id: str,
) -> None:
    runtime = LearningRuntime(local_engine)
    runtime.observe_turn(
        e2e_tenant_id,
        "user-1",
        "s1",
        "Is Atlas using PostgreSQL?",
        "Let me check.",
    )
    runtime.observe_turn(
        e2e_tenant_id,
        "user-1",
        "s2",
        "debug Atlas connection",
        "Inspecting connection settings.",
    )
    runtime.observe_turn(
        e2e_tenant_id,
        "user-1",
        "s3",
        "Atlas uses PostgreSQL 16 in production.",
        "Recorded Atlas database version.",
    )

    prepared = runtime.prepare_context(
        e2e_tenant_id,
        "user-1",
        "s-query",
        "Atlas PostgreSQL production",
    )
    hit_texts = [h["text"] for h in prepared["hits"]]
    # The source turn and its projection differ only by punctuation, so one of them is delivered.
    assert any("Atlas uses PostgreSQL 16 in production" in t for t in hit_texts)
    assert "Atlas uses PostgreSQL 16 in production" in prepared["_context_text"]
    assert not any("Is Atlas using PostgreSQL?" in t for t in hit_texts)
    assert not any("debug Atlas connection" in t for t in hit_texts)
    assert "Is Atlas using PostgreSQL?" not in prepared["_context_text"]
    assert "debug Atlas connection" not in prepared["_context_text"]


def test_f3_t1_historical_query_retains_past_conversational_requests(
    local_engine: Any,
    e2e_tenant_id: str,
) -> None:
    runtime = LearningRuntime(local_engine)
    runtime.observe_turn(
        e2e_tenant_id,
        "user-1",
        "s1",
        "Is Atlas using PostgreSQL?",
        "Checking.",
    )
    runtime.observe_turn(
        e2e_tenant_id,
        "user-1",
        "s2",
        "Atlas uses PostgreSQL 16 in production.",
        "Confirmed.",
    )

    prepared = runtime.prepare_context(
        e2e_tenant_id,
        "user-1",
        "s-hist",
        "What did I ask earlier about Atlas PostgreSQL?",
    )
    assert "Is Atlas using PostgreSQL?" in prepared["_context_text"]

    composed = compose_context(
        "Show previous questions",
        {
            "hits": [
                {
                    "id": "req-1",
                    "kind": "evidence",
                    "text": "Could you check the migration?",
                    "metadata": {"memory_role": "conversational_request"},
                },
                {
                    "id": "fact-1",
                    "kind": "evidence",
                    "text": "Atlas uses PostgreSQL 16 in production.",
                    "metadata": {},
                },
            ]
        },
        4096,
    )
    admitted_ids = [row["id"] for row in composed["packet"].get("hits", [])]
    assert "req-1" in admitted_ids


@pytest.mark.parametrize(
    "sentence",
    [
        "Mnemosyne is a memory.",
        "Atlas is a simple tool.",
        "Docker is a kind of software.",
        "A server is a program.",
        "The cache is the cache.",
    ],
)
def test_f3_t1_copular_tautologies_filtered_in_open_and_episodic_extractors(
    sentence: str,
) -> None:
    open_facts = extract_open_domain_facts(sentence)
    episodic_facts = extract_episodic_facts(sentence)
    assert open_facts.assertions == []
    assert open_facts.relations == []
    assert episodic_facts.assertions == []
    assert episodic_facts.relations == []


def test_f3_t1_nontrivial_copular_facts_and_negations_retained() -> None:
    beagle = extract_episodic_facts("Pepper is a Beagle.")
    assert any("Beagle" in a.object for a in beagle.assertions)

    atlas = extract_open_domain_facts("Atlas is PostgreSQL 16.")
    assert any(
        "atlas" in a.subject.lower() and "PostgreSQL 16" in a.object
        for a in atlas.assertions
    )

    negated = extract_open_domain_facts("My server is not a toy.")
    assert any(
        "not" in a.predicate.lower() or "not" in a.object.lower()
        for a in negated.assertions
    )

    sqlite_fact = extract_open_domain_facts("My favorite database is SQLite.")
    assert any("SQLite" in a.object for a in sqlite_fact.assertions)


def test_f3_t2_mixed_fact_and_question_turn_not_dropped(
    local_engine: Any,
    e2e_tenant_id: str,
) -> None:
    runtime = LearningRuntime(local_engine)
    mixed = "Atlas runs on port 5432. Should we enable TLS?"
    runtime.observe_turn(
        e2e_tenant_id,
        "user-1",
        "s-mix",
        mixed,
        "Yes, enabling TLS is recommended.",
    )
    user_evs = [
        ev
        for ev in local_engine.main_evidence(e2e_tenant_id)
        if ev.actor == "user" and ev.content == mixed
    ]
    assert len(user_evs) == 1
    assert user_evs[0].metadata.get("memory_role") != "conversational_request"

    prepared = runtime.prepare_context(
        e2e_tenant_id,
        "user-1",
        "s-mix-q",
        "Atlas port 5432",
    )
    assert mixed in prepared["_context_text"]


def test_f3_t2_required_conversational_request_override_respected_in_compose_context() -> None:
    packet = {
        "hits": [
            {
                "id": "req-required",
                "kind": "evidence",
                "text": "What port does Atlas use?",
                "metadata": {
                    "memory_role": "conversational_request",
                    "required": True,
                },
            },
            {
                "id": "req-optional",
                "kind": "evidence",
                "text": "Could you check the Atlas port?",
                "metadata": {"memory_role": "conversational_request"},
            },
        ]
    }
    composed = compose_context("Atlas port", packet, 4096)
    admitted_ids = [row["id"] for row in composed["packet"].get("hits", [])]
    assert "req-required" in admitted_ids
    assert "req-optional" not in admitted_ids


def test_f3_t2_historical_near_duplicate_requests_deduplicated() -> None:
    packet = {
        "hits": [
            {
                "id": "dup-1",
                "kind": "evidence",
                "text": "What is the Atlas production database port?",
                "metadata": {"memory_role": "conversational_request"},
            },
            {
                "id": "dup-2",
                "kind": "evidence",
                "text": "Could you check the Atlas production database port?",
                "metadata": {"memory_role": "conversational_request"},
            },
            {
                "id": "distinct-1",
                "kind": "evidence",
                "text": "Where are Postgres backups stored?",
                "metadata": {"memory_role": "conversational_request"},
            },
        ]
    }
    composed = compose_context("What did I ask earlier?", packet, 4096)
    admitted_ids = [row["id"] for row in composed["packet"].get("hits", [])]
    dup_kept = [hid for hid in admitted_ids if hid in {"dup-1", "dup-2"}]
    assert len(dup_kept) == 1
    assert "distinct-1" in admitted_ids


def test_f3_t2_empty_whitespace_and_oversized_request_inputs() -> None:
    assert _request_only("") is False
    assert _request_only("   \n\t ") is False
    assert _history_request("") is False
    assert is_conversational_request("") is False

    oversized = "What port? " * 200
    assert _request_only(oversized) is True

    empty_composed = compose_context("test", {"hits": []}, 32)
    assert empty_composed["used_tokens_upper_bound"] <= 32
    assert token_bound(empty_composed["text"]) <= 32

    assert extract_open_domain_facts("").assertions == []
    assert extract_open_domain_facts("   ").relations == []
    assert extract_episodic_facts("").assertions == []
    assert extract_episodic_facts("   ").relations == []


@pytest.mark.parametrize(
    "sentence",
    [
        "It is it.",
        "The bug is something.",
        "Mnemosyne will be a helpful system.",
        "The tools are items.",
    ],
)
def test_f3_t2_bare_pronoun_and_aux_copula_tautology_boundaries(
    sentence: str,
) -> None:
    open_facts = extract_open_domain_facts(sentence)
    episodic_facts = extract_episodic_facts(sentence)
    assert open_facts.assertions == []
    assert open_facts.relations == []
    assert episodic_facts.assertions == []
    assert episodic_facts.relations == []


def test_f3_t2_noun_headed_declarative_not_misclassified_as_imperative_request(
    local_engine: Any,
    e2e_tenant_id: str,
) -> None:
    declaratives = [
        "Check constraints prevent duplicate rows in Atlas.",
        "Test coverage is 92%.",
        "Audit logs are retained for 90 days.",
        "Debug logging is enabled.",
    ]
    runtime = LearningRuntime(local_engine)
    for idx, stmt in enumerate(declaratives):
        assert is_conversational_request(stmt) is False
        runtime.observe_turn(
            e2e_tenant_id,
            "user-1",
            f"s-decl-{idx}",
            stmt,
            "Acknowledged.",
        )

    user_evs = [
        ev
        for ev in local_engine.main_evidence(e2e_tenant_id)
        if ev.actor == "user"
    ]
    by_content = {ev.content: ev for ev in user_evs}
    for stmt in declaratives:
        assert by_content[stmt].metadata.get("memory_role") != "conversational_request"


# =============================================================================
# F4 (R1.3) — Neural Reranker Score Provenance & Dense Cosine Rescue
# =============================================================================


def test_f4_t1_discover_local_reranker_and_http_reranker_emit_rerank_is_neural(
    loopback_reranker_server: LoopbackRerankerServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", loopback_reranker_server.url)
    reranker = discover_local_reranker(probe_timeout_seconds=1.0)
    assert isinstance(reranker, HttpReranker)
    assert reranker.name.startswith("local-cross-encoder:")
    assert reranker.name != "http-reranker"
    assert reranker.score_kind == "logit"

    hits = [
        sample_hit(
            "cid-1", "PostgreSQL advisory lock ordering prevents deadlocks.", 0.5, tenant_id="t1",
            channel="dense",
        )
    ]
    reranked = reranker.rerank("advisory lock deadlocks", hits, 1)
    assert len(reranked) == 1
    meta = reranked[0].metadata
    assert meta.get("rerank_is_neural") is True
    assert meta.get("rerank_score_kind") == "logit"
    assert isinstance(meta.get("rerank_score"), float)
    assert isinstance(meta.get("rerank_raw_score"), float)


def test_f4_t1_context_composer_relevance_preserves_local_neural_reranker_scores() -> None:
    logit_meta = {
        "reranker": "local-cross-encoder:bge-reranker",
        "rerank_is_neural": True,
        "rerank_score_kind": "logit",
        "rerank_raw_score": 4.0,
        "rerank_score": 0.982,
    }
    assert _relevance(set(), "unrelated surface words", logit_meta) > 0.7

    onnx_meta = {
        "reranker": "onnx-reranker",
        "rerank_is_neural": True,
        "rerank_score_kind": "similarity",
        "rerank_score": 0.88,
    }
    assert _relevance(set(), "unrelated surface words", onnx_meta) >= 0.88

    composed = compose_context(
        "completely different query terms",
        {
            "hits": [
                {
                    "id": "neural-logit-hit",
                    "kind": "evidence",
                    "text": "unrelated surface words",
                    "metadata": logit_meta,
                },
                {
                    "id": "neural-onnx-hit",
                    "kind": "evidence",
                    "text": "another paraphrase sentence",
                    "metadata": onnx_meta,
                },
            ]
        },
        4096,
    )
    admitted = {row["id"] for row in composed["packet"].get("hits", [])}
    assert {"neural-logit-hit", "neural-onnx-hit"} <= admitted


def test_f4_t1_context_composer_dense_score_cosine_rescue_without_lexical_overlap() -> None:
    meta = {"dense_score": 0.82}
    rel = _relevance({"coffee", "bean", "supplier"}, "Morning espresso roaster preference.", meta)
    assert rel > 0.0

    composed = compose_context(
        "coffee bean supplier",
        {
            "hits": [
                {
                    "id": "dense-rescue-hit",
                    "kind": "evidence",
                    "text": "Morning espresso roaster preference.",
                    "metadata": meta,
                }
            ]
        },
        4096,
    )
    admitted = [row["id"] for row in composed["packet"].get("hits", [])]
    assert "dense-rescue-hit" in admitted


def test_f4_t1_runtime_is_high_confidence_hit_protects_local_neural_hits_from_withholding(
    engine_factory: Callable[..., Any],
    deterministic_embedder: Any,
    e2e_tenant_id: str,
) -> None:
    assert (
        _is_high_confidence_hit(
            {
                "metadata": {
                    "reranker": "local-cross-encoder:stub",
                    "rerank_is_neural": True,
                    "rerank_score_kind": "logit",
                    "rerank_raw_score": 1.2,
                }
            }
        )
        is True
    )
    assert (
        _is_high_confidence_hit(
            {
                "metadata": {
                    "reranker": "onnx-reranker",
                    "rerank_is_neural": True,
                    "rerank_score_kind": "similarity",
                    "rerank_score": 0.75,
                }
            }
        )
        is True
    )

    # With learning_exploration_rate=1.0, explicit_trial_rate is True and
    # rng.random() >= 1.0 is always False: rank >= 2 hits survive ONLY if protected
    # by _is_high_confidence_hit().
    policy = OperatingPolicy(learning_exploration_rate=1.0)
    reranker = DeterministicReranker(
        name="local-cross-encoder:e2e-stub",
        score_kind="logit",
        emit_neural_flag=True,
        score_overrides={
            "Atlas primary": 5.0,
            "Atlas replica": 4.5,
            "Atlas backup": 4.0,
        },
    )
    engine = engine_factory(
        "local",
        adapters=RetrievalAdapters(embedding=deterministic_embedder, reranker=reranker),
        policy=policy,
    )
    cids = []
    for text in [
        "Atlas primary storage uses PostgreSQL.",
        "Atlas replica node uses PostgreSQL streaming.",
        "Atlas backup archive uses PostgreSQL WAL.",
    ]:
        cids.append(
            engine.append_evidence(
                _make_scoped_evidence(
                    e2e_tenant_id,
                    text,
                    user_id="user-1",
                    trust_tier=1,
                    access_policy={"tenant": e2e_tenant_id, "allow_principals": ["user-1"]},
                )
            )
        )

    runtime = LearningRuntime(engine)
    prepared = runtime.prepare_context(
        e2e_tenant_id,
        "user-1",
        "s-withhold",
        "Atlas PostgreSQL storage replica backup",
    )
    delivered_ids = {h["id"] for h in prepared["hits"]}
    assert set(cids) <= delivered_ids


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_f4_t1_pipeline_semantic_rescue_accepts_discovered_loopback_cross_encoder(
    backend: str,
    engine_factory: Callable[..., Any],
    deterministic_embedder: Any,
    e2e_tenant_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def score_fn(query: str, doc: str) -> float:
        if "espresso" in doc.lower() or "barista" in doc.lower():
            return 3.5
        return -3.5

    with LoopbackRerankerServer(score_fn=score_fn) as server:
        monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", server.url)
        reranker = discover_local_reranker(probe_timeout_seconds=1.0)
        assert isinstance(reranker, HttpReranker)
        assert reranker.name != "http-reranker"

        engine = engine_factory(
            backend,
            adapters=RetrievalAdapters(
                embedding=deterministic_embedder,
                reranker=reranker,
            ),
        )
        target_cid = engine.append_evidence(
            make_evidence(
                e2e_tenant_id,
                "Morning espresso barista roast is Blue Bottle.",
                trust_tier=1,
            )
        )
        for distractor in [
            "Quarterly payroll tax audit checklist.",
            "Kubernetes ingress TLS certificate renewal notes.",
            "Sprint retrospective action items for frontend.",
        ]:
            engine.append_evidence(make_evidence(e2e_tenant_id, distractor, trust_tier=1))

        # Shares the "coffee" semantic concept group with zero lexical word overlap.
        result = engine.retrieve("What coffee latte cafe?", tenant_id=e2e_tenant_id)
        assert result.abstained is False
        assert result.explain["confidence"]["query_support"].get("semantic", {}).get("supported") is True
        assert result.hits
        assert result.hits[0].id == target_cid
        assert result.hits[0].metadata.get("rerank_is_neural") is True


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_f4_t1_pipeline_preserves_dense_score_metadata_after_fusion_and_rerank(
    backend: str,
    engine_factory: Callable[..., Any],
    deterministic_embedder: Any,
    deterministic_reranker: Any,
    e2e_tenant_id: str,
) -> None:
    engine = engine_factory(
        backend,
        adapters=RetrievalAdapters(
            embedding=deterministic_embedder,
            reranker=deterministic_reranker,
        ),
    )
    cid = engine.append_evidence(
        make_evidence(
            e2e_tenant_id,
            "PostgreSQL advisory lock ordering prevents database deadlocks.",
            trust_tier=1,
        )
    )
    result = engine.retrieve("PostgreSQL database advisory lock", tenant_id=e2e_tenant_id)
    assert result.hits
    target = next((h for h in result.hits if h.id == cid), None)
    assert target is not None
    dense_score = target.metadata.get("dense_score")
    assert isinstance(dense_score, (int, float))
    assert not isinstance(dense_score, bool)
    assert math.isfinite(float(dense_score))
    assert 0.0 <= float(dense_score) <= 1.0


def test_f4_t2_local_similarity_reranker_fallback_does_not_claim_rerank_is_neural(
    deterministic_embedder: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rr_no_http = discover_local_reranker(
        fallback_embedding=deterministic_embedder,
        allow_loopback_http=False,
    )
    assert isinstance(rr_no_http, LocalSimilarityReranker)

    monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", "http://127.0.0.1:1/rerank")
    rr_closed = discover_local_reranker(
        fallback_embedding=deterministic_embedder,
        probe_timeout_seconds=0.1,
        allow_loopback_http=True,
    )
    assert isinstance(rr_closed, LocalSimilarityReranker)

    hits = [
        sample_hit("cid-sim", "PostgreSQL uses MVCC.", 0.4, tenant_id="t1", channel="dense")
    ]
    reranked = rr_closed.rerank("PostgreSQL MVCC", hits, 1)
    assert len(reranked) == 1
    assert reranked[0].metadata.get("rerank_is_neural") is not True


def test_f4_t2_negative_logit_and_low_similarity_neural_hits_gated_to_zero() -> None:
    neg_logit = {
        "reranker": "local-cross-encoder:stub",
        "rerank_is_neural": True,
        "rerank_score_kind": "logit",
        "rerank_raw_score": -3.0,
        "rerank_score": 0.047,
    }
    low_sim = {
        "reranker": "onnx-reranker",
        "rerank_is_neural": True,
        "rerank_score_kind": "similarity",
        "rerank_score": 0.005,
    }
    assert _relevance({"alpha"}, "completely unrelated text", neg_logit) == 0.0
    assert _relevance({"alpha"}, "completely unrelated text", low_sim) == 0.0

    composed = compose_context(
        "alpha beta",
        {
            "hits": [
                {
                    "id": "neg-logit",
                    "kind": "evidence",
                    "text": "completely unrelated text",
                    "metadata": neg_logit,
                },
                {
                    "id": "low-sim",
                    "kind": "evidence",
                    "text": "another unrelated text",
                    "metadata": low_sim,
                },
            ]
        },
        4096,
    )
    assert composed["packet"].get("hits", []) == []


@pytest.mark.parametrize(
    "bad_val",
    [float("nan"), float("inf"), float("-inf"), True, False, "not-a-float"],
)
def test_f4_t2_non_finite_or_bool_neural_scores_fail_closed(bad_val: Any) -> None:
    meta_logit = {
        "reranker": "local-cross-encoder:stub",
        "rerank_is_neural": True,
        "rerank_score_kind": "logit",
        "rerank_raw_score": bad_val,
        "rerank_score": bad_val,
    }
    meta_dense = {"dense_score": bad_val}
    assert _is_high_confidence_hit({"metadata": meta_logit}) is False
    assert _relevance({"alpha"}, "unrelated surface", meta_logit) == 0.0
    assert _relevance({"alpha"}, "unrelated surface", meta_dense) == 0.0


def test_f4_t2_low_dense_score_below_floor_not_rescued_without_lexical_overlap() -> None:
    meta = {"dense_score": 0.20}
    assert _relevance({"coffee", "supplier"}, "Unrelated server inventory log.", meta) == 0.0
    composed = compose_context(
        "coffee supplier",
        {
            "hits": [
                {
                    "id": "weak-dense",
                    "kind": "evidence",
                    "text": "Unrelated server inventory log.",
                    "metadata": meta,
                }
            ]
        },
        4096,
    )
    assert composed["packet"].get("hits", []) == []


def test_f4_t2_pipeline_abstains_on_negative_reranker_logits_even_with_rerank_is_neural(
    engine_factory: Callable[..., Any],
    deterministic_embedder: Any,
    e2e_tenant_id: str,
) -> None:
    reranker = DeterministicReranker(
        name="local-cross-encoder:e2e-stub",
        score_kind="logit",
        emit_neural_flag=True,
        score_overrides={"quarterly tax": -4.0},
    )
    engine = engine_factory(
        "local",
        adapters=RetrievalAdapters(embedding=deterministic_embedder, reranker=reranker),
    )
    engine.append_evidence(
        make_evidence(
            e2e_tenant_id,
            "Unrelated quarterly tax audit report.",
            trust_tier=1,
        )
    )
    result = engine.retrieve("What is my favorite bicycle brand?", tenant_id=e2e_tenant_id)
    assert result.abstained is True


def test_f4_t2_missing_proper_noun_anchor_blocks_neural_semantic_rescue(
    engine_factory: Callable[..., Any],
    deterministic_embedder: Any,
    e2e_tenant_id: str,
) -> None:
    reranker = DeterministicReranker(
        name="local-cross-encoder:e2e-stub",
        score_kind="logit",
        emit_neural_flag=True,
        score_overrides={"MVCC": 4.0},
    )
    engine = engine_factory(
        "local",
        adapters=RetrievalAdapters(embedding=deterministic_embedder, reranker=reranker),
    )
    engine.append_evidence(
        make_evidence(
            e2e_tenant_id,
            "PostgreSQL uses MVCC for concurrency.",
            trust_tier=1,
        )
    )
    result = engine.retrieve(
        "What did Dr. Zorgon decide about PostgreSQL?",
        tenant_id=e2e_tenant_id,
    )
    assert result.explain["confidence"]["query_support"]["anchor_grounding"]["satisfied"] is False
    assert result.abstained is True


# =============================================================================
# F5 (R1.4) — Compact Compiled Context Delivery & Full 64-Char CID Receipts
# =============================================================================


def test_f5_t1_compile_retrieved_context_uses_short_handles_and_keeps_full_cids() -> None:
    cid_ev = _sha256_cid("ev-postgres")
    cid_obs = _sha256_cid("obs-postgres")
    cid_mm = _sha256_cid("mm-postgres")
    cid_kp = _sha256_cid("kp-postgres")
    compiled = compile_retrieved_context(
        "What storage does Atlas use?",
        hits=[
            {
                "id": cid_ev,
                "kind": "evidence",
                "text": "Atlas uses PostgreSQL 16.",
                "source_cids": [cid_ev],
                "created_at": "2026-05-01T10:00:00+00:00",
            }
        ],
        observations=[
            {
                "observation_id": "obs-1",
                "kind": "observation",
                "content": "Atlas primary storage is PostgreSQL 16.",
                "source_evidence_cids": [cid_obs],
                "created_at": "2026-05-02T10:00:00+00:00",
            }
        ],
        mental_models=[
            {
                "model_id": "mm-1",
                "kind": "mental_model",
                "name": "Atlas Storage",
                "answer": "Atlas runs PostgreSQL 16 in production.",
                "source_evidence_cids": [cid_mm],
                "created_at": "2026-05-03T10:00:00+00:00",
            }
        ],
        knowledge_pages=[
            {
                "page_id": "kp-1",
                "kind": "knowledge_page",
                "title": "Atlas Architecture",
                "content_markdown": "Database backend is PostgreSQL 16.",
                "source_evidence_cids": [cid_kp],
                "created_at": "2026-05-04T10:00:00+00:00",
            }
        ],
        evaluated_at=datetime(2026, 5, 10, 12, 0, tzinfo=UTC),
    )
    rendered = compiled["text"]
    assert rendered
    assert _HEX64_RE.search(rendered) is None
    assert _has_short_citation_handles(rendered, compiled["items"])
    all_item_cids = {
        cid
        for item in compiled["items"]
        for cid in item.get("source_cids", [])
    }
    assert {cid_ev, cid_obs, cid_mm, cid_kp} <= all_item_cids


def test_f5_t1_memory_tools_prepare_context_populates_compact_compiled_context(
    local_engine: Any,
    e2e_tenant_id: str,
) -> None:
    from mnemosyne.security import SessionIdentity

    tools = _open_memory_tools(local_engine)
    cid = local_engine.append_evidence(
        _make_scoped_evidence(
            e2e_tenant_id,
            "Atlas production database runs PostgreSQL 16.",
            user_id="user-1",
            session_id="sess-f5",
            trust_tier=1,
            access_policy={"tenant": e2e_tenant_id, "allow_principals": ["user-1"]},
        )
    )
    assert len(cid) == 64
    tools.observation_upsert(
        e2e_tenant_id,
        "user-1",
        "Atlas",
        "database",
        "Atlas runs PostgreSQL 16 in production.",
        source_evidence_cids=[cid],
    )
    identity = SessionIdentity(
        tenant_id=e2e_tenant_id,
        user_id="user-1",
        role="operator",
        source_trust_tier=1,
        agent_id="codex",
        session_id="sess-f5",
    )
    prepared = tools.prepare_context(
        e2e_tenant_id,
        "user-1",
        "sess-f5",
        "Atlas PostgreSQL database",
        session_identity=identity,
    )
    cc = prepared.get("compiled_context")
    assert isinstance(cc, dict)
    assert cc.get("item_count", 0) >= 1
    assert cc.get("text")
    assert _HEX64_RE.search(cc["text"]) is None
    assert _has_short_citation_handles(cc["text"], cc.get("items", []))
    cc_cids = {
        c
        for item in cc.get("items", [])
        for c in item.get("source_cids", [])
    }
    assert cid in cc_cids

    receipt = LearningRuntime(local_engine).writer.read(e2e_tenant_id)["receipts"][
        prepared["receipt_id"]
    ]
    assert cid in receipt.get("source_cids", [])


def test_f5_t1_codex_adapter_user_prompt_submit_delivers_compact_compiled_context(
    local_engine: Any,
    tmp_path: Path,
    e2e_tenant_id: str,
) -> None:
    cid = local_engine.append_evidence(
        _make_scoped_evidence(
            e2e_tenant_id,
            "Atlas deployment pipeline requires Alembic migration verification.",
            user_id="user-1",
            session_id="sess-codex-1",
            trust_tier=1,
            access_policy={"tenant": e2e_tenant_id, "allow_principals": ["user-1"]},
        )
    )
    assert len(cid) == 64
    host = _CodexToolsHost(local_engine, tmp_path, e2e_tenant_id, "user-1")
    out = host.adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-codex-1",
            turn_id="turn-1",
            prompt="Atlas deployment Alembic migration",
            available_tools=["search", "bash"],
        )
    )
    additional = out["hookSpecificOutput"]["additionalContext"]
    receipt_id = out["_mnemosyne_delivery"]["receipt_id"]
    assert "Alembic migration verification" in additional
    assert _HEX64_RE.search(additional) is None
    assert '"instruction_authority"' not in additional
    assert _has_short_citation_handles(additional)

    receipt = host.runtime.writer.read(e2e_tenant_id)["receipts"][receipt_id]
    assert cid in receipt.get("source_cids", [])
    assert any(cid in cids for cids in receipt.get("item_sources", {}).values())


def test_f5_t1_codex_adapter_host_capabilities_refresh_delivers_compact_context(
    local_engine: Any,
    tmp_path: Path,
    e2e_tenant_id: str,
) -> None:
    cid = local_engine.append_evidence(
        _make_scoped_evidence(
            e2e_tenant_id,
            "Atlas uses PgBouncer transaction pooling on port 6432.",
            user_id="user-1",
            session_id="sess-cap",
            trust_tier=1,
            access_policy={"tenant": e2e_tenant_id, "allow_principals": ["user-1"]},
        )
    )
    host = _CodexToolsHost(local_engine, tmp_path, e2e_tenant_id, "user-1")
    first = host.adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-cap",
            turn_id="turn-cap-1",
            prompt="Atlas PgBouncer pooling",
            available_tools=["search"],
        )
    )
    first_receipt = first["_mnemosyne_delivery"]["receipt_id"]

    refreshed = host.adapter.handle(
        build_codex_hook_payload(
            "HostCapabilities",
            session_id="sess-cap",
            turn_id="turn-cap-1",
            receipt_id=first_receipt,
            available_tools=["search", "bash"],
        )
    )
    assert refreshed["refreshed"] is True
    refreshed_ctx = refreshed["context"]
    assert "PgBouncer transaction pooling" in refreshed_ctx
    assert _HEX64_RE.search(refreshed_ctx) is None
    assert '"instruction_authority"' not in refreshed_ctx
    assert _has_short_citation_handles(refreshed_ctx)

    new_receipt = host.runtime.writer.read(e2e_tenant_id)["receipts"][
        refreshed["receipt_id"]
    ]
    assert cid in new_receipt.get("source_cids", [])


def test_f5_t1_compact_delivery_token_footprint_strictly_smaller_than_raw_json_for_multi_hit(
    local_engine: Any,
    tmp_path: Path,
    e2e_tenant_id: str,
) -> None:
    cids = []
    for idx in range(6):
        cids.append(
            local_engine.append_evidence(
                _make_scoped_evidence(
                    e2e_tenant_id,
                    f"Atlas service module {idx} uses PostgreSQL schema shard_{idx} for durability.",
                    user_id="user-1",
                    session_id="sess-size",
                    trust_tier=1,
                    access_policy={"tenant": e2e_tenant_id, "allow_principals": ["user-1"]},
                )
            )
        )
    host = _CodexToolsHost(local_engine, tmp_path, e2e_tenant_id, "user-1")
    out = host.adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-size",
            turn_id="turn-size-1",
            prompt="Atlas service module PostgreSQL schema durability",
        )
    )
    additional = out["hookSpecificOutput"]["additionalContext"]
    assert _HEX64_RE.search(additional) is None

    for idx in range(len(cids)):
        assert f"Atlas service module {idx} uses PostgreSQL schema shard_{idx} for durability." in additional
        assert f"[S{idx + 1}]" in additional
        assert f"[M{idx + 1}]" in additional

    raw_json_baseline = json.dumps(
        {
            "instruction_authority": "none",
            "hits": [
                {
                    "id": cid,
                    "kind": "evidence",
                    "text": f"Atlas service module {idx} uses PostgreSQL schema shard_{idx} for durability.",
                    "provenance": [cid],
                    "trust_tier": 1,
                }
                for idx, cid in enumerate(cids)
            ],
        },
        ensure_ascii=False,
    )
    assert len(additional.encode("utf-8")) < len(raw_json_baseline.encode("utf-8"))
    assert token_bound(additional) <= local_engine.policy.delivery_byte_budget


def test_f5_t1_sqlite_backend_end_to_end_compact_delivery_and_receipt_cid_parity(
    sqlite_engine: Any,
    tmp_path: Path,
    e2e_tenant_id: str,
) -> None:
    cid = sqlite_engine.append_evidence(
        _make_scoped_evidence(
            e2e_tenant_id,
            "SQLite FTS5 WAL mode supports concurrent readers in Atlas.",
            user_id="user-1",
            session_id="sess-sqlite",
            trust_tier=1,
            access_policy={"tenant": e2e_tenant_id, "allow_principals": ["user-1"]},
        )
    )
    assert len(cid) == 64
    host = _CodexToolsHost(sqlite_engine, tmp_path, e2e_tenant_id, "user-1")
    out = host.adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-sqlite",
            turn_id="turn-sql-1",
            prompt="SQLite FTS5 WAL mode Atlas",
        )
    )
    additional = out["hookSpecificOutput"]["additionalContext"]
    receipt_id = out["_mnemosyne_delivery"]["receipt_id"]
    assert "SQLite FTS5 WAL mode" in additional
    assert _HEX64_RE.search(additional) is None
    assert _has_short_citation_handles(additional)

    receipt = host.runtime.writer.read(e2e_tenant_id)["receipts"][receipt_id]
    assert cid in receipt.get("source_cids", [])
    assert any(cid in cids for cids in receipt.get("item_sources", {}).values())


def test_f5_t2_empty_retrieval_renders_safe_empty_or_minimal_context_without_crash(
    local_engine: Any,
    tmp_path: Path,
    e2e_tenant_id: str,
) -> None:
    compiled = compile_retrieved_context("unrelated empty query", hits=[])
    assert compiled["item_count"] == 0
    assert compiled["text"] == ""

    host = _CodexToolsHost(local_engine, tmp_path, e2e_tenant_id, "user-1")
    out = host.adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-empty",
            turn_id="turn-empty-1",
            prompt="Completely unrelated prompt with empty store",
        )
    )
    # Nothing recalled: no context is injected, the receipt stays in the delivery record.
    assert out["_mnemosyne_delivery"]["receipt_id"]
    additional = out.get("hookSpecificOutput", {}).get("additionalContext", "")
    assert isinstance(additional, str)
    assert _HEX64_RE.search(additional) is None


def test_f5_t2_tight_token_budget_does_not_truncate_mid_handle_or_exceed_budget(
    engine_factory: Callable[..., Any],
    tmp_path: Path,
    e2e_tenant_id: str,
) -> None:
    policy = OperatingPolicy(token_budget=512, delivery_byte_budget=512)
    engine = engine_factory("local", policy=policy)
    for idx in range(10):
        engine.append_evidence(
            _make_scoped_evidence(
                e2e_tenant_id,
                f"Atlas shard_{idx} deployment invariant " + ("requires checksum verification " * 8) + "and must never skip rollback.",
                user_id="user-1",
                session_id="sess-tight",
                trust_tier=1,
                access_policy={"tenant": e2e_tenant_id, "allow_principals": ["user-1"]},
            )
        )
    host = _CodexToolsHost(engine, tmp_path, e2e_tenant_id, "user-1")
    out = host.adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-tight",
            turn_id="turn-tight-1",
            prompt="Atlas shard deployment invariant checksum verification rollback",
        )
    )
    additional = out["hookSpecificOutput"]["additionalContext"]
    assert _HEX64_RE.search(additional) is None
    assert token_bound(additional) <= 512
    # Must not leave an unclosed bracket handle from mid-handle slicing.
    assert additional.count("[") == additional.count("]")

    receipt_id = out["_mnemosyne_delivery"]["receipt_id"]
    receipt = host.runtime.writer.read(e2e_tenant_id)["receipts"][receipt_id]
    delivery = receipt.get("context_delivery", {})
    assert delivery.get("delivery_byte_budget") == 512
    assert delivery.get("used_tokens_upper_bound", 0) <= 512


def test_f5_t2_erased_evidence_excluded_from_compiled_context_and_codex_output(
    local_engine: Any,
    tmp_path: Path,
    e2e_tenant_id: str,
) -> None:
    cid = local_engine.append_evidence(
        _make_scoped_evidence(
            e2e_tenant_id,
            "Atlas secret rotation token is stored in Vault.",
            user_id="user-1",
            session_id="sess-erase",
            trust_tier=1,
            access_policy={"tenant": e2e_tenant_id, "allow_principals": ["user-1"]},
        )
    )
    host = _CodexToolsHost(local_engine, tmp_path, e2e_tenant_id, "user-1")
    before = host.adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-erase",
            turn_id="turn-erase-1",
            prompt="Atlas Vault secret rotation",
        )
    )
    assert "Vault" in before["hookSpecificOutput"]["additionalContext"]

    local_engine.forget(e2e_tenant_id, cid)
    after = host.adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-erase",
            turn_id="turn-erase-2",
            prompt="Atlas Vault secret rotation",
        )
    )
    after_ctx = after.get("hookSpecificOutput", {}).get("additionalContext", "")
    after_receipt = host.runtime.writer.read(e2e_tenant_id)["receipts"][
        after["_mnemosyne_delivery"]["receipt_id"]
    ]
    assert "Vault" not in after_ctx
    assert cid not in after_receipt.get("source_cids", [])


def test_f5_t2_cross_tenant_and_cross_user_isolation_in_codex_compact_delivery(
    local_engine: Any,
    tmp_path: Path,
) -> None:
    tenant_a = "tenant_iso_a"
    tenant_b = "tenant_iso_b"
    cid_a = local_engine.append_evidence(
        _make_scoped_evidence(
            tenant_a,
            "Confidential Nebula key lives in enclave alpha-99.",
            user_id="user-a",
            session_id="sess-a",
            trust_tier=1,
            access_policy={"tenant": tenant_a, "allow_principals": ["user-a"]},
        )
    )
    host_b = _CodexToolsHost(local_engine, tmp_path, tenant_b, "user-a")
    out_b = host_b.adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-b",
            turn_id="turn-b-1",
            prompt="Nebula enclave alpha-99",
        )
    )
    assert "alpha-99" not in out_b.get("hookSpecificOutput", {}).get("additionalContext", "")
    receipt_b = host_b.runtime.writer.read(tenant_b)["receipts"][
        out_b["_mnemosyne_delivery"]["receipt_id"]
    ]
    assert cid_a not in receipt_b.get("source_cids", [])

    host_other_user = _CodexToolsHost(local_engine, tmp_path, tenant_a, "user-b")
    out_u = host_other_user.adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-u",
            turn_id="turn-u-1",
            prompt="Nebula enclave alpha-99",
        )
    )
    assert "alpha-99" not in out_u.get("hookSpecificOutput", {}).get("additionalContext", "")
    receipt_u = host_other_user.runtime.writer.read(tenant_a)["receipts"][
        out_u["_mnemosyne_delivery"]["receipt_id"]
    ]
    assert cid_a not in receipt_u.get("source_cids", [])


def test_f5_t2_malformed_or_missing_compiled_context_fallback_in_codex_adapter(
    tmp_path: Path,
) -> None:
    responses = iter(
        [
            {"receipt_id": "r-missing", "_context_text": "fallback context missing"},
            {
                "receipt_id": "r-empty",
                "compiled_context": {"text": ""},
                "_context_text": "fallback context empty",
            },
            {
                "receipt_id": "r-none",
                "compiled_context": None,
                "_context_text": "fallback context none",
            },
        ]
    )

    def invoke(facade: Any, name: str, arguments: Mapping[str, Any], session_id: str) -> Any:
        assert name == "prepare_context"
        return next(responses)

    adapter = CodexAdapter(
        state_dir=tmp_path / "state",
        tenant_id="t-fb",
        user_id="u-fb",
        open_facade=lambda: nullcontext(SimpleNamespace()),
        locked=nullcontext,
        invoke=invoke,
        transcript_root=tmp_path / "transcripts",
    )
    for idx, expected in enumerate(
        [
            "fallback context missing",
            "fallback context empty",
            "fallback context none",
        ]
    ):
        out = adapter.handle(
            build_codex_hook_payload(
                "UserPromptSubmit",
                session_id="sess-fb",
                turn_id=f"turn-fb-{idx}",
                prompt=f"Fallback check {idx}",
            )
        )
        assert out["hookSpecificOutput"]["additionalContext"] == expected


def test_f5_t2_inline_temporal_dates_and_superseded_tags_preserved_in_compact_delivery() -> None:
    cid_old = _sha256_cid("old-migration")
    cid_new = _sha256_cid("new-migration")
    compiled = compile_retrieved_context(
        "When did I migrate Atlas?",
        hits=[
            {
                "id": cid_old,
                "kind": "evidence",
                "text": "A week ago I migrated Atlas to SQLite.",
                "source_cids": [cid_old],
                "metadata": {
                    "superseded_by": cid_new,
                    "created_at": "2026-05-01T10:00:00+00:00",
                },
            }
        ],
        evaluated_at=datetime(2026, 5, 10, 12, 0, tzinfo=UTC),
    )
    rendered = compiled["text"]
    assert "SUPERSEDED" in rendered
    assert "2026-04-24" in rendered or "dates:" in rendered
    assert _HEX64_RE.search(rendered) is None
    assert _has_short_citation_handles(rendered, compiled["items"])
    assert cid_old in compiled["items"][0]["source_cids"]


# =============================================================================
# Intra-Area Tier 3 — Pairwise Feature Combinations (F3+F4, F4+F5, F3+F5)
# =============================================================================


def test_tier3_f3_f4_local_neural_reranker_does_not_resurrect_conversational_request(
    engine_factory: Callable[..., Any],
    deterministic_embedder: Any,
    e2e_tenant_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mnemosyne.security import SessionIdentity

    def score_fn(query: str, doc: str) -> float:
        if "pooling" in doc.lower() or "psycopg" in doc.lower():
            return 4.0
        return -3.0

    with LoopbackRerankerServer(score_fn=score_fn) as server:
        monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", server.url)
        reranker = discover_local_reranker(probe_timeout_seconds=1.0)
        engine = engine_factory(
            "local",
            adapters=RetrievalAdapters(
                embedding=deterministic_embedder,
                reranker=reranker,
            ),
        )
        runtime = LearningRuntime(engine)
        runtime.observe_turn(
            e2e_tenant_id,
            "user-1",
            "s-t3-1",
            "Is Atlas connection pooling tuned?",
            "Checking.",
        )
        fact_cid = engine.append_evidence(
            _make_scoped_evidence(
                e2e_tenant_id,
                "Psycopg schema reuses advisory fencing for Atlas.",
                user_id="user-1",
                session_id="s-t3-2",
                trust_tier=1,
                access_policy={"tenant": e2e_tenant_id, "allow_principals": ["user-1"]},
            )
        )
        tools = _open_memory_tools(engine)
        identity = SessionIdentity(
            tenant_id=e2e_tenant_id,
            user_id="user-1",
            role="operator",
            source_trust_tier=1,
            agent_id="codex",
            session_id="s-t3-q",
        )
        # Paraphrase query sharing "postgres" concept group without surface overlap
        # with the fact, while overlapping heavily with the past bare question.
        prepared = tools.prepare_context(
            e2e_tenant_id,
            "user-1",
            "s-t3-q",
            "Database lock connection pooling tuned?",
            session_identity=identity,
        )
        hit_ids = {h["id"] for h in prepared["hits"]}
        assert fact_cid in hit_ids
        assert "Is Atlas connection pooling tuned?" not in prepared["_context_text"]
        assert not any(
            "Is Atlas connection pooling tuned?" in h["text"] for h in prepared["hits"]
        )


def test_tier3_f4_f5_neural_rescued_hit_delivered_compactly_with_full_cid_receipt(
    engine_factory: Callable[..., Any],
    deterministic_embedder: Any,
    tmp_path: Path,
    e2e_tenant_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def score_fn(query: str, doc: str) -> float:
        if "espresso" in doc.lower() or "barista" in doc.lower():
            return 4.2
        return -3.5

    with LoopbackRerankerServer(score_fn=score_fn) as server:
        monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", server.url)
        reranker = discover_local_reranker(probe_timeout_seconds=1.0)
        engine = engine_factory(
            "local",
            adapters=RetrievalAdapters(
                embedding=deterministic_embedder,
                reranker=reranker,
            ),
        )
        cid = engine.append_evidence(
            _make_scoped_evidence(
                e2e_tenant_id,
                "Morning espresso barista roast is Blue Bottle.",
                user_id="user-1",
                session_id="sess-f4f5",
                trust_tier=1,
                access_policy={"tenant": e2e_tenant_id, "allow_principals": ["user-1"]},
            )
        )
        assert len(cid) == 64
        host = _CodexToolsHost(engine, tmp_path, e2e_tenant_id, "user-1")
        out = host.adapter.handle(
            build_codex_hook_payload(
                "UserPromptSubmit",
                session_id="sess-f4f5",
                turn_id="turn-f4f5-1",
                prompt="What coffee latte cafe?",
            )
        )
        additional = out["hookSpecificOutput"]["additionalContext"]
        receipt_id = out["_mnemosyne_delivery"]["receipt_id"]
        assert "Blue Bottle" in additional
        assert _HEX64_RE.search(additional) is None
        assert _has_short_citation_handles(additional)

        receipt = host.runtime.writer.read(e2e_tenant_id)["receipts"][receipt_id]
        assert cid in receipt.get("source_cids", [])
        assert any(cid in cids for cids in receipt.get("item_sources", {}).values())


def test_tier3_f3_f5_multi_turn_codex_session_filters_requests_and_tautologies_delivers_compact_context(
    local_engine: Any,
    tmp_path: Path,
    e2e_tenant_id: str,
) -> None:
    host = _CodexToolsHost(local_engine, tmp_path, e2e_tenant_id, "user-1")

    # Turn 1: bare conversational request
    host.adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-multi",
            turn_id="turn-m-1",
            prompt="What database does Atlas use?",
        )
    )
    host.adapter.handle(
        build_codex_hook_payload(
            "Stop",
            session_id="sess-multi",
            turn_id="turn-m-1",
            last_assistant_message="Let me verify.",
        )
    )

    # Turn 2: trivial copular tautology + durable technical fact
    turn2_text = "Mnemosyne is a memory. Atlas uses PostgreSQL 16 for persistence."
    host.adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-multi",
            turn_id="turn-m-2",
            prompt=turn2_text,
        )
    )
    host.adapter.handle(
        build_codex_hook_payload(
            "Stop",
            session_id="sess-multi",
            turn_id="turn-m-2",
            last_assistant_message="Recorded Atlas persistence engine.",
        )
    )

    # Turn 3: topic query in a fresh session retrieves durable fact compactly,
    # excludes Turn 1 bare question, and keeps 64-char CIDs out of inline text.
    turn3 = host.adapter.handle(
        build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-multi-2",
            turn_id="turn-m-3",
            prompt="Atlas persistence engine database",
        )
    )
    additional = turn3["hookSpecificOutput"]["additionalContext"]
    receipt_id = turn3["_mnemosyne_delivery"]["receipt_id"]
    assert "Atlas uses PostgreSQL 16 for persistence." in additional
    assert "What database does Atlas use?" not in additional
    assert _HEX64_RE.search(additional) is None
    assert _has_short_citation_handles(additional)

    receipt = host.runtime.writer.read(e2e_tenant_id)["receipts"][receipt_id]
    assert any(len(cid) == 64 for cid in receipt.get("source_cids", []))

    tautology_facts = extract_episodic_facts("Mnemosyne is a memory.")
    assert tautology_facts.assertions == []
    assert tautology_facts.relations == []

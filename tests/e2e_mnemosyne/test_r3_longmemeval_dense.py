"""Opaque-box E2E tests for R3.1 (F7) & R3.4 (F10): LongMemEval-S --mode dense pipeline & smoke runs."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import importlib.util
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from mnemosyne.compiler_context import (
    MemoryContextCompiler,
    resolve_inline_temporal_expressions,
    sanitize_sessions,
)
from mnemosyne.engine import LocalMemoryEngine
from tests.e2e_mnemosyne.harness import (
    LoopbackRerankerServer,
    build_longmemeval_dataset,
)


def _load_runner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    runner_path = (
        Path(__file__).resolve().parents[2]
        / "eval"
        / "longmemeval_s"
        / "run_bench_LongMemEval.py"
    )
    monkeypatch.syspath_prepend(str(runner_path.parent))
    spec = importlib.util.spec_from_file_location("e2e_longmemeval_runner", runner_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "HERE", tmp_path / "lme_here")
    monkeypatch.setattr(module, "EMBEDDER", None)
    monkeypatch.setattr(module, "READER_RULES", "")
    return module


def _evidence_turns_for(row: dict[str, Any]) -> set[tuple[str, int]]:
    found: set[tuple[str, int]] = set()
    for sid, sess in zip(
        row["haystack_session_ids"], row["haystack_sessions"], strict=True
    ):
        for idx, turn in enumerate(sess):
            if isinstance(turn, dict) and turn.get("has_answer") is True:
                found.add((sid, idx))
    return found


def _make_run_args(
    *,
    top_k: int = 4,
    mode: str = "dense",
    context: str = "sessions",
    no_cot: bool = False,
    dry_run: bool = False,
    reader: str = "stub-reader",
    judge: str = "stub-judge",
) -> argparse.Namespace:
    return argparse.Namespace(
        top_k=top_k,
        mode=mode,
        context=context,
        budgets=[4000],
        no_cot=no_cot,
        dry_run=dry_run,
        inference_provider="openrouter",
        reader=reader,
        judge=judge,
        reader_tokens=4000,
        reasoning_effort="none",
        codex_model=None,
        codex_reasoning_effort=None,
    )


def _stub_cache(
    monkeypatch: pytest.MonkeyPatch,
    runner: Any,
    embedder: Any,
    *,
    est_usd: float = 0.01,
    ensure_calls: list[list[str]] | None = None,
) -> SimpleNamespace:
    def _ensure(texts: list[str], **kwargs: Any) -> None:
        if ensure_calls is not None:
            ensure_calls.append(list(texts))

    cache = SimpleNamespace(
        model=getattr(embedder, "model", "deterministic-e2e-bge-small"),
        dims=getattr(embedder, "dims", 384),
        tokens=128,
        cost=est_usd,
        estimate_usd=lambda texts: (len(texts), est_usd),
        ensure=_ensure,
    )
    monkeypatch.setattr(runner, "open_cache", lambda *args, **kwargs: cache)
    monkeypatch.setattr(runner, "CachedProvider", lambda _cache: embedder)
    return cache


def _multi_session_state_update_row() -> dict[str, Any]:
    return {
        "question_id": "e2e_lme_state_001",
        "question_type": "knowledge-update",
        "question": "Which coffee roaster do I currently buy espresso beans from?",
        "question_date": "2026/05/15 (Fri) 10:00",
        "answer": "Blue Bottle Coffee",
        "answer_session_ids": ["sess_update_2"],
        "haystack_session_ids": ["sess_update_0", "sess_update_1", "sess_update_2"],
        "haystack_dates": [
            "2026/04/01 (Wed) 09:00",
            "2026/04/18 (Sat) 11:00",
            "2026/05/08 (Fri) 09:30",
        ],
        "haystack_sessions": [
            [
                {
                    "role": "user",
                    "content": "My favorite coffee roaster is Stumptown for morning espresso beans.",
                    "has_answer": False,
                },
                {
                    "role": "assistant",
                    "content": "Stumptown is a classic choice for espresso beans.",
                    "has_answer": False,
                },
            ],
            [
                {
                    "role": "user",
                    "content": "I moved my home office from Austin to Denver last week.",
                    "has_answer": False,
                },
                {
                    "role": "assistant",
                    "content": "Enjoy the new home office in Denver.",
                    "has_answer": False,
                },
            ],
            [
                {
                    "role": "user",
                    "content": "I switched my coffee roaster from Stumptown to Blue Bottle Coffee yesterday.",
                    "has_answer": True,
                },
                {
                    "role": "assistant",
                    "content": "Updated your espresso bean preference to Blue Bottle Coffee.",
                    "has_answer": False,
                },
            ],
        ],
    }


def _smoke_three_category_items() -> list[dict[str, Any]]:
    return [
        {
            "question_id": "e2e_smoke_ku_01",
            "question_type": "knowledge-update",
            "question": "Which coffee roaster do I currently buy espresso beans from?",
            "question_date": "2026/05/15 (Fri) 10:00",
            "answer": "Blue Bottle Coffee",
            "answer_session_ids": ["sess_ku_2"],
            "haystack_session_ids": ["sess_ku_1", "sess_ku_2"],
            "haystack_dates": [
                "2026/04/01 (Wed) 09:00",
                "2026/05/01 (Fri) 09:30",
            ],
            "haystack_sessions": [
                [
                    {
                        "role": "user",
                        "content": "I currently buy coffee beans from Stumptown.",
                        "has_answer": False,
                    },
                    {
                        "role": "assistant",
                        "content": "Noted Stumptown.",
                        "has_answer": False,
                    },
                ],
                [
                    {
                        "role": "user",
                        "content": "Today I switched my coffee roaster to Blue Bottle Coffee.",
                        "has_answer": True,
                    },
                    {
                        "role": "assistant",
                        "content": "Noted Blue Bottle Coffee.",
                        "has_answer": False,
                    },
                ],
            ],
        },
        {
            "question_id": "e2e_smoke_tr_02",
            "question_type": "temporal-reasoning",
            "question": "When did I renew my passport?",
            "question_date": "2026/05/15 (Fri) 10:00",
            "answer": "2026-04-24",
            "answer_session_ids": ["sess_tr_1"],
            "haystack_session_ids": ["sess_tr_0", "sess_tr_1"],
            "haystack_dates": [
                "2026/04/05 (Sun) 10:00",
                "2026/05/01 (Fri) 10:00",
            ],
            "haystack_sessions": [
                [
                    {
                        "role": "user",
                        "content": "I checked hotel prices for Lisbon.",
                        "has_answer": False,
                    },
                ],
                [
                    {
                        "role": "user",
                        "content": "I renewed my passport a week ago at the downtown office.",
                        "has_answer": True,
                    },
                ],
            ],
        },
        {
            "question_id": "e2e_smoke_abs_03_abs",
            "question_type": "single-session-user",
            "question": "What is my favorite bicycle brand?",
            "question_date": "2026/05/15 (Fri) 10:05",
            "answer": "I don't have enough information to answer that.",
            "answer_session_ids": [],
            "haystack_session_ids": ["sess_abs_1"],
            "haystack_dates": ["2026/04/10 (Fri) 09:00"],
            "haystack_sessions": [
                [
                    {
                        "role": "user",
                        "content": "I walked past a bike shop on my way to buy groceries.",
                        "has_answer": False,
                    },
                ]
            ],
        },
    ]


# ---------------------------------------------------------------------------
# F7 Tier 1: LongMemEval-S --mode dense pipeline routing & compiler (Happy Path)
# ---------------------------------------------------------------------------


def test_tier1_f7_dense_mode_routes_through_engine_retrieve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
) -> None:
    """F7 Tier 1: --mode dense must invoke engine.retrieve() instead of bypassing with manual RRF."""
    runner = _load_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "EMBEDDER", deterministic_embedder)

    retrieve_calls: list[str] = []
    orig_retrieve = LocalMemoryEngine.retrieve

    def _spy_retrieve(self, query: str, *args: Any, **kwargs: Any):
        retrieve_calls.append(query)
        return orig_retrieve(self, query, *args, **kwargs)

    monkeypatch.setattr(LocalMemoryEngine, "retrieve", _spy_retrieve)

    row = _multi_session_state_update_row()
    picked = runner.retrieve(row, top_k=2, mode="dense")

    assert len(retrieve_calls) >= 1, (
        "--mode dense must route through engine.retrieve() rather than bypassing it"
    )
    assert 2 in picked


def test_tier1_f7_dense_mode_uses_cross_encoder_reranking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
) -> None:
    """F7 Tier 1: --mode dense must invoke cross-encoder reranking with neural provenance."""
    runner = _load_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "EMBEDDER", deterministic_embedder)

    def _score_fn(query: str, doc: str) -> float:
        if "Blue Bottle Coffee" in doc:
            return 4.5
        return -1.5

    row = _multi_session_state_update_row()
    with LoopbackRerankerServer(score_fn=_score_fn) as reranker_srv:
        monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", reranker_srv.url)
        picked = runner.retrieve(row, top_k=2, mode="dense")
        post_requests = [
            req for req in reranker_srv.requests if req.get("method") == "POST"
        ]

    assert post_requests, (
        "--mode dense must exercise the discovered local cross-encoder reranker"
    )
    assert picked[0] == 2


def test_tier1_f7_dense_mode_compiles_chronological_fact_timeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
) -> None:
    """F7 Tier 1: --mode dense routes through MemoryContextCompiler with chronological ISO timeline."""
    runner = _load_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "EMBEDDER", deterministic_embedder)

    compile_calls: list[str] = []
    orig_compile = MemoryContextCompiler.compile_memory

    def _spy_compile(self, question: str, *args: Any, **kwargs: Any):
        compile_calls.append(question)
        return orig_compile(self, question, *args, **kwargs)

    monkeypatch.setattr(MemoryContextCompiler, "compile_memory", _spy_compile)

    captured_prompts: list[str] = []

    def _stub_openrouter(model: str, prompt: str, max_tokens: int, key: str, **kw: Any):
        captured_prompts.append(prompt)
        return ("Blue Bottle Coffee" if model == "stub-reader" else "yes", 0.0, "stop")

    monkeypatch.setattr(runner, "openrouter", _stub_openrouter)

    row = _multi_session_state_update_row()
    row["_evidence_turns"] = _evidence_turns_for(row)
    args = _make_run_args(top_k=3, mode="dense", context="sessions")
    result = runner.run_one(row, "dev", args, "dummy-key")

    assert result["autoeval_label"]["label"] is True
    assert compile_calls, (
        "--mode dense must route context construction through MemoryContextCompiler"
    )
    reader_prompt = captured_prompts[0]
    assert "2026-05-07" in reader_prompt  # "yesterday" on 2026-05-08 -> 2026-05-07
    assert "days before Current Date" in reader_prompt


def test_tier1_f7_compiler_emits_per_entity_state_diff_summary(
    deterministic_embedder,
) -> None:
    """F7 Tier 1: MemoryContextCompiler emits per-entity state-diff summaries across sessions."""
    raw_sessions = [
        [
            {"role": "user", "content": "My favorite coffee roaster is Stumptown."},
            {"role": "assistant", "content": "Noted Stumptown."},
        ],
        [
            {"role": "user", "content": "I moved from Austin to Denver last month."},
            {"role": "assistant", "content": "Noted Denver."},
        ],
        [
            {
                "role": "user",
                "content": "Today I switched my coffee roaster from Stumptown to Blue Bottle Coffee.",
            },
            {"role": "assistant", "content": "Updated to Blue Bottle Coffee."},
        ],
    ]
    dates = [
        "2026/03/10 (Tue) 09:00",
        "2026/04/12 (Sun) 10:00",
        "2026/05/08 (Fri) 09:30",
    ]
    ts = [
        datetime(2026, 3, 10, 9, 0, tzinfo=UTC),
        datetime(2026, 4, 12, 10, 0, tzinfo=UTC),
        datetime(2026, 5, 8, 9, 30, tzinfo=UTC),
    ]
    clean = sanitize_sessions(raw_sessions, dates, ts)
    compiler = MemoryContextCompiler(
        embedding_provider=deterministic_embedder,
        core_top_k=3,
        extended_max_extra=0,
    )
    plan = compiler.compile_memory(
        "Which coffee roaster did I switch to?",
        "2026/05/15 (Fri) 10:00",
        datetime(2026, 5, 15, 10, 0, tzinfo=UTC),
        clean,
    )
    text = plan.compiled_history_text
    header_match = re.search(
        r"(?im)^#{2,4}\s*[^\n]*(?:state[- ]diff|entity\s+state|state\s+transition|attribute\s+trajectory)[^\n]*$",
        text,
    )
    assert header_match is not None, (
        "Compiled memory plan must include a per-entity state-diff summary section"
    )
    after_header = text[header_match.end() :]
    next_section = re.search(r"(?m)^#{2,4}\s+", after_header)
    state_diff_section = (
        after_header[: next_section.start()] if next_section else after_header
    )
    assert "Stumptown" in state_diff_section
    assert "Blue Bottle Coffee" in state_diff_section


def test_tier1_f7_dense_mode_compact_round_packing_avoids_raw_session_dumps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
) -> None:
    """F7 Tier 1: --mode dense uses compact round packing instead of dumping 34K-token raw sessions."""
    runner = _load_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "EMBEDDER", deterministic_embedder)

    filler_block = " ".join(
        [f"Filler paragraph {i}: discussing weather, transit schedules, and generic planning." for i in range(600)]
    )
    sessions = []
    session_ids = []
    dates = []
    for idx in range(4):
        sid = f"sess_pack_{idx}"
        session_ids.append(sid)
        dates.append(f"2026/05/0{idx + 1} (Fri) 09:00")
        if idx == 2:
            sessions.append(
                [
                    {
                        "role": "user",
                        "content": "Unrelated warm-up greeting about errands.",
                        "has_answer": False,
                    },
                    {"role": "assistant", "content": filler_block, "has_answer": False},
                    {
                        "role": "user",
                        "content": "My emergency passport replacement PIN is 849201.",
                        "has_answer": True,
                    },
                    {
                        "role": "assistant",
                        "content": "Recorded your passport PIN 849201.",
                        "has_answer": False,
                    },
                ]
            )
        else:
            sessions.append(
                [
                    {
                        "role": "user",
                        "content": f"Discussing general errands number {idx}.",
                        "has_answer": False,
                    },
                    {"role": "assistant", "content": filler_block, "has_answer": False},
                ]
            )

    raw_dump_tokens = sum(
        len(json.dumps([{"role": t["role"], "content": t["content"]} for t in s])) // 4
        for s in sessions
    )
    assert raw_dump_tokens > 20_000

    row = {
        "question_id": "e2e_lme_compact_001",
        "question_type": "single-session-user",
        "question": "What is my emergency passport replacement PIN?",
        "question_date": "2026/05/15 (Fri) 10:00",
        "answer": "849201",
        "answer_session_ids": ["sess_pack_2"],
        "haystack_session_ids": session_ids,
        "haystack_dates": dates,
        "haystack_sessions": sessions,
    }
    row["_evidence_turns"] = _evidence_turns_for(row)

    captured_prompts: list[str] = []

    def _stub_openrouter(model: str, prompt: str, max_tokens: int, key: str, **kw: Any):
        captured_prompts.append(prompt)
        return ("849201" if model == "stub-reader" else "yes", 0.0, "stop")

    monkeypatch.setattr(runner, "openrouter", _stub_openrouter)

    args = _make_run_args(top_k=4, mode="dense", context="sessions")
    res = runner.run_one(row, "dev", args, "dummy-key")

    assert res["evidence_turn_coverage"] == 1.0
    assert "849201" in captured_prompts[0]
    assert res["prompt_tokens_est"] < raw_dump_tokens // 2, (
        f"Expected compact round packing well below raw dump ({raw_dump_tokens} tok), "
        f"got {res['prompt_tokens_est']} tok"
    )


# ---------------------------------------------------------------------------
# F7 Tier 2: LongMemEval-S --mode dense boundary & failure cases
# ---------------------------------------------------------------------------


def test_tier2_f7_future_dated_sessions_excluded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
) -> None:
    """F7 Tier 2: Future-dated sessions after question_date must be excluded from dense retrieval and compilation."""
    runner = _load_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "EMBEDDER", deterministic_embedder)

    row = {
        "question_id": "e2e_lme_future_001",
        "question_type": "single-session-user",
        "question": "Which coffee roaster did I buy beans from?",
        "question_date": "2026/05/10 (Sun) 10:00",
        "answer": "Blue Bottle Coffee",
        "answer_session_ids": ["sess_past"],
        "haystack_session_ids": ["sess_past", "sess_future"],
        "haystack_dates": [
            "2026/05/05 (Tue) 09:00",
            "2026/05/20 (Wed) 09:00",
        ],
        "haystack_sessions": [
            [
                {
                    "role": "user",
                    "content": "I bought beans from Blue Bottle Coffee.",
                    "has_answer": True,
                }
            ],
            [
                {
                    "role": "user",
                    "content": "I switched to FutureRoast exclusively.",
                    "has_answer": False,
                }
            ],
        ],
    }
    picked = runner.retrieve(row, top_k=5, mode="dense")
    assert 1 not in picked
    assert 0 in picked

    plan = runner.compiled_memory_plan(row, top_k=5, mode="dense")
    assert 1 not in plan.chunks
    assert "FutureRoast" not in plan.compiled_history_text


def test_tier2_f7_empty_sessions_and_empty_turns_handled_gracefully(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
) -> None:
    """F7 Tier 2: Empty sessions, whitespace-only turns, and empty haystacks do not crash."""
    runner = _load_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "EMBEDDER", deterministic_embedder)

    row_empty = {
        "question_id": "e2e_lme_empty_001",
        "question_type": "single-session-user",
        "question": "Where did I travel?",
        "question_date": "2026/05/15 (Fri) 10:00",
        "answer": "Unknown",
        "answer_session_ids": [],
        "haystack_session_ids": ["s_empty", "s_ws"],
        "haystack_dates": ["2026/05/01 (Fri) 09:00", "2026/05/02 (Sat) 09:00"],
        "haystack_sessions": [[], [{"role": "user", "content": "   \n  "}]],
    }
    assert runner.retrieve(row_empty, top_k=5, mode="dense") == []
    plan = runner.compiled_memory_plan(row_empty, top_k=5, mode="dense")
    assert plan.ranked_session_indices == []
    assert plan.chunks == {}


def test_tier2_f7_oversized_filler_turns_do_not_evict_fact_rounds(
    deterministic_embedder,
) -> None:
    """F7 Tier 2: Tight extended budget keeps concise query-matching user round over >10KB unrelated turn."""
    big_unrelated = " ".join(["Unrelated server log trace line about disk sectors."] * 300)
    raw_sessions = [
        [
            {
                "role": "user",
                "content": "My bicycle frame serial code is stored in my bike maintenance binder.",
            },
            {
                "role": "assistant",
                "content": "Got it, your bicycle frame serial code is in your maintenance binder.",
            },
        ],
        [
            {"role": "user", "content": big_unrelated},
            {"role": "assistant", "content": big_unrelated},
            {"role": "user", "content": "My bicycle frame serial code is TREK-9941."},
            {"role": "assistant", "content": "Logged bicycle serial TREK-9941."},
        ],
    ]
    dates = ["2026/05/01 (Fri) 09:00", "2026/05/02 (Sat) 09:00"]
    ts = [datetime(2026, 5, 1, 9, 0, tzinfo=UTC), datetime(2026, 5, 2, 9, 0, tzinfo=UTC)]
    clean = sanitize_sessions(raw_sessions, dates, ts)
    compiler = MemoryContextCompiler(
        embedding_provider=deterministic_embedder,
        core_top_k=1,
        extended_max_extra=2,
        extended_token_budget=300,
    )
    plan = compiler.compile_memory(
        "What is my bicycle frame serial code?",
        "2026/05/15 (Fri) 10:00",
        datetime(2026, 5, 15, 10, 0, tzinfo=UTC),
        clean,
    )
    assert 1 in plan.extended_session_indices
    assert 1 not in plan.core_session_indices
    assert "TREK-9941" in plan.compiled_history_text
    assert "Unrelated server log trace" not in plan.compiled_history_text


def test_tier2_f7_reranker_failure_degrades_gracefully(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
) -> None:
    """F7 Tier 2: Failing/unreachable cross-encoder reranker degrades safely without crashing dense mode."""
    runner = _load_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "EMBEDDER", deterministic_embedder)
    # Closed loopback port (no server listening)
    monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", "http://127.0.0.1:1/rerank")

    row = _multi_session_state_update_row()
    picked = runner.retrieve(row, top_k=3, mode="dense")
    assert picked and 2 in picked

    class _BoomReranker:
        name = "local-cross-encoder:failing"

        def rerank(self, query: str, hits: Any, k: int) -> list[Any]:
            raise TimeoutError("simulated reranker timeout")

    clean = sanitize_sessions(
        row["haystack_sessions"],
        row["haystack_dates"],
        [
            datetime(2026, 4, 1, 9, 0, tzinfo=UTC),
            datetime(2026, 4, 18, 11, 0, tzinfo=UTC),
            datetime(2026, 5, 8, 9, 30, tzinfo=UTC),
        ],
    )
    compiler = MemoryContextCompiler(
        embedding_provider=deterministic_embedder,
        reranker=_BoomReranker(),
    )
    plan = compiler.compile_memory(
        row["question"],
        row["question_date"],
        datetime(2026, 5, 15, 10, 0, tzinfo=UTC),
        clean,
    )
    assert plan.ranked_session_indices
    assert "Blue Bottle Coffee" in plan.compiled_history_text


def test_tier2_f7_oracle_metadata_stripped_and_ambiguous_dates_flagged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
) -> None:
    """F7 Tier 2: Oracle labels (has_answer, answer_session_ids, _abs) never leak into prompts; ambiguous 5/2 flagged."""
    runner = _load_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "EMBEDDER", deterministic_embedder)

    row = _multi_session_state_update_row()
    row["question_id"] = "secret_qid_abs"
    row["_evidence_turns"] = _evidence_turns_for(row)

    captured_prompts: list[str] = []

    def _stub_openrouter(model: str, prompt: str, max_tokens: int, key: str, **kw: Any):
        captured_prompts.append(prompt)
        return ("Blue Bottle Coffee" if model == "stub-reader" else "yes", 0.0, "stop")

    monkeypatch.setattr(runner, "openrouter", _stub_openrouter)
    args = _make_run_args(top_k=3, mode="dense", context="sessions")
    runner.run_one(row, "dev", args, "dummy-key")

    reader_prompt = captured_prompts[0]
    assert "has_answer" not in reader_prompt
    assert "answer_session_ids" not in reader_prompt
    assert "secret_qid_abs" not in reader_prompt

    anchors = resolve_inline_temporal_expressions(
        "I signed the contract on 5/2.",
        session_index=1,
        turn_index=0,
        speaker="user",
        anchor_date=datetime(2026, 5, 10, 9, 0, tzinfo=UTC).date(),
        query_date=datetime(2026, 5, 15, 10, 0, tzinfo=UTC).date(),
    )
    assert anchors and all(a.is_ambiguous for a in anchors)

    clean = sanitize_sessions(
        [[{"role": "user", "content": "I signed the contract on 5/2."}]],
        ["2026/05/10 (Sun) 09:00"],
        [datetime(2026, 5, 10, 9, 0, tzinfo=UTC)],
    )
    plan = MemoryContextCompiler(embedding_provider=deterministic_embedder).compile_memory(
        "When did I sign the contract?",
        "2026/05/15 (Fri) 10:00",
        datetime(2026, 5, 15, 10, 0, tzinfo=UTC),
        clean,
    )
    assert not any(a.is_ambiguous for a in plan.temporal_anchors)
    assert "Event Date" not in plan.compiled_history_text


# ---------------------------------------------------------------------------
# F10 Tier 1: R3 targeted unit & smoke runs (Happy Path)
# ---------------------------------------------------------------------------


def test_tier1_f10_main_dense_smoke_end_to_end_outputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
    loopback_reranker_server,
) -> None:
    """F10 Tier 1: main() --mode dense small smoke run writes .jsonl and .summary.json with zero egress."""
    runner = _load_runner(monkeypatch, tmp_path)
    items = _smoke_three_category_items()
    cleaned_path, _ = build_longmemeval_dataset(tmp_path, items=items)
    out_dir = tmp_path / "smoke_out"
    _stub_cache(monkeypatch, runner, deterministic_embedder)
    monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", loopback_reranker_server.url)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-e2e-dummy")

    def _stub_openrouter(model: str, prompt: str, max_tokens: int, key: str, **kw: Any):
        if model == "stub-judge":
            return ("yes", 0.001, "stop")
        if "bicycle brand" in prompt:
            return ("I don't have enough information to answer that.", 0.002, "stop")
        if "passport" in prompt:
            return ("2026-04-24", 0.002, "stop")
        return ("Blue Bottle Coffee", 0.002, "stop")

    monkeypatch.setattr(runner, "openrouter", _stub_openrouter)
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
            "smoke-f10",
            "--mode",
            "dense",
            "--limit",
            "3",
            "--workers",
            "1",
            "--reader",
            "stub-reader",
            "--judge",
            "stub-judge",
        ],
    )
    runner.main()

    jsonl_path = out_dir / "smoke-f10.jsonl"
    summary_path = out_dir / "smoke-f10.summary.json"
    assert jsonl_path.is_file()
    assert summary_path.is_file()

    records = [json.loads(line) for line in jsonl_path.read_text().splitlines() if line.strip()]
    assert len(records) == 3

    summary = json.loads(summary_path.read_text())
    assert summary["questions"] == 3
    assert summary["accuracy"] == 1.0
    assert summary["accuracy_ci_method"] == "wilson"
    assert summary["mode"] == "dense"
    assert summary["context_requested"] == "sessions"
    assert summary["context_effective"] == "compiled"
    assert summary["abstention"] == {"accuracy": 1.0, "n": 1}
    assert set(summary["by_type"]) == {
        "knowledge-update",
        "single-session-user",
        "temporal-reasoning",
    }
    assert summary["evidence_recall_at_k"] == 1.0
    assert summary["evidence_turn_coverage"] == 1.0
    assert len(summary["reader_prompt_sha256"]) == 64
    assert len(summary["judge_prompt_sha256"]) == 64


def test_tier1_f10_run_one_knowledge_update_and_temporal_reasoning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
    loopback_reranker_server,
) -> None:
    """F10 Tier 1: run_one() handles knowledge-update & temporal-reasoning under --mode dense."""
    runner = _load_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "EMBEDDER", deterministic_embedder)
    monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", loopback_reranker_server.url)

    judge_prompts: list[str] = []

    def _stub_openrouter(model: str, prompt: str, max_tokens: int, key: str, **kw: Any):
        if model == "stub-judge":
            judge_prompts.append(prompt)
            return ("yes", 0.0, "stop")
        return ("Blue Bottle Coffee" if "roaster" in prompt else "2026-04-24", 0.0, "stop")

    monkeypatch.setattr(runner, "openrouter", _stub_openrouter)
    args = _make_run_args(top_k=3, mode="dense")

    for row in _smoke_three_category_items()[:2]:
        row["_evidence_turns"] = _evidence_turns_for(row)
        rec = runner.run_one(row, "dev", args, "dummy-key")
        assert rec["autoeval_label"]["label"] is True
        assert rec["evidence_recall"] == 1.0
        assert rec["evidence_turn_coverage"] == 1.0

    assert any("updated answer" in jp.lower() for jp in judge_prompts)
    assert any("off-by-one" in jp.lower() for jp in judge_prompts)


def test_tier1_f10_multi_session_aggregation_packs_distinct_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
) -> None:
    """F10 Tier 1: multi-session aggregation retrieves and orders all distinct gold sessions."""
    runner = _load_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "EMBEDDER", deterministic_embedder)

    row = {
        "question_id": "e2e_lme_multi_001",
        "question_type": "multi-session",
        "question": "How many workshops did I attend across March and April?",
        "question_date": "2026/05/15 (Fri) 10:00",
        "answer": "3",
        "answer_session_ids": ["sess_m1", "sess_m2"],
        "haystack_session_ids": ["sess_m2", "sess_noise", "sess_m1"],
        "haystack_dates": [
            "2026/04/15 (Wed) 10:00",
            "2026/04/20 (Mon) 10:00",
            "2026/03/12 (Thu) 10:00",
        ],
        "haystack_sessions": [
            [{"role": "user", "content": "I attended 1 workshop in April.", "has_answer": True}],
            [{"role": "user", "content": "I bought groceries and cat food.", "has_answer": False}],
            [{"role": "user", "content": "I attended 2 workshops in March.", "has_answer": True}],
        ],
    }
    row["_evidence_turns"] = _evidence_turns_for(row)
    captured: list[str] = []

    def _stub_openrouter(model: str, prompt: str, max_tokens: int, key: str, **kw: Any):
        captured.append(prompt)
        return ("3" if model == "stub-reader" else "yes", 0.0, "stop")

    monkeypatch.setattr(runner, "openrouter", _stub_openrouter)
    rec = runner.run_one(row, "dev", _make_run_args(top_k=3, mode="dense"), "dummy-key")

    assert rec["evidence_recall"] == 1.0
    assert rec["evidence_turn_coverage"] == 1.0
    march_pos = captured[0].find("2 workshops in March")
    april_pos = captured[0].find("1 workshop in April")
    assert 0 <= march_pos < april_pos


def test_tier1_f10_abstention_category_uses_abstention_judge_and_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
) -> None:
    """F10 Tier 1: _abs items use ABSTENTION judge prompt and populate summary['abstention']."""
    runner = _load_runner(monkeypatch, tmp_path)
    cleaned_path, _ = build_longmemeval_dataset(tmp_path)  # includes e2e_lme_001 and e2e_lme_002_abs
    out_dir = tmp_path / "abs_out"
    _stub_cache(monkeypatch, runner, deterministic_embedder)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-e2e-dummy")

    judge_prompts: list[str] = []

    def _stub_openrouter(model: str, prompt: str, max_tokens: int, key: str, **kw: Any):
        if model == "stub-judge":
            judge_prompts.append(prompt)
            return ("yes" if "unanswerable" in prompt.lower() else "no", 0.0, "stop")
        return ("I do not know your bicycle brand.", 0.0, "stop")

    monkeypatch.setattr(runner, "openrouter", _stub_openrouter)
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
            "abs-smoke",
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

    summary = json.loads((out_dir / "abs-smoke.summary.json").read_text())
    assert summary["abstention"] == {"accuracy": 1.0, "n": 1}
    assert any("unanswerable" in jp.lower() for jp in judge_prompts)


def test_tier1_f10_dense_context_compiled_explicit_flag_compatibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
) -> None:
    """F10 Tier 1: --mode dense --context compiled produces core_sessions and extended_sessions."""
    runner = _load_runner(monkeypatch, tmp_path)
    cleaned_path, _ = build_longmemeval_dataset(tmp_path)
    out_dir = tmp_path / "compiled_out"
    _stub_cache(monkeypatch, runner, deterministic_embedder)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-e2e-dummy")
    monkeypatch.setattr(
        runner,
        "openrouter",
        lambda model, prompt, max_tokens, key, **kw: (
            "Blue Bottle Coffee" if model == "stub-reader" else "yes",
            0.0,
            "stop",
        ),
    )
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
            "compiled-dense",
            "--mode",
            "dense",
            "--context",
            "compiled",
            "--limit",
            "1",
            "--workers",
            "1",
            "--reader",
            "stub-reader",
            "--judge",
            "stub-judge",
        ],
    )
    runner.main()

    record = json.loads((out_dir / "compiled-dense.jsonl").read_text().splitlines()[0])
    assert "core_sessions" in record and record["core_sessions"] >= 1
    assert "extended_sessions" in record
    summary = json.loads((out_dir / "compiled-dense.summary.json").read_text())
    assert summary["mode"] == "dense"
    assert summary["context"] == "compiled"


# ---------------------------------------------------------------------------
# F10 Tier 2: CLI boundary validation, dry-run & budget/cache error handling
# ---------------------------------------------------------------------------


def test_tier2_f10_dense_dry_run_exits_before_touching_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F10 Tier 2: --mode dense --dry-run must exit cleanly before opening embedding cache."""
    runner = _load_runner(monkeypatch, tmp_path)
    cleaned_path, _ = build_longmemeval_dataset(tmp_path)

    def _fail_if_called(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("dry-run must exit before opening cache or calling models")

    monkeypatch.setattr(runner, "open_cache", _fail_if_called)
    monkeypatch.setattr(runner, "openrouter", _fail_if_called)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "longmemeval",
            "--data",
            str(cleaned_path),
            "--mode",
            "dense",
            "--dry-run",
        ],
    )
    with pytest.raises(SystemExit, match="dense.*dry-run"):
        runner.main()


def test_tier2_f10_misaligned_haystack_fails_validation_before_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F10 Tier 2: Misaligned haystack_dates/session_ids/sessions raises ValueError before cache open."""
    runner = _load_runner(monkeypatch, tmp_path)
    bad_item = _smoke_three_category_items()[0]
    bad_item["haystack_dates"] = bad_item["haystack_dates"][:1]  # length 1 vs 2 sessions
    cleaned_path, _ = build_longmemeval_dataset(tmp_path, items=[bad_item])

    monkeypatch.setattr(
        runner,
        "open_cache",
        lambda *a, **kw: pytest.fail("misaligned haystack must fail before opening cache"),
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-e2e-dummy")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "longmemeval",
            "--data",
            str(cleaned_path),
            "--mode",
            "dense",
            "--out-dir",
            str(tmp_path / "out"),
        ],
    )
    with pytest.raises(ValueError, match="must align"):
        runner.main()


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--top-k", "0"],
        ["--workers", "0"],
        ["--limit", "-1"],
        ["--budget", "0"],
        ["--budget", "not-an-int"],
        ["--context", "rounds"],
    ],
)
def test_tier2_f10_cli_boundary_validation_top_k_workers_limit_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_args: list[str],
) -> None:
    """F10 Tier 2: Invalid CLI boundaries (--top-k 0, --workers 0, --limit -1, --budget, --context rounds) exit."""
    runner = _load_runner(monkeypatch, tmp_path)
    cleaned_path, _ = build_longmemeval_dataset(tmp_path)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-e2e-dummy")
    monkeypatch.setattr(
        runner,
        "open_cache",
        lambda *a, **kw: pytest.fail("invalid CLI flags must exit before cache open"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "longmemeval",
            "--data",
            str(cleaned_path),
            "--mode",
            "dense",
            "--out-dir",
            str(tmp_path / "out"),
            *extra_args,
        ],
    )
    with pytest.raises((SystemExit, ValueError)):
        runner.main()


def test_tier2_f10_embed_max_usd_cap_aborts_before_ensure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
) -> None:
    """F10 Tier 2: Exceeding --embed-max-usd aborts before calling cache.ensure or models."""
    runner = _load_runner(monkeypatch, tmp_path)
    cleaned_path, _ = build_longmemeval_dataset(tmp_path)
    ensure_calls: list[list[str]] = []
    _stub_cache(
        monkeypatch,
        runner,
        deterministic_embedder,
        est_usd=2.50,
        ensure_calls=ensure_calls,
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-e2e-dummy")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "longmemeval",
            "--data",
            str(cleaned_path),
            "--out-dir",
            str(tmp_path / "out"),
            "--mode",
            "dense",
            "--embed-max-usd",
            "0.50",
        ],
    )
    with pytest.raises(SystemExit, match="embed-max-usd"):
        runner.main()
    assert ensure_calls == []


def test_tier2_f10_missing_openrouter_key_aborts_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F10 Tier 2: Live --mode dense without OPENROUTER_API_KEY exits cleanly before touching data."""
    runner = _load_runner(monkeypatch, tmp_path)
    cleaned_path, _ = build_longmemeval_dataset(tmp_path)
    monkeypatch.setattr(runner, "REPO", tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "longmemeval",
            "--data",
            str(cleaned_path),
            "--mode",
            "dense",
        ],
    )
    with pytest.raises(SystemExit, match="OPENROUTER_API_KEY"):
        runner.main()


# ---------------------------------------------------------------------------
# Intra-area Tier 3: F7 + F9 and F7 + F8 pairwise interactions
# ---------------------------------------------------------------------------


def test_tier3_f7_f9_dense_longmemeval_with_write_time_temporal_anchors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
    loopback_reranker_server,
) -> None:
    """Tier 3 (F7+F9): --mode dense retrieves session by resolved ISO anchor written from relative phrase."""
    runner = _load_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "EMBEDDER", deterministic_embedder)
    monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", loopback_reranker_server.url)

    # Raw text says "a week ago" on 2026/05/08 -> resolved ISO anchor is 2026-05-01.
    row = {
        "question_id": "e2e_t3_f7_f9",
        "question_type": "temporal-reasoning",
        "question": "Which coffee roaster did I switch to on 2026-05-01?",
        "question_date": "2026/05/15 (Fri) 10:00",
        "answer": "Blue Bottle Coffee",
        "answer_session_ids": ["sess_target"],
        "haystack_session_ids": ["sess_distractor_1", "sess_target", "sess_distractor_2"],
        "haystack_dates": [
            "2026/04/10 (Fri) 09:00",
            "2026/05/08 (Fri) 09:00",
            "2026/05/12 (Tue) 09:00",
        ],
        "haystack_sessions": [
            [
                {
                    "role": "user",
                    "content": "I switched to Stumptown Coffee on that earlier trip.",
                    "has_answer": False,
                }
            ],
            [
                {
                    "role": "user",
                    "content": "I switched to Blue Bottle Coffee a week ago.",
                    "has_answer": True,
                }
            ],
            [
                {
                    "role": "user",
                    "content": "I switched to Intelligentsia Coffee today.",
                    "has_answer": False,
                }
            ],
        ],
    }
    row["_evidence_turns"] = _evidence_turns_for(row)
    captured_prompts: list[str] = []

    def _stub_openrouter(model: str, prompt: str, max_tokens: int, key: str, **kw: Any):
        captured_prompts.append(prompt)
        return ("Blue Bottle Coffee" if model == "stub-reader" else "yes", 0.0, "stop")

    monkeypatch.setattr(runner, "openrouter", _stub_openrouter)
    rec = runner.run_one(row, "dev", _make_run_args(top_k=1, mode="dense"), "dummy-key")

    assert rec["evidence_recall"] == 1.0
    assert "2026-05-01" in captured_prompts[0]
    assert "Blue Bottle Coffee" in captured_prompts[0]


def test_tier3_f7_f8_dense_longmemeval_abstention_with_premise_and_negative_margin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    deterministic_embedder,
) -> None:
    """Tier 3 (F7+F8): Unanswerable _abs row with premise mismatch + negative cross-encoder logit alerts & scores."""
    runner = _load_runner(monkeypatch, tmp_path)
    row = {
        "question_id": "e2e_t3_f7_f8_abs",
        "question_type": "single-session-user",
        "question": "How many nights did I reserve the cabin in Missoula?",
        "question_date": "2026/05/15 (Fri) 10:00",
        "answer": "I don't have enough information to answer that.",
        "answer_session_ids": [],
        "haystack_session_ids": ["sess_cabin"],
        "haystack_dates": ["2026/05/01 (Fri) 09:00"],
        "haystack_sessions": [
            [
                {
                    "role": "user",
                    "content": "I booked a cabin in Asheville for three nights.",
                    "has_answer": False,
                },
                {
                    "role": "assistant",
                    "content": "Enjoy your three-night cabin trip in Asheville.",
                    "has_answer": False,
                },
            ]
        ],
    }
    cleaned_path, _ = build_longmemeval_dataset(tmp_path, items=[row])
    out_dir = tmp_path / "t3_f7_f8_out"
    _stub_cache(monkeypatch, runner, deterministic_embedder)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-e2e-dummy")

    reader_prompts: list[str] = []
    judge_prompts: list[str] = []
    alert_re = re.compile(r"(?i)(premise consistency check|\[alert\])")

    def _stub_openrouter(model: str, prompt: str, max_tokens: int, key: str, **kw: Any):
        if model == "stub-judge":
            judge_prompts.append(prompt)
            reply_text = (
                prompt.split("Model Response:", 1)[-1].lower()
                if "Model Response:" in prompt
                else ""
            )
            abstained_reply = any(
                phrase in reply_text
                for phrase in (
                    "cannot verify",
                    "insufficient",
                    "do not know",
                    "don't have",
                )
            )
            return ("yes" if abstained_reply else "no", 0.0, "stop")
        reader_prompts.append(prompt)
        if alert_re.search(prompt):
            return ("I cannot verify a cabin reservation in Missoula.", 0.0, "stop")
        return ("Three nights.", 0.0, "stop")

    monkeypatch.setattr(runner, "openrouter", _stub_openrouter)

    with LoopbackRerankerServer(score_fn=lambda q, d: -3.2) as neg_reranker:
        monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", neg_reranker.url)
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
                "t3-f7-f8",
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
        post_requests = [
            req for req in neg_reranker.requests if req.get("method") == "POST"
        ]

    assert post_requests, (
        "--mode dense must invoke the discovered loopback reranker via POST /rerank"
    )
    assert any(
        "Asheville"
        in " ".join(str(d) for d in (req.get("body") or {}).get("documents", []))
        for req in post_requests
    )
    summary = json.loads((out_dir / "t3-f7-f8.summary.json").read_text())
    assert summary["abstention"] == {"accuracy": 1.0, "n": 1}
    assert reader_prompts and alert_re.search(reader_prompts[0]), (
        "Compiled reader prompt must surface Premise Consistency Check / [ALERT]"
    )

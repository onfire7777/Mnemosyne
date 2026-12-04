"""LongMemEval-S development answer evaluation for Mnemosyne.

For each of the 500 questions: load that question's own chat sessions into a fresh in-memory
Mnemosyne, retrieve the best sessions for the question, let a READER model answer from them, then
let a JUDGE model mark the answer right or wrong. Use OpenRouter or isolated Codex CLI calls.
Codex runs consume account quota; monetary cost and generation token caps are not measured.
Codex uses the benchmark's grading prompts with a different judge backend; its results are
development evidence, not directly comparable to published scores with other model settings.

The reader prompt (sessions sorted by date, JSON turns, step by step) and the judge prompts are
copied verbatim from the official repo, github.com/xiaowu0162/LongMemEval:
src/generation/run_generation.py and src/evaluation/evaluate_qa.py (yes/no, temperature 0,
max 10 tokens). The default judge is the official one, gpt-4o-2024-08-06; --judge overrides it.
The summary records the git commit (and whether the tree was dirty), the sha256 of the reader and
judge prompt templates, the reader and judge model ids, and the split.

--context rounds stores each ROUND (a user turn and the replies after it) as its own memory instead
of each whole session, hands the reader the best-ranked rounds that fit --budget tokens, grouped by
session and sorted by date, in the same official prompt. With --dry-run, --budget takes a comma list
and every budget is scored from one retrieval.
Dense retrieval does not support --dry-run because missing cached vectors require a model call.
Use default or passages mode for a run that never calls models or opens an embedding cache.

    set OPENROUTER_API_KEY=sk-or-...
    Mnemosyne\\Repository\\.venv\\Scripts\\python.exe run_bench_LongMemEval.py --limit 5     (smoke test)
    Mnemosyne\\Repository\\.venv\\Scripts\\python.exe run_bench_LongMemEval.py              (all 500)
    ... --dry-run   retrieve and build the prompts only, call no model, spend nothing
    ... --mode passages --context rounds --budget 2000,4000,8000 --dry-run   (round coverage sweep)

Results: LongMemEval-results\\<run>.jsonl (one line per question; run again with the same --run to
resume) and <run>.summary.json. Each line carries question_id + hypothesis, so the file can also
be fed unchanged to the official evaluate_qa.py.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO), str(REPO / "src")]

from eval.codex_reader import read_with_codex  # noqa: E402
from eval.harness.metrics import wilson_interval  # noqa: E402
from eval.longmemeval_recall import _opaque, _percentile, benchmark_timestamp, split_of  # noqa: E402
from eval.longmemeval_s.lme_embeddings import CachedProvider, open_cache, query_text  # noqa: E402
from mnemosyne.answering import AnswerReadContext  # noqa: E402
from mnemosyne.compiler_context import (  # noqa: E402
    MemoryContextCompiler,
    compile_retrieved_context,
    sanitize_sessions,
)
from mnemosyne.consolidation import DEFAULT_CONSOLIDATION_PASSES, ConsolidationWorker  # noqa: E402
from mnemosyne.engine import LocalMemoryEngine  # noqa: E402
from mnemosyne.ingestion import _classify_trust_tier  # noqa: E402
from mnemosyne.mcp_tools import MemoryTools  # noqa: E402
from mnemosyne.models import Evidence  # noqa: E402
from mnemosyne.policy import OperatingPolicy  # noqa: E402
from mnemosyne.quantized_vectors import discover_local_reranker  # noqa: E402
from mnemosyne.retrieval import RetrievalAdapters  # noqa: E402

# --mode dense: the embedding provider (cloud or local, vectors cached on disk) Mnemosyne ranks with.
EMBEDDER: CachedProvider | None = None

OPENROUTER = "https://openrouter.ai/api/v1/chat/completions"
GPT_4O_MINI = "openai/gpt-4o-mini-2024-07-18"
GPT_4O = "openai/gpt-4o-2024-08-06"  # official LongMemEval judge (evaluate_qa.py)
# Rounds Mnemosyne ranks per question in --context rounds; the budget then takes what fits.
ROUND_POOL = 200

# Official reader prompts (run_generation.py, retrieval-augmented, no fact expansion).
READER_COT = (
    "I will give you several history chats between you and a user. Please answer the question based on the "
    "relevant chat history. Answer the question step by step: first extract all the relevant information, and "
    "then reason over the information to get the answer.\n\n\nHistory Chats:\n\n{}\n\nCurrent Date: {}\n"
    "Question: {}\nAnswer (step by step):"
)
READER_PLAIN = (
    "I will give you several history chats between you and a user. Please answer the question based on the "
    "relevant chat history.\n\n\nHistory Chats:\n\n{}\n\nCurrent Date: {}\nQuestion: {}\nAnswer:"
)

# Official judge prompts (evaluate_qa.py get_anscheck_prompt), byte for byte.
_CHECK = (
    "I will give you a question, a correct answer, and a response from a model. Please answer yes if the "
    "response contains the correct answer. Otherwise, answer no. If the response is equivalent to the correct "
    "answer or contains all the intermediate steps to get the correct answer, you should also answer yes. If the "
    "response only contains a subset of the information required by the answer, answer no. "
)
_TAIL = "\n\nQuestion: {}\n\nCorrect Answer: {}\n\nModel Response: {}\n\nIs the model response correct? Answer yes or no only."
JUDGE = {
    "single-session-user": _CHECK + _TAIL,
    "single-session-assistant": _CHECK + _TAIL,
    "multi-session": _CHECK + _TAIL,
    "temporal-reasoning": _CHECK
    + "In addition, do not penalize off-by-one errors for the number of days. If the question asks for the number "
    "of days/weeks/months, etc., and the model makes off-by-one errors (e.g., predicting 19 days when the answer is "
    "18), the model's response is still correct. " + _TAIL,
    "knowledge-update": "I will give you a question, a correct answer, and a response from a model. Please answer "
    "yes if the response contains the correct answer. Otherwise, answer no. If the response contains some previous "
    "information along with an updated answer, the response should be considered as correct as long as the updated "
    "answer is the required answer." + _TAIL,
    "single-session-preference": "I will give you a question, a rubric for desired personalized response, and a "
    "response from a model. Please answer yes if the response satisfies the desired response. Otherwise, answer no. "
    "The model does not need to reflect all the points in the rubric. The response is correct as long as it recalls "
    "and utilizes the user's personal information correctly.\n\nQuestion: {}\n\nRubric: {}\n\nModel Response: {}\n\n"
    "Is the model response correct? Answer yes or no only.",
}
ABSTENTION = (
    "I will give you an unanswerable question, an explanation, and a response from a model. Please answer yes if "
    "the model correctly identifies the question as unanswerable. The model could say that the information is "
    "incomplete, or some other information is given but the asked information is not.\n\nQuestion: {}\n\n"
    "Explanation: {}\n\nModel Response: {}\n\nDoes the model correctly identify the question as unanswerable? "
    "Answer yes or no only."
)


def openrouter(
    model: str,
    prompt: str,
    max_tokens: int,
    key: str,
    *,
    reasoning_effort: str | None = None,
) -> tuple[str, float, str | None]:
    """One chat call; returns (text, cost in USD as OpenRouter bills it, finish reason).

    A finish reason of 'length' means the answer hit max_tokens and was cut off - a model that
    thinks before it answers spends part of that budget on the thinking.
    """
    payload: dict[str, object] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "usage": {"include": True},
    }
    if reasoning_effort and reasoning_effort != "none":
        payload["reasoning"] = {"effort": reasoning_effort}
    else:
        payload["temperature"] = 0
    body = json.dumps(payload).encode("utf-8")
    error: object = None
    for attempt in range(6):
        request = urllib.request.Request(
            OPENROUTER,
            data=body,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "X-Title": "Mnemosyne LongMemEval",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=360) as response:
                reply = json.load(response)
            if reply.get("choices"):
                usage = reply.get("usage") or {}
                choice = reply["choices"][0]
                return (
                    choice["message"].get("content") or "",
                    float(usage.get("cost") or 0),
                    choice.get("finish_reason"),
                )
            error = reply.get("error")
        except urllib.error.HTTPError as exc:
            if exc.code in (
                400,
                401,
                402,
                403,
                404,
            ):  # bad key, no credit, unknown model: retrying cannot help
                raise SystemExit(
                    f"OpenRouter refused {model}: {exc.code} {exc.read().decode(errors='replace')[:300]}"
                )
            error = exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            error = exc
        time.sleep(2**attempt)
    raise RuntimeError(f"OpenRouter kept failing for {model}: {error}")


def _filter(mode: str, row: dict) -> dict:
    return {
        "role": "reader",
        "query_timezone": "UTC",
        "evaluated_at": benchmark_timestamp(
            row["question_date"], "question_date"
        ).isoformat(),
    } | ({"query_mode": "passages"} if mode == "passages" else {})


def retrieve(row: dict, top_k: int, mode: str) -> list[int]:
    """Return original session positions ranked by the production retrieval pipeline."""
    tenant = f"longmemeval:{_opaque(row['question_id'])}"
    adapters = None
    if mode == "dense":
        if EMBEDDER is None:
            raise ValueError("dense retrieval requires an embedding provider")
        adapters = RetrievalAdapters(
            embedding=EMBEDDER,
            reranker=discover_local_reranker(fallback_embedding=EMBEDDER),
        )
    engine = LocalMemoryEngine(
        policy=OperatingPolicy(top_k=max(24, top_k), token_budget=262_144),
        adapters=adapters,
    )
    evaluated_at = benchmark_timestamp(row["question_date"], "question_date")
    position_of: dict[str, int] = {}
    for index, (session_id, session) in enumerate(
        zip(row["haystack_session_ids"], row["haystack_sessions"])
    ):
        created_at = benchmark_timestamp(row["haystack_dates"][index], f"haystack_dates[{index}]")
        if created_at > evaluated_at or not any(str(turn.get("content") or "").strip() for turn in session):
            continue
        text = "\n".join(f"{turn['role']}: {turn['content']}" for turn in session)
        if not text:
            continue
        cid = engine.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id="longmemeval",
                actor="user",
                source_type="longmemeval:session",
                source_identity=_opaque(session_id),
                content=text,
                metadata={"source_timezone": "UTC"},  # write-side twin of _filter's query_timezone
                access_policy={"tenant": tenant},
                created_at=created_at,
            )
        )
        position_of.setdefault(cid, index)
    hits = engine.retrieve(
        row["question"],
        tenant_id=tenant,
        filt=_filter(mode, row),
        record_access=False,
    ).hits
    return list(
        dict.fromkeys(position_of[hit.id] for hit in hits if hit.id in position_of)
    )[:top_k]


def rounds_of(session: list[dict]) -> list[list[int]]:
    """Turn indices of each round: a user turn and the replies after it, up to the next user turn."""
    rounds: list[list[int]] = []
    for index, turn in enumerate(session):
        if turn["role"] == "user" or not rounds:
            rounds.append([index])
        else:
            rounds[-1].append(index)
    return rounds


def retrieve_rounds(row: dict, mode: str) -> list[tuple[int, list[int]]]:
    """(session position, turn indices) of the rounds Mnemosyne ranks for the question, best first."""
    tenant = f"longmemeval:{_opaque(row['question_id'])}"
    engine = LocalMemoryEngine(
        policy=OperatingPolicy(top_k=ROUND_POOL, token_budget=262_144)
    )
    unit_of: dict[str, tuple[int, list[int]]] = {}
    for index, (session_id, session) in enumerate(
        zip(row["haystack_session_ids"], row["haystack_sessions"])
    ):
        for number, turns in enumerate(rounds_of(session)):
            text = "\n".join(
                f"{session[i]['role']}: {session[i]['content']}" for i in turns
            )
            if not text.strip():
                continue
            cid = engine.append_evidence(
                Evidence(
                    tenant_id=tenant,
                    user_id="longmemeval",
                    actor="user",
                    source_type="longmemeval:session",
                    source_identity=f"{_opaque(session_id)}#round-{number}",
                    content=text,
                    metadata={"source_timezone": "UTC"},  # write-side twin of _filter's query_timezone
                    access_policy={"tenant": tenant},
                    created_at=benchmark_timestamp(
                        row["haystack_dates"][index], f"haystack_dates[{index}]"
                    ),
                )
            )
            unit_of.setdefault(cid, (index, turns))
    result = engine.retrieve(
        row["question"], tenant_id=tenant, filt=_filter(mode, row), record_access=False
    )
    ranked, seen = [], set()
    for hit in result.hits:
        if hit.id in unit_of and hit.id not in seen:
            seen.add(hit.id)
            ranked.append(unit_of[hit.id])
    return ranked


def retrieve_tools(row: dict, budgets: list[int], mode: str) -> dict[int, dict]:
    """Product path, per budget: each turn stored as the MCP capture tool stores it (same
    code, memory formation included) but with its haystack date, then read through
    MemoryTools.search. search clamps token_budget to the policy budget, so budgets above the
    default 4096 run on an OperatingPolicy(token_budget=budget) and are labelled non-default."""
    tenant = f"longmemeval:{_opaque(row['question_id'])}"
    evaluated_at = benchmark_timestamp(row["question_date"], "question_date")
    default_budget = OperatingPolicy().token_budget
    stores: dict[int, tuple[MemoryTools, dict[str, tuple[int, list[int]]]]] = {}
    result: dict[int, dict] = {}
    for budget in budgets:
        policy_budget = max(default_budget, budget)
        if policy_budget not in stores:
            tools = MemoryTools(LocalMemoryEngine(policy=OperatingPolicy(token_budget=policy_budget)))
            unit_of: dict[str, tuple[int, list[int]]] = {}
            for index, (session_id, session) in enumerate(
                zip(row["haystack_session_ids"], row["haystack_sessions"])
            ):
                created_at = benchmark_timestamp(row["haystack_dates"][index], f"haystack_dates[{index}]")
                if created_at > evaluated_at:
                    continue
                session_key = _opaque(session_id)
                for number, turn in enumerate(session):
                    content = str(turn.get("content") or "")
                    if not content.strip():
                        continue
                    actor = "user" if turn["role"] == "user" else "assistant"
                    cid = tools._capture_evidence(
                        Evidence(
                            tenant_id=tenant,
                            user_id="longmemeval",
                            actor=actor,
                            source_type="chat",
                            source_identity=f"{session_key}#turn-{number}",
                            session_id=session_key,
                            content=content,
                            # production tiers by actor: user 0, assistant AUTHENTICATED (ingestion, owner MCP)
                            trust_tier=_classify_trust_tier(actor, "chat"),
                            access_policy={"tenant": tenant},
                            created_at=created_at,
                        ),
                        "main",
                        session_key,
                        None,
                    )[0]
                    unit_of.setdefault(cid, (index, [number]))
            stores[policy_budget] = (tools, unit_of)
        tools, unit_of = stores[policy_budget]
        payload = tools.search(
            tenant,
            row["question"],
            user_id="longmemeval",
            token_budget=budget,
            evaluated_at=evaluated_at.isoformat(),
            query_timezone="UTC",
            **({"query_mode": "passages"} if mode == "passages" else {}),
        )
        verbatim, derived = _reached_turns(
            ((hit["id"], hit["provenance"]) for hit in payload["hits"]), unit_of
        )
        result[budget] = {
            "verbatim": verbatim,
            "derived": derived,
            "used_tokens": payload["used_tokens"],
            "policy": "default" if policy_budget == default_budget else "non-default token_budget",
        }
    return result


def retrieve_pipeline(row: dict, mode: str, budgets: list[int]) -> dict:
    """Write path, consolidation and the production compiler, offline: one Evidence per round in
    date order (append_evidence, the call IngestionPipeline makes; the pipeline itself would stamp
    the wall clock), each followed by the consolidation job ingestion enqueues with the default
    deterministic extractor; then engine.retrieve under the default policy plus active
    observations, packed by compile_retrieved_context at each budget (4 bytes a token)."""
    tenant = f"longmemeval:{_opaque(row['question_id'])}"
    evaluated_at = benchmark_timestamp(row["question_date"], "question_date")
    engine = LocalMemoryEngine(policy=OperatingPolicy())
    now = [evaluated_at]  # consolidation's clock follows the replayed round, not the wall clock
    worker = ConsolidationWorker(engine, gate_cases=[], consolidation_min_steps=0, clock=lambda: now[0])
    passes = [name for name in DEFAULT_CONSOLIDATION_PASSES if name != "summarizer"]
    dates = [
        benchmark_timestamp(date, f"haystack_dates[{index}]")
        for index, date in enumerate(row["haystack_dates"])
    ]
    unit_of: dict[str, tuple[int, list[int]]] = {}
    started = time.perf_counter()
    for index in sorted(range(len(dates)), key=lambda i: (dates[i], i)):
        if dates[index] > evaluated_at:
            continue
        session = row["haystack_sessions"][index]
        for number, turns in enumerate(rounds_of(session)):
            text = "\n".join(f"{session[i]['role']}: {session[i]['content']}" for i in turns)
            if not text.strip():
                continue
            source_identity = f"{_opaque(row['haystack_session_ids'][index])}#round-{number}"
            cid = engine.append_evidence(
                Evidence(
                    tenant_id=tenant,
                    user_id="longmemeval",
                    actor="user",
                    source_type="longmemeval:session",
                    source_identity=source_identity,
                    content=text,
                    access_policy={"tenant": tenant},
                    created_at=dates[index],
                )
            )
            unit_of.setdefault(cid, (index, turns))
            now[0] = dates[index]
            worker.run_queue_payload(
                {
                    "tenant_id": tenant,
                    "user_id": "longmemeval",
                    "branch": "main",
                    "source_evidence_cids": [cid],
                    "trigger": "ingest",
                    "passes": passes,
                    "trust_tier": 0,
                    "sensitivity": 0,
                    "capability_tags": [],
                    "modality": "text",
                    "source_type": "longmemeval:session",
                    "source_identity": source_identity,
                }
            )
    ingested = time.perf_counter()
    filt = _filter(mode, row) | ({} if mode == "passages" else {"include_synthesized": True})
    hits = engine.retrieve(row["question"], tenant_id=tenant, filt=filt, record_access=False).hits
    read_ctx = AnswerReadContext(
        tenant_id=tenant, user_id="longmemeval", role="reader", max_trust_tier=engine.policy.max_trust_tier
    )
    observations, _ = MemoryTools._read_synthesized_context(engine, read_ctx, row["question"])
    retrieved = time.perf_counter()
    before = _reached_turns(
        [(hit.id, hit.provenance) for hit in hits]
        + [(item["id"], item["source_evidence_cids"]) for item in observations],
        unit_of,
    )
    packed = {}
    for budget in budgets:
        compiled = compile_retrieved_context(
            row["question"], hits=hits, observations=observations, evaluated_at=evaluated_at, max_bytes=budget * 4
        )
        packed[budget] = (
            compiled,
            _reached_turns(((item["id"], item["source_cids"]) for item in compiled["items"]), unit_of),
        )
    store = engine.export_tenant(tenant)
    return {
        "before": before,
        "packed": packed,
        "store": {
            "sessions": len(row["haystack_sessions"]),
            "evidence": len(store["evidence"]),
            "observations": len(store["observations"]),
            "assertions_by_status": dict(Counter(str(item.get("status")) for item in store["assertions"])),
        },
        "ingest_ms": round((ingested - started) * 1000, 1),
        "retrieve_ms": round((retrieved - ingested) * 1000, 1),
    }


def _reached_turns(
    records, unit_of: dict[str, tuple[int, list[int]]]
) -> tuple[dict[int, set[int]], dict[int, set[int]]]:
    """(session position -> turns) a list of (record id, source ids) hands over verbatim, and the
    turns reached only through a derived record's provenance."""
    verbatim: dict[int, set[int]] = defaultdict(set)
    derived: dict[int, set[int]] = defaultdict(set)
    for record_id, sources in records:
        if record_id in unit_of:
            index, turns = unit_of[record_id]
            verbatim[index].update(turns)
            continue
        for cid in sources or ():
            if cid in unit_of:
                index, turns = unit_of[cid]
                derived[index].update(turns)
    return verbatim, derived


def turn_coverage(
    row: dict,
    verbatim: dict[int, set[int]],
    derived: dict[int, set[int]],
    evidence: set[tuple[str, int]],
) -> dict:
    """coverage() of the verbatim turns, plus gold turns reached only through derived records."""
    ids = row["haystack_session_ids"]
    shown = {(ids[index], turn) for index, turns in verbatim.items() for turn in turns}
    via = {(ids[index], turn) for index, turns in derived.items() for turn in turns}
    chunks = {index: sorted(turns) for index, turns in verbatim.items()}
    return coverage(row, chunks, evidence) | {
        "evidence_turns_verbatim": len(evidence & shown),
        "evidence_turns_derived_only": len(evidence & (via - shown)),
    }


def _turns_json(row: dict, index: int, turns: list[int]) -> str:
    session = row["haystack_sessions"][index]
    return json.dumps(
        [{"role": session[i]["role"], "content": session[i]["content"]} for i in turns]
    )


def select_rounds(
    row: dict, ranked: list[tuple[int, list[int]]], budget: int
) -> tuple[list[tuple[int, list[int]]], int]:
    """Best-ranked rounds that fit the token budget (estimated at 4 characters a token)."""
    picked, used = [], 0
    for index, turns in ranked:
        cost = len(_turns_json(row, index, turns)) // 4 + 1
        if used + cost > budget:
            continue
        picked.append((index, turns))
        used += cost
    return picked, used


def _history(row: dict, chunks: dict[int, list[int]]) -> str:
    # As the official reader: sessions sorted by date, turns as JSON, has_answer never shown.
    ordered = sorted((row["haystack_dates"][index], index) for index in chunks)
    return "".join(
        "\n### Session {}:\nSession Date: {}\nSession Content:\n{}\n".format(
            number,
            date,
            "\n" + _turns_json(row, index, chunks[index]),
        )
        for number, (date, index) in enumerate(ordered, 1)
    )


READER_RULES = ""  # optional, versioned answering rules (--reader-rules); empty = the official prompt


def reader_template(cot: bool) -> str:
    template = READER_COT if cot else READER_PLAIN
    if READER_RULES:
        template = template.replace("\n\n\nHistory Chats:", "\n" + READER_RULES + "\n\n\nHistory Chats:", 1)
    return template


def compiled_memory_plan(row: dict, top_k: int, mode: str, *, token_budget: int = 4000):
    """Build a multi-granularity compiled memory plan using only system-visible session turns & dates."""
    q_dt = benchmark_timestamp(row["question_date"], "question_date")
    s_dts = [
        benchmark_timestamp(d, f"haystack_dates[{i}]")
        for i, d in enumerate(row["haystack_dates"])
    ]
    clean_sessions = sanitize_sessions(
        row["haystack_sessions"], row["haystack_dates"], s_dts
    )
    emb = EMBEDDER if mode in {"dense", "compiler"} else None
    core_k = min(max(1, top_k), 6) if top_k == 10 else max(1, top_k)
    extra_k = 10 if top_k >= 10 else max(2, top_k)
    compiler = MemoryContextCompiler(
        embedding_provider=emb,
        core_top_k=core_k,
        extended_max_extra=extra_k,
        extended_token_budget=11500,
    )
    return compiler.compile_memory(
        row["question"],
        row["question_date"],
        q_dt,
        clean_sessions,
        **({
            "retrieved_indices": retrieve(row, top_k, mode),
            "round_token_budget": token_budget,
        } if mode == "dense" else {}),
    )


def reader_prompt(row: dict, chunks: dict[int, list[int]], cot: bool, *, history_override: str | None = None) -> str:
    """chunks: session position -> the turn indices handed over from it, in turn order."""
    hist = history_override if history_override is not None else _history(row, chunks)
    return reader_template(cot).format(
        hist, row["question_date"], row["question"]
    )


def judge_prompt(row: dict, hypothesis: str) -> str:
    template = (
        ABSTENTION if "_abs" in row["question_id"] else JUDGE[row["question_type"]]
    )
    return template.format(row["question"], row["answer"], hypothesis)


def coverage(
    row: dict, chunks: dict[int, list[int]], evidence: set[tuple[str, int]]
) -> dict:
    """Gold sessions touched, and has_answer turns actually handed over."""
    ids = row["haystack_session_ids"]
    gold = set(row.get("answer_session_ids") or [])
    got = {ids[index] for index in chunks}
    shown = {(ids[index], turn) for index, turns in chunks.items() for turn in turns}
    covered = len(evidence & shown)
    return {
        "evidence_recall": round(len(gold & got) / len(gold), 4) if gold else None,
        "evidence_turns": len(evidence),
        "evidence_turn_coverage": round(covered / len(evidence), 4)
        if evidence
        else None,
        "all_evidence_turns": covered == len(evidence) if evidence else None,
    }


def _codex_answer(
    row: dict, prompt: str, record: dict, args: argparse.Namespace
) -> dict:
    """Retain both independent attempts; invalid grades are failures, not negative labels."""
    receipts: dict[str, dict] = {}
    result = record | {
        "inference_provider": "codex",
        "inference_receipts": receipts,
        "cost_usd": None,
        "cost_basis": "Codex account quota; monetary cost not measured",
        "reader_tokens": None,
        "reader_tokens_enforced": False,
        "judge_tokens": None,
        "judge_tokens_enforced": False,
        "finish_reason": None,
    }
    try:
        reader = read_with_codex(
            prompt,
            model=args.codex_model,
            reasoning_effort=args.codex_reasoning_effort,
        )
        receipts["reader"] = reader | {
            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()
        }
        hypothesis = reader["answer"]
        result["hypothesis"] = hypothesis
        result["reader"] = reader.get("resolved_model")
        grading_prompt = judge_prompt(row, hypothesis)
        judge = read_with_codex(
            grading_prompt,
            model=args.codex_model,
            reasoning_effort=args.codex_reasoning_effort,
        )
        receipts["judge"] = judge | {
            "prompt_sha256": hashlib.sha256(grading_prompt.encode()).hexdigest()
        }
        verdict = judge["answer"].strip().lower()
        result["judge_reply"] = judge["answer"]
        if verdict not in {"yes", "no"}:
            raise ValueError("Codex judge must return exactly yes or no")
        result["autoeval_label"] = {
            "model": judge.get("resolved_model"),
            "requested_model": args.codex_model,
            "label": verdict == "yes",
        }
        result["status"] = "completed"
    except Exception as exc:
        result.update(
            {
                "status": "failed",
                "error_type": type(exc).__name__,
                "error_kind": getattr(exc, "kind", None),
                "error": str(exc),
            }
        )
    return result


def run_one(row: dict, split: str, args: argparse.Namespace, key: str) -> dict:
    started = time.perf_counter()
    record = {
        "question_id": row["question_id"],
        "question_type": row["question_type"],
        "split": split,
        "question": row["question"],
        "answer": row["answer"],
    }
    evidence = row["_evidence_turns"]
    history_override: str | None = None
    if args.context == "compiled" or args.mode == "dense":
        plan = compiled_memory_plan(row, args.top_k, args.mode, token_budget=args.budgets[0])
        chunks = plan.chunks
        history_override = plan.compiled_history_text
        ordered_picked = [
            idx for idx in plan.ranked_session_indices if idx in chunks
        ]
        record["retrieved_sessions"] = [
            row["haystack_session_ids"][index] for index in ordered_picked
        ]
        record["core_sessions"] = len(plan.core_session_indices)
        record["extended_sessions"] = len(plan.extended_session_indices)
    elif args.context == "tools":
        per_budget = {}
        for budget, found in retrieve_tools(row, args.budgets, args.mode).items():
            per_budget[budget] = turn_coverage(row, found["verbatim"], found["derived"], evidence) | {
                "used_tokens": found["used_tokens"],
                "policy": found["policy"],
            }
        return record | {
            "budgets": per_budget,
            "seconds": round(time.perf_counter() - started, 2),
        }
    elif args.context == "pipeline":
        found = retrieve_pipeline(row, args.mode, args.budgets)
        before = turn_coverage(row, *found["before"], evidence)
        measured = {key: found[key] for key in ("store", "ingest_ms", "retrieve_ms")}
        if args.dry_run:
            per_budget = {}
            for budget, (compiled, reached) in found["packed"].items():
                per_budget[budget] = {
                    "before_packing": before,
                    "after_packing": turn_coverage(row, *reached, evidence),
                    "items": compiled["item_count"],
                    "context_tokens_est": len(compiled["text"]) // 4,
                }
            return record | measured | {
                "budgets": per_budget,
                "seconds": round(time.perf_counter() - started, 2),
            }
        compiled, (verbatim, _) = found["packed"][args.budgets[0]]
        history_override = compiled["text"]
        chunks = {index: sorted(turns) for index, turns in verbatim.items()}
        record["retrieved_sessions"] = [row["haystack_session_ids"][index] for index in chunks]
        record |= measured | {"before_packing": before}
    elif args.context == "oracle":
        # Control: the same reader on the labelled answer sessions only (architecture delta).
        gold = set(row.get("answer_session_ids") or [])
        chunks = {
            index: list(range(len(session)))
            for index, (session_id, session) in enumerate(zip(row["haystack_session_ids"], row["haystack_sessions"]))
            if session_id in gold
        }
        record["retrieved_sessions"] = [row["haystack_session_ids"][index] for index in chunks]
    elif args.context == "rounds":
        ranked = retrieve_rounds(row, args.mode)
        if args.dry_run:
            per_budget = {}
            for budget in args.budgets:
                picked, used = select_rounds(row, ranked, budget)
                chunks: dict[int, list[int]] = defaultdict(list)
                for index, turns in picked:
                    chunks[index].extend(turns)
                chunks = {index: sorted(set(turns)) for index, turns in chunks.items()}
                prompt = reader_prompt(row, chunks, not args.no_cot)
                per_budget[budget] = coverage(row, chunks, evidence) | {
                    "rounds": len(picked),
                    "sessions": len(chunks),
                    "prompt_tokens_est": len(prompt) // 4,
                }
            return record | {
                "budgets": per_budget,
                "seconds": round(time.perf_counter() - started, 2),
            }
        picked, used = select_rounds(row, ranked, args.budgets[0])
        chunks = defaultdict(list)
        for index, turns in picked:
            chunks[index].extend(turns)
        chunks = {index: sorted(set(turns)) for index, turns in chunks.items()}
        record["retrieved_sessions"] = [
            row["haystack_session_ids"][index] for index in chunks
        ]
        record["rounds"] = len(picked)
    else:
        if args.mode == "compiler":
            plan = compiled_memory_plan(row, args.top_k, args.mode)
            picked_sessions = plan.ranked_session_indices[: args.top_k]
        else:
            picked_sessions = retrieve(row, args.top_k, args.mode)
        chunks = {
            index: list(range(len(row["haystack_sessions"][index])))
            for index in picked_sessions
        }
        record["retrieved_sessions"] = [
            row["haystack_session_ids"][index] for index in picked_sessions
        ]
    record |= coverage(row, chunks, evidence)
    prompt = reader_prompt(row, chunks, not args.no_cot, history_override=history_override)
    record["prompt_tokens_est"] = len(prompt) // 4
    if args.dry_run:
        return record | {
            "reader_prompt_chars": len(prompt),
            "seconds": round(time.perf_counter() - started, 2),
        }
    if args.inference_provider == "codex":
        return _codex_answer(row, prompt, record, args) | {
            "seconds": round(time.perf_counter() - started, 2)
        }
    if getattr(args, "reasoning_effort", "none") not in ("", "none", None):
        hypothesis, reader_cost, finish = openrouter(
            args.reader,
            prompt,
            args.reader_tokens,
            key,
            reasoning_effort=args.reasoning_effort,
        )
    else:
        hypothesis, reader_cost, finish = openrouter(
            args.reader,
            prompt,
            args.reader_tokens,
            key,
        )
    verdict, judge_cost, _ = openrouter(
        args.judge, judge_prompt(row, hypothesis), 10, key
    )
    return record | {
        "hypothesis": hypothesis,
        "finish_reason": finish,
        "autoeval_label": {"model": args.judge, "label": "yes" in verdict.lower()},
        "judge_reply": verdict.strip(),
        "reader": args.reader,
        "reasoning_effort": args.reasoning_effort,
        "cost_usd": round(reader_cost + judge_cost, 6),
        "seconds": round(time.perf_counter() - started, 2),
    }


def add_distractors(todo: list[dict], dev_rows: list[dict], count: int) -> None:
    """Pad each question's haystack with `count` sessions drawn (seeded by question id) from other
    development questions' haystacks: never an answer session of any of them, never one dated after
    the question. This is how LongMemEval-M grows a store; it mixes personas, so read the result as
    retrieval under noise, not as one user's long history."""
    answer_ids = {session_id for row in dev_rows for session_id in row.get("answer_session_ids") or []}
    pool: dict[str, tuple[list[dict], str]] = {}
    for row in dev_rows:
        for session_id, session, date in zip(
            row["haystack_session_ids"], row["haystack_sessions"], row["haystack_dates"]
        ):
            if session_id not in answer_ids:
                pool.setdefault(session_id, (session, date))
    dated = sorted((benchmark_timestamp(date, "haystack_dates"), session_id) for session_id, (_, date) in pool.items())
    for row in todo:
        asked = benchmark_timestamp(row["question_date"], "question_date")
        own = set(row["haystack_session_ids"])
        eligible = [session_id for when, session_id in dated if when <= asked and session_id not in own]
        for session_id in random.Random(row["question_id"]).sample(eligible, min(count, len(eligible))):
            session, date = pool[session_id]
            row["haystack_session_ids"] = [*row["haystack_session_ids"], session_id]
            row["haystack_sessions"] = [*row["haystack_sessions"], session]
            row["haystack_dates"] = [*row["haystack_dates"], date]


def evidence_turns(oracle: list[dict]) -> dict[str, set[tuple[str, int]]]:
    """question_id -> (session id, turn index) of every has_answer turn, from the oracle file."""
    marks: dict[str, set[tuple[str, int]]] = {}
    for row in oracle:
        sessions = row.get("haystack_sessions") or []
        ids = row.get("haystack_session_ids") or row.get("answer_session_ids") or []
        found: set[tuple[str, int]] = set()
        if len(ids) == len(sessions):
            for session_id, session in zip(ids, sessions):
                for index, turn in enumerate(session):
                    if isinstance(turn, dict) and turn.get("has_answer") is True:
                        found.add((session_id, index))
        marks[row["question_id"]] = found
    return marks


def _mean(values: list) -> float | None:
    values = [value for value in values if value is not None]
    return round(sum(values) / len(values), 4) if values else None


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def provenance(args: argparse.Namespace) -> dict:
    """What produced a result: code revision, exact prompt templates, models and split."""
    try:
        commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True,
                                text=True, check=True).stdout.strip()
        dirty = bool(subprocess.run(["git", "status", "--porcelain"], cwd=REPO, capture_output=True,
                                    text=True, check=True).stdout.strip())
    except (OSError, subprocess.CalledProcessError):
        commit, dirty = "unknown", None
    codex = args.inference_provider == "codex"
    return {
        "git_commit": commit,
        "git_dirty": dirty,
        "reader_prompt_sha256": _sha256(reader_template(not args.no_cot)),
        "reader_rules": str(args.reader_rules) if args.reader_rules else None,
        "judge_prompt_sha256": _sha256(json.dumps(JUDGE | {"abstention": ABSTENTION}, sort_keys=True)),
        "reader": args.codex_model if codex else args.reader,
        "judge": args.codex_model if codex else args.judge,
        "split": args.split,
    }


def summarize(rows: list[dict], args: argparse.Namespace) -> dict:
    labels = [1 if row["autoeval_label"]["label"] else 0 for row in rows]
    if not labels:
        raise ValueError("Cannot summarize an empty answer evaluation")
    interval = wilson_interval(sum(labels), len(labels))
    by_type: dict[str, list[int]] = defaultdict(list)
    for row, label in zip(rows, labels):
        by_type[row["question_type"]].append(label)
    abstention = [
        label for row, label in zip(rows, labels) if "_abs" in row["question_id"]
    ]
    return {
        "questions": len(rows),
        "accuracy": round(sum(labels) / len(labels), 4),
        "accuracy_ci95": [round(interval.low, 4), round(interval.high, 4)],
        "accuracy_ci_method": interval.method,
        "task_averaged_accuracy": round(
            sum(sum(v) / len(v) for v in by_type.values()) / len(by_type), 4
        ),
        "by_type": {
            t: {"accuracy": round(sum(v) / len(v), 4), "n": len(v)}
            for t, v in sorted(by_type.items())
        },
        "abstention": {
            "accuracy": round(sum(abstention) / len(abstention), 4),
            "n": len(abstention),
        }
        if abstention
        else None,
        "evidence_recall_at_k": _mean([row.get("evidence_recall") for row in rows]),
        "evidence_turn_coverage": _mean(
            [row.get("evidence_turn_coverage") for row in rows]
        ),
        "avg_prompt_tokens_est": _mean([row.get("prompt_tokens_est") for row in rows]),
        "cost_usd": None
        if args.inference_provider == "codex"
        else round(sum(row.get("cost_usd", 0) for row in rows), 4),
        "cost_basis": "Codex account quota; monetary cost not measured"
        if args.inference_provider == "codex"
        else "provider-reported USD",
        "answers_cut_off": sum(
            1 for row in rows if row.get("finish_reason") == "length"
        ),
        "answers_empty": sum(
            1 for row in rows if not (row.get("hypothesis") or "").strip()
        ),
        "reader_tokens": None
        if args.inference_provider == "codex"
        else args.reader_tokens,
        "reader_tokens_enforced": args.inference_provider != "codex",
        "judge_tokens": None if args.inference_provider == "codex" else 10,
        "judge_tokens_enforced": args.inference_provider != "codex",
        "reasoning_effort": args.codex_reasoning_effort
        if args.inference_provider == "codex"
        else args.reasoning_effort,
        "inference_provider": args.inference_provider,
        "model_names_are_requested": args.inference_provider == "codex",
        "mode": args.mode,
        "embedding": f"{args.embed}:{args.embed_model}"
        if args.mode in {"dense", "compiler"}
        else None,
        "context": "compiled" if args.mode == "dense" else args.context,
        "context_requested": getattr(args, "context_requested", args.context),
        "context_effective": "compiled" if args.mode == "dense" else args.context,
        "top_k": args.top_k if args.context in {"sessions", "compiled"} else None,
        "budget": args.budgets[0] if args.mode == "dense" or args.context in {"rounds", "pipeline"} else None,
        "distractors": getattr(args, "distractors", 0),
        "cot": not args.no_cot,
    } | provenance(args)


def _codex_manifest(
    args: argparse.Namespace, selected: list[dict], hashes: dict[str, str]
) -> dict:
    sources = [
        Path(__file__),
        REPO / "eval/codex_reader.py",
        REPO / "eval/longmemeval_recall.py",
        REPO / "eval/harness/metrics.py",
        REPO / "pyproject.toml",
        REPO / "uv.lock",
    ]
    sources.extend(sorted((REPO / "src/mnemosyne").rglob("*.py")))
    return {
        "schema": "mnemosyne.longmemeval.codex-run.v1",
        "runtime": {"python": sys.version, "platform": sys.platform},
        "dataset": {
            "reference_source": "https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned",
            "input_directory": str(args.data.parent.resolve()),
            "sha256": hashes,
        },
        "source_sha256": {
            str(path.relative_to(REPO)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sources
        },
        "configuration": {
            "inference_provider": "codex",
            "model": args.codex_model,
            "reasoning_effort": args.codex_reasoning_effort,
            "timeout_seconds": 180,
            "mode": args.mode,
            "context": "compiled" if args.mode == "dense" else args.context,
            "context_requested": getattr(args, "context_requested", args.context),
            "context_effective": "compiled" if args.mode == "dense" else args.context,
            "top_k": args.top_k,
            "budgets": args.budgets,
            "distractors": args.distractors,
            "cot": not args.no_cot,
            "split": args.split,
            "limit": args.limit,
            "workers": args.workers,
            "only_wrong_from": args.only_wrong_from,
            "timestamp_timezone": "UTC",
            "reader_tokens": None,
            "judge_tokens": None,
            "generation_token_caps_enforced": False,
            "temperature": None,
            "cost_usd": None,
            "cost_basis": "Codex account quota; monetary cost not measured",
            "judge_rule": "exact yes/no after trimming whitespace and ignoring case",
        },
        "selected_question_ids": [row["question_id"] for row in selected],
    }


def _bind_codex_manifest(out: Path, manifest: dict) -> str:
    path = out.with_suffix(".manifest.json")
    if path.exists():
        if json.loads(path.read_text(encoding="utf-8")) != manifest:
            raise ValueError(
                "Codex resume manifest differs from data, code or settings; use a new --run"
            )
    else:
        if any(
            out.with_suffix(suffix).exists()
            for suffix in (".jsonl", ".summary.json", ".failures.jsonl")
        ):
            raise ValueError(
                "Codex refuses to resume existing results without a matching manifest; use a new --run"
            )
        out.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2, sort_keys=True)
            handle.write("\n")
    return hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _validate_codex_resume(
    rows: list[dict], selected: list[dict], manifest_hash: str
) -> None:
    allowed = {row["question_id"] for row in selected}
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Codex result must be an object")
        qid = row.get("question_id")
        receipts = row.get("inference_receipts", {})
        if not isinstance(receipts, dict) or not isinstance(
            receipts.get("judge"), dict
        ):
            raise ValueError("Codex result lacks verified inference receipts")
        verdict = receipts["judge"].get("answer")
        grading = row.get("autoeval_label", {})
        label = grading.get("label") if isinstance(grading, dict) else None
        if (
            not isinstance(qid, str)
            or qid not in allowed
            or qid in seen
            or row.get("manifest_sha256") != manifest_hash
            or row.get("inference_provider") != "codex"
            or row.get("status") != "completed"
            or not isinstance(receipts.get("reader"), dict)
            or not isinstance(verdict, str)
            or verdict.strip().lower() not in {"yes", "no"}
            or type(label) is not bool
            or label != (verdict.strip().lower() == "yes")
        ):
            raise ValueError(
                "Codex result is unverified, duplicated, or outside its manifest; use a new --run"
            )
        seen.add(qid)


def _default_data_path() -> Path:
    candidates = [
        REPO / "_scratch" / "longmemeval" / "longmemeval_s_cleaned.json",
        REPO / "_scratch" / "benchmark-data" / "longmemeval_s_cleaned.json",
        HERE
        / "Mnemosyne"
        / "_scratch"
        / "benchmark-data"
        / "longmemeval_s_cleaned.json",
        HERE / "_scratch" / "benchmark-data" / "longmemeval_s_cleaned.json",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return candidates[0]


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--data", type=Path, default=_default_data_path())
    ap.add_argument(
        "--reader", default=GPT_4O_MINI, help="OpenRouter model that writes the answers"
    )
    ap.add_argument(
        "--judge",
        default=GPT_4O,
        help="OpenRouter model that grades them (official: gpt-4o-2024-08-06)",
    )
    ap.add_argument(
        "--inference-provider", choices=("openrouter", "codex"), default="openrouter"
    )
    ap.add_argument(
        "--codex-model",
        default=None,
        help="Codex model for independent reader and judge calls",
    )
    ap.add_argument(
        "--codex-reasoning-effort",
        choices=("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"),
    )
    ap.add_argument(
        "--reasoning-effort",
        choices=("none", "minimal", "low", "medium", "high", "xhigh", "max"),
        default=None,
        help="OpenRouter reasoning effort for the reader model (e.g. xhigh for claude-opus-5.5)",
    )
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="local directory for results, receipts and run manifest",
    )
    ap.add_argument(
        "--top-k",
        type=int,
        default=10,
        help="sessions handed to the reader (default 10)",
    )
    ap.add_argument(
        "--mode",
        choices=("default", "passages", "dense", "compiler"),
        default="default",
        help="Mnemosyne retrieval: default search, BM25 passages, dense channel, or multi-granularity compiler",
    )
    ap.add_argument(
        "--embed",
        choices=("cloud", "local"),
        default="cloud",
        help="embedding model for --mode dense/compiler: OpenRouter qwen3-embedding-8b, or Ollama on this PC",
    )
    ap.add_argument(
        "--embed-max-usd",
        type=float,
        default=1.00,
        help="refuse to embed more than this (estimate)",
    )
    ap.add_argument(
        "--context",
        choices=("sessions", "rounds", "compiled", "tools", "pipeline", "oracle"),
        default="sessions",
        help="store and hand over whole sessions (default), single rounds, compiled tiered context, "
        "tools: the product path (capture each turn, MemoryTools.search; --dry-run only), "
        "pipeline: rounds + consolidation + the production context compiler at --budget, "
        "or oracle: the labelled answer sessions only (reader control)",
    )
    ap.add_argument(
        "--budget",
        default="4000",
        help="round packing budget for dense mode or --context rounds (a comma list with --dry-run)",
    )
    ap.add_argument(
        "--no-cot",
        action="store_true",
        help="plain reader prompt instead of step by step",
    )
    ap.add_argument(
        "--reader-tokens",
        type=int,
        default=4000,
        help="OpenRouter maximum answer length; Codex generation caps are not enforced",
    )
    ap.add_argument(
        "--reader-rules",
        type=Path,
        help="text file of general answering rules inserted after the official instruction (recorded and hashed)",
    )
    ap.add_argument(
        "--only-wrong-from",
        default="",
        help="only the questions an earlier run (its --run name) got wrong",
    )
    ap.add_argument(
        "--distractors",
        type=int,
        default=0,
        help="pad each store with N non-answer sessions from other development questions, dated before "
        "the question (seeded by question id; --split dev, --context rounds or pipeline)",
    )
    ap.add_argument("--split", choices=("all", "dev", "heldout"), default="all")
    ap.add_argument(
        "--limit", type=int, default=0, help="only the first N questions (smoke test)"
    )
    ap.add_argument(
        "--workers", type=int, default=4, help="questions in flight at once"
    )
    ap.add_argument("--run", default="", help="run name; give the same one to resume")
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="retrieve and build prompts only, call no model (default/passages modes only)",
    )
    args = ap.parse_args()
    args.context_requested = args.context
    if args.mode == "dense" and args.context == "sessions":
        args.context = "compiled"
    if args.reader_rules:
        global READER_RULES
        READER_RULES = args.reader_rules.read_text(encoding="utf-8").strip()
        if "{" in READER_RULES or "}" in READER_RULES:
            raise SystemExit("--reader-rules must not contain braces")
    if args.dry_run and args.mode in {"dense", "compiler"}:
        raise SystemExit(
            f"--mode {args.mode} does not support --dry-run: missing vectors require model calls. "
            "Use --mode default or --mode passages for a dry run."
        )
    if args.context == "tools" and not (args.dry_run and args.mode in {"default", "passages"}):
        raise SystemExit("--context tools is a coverage track: use it with --dry-run and --mode default or passages")
    if args.inference_provider == "codex" and args.mode in {"dense", "compiler"}:
        raise SystemExit(
            "Codex inference supports --mode default or passages; dense embeddings require a separate provider"
        )
    if args.limit < 0 or args.top_k < 1 or args.workers < 1:
        ap.error("--limit must be non-negative; --top-k and --workers must be positive")
    try:
        args.budgets = [int(value) for value in str(args.budget).split(",") if value.strip()]
    except ValueError:
        ap.error("--budget must contain integer token counts")
    if not args.budgets or min(args.budgets) < 1:
        raise SystemExit("--budget must be positive token counts")
    if len(args.budgets) > 1 and not args.dry_run:
        raise SystemExit("several budgets only work with --dry-run")

    if args.reasoning_effort and args.reasoning_effort != "none" and args.reader_tokens <= 4000:
        args.reader_tokens = 32000

    key = (
        os.environ.get("OPENROUTER_API_KEY", "").strip()
        if args.inference_provider == "openrouter"
        else ""
    )
    if args.inference_provider == "openrouter" and not key:
        for env_path in (REPO / ".env", Path.home() / ".env"):
            if env_path.is_file():
                for line in env_path.read_text(encoding="utf-8").splitlines():
                    if line.startswith("OPENROUTER_API_KEY="):
                        candidate = line.split("=", 1)[1].strip().strip("\"'")
                        if candidate:
                            key = candidate
            if key:
                break
    if args.inference_provider == "openrouter" and not key and not args.dry_run:
        raise SystemExit("Set OPENROUTER_API_KEY first (or use --dry-run).")
    if not args.data.is_file():
        if (REPO / args.data).is_file():
            args.data = REPO / args.data
        else:
            fallback = _default_data_path()
            if fallback.is_file():
                args.data = fallback

    data_bytes = args.data.read_bytes()
    oracle_path = args.data.parent / "longmemeval_oracle.json"
    if not oracle_path.is_file():
        alt_oracle = REPO / "_scratch" / "longmemeval" / "longmemeval_oracle.json"
        if alt_oracle.is_file():
            oracle_path = alt_oracle
    oracle_bytes = oracle_path.read_bytes()
    hashes = {
        args.data.name: hashlib.sha256(data_bytes).hexdigest(),
        "longmemeval_oracle.json": hashlib.sha256(oracle_bytes).hexdigest(),
    }
    rows = json.loads(data_bytes)
    oracle = evidence_turns(json.loads(oracle_bytes))
    for row in rows:
        row["_evidence_turns"] = oracle.get(row["question_id"], set())
    splits = split_of([row["question_id"] for row in rows])
    todo = [
        row
        for row in rows
        if args.split == "all" or splits[row["question_id"]] == args.split
    ]
    out_dir = args.out_dir if args.out_dir is not None else HERE / "LongMemEval-results"
    if args.only_wrong_from:
        if args.split != "dev":
            raise SystemExit("--only-wrong-from needs --split dev: rerunning held-out misses tunes on the test set")
        earlier = out_dir / f"{args.only_wrong_from}.jsonl"
        wrong = {
            record["question_id"]
            for record in (
                json.loads(line)
                for line in earlier.read_text(encoding="utf-8").splitlines()
                if line.strip()
            )
            if not record["autoeval_label"]["label"]
        }
        todo = [row for row in todo if row["question_id"] in wrong]
    if args.limit:
        todo = todo[: args.limit]
    if not todo:
        raise SystemExit("No questions selected")
    for row in todo:
        benchmark_timestamp(row["question_date"], "question_date")
        if len(row["haystack_dates"]) != len(row["haystack_sessions"]) or len(
            row["haystack_session_ids"]
        ) != len(row["haystack_sessions"]):
            raise ValueError(
                "haystack_dates, haystack_session_ids and haystack_sessions must align"
            )
        for date in row["haystack_dates"]:
            benchmark_timestamp(date, "haystack_dates")
    if args.distractors:
        if args.distractors < 0 or args.split != "dev" or args.context not in {"rounds", "pipeline"}:
            raise SystemExit("--distractors needs a positive count, --split dev and --context rounds or pipeline")
        add_distractors(todo, [row for row in rows if splits[row["question_id"]] == "dev"], args.distractors)

    shape = (
        f"compiled{args.top_k}"
        if args.context == "compiled"
        else (f"top{args.top_k}" if args.context == "sessions" else f"{args.context}{args.budgets[0]}")
    )
    if args.mode == "dense":
        shape = f"compiled{args.top_k}-budget{args.budgets[0]}"
    if args.distractors:  # a different store: never resume into, or overwrite, the unpadded run
        shape += f"-distractors{args.distractors}"
    model_name = (
        (args.codex_model or "codex-default")
        if args.inference_provider == "codex"
        else args.reader
    )
    run = args.run or f"{args.mode}-{shape}-{model_name.split('/')[-1]}-{args.split}"
    if Path(run).name != run or run in {".", ".."}:
        ap.error("--run must be a filename, not a path")
    out = out_dir / f"{run}.jsonl"
    manifest_hash = None
    if (
        args.inference_provider != "codex"
        and not args.dry_run
        and out.with_suffix(".manifest.json").exists()
    ):
        raise ValueError(
            "This run has a Codex manifest; use a new --run for a different inference provider"
        )
    if args.inference_provider == "codex" and not args.dry_run:
        manifest_hash = _bind_codex_manifest(out, _codex_manifest(args, todo, hashes))
        failures_path = out.with_suffix(".failures.jsonl")
        if failures_path.exists() and failures_path.stat().st_size:
            raise ValueError(
                "Codex run contains failed attempts; retained receipts require a new --run"
            )
    done: list[dict] = []
    if not args.dry_run and out.exists():
        done = [
            json.loads(line)
            for line in out.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if args.inference_provider == "codex":
            _validate_codex_resume(done, todo, manifest_hash)
        finished = {row["question_id"] for row in done}
        todo = [row for row in todo if row["question_id"] not in finished]
        print(f"resuming {run}: {len(done)} done, {len(todo)} to go", flush=True)
    out.parent.mkdir(parents=True, exist_ok=True)

    if args.mode in {"dense", "compiler"}:
        if args.context not in {"sessions", "compiled"}:
            raise SystemExit(
                f"--mode {args.mode} ranks sessions; use it with --context sessions or --context compiled"
            )
        global EMBEDDER
        cache = open_cache(args.embed, out_dir, key)
        texts = [query_text(row["question"]) for row in todo] + [
            "\n".join(f"{turn['role']}: {turn['content']}" for turn in session)
            for row in todo
            for session in row["haystack_sessions"]
        ]
        count, usd = cache.estimate_usd(texts)
        print(
            f"embeddings ({args.embed}, {cache.model}): {count:,} texts to embed, estimated ${usd:.2f}",
            flush=True,
        )
        if usd > args.embed_max_usd:
            raise SystemExit(
                f"embedding estimate ${usd:.2f} is above --embed-max-usd {args.embed_max_usd}"
            )
        cache.ensure(texts, label="embedding")
        print(
            f"embedded {cache.tokens / 1e6:.2f} M tokens for ${cache.cost:.3f}",
            flush=True,
        )
        EMBEDDER = CachedProvider(cache)
        args.embed_model = cache.model

    started, new, failures = time.perf_counter(), [], []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [
            pool.submit(run_one, row, splits[row["question_id"]], args, key)
            for row in todo
        ]
        for count, future in enumerate(as_completed(futures), 1):
            record = future.result()
            if args.dry_run:
                new.append(record)
                if count % 50 == 0 or count == len(todo):
                    print(
                        f"{count}/{len(todo)} {time.perf_counter() - started:.0f}s",
                        flush=True,
                    )
                continue
            if manifest_hash is not None:
                record["manifest_sha256"] = manifest_hash
            if record.get("status") == "failed":
                failures.append(record)
                with out.with_suffix(".failures.jsonl").open(
                    "a", encoding="utf-8"
                ) as handle:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                print(
                    f"{record['question_id']}: failed ({record['error_type']}); receipts retained",
                    flush=True,
                )
                continue
            new.append(record)
            with out.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            scored = done + new
            right = sum(1 for row in scored if row["autoeval_label"]["label"])
            cost = (
                "Codex account quota; cost not measured"
                if args.inference_provider == "codex"
                else (f"spent ${sum(row.get('cost_usd', 0) for row in scored):.3f}")
            )
            print(
                f"{len(scored)}/{len(done) + len(todo)} accuracy {right / len(scored):.3f} "
                f"{cost} "
                f"{time.perf_counter() - started:.0f}s",
                flush=True,
            )

    if args.dry_run:
        if args.context == "pipeline":
            report = {
                str(budget): {
                    stage: {
                        "evidence_turn_coverage": _mean([row["budgets"][budget][stage]["evidence_turn_coverage"] for row in new]),
                        "evidence_turns_verbatim": sum(row["budgets"][budget][stage]["evidence_turns_verbatim"] for row in new),
                        "evidence_turns_derived_only": sum(
                            row["budgets"][budget][stage]["evidence_turns_derived_only"] for row in new
                        ),
                    }
                    for stage in ("before_packing", "after_packing")
                }
                | {
                    "evidence_turns": sum(row["budgets"][budget]["after_packing"]["evidence_turns"] for row in new),
                    "avg_items": _mean([row["budgets"][budget]["items"] for row in new]),
                    "avg_context_tokens_est": _mean([row["budgets"][budget]["context_tokens_est"] for row in new]),
                }
                for budget in args.budgets
            } | {
                "ingest_ms_p50": _percentile([row["ingest_ms"] for row in new], 50),
                "retrieve_ms_p50": _percentile([row["retrieve_ms"] for row in new], 50),
                "retrieve_ms_p95": _percentile([row["retrieve_ms"] for row in new], 95),
                "avg_store_evidence": _mean([row["store"]["evidence"] for row in new]),
                "avg_store_observations": _mean([row["store"]["observations"] for row in new]),
                "assertions_by_status": dict(
                    sum((Counter(row["store"]["assertions_by_status"]) for row in new), Counter())
                ),
            }
        elif args.context == "tools":
            report = {
                str(budget): {
                    "gold_session_coverage": _mean([row["budgets"][budget]["evidence_recall"] for row in new]),
                    "evidence_turn_coverage": _mean([row["budgets"][budget]["evidence_turn_coverage"] for row in new]),
                    "evidence_turns_verbatim": sum(row["budgets"][budget]["evidence_turns_verbatim"] for row in new),
                    "evidence_turns_derived_only": sum(
                        row["budgets"][budget]["evidence_turns_derived_only"] for row in new
                    ),
                    "evidence_turns": sum(row["budgets"][budget]["evidence_turns"] for row in new),
                    "avg_used_tokens": _mean([row["budgets"][budget]["used_tokens"] for row in new]),
                    "policy": new[0]["budgets"][budget]["policy"],
                }
                for budget in args.budgets
            }
        elif args.context == "rounds":
            report = {
                str(budget): {
                    "gold_session_coverage": _mean(
                        [row["budgets"][budget]["evidence_recall"] for row in new]
                    ),
                    "evidence_turn_coverage": _mean(
                        [
                            row["budgets"][budget]["evidence_turn_coverage"]
                            for row in new
                        ]
                    ),
                    "all_evidence_turns_share": _mean(
                        [
                            None
                            if row["budgets"][budget]["all_evidence_turns"] is None
                            else float(row["budgets"][budget]["all_evidence_turns"])
                            for row in new
                        ]
                    ),
                    "avg_rounds": _mean(
                        [row["budgets"][budget]["rounds"] for row in new]
                    ),
                    "avg_sessions": _mean(
                        [row["budgets"][budget]["sessions"] for row in new]
                    ),
                    "avg_prompt_tokens_est": _mean(
                        [row["budgets"][budget]["prompt_tokens_est"] for row in new]
                    ),
                }
                for budget in args.budgets
            }
        else:
            report = {
                "gold_session_coverage": _mean([row["evidence_recall"] for row in new]),
                "evidence_turn_coverage": _mean(
                    [row["evidence_turn_coverage"] for row in new]
                ),
                "all_evidence_turns_share": _mean(
                    [
                        None
                        if row["all_evidence_turns"] is None
                        else float(row["all_evidence_turns"])
                        for row in new
                    ]
                ),
                "avg_prompt_tokens_est": _mean(
                    [row["prompt_tokens_est"] for row in new]
                ),
            }
        report = {
            "questions": len(new),
            "context": "compiled" if args.mode == "dense" else args.context,
            "context_requested": args.context_requested,
            "context_effective": "compiled" if args.mode == "dense" else args.context,
            "distractors": args.distractors,
            "mode": args.mode,
            "seconds": round(time.perf_counter() - started, 1),
            "coverage": report,
        } | provenance(args)
        if args.run:
            out.with_suffix(".dryrun.json").write_text(
                json.dumps(report, indent=1), encoding="utf-8"
            )
        print(json.dumps(report, indent=1))
        return
    if failures:
        raise SystemExit(
            f"{len(failures)} Codex attempts failed; no aggregate score published; inspect {out.with_suffix('.failures.jsonl')}"
        )
    summary = summarize(done + new, args)
    if manifest_hash is not None:
        summary["manifest_sha256"] = manifest_hash
        summary["complete"] = True
    out.with_suffix(".summary.json").write_text(
        json.dumps(summary, indent=1), encoding="utf-8"
    )
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()

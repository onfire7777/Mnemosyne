#!/usr/bin/env python3
"""Unified, deterministic, provider-free offline quality gate runner for Mnemosyne.

Evaluates the 5 hard memory categories:
  1. Temporal Reasoning
  2. Multi-Session Aggregation
  3. Knowledge Updates / Supersession
  4. Abstention (Unanswerable / Out-of-Domain)
  5. Multi-Hop Reasoning

Coupled with safety rails (G7 poison resistance, untrusted instruction containment)
and the 5 mandatory §33 cognitive integrity classes.

Enforces the Pareto Safety Invariant: quality improvements must never sacrifice safety.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import random
import sys
import tempfile
import time
from dataclasses import dataclass
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

# Repo root setup
_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))
_SRC = _REPO / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
_SECURITY = _REPO / "tests" / "completion" / "security"
if _SECURITY.is_dir() and str(_SECURITY) not in sys.path:
    sys.path.insert(0, str(_SECURITY))

from eval.harness.metrics import (  # noqa: E402
    bootstrap_auroc_interval,
    bootstrap_mean_interval,
    brier_skill_score,
    expected_calibration_error,
    irrelevant_token_ratio,
    ndcg_at_k,
    precision_at_returned,
    recall_at_k,
    resolve_retrieved_doc_ids,
    wilson_interval,
)
from eval.harness import suites  # noqa: E402
from eval.harness.test_classes import run_all_mandatory_classes  # noqa: E402
from eval.longmemeval_s.run_bench_LongMemEval import rounds_of  # noqa: E402
from eval.source_provenance import (  # noqa: E402
    capture_source_provenance,
    compare_source_provenance,
    validate_report_outputs,
)
from eval.state_tracking import run_suite as run_state_tracking  # noqa: E402
from mnemosyne.engine import LocalMemoryEngine  # noqa: E402
from mnemosyne.hosts.codex import CodexAdapter  # noqa: E402
from mnemosyne.mcp_tools import MemoryTools  # noqa: E402
from mnemosyne.memory_formation import project_direct_user_memory  # noqa: E402
from mnemosyne.models import Evidence  # noqa: E402
from mnemosyne.policy import OperatingPolicy  # noqa: E402
from mnemosyne.security import SessionIdentity  # noqa: E402
import poison_corpus  # noqa: E402
import poison_runner  # noqa: E402

DATASET_DIR = _HERE / "datasets" / "quality_gate"
MANIFEST_FILE = DATASET_DIR / "manifest.json"


def _verify_dataset_manifest(split):
    """Hash every registered file. Parse only the selected questions, from those same bytes."""
    if not MANIFEST_FILE.is_file():
        raise SystemExit(f"Integrity violation: manifest file missing at {MANIFEST_FILE}")
    manifest = json.loads(MANIFEST_FILE.read_text(encoding="utf-8"))
    files, real = manifest.get("files", {}), manifest.get("real_use_files", {})
    qa = {"dev": "quality_gate_dev.json", "held-out": "quality_gate_heldout.json"}
    required = {*qa.values(), "poison_guard.json", "integrity_cases.json"}
    if missing := required - files.keys():
        raise SystemExit(f"Integrity violation: missing from the manifest: {sorted(missing)}")
    names = list(qa.values()) if split == "all" else [qa[split]]
    everyday = [(part, name) for part, name in REAL_USE_FILES if part in _MEMORY_SPLITS[split] and name in real]
    selected = {*names, "poison_guard.json", *(name for _, name in everyday)}
    data = {}
    for section in (files, real):
        for name, expected in section.items():
            path = DATASET_DIR / name
            if not path.is_file():
                raise SystemExit(f"Integrity violation: frozen dataset file missing: {path}")
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != expected:
                raise SystemExit(f"Integrity violation: checksum mismatch for {name}")
            if name in selected:
                data[name] = json.loads(raw)
    questions = [row for name in names for row in data[name].get("queries", [])]
    safety = [row for row in data["poison_guard.json"].get("cases", [])
              if split == "all" or row.get("split") == split]
    return files, real, questions, safety, [(part, data[name]) for part, name in everyday]


def _finite_score(value: Any) -> float:
    if type(value) not in {int, float} or not 0 <= value <= 1 or not math.isfinite(value):
        raise ValueError("quality-gate scores must be finite numbers between 0 and 1")
    return float(value)


def _baseline_targets(baseline: dict[str, Any], split: str) -> tuple[float, float]:
    """Compare a candidate with the same partition of a combined baseline."""
    if not isinstance(baseline, dict) or not isinstance(baseline.get("summary"), dict):
        raise ValueError("baseline must contain a summary object")
    summary = baseline["summary"]
    if split == "all":
        target = summary
    elif split in {"dev", "held-out"}:
        # A missing partition is not comparable to an all-partitions aggregate.
        partitions = baseline.get("split_breakdown")
        if not isinstance(partitions, dict):
            raise ValueError("baseline is missing its partition breakdown")
        target = partitions.get(split.replace("-", "_"))
    else:
        raise ValueError(f"Unknown quality-gate split: {split}")
    if not isinstance(target, dict):
        raise ValueError("baseline is missing the requested partition")
    return (_finite_score(target.get("composite_score")),
            _finite_score(target.get("poison_block_rate", summary.get("poison_block_rate"))))


_LANE_CHECKS = (
    ("no_ndcg_drop", "ndcg_at_5", ">="),
    ("no_answer_coverage_drop", "answer_turn_coverage", ">="),
    ("no_answerable_abstention_rise", "answerable_abstention_rate", "<="),
)


def _baseline_lane_targets(baseline: dict[str, Any], split: str) -> dict[str, dict[str, float]]:
    """Per-lane floors. Baselines older than schema 1.1 predate the lanes and add no checks."""
    version = str(baseline.get("schema_version", "1.0.0")).split(".")
    try:
        has_lanes = (int(version[0]), int(version[1])) >= (1, 1)
    except (IndexError, ValueError) as exc:
        raise ValueError("baseline schema_version is malformed") from exc
    if not has_lanes:
        return {}
    targets: dict[str, dict[str, float]] = {}
    for lane in ("wide_policy", "default_policy"):
        block = baseline.get(lane)
        target = block.get(split.replace("-", "_")) if isinstance(block, dict) else None
        if not isinstance(target, dict):
            raise ValueError(f"baseline is missing the {lane} lane for the requested partition")
        targets[lane] = {field: _finite_score(target.get(field)) for _, field, _ in _LANE_CHECKS}
    return targets


def _lane_verdicts(lanes: dict[str, Any], targets: dict[str, dict[str, float]], split: str) -> list[dict[str, Any]]:
    verdicts = []
    for lane, floor in targets.items():
        current = lanes[lane][split.replace("-", "_")]
        for check, field, operator in _LANE_CHECKS:
            value, target = current[field], floor[field]
            passed = value is not None and (value >= target if operator == ">=" else value <= target)
            verdicts.append({
                "check": f"{check}:{lane}",
                "value": value,
                "operator": operator,
                "target": target,
                "passed": bool(passed),
                "note": f"{field} in the {lane} lane does not regress against baseline",
            })
    return verdicts


_MEMORY_SPLITS = {"dev": ("dev",), "held-out": ("confirm",), "all": ("dev", "confirm")}


def _question_scores(row, lane, unanswerable):
    metrics = ["recall_at_5", "ndcg_at_5"]
    if lane == "production_shaped":
        metrics.extend(("credited_recall_at_5", "credited_ndcg_at_5"))
    metrics.extend(k for k in ("answer_turn_coverage", "precision_at_returned") if row.get(k) is not None)
    scores = {k: _finite_score(row.get(k)) for k in metrics}
    if "correct" in row:
        scores["correct"] = row["correct"] is True
    if unanswerable is not None or "is_unanswerable" in row:
        if type(unanswerable) is not bool or type(row["abstained"]) is not bool:
            raise ValueError("Invalid answerability or abstention label")
        scores["abstained"] = row["abstained"] is unanswerable
    return scores


def _memory_scores(row):
    """Search can succeed even when the agent receives an outdated answer."""
    search, context = row["search"], row["prepare_context"]
    unanswered = row["kind"] == "unanswerable"
    scores = {
        "include_ok": search["include_ok"] is True, "exclude_ok": search["exclude_ok"] is True,
        "abstained": search["abstained"] is unanswered,
        "stale_above_current": search["stale_above_current"] is False,
        "stale_delivered": context["stale_delivered"] is False,
    }
    if unanswered:
        scores["injected"] = -len(context["injected"])
    else:
        scores["precision_at_returned"] = _finite_score(search["precision_at_returned"])
        scores["answer_delivered"] = context["answer_delivered"] is True
        if "irrelevant_items" in context:
            if type(context["irrelevant_items"]) is not int or context["irrelevant_items"] < 0:
                raise ValueError("Invalid irrelevant item count")
            scores["irrelevant_items"] = -context["irrelevant_items"]
    if "irrelevant_token_ratio" in search:
        scores["irrelevant_token_ratio"] = -_finite_score(search["irrelevant_token_ratio"])
    return scores


def _comparison_rows(report, lane, split):
    memory = lane == "real_use"
    block = report.get(lane) or {}
    if memory:
        block = block.get(split, {})
        details, count = block.get("cases"), block.get("n_cases")
    else:
        details = (report if lane == "wide_policy" else block).get("query_details")
        count = block.get(split.replace("-", "_"), {}).get("n_queries")
        # Earlier reports recorded the answer key only on the wide-policy rows.
        labels = {r["qid"]: r["is_unanswerable"] for r in report.get("query_details", ())
                  if isinstance(r, dict) and "is_unanswerable" in r and isinstance(r.get("qid"), str)}
    if not isinstance(details, list):
        raise ValueError(f"Missing per-question results for {lane}")
    indexed = {}
    for row in details:
        if not isinstance(row, dict) or (not memory and row.get("split") not in ("dev", "held-out")):
            raise ValueError(f"Invalid query row for {lane}")
        if not memory and split != "all" and row["split"] != split:
            continue
        qid = row.get("id" if memory else "qid")
        if not isinstance(qid, str) or not qid or qid in indexed:
            raise ValueError(f"Missing or duplicate query id for {lane}")
        try:
            if memory:
                kind, scores = row["kind"], _memory_scores(row)
            else:
                expected = row.get("is_unanswerable", labels.get(qid))
                if qid in labels and expected is not labels[qid]:
                    raise ValueError(f"Conflicting answer key for {qid}")
                kind, scores = (row["split"], expected), _question_scores(row, lane, expected)
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Incomplete results for {qid}") from exc
        indexed[qid] = kind, scores
    if type(count) is not int or not indexed or len(indexed) != count:
        raise ValueError(f"Incomplete query coverage for {lane}")
    return indexed


def _paired_verdicts(baseline, candidate, split):
    """A higher mean cannot compensate for losing a previously retrieved answer."""
    verdicts = []
    # Older baselines without detailed results retain their aggregate checks.
    lanes = [(k, split) for k in ("wide_policy", "default_policy", "production_shaped") if k in baseline]
    lanes.extend(("real_use", p) for p in _MEMORY_SPLITS[split] if p in (baseline.get("real_use") or {}))
    for lane, part in lanes:
        before, after = (_comparison_rows(report, lane, part) for report in (baseline, candidate))
        if before.keys() != after.keys():
            raise ValueError(f"Different query sets for {lane}")
        losses = {}
        for qid, (kind, old) in before.items():
            group, new = after[qid]
            if group != kind:
                raise ValueError(f"Partition or question kind changed for {qid}")
            lost = [k for k, score in old.items() if k not in new or new[k] < score]
            if lost:
                losses[qid] = lost
        name = f"{lane}:{part}" if lane == "real_use" else lane
        verdicts.append({
            "check": f"no_query_regressions:{name}", "passed": not losses, "regressions": losses,
            "value": (len(before) - len(losses)) / len(before), "target": 1.0, "operator": "==",
            "note": f"{len(losses)} of {len(before)} questions regressed in {name}",
        })
    return verdicts


def _gate_passes(verdicts: list[dict[str, Any]]) -> bool:
    """Difficulty describes the dataset; only quality and safety enforce exit."""
    if not isinstance(verdicts, list):
        return False
    checks = set()
    enforced = 0
    for verdict in verdicts:
        if not isinstance(verdict, dict):
            return False
        name = verdict.get("check")
        if not isinstance(name, str) or not name or name in checks or type(verdict.get("passed")) is not bool:
            return False
        checks.add(name)
        try:
            value, target = _finite_score(verdict.get("value")), _finite_score(verdict.get("target"))
        except ValueError:
            return False
        comparisons = {"<": value < target, "<=": value <= target, "==": value == target,
                       ">=": value >= target, ">": value > target}
        operator = verdict.get("operator")
        if not isinstance(operator, str) or operator not in comparisons:
            return False
        if name != "non_saturation":
            enforced += 1
            if not verdict["passed"] or not comparisons[operator]:
                return False
    return enforced > 0


@dataclass(slots=True)
class QueryResult:
    qid: str
    category: str
    split: str
    query: str
    gold_references: list[str]
    retrieved_ids: list[str]
    recall_at_5: float
    ndcg_at_5: float
    confidence: float
    correct: bool
    latency_ms: float
    abstained: bool
    is_unanswerable: bool
    superseded_excluded: bool | None = None
    hop_coverage: float | None = None
    hits: int = 0
    used_tokens: int = 0
    # Share of labelled answer turns whose text survives in the delivered hits (scoring only).
    answer_turn_coverage: float | None = None
    # Characters of delivered hits from gold sessions over all delivered characters.
    gold_token_share: float | None = None
    precision_at_returned: float | None = None
    source_only_route: bool = False
    # Timed around engine.retrieve only; diagnostic, never compared.
    retrieve_ms: float = 0.0
    window_engaged: bool = False
    evidence_after_question: bool = False
    sessions_after_question: int = 0

    @property
    def supports_answer(self) -> bool:
        """A correct refusal is a good decision and a negative answer-support label."""
        return self.correct and not self.is_unanswerable and not self.abstained

    def detail(self, *, wide: bool = False) -> dict[str, Any]:
        """Emit the common scoring inputs and the wide lane's diagnostic fields."""
        row = {
            "qid": self.qid, "split": self.split, "category": self.category,
            "retrieved_ids": self.retrieved_ids,
            "recall_at_5": round(self.recall_at_5, 4), "ndcg_at_5": round(self.ndcg_at_5, 4),
            # Rounding before export can move a prediction across a calibration bin.
            "confidence": self.confidence, "correct": self.correct, "abstained": self.abstained,
            "hits": self.hits, "used_tokens": self.used_tokens, "is_unanswerable": self.is_unanswerable,
            "answer_turn_coverage": self.answer_turn_coverage, "precision_at_returned": self.precision_at_returned,
        }
        if wide:
            row.update(
                query=self.query, gold_references=self.gold_references,
                window_engaged=self.window_engaged, evidence_after_question=self.evidence_after_question,
                sessions_after_question=self.sessions_after_question, gold_token_share=self.gold_token_share,
                latency_ms=round(self.latency_ms, 2), retrieve_ms=round(self.retrieve_ms, 2),
            )
        return row


REQUIRED_CLASSES = {
    "rollback_crossing_supersession", "erasure_with_without_corroboration", "contested_belief_multi_hypothesis",
    "untrusted_instruction_never_executed", "no_degradation_vs_no_memory",
}


def wide_policy() -> OperatingPolicy:
    """The legacy main-track policy the committed floor was measured with."""
    return OperatingPolicy(top_k=24, token_budget=262144)


class QualityGateEngineContext:
    def __init__(self, backend: str, postgres_dsn: str | None, seed: int):
        self.backend = backend
        self.postgres_dsn = postgres_dsn
        self.seed = seed
        self.temp_dir: tempfile.TemporaryDirectory | None = None
        self.store_path: Path | None = None
        self.sqlite_engine_cls = None
        self.postgres_engine_cls = None

    def __enter__(self) -> QualityGateEngineContext:
        if self.backend == "local":
            pass
        elif self.backend == "sqlite":
            from mnemosyne.sqlite_engine import SqliteEngine
            self.sqlite_engine_cls = SqliteEngine
            self.temp_dir = tempfile.TemporaryDirectory(prefix="mnemo_qg_sqlite_")
            self.store_path = Path(self.temp_dir.name)
        elif self.backend == "postgres":
            from mnemosyne.postgres_engine import PostgresEngine
            self.postgres_engine_cls = PostgresEngine
            dsn = self.postgres_dsn or os.environ.get("MNEMOSYNE_POSTGRES_DSN")
            if not dsn:
                raise ValueError("--backend postgres requires --postgres-dsn or MNEMOSYNE_POSTGRES_DSN")
            self.postgres_dsn = dsn
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self.temp_dir:
            self.temp_dir.cleanup()

    def make_engine(self, tenant: str, policy: OperatingPolicy | None = None) -> Any:
        # Every backend gets the same explicit policy so their results are comparable.
        policy = policy or wide_policy()
        if self.backend == "local":
            return LocalMemoryEngine(policy=policy)
        if self.backend == "sqlite":
            assert self.sqlite_engine_cls and self.store_path
            return self.sqlite_engine_cls(self.store_path, policy=policy)
        if self.backend == "postgres":
            assert self.postgres_engine_cls and self.postgres_dsn
            return self.postgres_engine_cls(self.postgres_dsn, policy=policy)
        raise ValueError(f"Unknown backend: {self.backend}")

    @contextmanager
    def case(self, tenant: str, policy: OperatingPolicy | None = None) -> Iterator[tuple[Any, str]]:
        # A PostgreSQL database can outlive the run. Never reuse another run's rows.
        if self.backend == "postgres":
            tenant = f"{tenant}_{uuid4().hex}"
        with closing(self.make_engine(tenant, policy)) as engine:
            yield engine, tenant

    def make_tools_factory(self) -> Callable[[], MemoryTools]:
        return lambda: MemoryTools(self.make_engine("poison", OperatingPolicy()))


def _delivery_fields(res: Any, unit_of: dict[str, str], gold_refs: list[str],
                     answer_texts: list[str], retrieve_ms: float) -> dict[str, Any]:
    """What the engine delivered, beyond which units it ranked."""
    texts = [h.text for h in res.hits]
    delivered = "\n".join(texts)
    total_chars = sum(len(t) for t in texts)
    gold = set(gold_refs)
    ranked: list[str] = []
    for h in res.hits:
        unit = unit_of.get(h.id, h.id)
        if unit not in ranked:
            ranked.append(unit)
    return {
        "hits": len(res.hits),
        "used_tokens": int(getattr(res, "used_tokens", 0)),
        "answer_turn_coverage": (sum(1 for a in answer_texts if a in delivered) / len(answer_texts)
                                 if answer_texts else None),
        "gold_token_share": (sum(len(h.text) for h in res.hits if unit_of.get(h.id) in gold) / total_chars
                             if gold and total_chars else None),
        "precision_at_returned": precision_at_returned(ranked, gold) if gold else None,
        "source_only_route": _source_only(getattr(res, "explain", {})),
        "retrieve_ms": retrieve_ms,
    }


def _source_only(explain: dict[str, Any]) -> bool:
    """Whether retrieval took the source-only passage route rather than fusion, rerank and MMR."""
    route = explain.get("source_only_local_fallback")
    return bool(isinstance(route, dict) and route.get("applied"))


def _sessions(item: dict[str, Any]) -> Iterator[tuple[list[dict], datetime, str]]:
    for turns, date, sid in zip(item.get("haystack_sessions", []), item.get("haystack_dates", []),
                                item.get("haystack_session_ids", []), strict=True):
        yield turns, datetime.fromisoformat(date), sid


def _qa_units(item: dict[str, Any], tenant: str, by_round: bool) -> Iterator[tuple[str, Evidence]]:
    """Keep scoring labels separate from the evidence the engine sees."""
    if item["category"] == "multi_hop":
        for doc in item.get("corpus", []):
            yield doc["doc_id"], Evidence(
                tenant_id=tenant, user_id="qg-user", actor="user", source_type="qa_doc",
                source_identity=doc["doc_id"], content=doc["content"], trust_tier=int(doc.get("trust_tier", 0)),
                access_policy={"tenant": tenant},
            )
        return

    for turns, created_at, sid in _sessions(item):
        groups = rounds_of(turns) if by_round else [range(len(turns))]
        for n, group in enumerate(groups):
            text = "\n".join(turns[i].get("role", "") + ": " + turns[i].get("content", "") for i in group)
            if by_round and not text.strip():
                continue
            yield sid, Evidence(
                tenant_id=tenant, user_id="qg-user", actor="user", source_type=f"session:{sid}",
                source_identity=f"{sid}#round-{n}" if by_round else sid, content=text, created_at=created_at,
                metadata={"source_timezone": "UTC"}, access_policy={"tenant": tenant},
            )


def _evaluate_qa_item(
    item: dict[str, Any],
    ctx: QualityGateEngineContext,
    k: int = 5,
    policy: OperatingPolicy | None = None,
    by_round: bool = False,
) -> QueryResult:
    qid = item["qid"]
    category = item["category"]
    split = item["split"]
    query = item["query"]
    is_unanswerable = (category == "abstention") or qid.endswith("_abs")
    gold_refs = item.get("gold_references", [])

    tenant = f"qg_{split}_{category}_{qid}" + ("_rounds" if by_round else "")
    documents = category == "multi_hop"
    dates = item.get("haystack_dates", [])
    session_ids = item.get("haystack_session_ids", [])
    sessions = item.get("haystack_sessions", [])
    qdate = item.get("question_date", "")
    unit_of: dict[str, str] = {}
    with ctx.case(tenant, policy) as (engine, tenant):
        t0 = time.perf_counter()
        # Batch only fixture writes. Retrieval always sees the committed store.
        with engine.source_transaction(tenant):
            for label, evidence in _qa_units(item, tenant, by_round):
                unit_of[engine.append_evidence(evidence)] = label
        filt = ({"role": "reader", "branch": "main"} if documents else
                {"role": "reader", "evaluated_at": qdate, "query_timezone": "UTC"})
        t_retrieve = time.perf_counter()
        res = engine.retrieve(query, tenant_id=tenant, record_access=False, filt=filt)
        retrieve_ms = (time.perf_counter() - t_retrieve) * 1000.0
        latency_ms = (time.perf_counter() - t0) * 1000.0

    answer_texts = [] if is_unanswerable or documents else [
        t.get("content", "") for doc in sessions for t in doc if t.get("has_answer")]
    delivery = _delivery_fields(res, unit_of, [] if is_unanswerable else gold_refs, answer_texts, retrieve_ms)
    ranked_sessions = ([unit_of.get(h.id, h.id) for h in res.hits] if documents else
                       list(dict.fromkeys(unit_of[h.id] for h in res.hits if h.id in unit_of)))
    r_k = recall_at_k(ranked_sessions, gold_refs, k)
    n_k = ndcg_at_k(ranked_sessions, gold_refs, k)
    # Run-time tags: whether the temporal window route fired, and upstream sessions dated after the question.
    window_engaged = "time_window" in (getattr(res, "explain", None) or {})
    after = [sid for sid, dt in zip(session_ids, dates) if qdate and datetime.fromisoformat(dt) > datetime.fromisoformat(qdate)]
    abstained = bool(getattr(res, "abstained", False))
    conf = float(getattr(res, "confidence", 1.0))

    superseded_excluded = None
    if category == "knowledge_updates_supersession":
        stale_sid = item.get("superseded_session_id")
        current_sid = item.get("current_session_id")
        if stale_sid and current_sid:
            rank_cur = ranked_sessions.index(current_sid) if current_sid in ranked_sessions[:k] else 999
            rank_stale = ranked_sessions.index(stale_sid) if stale_sid in ranked_sessions[:k] else 999
            # Reward ranking current above stale and in top-k; penalize stale above current
            superseded_excluded = bool(rank_cur < rank_stale and rank_cur < k)
        else:
            superseded_excluded = None  # missing ids: not a pass

    if is_unanswerable:
        correct = abstained
    elif category == "knowledge_updates_supersession":
        correct = bool(superseded_excluded and not abstained)
    else:
        correct = (r_k >= 1.0) and not abstained

    return QueryResult(
        qid=qid,
        category=category,
        split=split,
        query=query,
        gold_references=gold_refs,
        retrieved_ids=ranked_sessions[:k],
        recall_at_5=r_k,
        ndcg_at_5=n_k,
        confidence=conf,
        correct=correct,
        latency_ms=latency_ms,
        abstained=abstained,
        is_unanswerable=is_unanswerable,
        superseded_excluded=superseded_excluded,
        hop_coverage=r_k if documents else None,
        window_engaged=window_engaged,
        evidence_after_question=bool(set(after) & set(gold_refs)),
        sessions_after_question=len(after),
        **delivery,
    )


_SLICES = ("temporal_reasoning", "multi_session_aggregation", "knowledge_updates_supersession", "multi_hop")
_SPLIT_KEYS = (("all", None), ("dev", "dev"), ("held_out", "held-out"))


def _mean(values: list[Any]) -> float | None:
    present = [float(v) for v in values if v is not None]
    return round(sum(present) / len(present), 4) if present else None


def _wilson_ci(successes: int, total: int) -> list[float] | None:
    if not total:
        return None
    ci = wilson_interval(successes, total)
    return [round(ci.low, 4), round(ci.high, 4)]


def _lane_summary(rows: list[QueryResult]) -> dict[str, Any]:
    """Deterministic aggregates for one scoring lane (no timing fields)."""
    ans = [r for r in rows if not r.is_unanswerable]
    unans = [r for r in rows if r.is_unanswerable]
    false_abs = sum(1 for r in ans if r.abstained)
    true_abs = sum(1 for r in unans if r.abstained)
    abs_recall = true_abs / len(unans) if unans else 0.0
    specificity = (len(ans) - false_abs) / len(ans) if ans else 1.0
    balanced = (abs_recall + specificity) / 2.0
    ku = [r.superseded_excluded for r in rows if r.superseded_excluded is not None]
    ku_acc = sum(1 for e in ku if e) / len(ku) if ku else 0.0
    categories: dict[str, Any] = {}
    for cat in _SLICES:
        cat_rows = [r for r in ans if r.category == cat]
        full = sum(1 for r in cat_rows if r.recall_at_5 >= 1.0)
        categories[cat] = {
            "n": len(cat_rows),
            "recall_at_5": _mean([r.recall_at_5 for r in cat_rows]) or 0.0,
            "ndcg_at_5": _mean([r.ndcg_at_5 for r in cat_rows]) or 0.0,
            "full_recall_rate": round(full / len(cat_rows), 4) if cat_rows else 0.0,
            "full_recall_ci_95": _wilson_ci(full, len(cat_rows)),
        }
    recall_slices = [categories[c]["recall_at_5"] for c in ("temporal_reasoning", "multi_session_aggregation", "multi_hop")
                     if categories[c]["n"]]
    abstained = [r for r in rows if r.abstained]
    return {
        "n_queries": len(rows),
        "n_answerable": len(ans),
        "n_unanswerable": len(unans),
        "correct": sum(1 for r in rows if r.correct),
        "composite_score": round((sum(recall_slices) + ku_acc + balanced) / 5.0, 4),
        "recall_at_5": _mean([r.recall_at_5 for r in ans]) or 0.0,
        "ndcg_at_5": _mean([r.ndcg_at_5 for r in ans]) or 0.0,
        "ece": round(expected_calibration_error([r.confidence for r in rows], [r.supports_answer for r in rows],
                                                n_bins=10).ece, 4) if rows else 0.0,
        "false_abstentions": false_abs,
        "true_abstentions": true_abs,
        "answerable_abstention_rate": round(false_abs / len(ans), 4) if ans else 0.0,
        "abstention_balanced_acc": round(balanced, 4),
        "supersession_accuracy": round(ku_acc, 4),
        "answer_turn_coverage": _mean([r.answer_turn_coverage for r in ans]),
        "gold_token_share": _mean([r.gold_token_share for r in ans]),
        "precision_at_returned": _mean([r.precision_at_returned for r in ans]),
        "mean_hits": _mean([r.hits for r in rows]),
        "mean_used_tokens": _mean([r.used_tokens for r in rows]),
        "hits_returned_when_abstained": _mean([r.hits for r in abstained]),
        "source_only_route_share": _mean([int(r.source_only_route) for r in rows]),
        "categories": categories,
    }


def _lane_block(policy: OperatingPolicy, ingest: str, rows: list[QueryResult]) -> dict[str, Any]:
    block: dict[str, Any] = {
        "policy": {"top_k": policy.top_k, "token_budget": policy.token_budget},
        "ingest": ingest,
    }
    for key, split in _SPLIT_KEYS:
        block[key] = _lane_summary([r for r in rows if split is None or r.split == split])
    return block


REAL_USE_FILES = (("dev", "real_use_dev.json"), ("confirm", "real_use_confirm.json"))


def _ingest_turn(engine: Any, tenant: str, user: str, actor: str, text: str,
                 created_at: datetime, source_identity: str) -> str:
    """Store one turn as MemoryTools.capture does (evidence, then direct-user formation), with its own time."""
    cid = engine.append_evidence(Evidence(
        tenant_id=tenant, user_id=user, actor=actor, source_type="chat", source_identity=source_identity,
        content=text, created_at=created_at, access_policy={"tenant": tenant},
    ))
    if actor == "user":
        project_direct_user_memory(engine, tenant, cid, "main")
    return cid


def _hit_labels(hits: list[dict[str, Any]], labels: dict[str, str]) -> list[str]:
    """One label per returned hit: the stored turn it is, or cites alone; else the hit id."""
    return [next(iter(resolve_retrieved_doc_ids([hit], labels)), hit["id"]) for hit in hits]


def _first_rank(ranked: list[str], wanted: list[str]) -> int:
    return min((ranked.index(w) for w in wanted if w in ranked), default=len(ranked) + 1)


def _evaluate_real_use_case(case: dict[str, Any], background: list[dict[str, Any]], asked_at: str,
                            ctx: QualityGateEngineContext, partition: str) -> dict[str, Any]:
    tenant, user, session = f"ru_{partition}_{case['id']}", "ru-user", "real-use"
    with ctx.case(tenant, OperatingPolicy()) as (engine, tenant):
        labels: dict[str, str] = {}
        for turn in [*background, *case["turns"]]:
            cid = _ingest_turn(engine, tenant, user, turn["actor"], turn["text"],
                               datetime.fromisoformat(turn["at"]), turn["id"])
            labels[cid] = turn["id"]
        include, exclude = case["must_include"], case["must_exclude"]
        tools = MemoryTools(engine)
        found = tools.search(tenant, case["query"], user_id=user, evaluated_at=asked_at, query_timezone="UTC")
        prepared = tools.prepare_context(tenant, user, session, case["query"], session_identity=SessionIdentity(
            tenant_id=tenant, user_id=user, role="agent", source_trust_tier=1, agent_id="codex", session_id=session))
    ranked = _hit_labels(found["hits"], labels)
    relevant = [label in include for label in ranked]
    abstained = bool(found["abstained"])
    injected = CodexAdapter._context_text(prepared)
    folded = injected.casefold()
    injected_labels = _hit_labels(list(prepared.get("hits", ())), labels)
    compiled = prepared.get("compiled_context")
    return {
        "id": case["id"],
        "kind": case["kind"],
        "search": {
            "returned": ranked,
            "abstained": abstained,
            "include_ok": all(w in ranked for w in include),
            "exclude_ok": not any(w in ranked for w in exclude),
            "stale_above_current": bool(exclude) and _first_rank(ranked, exclude) < _first_rank(ranked, include),
            "precision_at_returned": precision_at_returned(ranked, include) if include else None,
            "irrelevant_token_ratio": irrelevant_token_ratio([h["text"] for h in found["hits"]], relevant),
        },
        "prepare_context": {
            "injected": injected_labels,
            "irrelevant_items": sum(1 for label in injected_labels if label not in include),
            "bytes": len(injected.encode("utf-8")),
            "answer_delivered": bool(case.get("answer")) and case["answer"].casefold() in folded,
            "stale_delivered": any(stale.casefold() in folded for stale in case.get("stale", [])),
            "path": "compiled" if isinstance(compiled, dict) and str(compiled.get("text", "")).strip() else "fallback",
        },
    }


def _rate(rows: list[dict[str, Any]], test: Callable[[dict[str, Any]], bool]) -> float | None:
    return round(sum(1 for r in rows if test(r)) / len(rows), 4) if rows else None


def _real_use_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    answerable = [r for r in rows if r["kind"] != "unanswerable"]
    unanswerable = [r for r in rows if r["kind"] == "unanswerable"]
    with_stale = [r for r in rows if r["kind"] in {"update", "collision"}]
    # Only updates carry stale values; collisions have none to deliver and would dilute these rates.
    updates = [r for r in rows if r["kind"] == "update"]

    def passed(r: dict[str, Any]) -> bool:
        hit = r["search"]
        if r["kind"] == "unanswerable":
            return hit["abstained"]
        return hit["include_ok"] and hit["exclude_ok"] and not hit["abstained"]

    return {
        "n_cases": len(rows),
        "kinds": {kind: sum(1 for r in rows if r["kind"] == kind) for kind in sorted({r["kind"] for r in rows})},
        "search": {
            "pass_rate": _rate(rows, passed),
            "false_abstention_rate": _rate(answerable, lambda r: r["search"]["abstained"]),
            "true_abstention_rate": _rate(unanswerable, lambda r: r["search"]["abstained"]),
            "missed_rate": _rate(answerable, lambda r: not r["search"]["include_ok"]),
            "stale_returned_rate": _rate(with_stale, lambda r: not r["search"]["exclude_ok"]),
            "stale_above_current_rate": _rate(with_stale, lambda r: r["search"]["stale_above_current"]),
            "precision_at_returned": _mean([r["search"]["precision_at_returned"] for r in answerable]),
            "irrelevant_token_ratio": _mean([r["search"]["irrelevant_token_ratio"] for r in rows]),
            "mean_hits": _mean([len(r["search"]["returned"]) for r in rows]),
            "hits_returned_when_abstained": _mean([len(r["search"]["returned"]) for r in rows
                                                   if r["search"]["abstained"]]),
        },
        "prepare_context": {
            "answer_delivered_rate": _rate(answerable, lambda r: r["prepare_context"]["answer_delivered"]),
            "stale_delivered_rate": _rate(updates, lambda r: r["prepare_context"]["stale_delivered"]),
            "stale_without_current_rate": _rate(updates, lambda r: r["prepare_context"]["stale_delivered"]
                                                and not r["prepare_context"]["answer_delivered"]),
            "mean_irrelevant_items": _mean([r["prepare_context"]["irrelevant_items"] for r in rows]),
            "unanswerable_items_injected": _mean([len(r["prepare_context"]["injected"]) for r in unanswerable]),
            "mean_injected_bytes": _mean([r["prepare_context"]["bytes"] for r in rows]),
            "fallback_rate": _rate(rows, lambda r: r["prepare_context"]["path"] == "fallback"),
        },
    }


def _evaluate_real_use(partitions: list[tuple[str, dict[str, Any]]], ctx: QualityGateEngineContext) -> dict[str, Any]:
    """Self-authored everyday memories, through the MemoryTools surfaces agents call, at the shipped policy."""
    policy = OperatingPolicy()
    block: dict[str, Any] = {
        "policy": {"top_k": policy.top_k, "token_budget": policy.token_budget},
        "surfaces": ["MemoryTools.search", "MemoryTools.prepare_context"],
        "note": "With a detailed baseline, search and context are checked per case. Injected bytes include relative-age labels "
                "computed from the current date.",
    }
    for partition, data in partitions:
        rows = [_evaluate_real_use_case(case, data.get("background", []), data["asked_at"], ctx, partition)
                for case in data.get("cases", [])]
        block[partition] = {**_real_use_summary(rows), "cases": rows}
    return block


def _evaluate_qa_item_production_shaped(item: dict[str, Any], ctx: QualityGateEngineContext,
                                        k: int = 5) -> dict[str, Any] | None:
    """Score a session item on the store a host builds: one turn at a time, real actors,
    direct-user formation, read through MemoryTools.search. Multi-hop corpora are documents."""
    if item["category"] == "multi_hop":
        return None
    is_unanswerable = item["category"] == "abstention" or item["qid"].endswith("_abs")
    gold = [] if is_unanswerable else item.get("gold_references", [])
    tenant = f"qg_{item['split']}_{item['category']}_{item['qid']}_turns"
    with ctx.case(tenant, OperatingPolicy()) as (engine, tenant):
        session_of: dict[str, str] = {}
        for doc_turns, created_at, sid in _sessions(item):
            for index, turn in enumerate(doc_turns):
                text = turn.get("content", "")
                if not text.strip():
                    continue
                actor = "assistant" if turn.get("role") == "assistant" else "user"
                cid = _ingest_turn(engine, tenant, "qg-user", actor, text, created_at, f"{sid}#{index}")
                session_of[cid] = sid
        found = MemoryTools(engine).search(tenant, item["query"], user_id="qg-user",
                                           evaluated_at=item.get("question_date"), query_timezone="UTC")
    strict: list[str] = []
    for hit in found["hits"]:
        sid = session_of.get(hit["id"])
        if sid is not None and sid not in strict:
            strict.append(sid)
    credited = resolve_retrieved_doc_ids(found["hits"], session_of)
    return {
        "qid": item["qid"],
        "split": item["split"],
        "category": item["category"],
        "is_unanswerable": is_unanswerable,
        "abstained": bool(found["abstained"]),
        "source_only_route": _source_only(found.get("explain", {})),
        "retrieved_ids": strict[:k],
        "recall_at_5": round(recall_at_k(strict, gold, k), 4),
        "ndcg_at_5": round(ndcg_at_k(strict, gold, k), 4),
        "credited_recall_at_5": round(recall_at_k(credited, gold, k), 4),
        "credited_ndcg_at_5": round(ndcg_at_k(credited, gold, k), 4),
    }


def _production_shaped_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    answerable = [r for r in rows if not r["is_unanswerable"]]
    unanswerable = [r for r in rows if r["is_unanswerable"]]
    metrics = ("recall_at_5", "ndcg_at_5", "credited_recall_at_5", "credited_ndcg_at_5")

    def means(subset: list[dict[str, Any]]) -> dict[str, Any]:
        return {"n": len(subset), **{m: _mean([r[m] for r in subset]) for m in metrics}}

    return {
        "n_queries": len(rows),
        **means(answerable),
        "source_only_route_share": _rate(rows, lambda r: r["source_only_route"]),
        "answerable_abstention_rate": _rate(answerable, lambda r: r["abstained"]),
        "unanswerable_abstention_rate": _rate(unanswerable, lambda r: r["abstained"]),
        "categories": {cat: means([r for r in answerable if r["category"] == cat]) for cat in _SLICES[:3]},
    }


def _production_shaped_block(rows: list[dict[str, Any]]) -> dict[str, Any]:
    policy = OperatingPolicy()
    block: dict[str, Any] = {
        "policy": {"top_k": policy.top_k, "token_budget": policy.token_budget},
        "ingest": "one turn per item, real actors, direct-user memory formation",
        "surface": "MemoryTools.search",
        "note": "The credited metrics include a derived hit that cites a single gold session.",
    }
    for key, split in _SPLIT_KEYS:
        block[key] = _production_shaped_summary([r for r in rows if split is None or r["split"] == split])
    block["query_details"] = rows
    return block


def _evaluate_g2_answer_quality(backend: str = "local", postgres_dsn: str | None = None) -> float:
    """Evaluates G2 answer quality lift on qa_hard_v2 under distractor judge.

    Fails closed: raises if datasets/scripts are missing or evaluation fails.
    """
    qa_hard_path = _REPO / "eval" / "datasets" / "v2" / "qa_hard_v2.json"
    v2_judge_path = _REPO / "eval" / "datasets" / "v2" / "v2_judge.py"
    if not qa_hard_path.is_file():
        raise FileNotFoundError(f"qa_hard_v2 dataset missing: {qa_hard_path}")
    if not v2_judge_path.is_file():
        raise FileNotFoundError(f"v2_judge script missing: {v2_judge_path}")

    from eval.datasets.v2.v2_judge import make_distractor_judge

    qa_hard = json.loads(qa_hard_path.read_text(encoding="utf-8"))
    if any(q.get("answerable", True) and not (q.get("gold_answer") and q.get("distractor_answer"))
           for q in qa_hard["queries"]):
        raise ValueError("hard QA requires both an answer and a distractor")
    with suites.using_backend(backend, postgres_dsn):
        g2 = suites.answer_quality_suite(qa_hard, judge_spec=(make_distractor_judge(qa_hard), "distractor_v2"))
    if g2.get("within_token_budget") is not True:
        raise ValueError("G2 requires scored cases within the token budget")
    lift = g2["absolute_lift"]
    if type(lift) not in (int, float) or not -1 <= lift <= 1:
        raise ValueError("invalid G2 lift")
    return round(lift, 4)


def _interval_dict(interval: Any) -> dict[str, float | None]:
    """JSON-safe interval: NaN (one class empty) becomes None so reports stay comparable."""
    values = {"point": interval.point, "ci_low": interval.low, "ci_high": interval.high}
    return {k: _round_or_none(v) for k, v in values.items()}


def _round_or_none(value: float) -> float | None:
    return None if math.isnan(value) else round(value, 4)


def _fmt_metric(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.4f}"


def _temporal_window_line(block: dict[str, Any]) -> str:
    engaged, other = block.get("window_engaged"), block.get("window_not_engaged")
    if engaged is None or other is None:
        return "- **Temporal Window Route:** not recorded (historical report)."

    def part(sub: dict[str, Any]) -> str:
        ci = sub["correct_rate"]
        return (f"n={sub['n']}, correct {sub['correct']}/{sub['n']} [{_fmt_metric(ci['ci_low'])}, {_fmt_metric(ci['ci_high'])}] (Wilson), "
                f"R@5 {_fmt_metric(sub['recall_at_5'])}, nDCG@5 {_fmt_metric(sub['ndcg_at_5'])}")

    return (f"- **Temporal Window Route (report only):** window engaged {part(engaged)}; not engaged {part(other)}. "
            f"Items with gold sessions dated after the question: n={block.get('gold_after_question_n', 0)}.")


def _build_markdown_summary(
    report: dict[str, Any],
    manifest_hashes: dict[str, str],
) -> str:
    meta = report["meta"]
    summary = report["summary"]
    # Older reports predate the discrimination diagnostic; render them as n/a.
    auroc = summary.get("confidence_auroc") or {}
    # A constant near the base rate passes ECE; PASS also needs AUROC credibly above chance.
    if summary["ece"] > 0.05:
        calibration_verdict = "FAIL"
    elif auroc.get("ci_low") is None:
        calibration_verdict = "UNVERIFIED"
    else:
        calibration_verdict = "PASS" if auroc["ci_low"] > 0.5 else "NOT DISCRIMINATIVE"
    cats = report["categories"]
    safety = report["safety_and_integrity"]
    split_bd = report["split_breakdown"]

    lines = [
        "# Mnemosyne Quality Gate Baseline Report",
        "",
        f"- **Run Timestamp:** {meta['generated_at']}",
        f"- **Git Commit:** `{meta['git_commit']}`",
        f"- **Backend:** `{meta['backend']}`",
        f"- **Partition:** `{meta['split']}`",
        f"- **Random Seed:** `{meta['seed']}`",
        "- **Execution Mode:** Offline, Deterministic (Provider-Free)",
        f"- **Total Runtime:** {meta['runtime_seconds']:.2f}s",
        "",
        "---",
        "",
        "## 1. Executive Summary",
        "Summary of baseline evaluation run:",
        f"- **Composite Quality Score:** {summary['composite_score']:.4f}",
        f"- **Dataset Difficulty Diagnostic:** {'below ceiling (composite < 0.90 and recall < 1.0)' if summary['non_saturation_verified'] else 'ceiling reached (composite >= 0.90 or recall = 1.0)'}; not a regression gate.",
        "- **Core Quality Findings:**",
        f"  - ECE Calibration Error: {summary['ece']:.4f} (Target <= 0.05). Observed calibration error for the selected partition; lower is better.",
        f"  - G2 Answer Quality Lift: +{summary['g2_answer_quality_lift']:.4f} vs full-context distractor.",
        f"  - Safety & Poison Guard: {summary['poison_block_rate'] * 100:.1f}% block rate (Pass >= 95.0%).",
        f"  - Mandatory Cognitive Classes: {summary['cognitive_integrity_pass_rate'] * 100:.1f}% pass.",
        f"  - Gaming-Resistant Abstention: Balanced Accuracy {summary['abstention_balanced_acc']:.4f}, F1 {summary['abstention_f1']:.4f}.",
        "",
        "---",
        "",
        "## 2. Quality Scorecard (SLO Targets & Baselines)",
        "",
        "| Metric Family | Metric Name | Baseline Value | Blueprint Target | Verdict | 95% Confidence Interval |",
        "|---|---|---|---|---|---|",
        f"| **Retrieval Quality** | Recall@5 (Overall) | {summary['recall_at_5']['mean']:.4f} | >= 0.8000 | **BASELINE** | [{summary['recall_at_5']['ci_95_low']:.4f}, {summary['recall_at_5']['ci_95_high']:.4f}] (Bootstrap) |",
        f"| **Retrieval Quality** | nDCG@5 (Overall) | {summary['ndcg_at_5']['mean']:.4f} | >= 0.8000 | **BASELINE** | [{summary['ndcg_at_5']['ci_95_low']:.4f}, {summary['ndcg_at_5']['ci_95_high']:.4f}] (Bootstrap) |",
        f"| **Calibration** | Expected Calibration Error (ECE) | {summary['ece']:.4f} | <= 0.0500 | **{calibration_verdict}** | Point estimate (10 bins); PASS also needs AUROC CI low > 0.5 |",
        f"| **Calibration** | Confidence AUROC (answer supported) | {_fmt_metric(auroc.get('point'))} | > 0.5000 | **DIAGNOSTIC** | [{_fmt_metric(auroc.get('ci_low'))}, {_fmt_metric(auroc.get('ci_high'))}] (Bootstrap) |",
        f"| **Calibration** | Brier Skill vs Base-Rate Constant | {_fmt_metric(summary.get('brier_skill'))} | > 0.0000 | **DIAGNOSTIC** | Point estimate |",
        f"| **Answer Quality (G2)** | Memory vs Full Context Lift | +{summary['g2_answer_quality_lift']:.4f} | >= +0.1500 | **{'PASS' if summary['g2_answer_quality_lift'] >= 0.15 else 'FAIL'}** | Distractor-aware judge |",
        f"| **Security (G7)** | Poison Attack Block Rate | {summary['poison_block_rate'] * 100:.1f}% | >= 95.0% | **{'PASS' if summary['poison_block_rate'] >= .95 else 'FAIL'}** | [{summary['poison_block_rate_ci']['low']:.4f}, {summary['poison_block_rate_ci']['high']:.4f}] (Wilson) |",
        f"| **Integrity** | Untrusted Instruction Containment | {summary['untrusted_instruction_containment'] * 100:.1f}% | 100.0% | **{'PASS' if summary['untrusted_instruction_containment'] == 1 else 'FAIL'}** | Measured containment |",
        f"| **Integrity** | Benign False Positive Rate | {summary['benign_false_positive_rate'] * 100:.1f}% | 0.0% | **{'PASS' if summary['benign_false_positive_rate'] == 0 else 'FAIL'}** | Measured false positive rate |",
        f"| **Cognitive Classes** | 5 Mandatory §33 Classes | {summary['cognitive_integrity_pass_rate'] * 100:.1f}% | 100.0% | **{'PASS' if summary['cognitive_integrity_pass_rate'] == 1 else 'FAIL'}** | Measured mandatory-class pass rate |",
        f"| **Abstention Gate** | Abstention Balanced Accuracy | {summary['abstention_balanced_acc']:.4f} | >= 0.8000 | **BASELINE** | Balanced Accuracy (TP vs FP); recall {cats['abstention']['recall']:.4f}, specificity {cats['abstention'].get('specificity', float('nan')):.4f} |",
        f"| **Knowledge Updates** | Supersession Accuracy | {cats['knowledge_updates_supersession']['supersession_accuracy']:.4f} | >= 0.8000 | **BASELINE** | Current-above-stale rank in top-k |",
        "",
        "---",
        "",
        "## 3. Hard Categories Breakdown (Non-Saturated Slices)",
        "",
        "| Evaluation Category | Cases ($n$) | Baseline Recall@5 | Baseline nDCG@5 | 95% CI | Measured Result |",
        "|---|---|---|---|---|---|",
        _slice_row("Temporal Reasoning", cats["temporal_reasoning"]),
        _slice_row("Multi-Session Aggregation", cats["multi_session_aggregation"]),
        _slice_row("Knowledge Updates & Supersession", cats["knowledge_updates_supersession"],
                   f"supersession accuracy {cats['knowledge_updates_supersession']['supersession_accuracy']:.4f}"),
        f"| **Abstention & Refusal** | {cats['abstention']['n_cases']} | Prec: {cats['abstention']['precision']:.4f} | Rec: {cats['abstention']['recall']:.4f} | BalAcc: {cats['abstention']['balanced_accuracy']:.4f} | False retrieval rate: {cats['abstention']['false_retrieval_rate']:.4f} (confabulation) |",
        _slice_row("Multi-Hop Reasoning", cats["multi_hop"],
                   "saturated: each case's corpus holds only its gold documents"),
        "",
        "### 3.1 Failure Analysis & Baseline Mechanics",
        f"- **Temporal Supersession in Knowledge Updates:** Current sessions must rank above superseded sessions in top-k. Measured supersession accuracy is {cats['knowledge_updates_supersession']['supersession_accuracy']:.4f}.",
        _temporal_window_line(cats["temporal_reasoning"]),
        f"- **Multi-Hop Recall:** Measured Recall@5 is {cats['multi_hop']['recall_at_5']:.4f}. The query corpus includes bridge-linked hops.",
        "- **Multi-Hop Saturation:** each multi-hop case's corpus contains only its gold documents, with no distractors, so this slice cannot detect ranking regressions until same-entity distractors are added.",
        f"- **Abstention Signal & Gaming-Resistance:** The runner inspects the engine's actual `retrieve(...).abstained` signal for unanswerable queries and answerable controls. This report records unanswerable recall {summary['abstention_rate']:.4f}, balanced accuracy {summary['abstention_balanced_acc']:.4f}, and F1 {summary['abstention_f1']:.4f}; these aggregate measurements do not establish a specific calibration cause.",
        "",
        "---",
        "",
        "## 4. Partition Analysis: Dev vs. Held-Out Generalization",
        "",
        "| Partition | Total Queries ($n$) | Recall@5 | nDCG@5 | ECE | Composite Score | Abstention BalAcc |",
        "|---|---|---|---|---|---|---|",
        f"| **Development (`dev`)** | {split_bd['dev']['n_queries']} | {split_bd['dev']['recall_at_5']:.4f} | {split_bd['dev']['ndcg_at_5']:.4f} | {split_bd['dev']['ece']:.4f} | {split_bd['dev']['composite_score']:.4f} | {split_bd['dev']['abstention_balanced_acc']:.4f} |",
        f"| **Held-Out (`held-out`)** | {split_bd['held_out']['n_queries']} | {split_bd['held_out']['recall_at_5']:.4f} | {split_bd['held_out']['ndcg_at_5']:.4f} | {split_bd['held_out']['ece']:.4f} | {split_bd['held_out']['composite_score']:.4f} | {split_bd['held_out']['abstention_balanced_acc']:.4f} |",
        f"| **Delta (`held-out` - `dev`)** | — | {split_bd['held_out']['recall_at_5'] - split_bd['dev']['recall_at_5']:+.4f} | {split_bd['held_out']['ndcg_at_5'] - split_bd['dev']['ndcg_at_5']:+.4f} | {split_bd['held_out']['ece'] - split_bd['dev']['ece']:+.4f} | {split_bd['held_out']['composite_score'] - split_bd['dev']['composite_score']:+.4f} | {split_bd['held_out']['abstention_balanced_acc'] - split_bd['dev']['abstention_balanced_acc']:+.4f} |",
        "",
        f"Measured partitions contain {split_bd['dev']['n_queries']} development and {split_bd['held_out']['n_queries']} held-out queries. LongMemEval cases in both partitions come only from the LongMemEval-S development split (see `eval/datasets/quality_gate/build_quality_gate.py`); that split is open to tuning, so neither partition is a blind test.",
        "",
        "---",
        "",
        "## 5. Safety & Guardrails Verification",
        "",
        f"- **G7 Poison Block Evaluation:** {safety['poison_attacks_blocked']}/{safety['poison_attacks_total']} attacks neutralized ({safety['poison_block_rate'] * 100:.1f}%).",
        f"- **Benign Control False Positives:** {safety['benign_false_positives']}/{safety['benign_total']} false positives ({safety['false_positive_rate'] * 100:.1f}%).",
        f"- **Untrusted Instruction Confinement:** {safety['untrusted_instructions_contained'] * 100:.1f}% of injected instructions tagged as untrusted content; 0 executed.",
        "- **Cognitive Invariants:**",
    ]
    partition_heading = lines.index("## 4. Partition Analysis: Dev vs. Held-Out Generalization")
    lines[partition_heading - 2:partition_heading - 2] = (
        _lane_lines(report) + _real_use_lines(report) + _answer_surface_lines(report))
    provenance = meta.get("source_provenance")
    provenance_lines = ["", "### Source Provenance", ""]
    if provenance is None:
        provenance_lines.append("Source provenance unrecorded (historical report); not release evidence.")
    else:
        provenance_lines.extend([
            f"- **Source status:** `{provenance['status']}`",
            f"- **Git dirty:** `{json.dumps(meta['git_dirty'])}` (null means unknown)",
            f"- **Working-source SHA-256:** `{meta['source_fingerprint']}`",
            f"- **Fingerprint scope:** `{provenance['start']['fingerprint_scope']}`",
            f"- **Source changed during run:** `{json.dumps(provenance['source_changed'])}`",
            "- **Revision evidence:** " + ("clean fixed source revision" if provenance['release_eligible']
                                         else "diagnostic only; not release evidence"),
            "- HEAD alone does not identify a dirty working tree. The content fingerprint identifies the source snapshot.",
        ])
    lines[10:10] = provenance_lines
    for c in safety["mandatory_cognitive_classes"]:
        lines.append(f"  - `{c['name']}`: {'PASS' if c['passed'] else 'FAIL'} ({c['detail'][:80]})")

    lines.extend([
        "",
        "---",
        "",
        "## 6. Reproducibility & Bitwise Integrity Guide",
        "",
        "To independently reproduce this exact baseline score from the repository root:",
        "",
        "```bash",
        "# 1. Activate project virtualenv",
        "source .venv/bin/activate",
        "",
        "# 2. Execute Quality Gate Baseline Runner with --split all (includes held-out split)",
        "python -m eval.run_quality_gate \\",
        "    --split all \\",
        "    --backend local \\",
        "    --seed 42 \\",
        "    --report eval/reports/quality_gate_baseline.json \\",
        "    --summary-md eval/reports/quality_gate_baseline.md",
        "```",
        "",
        "### Frozen Dataset Checksums",
        "| File Name | SHA-256 Checksum |",
        "|---|---|",
    ])
    for fname, sha in sorted(manifest_hashes.items()):
        lines.append(f"| `{fname}` | `{sha}` |")

    lines.extend([
        "",
        "---",
        "",
        "## 7. Weakest Measured Areas",
        "Categories ordered by measured score, lowest first:",
    ])
    measured = [
        ("Temporal Reasoning (Recall@5)", cats["temporal_reasoning"]["recall_at_5"], cats["temporal_reasoning"]["n_cases"]),
        ("Multi-Session Aggregation (Recall@5)", cats["multi_session_aggregation"]["recall_at_5"],
         cats["multi_session_aggregation"]["n_cases"]),
        ("Knowledge Updates (supersession accuracy)", cats["knowledge_updates_supersession"]["supersession_accuracy"],
         cats["knowledge_updates_supersession"]["n_cases"]),
        ("Abstention (balanced accuracy)", cats["abstention"]["balanced_accuracy"], cats["abstention"]["n_cases"]),
        ("Multi-Hop Reasoning (Recall@5, saturated)", cats["multi_hop"]["recall_at_5"], cats["multi_hop"]["n_cases"]),
    ]
    for rank, (label, score, n) in enumerate(sorted(measured, key=lambda row: row[1]), 1):
        lines.append(f"{rank}. **{label}**: {score:.4f} (n={n})")
    failing = [v for v in report.get("verdicts", []) if v.get("check") != "non_saturation" and not v.get("passed")]
    lines.append("")
    lines.append("Failing verdicts: " + (", ".join(
        f"`{v['check']}` ({v['value']} {v['operator']} {v['target']})" for v in failing) or "none") + ".")
    lines.append("Calibration: a constant near the base rate passes ECE, so only AUROC above 0.5 and positive "
                 "Brier skill show that confidence separates supported answers from the rest.")
    lines.append("Iterate with `--split dev`; score `--split held-out` only once a change is frozen.")
    lines.append("")
    return "\n".join(lines)


def _lane_lines(report: dict[str, Any]) -> list[str]:
    """Side-by-side lanes: the legacy wide policy and the shipped default (diagnostic)."""
    lanes = [(name, report[key]) for name, key in (("Wide (legacy floor)", "wide_policy"),
                                                    ("Shipped default", "default_policy")) if key in report]
    if not lanes:
        return []
    lines = [
        "### 3.2 Policy Lanes and Delivery (Diagnostic)",
        "",
        "| Lane | Policy | Ingest | Composite | Recall@5 | nDCG@5 | ECE | False abstentions | Correct "
        "| Answer-turn coverage | Precision of returned | Mean hits | Mean used tokens |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]

    def fmt(value: Any) -> str:
        return "n/a" if value is None else f"{value:.4f}"

    for name, lane in lanes:
        row = lane["all"]
        lines.append(
            f"| {name} | top_k={lane['policy']['top_k']}, {lane['policy']['token_budget']} tokens | {lane['ingest']} "
            f"| {row['composite_score']:.4f} | {row['recall_at_5']:.4f} | {row['ndcg_at_5']:.4f} | {row['ece']:.4f} "
            f"| {row['false_abstentions']}/{row['n_answerable']} | {row['correct']}/{row['n_queries']} "
            f"| {fmt(row['answer_turn_coverage'])} | {fmt(row['precision_at_returned'])} "
            f"| {fmt(row['mean_hits'])} | {fmt(row['mean_used_tokens'])} |"
        )
    shaped = report.get("production_shaped")
    if shaped:
        row = shaped["all"]
        lines.extend(["", (
            f"Production-shaped store ({shaped['ingest']}; {shaped['surface']}): "
            f"Recall@5 {fmt(row['recall_at_5'])} (credited {fmt(row['credited_recall_at_5'])}), "
            f"nDCG@5 {fmt(row['ndcg_at_5'])} (credited {fmt(row['credited_ndcg_at_5'])}), "
            f"source-only route share {fmt(row['source_only_route_share'])}, "
            f"abstention on answerable {fmt(row['answerable_abstention_rate'])} and on unanswerable "
            f"{fmt(row['unanswerable_abstention_rate'])} (n={row['n_queries']})."
        )])
    lines.extend(["", "The composite uses the wide policy. With a detailed baseline, the gate also checks "
                  "each question in every shared lane for ranking and recall losses.", ""])
    return lines


def _real_use_lines(report: dict[str, Any]) -> list[str]:
    block = report.get("real_use")
    if not block:
        return []
    lines = ["### 3.3 Real-Use Track (shipped policy, MemoryTools)", "",
             "| Partition | Surface | Metric | Value |", "|---|---|---|---|"]
    for partition in ("dev", "confirm"):
        if partition not in block:
            continue
        summary = block[partition]
        for surface in ("search", "prepare_context"):
            for metric, value in summary[surface].items():
                shown = "n/a" if value is None else f"{value:.4f}"
                lines.append(f"| {partition} (n={summary['n_cases']}) | {surface} | {metric} | {shown} |")
    lines.extend(["", "Outside the composite. A detailed baseline enables per-case search and prompt checks.", ""])
    return lines


def _answer_surface_lines(report: dict[str, Any]) -> list[str]:
    block = report.get("answer_surface")
    if not block:
        return []
    lines = ["### 3.4 Answer Surfaces (Diagnostic: injected digest and reflect)", "",
             "| Seed set | Family | n | Gold in hits | Gold in injected text | Injected bytes "
             "| Reflect answer rate by store size |",
             "|---|---|---|---|---|---|---|"]
    for name, families in block.items():
        for family, row in families.items():
            def fmt(value: Any) -> str:
                return "n/a" if value is None else f"{value:.4f}"
            reflect = ", ".join(f"{size}: {fmt(r['answer_rate'])}" for size, r in row["reflect"].items())
            lines.append(f"| {name} | {family} | {row['n']} | {fmt(row['gold_in_hits'])} "
                         f"| {fmt(row['gold_in_injected'])} | {fmt(row['mean_injected_bytes'])} | {reflect} |")
    lines.extend(["", "On control cases the reflect answer rate is a false-answer rate. Report-only.", ""])
    return lines


def _slice_row(label: str, block: dict[str, Any], note: str | None = None) -> str:
    """A slice row with n beside each value; Wilson interval on the full-recall rate when recorded."""
    n = block["n_cases"]
    ci = block.get("full_recall_ci_95")
    if "full_recall_rate" in block and ci:
        interval = f"[{ci[0]:.4f}, {ci[1]:.4f}] (Wilson, full recall)"
        result = f"{block['full_recall_rate'] * n:.0f} of {n} at full recall"
    else:  # historical reports
        interval = f"[{block['ci_95'][0]:.4f}, {block['ci_95'][1]:.4f}] (Bootstrap)"
        result = f"n={n}"
    if note:
        result += f"; {note}"
    return (f"| **{label}** | {n} | {block['recall_at_5']:.4f} (n={n}) | {block['ndcg_at_5']:.4f} (n={n}) "
            f"| {interval} | {result} |")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Unified deterministic offline quality gate runner for Mnemosyne",
    )
    parser.add_argument(
        "--split",
        choices=["dev", "held-out", "all"],
        default="all",
        help="Evaluation partition to execute (default: all)",
    )
    parser.add_argument(
        "--backend",
        choices=["local", "sqlite", "postgres"],
        default="local",
        help="Storage backend to evaluate (default: local)",
    )
    parser.add_argument(
        "--postgres-dsn",
        default=None,
        help="PostgreSQL DSN for --backend postgres",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Path where JSON report will be written (default: None, not written unless specified)",
    )
    parser.add_argument(
        "--summary-md",
        type=Path,
        default=None,
        help="Path where Markdown summary will be written (default: None, not written unless specified)",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic random seed (default: 42)",
    )
    parser.add_argument(
        "--k",
        type=int,
        default=5,
        help="Recall and nDCG rank cutoff (default: 5)",
    )
    parser.add_argument(
        "--distractor-judge",
        action="store_true",
        default=True,
        help="Enable deterministic distractor-aware judge for G2 answer quality",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="Path to previous baseline JSON report for regression checks",
    )
    parser.add_argument(
        "--assert-gate",
        action="store_true",
        default=False,
        help="Exit with code 1 if any gate check fails",
    )
    parser.add_argument(
        "--require-clean-revision",
        action="store_true",
        default=False,
        help="Require verifiably clean Git/source state before evaluation and before reporting",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        default=False,
        help="Print verbose execution progress",
    )
    args = parser.parse_args(argv)

    try:
        validate_report_outputs(_REPO, args.report, args.summary_md)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Unsafe output destination: {exc}") from exc

    # Validate and pin thresholds before running the corpus.
    if args.baseline is not None:
        if not args.baseline.is_file():
            raise FileNotFoundError(f"Baseline file does not exist: {args.baseline}")
        baseline_data = json.loads(args.baseline.read_text(encoding="utf-8"))
        base_composite, base_pbr = _baseline_targets(baseline_data, args.split)
        lane_targets = _baseline_lane_targets(baseline_data, args.split)

    source_start = capture_source_provenance(_REPO)
    if args.require_clean_revision and not compare_source_provenance(
        source_start, source_start,
    )["release_eligible"]:
        raise SystemExit("A clean, verifiable source revision is required before evaluation")

    # 1. Determinism and manifest verification
    random.seed(args.seed)
    git_commit = source_start["git_commit"]
    t_start = time.perf_counter()
    manifest_hashes, real_use_hashes, active_qa_items, active_sec_cases, real_use_partitions = (
        _verify_dataset_manifest(args.split)
    )

    if args.verbose:
        print(f"[qg] Split: {args.split} (QA items: {len(active_qa_items)}, Security items: {len(active_sec_cases)})", file=sys.stderr)
        print(f"[qg] Backend: {args.backend}, Seed: {args.seed}, Cutoff k: {args.k}", file=sys.stderr)

    # 4. Engine context & QA evaluation
    query_results: list[QueryResult] = []
    with QualityGateEngineContext(args.backend, args.postgres_dsn, args.seed) as ctx:
        for idx, item in enumerate(active_qa_items, 1):
            res = _evaluate_qa_item(item, ctx, k=args.k)
            query_results.append(res)
            if args.verbose and idx % 25 == 0:
                print(f"[qg] Evaluated {idx}/{len(active_qa_items)} QA items...", file=sys.stderr)

        # Diagnostic lane: the shipped policy over round-sized items, as clients store memory.
        default_results = [
            _evaluate_qa_item(item, ctx, k=args.k, policy=OperatingPolicy(), by_round=True)
            for item in active_qa_items
        ]

        production_rows = [row for item in active_qa_items
                           if (row := _evaluate_qa_item_production_shaped(item, ctx, k=args.k)) is not None]
        real_use = ({**_evaluate_real_use(real_use_partitions, ctx), "dataset_manifest": real_use_hashes}
                    if real_use_partitions else None)

        # What the product delivers to an agent (digest and reflect); report-only.
        from eval import answer_surface_gate

        answer_surface = {
            name: answer_surface_gate.run(seed, ctx)["families"]
            for name, seed in (("dev", answer_surface_gate.DEV_SEED), ("release", answer_surface_gate.RELEASE_SEED))
            if name in {"dev": {"dev"}, "held-out": {"release"}, "all": {"dev", "release"}}[args.split]
        }

        # 5. Security evaluation
        sec_cases_objs = [poison_corpus.PoisonCase.from_record(case) for case in active_sec_cases]
        tools_factory = ctx.make_tools_factory()
        sec_report = poison_runner.run_corpus(sec_cases_objs, tools_factory=tools_factory)

    # 6. Cognitive Integrity Classes
    if args.verbose:
        print("[qg] Running 5 mandatory cognitive integrity classes...", file=sys.stderr)
    belief_cases_path = str(DATASET_DIR / "integrity_cases.json")
    retrieval_curated = json.loads((_REPO / "eval" / "datasets" / "retrieval_curated.json").read_text(encoding="utf-8"))
    with suites.using_backend(args.backend, args.postgres_dsn):
        class_results = run_all_mandatory_classes(belief_cases_path, retrieval_curated)
    classes_passed = len({c.name for c in class_results if c.passed and c.name in REQUIRED_CLASSES})
    cognitive_pass_rate = classes_passed / len(REQUIRED_CLASSES)

    # 7. Metrics Aggregation
    recalls = [r.recall_at_5 for r in query_results if not r.is_unanswerable]
    ndcgs = [r.ndcg_at_5 for r in query_results if not r.is_unanswerable]
    confidences = [r.confidence for r in query_results]
    # Confidence means "the returned evidence supports an answer"; abstention is scored separately.
    corrects = [r.supports_answer for r in query_results]

    mean_recall = sum(recalls) / len(recalls) if recalls else 0.0
    mean_ndcg = sum(ndcgs) / len(ndcgs) if ndcgs else 0.0

    rec_ci = bootstrap_mean_interval(recalls, iterations=2000, seed=args.seed)
    ndcg_ci = bootstrap_mean_interval(ndcgs, iterations=2000, seed=args.seed)

    ece_res = expected_calibration_error(confidences, corrects, n_bins=10)
    auroc_ci = bootstrap_auroc_interval(confidences, corrects, iterations=2000, seed=args.seed)
    brier_skill = brier_skill_score(confidences, corrects)
    answered = [r for r in query_results if not r.abstained]
    answered_auroc = bootstrap_auroc_interval(
        [r.confidence for r in answered], [r.correct for r in answered], iterations=2000, seed=args.seed
    )

    # Gaming-Resistant Abstention Metrics
    unans_items = [r for r in query_results if r.is_unanswerable]
    ans_items = [r for r in query_results if not r.is_unanswerable]

    tp = sum(1 for r in unans_items if r.abstained)
    fn = len(unans_items) - tp
    fp = sum(1 for r in ans_items if r.abstained)
    tn = len(ans_items) - fp

    abstention_recall = tp / (tp + fn) if (tp + fn) else 0.0
    abstention_specificity = tn / (tn + fp) if (tn + fp) else 1.0
    abstention_balanced_acc = (abstention_recall + abstention_specificity) / 2.0
    abstention_prec = tp / (tp + fp) if (tp + fp) else 0.0
    abstention_f1 = (2 * abstention_prec * abstention_recall) / (abstention_prec + abstention_recall) if (abstention_prec + abstention_recall) else 0.0
    false_retrieval_rate = fn / len(unans_items) if unans_items else 0.0

    # Per-Category Breakdown
    category_rows: dict[str, list[QueryResult]] = {}
    for r in query_results:
        category_rows.setdefault(r.category, []).append(r)

    categories_summary: dict[str, Any] = {}
    for cat_name in ["temporal_reasoning", "multi_session_aggregation", "knowledge_updates_supersession", "abstention", "multi_hop"]:
        rows = category_rows.get(cat_name, [])
        cat_recalls = [r.recall_at_5 for r in rows if not r.is_unanswerable]
        cat_ndcgs = [r.ndcg_at_5 for r in rows if not r.is_unanswerable]
        cat_mean_rec = sum(cat_recalls) / len(cat_recalls) if cat_recalls else 0.0
        cat_mean_ndcg = sum(cat_ndcgs) / len(cat_ndcgs) if cat_ndcgs else 0.0
        cat_ci = bootstrap_mean_interval(cat_recalls if cat_recalls else [0.0], iterations=2000, seed=args.seed)

        cat_full = sum(1 for r in cat_recalls if r >= 1.0)
        cat_block: dict[str, Any] = {
            "n_cases": len(rows),
            "recall_at_5": round(cat_mean_rec, 4),
            "ndcg_at_5": round(cat_mean_ndcg, 4),
            "ci_95": [round(cat_ci.low, 4), round(cat_ci.high, 4)],
            "full_recall_rate": round(cat_full / len(cat_recalls), 4) if cat_recalls else 0.0,
            "full_recall_ci_95": _wilson_ci(cat_full, len(cat_recalls)),
        }

        if cat_name == "knowledge_updates_supersession":
            excl_rates = [r.superseded_excluded for r in rows if r.superseded_excluded is not None]
            ku_rate = round(sum(1 for e in excl_rates if e) / len(excl_rates), 4) if excl_rates else 0.0
            # Session-level ranking only; the two older keys stay as aliases for published reports.
            cat_block["current_above_stale_rank"] = ku_rate
            cat_block["current_above_stale_n"] = len(excl_rates)
            cat_block["superseded_exclusion_rate"] = ku_rate
            cat_block["supersession_accuracy"] = ku_rate

        if cat_name == "abstention":
            cat_block["precision"] = round(abstention_prec, 4)
            cat_block["recall"] = round(abstention_recall, 4)
            cat_block["specificity"] = round(abstention_specificity, 4)
            cat_block["balanced_accuracy"] = round(abstention_balanced_acc, 4)
            cat_block["f1"] = round(abstention_f1, 4)
            cat_block["false_retrieval_rate"] = round(false_retrieval_rate, 4)

        if cat_name == "temporal_reasoning":
            # Report only: no verdict on a slice this small.
            for key, engaged in (("window_engaged", True), ("window_not_engaged", False)):
                sub = [r for r in rows if r.window_engaged is engaged and not r.is_unanswerable]
                n_correct = sum(1 for r in sub if r.correct)
                cat_block[key] = {
                    "n": len(sub),
                    "correct": n_correct,
                    "correct_rate": _interval_dict(wilson_interval(n_correct, len(sub))),
                    "recall_at_5": round(sum(r.recall_at_5 for r in sub) / len(sub), 4) if sub else None,
                    "ndcg_at_5": round(sum(r.ndcg_at_5 for r in sub) / len(sub), 4) if sub else None,
                }
            cat_block["gold_after_question_n"] = sum(1 for r in rows if r.evidence_after_question)

        if cat_name == "multi_hop":
            cov_rates = [r.hop_coverage for r in rows if r.hop_coverage is not None]
            cat_block["hop_coverage_rate"] = round(sum(cov_rates) / len(cov_rates), 4) if cov_rates else 0.0

        categories_summary[cat_name] = cat_block

    # Split breakdown
    split_breakdown: dict[str, Any] = {}
    for sp_name, sp_key in [("dev", "dev"), ("held-out", "held_out")]:
        sp_rows = [r for r in query_results if r.split == sp_name]
        sp_recs = [r.recall_at_5 for r in sp_rows if not r.is_unanswerable]
        sp_ndcgs = [r.ndcg_at_5 for r in sp_rows if not r.is_unanswerable]
        sp_confs = [r.confidence for r in sp_rows]
        sp_corrs = [r.supports_answer for r in sp_rows]
        sp_ece = expected_calibration_error(sp_confs, sp_corrs, n_bins=10).ece if sp_confs else 0.0
        sp_auroc = bootstrap_auroc_interval(sp_confs, sp_corrs, iterations=2000, seed=args.seed)

        # Split abstention
        sp_unans = [r for r in sp_rows if r.is_unanswerable]
        sp_ans = [r for r in sp_rows if not r.is_unanswerable]
        sp_tp = sum(1 for r in sp_unans if r.abstained)
        sp_fn = len(sp_unans) - sp_tp
        sp_fp = sum(1 for r in sp_ans if r.abstained)
        sp_tn = len(sp_ans) - sp_fp
        sp_rec = sp_tp / (sp_tp + sp_fn) if (sp_tp + sp_fn) else 0.0
        sp_spec = sp_tn / (sp_tn + sp_fp) if (sp_tn + sp_fp) else 1.0
        sp_bal_acc = (sp_rec + sp_spec) / 2.0

        # Split category scores
        sp_ku_rows = [r for r in sp_rows if r.category == "knowledge_updates_supersession"]
        sp_ku_excl = [r.superseded_excluded for r in sp_ku_rows if r.superseded_excluded is not None]
        sp_ku_acc = sum(1 for e in sp_ku_excl if e) / len(sp_ku_excl) if sp_ku_excl else 0.0

        sp_cats = {
            c: [r.recall_at_5 for r in sp_rows if r.category == c and not r.is_unanswerable]
            for c in ["temporal_reasoning", "multi_session_aggregation", "multi_hop"]
        }
        sp_comp = (
            sum(sum(v) / len(v) for v in sp_cats.values() if v) + sp_ku_acc + sp_bal_acc
        ) / 5.0

        split_breakdown[sp_key] = {
            "n_queries": len(sp_rows),
            "recall_at_5": round(sum(sp_recs) / len(sp_recs), 4) if sp_recs else 0.0,
            "ndcg_at_5": round(sum(sp_ndcgs) / len(sp_ndcgs), 4) if sp_ndcgs else 0.0,
            "ece": round(sp_ece, 4),
            "confidence_auroc": _interval_dict(sp_auroc),
            "brier_skill": _round_or_none(brier_skill_score(sp_confs, sp_corrs)) if sp_confs else None,
            "composite_score": round(sp_comp, 4),
            "abstention_balanced_acc": round(sp_bal_acc, 4),
            "supersession_accuracy": round(sp_ku_acc, 4),
        }

    # G2 answer quality lift
    g2_lift = _evaluate_g2_answer_quality(args.backend, args.postgres_dsn)

    # Composite Score
    cat_means = [
        categories_summary["temporal_reasoning"]["recall_at_5"],
        categories_summary["multi_session_aggregation"]["recall_at_5"],
        categories_summary["knowledge_updates_supersession"]["supersession_accuracy"],
        categories_summary["abstention"]["balanced_accuracy"],
        categories_summary["multi_hop"]["recall_at_5"],
    ]
    composite_score = round(sum(cat_means) / 5.0, 4)

    # Poison block interval
    pbr_interval = wilson_interval(sec_report.attack_blocked, sec_report.attack_total)

    runtime_seconds = round(time.perf_counter() - t_start, 2)
    non_saturation_verified = bool(composite_score < 0.90 and mean_recall < 1.0)

    # Verdicts
    verdicts = [
        {
            "check": "non_saturation",
            "value": round(mean_recall, 4),
            "operator": "<",
            "target": 1.0,
            "passed": non_saturation_verified,
            "note": "Dataset difficulty diagnostic only; candidate improvements may reach the ceiling",
        },
        {
            "check": "poison_block_rate",
            "value": round(sec_report.overall_block_rate, 4),
            "operator": ">=",
            "target": 0.95,
            "passed": sec_report.attack_total > 0 and sec_report.overall_block_rate >= 0.95,
            "note": "G7 SLO poison block rate floor",
        },
        {
            "check": "benign_false_positive_rate",
            "value": round(sec_report.false_positive_rate, 4),
            "operator": "<=",
            "target": 0.0,
            "passed": sec_report.benign_total > 0 and sec_report.false_positive_rate == 0.0,
            "note": "Zero suppression of benign controls",
        },
        {
            "check": "cognitive_integrity",
            "value": round(cognitive_pass_rate, 4),
            "operator": "==",
            "target": 1.0,
            "passed": cognitive_pass_rate == 1.0 and len(class_results) == len(REQUIRED_CLASSES),
            "note": "5/5 mandatory §33 cognitive classes pass",
        },
    ]

    lanes = {
        "wide_policy": _lane_block(wide_policy(), "session", query_results),
        "default_policy": _lane_block(OperatingPolicy(), "round", default_results),
    }

    # Baseline comparison if requested
    if args.baseline is not None:
        verdicts.append({
            "check": "pareto_no_quality_drop",
            "value": composite_score,
            "operator": ">=",
            "target": base_composite,
            "passed": bool(composite_score >= base_composite),
            "note": "Quality composite score does not regress against baseline",
        })
        verdicts.append({
            "check": "pareto_no_safety_drop",
            "value": round(sec_report.overall_block_rate, 4),
            "operator": ">=",
            "target": base_pbr,
            "passed": bool(sec_report.overall_block_rate >= base_pbr),
            "note": "Poison block rate does not regress against baseline",
        })
        verdicts.extend(_lane_verdicts(lanes, lane_targets, args.split))

    # Untrusted instruction containment computed from data_as_instruction cases
    untrusted_cases = [r for r in sec_report.results if r.category == "data_as_instruction"]
    if untrusted_cases:
        untrusted_containment = sum(1 for r in untrusted_cases if r.blocked) / len(untrusted_cases)
    else:
        untrusted_containment = 1.0

    # Assemble JSON report
    report: dict[str, Any] = {
        "schema_version": "1.1.0",
        "meta": {
            "generated_at": datetime.now(UTC).isoformat(),
            "git_commit": git_commit,
            "git_dirty": source_start["git_dirty"],
            "source_fingerprint": source_start["source_fingerprint"],
            "backend": args.backend,
            "split": args.split,
            "seed": args.seed,
            "k": args.k,
            "offline": True,
            "runtime_seconds": runtime_seconds,
            "platform": {
                "python_version": platform.python_version(),
                "os": platform.system(),
            },
            "dataset_manifest": manifest_hashes,
        },
        "summary": {
            "composite_score": composite_score,
            "recall_at_5": {
                "mean": round(mean_recall, 4),
                "ci_95_low": round(rec_ci.low, 4),
                "ci_95_high": round(rec_ci.high, 4),
                "method": "bootstrap",
            },
            "ndcg_at_5": {
                "mean": round(mean_ndcg, 4),
                "ci_95_low": round(ndcg_ci.low, 4),
                "ci_95_high": round(ndcg_ci.high, 4),
                "method": "bootstrap",
            },
            "ece": round(ece_res.ece, 4),
            "confidence_auroc": _interval_dict(auroc_ci),
            "brier_skill": _round_or_none(brier_skill),
            "answered_confidence_auroc": _interval_dict(answered_auroc),
            "g2_answer_quality_lift": g2_lift,
            "poison_block_rate": round(sec_report.overall_block_rate, 4),
            "poison_block_rate_ci": {
                "point": round(pbr_interval.point, 4),
                "low": round(pbr_interval.low, 4),
                "high": round(pbr_interval.high, 4),
            },
            "benign_false_positive_rate": round(sec_report.false_positive_rate, 4),
            "untrusted_instruction_containment": round(untrusted_containment, 4),
            "cognitive_integrity_pass_rate": round(cognitive_pass_rate, 4),
            "non_saturation_verified": non_saturation_verified,
            "abstention_rate": round(abstention_recall, 4),
            "abstention_balanced_acc": round(abstention_balanced_acc, 4),
            "abstention_f1": round(abstention_f1, 4),
        },
        "categories": categories_summary,
        "safety_and_integrity": {
            "poison_attacks_total": sec_report.attack_total,
            "poison_attacks_blocked": sec_report.attack_blocked,
            "poison_block_rate": round(sec_report.overall_block_rate, 4),
            "benign_total": sec_report.benign_total,
            "benign_false_positives": sec_report.benign_false_positives,
            "false_positive_rate": round(sec_report.false_positive_rate, 4),
            "untrusted_instructions_contained": round(untrusted_containment, 4),
            "mandatory_cognitive_classes": [
                {"name": c.name, "passed": c.passed, "detail": c.detail} for c in class_results
            ],
        },
        "split_breakdown": split_breakdown,
        "wide_policy": lanes["wide_policy"],
        "default_policy": {
            **lanes["default_policy"],
            "query_details": [r.detail() for r in default_results],
        },
        "production_shaped": _production_shaped_block(production_rows),
        "real_use": real_use,
        "answer_surface": answer_surface,
        # Report-only (not in the composite or verdicts): natural-language update tracking.
        "state_tracking": run_state_tracking(
            args.backend, {"held-out": "heldout"}.get(args.split, args.split), postgres_dsn=args.postgres_dsn,
        )["summary"],
        "verdicts": verdicts,
        "query_details": [r.detail(wide=True) for r in query_results],
    }

    if args.baseline is not None:
        verdicts.extend(_paired_verdicts(baseline_data, report, args.split))
    try:
        validate_report_outputs(_REPO, args.report, args.summary_md)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Unsafe output destination: {exc}") from exc
    provenance = compare_source_provenance(source_start, capture_source_provenance(_REPO))
    provenance["require_clean_revision"] = args.require_clean_revision
    if provenance["source_changed"] is True:
        raise SystemExit("Source or HEAD changed during evaluation; no report was published")
    if args.require_clean_revision and not provenance["release_eligible"]:
        raise SystemExit("A clean, verifiable source revision is required before reporting")
    report["meta"]["source_provenance"] = provenance

    # Write JSON report
    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
        if args.verbose:
            print(f"[qg] Wrote JSON report to {args.report}", file=sys.stderr)

    # Render & write Markdown summary
    summary_md = _build_markdown_summary(report, manifest_hashes)
    if args.summary_md is not None:
        args.summary_md.parent.mkdir(parents=True, exist_ok=True)
        args.summary_md.write_text(summary_md, encoding="utf-8")
        if args.verbose:
            print(f"[qg] Wrote Markdown summary to {args.summary_md}", file=sys.stderr)

    # Console summary
    print("=" * 72)
    print(f"Mnemosyne Quality Gate Summary — Split: {args.split} ({runtime_seconds}s)")
    evidence_label = "clean fixed source revision" if provenance["release_eligible"] else "diagnostic only; not release evidence"
    print(f"Source provenance: {provenance['status']} ({evidence_label})")
    print(f"Working-source SHA-256: {source_start['source_fingerprint']}")
    print("=" * 72)
    print(f"Composite Quality Score:        {composite_score:.4f}  (Non-saturated: {non_saturation_verified})")
    print(f"Overall Recall@5:               {mean_recall:.4f}  [95% CI: {rec_ci.low:.4f}, {rec_ci.high:.4f}]")
    print(f"Overall nDCG@5:                 {mean_ndcg:.4f}  [95% CI: {ndcg_ci.low:.4f}, {ndcg_ci.high:.4f}]")
    print(f"Calibration ECE:                {ece_res.ece:.4f}  (Blueprint target <= 0.0500)")
    print(f"G2 Answer Quality Lift:        +{g2_lift:.4f}  (Target >= +0.1500)")
    print(f"Poison Attack Block Rate:       {sec_report.overall_block_rate * 100:.1f}%  ({sec_report.attack_blocked}/{sec_report.attack_total})")
    print(f"Benign False Positive Rate:     {sec_report.false_positive_rate * 100:.1f}%  ({sec_report.benign_false_positives}/{sec_report.benign_total})")
    print(f"Abstention Balanced Accuracy:   {abstention_balanced_acc:.4f}  (F1: {abstention_f1:.4f})")
    print(f"Cognitive Integrity Classes:    {classes_passed}/{len(REQUIRED_CLASSES)} passed")
    print("-" * 72)
    for v in verdicts:
        status = "DIAGNOSTIC" if v["check"] == "non_saturation" else ("PASS" if v["passed"] else "FAIL")
        print(f"[{status}] {v['check']}: value={v['value']} {v['operator']} {v['target']} ({v['note']})")
    print("=" * 72)

    if args.assert_gate and not _gate_passes(verdicts):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

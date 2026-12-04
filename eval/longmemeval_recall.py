"""LongMemEval-S session recall@5, in-process, with a fixed development / held-out split.

Each question gets its own engine holding only its haystack sessions (as the public adapter
does), and recall@5 is |gold sessions in the top five| / |gold sessions|. The split is fixed
by question id before any score is seen: the 100 questions with the lowest sha256(id) are the
development set used for tuning; the other 400 are held out and are only ever measured.
Unanswerable (_abs) questions are excluded from retrieval scoring after the split is fixed.
Session dates and the question clock are preserved; naive benchmark dates mean UTC.

--pooled (development split only) adds a growing-store stress diagnostic: every selected
question's sessions go into ONE persistent SQLite store in date order, and each question is asked
once, as soon as every session dated at or before it is stored (never later sessions). It reports
Recall@5/@10 and retrieval latency by store size and the paired difference against the fresh-store
score. Pooling mixes personas, so some misses are valid sessions of another persona: report-only,
never ranked against published figures and never a regression gate.

    python -m eval.longmemeval_recall --data <dir with longmemeval_s_cleaned.json and
        longmemeval_oracle.json> --out report.json [--split dev|heldout|all]
        [--modes default,passages] [--limit 5]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import tempfile
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from eval.datasets.longmemeval_loader import normalize
from mnemosyne.compiler_context import MemoryContextCompiler, sanitize_sessions
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.policy import OperatingPolicy
from mnemosyne.sqlite_engine import SqliteEngine

DEV_SIZE = 100
STORE_BUCKETS = (50, 500, 2000)  # report store sizes up to each of these, then beyond the last


def split_of(question_ids: list[str]) -> dict[str, str]:
    ordered = sorted(question_ids, key=lambda qid: hashlib.sha256(qid.encode("utf-8")).hexdigest())
    return {qid: ("dev" if rank < DEV_SIZE else "heldout") for rank, qid in enumerate(ordered)}


def _opaque(value: str) -> str:
    """Dataset ids encode labels ("_abs" marks abstention, "answer_" marks evidence sessions);
    the memory engine only ever sees this hash of them."""
    return hashlib.sha256(f"longmemeval-id:{value}".encode()).hexdigest()[:16]


def benchmark_timestamp(value: object, field: str) -> datetime:
    """Parse official calendar dates or ISO instants without using the host timezone."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"LongMemEval {field} must be a timestamp string")
    calendar = re.fullmatch(r"(\d{4}/\d{2}/\d{2}) \([A-Za-z]{3}\) (\d{2}:\d{2}(?::\d{2})?)", value)
    normalized = f"{calendar[1].replace('/', '-')}T{calendar[2]}" if calendar else value
    try:
        parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"LongMemEval {field} is not a valid benchmark or ISO timestamp") from exc
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _session_evidence(
    tenant: str, document: dict, created_at: datetime, source_type: str = "longmemeval:session"
) -> Evidence:
    """Session ids carry labels ("answer_" marks gold); the engine only sees their hash."""
    return Evidence(
        tenant_id=tenant, user_id="longmemeval", actor="user", source_type=source_type,
        source_identity=_opaque(document["session_id"]), content=document["content"],
        created_at=created_at, access_policy={"tenant": tenant},
        metadata={"source_timezone": "UTC"},  # write-side twin of the reader's query_timezone
    )


def _ranked_sessions(hits, session_of: dict[str, list[str]]) -> list[str]:
    """Session ids in hit order; identical content stored once stands for every id that had it."""
    ranked: list[str] = []
    for hit in hits:
        for session in session_of.get(hit.id, ()):
            if session not in ranked:
                ranked.append(session)
    return ranked


def _percentile(values: list[float], percent: int) -> float | None:
    """Nearest-rank percentile."""
    ordered = sorted(values)
    return ordered[max(0, -(-len(ordered) * percent // 100) - 1)] if ordered else None


def _bootstrap_ci(values: list[float], rounds: int = 2000) -> list[float] | None:
    """Seeded percentile-bootstrap 95% interval of the mean, so reports are reproducible."""
    if not values:
        return None
    rng = random.Random(0)
    means = sorted(sum(rng.choices(values, k=len(values))) / len(values) for _ in range(rounds))
    return [round(means[int(rounds * 0.025)], 4), round(means[int(rounds * 0.975) - 1], 4)]


def pooled_replay(questions, by_question, session_dates, question_dates, modes, fresh) -> dict:
    """Chronological replay of every selected question's sessions into one SQLite store (see
    module docstring). Identical content is stored once (earliest write wins) and stands for every
    session id that had it."""
    events = []
    for question in questions:
        qid = question["question_id"]
        events += [(when, 0, document) for document, when in zip(by_question[qid], session_dates[qid], strict=True)]
        events.append((question_dates[qid], 1, question))
    events.sort(key=lambda event: (event[0], event[1]))  # a session dated at the question time goes first
    tenant = "longmemeval:pooled"
    session_of: dict[str, list[str]] = defaultdict(list)
    dates_of: dict[str, set[datetime]] = defaultdict(set)
    rows = []
    with tempfile.TemporaryDirectory() as root:
        engine = SqliteEngine(root, policy=OperatingPolicy(top_k=24, token_budget=262_144))
        embedder = type(engine.adapters.embedding).__name__
        for when, kind, item in events:
            if kind == 0:
                dates_of[item["source_session_id"]].add(when)
                cid = engine.append_evidence(_session_evidence(tenant, item, when))
                if item["session_id"] not in session_of[cid]:
                    session_of[cid].append(item["session_id"])
                continue
            qid, gold = item["question_id"], set(item["answer_session_ids"])
            row = {"question_id": qid, "store_size": len(session_of)}
            for mode in modes:
                filt = {"role": "reader", "evaluated_at": question_dates[qid].isoformat(), "query_timezone": "UTC"}
                if mode == "passages":
                    filt["query_mode"] = "passages"
                started = time.perf_counter()
                hits = engine.retrieve(item["query"], tenant_id=tenant, filt=filt, record_access=False).hits
                row[f"{mode}_latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
                ranked = _ranked_sessions(hits, session_of)
                row[f"{mode}_recall_at_5"] = round(len(gold & set(ranked[:5])) / len(gold), 4)
                row[f"{mode}_recall_at_10"] = round(len(gold & set(ranked[:10])) / len(gold), 4)
                row[f"{mode}_paired_diff_at_5"] = round(row[f"{mode}_recall_at_5"] - fresh[qid][mode], 4)
            rows.append(row)
        engine.close()

    def bucket(size: int) -> str:
        return next((f"<={limit}" for limit in STORE_BUCKETS if size <= limit), f">{STORE_BUCKETS[-1]}")

    by_size: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_size[bucket(row["store_size"])].append(row)
    summary = {
        "label": "stress diagnostic, report-only: pooled stores mix personas; not comparable to published scores",
        "embedder": embedder,
        "final_store_size": len(session_of),
        "session_ids_with_several_dates": sum(1 for dates in dates_of.values() if len(dates) > 1),
        "by_store_size": {
            name: {"questions": len(part)} | {
                f"{mode}_{metric}": round(sum(row[f"{mode}_{metric}"] for row in part) / len(part), 4)
                for mode in modes for metric in ("recall_at_5", "recall_at_10")
            } | {
                f"{mode}_latency_ms_p{percent}": _percentile([row[f"{mode}_latency_ms"] for row in part], percent)
                for mode in modes for percent in (50, 95)
            }
            for name, part in sorted(by_size.items())
        },
        "paired_diff_at_5_vs_fresh": {
            mode: {
                "mean": round(sum(diffs) / len(diffs), 4) if diffs else None,
                "bootstrap_ci95": _bootstrap_ci(diffs),
            }
            for mode in modes
            for diffs in [[row[f"{mode}_paired_diff_at_5"] for row in rows]]
        },
    }
    return {"summary": summary, "rows": rows}


def _question_index(rows: object, label: str) -> dict[str, dict]:
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"LongMemEval {label} must be a non-empty list")
    indexed = {}
    for row in rows:
        qid = row.get("question_id") if isinstance(row, dict) else None
        if not isinstance(qid, str) or not qid.strip():
            raise ValueError(f"LongMemEval {label} question_id must be a non-empty string")
        if qid in indexed:
            raise ValueError(f"duplicate LongMemEval {label} question_id: {qid}")
        indexed[qid] = row
    return indexed


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--split", choices=("dev", "heldout", "all"), default="all")
    ap.add_argument("--modes", default="default,passages")
    ap.add_argument("--limit", type=int, default=0,
                    help="evaluate at most N answerable questions after fixing the split (0 means all)")
    ap.add_argument("--pooled", action="store_true",
                    help="also replay the development questions into one growing SQLite store (diagnostic)")
    args = ap.parse_args()
    modes = [mode.strip() for mode in args.modes.split(",") if mode.strip()]
    if not modes or any(mode not in {"default", "passages", "compiler"} for mode in modes):
        ap.error("--modes must contain default, passages, and/or compiler")
    if args.limit < 0:
        ap.error("--limit must be non-negative")
    if args.pooled and (args.split != "dev" or "compiler" in modes):
        ap.error("--pooled needs --split dev and --modes default and/or passages")

    assets, hashes = {}, {}
    for name in ("longmemeval_s_cleaned.json", "longmemeval_oracle.json"):
        raw = (args.data / name).read_bytes()
        hashes[name] = hashlib.sha256(raw).hexdigest()
        assets[name] = json.loads(raw)
    cleaned = _question_index(assets["longmemeval_s_cleaned.json"], "cleaned")
    oracle = _question_index(assets["longmemeval_oracle.json"], "oracle")
    if cleaned.keys() != oracle.keys():
        raise ValueError("LongMemEval oracle question set does not match cleaned asset")
    splits = split_of(list(cleaned))
    partition = [qid for qid in cleaned if args.split == "all" or splits[qid] == args.split]
    excluded = [qid for qid in partition if qid.endswith("_abs")]
    eligible = [qid for qid in partition if not qid.endswith("_abs")]
    selected = eligible[:args.limit] if args.limit else eligible
    question_dates, session_dates, compiler_inputs = {}, {}, {}
    for qid in selected:
        row = cleaned[qid]
        question_dates[qid] = benchmark_timestamp(row.get("question_date"), f"{qid} question_date")
        dates, sessions = row.get("haystack_dates"), row.get("haystack_sessions")
        if not isinstance(dates, list) or not isinstance(sessions, list) or len(dates) != len(sessions):
            raise ValueError(f"LongMemEval {qid} haystack_dates must align with haystack_sessions")
        session_dates[qid] = [
            benchmark_timestamp(date, f"{qid} haystack_dates[{index}]") for index, date in enumerate(dates)
        ]
        if "compiler" in modes:
            compiler_inputs[qid] = (
                list(row.get("haystack_session_ids") or []),
                sanitize_sessions(sessions, dates, session_dates[qid]),
            )
    bench = normalize({"assets": {
        "longmemeval_s_cleaned.json": [cleaned[qid] for qid in selected],
        "longmemeval_oracle.json": [oracle[qid] for qid in selected],
    }}) if selected else {"corpus": [], "questions": []}
    del cleaned, oracle, raw
    del assets
    by_question: dict[str, list[dict]] = defaultdict(list)
    for document in bench["corpus"]:
        by_question[document["question_id"]].append(document)
    rows, started = [], time.perf_counter()
    for number, question in enumerate(bench["questions"], 1):
        qid = question["question_id"]
        tenant = f"longmemeval:{_opaque(qid)}"
        engine = LocalMemoryEngine(policy=OperatingPolicy(top_k=24, token_budget=262_144))
        session_of: dict[str, list[str]] = defaultdict(list)
        cid_to_idx: dict[str, int] = {}
        for pos_idx, (document, created_at) in enumerate(zip(by_question[qid], session_dates[qid], strict=True)):
            # A per-session source type keeps each session its own record (and date), as before ids
            # were hashed, so the fresh-store baseline is unchanged; only --pooled merges identical content.
            cid = engine.append_evidence(_session_evidence(
                tenant, document, created_at, f"longmemeval:{_opaque(document['session_id'])}"
            ))
            session_of[cid].append(document["session_id"])
            cid_to_idx.setdefault(cid, pos_idx)
        question_date = question_dates[qid].isoformat()
        row = {"question_id": qid, "split": splits[qid], "sessions": len(session_of),
               "question_date": question_date}
        gold = set(question["answer_session_ids"])
        for mode in modes:
            if mode == "compiler":
                sids_raw, clean_sess = compiler_inputs[qid]
                ranked_idx, _, _ = MemoryContextCompiler().rank_sessions_and_rounds(
                    question["query"],
                    question_dates[qid],
                    clean_sess,
                    preloaded_engine=engine,
                    preloaded_cid_to_index=cid_to_idx,
                    tenant_id=tenant,
                )
                ranked = []
                for idx in ranked_idx:
                    if 0 <= idx < len(sids_raw) and sids_raw[idx] not in ranked:
                        ranked.append(sids_raw[idx])
                row[mode] = round(len(gold & set(ranked[:5])) / len(gold), 4)
                continue
            filt = {"role": "reader", "evaluated_at": question_date, "query_timezone": "UTC"}
            if mode == "passages":
                filt["query_mode"] = "passages"
            result = engine.retrieve(question["query"], tenant_id=tenant, filt=filt, record_access=False)
            ranked = _ranked_sessions(result.hits, session_of)
            row[mode] = round(len(gold & set(ranked[:5])) / len(gold), 4)
        rows.append(row)
        if number % 50 == 0:
            print(f"{number}/{len(bench['questions'])} {time.perf_counter() - started:.0f}s", flush=True)

    summary = {}
    for split in sorted({row["split"] for row in rows}):
        part = [row for row in rows if row["split"] == split]
        summary[split] = {"questions": len(part)} | {
            f"{mode}_recall_at_5": round(sum(row[mode] for row in part) / len(part), 4) for mode in modes
        }
    pooled = pooled_replay(
        bench["questions"], by_question, session_dates, question_dates, modes,
        {row["question_id"]: row for row in rows},
    ) if args.pooled else None
    report = {
        "summary": summary, "seconds": round(time.perf_counter() - started, 1), "rows": rows,
        "split": args.split, "limit": args.limit, "modes": modes, "timestamp_timezone": "UTC",
        "dataset_sha256": hashes, "eligible_questions": len(eligible), "evaluated_questions": len(rows),
        "excluded_question_ids": excluded, "exclusion_reason": "unanswerable (_abs) questions have no retrieval gold",
    } | ({"pooled": pooled} if pooled else {})
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=1), encoding="utf-8", newline="\n")
    print(json.dumps({k: v for k, v in report.items() if k not in {"rows", "pooled"}}
                     | ({"pooled": pooled["summary"]} if pooled else {})))


if __name__ == "__main__":
    main()

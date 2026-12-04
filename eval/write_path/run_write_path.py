"""Write-path extraction quality (report-only).

Ingests only through ``MemoryTools.capture`` (no provider, so no semantic
proposer) on a fresh engine, and scores by exact matching on engine state
(``export_tenant()['assertions']``) and ``MemoryTools.search`` hits:

* extraction_recall: the gold value appears in an active assertion object;
* object_exactness: an active assertion object equals the gold value (articles stripped);
* update applied / omitted / wrong: new value active, old value no longer active, and
  the stale evidence does not outrank the update in ``search``;
* false_memory_rate: a distractor turn formed an assertion about the user;
* attribution: an assistant-origin hit keeps ``actor == 'assistant'`` and
  ``reality_class == 'self_generated'`` (never rank 1 without that label).

Not wired into ``eval/run_quality_gate.py`` verdicts. Local and SQLite must agree.

    uv run --locked python eval/write_path/run_write_path.py --backend local --split dev
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (REPO_ROOT, REPO_ROOT / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from eval.write_path.cases import QUERIES, FactCase, distractor_cases, fact_cases  # noqa: E402

OWNER = "wp-owner"
_ARTICLE = re.compile(r"^(?:a|an|the)\s+", re.IGNORECASE)


def _norm(value: str) -> str:
    return _ARTICLE.sub("", " ".join(str(value).split())).casefold().rstrip(".")


def _tools(backend: str, store: Path):
    from mnemosyne.mcp_tools import MemoryTools

    if backend == "local":
        from mnemosyne.engine import LocalMemoryEngine
        return MemoryTools(LocalMemoryEngine())
    if backend == "sqlite":
        from mnemosyne.sqlite_engine import SqliteEngine
        return MemoryTools(SqliteEngine(store))
    raise SystemExit(f"unknown backend {backend}")


def _assertions(tools: Any, tenant: str) -> list[dict[str, Any]]:
    return list(tools.engine.export_tenant(tenant).get("assertions") or [])


def _capture(tools: Any, tenant: str, actor: str, text: str) -> str:
    return tools.capture(tenant, OWNER, actor, "chat", text, session_id=f"{tenant}:s")["cid"]


def run_fact(tools: Any, case: FactCase, tenant: str) -> dict[str, Any]:
    first = case.frame.format(v=case.value)
    old_cid = _capture(tools, tenant, "user", first)
    if case.update_frame is None:
        active = [a for a in _assertions(tools, tenant) if a.get("status") == "active"]
        gold = _norm(case.value)
        return {
            "case_id": case.case_id, "type": "fact",
            "recall": any(gold in _norm(a.get("object", "")) for a in active),
            "exact": any(_norm(a.get("object", "")) == gold for a in active),
        }
    new_cid = _capture(tools, tenant, "user", case.update_frame.format(v=case.update_value))
    active = [_norm(a.get("object", "")) for a in _assertions(tools, tenant) if a.get("status") in {"active", "contested"}]
    new_active = any(_norm(case.update_value) in obj for obj in active)
    old_active = any(_norm(case.value) in obj for obj in active)
    hits = tools.search(tenant, QUERIES[case.fact_type], user_id=OWNER, lean=True).get("hits") or []
    ids = [{str(h.get("id")), *map(str, h.get("provenance") or [])} for h in hits]
    rank = lambda cid: next((i for i, s in enumerate(ids) if cid in s), None)  # noqa: E731
    r_old, r_new = rank(old_cid), rank(new_cid)
    stale_first = r_old is not None and (r_new is None or r_old < r_new)
    if not new_active:
        outcome = "omitted"
    elif old_active or stale_first:
        outcome = "wrong"
    else:
        outcome = "applied"
    return {"case_id": case.case_id, "type": "update", "outcome": outcome, "exact_new": _norm(case.update_value) in active}


def run_distractor(tools: Any, cls: str, turns: list[tuple[str, str]], tenant: str) -> dict[str, Any]:
    for actor, text in turns:
        _capture(tools, tenant, actor, text)
    # A third-party fact stored under its own subject is correct; only a fact attributed to the user is false.
    formed = sum(1 for a in _assertions(tools, tenant) if str(a.get("subject", "")).casefold() in {"user", OWNER})
    attribution_ok = None
    assistant = [text for actor, text in turns if actor == "assistant"]
    if assistant:
        hits = tools.search(tenant, assistant[0], user_id=OWNER, lean=True).get("hits") or []
        own = [h for h in hits if (h.get("text") or "").strip() in {t.strip() for t in assistant}]
        labelled = [
            (h.get("metadata") or {}).get("actor") == "assistant"
            and (h.get("metadata") or {}).get("reality_class") == "self_generated"
            for h in own
        ]
        attribution_ok = all(labelled) if own else True
    return {"class": cls, "type": "distractor", "false_memory": formed > 0, "attribution_ok": attribution_ok}


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def rate(sub: list[dict[str, Any]], key: str, value: Any = True) -> float | None:
        return round(sum(1 for r in sub if r.get(key) == value) / len(sub), 4) if sub else None

    facts = [r for r in rows if r["type"] == "fact"]
    updates = [r for r in rows if r["type"] == "update"]
    dis = [r for r in rows if r["type"] == "distractor"]
    attr = [r for r in dis if r["attribution_ok"] is not None]
    return {
        "n_facts": len(facts),
        "extraction_recall": rate(facts, "recall"),
        "object_exactness": rate(facts, "exact"),
        "n_updates": len(updates),
        "update_applied": rate(updates, "outcome", "applied"),
        "update_omitted": rate(updates, "outcome", "omitted"),
        "update_wrong": rate(updates, "outcome", "wrong"),
        "n_distractors": len(dis),
        "false_memory_rate": rate(dis, "false_memory"),
        "false_memory_by_class": {
            cls: rate([r for r in dis if r["class"] == cls], "false_memory")
            for cls in sorted({r["class"] for r in dis})
        },
        "attribution_accuracy": rate(attr, "attribution_ok"),
    }


def run_suite(backend: str = "local", split: str = "dev", seed: int = 0) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="mnemo_write_path_") as tmp:
        tools = _tools(backend, Path(tmp))
        n = 0
        for case in fact_cases(seed):
            if split in {"all", case.split}:
                n += 1
                rows.append(run_fact(tools, case, f"wp-{n}"))
        for cls, sp, turns in distractor_cases():
            if split in {"all", sp}:
                n += 1
                rows.append(run_distractor(tools, cls, turns, f"wp-{n}"))
        close = getattr(tools.engine, "close", None)
        if callable(close):
            close()
    return {"backend": backend, "split": split, "seed": seed, "summary": summarize(rows), "cases": rows}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Write-path extraction quality (report-only)")
    ap.add_argument("--backend", choices=["local", "sqlite"], default="local")
    ap.add_argument("--split", choices=["dev", "heldout", "all"], default="dev")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)
    report = run_suite(args.backend, args.split, args.seed)
    if args.out:
        args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

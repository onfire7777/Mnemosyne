#!/usr/bin/env python3
"""Dev-split ablation of query-support cap families (measurement only).

Each variant is built in memory from ``src/mnemosyne/retrieval.py`` with one family's
anchor-cap writes turned into no-ops; production code is never changed. Reads only
``quality_gate_dev.json`` and reports abstention recall, specificity, balanced accuracy
and the dev indices whose abstain decision differs from the baseline.

    uv run --locked python eval/support_ab.py [family ...]
"""
from __future__ import annotations

import argparse
import json
import sys
import types
from pathlib import Path
from typing import Any

_REPO = Path(__file__).resolve().parent.parent
for _p in (_REPO, _REPO / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import mnemosyne._engine_common as _engine_common  # noqa: E402
import mnemosyne.pipeline as _pipeline  # noqa: E402
import mnemosyne.retrieval as _retrieval  # noqa: E402

DEV_DATASET = _REPO / "eval" / "datasets" / "quality_gate" / "quality_gate_dev.json"

# family -> (cap-write call prefix in retrieval.py, expected number of sites)
FAMILIES: dict[str, tuple[str, int]] = {
    "5c_attribute_focal": ("missing_focal.append(attr_norm", 1),
    "5d_verb_focal": ("missing_focal.append(q_verb", 1),
    # The single-date and undated checks share a write. Multi-date clauses have their own.
    "date_entity_co_support": ('missing_arguments.append("date_entity_co_support"', 2),
    "or_disjunction_co_support": ('missing_arguments.append("or_disjunction_co_support"', 1),
    "wh_ambig_pair_co_support": ('missing_arguments.append("wh_ambig_pair_co_support"', 1),
    "split_entity_support": ('missing_arguments.append("split_entity_support"', 1),
    "conjunctions": ("missing_conjunctions.append(", 3),
}


def variant_query_support(family: str) -> Any:
    """Return ``query_support`` from a copy of retrieval.py with ``family``'s cap writes discarded."""
    prefix, expected = FAMILIES[family]
    source = Path(_retrieval.__file__).read_text(encoding="utf-8")
    found = source.count(prefix)
    if found != expected:
        raise SystemExit(f"{family}: expected {expected} cap writes, found {found}; update FAMILIES")
    call = prefix.split("(", 1)[0] + "("
    module = types.ModuleType(f"mnemosyne._support_ab_{family}")
    module.__dict__.update(__file__=_retrieval.__file__, _ab_discard=lambda *_args: None)
    sys.modules[module.__name__] = module  # dataclasses resolve their defining module
    exec(compile(source.replace(prefix, prefix.replace(call, "_ab_discard(", 1)), _retrieval.__file__, "exec"),
         module.__dict__)
    return module.query_support


def _abstention_row(name: str, results: list[Any]) -> dict[str, Any]:
    unans = [r for r in results if r.is_unanswerable]
    ans = [r for r in results if not r.is_unanswerable]
    recall = sum(r.abstained for r in unans) / len(unans) if unans else 0.0
    specificity = sum(not r.abstained for r in ans) / len(ans) if ans else 1.0
    return {
        "variant": name,
        "abstained_unanswerable": f"{sum(r.abstained for r in unans)}/{len(unans)}",
        "answered_answerable": f"{sum(not r.abstained for r in ans)}/{len(ans)}",
        "balanced_accuracy": round((recall + specificity) / 2.0, 4),
    }


def _run_dev(items: list[dict[str, Any]], support: Any) -> list[Any]:
    from eval.run_quality_gate import QualityGateEngineContext, _evaluate_qa_item

    saved = (_pipeline.query_support, _engine_common.query_support)
    _pipeline.query_support = _engine_common.query_support = support
    try:
        with QualityGateEngineContext("local", None, 42) as ctx:
            return [_evaluate_qa_item(item, ctx) for item in items]
    finally:
        _pipeline.query_support, _engine_common.query_support = saved


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("families", nargs="*", default=list(FAMILIES), help=", ".join(FAMILIES))
    args = parser.parse_args(argv)
    if unknown := set(args.families) - set(FAMILIES):
        parser.error(f"unknown families: {sorted(unknown)}")
    items = json.loads(DEV_DATASET.read_text(encoding="utf-8"))["queries"]
    if any(item.get("split") != "dev" for item in items):
        raise SystemExit("support_ab reads the dev split only")
    baseline = _run_dev(items, _retrieval.query_support)
    rows = [_abstention_row("baseline", baseline)]
    for family in args.families:
        results = _run_dev(items, variant_query_support(family))
        row = _abstention_row(family, results)
        row["differs_at"] = [i for i, (a, b) in enumerate(zip(baseline, results)) if a.abstained != b.abstained]
        rows.append(row)
    print(json.dumps(rows, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

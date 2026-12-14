#!/usr/bin/env python3
"""Grade hard QA by checking for the answer and the absence of its distractor.

A corpus containing both the correct and contradictory answer is ambiguous.
This measures retrieval of unambiguous context, not the performance of a model.
The quality gate binds a dataset once. The standalone JSON command accepts
question, context and gold on stdin and writes a score on stdout. Override
MNEMO_EVAL_QA_DATASET to supply another dataset.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path

_DEFAULT_QA = Path(__file__).resolve().parent / "qa_hard_v2.json"


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


def _present(answer: str, text: str) -> bool:
    # Do not treat "weekly" as a match inside "biweekly".
    return bool(answer and re.search(r"(?<!\w)" + re.escape(answer) + r"(?!\w)", text))


def make_distractor_judge(dataset: dict) -> Callable[[str, str, str], float]:
    """Resolve aliases and distractors together. Different questions can share a gold answer."""
    by_question = {}
    by_gold = {}
    for row in dataset["queries"]:
        if not row.get("gold_answer") or not row.get("distractor_answer"):
            continue
        aliases = frozenset(_norm(a) for a in [row["gold_answer"], *row.get("gold_aliases", [])] if a)
        case = aliases, _norm(row["distractor_answer"])
        question = _norm(row.get("query", ""))
        for alias in aliases:
            if question:
                by_question[question, alias] = case
            if by_gold.setdefault(alias, case) != case:
                by_gold[alias] = None  # ambiguous without the question

    def grade(question: str, context: str, gold: str) -> float:
        text, answer = _norm(context), _norm(gold)
        if not answer:
            return float(not text)
        case = by_question.get((_norm(question), answer)) or by_gold.get(answer)
        aliases, distractor = case or ((answer,), "")
        return float(any(_present(a, text) for a in aliases) and not _present(distractor, text))

    return grade


def score(question: str, context: str, gold: str) -> float:
    path = Path(os.environ.get("MNEMO_EVAL_QA_DATASET", _DEFAULT_QA))
    judge = make_distractor_judge(json.loads(path.read_text(encoding="utf-8")))
    return judge(question, context, gold)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        question, context, gold = (payload[key] for key in ("question", "context", "gold"))
        if gold is None:
            gold = ""
        if not all(isinstance(value, str) for value in (question, context, gold)):
            raise ValueError
        grade = score(question, context, gold)
    except (OSError, ValueError, KeyError, TypeError):
        print("Invalid judge input or dataset", file=sys.stderr)
        return 2
    print(json.dumps({"score": grade}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

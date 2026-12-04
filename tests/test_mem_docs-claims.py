"""README quality-gate figures must match the receipt each row links to."""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _row(readme: str, label: str) -> tuple[str, dict]:
    line = next(ln for ln in readme.splitlines() if ln.startswith(f"| {label}"))
    link = re.search(r"\]\((eval/reports/[^)#]+\.json)\)", line)
    assert link, f"README row {label!r} must link a JSON gate receipt"
    return line, json.loads((REPO / link.group(1)).read_text(encoding="utf-8"))


def _shown(line: str, pattern: str) -> str:
    match = re.search(pattern, line)
    assert match, pattern
    return match.group(1)


def _equal_at_shown_precision(shown: str, value: float) -> bool:
    decimals = len(shown.split(".")[1])
    return f"{value:.{decimals}f}" == shown


def test_readme_quality_gate_figures_match_linked_receipt() -> None:
    readme = (REPO / "README.md").read_text(encoding="utf-8")

    line, report = _row(readme, "Retrieval recall@5")
    summary = report["summary"]
    assert _equal_at_shown_precision(_shown(line, r"\*\*([0-9.]+)\*\*"), summary["recall_at_5"]["mean"])
    assert _equal_at_shown_precision(_shown(line, r"nDCG@5 ([0-9.]+)"), summary["ndcg_at_5"]["mean"])

    line, report = _row(readme, "Confidence calibration error")
    ece = report["summary"]["ece"]
    assert _equal_at_shown_precision(_shown(line, r"\*\*([0-9.]+)\*\*"), ece)
    assert ("not met" in line) == (ece > 0.05)

    line, report = _row(readme, "Abstention on unanswerable")
    assert _equal_at_shown_precision(
        _shown(line, r"\*\*([0-9.]+)\*\*"), report["summary"]["abstention_balanced_acc"]
    )

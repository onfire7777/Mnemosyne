"""Run the same assertions as CI when invoked as a standalone challenger."""

from pathlib import Path

import pytest


def run_probes():
    results = {"passed": 0, "failed": 0}

    class Score:
        def pytest_runtest_logreport(self, report):
            if report.failed:
                results["failed"] += 1
            elif report.when == "call" and report.passed:
                results["passed"] += 1

    root = Path(__file__).parent
    tests = (root / f"test_{part}.py" for part in (
        "challenger_m3_it4_probes", "event_ledger", "premise_verifier", "answer_quality_regressions",
    ))
    status = pytest.main(["-q", "-o", "addopts=", *map(str, tests)], plugins=[Score()])
    if status and not results["failed"]:
        results["failed"] = 1  # Collection or process failure.
    return results


if __name__ == "__main__":
    raise SystemExit(bool(run_probes()["failed"]))

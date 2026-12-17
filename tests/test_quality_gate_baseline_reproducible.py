"""Compare repeated current runs separately from the historical quality floor."""

from __future__ import annotations

import json

from eval.tests.test_quality_gate import (
    BASELINE_PATH,
    _assert_fresh_coverage,
    _assert_nonregression,
    _strip_nondeterministic_fields,
)


def test_quality_gate_current_run_reproduces_bit_for_bit(quality_reports) -> None:
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    _assert_fresh_coverage(baseline, "all")
    # Keep both development and held-out coverage in the existing default test.
    # Quality may improve relative to the historical baseline, but two runs of
    # the same current implementation must still agree on every stable field.
    first = quality_reports("all")
    second = quality_reports("all", "repeat")
    for report in (first, second):
        _assert_fresh_coverage(report, "all")
        _assert_nonregression(report, baseline, "all")
    assert _strip_nondeterministic_fields(first) == _strip_nondeterministic_fields(second), (
        "Repeated current quality-gate runs differ in stable output"
    )

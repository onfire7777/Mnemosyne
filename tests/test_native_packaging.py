"""Native kernel crate packaging contract (spec §4.1; Phase-1 plan Task 1).

The native module is an OPTIONAL accelerator: absent => pure Python runs
(byte-identical results). These tests only run when it is installed.
"""
from __future__ import annotations

import pytest

native = pytest.importorskip("mnemosyne_native")


def test_native_module_exposes_contract_surface():
    assert isinstance(native.__version__, str) and native.__version__
    assert native.parity_marker() == "strict-ieee-scalar-v1"


def test_date_prefilter_preserves_calendar_cues(monkeypatch):
    from mnemosyne import _temporal_anchors as dates

    samples = [
        "tomorrow_todo", "Tomorrow.", "earlier today", "this evening", "three days ago", "last Friday",
        "Q3", "second quarter", "2028-02-29", "12/23", "23.12.2026", "9/2", "yesterday", "昨日",
        *(f"3 {month.upper()} 2028" for month in dates._MONTH_MAP),
        *dates._FOREIGN_DAY_OFFSETS,
    ]
    accelerated = [dates._temporal_cues(s) for s in samples]
    monkeypatch.setattr(dates, "_DATE_HINTS", None)
    assert accelerated == [dates._temporal_cues(s) for s in samples]
    assert not accelerated[0] and all(accelerated[1:])


def test_native_reminder_scan_matches_full_parser(monkeypatch):
    from datetime import UTC, datetime
    from mnemosyne import commitment_memory as plans

    samples = ["at 5pm", "Meet on 20/12/2028", "tomorrow", "in thirty minutes", "yesterday", "today",
               "on 2028-02-29", "on 29.02.2028", "on 2028年2月29日", "Meet on 03/04/2028", "no date here",
               *plans._WEEKDAYS, *(f"on 3 {month.upper()} 2028" for month in plans._MONTH_MAP)]

    def resolve():
        return [plans.resolve_commitment_time(text, datetime(2026, 2, 1, tzinfo=UTC), "UTC") for text in samples]

    accelerated = resolve()
    monkeypatch.setattr(plans, "_EVENT_HINTS", None)
    assert accelerated == resolve()
    assert [text for text, event in zip(samples, accelerated, strict=True) if event["status"] == "unknown"] == ["no date here"]

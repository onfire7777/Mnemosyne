"""Typed write-time temporal intervals ("last month", "Q2 2025"): resolver, storage, window use."""

from __future__ import annotations

import json
import os
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from mnemosyne import Evidence, LocalMemoryEngine
from mnemosyne._temporal_anchors import (
    TEMPORAL_ANCHOR_VERSION,
    extract_write_time_temporal_anchors,
    extract_write_time_temporal_intervals,
    normalize_temporal_intervals,
)
from mnemosyne.models import Hit
from mnemosyne.pipeline import _hit_window_bounds
from mnemosyne.retrieval import TimeWindow
from mnemosyne.sqlite_engine import SqliteEngine

THURSDAY = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)


def _iv(start: str, end: str, precision: str) -> dict[str, str]:
    return {"start": start, "end": end, "precision": precision}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("I adopted a cat last week.", [_iv("2026-11-23", "2026-11-29", "week")]),
        ("We hiked last weekend.", [_iv("2026-11-28", "2026-11-29", "weekend")]),
        ("We're going camping this weekend.", [_iv("2026-12-05", "2026-12-06", "weekend")]),
        ("I went hiking this weekend.", [_iv("2026-11-28", "2026-11-29", "weekend")]),
        ("I started my new job last month.", [_iv("2026-11-01", "2026-11-30", "month")]),
        ("I'm moving next month.", [_iv("2027-01-01", "2027-01-31", "month")]),
        ("We moved last year.", [_iv("2025-01-01", "2025-12-31", "year")]),
        ("I saw her a few days ago.", [_iv("2026-11-27", "2026-12-01", "approx")]),
        ("I fixed the sink earlier this week.", [_iv("2026-11-30", "2026-12-03", "week")]),
        ("Revenue grew in Q2 2025.", [_iv("2025-04-01", "2025-06-30", "quarter")]),
        ("The report is due by the end of the month.", [_iv("2026-12-25", "2026-12-31", "approx")]),
        ("I visited Paris in March.", [_iv("2026-03-01", "2026-03-31", "month")]),
        ("I'll visit Paris in March.", [_iv("2027-03-01", "2027-03-31", "month")]),
        ("I visited Paris in March 2025.", [_iv("2025-03-01", "2025-03-31", "month")]),
        # Negatives: habitual, modal/verb homographs, negated, durations, named parts.
        ("Every March we ski.", []),
        ("I may go.", []),
        ("We march on Monday.", []),
        ("I did not go out last week.", []),
        ("I spent the last week in bed.", []),
        ("The last week of the trip was great.", []),
        ("My last week at the old job was fun.", []),
        ("Revenue grew in Q1 FY2025.", []),
    ],
)
def test_interval_resolver_table(text: str, expected: list[dict[str, str]]) -> None:
    assert extract_write_time_temporal_intervals(text, created_at=THURSDAY, tz="UTC") == expected
    # Interval endpoints are never day anchors.
    anchors = extract_write_time_temporal_anchors(text, created_at=THURSDAY, tz="UTC")
    assert not {iv[k] for iv in expected for k in ("start", "end")} & set(anchors)


def test_month_interval_is_user_only_and_day_anchor_kept() -> None:
    assert extract_write_time_temporal_intervals("I visited Paris in March.", created_at=THURSDAY, actor="assistant") == []
    assert extract_write_time_temporal_anchors("We march on Monday.", created_at=THURSDAY, tz="UTC") == ["2026-11-30"]


def test_periods_past_the_calendar_edges_resolve_to_nothing() -> None:
    for text in ("I moved next year.", "We met next week.", "Back next month."):
        assert extract_write_time_temporal_intervals(text, created_at=datetime(9999, 12, 30, tzinfo=UTC)) == []
    for text in ("I moved last month.", "We met a few weeks ago."):
        assert extract_write_time_temporal_intervals(text, created_at=datetime(1, 1, 2, tzinfo=UTC)) == []


@pytest.mark.parametrize(("when", "phrase"), [
    (date.min, "last month"), (date.max, "next year"), (date.min, "a few weeks ago"),
    (date.max, "this week"), (date.min, "last weekend"), (date.max, "we plan to meet in January"),
])
def test_out_of_range_period_keeps_independent_interval(when: date, phrase: str) -> None:
    assert extract_write_time_temporal_intervals(f"{phrase}. Also Q12025.", created_at=when) == [
        _iv("2025-01-01", "2025-03-31", "quarter")
    ]


def test_window_bounds_skip_an_interval_ending_at_date_max() -> None:
    hit = Hit(id="h", kind="evidence", tenant_id="t", branch="main", text="This year was great.", score=1.0,
              channel="candidate", metadata={"temporal_intervals": [_iv("9999-01-01", "9999-12-31", "year")]})
    year = TimeWindow(axis="event", label="year", start=datetime(2026, 1, 1, tzinfo=UTC),
                      end=datetime(2027, 1, 1, tzinfo=UTC), rest="what")
    assert _hit_window_bounds(hit, year, {}, bare_happen=False) is None


def test_normalize_rejects_malformed_intervals() -> None:
    good = _iv("2026-11-01", "2026-11-30", "month")
    raw = [good, good, _iv("2026-11-30", "2026-11-01", "month"), _iv("nope", "2026-11-30", "month"),
           _iv("2026-11-01", "2026-11-30", "decade"), "2026-11-01", {"start": "2026-11-01", "precision": "week"}]
    assert normalize_temporal_intervals([dict(good, precision=[]), *raw, dict(good, precision={})]) == [good]


def _hit(intervals: list[dict[str, str]]) -> Hit:
    return Hit(id="h", kind="evidence", tenant_id="t", branch="main", text="I adopted a cat last week.",
               score=1.0, channel="candidate", metadata={"temporal_intervals": intervals})


def test_window_bounds_use_an_interval_no_coarser_than_the_window() -> None:
    created = datetime(2026, 10, 15, 15, 0, tzinfo=UTC)
    week = TimeWindow(axis="event", label="week", start=datetime(2026, 10, 5, tzinfo=UTC),
                      end=datetime(2026, 10, 12, tzinfo=UTC), rest="what did I adopt")
    hit = _hit([_iv("2026-10-05", "2026-10-11", "week")])
    assert _hit_window_bounds(hit, week, {"h": created}, bare_happen=False) == (
        datetime(2026, 10, 5, tzinfo=UTC), datetime(2026, 10, 12, tzinfo=UTC))
    # A month does not place the hit on one day: the recorded time stays the fallback.
    day = TimeWindow(axis="event", label="day", start=datetime(2026, 10, 7, tzinfo=UTC),
                     end=datetime(2026, 10, 8, tzinfo=UTC), rest="what did I adopt")
    month_hit = _hit([_iv("2026-10-01", "2026-10-31", "month")])
    assert _hit_window_bounds(month_hit, day, {"h": created}, bare_happen=False) == (created, created)


def _backends() -> list[str]:
    return ["local", "sqlite", *(["postgres"] if os.environ.get("MNEMOSYNE_POSTGRES_DSN") else [])]


def _engine(backend: str, tmp_path: Path) -> Any:
    if backend == "local":
        return LocalMemoryEngine()
    if backend == "sqlite":
        return SqliteEngine(tmp_path / f"sq_{uuid4().hex[:8]}")
    from mnemosyne.postgres_engine import PostgresEngine

    return PostgresEngine(os.environ["MNEMOSYNE_POSTGRES_DSN"])


def _ev(tenant: str, content: str, identity: str, **kw: Any) -> Evidence:
    return Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat", source_identity=identity,
                    content=content, created_at=datetime(2026, 10, 15, 15, 0, tzinfo=UTC),
                    metadata={"source_timezone": "UTC"}, access_policy={"tenant": tenant}, **kw)


@pytest.mark.parametrize("backend", _backends())
def test_month_window_finds_last_month_and_day_window_does_not(backend: str, tmp_path: Path) -> None:
    eng = _engine(backend, tmp_path)
    tenant = f"t_iv_{uuid4().hex[:8]}"
    try:
        target = eng.append_evidence(_ev(tenant, "I started my new job at Acme last month.", "a"))
        eng.append_evidence(_ev(tenant, "I bought groceries and cooked pasta for dinner.", "b"))
        eng.append_evidence(_ev(tenant, "My sister called about her garden and the tomatoes.", "c"))
        filt = {"role": "reader", "query_timezone": "UTC", "evaluated_at": "2026-10-20T12:00:00Z"}
        res = eng.retrieve("What did I start in September 2026?", tenant_id=tenant, record_access=False, filt=filt)
        assert not res.abstained and res.hits[0].id == target
        assert res.hits[0].metadata["temporal_intervals"] == [_iv("2026-09-01", "2026-09-30", "month")]
        trap = eng.retrieve("What did I start on September 1, 2026?", tenant_id=tenant, record_access=False, filt=filt)
        assert trap.abstained
    finally:
        eng.close()


@pytest.mark.parametrize("backend", _backends())
def test_intervals_follow_erasure_redaction_export_and_branches(backend: str, tmp_path: Path) -> None:
    eng = _engine(backend, tmp_path)
    tenant = f"t_ivinv_{uuid4().hex[:8]}"
    filt = {"tenant_id": tenant, "branch": "main"}
    try:
        cid = eng.append_evidence(_ev(tenant, "I moved to Lisbon last month.", "a"))
        hidden = eng.append_evidence(Evidence(
            tenant_id=tenant, user_id="u", actor="user", source_type="chat", source_identity="b",
            content="Note saved; secret: it happened last year", created_at=datetime(2026, 10, 15, 15, 0, tzinfo=UTC),
            access_policy={"tenant": tenant, "redact_fields": ["secret"], "min_role_for_raw": "operator"},
        ))
        hit = next(h for h in eng.passage_candidates(filt) if h.id == cid)
        assert hit.metadata["temporal_intervals"] == [_iv("2026-09-01", "2026-09-30", "month")]
        assert "temporal_intervals" not in eng.get_evidence(tenant, cid).metadata
        exported = next(r for r in eng.export_tenant(tenant)["evidence"] if r["cid"] == cid)
        assert "temporal_intervals" not in json.dumps(exported)

        raw = next(h for h in eng.passage_candidates({**filt, "role": "operator"}) if h.id == hidden)
        assert raw.metadata["temporal_intervals"] == [_iv("2025-01-01", "2025-12-31", "year")]
        red = next(h for h in eng.passage_candidates({**filt, "role": "reader"}) if h.id == hidden)
        assert "temporal_intervals" not in red.metadata

        eng.branch("feature", frm="main", tenant_id=tenant)
        branched = next(h for h in eng.passage_candidates({**filt, "branch": "feature"}) if h.id == cid)
        assert branched.metadata["temporal_intervals"] == hit.metadata["temporal_intervals"]

        assert eng.forget(tenant, cid)["erased"]
        assert all(
            "temporal_intervals" not in h.metadata for h in eng.passage_candidates(filt) if h.id == cid
        )
        if backend == "sqlite":
            stored = eng._connect(tenant).execute(
                "SELECT temporal_intervals FROM evidence WHERE cid = ? AND branch = 'main'", (cid,)
            ).fetchone()[0]
            assert stored == "[]"
        if backend == "local":
            assert eng._evidence_key(tenant, "main", cid) not in eng._temporal_intervals_cache()
    finally:
        eng.close()


def test_interval_only_backfill_invalidates_readers_once(tmp_path: Path) -> None:
    tenant = "intervals_only"
    eng = SqliteEngine(tmp_path)
    try:
        cid = eng.append_evidence(_ev(tenant, "We moved last year.", "a"))
        conn = eng._connect(tenant)
        with conn:
            conn.execute("UPDATE evidence SET anchor_version = 0, temporal_intervals = '[]' WHERE cid = ?", (cid,))
        before = eng.mental_model_source_revision(tenant)
        eng.backfill_temporal_anchors(tenant)
        assert eng.mental_model_source_revision(tenant) == before + 1
        hit = next(h for h in eng.passage_candidates({"tenant_id": tenant, "branch": "main"}) if h.id == cid)
        assert hit.metadata["temporal_intervals"] == [_iv("2025-01-01", "2025-12-31", "year")]
        with conn:
            conn.execute("UPDATE evidence SET anchor_version = 0 WHERE cid = ?", (cid,))
        before = eng.mental_model_source_revision(tenant)
        eng.backfill_temporal_anchors(tenant)
        assert eng.mental_model_source_revision(tenant) == before
    finally:
        eng.close()


def test_sqlite_persists_intervals_and_backfills_legacy_rows(tmp_path: Path) -> None:
    root = tmp_path / "sq"
    tenant = "t_legacy"
    eng = SqliteEngine(root)
    cid = eng.append_evidence(_ev(tenant, "We moved last year.", "a"))
    conn = eng._connect(tenant)
    row = conn.execute("SELECT temporal_intervals FROM evidence WHERE cid = ?", (cid,)).fetchone()
    assert json.loads(row[0]) == [_iv("2025-01-01", "2025-12-31", "year")]
    with conn:  # a store the previous release wrote: no column, its own fast-open stamp
        conn.execute("ALTER TABLE evidence DROP COLUMN temporal_intervals")
        conn.execute("UPDATE evidence SET anchor_version = ?", (TEMPORAL_ANCHOR_VERSION - 1,))
        schema_ver = conn.execute("PRAGMA schema_version").fetchone()[0]
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_fast_stamp', ?)", (f"20261207:{schema_ver}",))
    eng.close()

    reopened = SqliteEngine(root)
    try:
        row = reopened._connect(tenant).execute(
            "SELECT temporal_intervals, anchor_version FROM evidence WHERE cid = ?", (cid,)
        ).fetchone()
        assert json.loads(row[0]) == [_iv("2025-01-01", "2025-12-31", "year")]
        assert row[1] == TEMPORAL_ANCHOR_VERSION
        hit = next(h for h in reopened.passage_candidates({"tenant_id": tenant, "branch": "main"}) if h.id == cid)
        assert hit.metadata["temporal_intervals"] == [_iv("2025-01-01", "2025-12-31", "year")]
    finally:
        reopened.close()

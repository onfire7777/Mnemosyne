"""Focused regressions for the temporal-write batch (write-time anchors)."""

from __future__ import annotations

import time
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from mnemosyne import Evidence, LocalMemoryEngine
from mnemosyne._temporal_anchors import TEMPORAL_ANCHOR_VERSION, extract_write_time_dates
from mnemosyne._temporal_anchors import extract_write_time_temporal_anchors as anchors
from mnemosyne.sqlite_engine import SqliteEngine

LA = ZoneInfo("America/Los_Angeles")


@pytest.mark.parametrize("text,expected", [
    ("We'll sign in a couple of weeks.", ["2026-03-23"]),
    ("We set out on the ３rd of March, 2026.", ["2026-03-03"]),
    ("On 02.01.2026 there was a storm.", ["2026-01-02"]),
    ("We left earlier today.", ["2026-03-09"]),
    ("I may run 2-3 miles a day.", []),
])
def test_write_time_day_cues_preserve_the_period_in_the_same_turn(text, expected):
    days, periods = extract_write_time_dates(f"{text} It happened this past week.", created_at=date(2026, 3, 9))
    assert days == expected
    assert periods == [{"start": "2026-03-02", "end": "2026-03-08", "precision": "week"}]


def _evidence(content: str, created_at: datetime, identity: str, **metadata: str) -> Evidence:
    return Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="chat", source_identity=identity,
        content=content, created_at=created_at, metadata=dict(metadata), access_policy={"tenant": "t"},
    )


def test_anchors_use_the_writers_calendar_day(monkeypatch):
    evening = datetime(2026, 12, 3, 20, 30, tzinfo=LA)
    assert anchors("I went yesterday", created_at=evening, tz="America/Los_Angeles") == ["2026-12-02"]
    assert anchors("The demo is tomorrow", created_at=evening, tz="America/Los_Angeles") == ["2026-12-04"]
    tokyo = datetime(2026, 12, 3, 8, 0, tzinfo=ZoneInfo("Asia/Tokyo"))
    assert anchors("I ran 10k yesterday", created_at=tokyo, tz="Asia/Tokyo") == ["2026-12-02"]
    assert anchors("I went yesterday", created_at=evening, tz="UTC") == ["2026-12-03"]
    assert anchors("I went yesterday", created_at=datetime(2026, 12, 3, 23, 0)) == ["2026-12-02"]
    assert anchors("I went yesterday", created_at=date(2026, 12, 3)) == ["2026-12-02"]
    # Unknown or absent zone: the machine zone, never an exception.
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        assert anchors("I went yesterday", created_at=evening.astimezone(UTC), tz="Not/AZone") == ["2026-12-02"]
        assert anchors("I went yesterday", created_at=evening.astimezone(UTC).isoformat()) == ["2026-12-02"]
    finally:
        monkeypatch.undo()
        time.tzset()


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_source_timezone_reaches_stored_anchors_and_date_recall(backend, tmp_path):
    engine = LocalMemoryEngine() if backend == "local" else SqliteEngine(tmp_path / "sq")
    for hour in (20, 12):
        engine.append_evidence(_evidence(
            f"I went to the dentist yesterday and got filling number {hour}.",
            datetime(2026, 12, 3, hour, 30, tzinfo=LA), f"s{hour}", source_timezone="America/Los_Angeles",
        ))
    res = engine.retrieve(
        "Where did I go on 2026-12-02?", tenant_id="t", record_access=False,
        filt={"role": "reader", "query_timezone": "America/Los_Angeles", "evaluated_at": "2026-12-06T20:00:00Z"},
    )
    assert len(res.hits) == 2
    assert all(h.metadata["temporal_anchors"] == ["2026-12-02"] for h in res.hits)


def test_sqlite_recomputes_stale_anchor_text_once(tmp_path):
    engine = SqliteEngine(tmp_path / "sq")
    cid = engine.append_evidence(_evidence(
        "I went to the dentist yesterday.", datetime(2026, 12, 3, 20, 30, tzinfo=LA), "s",
        source_timezone="America/Los_Angeles",
    ))
    gone = engine.append_evidence(_evidence("I flew home yesterday.", datetime(2026, 12, 3, 12, tzinfo=UTC), "g"))
    engine.forget("t", gone)

    def stored(eng: SqliteEngine, c: str) -> str:
        return eng._connect("t").execute("SELECT temporal_anchors FROM evidence WHERE cid = ?", (c,)).fetchone()[0]

    def reopen(eng: SqliteEngine, anchor_text: str, *, stale: bool) -> SqliteEngine:
        with eng._connect("t") as conn:
            conn.execute("UPDATE evidence SET temporal_anchors = ? WHERE cid = ?", (anchor_text, cid))
            conn.execute("DELETE FROM meta WHERE key = 'schema_fast_stamp'")
            if stale:
                conn.execute("UPDATE evidence SET anchor_version = 0")
        eng.close()
        return SqliteEngine(tmp_path / "sq")

    assert stored(engine, cid).startswith("2026-12-02")
    # What the old resolver wrote, in rows that predate the current anchor version.
    engine = reopen(engine, "2026-12-03 2026 12 03 December 2026", stale=True)
    assert stored(engine, cid).startswith("2026-12-02") and stored(engine, gone) == ""
    versions = engine._connect("t").execute("SELECT DISTINCT anchor_version FROM evidence").fetchall()
    assert [v[0] for v in versions] == [TEMPORAL_ANCHOR_VERSION]
    assert any(h.id == cid for h in engine.lexical_search("2026-12-02", 5, {"tenant_id": "t", "branch": "main"}))
    # Rows at the current version: a later open leaves them alone.
    engine = reopen(engine, "kept", stale=False)
    assert stored(engine, cid) == "kept"
    # A previous writer can append another stale row after startup. A newer
    # writer may already have derived facts that this version must not replace.
    with engine._connect("t") as conn:
        conn.execute("UPDATE evidence SET anchor_version=?, temporal_anchors='newer' WHERE cid=?",
                     (TEMPORAL_ANCHOR_VERSION + 1, cid))
        conn.execute("UPDATE evidence SET anchor_version=0, temporal_anchors='removed' WHERE cid=?", (gone,))
    engine.backfill_temporal_anchors("t")
    assert stored(engine, cid) == "newer" and stored(engine, gone) == ""
    engine.close()


@pytest.mark.parametrize(
    ("text", "created", "expected"),
    [
        ("The dentist appointment is on Friday at 3pm.", "2026-12-01", ["2026-12-04"]),
        ("My flight leaves on Saturday.", "2026-12-01", ["2026-12-05"]),
        ("My flight is scheduled on Saturday.", "2026-12-01", ["2026-12-05"]),
        ("Let's meet this Friday.", "2026-12-01", ["2026-12-04"]),
        ("I went to the gym on Monday.", "2026-12-01", ["2026-11-30"]),
        ("My sister, who is a nurse, visited on Friday.", "2026-12-01", ["2026-11-27"]),
        ("I finished the migration in 3 days.", "2026-12-01", []),
        ("We shipped it in a month.", "2026-12-01", []),
        ("I'll be back in 3 days.", "2026-12-01", ["2026-12-04"]),
        ("Trip in two weeks.", "2026-12-01", ["2026-12-15"]),
        ("I need it in 3 days.", "2026-12-01", ["2026-12-04"]),
        ("The trip is on January 5.", "2026-12-03", ["2027-01-05"]),
        ("I met her on January 5.", "2026-12-03", ["2026-01-05"]),
        ("I moved on October 5.", "2026-01-10", ["2025-10-05"]),
    ],
)
def test_clause_tense_steers_weekday_duration_and_year(text, created, expected):
    assert anchors(text, created_at=f"{created}T12:00:00Z", tz="UTC") == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("I couldn't sleep last night.", ["2026-12-02"]),
        ("We're having dinner tonight.", ["2026-12-03"]),
        ("I ran 5k this morning.", ["2026-12-03"]),
        ("My appointment is on June 12.", ["2027-06-12"]),
        ("I'll renew it on August 30.", ["2027-08-30"]),
        ("I saw the dentist on June 12.", ["2026-06-12"]),
        ("On the last night of our trip we saw the aurora.", []),
        ("I work out in the morning.", []),
        ("Kids today don't read.", []),
        ("I did not go out last night.", []),
    ],
)
def test_day_deictic_phrases_and_future_month_days(text, expected):
    assert anchors(text, created_at="2026-12-03T15:00:00Z", tz="UTC") == expected


def test_day_first_dates_fact_parser_and_next_weekday_window():
    from mnemosyne.episodic_facts import parse_relative_or_prose_date
    from mnemosyne.retrieval import query_time_window

    created = "2026-11-20T12:00:00Z"
    assert anchors("We had the retro on 3 October.", created_at=created, tz="UTC") == ["2026-10-03"]
    assert anchors("We had the retro on the 3rd of October.", created_at=created, tz="UTC") == ["2026-10-03"]
    assert anchors("I did not fly on 3 October.", created_at=created, tz="UTC") == []
    assert anchors("Those 5 may change.", created_at=created, tz="UTC") == []
    assert anchors("I'm flying out on January 5.", created_at="2026-12-20T12:00:00Z", tz="UTC") == ["2027-01-05"]
    for vague in ("last week", "next weekend", "end of March", "a few days ago", "the 14th"):
        assert anchors(vague, created_at=created, tz="UTC") == []

    ref = datetime(2026, 11, 20, 12, tzinfo=UTC)
    start, _, precision = parse_relative_or_prose_date("the day before yesterday", ref)
    assert (start.date(), precision) == (date(2026, 11, 18), "day")
    for phrase in ("tomorrow", "last Tuesday", "next Friday", "in 2 weeks"):
        start, _, precision = parse_relative_or_prose_date(phrase, ref)
        assert [start.date().isoformat()] == anchors(phrase, created_at=ref, tz="UTC") and precision == "day"
    assert parse_relative_or_prose_date("last month", ref)[2] == "month"

    wed = datetime(2026, 11, 18, 12, tzinfo=UTC)
    assert query_time_window("What did we plan for next Friday?", wed, query_timezone="UTC").start.date() == date(2026, 11, 20)
    assert query_time_window("What did we plan for next Friday?", ref, query_timezone="UTC").start.date() == date(2026, 11, 27)
    assert query_time_window("What did I do last Friday?", wed, query_timezone="UTC").start.date() == date(2026, 11, 13)


def test_due_to_is_not_a_future_cue_and_overlapping_day_first_keeps_old_reading():
    created = "2026-12-03T15:00:00Z"
    assert anchors("Due to rain, the game moved to June 12.", created_at=created, tz="UTC") == ["2026-06-12"]
    assert anchors("The game was cancelled due to rain on Friday.", created_at=created, tz="UTC") == ["2026-11-27"]
    assert anchors("On 5 October 12 people came.", created_at=created, tz="UTC") == ["2026-10-12"]


@pytest.mark.parametrize(("when", "phrase"), [
    (date.min, "Yesterday"), (date.max, "Tomorrow"), (date.min, "one year ago"),
    (date.max, "in two months"), (date.max, "Next Monday"), (date.min, "last Friday"),
    (date(2026, 4, 1), "İERİ"), (date(2026, 4, 1), "last Frİday"),
])
def test_invalid_relative_date_cannot_drop_an_independent_valid_date(when, phrase):
    assert anchors(f"{phrase}. The release was on 2025-09-27.", created_at=when) == ["2025-09-27"]

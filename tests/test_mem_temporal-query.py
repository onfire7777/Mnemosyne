from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from mnemosyne.answering import AnswerReadContext
from mnemosyne._temporal_anchors import extract_write_time_temporal_anchors
from mnemosyne.commitment_memory import resolve_commitment_time
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mental_models import _question_clock
from mnemosyne.models import Evidence
from mnemosyne.retrieval import query_support, query_time_window, window_support_query
from tests.records import seed_evidence

NOW = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)  # Thursday
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _d(day: int, month: int = 12) -> datetime:
    return datetime(2026, month, day, tzinfo=UTC)


@pytest.mark.parametrize(
    ("query", "start", "end"),
    [
        ("What did I say since Monday?", _d(30, 11), NOW),
        ("What happened since yesterday?", _d(2), NOW),
        ("What did I do after last Monday?", _d(1), NOW),
        ("What did I say since last week?", _d(23, 11), NOW),
        ("What did I say since 2026-11-30?", _d(30, 11), NOW),
        ("What happened before 2026-11-30?", EPOCH, _d(30, 11)),
        ("What happened after 2026-11-30?", _d(1), NOW),
        ("What did I say before yesterday?", EPOCH, _d(2)),
        ("What did I note until last week?", EPOCH, _d(30, 11)),
        ("What did I do since twenty-one days ago?", _d(12, 11), NOW),
        ("Where have I been since twenty-one days ago?", _d(12, 11), NOW),
        ("What did I sign before thirteen days ago?", EPOCH, _d(20, 11)),
        ("When did I check in with Ana—two days ago?", _d(1), _d(2)),
        ("Where did I see Ana-a month ago?", _d(19, 10), _d(18, 11)),
        ("What did I do the day before yesterday?", _d(1), _d(2)),
        ("Since I moved yesterday, what did I unpack?", _d(2), _d(3)),
        ("What do you remember from last week?", _d(23, 11), _d(30, 11)),
        ("What did I say in the last week?", _d(26, 11), NOW),
        ("What did I say within the last week?", _d(26, 11), NOW),
        ("What did I say within the last month?", _d(3, 11), NOW),
        ("What did I say in the last 24 hours?", NOW - timedelta(hours=24), NOW),
        ("What did I say since March 5th?", _d(5, 3), NOW),
        ("What did I say since last weekend?", _d(28, 11), NOW),
        ("What did I say until last weekend?", EPOCH, _d(30, 11)),
        ("What did I say before last December?", EPOCH, datetime(2025, 12, 1, tzinfo=UTC)),
    ],
)
def test_boundary_and_rolling_windows(query: str, start: datetime, end: datetime) -> None:
    window = query_time_window(query, NOW, query_timezone="UTC")
    assert window is not None
    assert (window.start, window.end) == (start, end)
    assert window.rest.split()[-1:] not in (["since"], ["after"], ["before"], ["until"])


@pytest.mark.parametrize(
    "query",
    [
        "What did I say I'd send by Friday?",
        "What did I say I'd send before Friday?",
        "What did I say I'd send before March 5th?",
        "What did I eat in the last 3 days of the trip?",
    ],
)
def test_deadlines_and_trip_spans_get_no_window(query: str) -> None:
    assert query_time_window(query, NOW, query_timezone="UTC") is None


def test_since_window_recalls_the_answer_without_abstaining() -> None:
    engine = LocalMemoryEngine()
    try:
        texts = {
            _d(2): "Marketing budget: we agreed to cap paid social at 4k per month.",
            _d(20, 11): "The train timetable changes on Sunday.",
            _d(18, 11): "I bought a new pair of running shoes.",
        }
        for created, text in texts.items():
            engine.append_evidence(
                Evidence(tenant_id="t", branch="main", user_id="u", actor="user",
                         source_type="conversation", content=text, created_at=created)
            )
        res = engine.retrieve(
            "What did I say about the marketing budget since Monday?",
            tenant_id="t",
            record_access=False,
            filt={"query_timezone": "UTC", "evaluated_at": NOW.isoformat()},
        )
        assert not res.abstained
        assert "budget" in res.hits[0].text
    finally:
        engine.close()


def test_since_question_is_a_moving_window_for_mental_models() -> None:
    question = "What did I say since Monday?"
    with pytest.raises(ValueError, match="explicit as_of"):
        _question_clock(question, AnswerReadContext(tenant_id="t"))
    assert _question_clock(question, AnswerReadContext(tenant_id="t", as_of=NOW))


@pytest.mark.parametrize(
    ("query", "now", "start", "end"),
    [
        ("What did I say a month ago?", NOW, _d(19, 10), _d(18, 11)),
        ("What did I say a couple of weeks ago?", NOW, _d(9, 11), _d(23, 11)),
        ("What did I say 3 hours ago?", NOW, NOW - timedelta(hours=4), NOW - timedelta(hours=2)),
        ("What did I do last weekend?", NOW, _d(28, 11), _d(30, 11)),
        ("What did I do last weekend?", NOW + timedelta(days=3), _d(28, 11), _d(30, 11)),
        ("What did I do over the weekend?", NOW + timedelta(days=3), _d(5), NOW + timedelta(days=3)),
        ("What did I do last weekend?", NOW + timedelta(days=4), _d(5), _d(7)),
        ("What did I say on March 5th?", NOW, _d(5, 3), _d(6, 3)),
        ("What did I say on 5 March?", NOW, _d(5, 3), _d(6, 3)),
        ("What did I say on Dec 15?", NOW, datetime(2025, 12, 15, tzinfo=UTC), datetime(2025, 12, 16, tzinfo=UTC)),
        ("What did I say March 5th 2025?", NOW, datetime(2025, 3, 5, tzinfo=UTC), datetime(2025, 3, 6, tzinfo=UTC)),
        ("What did I say in sept 2025?", NOW, datetime(2025, 9, 1, tzinfo=UTC), datetime(2025, 10, 1, tzinfo=UTC)),
        ("What did I say in early November?", NOW, _d(1, 11), _d(1)),
        ("What did I say last December?", NOW, datetime(2025, 12, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)),
    ],
)
def test_month_year_weekend_and_month_day_windows(
    query: str, now: datetime, start: datetime, end: datetime
) -> None:
    window = query_time_window(query, now, query_timezone="UTC")
    assert window is not None
    assert (window.start, window.end) == (start, end)


@pytest.mark.parametrize(
    "query",
    [
        "How many months ago did I buy the lamp?",
        "What did I say about my weekend plans?",
        "Did the group march 5 miles?",
        "What did I say the 2nd may be cheaper?",
        "What did I say about the trip this weekend?",
        "Did I renew my passport in March 14th, 2026?",
        "What did I say 999999 years ago?",
    ],
)
def test_topical_or_unrepresentable_dates_get_no_window(query: str) -> None:
    assert query_time_window(query, NOW, query_timezone="UTC") is None


@pytest.mark.parametrize("wording,count", [
    ("thirteen", 13), ("twenty-one", 21), ("ninety nine", 99), ("one hundred and two", 102),
])
def test_relative_day_count_agrees_in_notes_plans_and_recall(wording, count):
    delta = timedelta(days=count)
    past, future = _d(3) - delta, _d(3) + delta
    plan = f"I will meet Ana in {wording} days."
    assert extract_write_time_temporal_anchors(plan, created_at=NOW) == [future.date().isoformat()]
    assert resolve_commitment_time(plan, NOW, "UTC")["date"] == future.date().isoformat()
    when = f"{wording} days ago"
    note = f"I met Ana {when}."
    assert extract_write_time_temporal_anchors(note, created_at=NOW) == [past.date().isoformat()]
    window = query_time_window(f"Where did I meet İpek {when}?", NOW, query_timezone="UTC")
    assert window and (window.start, window.end) == (past, past + timedelta(days=1))
    assert (window.label, window.cased_rest) == (when, "Where did I meet İpek?")


@pytest.mark.parametrize("amount", ["2.5", "5-9", "1– 3", "3/4", "4½", "-2", "two or three", "1,002,04"])
def test_incomplete_day_counts_do_not_invent_a_date(amount):
    when = f"{amount} days ago"
    assert not extract_write_time_temporal_anchors(f"I left {when}.", created_at=NOW)
    assert query_time_window(f"Who did I see {when}?", NOW, query_timezone="UTC") is None


def test_attached_time_phrase_keeps_the_name_in_the_search():
    window = query_time_window("Why did I call Ana-two days ago?", NOW, query_timezone="UTC")
    assert window and window.start == _d(1)
    assert (window.rest, window.cased_rest) == ("why did i call ana", "Why did I call Ana?")


def test_months_ago_outranks_recency() -> None:
    engine = LocalMemoryEngine()
    try:
        for created, text in {
            NOW - timedelta(days=91): "Marketing budget: we moved spend from print to podcasts.",
            NOW - timedelta(days=2): "Marketing budget: the podcast spend is under review.",
        }.items():
            engine.append_evidence(
                Evidence(tenant_id="t", branch="main", user_id="u", actor="user",
                         source_type="conversation", content=text, created_at=created)
            )
        res = engine.retrieve(
            "What did I say about the marketing budget three months ago?",
            tenant_id="t",
            record_access=False,
            filt={"query_timezone": "UTC", "evaluated_at": NOW.isoformat()},
        )
        assert "print" in res.hits[0].text
    finally:
        engine.close()


@pytest.mark.parametrize(
    "query",
    [
        "What did I say about the Monday standup?",
        "What did I say about monday.com pricing?",
        "What did I buy in the Black Friday sale?",
        "What did I say about Friday's deadline?",
        "What did I say about my Sunday routine?",
        "What did I schedule for Friday?",
        "What did I say was due Friday?",
        "What did I do every Monday?",
        "What essay did I write in 1200 words?",
        "What did I say in 2030?",
        "What did I say about today's standup?",
        "I finished the report. Can you draft the Monday update email?",
    ],
)
def test_topical_weekdays_years_and_today_get_no_window(query: str) -> None:
    assert query_time_window(query, NOW, query_timezone="UTC") is None


@pytest.mark.parametrize(
    ("query", "label"),
    [
        ("What did I say Monday about the budget?", "monday"),
        ("What did I do Tuesday morning?", "tuesday morning"),
        ("Did I tell Sarah Friday?", "friday"),
        ("What did I say Monday, pricing or hiring?", "monday"),
        ("What did I say Friday when we talked?", "friday"),
        ("What happened in 2030?", "2030"),
    ],
)
def test_adverbial_weekdays_and_event_years_keep_their_window(query: str, label: str) -> None:
    window = query_time_window(query, NOW, query_timezone="UTC")
    assert window is not None and window.label == label


@pytest.mark.parametrize(
    ("query", "label"),
    [
        ("What did I say yesterday about ticket 2024-123", "yesterday"),
        ("What did I say yesterday about order 4417-xk", "yesterday"),
        ("what did I say yesterday about the difference between React and Vue", "yesterday"),
        ("summarize last week", "last week"),
        ("anything from yesterday?", "yesterday"),
        ("yesterday's notes", "yesterday"),
        ("show me my notes from last month", "last month"),
        ("anything in the past 7 days about auth?", "in the past 7 days"),
    ],
)
def test_ids_between_and_cue_free_past_phrases_keep_their_window(query: str, label: str) -> None:
    window = query_time_window(query, NOW, query_timezone="UTC")
    assert window is not None and window.label == label


@pytest.mark.parametrize(
    "query",
    [
        "the build has been failing since yesterday, fix it",
        "What changed between a couple of weeks ago and yesterday?",
        "plan next week",
        "What happened on 2026-10-07-extra yesterday?",
        "the difference between React and Vue that we discussed yesterday",
    ],
)
def test_ranges_plans_bad_dates_and_between_operands_get_no_window(query: str) -> None:
    assert query_time_window(query, NOW, query_timezone="UTC") is None


def test_tonight_just_after_midnight_is_the_evening_ending() -> None:
    now = datetime(2026, 12, 3, 0, 30, tzinfo=UTC)
    window = query_time_window("What did I say tonight?", now, query_timezone="UTC")
    assert window is not None
    assert (window.start, window.end) == (datetime(2026, 12, 2, 17, tzinfo=UTC), now)


@pytest.mark.parametrize(
    ("query", "topical"),
    [
        ("summarize last week", False),
        ("what did we work on yesterday", False),
        ("catch me up on last week", False),
        ("what did I say about work yesterday", True),
        ("summarize the auth discussion last week", True),
        ("Did Nora walk to gather notes in February 2026 than Maya?", True),
    ],
)
def test_recap_framing_is_not_a_topic(query: str, topical: bool) -> None:
    window = query_time_window(query, NOW, query_timezone="UTC")
    assert window is not None
    assert bool(query_support(window_support_query(window), [])["query_terms"]) is topical


def _engine_with(memories: dict[datetime, str]) -> LocalMemoryEngine:
    engine = LocalMemoryEngine()
    for created, text in memories.items():
        seed_evidence(engine, "t", "u", text, branch="main", source_type="conversation", created_at=created)
    return engine


def test_ticket_id_does_not_disable_the_window() -> None:
    engine = _engine_with({
        NOW - timedelta(days=1): "Ticket 2024-123: the login fix is deployed to staging.",
        NOW - timedelta(days=23): "Ticket 2024-123: reported the login loop on Safari.",
    })
    try:
        res = engine.retrieve(
            "What did I say yesterday about ticket 2024-123",
            tenant_id="t",
            record_access=False,
            filt={"query_timezone": "UTC", "evaluated_at": NOW.isoformat()},
        )
        assert [hit.text for hit in res.hits] == [
            "Ticket 2024-123: the login fix is deployed to staging."
        ]
    finally:
        engine.close()


def test_summarize_last_week_returns_the_week_without_abstaining() -> None:
    engine = _engine_with({
        _d(25, 11): "Shipped the billing export and fixed the CSV header bug.",
        _d(10, 11): "Planned the offsite agenda with the design team.",
    })
    try:
        res = engine.retrieve(
            "summarize last week",
            tenant_id="t",
            record_access=False,
            filt={"query_timezone": "UTC", "evaluated_at": NOW.isoformat()},
        )
        assert not res.abstained
        assert [hit.text for hit in res.hits] == [
            "Shipped the billing export and fixed the CSV header bug."
        ]
    finally:
        engine.close()


@pytest.mark.parametrize("weekday_offset", range(7))
@pytest.mark.parametrize("weeks", [1, 2, 4])
def test_weeks_ago_is_centred_on_the_target_whatever_the_weekday(
    weekday_offset: int, weeks: int
) -> None:
    now = NOW + timedelta(days=weekday_offset)
    today = now.replace(hour=0)
    window = query_time_window(f"What did I say {weeks} weeks ago?", now, query_timezone="UTC")
    assert window is not None
    target = today - timedelta(days=7 * weeks)
    assert (window.start, window.end) == (target - timedelta(days=3), target + timedelta(days=4))


@pytest.mark.parametrize(
    ("query", "start", "end"),
    [
        ("What did we discuss a few days ago?", _d(28, 11), _d(2)),
        ("What did we discuss a couple of days ago?", _d(30, 11), _d(2)),
        ("What did we discuss a few weeks ago?", _d(26, 10), _d(23, 11)),
    ],
)
def test_vague_counts_are_ranges(query: str, start: datetime, end: datetime) -> None:
    window = query_time_window(query, NOW, query_timezone="UTC")
    assert window is not None
    assert (window.start, window.end) == (start, end)
    assert window.rest == "what did we discuss"


def test_a_week_ago_on_monday_prefers_seven_days_back_over_yesterday() -> None:
    monday = datetime(2026, 12, 7, 15, tzinfo=UTC)
    engine = _engine_with({
        monday - timedelta(days=1): "Budget note: the hiring budget is frozen until March.",
        monday - timedelta(days=8): "Budget note: we approved the hiring budget for two engineers.",
    })
    try:
        res = engine.retrieve(
            "What did I say about the hiring budget a week ago?",
            tenant_id="t",
            record_access=False,
            filt={"query_timezone": "UTC", "evaluated_at": monday.isoformat()},
        )
        assert "approved" in res.hits[0].text
    finally:
        engine.close()

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from mnemosyne.answering import AnswerReadContext
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mental_models import _question_clock
from mnemosyne.models import Evidence
from mnemosyne.retrieval import query_time_window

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
        ("What did I do the day before yesterday?", _d(1), _d(2)),
        ("Since I moved yesterday, what did I unpack?", _d(2), _d(3)),
        ("What do you remember from last week?", _d(23, 11), _d(30, 11)),
        ("What did I say in the last week?", _d(26, 11), NOW),
        ("What did I say within the last week?", _d(26, 11), NOW),
        ("What did I say within the last month?", _d(3, 11), NOW),
        ("What did I say in the last 24 hours?", NOW - timedelta(hours=24), NOW),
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

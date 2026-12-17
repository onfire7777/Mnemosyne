from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mnemosyne._temporal_anchors import extract_write_time_temporal_anchors
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Evidence
from mnemosyne.retrieval import query_time_window, window_support_query
from mnemosyne.sqlite_engine import SqliteEngine

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)  # Wednesday
NOW_STR = "2026-11-25T12:00:00+00:00"


@pytest.mark.parametrize(
    ("question", "start", "end"),
    [
        ("What do I have tomorrow?", datetime(2026, 11, 26, tzinfo=UTC), datetime(2026, 11, 27, tzinfo=UTC)),
        ("What am I doing next Tuesday?", datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC)),
        ("What do I have planned next week?", datetime(2026, 11, 30, tzinfo=UTC), datetime(2026, 12, 7, tzinfo=UTC)),
        ("What's coming up in December?", datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)),
        ("What's scheduled in the next 3 days?", NOW, datetime(2026, 11, 29, tzinfo=UTC)),
    ],
)
def test_future_question_gets_forward_event_window(question: str, start: datetime, end: datetime) -> None:
    window = query_time_window(question, NOW, query_timezone="UTC")
    assert window is not None
    assert (window.start, window.end, window.axis) == (start, end, "event")


@pytest.mark.parametrize(
    "question",
    [
        "plan next week",
        "remind me on Monday",
        "What did I plan for December?",
        "What's coming up in March?",  # March is behind November: direction is ambiguous
        "What do I have this week?",
        "What do I have on Friday?",
        "What do I have before next Tuesday?",  # a range around the span, not the span
        "What do I have after tomorrow?",
        "What do I have between tomorrow and Friday?",
    ],
)
def test_imperatives_and_ambiguous_spans_get_no_forward_window(question: str) -> None:
    assert query_time_window(question, NOW, query_timezone="UTC") is None


def test_plan_frame_words_are_not_required_topic_terms() -> None:
    for question in ("What do I have planned next week?", "What's coming up in December?", "What am I doing next Tuesday?"):
        window = query_time_window(question, NOW, query_timezone="UTC")
        assert window is not None
        assert not any(w in window_support_query(window).lower() for w in ("plan", "coming", "doing", "have"))
    window = query_time_window("What am I doing with the car next Tuesday?", NOW, query_timezone="UTC")
    assert window is not None and "car" in window_support_query(window)


def test_clause_initial_weekday_with_present_verb_anchors_forward() -> None:
    said = "2026-11-24T08:00:00+00:00"  # Tuesday
    assert extract_write_time_temporal_anchors("On Thursday I have a haircut booked.", created_at=said) == ["2026-11-26"]
    assert extract_write_time_temporal_anchors("On Thursday I went hiking.", created_at=said) == ["2026-11-19"]
    for perfect in ("On Thursday I have been sick all day.", "On Thursday I have finished the report."):
        assert extract_write_time_temporal_anchors(perfect, created_at=said) == ["2026-11-19"]


@pytest.mark.parametrize("engine_name", ["local", "sqlite"])
def test_future_questions_rank_plans_in_span_and_do_not_abstain(engine_name: str, tmp_path) -> None:
    engine = SqliteEngine(str(tmp_path)) if engine_name == "sqlite" else LocalMemoryEngine()
    rows = [
        ("Last week I went to the dentist for a cleaning.", "2026-11-18T10:00:00+00:00"),
        ("I have a meeting with the landlord next Tuesday about the lease.", "2026-11-24T10:00:00+00:00"),
        ("My sister is visiting on December 12.", "2026-11-02T10:00:00+00:00"),
        ("Tomorrow I have a dentist appointment at 3pm.", "2026-11-10T08:00:00+00:00"),
    ]
    try:
        for text, created in rows:
            engine.append_evidence(Evidence(
                tenant_id="t", user_id="u", actor="user", source_type="conversation", content=text,
                created_at=datetime.fromisoformat(created), access_policy={"tenant": "t"},
            ))
        tools = MemoryTools(engine)

        def search(question: str) -> dict:
            return tools.search("t", question, evaluated_at=NOW_STR, query_timezone="UTC", user_id="u")

        for question in ("What do I have next week?", "What do I have planned next week?"):
            result = search(question)
            assert "landlord next Tuesday" in result["hits"][0]["text"]
            assert result["hits"][0]["metadata"].get("temporal_fallback") is not True
            assert result["abstained"] is False
        result = search("What's coming up in December?")
        assert result["abstained"] is False
        assert any("December 12" in hit["text"] for hit in result["hits"])
        # The stale "tomorrow" was two weeks ago, not tomorrow.
        result = search("What do I have tomorrow?")
        assert not any(
            "dentist appointment" in hit["text"] and not hit["metadata"].get("temporal_fallback")
            for hit in result["hits"]
        )
        assert search("Do I have any dentist appointments next week?")["abstained"] is True
    finally:
        engine.close()


def test_as_of_date_is_a_point_window_on_the_state_axis() -> None:
    asked = datetime(2025, 12, 1, 12, tzinfo=UTC)
    for question in ("As of 2025-03-15, where did I live?", "As of March 15, 2025, where did I live?"):
        window = query_time_window(question, asked, query_timezone="UTC")
        assert window is not None
        assert (window.start, window.end, window.axis) == (
            datetime(2025, 3, 15, tzinfo=UTC), datetime(2025, 3, 16, tzinfo=UTC), "state",
        )
        assert "as of" not in window.rest
    # An "as of" that names no date is unchanged.
    assert query_time_window("As of now, where do I live?", asked, query_timezone="UTC") is None


@pytest.mark.parametrize("shared", [False, True], ids=["private-history", "shared-history"])
def test_as_of_question_returns_the_value_in_force_first(engine, shared):
    from uuid import uuid4

    from mnemosyne.memory_formation import project_direct_user_memory
    from tests.records import seed_assertion, seed_evidence

    tenant = uuid4().hex
    boston, seattle = "I live in Boston.", "I moved to Seattle."
    adoption = "I adopted a cat named Miso."
    move = datetime(2025, 6, 12, 12, tzinfo=UTC)
    for text, when in [(boston, datetime(2025, 1, 10, 12, tzinfo=UTC)),
                       (adoption, datetime(2025, 2, 3, 12, tzinfo=UTC)),
                       ("I like tea.", datetime(2025, 3, 1, 12, tzinfo=UTC)), (seattle, move)]:
        cid = seed_evidence(engine, tenant, "u", text, source_type="conversation",
                            created_at=when, access_policy={"tenant": tenant})
        if shared and text in (boston, seattle):
            seed_assertion(engine, tenant, "user", "residence", "Boston" if text == boston else "Seattle",
                           source_evidence_cids=[cid], valid_from=when, valid_to=move if text == boston else None,
                           access_policy={"tenant": tenant}, status="superseded" if text == boston else "active")
        else:
            project_direct_user_memory(engine, tenant, cid)

    def ask(question, **scope):
        return engine.retrieve(question, tenant, record_access=False,
                               filt={"evaluated_at": "2025-12-01T12:00:00+00:00", **scope})

    # Both histories have the same public messages. Personal projections add an owner restriction.
    assert ask("Boston").hits[0].text == boston
    for question, expected, other in [
        ("As of 2025-03-15, where did I live?", boston, seattle),
        ("As of 2025-08-01, where did I live?", seattle, boston),
        ("Where did I live in March 2025?", boston, seattle),
        ("Where did I live in May 2025?", boston, seattle),
    ]:
        for reader in ({}, {"user_id": "u"}, {"user_id": "v", "principal": "v"}):
            result = ask(question, **reader)
            if reader.get("user_id") == "v":
                # Even a shared statement by u cannot answer where v lived.
                assert result.abstained and not result.hits
                continue
            if not shared and not reader:
                assert result.abstained and "state_in_force" not in result.explain["time_window"]
                # Public observation timestamps are points. Only the private facts connect them.
                for hit in result.hits:
                    stamp = hit.metadata["temporal_match"]
                    assert stamp["start"] == stamp["end"]
                continue
            assert not result.abstained and result.explain["time_window"]["state_in_force"] == 1
            if question.startswith("As of"):
                assert result.explain["time_window"]["axis"] == "state"
            first, *rest = result.hits
            assert first.text == expected and first.metadata["temporal_match"]["axis"] == "state"
            assert any(h.text == other and h.metadata.get("temporal_fallback") for h in rest)

    # A dated event should only answer the month in which it happened.
    february = ask("What did I adopt in February 2025?", user_id="u")
    assert not february.abstained and february.hits[0].text == adoption
    for query in ("What did I adopt in May 2025?", "As of 2025-05-20, what did I adopt?"):
        assert ask(query, user_id="u").abstained


def test_effective_dates_outweigh_import_order_for_the_same_setting(engine):
    from uuid import uuid4

    tenant = f"dated-setting-{uuid4()}"
    scope = {"user_id": "u", "query_timezone": "UTC", "evaluated_at": "2025-05-05T12:00:00Z"}
    for index, (day, city) in enumerate([
        ("2026-01-02", "Lima"), ("2025-01-01", "Kyoto"), ("2024-01-01", "London"),
    ]):
        engine.append_evidence(Evidence(
            tenant, "u", "user", "note", f"As of {day}, the dispatch office was set to {city}.",
            created_at=datetime(2025, 5, 5, index + 1, tzinfo=UTC),
        ))
    # A different owner's change and a different setting must never close this interval.
    for owner, setting in [("other", "dispatch office"), ("u", "returns office")]:
        engine.append_evidence(Evidence(
            tenant, owner, "user", "note", f"As of 2025-03-01, the {setting} was set to Boston.",
            access_policy={"allow_principals": [owner]},
        ))
    engine.append_evidence(Evidence(
        tenant, "other", "user", "note", "As of 2025-04-01, the dispatch office was set to Athens.",
    ))

    def ask(question):
        return engine.retrieve(question, tenant, filt=scope, record_access=False)

    for query, expected in [
        ("As of 2024-12-31, what was the dispatch office?", "London"),
        ("As of 2025-03-20, what was the dispatch office?", "Kyoto"),
        ("What is the current dispatch office?", "Kyoto"),
        ("What is the dispatch office as of today?", "Kyoto"),
    ]:
        result = ask(query)
        assert not result.abstained and result.hits[0].text.endswith(f"to {expected}.")
        assert not any("Boston" in h.text and "dispatch" in h.text for h in result.hits)
        assert result.hits[0].metadata["temporal_match"]["start"].startswith("2024" if expected == "London" else "2025-01")
    assert ask("As of 2023-01-01, what was the dispatch office?").abstained


@pytest.mark.parametrize("zone, expected", [("America/New_York", 24), ("Asia/Tokyo", 25)])
def test_as_of_today_uses_the_request_calendar(zone, expected):
    now = datetime(2026, 11, 25, 1, tzinfo=UTC)
    window = query_time_window("What is the delivery location as of today?", now, query_timezone=zone)
    assert window is not None and window.axis == "state"
    assert window.start.day == expected and window.start.hour == 0
    assert "today" not in window.rest and "delivery location" in window.rest

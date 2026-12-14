"""Regressions for the wave-3 retrieval-pipeline-2 batch."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.pipeline import _bridge_entities
from mnemosyne.policy import OperatingPolicy


def _append(engine, text, created_at=datetime(2026, 1, 1, tzinfo=UTC), **kwargs):
    values = dict(tenant_id="t", user_id="u", actor="user", source_type="doc", content=text, created_at=created_at)
    values.update(kwargs)
    return engine.append_evidence(Evidence(**values), "main")


def test_bridge_entities_keep_identifiers_and_drop_dates_versions_and_lead_words():
    assert list(_bridge_entities("The auth service now talks to redis-cache on db-02.")) == ["redis-cache", "db-02"]
    found = list(_bridge_entities("Yesterday Ilromisa moved the follow-up to 2024-05-01, e.g. v1.2.3"))
    assert "Ilromisa" in found
    assert not any(e.startswith("Yesterday") or e in {"2024-05-01", "e.g", "v1.2.3"} for e in found)
    assert list(_bridge_entities("user has_family Rilosmo", identifiers=False)) == ["Rilosmo"]
    assert list(_bridge_entities("Bob moved the cache to AWS.")) == ["Bob", "AWS"]


def test_two_hop_bridge_follows_a_lowercase_identifier():
    engine = LocalMemoryEngine(policy=OperatingPolicy(top_k=8))
    _append(engine, "The kalomi-db component depends on ruvate-cache for storage.")
    _append(engine, "ruvate-cache is deployed in the oregon datacenter.")
    for i in range(30):
        _append(engine, f"The svc{i}-api component depends on store{i}-cache for storage.")
        _append(engine, f"store{i}-cache is deployed in the region{i} datacenter.")
    result = engine.retrieve("Which datacenter hosts the storage of the kalomi-db component?", "t", record_access=False)
    assert "ruvate-cache is deployed in the oregon datacenter." in [h.text for h in result.hits]
    assert result.explain["bridge_expansion"]["applied"]


FACTS = [
    "My dentist is Dr. Okafor at the Riverside clinic.",
    "My manager is called Priya Raman.",
    "My sister lives in Porto with her two cats.",
    "I moved to Lisbon for the new job last spring.",
    "Our dog is a beagle named Miso.",
    "My favourite coffee order is a flat white with oat milk.",
    "The car is a blue 2019 Honda Civic.",
    "My gym membership renews every March.",
]
CHAT = [
    "Please write the release notes for the payments module.",
    "Fix the flaky tests in the payments module before the release.",
    "Update the README and bump the version number.",
    "Remind me to open a pull request after the tests pass.",
]
WRAPPED = (
    "I'm about to write the release notes and fix a couple of flaky tests in the payments module, then update "
    "the README and bump the version. Before that, quick question: {q} Also remind me to open a pull request afterwards."
)


@pytest.fixture(params=["local", "sqlite"])
def tools(request, tmp_path):
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = LocalMemoryEngine() if request.param == "local" else SqliteEngine(str(tmp_path / "m.db"))
    tools = MemoryTools(engine)
    for text in FACTS + CHAT:
        tools.capture("t", "u", "user", "conversation", text)
    return tools


def _rank(result, needle):
    return next((i for i, hit in enumerate(result["hits"], 1) if needle in (hit.get("text") or "")), None)


def test_a_question_inside_a_task_prompt_is_ranked_on_its_own(tools):
    single = tools.search("t", "Who is my dentist?", user_id="u")
    assert "question_focus" not in single["explain"]
    wrapped = tools.search("t", WRAPPED.format(q="Who is my dentist?"), user_id="u")
    assert _rank(wrapped, "Okafor") == 1 and not wrapped["abstained"]
    assert wrapped["explain"]["question_focus"]["questions"] == ["Who is my dentist?"]
    both = tools.search("t", "Two things: What breed is our dog? And what is my manager's name?", user_id="u")
    assert {_rank(both, "beagle"), _rank(both, "Priya")} == {1, 2}
    assert _rank(tools.search("t", "I moved for the new job. Where do I live now?", user_id="u"), "Lisbon") <= 3
    assert tools.search("t", WRAPPED.format(q="What is my blood type?"), user_id="u")["abstained"]
    from mnemosyne.pipeline import _question_focus_queries

    assert _question_focus_queries("Busy day. Is the standup at 9:30?") == ["Is the standup at 9:30?"]
    # A question with no topic of its own is not split out, so it cannot abstain the prompt.
    assert _question_focus_queries("The beagle Miso is a rescue dog. Why?") == []


@pytest.mark.parametrize("prompt, distractor, answer", [
    ("You suggested the Northwind build. What was the release date?",
     "The release date for Atlas was June 1.", "The release date for the Northwind build was July 2."),
    ("I remember you told me to dilute the blue ink with water before painting. "
     "Can you remind me what the recommended ratio is?",
     "The recommended ratio for compost to leaves is two to one.",
     "I recommended a ratio of one part blue ink to two parts water for painting."),
], ids=["release", "ratio"])
def test_followup_cannot_borrow_an_answer_from_an_unrelated_topic(engine, prompt, distractor, answer):
    from uuid import uuid4

    from tests.records import seed_evidence

    tenant = "recap-" + uuid4().hex
    seed_evidence(engine, tenant, "u", distractor)
    unsupported = engine.retrieve(prompt, tenant, record_access=False)
    assert unsupported.abstained and unsupported.confidence < 0.1
    confirmed = seed_evidence(engine, tenant, "u", answer)
    grounded = engine.retrieve(prompt, tenant, record_access=False)
    assert not grounded.abstained and grounded.hits[0].id == confirmed


def test_followup_topic_and_attribute_must_be_related():
    engine = LocalMemoryEngine()
    _append(engine, "I installed the Northwind build yesterday.")
    _append(engine, "The release date for Atlas was June 1.")
    result = engine.retrieve("You suggested the Northwind build. What was the release date?", "t")
    assert result.abstained and result.confidence < 0.1


def test_one_result_limit_keeps_the_evidence_supporting_the_answer():
    from tests.records import seed_evidence

    engine = LocalMemoryEngine(policy=OperatingPolicy(top_k=1))
    question = "What is my favorite colour?"
    seed_evidence(engine, "t", "u", question)
    manager = seed_evidence(engine, "t", "u", "My manager is Priya.")
    result = engine.retrieve(f"{question} Who is my manager?", "t", record_access=False)
    assert not result.abstained and [h.id for h in result.hits] == [manager]
    assert result.explain["read_marks"] == {"assertions": 0, "evidence": 0}


def test_a_record_naming_another_date_still_counts_for_the_day_it_was_made():
    engine = LocalMemoryEngine()
    day = datetime(2026, 11, 24, 15, tzinfo=UTC)
    made_that_day = [
        "I booked flights to Rome for March 3.",
        "I scheduled the dentist for next Tuesday.",
        "I paid the electricity bill due on November 1.",
        "I went for a run along the river.",
    ]
    for text in made_that_day:
        _append(engine, text, created_at=day, source_type="chat")
    _append(engine, "I booked a table at the Thai place.", created_at=datetime(2026, 11, 20, 15, tzinfo=UTC),
            source_type="chat")
    filt = {"evaluated_at": "2026-11-25T12:00:00+00:00", "query_timezone": "UTC"}
    for question in ("What did I do yesterday?", "What did I book yesterday?"):
        result = engine.retrieve(question, "t", record_access=False, filt=filt)
        assert {h.text for h in result.hits} == set(made_that_day)
        assert not result.abstained
        assert {h.metadata["temporal_match"].get("basis") for h in result.hits} == {"recorded", None}
    # "When did it happen" stays on the date the memory names.
    from mnemosyne.pipeline import _recorded_secondary_bounds
    from mnemosyne.retrieval import TimeWindow

    window = TimeWindow(axis="event", label="yesterday", start=datetime(2026, 11, 24, tzinfo=UTC),
                        end=datetime(2026, 11, 25, tzinfo=UTC), rest="")
    hit = next(h for h in result.hits if "Rome" in h.text)
    times = {hit.id: day}
    assert _recorded_secondary_bounds(hit, window, times, window.start, window.end, False) == (day, day)
    assert _recorded_secondary_bounds(hit, window, times, window.start, window.end, True) is None


def test_first_and_last_cues_order_by_time_without_a_named_span():
    from mnemosyne.pipeline import _ORDER_CUE_RE

    engine = LocalMemoryEngine()
    rows = [
        ("Dentist checkup went fine, no cavities.", datetime(2025, 2, 1, 10, tzinfo=UTC)),
        ("Dentist appointment: needed a filling on the lower left molar, dentist said to floss more.",
         datetime(2025, 8, 1, 10, tzinfo=UTC)),
        ("Went to the dentist for a cleaning.", datetime(2026, 11, 10, 10, tzinfo=UTC)),
        ("Finished reading Dune, loved the worldbuilding.", datetime(2026, 2, 10, 10, tzinfo=UTC)),
        ("Read Project Hail Mary on the flight, a great book.", datetime(2026, 6, 15, 10, tzinfo=UTC)),
        ("Just finished the book Piranesi, short and strange.", datetime(2026, 11, 1, 10, tzinfo=UTC)),
    ]
    for text, ts in rows:
        _append(engine, text, created_at=ts, source_type="conversation")
    filt = {"evaluated_at": "2026-11-25T12:00:00+00:00", "query_timezone": "UTC"}

    def top(question):
        return engine.retrieve(question, "t", record_access=False, filt=filt).hits[0].text

    assert top("When was my first dentist visit?") == rows[0][0]
    assert top("What was the last book I read?") == rows[5][0]
    assert top("Which book did I read on the flight?") == rows[4][0]
    for phrase in ("What is my accountant's last name?", "That is the last resort.", "What is the first step?",
                   "Which book did I read on the flight?"):
        assert _ORDER_CUE_RE.search(phrase) is None, phrase
    for phrase in ("where did I work most recently", "when did I last go", "my very first car", "the latest version"):
        assert _ORDER_CUE_RE.search(phrase), phrase

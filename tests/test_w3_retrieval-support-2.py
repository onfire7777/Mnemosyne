"""Regression tests for wave-3 retrieval-support-2 (query support grounding)."""

from __future__ import annotations

import pytest

from mnemosyne.models import Hit
from mnemosyne.retrieval import QUERY_SUPPORT_THRESHOLD, query_support

_MEMORIES = [
    "The auth service is written in Go and owned by the platform team.",
    "The billing service listens on port 8080.",
    "The staging server was down all morning on Monday.",
    "The production database password rotates every month.",
    "Sam is oncall this week for the payments team.",
    "The standup meeting is at 3 pm every weekday.",
    "The quarterly report is due on March 3.",
    "We pinned Python 3.12 for the backend.",
    "Our team uses Postgres for the backend data store.",
]


def _hits(*texts: str) -> list[Hit]:
    return [
        Hit(id=f"h{i}", kind="evidence", tenant_id="t", branch="main", text=text,
            score=0.8, channel="lexical", trust_tier=0)
        for i, text in enumerate(texts)
    ]


def _pick(*needles: str) -> list[Hit]:
    return _hits(*[m for n in needles for m in _MEMORIES if n in m])


@pytest.mark.parametrize(
    ("query", "needles"),
    [
        # Attribute borrowed from a sibling instance of the same head noun.
        ("Which port does the auth service use?", ("billing service", "auth service")),
        ("What language is the billing service written in?", ("billing service", "auth service")),
        # Compound assembled from two different hits.
        ("What is the staging database password?", ("production database", "staging server")),
        ("When is the backend report due?", ("quarterly report", "pinned Python")),
        ("When is the payments team standup?", ("payments team", "standup meeting")),
    ],
)
def test_split_entity_support_rejects_pooled_wrong_instance(query: str, needles: tuple[str, ...]) -> None:
    report = query_support(query, _pick(*needles))
    assert "split_entity_support" in report["anchor_grounding"]["missing_arguments"]
    assert report["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(
    ("query", "needles"),
    [
        ("Which port does the billing service use?", ("billing service", "auth service")),
        ("Which team owns the auth service?", ("auth service", "payments team")),
        ("What database does the backend use?", ("production database", "Postgres", "pinned Python")),
        ("When is the quarterly report due?", ("quarterly report", "pinned Python")),
        ("Who is oncall this week?", ("Sam is oncall",)),
    ],
)
def test_split_entity_support_keeps_answerable(query: str, needles: tuple[str, ...]) -> None:
    report = query_support(query, _pick(*needles))
    assert "split_entity_support" not in report["anchor_grounding"]["missing_arguments"]
    assert report["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(
    ("query", "hit_text"),
    [
        ("Did I pay 1200 for the couch?", "I paid $1,200 for the new couch."),
        ("Did I pay $1,200 for the couch?", "I paid 1200 for the new couch."),
        ("Did I pay 5 dollars for dinner?", "I paid $5.00 for dinner."),
        ("Did I pay $5.10 for dinner?", "I paid 5.1 for dinner."),
        ("Did I pay 12 euros for dinner?", "I paid €12 for dinner."),
        ("Did I pay 10k?", "I paid $10,000.00."),
        ("Did we use Python 3.11?", "We used Python 3.11.2."),
        ("Did we use Python 3?", "We used Python 3.14."),
        ("Is my flight at 9?", "My flight is at 9:00 am."),
        ("Is the train at 00:00?", "The train is at midnight."),
        ("Is the train at noon?", "The train is at 12:00 PM."),
        ("Did I pay $5 and €5?", "I paid $5 and €5."),
        ("Does my appointment start at 07:15?", "My appointment starts at 7:15 AM."),
        ("Is the rate limit 100k requests?", "The rate limit is 100,000 requests."),
        ("Is the rate limit 9007199254740993k?", "The rate limit is 9007199254740993000."),
        ("Did I pay 1.2345k?", "I paid 1234.5."),
        ("Did I run 5 miles?", "I ran five miles on Saturday."),
        ("Is the standup at 3pm?", "The standup is at 3 pm."),
        ("Is the standup at 3 pm?", "The standup is at 3pm."),
        ("Is the standup at 15:00?", "The standup is at 3 pm."),
        ("Is the standup at 3pm?", "The standup is at 15:00."),
        ("Is the standup at 00:00?", "The standup is at 12 a.m."),
        ("Is the standup at 12:30 p.m.?", "The standup is at 12:30."),
        ("Is the standup at 09:20?", "The standup is at 9:20 AM."),
        ("Is the standup at 09:20?", "The standup is at 09:20:00."),
        ("Is the standup at 09:20 PM?", "The standup is at 21:20."),
        ("Is the standup at 3:00 pm?", "The standup is at 15:00."),
        ("Is the monitor 4k?", "The monitor is 4K."),
    ],
)
def test_numerals_match_across_formats(query: str, hit_text: str) -> None:
    report = query_support(query, _hits(hit_text))
    assert report["anchor_grounding"]["satisfied"], report["anchor_grounding"]
    assert report["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(
    ("query", "hit_text"),
    [
        ("Did I pay 1300 for the couch?", "I paid $1,200 for the new couch."),
        ("Did I pay 5.15 for lunch?", "I paid 5.99 for lunch and tipped 15 percent."),
        ("Did I pay 5 dollars for dinner?", "I paid 5.99 dollars for dinner."),
        ("Did I pay $5 for dinner?", "I paid €5 for dinner."),
        ("Did I pay €12 for dinner?", "I paid 12 dollars for dinner."),
        ("Did I pay $5 and €5?", "I paid €5."),
        ("Is the train at noon?", "The train is at 12 AM."),
        ("Did we use Python 3.11?", "We used Python 3.110."),
        ("Did we use Python 3.1?", "We used Python 3.10."),
        ("Is it 6?", "It is 8."),
        ("Is the rate limit 200k requests?", "The rate limit is 100,000 requests."),
        ("Is the rate limit 9007199254740993k?", "The rate limit is 9007199254740992000."),
        ("Is the rate limit 1.2345k?", "The rate limit is 1234."),
        ("Is the standup at 3:73pm?", "The standup is at 15:73."),
        ("Did I run 6 miles?", "I ran five miles on Saturday."),
        ("Is the standup at 4pm?", "The standup is at 3 pm."),
        ("Is the standup at 16:00?", "The standup is at 3 pm."),
        ("Is the standup at 3 pm?", "The standup is at 3 a.m."),
        ("Is the standup at 3 pm?", "The standup is at 3:30pm."),
        ("Is the standup at 12:30 AM?", "The standup is at 12:30 PM."),
        ("Is the standup at 09:20?", "The standup is at 09:20 PM."),
        ("Is the standup at 3 pm?", "The standup has 3 attendees."),
        ("Is my standup at 3 PM?", "User: My standup is at 8 AM.\nAssistant: Try 3 PM instead."),
        ("Is the service on v2?", "The service is on v3."),
    ],
)
def test_numerals_keep_different_values_missing(query: str, hit_text: str) -> None:
    report = query_support(query, _hits(hit_text))
    assert not report["anchor_grounding"]["satisfied"]
    assert report["score"] < QUERY_SUPPORT_THRESHOLD


def test_time_components_cannot_be_combined_from_independent_sources():
    report = query_support("Is the standup at 14:30?", _hits("The standup is at 14:00.", "The next one is at 16:30."))
    assert not report["anchor_grounding"]["satisfied"]
    assert report["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(("query", "original", "another", "update"), [
    ("Is my standup at 3 PM?", "My standup starts at 2 pm.", "My appointment is at 3 pm.", "Now it's at 3 pm."),
    ("Did I pay €5 for dinner?", "I paid $5 for dinner.", "I paid €5 for lunch.", "Correction: it was €5."),
])
def test_values_stay_with_their_subject_across_notes_and_sentences(query, original, another, update):
    for notes in [(original, another), (original + " " + another,)]:
        assert query_support(query, _hits(*notes))["score"] < QUERY_SUPPORT_THRESHOLD
    assert query_support(query, _hits(original + " " + update))["score"] >= QUERY_SUPPORT_THRESHOLD


def test_shared_project_name_can_link_a_meeting_and_its_time():
    linked = query_support("Is my standup at 3 PM?", _hits("My standup is for Project Falcon.", "Falcon starts at 3 pm."))
    assert linked["score"] >= QUERY_SUPPORT_THRESHOLD


def test_oversized_numeric_token_does_not_hide_a_valid_answer():
    report = query_support("Is the standup at 3pm?", _hits("The standup is at 15:00. Ref " + "9" * 310 + "k."))
    assert report["anchor_grounding"]["satisfied"]


@pytest.mark.parametrize(
    ("query", "hit_text"),
    [
        ("What is my work email?", "My e-mail for work is jb@example.com."),
        ("What is my work e-mail?", "My email for work is jb@example.com."),
        ("When is hotel check-in?", "Hotel checkin is at 4pm on Friday."),
        ("When is hotel checkin?", "Hotel check-in is at 4pm on Friday."),
        ("Who is on-call this week?", "Sam is oncall this week."),
        ("Who is oncall this week?", "Sam is on-call this week."),
        ("What is the wifi password at the cabin?", "The Wi-Fi password at the cabin is on the fridge."),
        ("Which database do we use?", "We use a data base called Postgres."),
    ],
)
def test_compound_spellings_ground_each_other(query: str, hit_text: str) -> None:
    assert query_support(query, _hits(hit_text))["score"] >= QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(
    ("query", "hit_text"),
    [
        ("What is my work email?", "My mail for work is jb@example.com."),
        ("Who is my therapist?", "He was the rapist."),
        ("Who is on-call this week?", "Sam will call this week."),
        ("Did I do my homework?", "I worked from home. Work was busy."),
    ],
)
def test_compound_join_needs_exact_parts(query: str, hit_text: str) -> None:
    assert query_support(query, _hits(hit_text))["score"] < QUERY_SUPPORT_THRESHOLD


@pytest.mark.parametrize(
    ("query", "hit_text", "supported"),
    [
        ("我姐姐在哪里工作？", "我姐姐在一家医院工作，她是护士。", True),
        ("我哥哥在哪里工作？", "我姐姐在一家医院工作，她是护士。", False),
        ("我的狗叫什么名字？", "我的猫叫小白。", False),
        ("私の車は何色ですか？", "私の車は赤いです。", True),
        ("私の自転車は何色ですか？", "私の車は赤いです。", False),
        ("내 고양이 이름이 뭐야?", "내 고양이 이름은 나비야.", True),
        ("내 자동차는 무슨 색이야?", "내 고양이 이름은 나비야.", False),
        ("Kubernetes集群在哪个区域？", "Kubernetes集群部署在东京区域。", True),
        ("Kubernetes集群在哪个区域？", "Postgres数据库部署在东京区域。", False),
        ("Where does my brother work?", "My sister works at a hospital as a nurse.", False),
    ],
)
def test_cjk_questions_are_gated_by_support(query: str, hit_text: str, supported: bool) -> None:
    report = query_support(query, _hits(hit_text))
    assert report["query_terms"]
    assert (report["score"] >= QUERY_SUPPORT_THRESHOLD) is supported


def test_split_entity_support_keeps_a_name_linked_bridge() -> None:
    # The attribute's hit names the instance the compound's own hit names: a bridge, not a sibling.
    hits = [Hit(id=f"b{i}", kind="evidence", tenant_id="t", branch="main", text=text, score=0.8,
                channel="lexical", trust_tier=0)
            for i, text in enumerate(["Priya is leading Project Falcon this quarter.",
                                      "Project Falcon ships on March 14.", "Project Heron ships on April 2."])]
    report = query_support("When does Priya's project ship?", hits)
    assert "split_entity_support" not in report["anchor_grounding"]["missing_arguments"]
    sibling = query_support("When does Priya's project ship?", [hits[0], hits[2]])
    assert "split_entity_support" in sibling["anchor_grounding"]["missing_arguments"]
    # The same bridge when the attribute's hit does not repeat the head noun.
    split = [Hit(id=f"s{i}", kind="evidence", tenant_id="t", branch="main", text=text, score=0.8,
                 channel="lexical", trust_tier=0)
             for i, text in enumerate(["Priya leads project Falcon.", "Falcon ships in Q2 2027."])]
    linked = query_support("When does Priya's project ship?", split)
    assert "split_entity_support" not in linked["anchor_grounding"]["missing_arguments"]


def test_korean_particle_stripped_before_question_mark() -> None:
    from mnemosyne.retrieval import _cjk_query_terms

    assert _cjk_query_terms("내 차는 무슨 색이야?") == ["내", "차", "색"]


def test_cjk_near_miss_abstains_end_to_end() -> None:
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence

    engine = LocalMemoryEngine()
    for content in ("我姐姐在一家医院工作，她是护士。", "我的猫叫小白。"):
        engine.append_evidence(Evidence(tenant_id="t", branch="main", user_id="u", actor="user",
                                        source_type="conversation", content=content, metadata={}))
    assert engine.retrieve("我哥哥在哪里工作？", tenant_id="t", record_access=False).abstained
    assert not engine.retrieve("我姐姐在哪里工作？", tenant_id="t", record_access=False).abstained
    engine.close()


def test_support_ab_variants_neutralise_exactly_one_family() -> None:
    from eval.support_ab import FAMILIES, variant_query_support

    variants = {family: variant_query_support(family) for family in FAMILIES}
    query, hits = "Which port does the auth service use?", _pick("billing service", "auth service")
    baseline = query_support(query, hits)
    assert baseline["score"] < QUERY_SUPPORT_THRESHOLD
    for family, variant in variants.items():
        if family == "split_entity_support":
            assert variant(query, hits)["score"] >= QUERY_SUPPORT_THRESHOLD
        else:
            assert variant(query, hits) == baseline, family

    # The shared comparison check and the multi-date path must both be disabled,
    # while independent reasons to abstain remain in effect.
    comparison = _hits("Clara walked to bolder paths in February 2026.", "David walked to timid paths in February 2026.")
    for query, hits, should_answer in [
        ("Did Clara walk to bolder paths than David?", comparison, True),
        ("Did Clara walk to bolder paths in February 2026 than David?", comparison, True),
        ("Did Alice buy a book in May 2025 and read in July 2025?", _hits("Alice bought a book in May 2025."), False),
    ]:
        original = query_support(query, hits)
        variant = variants["date_entity_co_support"](query, hits)
        assert original["anchor_grounding"]["missing_arguments"] == ["date_entity_co_support"]
        assert variant["anchor_grounding"]["missing_arguments"] == []
        assert (variant["score"] >= QUERY_SUPPORT_THRESHOLD) == should_answer

    # A linked fact alone must not supply a date. With no hits this only
    # exercises the fallback, independent of single- and multi-hit comparisons.
    query, facts = "Who bought a book in May 2025?", ["Alice bought a book in May 2025."]
    original = query_support(query, [], facts)
    variant = variants["date_entity_co_support"](query, [], facts)
    assert original["anchor_grounding"]["missing_arguments"] == ["date_entity_co_support"]
    assert variant["anchor_grounding"]["missing_arguments"] == []
    assert not original["date_specs_matched"] and not variant["date_specs_matched"]


@pytest.mark.parametrize(("question", "evidence", "supported"), [
    ("What does the current vacation approval rule require?",
     "The current vacation approval rule requires a supervisor signature.", True),
    ("What does the current archive rotation policy require?",
     "The current archive rotation policy requires monthly reviews.", True),
    ("What does the current archive rotation policy require?",
     "The current archive rotation policy defines how to rotate the archive.", False),
])
def test_compound_subject_keeps_its_actual_predicate(question, evidence, supported):
    result = query_support(question, _hits(evidence))
    assert (result["score"] >= QUERY_SUPPORT_THRESHOLD) == supported

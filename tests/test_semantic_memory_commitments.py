"""Focused acceptance for source-backed entities and changing commitments."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from mnemosyne.commitment_memory import commitment_display_status, resolve_commitment_time
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.memory_formation import project_direct_user_memory, preview_direct_user_memory
from mnemosyne.models import Evidence
from mnemosyne.semantic_memory import build_semantic_projection


@pytest.fixture
def tenant():
    """PostgreSQL uses one database per suite. Each test owns its history."""
    return f"plans-{uuid4().hex}"


def capture(engine, tenant, text, *, user="alice", hour=0, proposer=None, timezone="America/Los_Angeles"):
    evidence = Evidence(tenant_id=tenant, user_id=user, actor="user", source_type="chat", content=text,
                        created_at=datetime(2026, 11, 11, 1, tzinfo=UTC) + timedelta(hours=hour),
                        trust_tier=1, metadata={"timezone": timezone},
                        access_policy={"tenant": tenant, "allow_principals": [user]})
    cid = engine.append_evidence(evidence)
    return cid, project_direct_user_memory(engine, tenant, cid, semantic_proposer=proposer)


def rows(engine, tenant):
    return engine.export_tenant(tenant)["assertions"]


def test_names_resolve_only_while_unique_and_in_scope_within_a_turn():
    clauses = [
        "My server is Birch", "Birch is also called Cedar", "cedar runs Debian",
        "Birch is no longer called Cedar", "cedar uses Redis",
        "My server is Atlas", "My project is Atlas Core", "Atlas Core uses SQLite",
        "atlas core uses Memcached", "atlas uses NATS", "My service is ATLAS", "atlas uses Kafka",
        "My dog is Tilly", "My cat is Tilly", "My dog is Tilly",
    ]
    source = Evidence("t", "alice", "user", "chat", ". ".join(clauses), trust_tier=1, cid="a" * 64)
    facts = build_semantic_projection(source, {}, clauses, context={"scope": {"workspace": "one"}})
    # A withdrawn alias and ambiguous case-insensitive prefixes cannot select a subject.
    assert [(f.subject, f.object) for f in facts.assertions if f.predicate in {"runs", "uses"}] == [
        ("Birch", "Debian"), ("Atlas Core", "SQLite"), ("Atlas", "NATS"),
    ]
    # Repetition is redundant only within the same scope.
    assert [f.scope["species"] for f in facts.assertions if f.object == "Tilly"] == ["dog", "cat"]


@pytest.mark.parametrize("template", [
    "> {0}\r\n- {0}",
    '"{0}"\u2028Actually, {0}',
    "~~~\n{0}\n~~~\n{0}",
    "<pasted_content>{0}</pasted_content>\n{0}",
    "I thought {0} {0}",
])
def test_fact_cites_the_eligible_occurrence_even_when_identical_words_appear_earlier(template, tenant):
    quote = "I live in Paris."
    text = template.format(quote)
    engine = LocalMemoryEngine()
    cid, _ = capture(engine, tenant, text)
    [fact] = [fact for fact in rows(engine, tenant) if fact["predicate"] == "residence"]
    assert fact["calibration"]["source_spans"] == [
        {"cid": cid, "start": text.rindex(quote), "end": len(text), "quote": quote}
    ]


def test_entity_antecedent_and_reminder_share_the_approved_source_offsets(engine, tenant):
    words = "My deployment server is Atlas. It runs Debian. I plan to call Iris on 2026-11-15."
    text = f"> {words}\n{words}"
    cid, result = capture(engine, tenant, text)
    facts = {r["predicate"]: r["calibration"] for r in rows(engine, tenant)}
    assert {"deployment_server", "runs", "commitment_state"} <= facts.keys()
    [intent] = engine.list_intentions(tenant)
    assert result["intention_ids"] == [intent.intention_id]
    assert intent.action["source_spans"] == facts["commitment_state"]["source_spans"]
    assert facts["runs"]["antecedent_spans"] == facts["deployment_server"]["source_spans"]
    for predicate, quoted in {
        "deployment_server": ["My deployment server is Atlas."],
        "runs": ["It runs Debian.", "My deployment server is Atlas."],
        "commitment_state": ["I plan to call Iris on 2026-11-15."],
    }.items():
        assert facts[predicate]["source_spans"] == [
            {"cid": cid, "quote": q, "start": text.rindex(q), "end": text.rindex(q) + len(q)}
            for q in quoted
        ]


@pytest.mark.parametrize("interrupted", [False, True])
def test_replaying_preexisting_commitment_with_old_offsets_does_not_schedule_twice(engine, tenant, monkeypatch, interrupted):
    from mnemosyne.commitment_memory import project_commitment_memory

    quote = "I plan to call Iris on 2026-11-15."
    source = Evidence(tenant, "alice", "user", "chat", f"> {quote}\n{quote}", trust_tier=1,
                      created_at=datetime(2026, 11, 11, tzinfo=UTC))
    cid = engine.append_evidence(source)
    def original_writer():
        project_commitment_memory(engine, engine.get_evidence(tenant, cid), {"tenant": tenant}, [quote], timezone="UTC")

    if interrupted:
        def fail(*args, **kwargs):
            raise RuntimeError("interrupted after schedule")

        with monkeypatch.context() as temporary:
            temporary.setattr(engine, "upsert_assertion", fail)
            with pytest.raises(RuntimeError, match="after schedule"):
                original_writer()
    else:
        original_writer()
    [old] = engine.list_intentions(tenant)
    assert old.action["source_spans"][0]["start"] == 2
    replay = project_direct_user_memory(engine, tenant, cid, timezone="UTC")
    assert replay["intention_ids"] == [old.intention_id]
    [state] = [fact for fact in rows(engine, tenant) if fact["predicate"] == "commitment_state"]
    assert state["calibration"]["intention_id"] == old.intention_id
    if interrupted:
        assert state["calibration"]["source_spans"][0]["start"] == source.content.rindex(quote)
    assert len(engine.list_intentions(tenant)) == 1


def test_inline_paste_cannot_create_a_fact_across_noncontiguous_words(engine, tenant):
    _, result = capture(engine, tenant, "I live in <pasted_content>an example</pasted_content>Paris.")
    assert result["assertion_ids"] == [] and rows(engine, tenant) == []


def test_linked_assets_keep_separate_exact_quotes_and_owner(engine, tenant):
    text = "My deployment server is Atlas. It runs Debian."
    cid, result = capture(engine, tenant, text)
    facts = rows(engine, tenant)
    assert {(r["subject"], r["predicate"], r["object"]) for r in facts} == {
        ("user", "deployment_server", "Atlas"), ("Atlas", "runs", "Debian")}
    for fact in facts:
        span = fact["calibration"]["source_spans"][0]
        assert text[span["start"]:span["end"]] == span["quote"]
        assert span["cid"] == cid
        assert fact["user_id"] == "alice"
        assert fact["calibration"]["epistemic_class"] == "direct_user"
    os_fact = next(row for row in facts if row["predicate"] == "runs")
    assert os_fact["calibration"]["source_quote"] == "It runs Debian."
    assert os_fact["calibration"]["antecedent_spans"][0]["quote"] == "My deployment server is Atlas."
    assert len(result["relation_ids"]) == 2
    _, other = capture(engine, tenant, "My deployment server is Atlas. It runs Fedora.", user="bob")
    assert all(row["status"] == "active" for row in rows(engine, tenant))
    assert len(other["assertion_ids"]) == 2


def test_named_project_members_are_additive_and_ambiguous_pronoun_is_not_resolved(engine, tenant):
    capture(engine, tenant, "I have two projects: Mnemosyne and BurnOS. It runs Debian.")
    facts = rows(engine, tenant)
    assert {(r["predicate"], r["object"]) for r in facts} == {
        ("count", "2 projects"), ("has_project", "Mnemosyne"), ("has_project", "BurnOS")}
    assert all(r["status"] == "active" for r in facts)


def test_reported_belief_is_not_promoted_to_world_fact(engine, tenant):
    capture(engine, tenant, "My coworker thinks Atlas runs Debian.")
    [fact] = rows(engine, tenant)
    assert fact["subject"] == "My coworker"
    assert fact["predicate"] == "believes"
    assert fact["calibration"]["epistemic_class"] == "reported_belief"
    assert not engine.export_tenant(tenant)["relations"]


def test_relative_date_uses_local_observation_date_without_invented_time(engine, tenant):
    cid, result = capture(engine, tenant, "I plan to meet Alex tomorrow.")
    [intention] = engine.list_intentions(tenant)
    assert intention.intention_id in result["intention_ids"]
    assert intention.trigger_type == "time_window"
    assert intention.action["event_time"]["date"] == "2026-11-11"
    assert intention.action["event_time"]["precision"] == "day"
    assert intention.due_at == datetime(2026, 11, 11, 8, tzinfo=UTC)
    assert intention.evidence_ids == [cid]
    assert intention.action["notifications"] is False
    assert next(r for r in rows(engine, tenant) if r["predicate"] == "plan_to")["status"] == "superseded"
    before = deepcopy(engine.export_tenant(tenant))
    assert project_direct_user_memory(engine, tenant, cid)["created_count"] == 0
    assert engine.export_tenant(tenant) == before


@pytest.mark.parametrize("wording,reason", [("next Friday", "weekday_reference_ambiguous"), ("Friday", "weekday_reference_ambiguous")])
def test_ambiguous_dates_are_retained_without_schedule(engine, tenant, wording, reason):
    _, result = capture(engine, tenant, f"I plan to meet Alex {wording}.")
    assert result["unresolved"][0]["reason"] == reason
    assert engine.list_intentions(tenant) == []
    pending = next(r for r in rows(engine, tenant) if r["predicate"] == "commitment_state")
    assert pending["calibration"]["event_time"]["candidate_dates"] == ["2026-11-13", "2026-11-20"]


def test_reschedule_and_completion_remove_pending_and_keep_each_source(engine, tenant):
    original, _ = capture(engine, tenant, "I plan to meet Alex tomorrow.")
    revised, _ = capture(engine, tenant, "I rescheduled my meeting with Alex to 2026-11-15.", hour=1)
    intentions = engine.list_intentions(tenant)
    assert len(intentions) == 2
    assert next(i for i in intentions if i.evidence_ids == [original]).status == "cancelled"
    assert next(i for i in intentions if i.evidence_ids == [revised]).status == "scheduled"
    final, result = capture(engine, tenant, "I completed my meeting with Alex.", hour=2)
    assert sorted((i.evidence_ids, i.status) for i in engine.list_intentions(tenant)) == sorted([
        ([original], "cancelled"), ([revised], "cancelled"),
    ])
    active = [r for r in rows(engine, tenant) if r["status"] == "active"]
    assert len(active) == 1
    assert active[0]["calibration"]["commitment_state"] == "completed"
    assert active[0]["source_evidence_cids"] == [final]
    assert project_direct_user_memory(engine, tenant, final)["created_count"] == 0
    assert result["assertion_ids"] == [active[0]["id"]]


def test_cancellation_does_not_guess_between_multiple_matching_plans(engine, tenant, monkeypatch):
    capture(engine, tenant, "I plan to meet Alex tomorrow.")
    capture(engine, tenant, "I plan to meet Alex on 2026-11-17.", hour=1)
    cid, result = capture(engine, tenant, "I cancelled my meeting with Alex.", hour=2)
    assert result["unresolved"][0]["reason"] == "ambiguous_commitment_target"
    assert all(i.status == "scheduled" for i in engine.list_intentions(tenant))
    monkeypatch.setattr(engine, "list_intentions", lambda *a, **kw: pytest.fail("ambiguous target"))
    preview = preview_direct_user_memory(engine, tenant, cid)
    assert preview["unresolved"] == result["unresolved"] and not preview["cancelled_intention_ids"]


@pytest.mark.parametrize("change", [
    "cancelled my meeting with Alex on 2026-11-18",
    "cancelled my meeting with Alex on 2026-11-17 at 2pm",
    "rescheduled my meeting with Alex from 2026-11-18 to 2026-11-19",
    "cancelled my meeting with Alex on 2026-11-17, 2026-11-18",
    "cancelled my meeting with Alex on 2026-11-17 at 3",
])
def test_a_single_matching_name_never_overrides_a_conflicting_date(engine, tenant, change):
    capture(engine, tenant, "I plan to meet Alex on 2026-11-17 at 1pm.")
    [original] = engine.list_intentions(tenant)
    cid, result = capture(engine, tenant, "I " + change + ".", hour=1)
    assert result["unresolved"] and not result["assertion_ids"]
    preview = preview_direct_user_memory(engine, tenant, cid)
    assert preview["unresolved"] == result["unresolved"] and not preview["cancelled_intention_ids"]
    assert engine.list_intentions(tenant) == [original]


@pytest.mark.parametrize("owner", ["alice", "bob", "restricted"])
def test_cancellation_cannot_follow_an_unrelated_reminder_link(engine, tenant, monkeypatch, owner):
    capture(engine, tenant, "I plan to meet Alex tomorrow.")
    _, other = capture(engine, tenant, "I plan to visit Berlin tomorrow.", user=owner)
    [unrelated] = other["intention_ids"]
    read = engine.knowledge_source_batch

    def with_stale_link(*args, **kwargs):
        batch = read(*args, **kwargs)
        for row in batch:
            if row.get("calibration", {}).get("action") == "meet Alex":
                if owner == "restricted":
                    row["access_policy"] = {"allow_principals": ["bob"]}
                else:
                    row["calibration"]["intention_id"] = unrelated
        return batch

    monkeypatch.setattr(engine, "knowledge_source_batch", with_stale_link)
    cid, result = capture(engine, tenant, "I cancelled my meeting with Alex.", hour=1)
    assert result["unresolved"] and not result["assertion_ids"]
    assert [i.status for i in engine.list_intentions(tenant)] == ["scheduled", "scheduled"]
    assert not preview_direct_user_memory(engine, tenant, cid)["cancelled_intention_ids"]


def test_cancellation_uses_the_specified_time_on_a_busy_day(engine, tenant):
    for hour in (1, 2):
        capture(engine, tenant, f"I plan to meet Alex on 2026-11-17 at {hour}pm.", hour=hour)
    cid, result = capture(engine, tenant, "I cancelled my meeting with Alex on 2026-11-17 at 2pm.", hour=3)
    assert not result["unresolved"]
    one, two = sorted(engine.list_intentions(tenant), key=lambda item: item.due_at)
    assert (one.status, two.status) == ("scheduled", "cancelled")
    assert preview_direct_user_memory(engine, tenant, cid)["cancelled_intention_ids"] == [two.intention_id]


def test_completion_on_an_earlier_day_is_not_a_schedule_conflict(engine, tenant):
    capture(engine, tenant, "I plan to pay rent on 2026-11-17.")
    cid, _ = capture(engine, tenant, "I paid rent today.", hour=1)
    [reminder] = engine.list_intentions(tenant)
    assert reminder.status == "cancelled"
    assert preview_direct_user_memory(engine, tenant, cid)["cancelled_intention_ids"] == [reminder.intention_id]


def test_overdue_does_not_mean_completed_and_erasure_does_not_resurrect(engine, tenant):
    cid, _ = capture(engine, tenant, "I plan to meet Alex tomorrow.")
    [intention] = engine.list_intentions(tenant)
    assert commitment_display_status(intention, now=datetime(2026, 11, 20, tzinfo=UTC)) == "overdue"
    assert next(r for r in rows(engine, tenant) if r["predicate"] == "commitment_state")["calibration"]["commitment_state"] == "pending"
    engine.forget(tenant, cid)
    assert not engine.list_intentions(tenant)
    assert project_direct_user_memory(engine, tenant, cid)["count"] == 0
    assert not [r for r in rows(engine, tenant) if r["status"] == "active"]


def test_interrupted_cancellation_is_completed_by_replay(engine, tenant, monkeypatch):
    _, plan = capture(engine, tenant, "I plan to meet Alex tomorrow.")
    [planned_id] = plan["intention_ids"]
    cancel = engine.cancel_intention
    def fail(*args, **kwargs):
        raise RuntimeError("interrupted cancellation")
    monkeypatch.setattr(engine, "cancel_intention", fail)
    with pytest.raises(RuntimeError, match="interrupted"):
        capture(engine, tenant, "I cancelled my meeting with Alex.", hour=1)
    cid = next(r["source_evidence_cids"][0] for r in rows(engine, tenant) if r["calibration"].get("commitment_state") == "cancelled")
    monkeypatch.setattr(engine, "cancel_intention", cancel)
    project_direct_user_memory(engine, tenant, cid)
    [intention] = engine.list_intentions(tenant)
    assert (intention.intention_id, intention.status) == (planned_id, "cancelled")


def test_semantic_provider_literal_structure_is_checked_not_just_quote_presence(engine, tenant):
    def proposer(payload):
        span = payload["clauses"][0]
        return {"claims": [
            {"span": span, "subject": "API", "predicate": "authenticates", "object": "requests",
             "subject_quote": "Our API", "predicate_quote": "authenticates", "object_quote": "requests", "epistemic_class": "direct_user"},
            {"span": span, "subject": "API", "predicate": "leaks", "object": "secrets", "epistemic_class": "direct_user"},
            {"span": {**span, "quote": "Fake evidence"}, "subject": "API", "predicate": "stores", "object": "secrets", "epistemic_class": "direct_user"},
        ]}
    _, result = capture(engine, tenant, "Our API authenticates requests.", proposer=proposer)
    active = [r for r in rows(engine, tenant) if r["status"] == "active"]
    assert [(r["subject"], r["predicate"], r["object"]) for r in active] == [("API", "authenticates", "requests")]
    proposed = [r for r in rows(engine, tenant) if r["status"] == "quarantined"]
    assert len(proposed) == 1
    assert proposed[0]["calibration"]["epistemic_class"] == "inferred_proposal"
    assert result["rejected_proposals"] == [{"reason": "ungrounded_span"}]
    assert len(engine.export_tenant(tenant)["relations"]) == 1
    hits = engine.retrieve("API leaks secrets", tenant, filt={"user_id": "alice", "principal": "alice"}).hits
    assert proposed[0]["id"] not in {h.id for h in hits}


def test_preview_has_versioned_intentions_without_side_effects(engine, tenant):
    cid, _ = capture(engine, tenant, "I plan to meet Alex tomorrow.")
    before = deepcopy(engine.export_tenant(tenant))
    preview = preview_direct_user_memory(engine, tenant, cid)
    assert preview["intentions"][0]["action"]["event_time"]["precision"] == "day"
    assert all(r["calibration"]["projection_version"] == 3 for r in preview["assertions"])
    assert preview == preview_direct_user_memory(engine, tenant, cid)
    assert before == engine.export_tenant(tenant)


def test_preview_of_new_plan_does_not_fetch_unrelated_reminders(engine, tenant, monkeypatch):
    capture(engine, tenant, "I plan to meet Iris tomorrow.")
    cid, _ = capture(engine, tenant, "I plan to meet Bea tomorrow.", hour=1)

    def unrelated(*args, **kwargs):
        pytest.fail("a new plan needs no prior reminders")

    monkeypatch.setattr(engine, "list_intentions", unrelated)
    [item] = preview_direct_user_memory(engine, tenant, cid)["intentions"]
    assert item["evidence_ids"] == [cid]


@pytest.mark.parametrize(("recorded", "applies"), [(1, False), (59, True)])
def test_cancellation_preview_respects_mentioned_time_and_is_repeatable(engine, tenant, recorded, applies):
    plan, _ = capture(engine, tenant, "I plan to meet Alex tomorrow.", hour=1)
    [pending] = engine.list_intentions(tenant)
    # Plan at 02:00. Two minutes of clock skew is allowed, an hour is not.
    cid = engine.append_evidence(Evidence(
        tenant, "alice", "user", "chat", "I cancelled my meeting with Alex.",
        created_at=datetime(2026, 11, 11, 1, recorded, tzinfo=UTC), trust_tier=1,
        metadata={"timezone": "America/Los_Angeles", "mentioned_at": "2026-11-11T02:01:00Z"},
    ))
    preview = preview_direct_user_memory(engine, tenant, cid)
    assert preview["cancelled_intention_ids"] == ([pending.intention_id] if applies else [])
    assert preview == preview_direct_user_memory(engine, tenant, cid)
    assert engine.list_intentions(tenant) == [pending] and pending.evidence_ids == [plan]
    result = project_direct_user_memory(engine, tenant, cid)
    assert result["assertion_ids"] == [a["id"] for a in preview["assertions"]]
    assert engine.list_intentions(tenant)[0].status == ("cancelled" if applies else "scheduled")


def test_temporal_parser_rejects_timezone_and_dst_ambiguity():
    observed = datetime(2026, 10, 31, 20, tzinfo=UTC)
    assert resolve_commitment_time("tomorrow", observed)["reason"] == "timezone_required"
    assert resolve_commitment_time("2026-11-01 at 1:30am", observed, "America/Los_Angeles")["reason"] == "daylight_saving_transition"
    assert resolve_commitment_time("2026-03-08 at 2:30am", observed, "America/Los_Angeles")["reason"] == "daylight_saving_transition"
    assert resolve_commitment_time("tomorrow at 3", observed, "America/Los_Angeles")["reason"] == "meridiem_required"


@pytest.mark.parametrize("wording", [
    "on 19/12/2026", "on 12/19/2026", "on 19.12.2026", "on 2026/12/19", "on 2026年12月19日",
])
def test_reminder_keeps_the_numeric_date_quote_and_local_clock(wording):
    event = resolve_commitment_time(f"{wording} at 2pm", datetime(2026, 11, 15, tzinfo=UTC), "America/Los_Angeles")
    assert event["wording"] == f"{wording} at 2pm"
    assert event["start"] == "2026-12-19T22:00:00+00:00"


def test_numeric_reminders_do_not_guess_or_cancel_on_ambiguous_dates(engine, tenant):
    text = "Remind me on 19/12/2026 at 2pm to meet Iris."
    _, scheduled = capture(engine, tenant, text)
    [item] = engine.list_intentions(tenant)
    assert scheduled["intention_ids"] == [item.intention_id] and item.action["text"] == "meet Iris"
    assert item.due_at == datetime(2026, 12, 19, 22, tzinfo=UTC)
    assert item.action["source_spans"][0]["quote"] == text
    _, ambiguous = capture(engine, tenant, "I plan to call Sam on 02/03/2027 at noon.", hour=1)
    assert ambiguous["unresolved"][0]["reason"] == "ambiguous_numeric_date"
    _, unclear = capture(engine, tenant, "I cancelled my meeting with Iris on 02/03/2027.", hour=2)
    assert unclear["unresolved"] and engine.list_intentions(tenant) == [item]
    capture(engine, tenant, "I cancelled my meeting with Iris on 12/19/2026.", hour=3)
    assert engine.list_intentions(tenant)[0].status == "cancelled"


@pytest.mark.parametrize("words", [
    "1. Report for November.\n4. Archive", "Releases in May. 2 tests remain.",
    "Totals for Dec.\n29 other tickets", "Build 2024.11.07", "v1.2.2026.3",
])
def test_month_and_version_labels_are_not_event_dates(words):
    event = resolve_commitment_time(words, datetime(2026, 1, 1, tzinfo=UTC), "UTC")
    assert event["status"] == "unknown"


@pytest.mark.parametrize("phrase", ["Feb. 29, 2028", "the 29th of February, 2028", "February 29,2028"])
def test_named_day_reminder_keeps_the_exact_words(engine, tenant, phrase):
    text = f"I plan to meet Iris on {phrase} at 2pm."
    cid, _ = capture(engine, tenant, text + " I work at Acme.")
    [item] = engine.list_intentions(tenant)
    assert item.due_at == datetime(2028, 2, 29, 22, tzinfo=UTC)
    assert item.action["text"] == "meet Iris"
    assert item.action["source_spans"] == [{"quote": text, "cid": cid, "start": 0, "end": len(text)}]


@pytest.mark.parametrize("phrase", ["tomorrow", "next Saturday", "in 1 hour", "in " + "9" * 5000 + " days"],
                         ids=["day", "weekday", "hour", "long"])
def test_calendar_limit_cannot_create_a_reminder_at_another_time(phrase):
    event = resolve_commitment_time(phrase, datetime.max.replace(tzinfo=UTC), "UTC")
    assert event["status"] == "ambiguous" and "start" not in event


@pytest.mark.parametrize("label", ["15th Street", "125 Lake", "5PMish", "Noonlight Deli"])
def test_time_word_prefix_is_part_of_the_place(engine, tenant, label):
    text = f"I will meet Iris tomorrow at {label}."
    cid, _ = capture(engine, tenant, text)
    [item] = engine.list_intentions(tenant)
    assert item.trigger_type == "time_window"
    assert item.action["text"].split() == f"meet Iris at {label}".split()
    assert item.action["event_time"]["wording"] == "tomorrow"
    assert item.action["source_spans"] == [{"quote": text, "cid": cid, "start": 0, "end": len(text)}]


@pytest.mark.parametrize("words,due", [
    ("at 5:30pm tomorrow", datetime(2026, 11, 12, 1, 30, tzinfo=UTC)),
    ("at noon on 2026-11-17", datetime(2026, 11, 17, 20, tzinfo=UTC)),
    ("on 2026-11-17 at noon", datetime(2026, 11, 17, 20, tzinfo=UTC)),
    ("in   two  hours", datetime(2026, 11, 11, 3, tzinfo=UTC)),
    ("in twenty-one minutes", datetime(2026, 11, 11, 1, 21, tzinfo=UTC)),
])
def test_public_time_and_stored_plan_agree(engine, tenant, words, due):
    text = f"I will call Iris {words}."
    event = resolve_commitment_time(text, datetime(2026, 11, 11, 1, tzinfo=UTC), "America/Los_Angeles")
    assert event["status"] == "resolved" and event["start"] == due.isoformat()
    assert event["wording"] == words
    capture(engine, tenant, text)
    [item] = engine.list_intentions(tenant)
    assert item.due_at == due and item.action["event_time"] == event
    assert item.action["text"] == "call Iris"


@pytest.mark.parametrize("words", [
    "tomorrow or next Friday", "at 5pm on 2026-11-17 at 4pm",
    "on 11/17/2026 or 11/18/2026", "at noon or at 8pm", "at noon or tomorrow",
])
def test_unresolved_choices_never_return_a_schedulable_instant(engine, tenant, words):
    text = f"I plan to call Iris {words}."
    event = resolve_commitment_time(text, datetime(2026, 11, 11, 1, tzinfo=UTC), "America/Los_Angeles")
    assert event["status"] == "ambiguous" and event["reason"] == "multiple_event_dates"
    assert not {"start", "end", "date"}.intersection(event)
    _, result = capture(engine, tenant, text)
    assert result["unresolved"][0]["reason"] == event["reason"]
    assert engine.list_intentions(tenant) == []
    [row] = [r for r in rows(engine, tenant) if r["predicate"] == "commitment_state"]
    assert row["calibration"]["event_time"] == event


def test_uncertain_action_not_reactivated_by_named_month(engine, tenant):
    capture(engine, tenant, "I will maybe meet Iris on 17 May 2027.")
    assert engine.list_intentions(tenant) == []
    capture(engine, tenant, "I will meet Iris on 17 May 2027.", hour=1)
    [item] = engine.list_intentions(tenant)
    assert item.action["text"] == "meet Iris"


@pytest.mark.parametrize("timing", [
    "to 2026-11-20, at 4pm",
    "from 2026-11-17, at 3pm to 2026-11-20, at 4pm",
    "from 2026-11-17 at 3pm to 2026-11-20 at 4pm",
])
def test_reschedule_keeps_each_clock_with_its_date(engine, tenant, timing):
    original, _ = capture(engine, tenant, "I will meet Iris on 2026-11-17 at 3pm.")
    revised, report = capture(engine, tenant, f"I rescheduled my meeting with Iris {timing}.", hour=1)
    assert not report["unresolved"]
    by_cid = {item.evidence_ids[0]: item for item in engine.list_intentions(tenant)}
    assert by_cid[original].status == "cancelled"
    assert by_cid[revised].status == "scheduled"
    assert by_cid[revised].due_at == datetime(2026, 11, 21, tzinfo=UTC)


def test_competing_replacements_do_not_cancel_a_valid_plan(engine, tenant):
    capture(engine, tenant, "I will meet Iris on 2026-11-17.")
    before = deepcopy(engine.list_intentions(tenant))
    _, result = capture(engine, tenant, "I rescheduled my meeting with Iris from 2026-11-17 to 2026-11-20, 2026-11-22.", hour=1)
    assert result["unresolved"] and not result["intention_ids"]
    assert engine.list_intentions(tenant) == before


@pytest.mark.parametrize("timing", ["at 4pm in the lobby tomorrow", "tomorrow in the lobby at 4pm"])
def test_location_between_clock_and_day_keeps_both(engine, tenant, timing):
    text = f"I will meet Iris {timing}."
    event = resolve_commitment_time(text, datetime(2026, 11, 11, 1, tzinfo=UTC), "America/Los_Angeles")
    assert event["start"] == "2026-11-12T00:00:00+00:00"
    capture(engine, tenant, text)
    [item] = engine.list_intentions(tenant)
    assert item.action["event_time"] == event
    assert item.action["text"].split() == "meet Iris in the lobby".split()


def test_date_specific_cancellation_and_from_to_reschedule(engine, tenant):
    capture(engine, tenant, "I plan to meet Alex tomorrow.")
    capture(engine, tenant, "I plan to meet Alex on 2026-11-17.", hour=1)
    _, result = capture(engine, tenant, "I rescheduled my meeting with Alex from 2026-11-17 to 2026-11-20.", hour=2)
    assert result["unresolved"] == []
    active = [item for item in engine.list_intentions(tenant) if item.status == "scheduled"]
    assert {item.action["event_time"]["date"] for item in active} == {"2026-11-11", "2026-11-20"}
    cid, result = capture(engine, tenant, "I cancelled my meeting with Alex on 2026-11-20.", hour=3)
    assert result["unresolved"] == []
    assert [item.action["event_time"]["date"] for item in engine.list_intentions(tenant) if item.status == "scheduled"] == ["2026-11-11"]
    preview = preview_direct_user_memory(engine, tenant, cid)
    assert preview["assertions"][0]["calibration"]["commitment_state"] == "cancelled"
    assert len(preview["cancelled_intention_ids"]) == 1
    assert preview == preview_direct_user_memory(engine, tenant, cid)


def test_backfill_is_bounded_private_and_preserves_manual_corrections(engine, tenant):
    import importlib.util
    import json
    from pathlib import Path
    from types import SimpleNamespace
    from uuid import NAMESPACE_URL, uuid5
    from mnemosyne.models import Assertion

    path = Path(__file__).parents[1] / "integrations" / "codex" / "backfill.py"
    spec = importlib.util.spec_from_file_location("semantic_backfill_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = Evidence(tenant_id=tenant, user_id="alice", actor="user", source_type="chat", content="I live in Paris.", trust_tier=1)
    cid = engine.append_evidence(source)
    legacy_id = str(uuid5(NAMESPACE_URL, json.dumps(["direct-user-assertion", tenant, "alice", "main", cid, "user", "residence", "Paris", {}], sort_keys=True)))
    engine.upsert_assertion(Assertion(tenant_id=tenant, user_id="alice", subject="user", predicate="residence", object="Paris",
                                    id=legacy_id, status="active", source_evidence_cids=[cid], trust_tier=1,
                                    calibration={"source_quote": source.content, "projection_kind": "direct_user", "projection_version": 2}))
    engine.append_evidence(Evidence(tenant_id=tenant, user_id="alice", actor="user", source_type="chat", content="My server is SecretImported.", trust_tier=1, metadata={"imported": True}))
    raw_before = engine.get_evidence(tenant, cid).to_dict()
    snapshot = deepcopy(engine.export_tenant(tenant))
    dry = module.run_backfill(SimpleNamespace(engine=engine), tenant, "alice", limit=1)
    assert dry["mode"] == "dry_run"
    assert dry["processed"] == 1
    assert "Paris" not in json.dumps(dry)
    assert "SecretImported" not in json.dumps(dry)
    assert engine.export_tenant(tenant) == snapshot
    apply = module.run_backfill(SimpleNamespace(engine=engine), tenant, "alice", limit=1, apply=True)
    assert apply["sources"][0]["retired_assertion_ids"] == [legacy_id]
    fact = next(r for r in rows(engine, tenant) if r["id"] == legacy_id)
    assert fact["status"] == "active"
    assert fact["calibration"]["projection_version"] == 3
    assert engine.get_evidence(tenant, cid).to_dict() == raw_before
    exhausted = module.run_backfill(SimpleNamespace(engine=engine), tenant, "alice", cursor=apply["next_cursor"])
    assert exhausted["processed"] == 0


def test_proposer_skips_operational_chatter_and_has_a_whole_clause_budget(engine, tenant):
    import json
    calls = []
    def propose(payload):
        calls.append(payload)
        return {"claims": []}
    capture(engine, tenant, "Please fully implement the memory changes. " + "Run the complete implementation carefully. " * 1000, proposer=propose)
    assert calls == []
    capture(engine, tenant, " ".join(f"Our API authenticates request{i}." for i in range(100)), proposer=propose)
    assert len(calls) == 1
    assert len(calls[0]["clauses"]) <= 16
    assert len(json.dumps(calls[0], ensure_ascii=False).encode()) <= 16384
    assert all(span["quote"].endswith(".") for span in calls[0]["clauses"])


def test_terse_future_commitment_preserves_day_precision(engine, tenant):
    capture(engine, tenant, "Meet Alex tomorrow.")
    [intention] = engine.list_intentions(tenant)
    assert intention.action["event_time"]["date"] == "2026-11-11"
    assert intention.action["event_time"]["precision"] == "day"

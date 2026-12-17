"""Erasure, repair and pasted text: what older releases left behind stays gone.

Every name, place and date here is fictional.
"""
from __future__ import annotations

import hashlib
import json

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.observations import Observation, ProofQuote
from mnemosyne.sqlite_engine import SqliteEngine

TENANT, USER = "t", "wren"


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    return LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "store")


def _turn(engine, content, **fields):
    return engine.append_evidence(Evidence(
        tenant_id=TENANT, user_id=USER, actor="user", source_type="learning_turn", content=content, trust_tier=1,
        access_policy={"tenant": TENANT, "allow_principals": [USER]}, **fields,
    ))


def _observe(engine, subject, topic, quote, *cids):
    """Store an observation whose proof quote is ``quote`` in each source."""
    quotes = []
    for cid in cids:
        start = engine.get_evidence(TENANT, cid).content.index(quote)
        quotes.append(ProofQuote(cid=cid, quote=quote, start=start, end=start + len(quote),
                                 sha256=hashlib.sha256(quote.encode()).hexdigest()))
    return engine.observation_upsert(Observation(
        tenant_id=TENANT, user_id=USER, subject=subject, topic=topic, content=quote,
        proof_quotes=quotes, source_evidence_cids=list(cids), independent_source_count=len(cids),
    ))


def _stored_observation(engine, observation_id):
    """The row as stored, without the read-time custody check."""
    return engine.observation_get(TENANT, observation_id, validate_custody=False)


# --- 1. erasure retracts derived observations at erase time ----------------------------


def test_forget_retracts_and_wipes_observations_that_cite_the_erased_turn(engine):
    erased_cid = _turn(engine, "My landlord is Tavish Ondrak.")
    kept_cid = _turn(engine, "My bakery is in Eldermoor.")
    erased_obs = _observe(engine, "landlord", "is", "My landlord is Tavish Ondrak", erased_cid)
    kept_obs = _observe(engine, "bakery", "is-in", "My bakery is in Eldermoor", kept_cid)

    result = engine.forget(TENANT, erased_cid)

    assert result["propagated"]["retracted_observations"] == [erased_obs]
    row = _stored_observation(engine, erased_obs)
    assert row.status == "retracted"
    assert (row.subject, row.topic, row.content) == ("[erased]", "erased", "[erased]")
    assert row.proof_quotes == [] and row.source_evidence_cids == [] and row.contradiction_history == []
    assert engine.observation_list(TENANT, user_id=USER, status="active") != []
    assert [obs.observation_id for obs in engine.observation_list(TENANT, user_id=USER, status="active")] == [kept_obs]
    assert _stored_observation(engine, kept_obs).content == "My bakery is in Eldermoor"
    # No copy of the erased sentence is left anywhere in an export, audit trail included.
    assert "Tavish" not in json.dumps(engine.export_tenant(TENANT)) and "landlord" not in json.dumps(
        engine.export_tenant(TENANT))


def test_forget_retracts_an_observation_when_only_one_of_its_sources_is_erased(engine):
    first = _turn(engine, "My landlord is Tavish Ondrak.", session_id="s1")
    second = _turn(engine, "As I said, My landlord is Tavish Ondrak.", session_id="s2")
    obs = _observe(engine, "landlord", "is", "My landlord is Tavish Ondrak", first, second)

    engine.forget(TENANT, first)

    row = _stored_observation(engine, obs)
    assert row.status == "retracted" and row.content == "[erased]" and row.proof_quotes == []


# --- 3. pasted blocks are lower-trust evidence, never first-person memory ---------------

PASTED = (
    '<pasted_content id="a1f3">\nQuarterly report\nHalcyon uses PostgreSQL. My manager is Mirela Voss.\n'
    '</pasted_content id="a1f3">'
)


def _rows(engine, collection):
    return [row for row in engine.export_tenant(TENANT).get(collection, []) if row.get("branch", "main") == "main"]


def _consolidate(engine, runtime, tmp_path):
    """Run the host's consolidation jobs, which is where observations form."""
    from datetime import UTC, datetime

    from mnemosyne.consolidation import enqueue_host_consolidation
    from mnemosyne.jobs import RuntimeJobHandlers
    from mnemosyne.queue import InProcessQueue, QueueWorker

    queue = InProcessQueue()
    enqueue_host_consolidation(engine, queue, tenant_id=TENANT, user_id=USER, runtime=runtime,
                               checkpoint_path=tmp_path / "watermark.json", sleep_turn_threshold=1,
                               now=datetime.now(UTC))
    worker = QueueWorker(queue, RuntimeJobHandlers(engine, queue, gate_cases=[]).handlers())
    while worker.run_once() is not None:
        pass


def test_split_pasted_content():
    from mnemosyne.host_envelopes import own_words, split_pasted_content

    assert split_pasted_content("Plain words.") == ("Plain words.", [])
    own, blocks = split_pasted_content(PASTED + "\n\nSummarise this.")
    assert own == "Summarise this."
    assert blocks == ["Quarterly report\nHalcyon uses PostgreSQL. My manager is Mirela Voss."]
    assert split_pasted_content('Read this: <pasted_content id="b2">cut off by the host') == (
        "Read this:", ["cut off by the host"])
    assert own_words("<system-reminder>Context.</system-reminder>\n" + PASTED + "\nThanks.") == "Thanks."


def test_pasted_block_is_stored_as_lower_trust_evidence_and_forms_no_first_person_memory(engine, tmp_path):
    from mnemosyne.experience.runtime import LearningRuntime

    runtime = LearningRuntime(engine)
    runtime.observe_turn(TENANT, USER, "s1", PASTED + "\nSummarise this report. My dog is called Biscuit.", "Here it is.")
    runtime.observe_turn(TENANT, USER, "s2", "Kestrel uses PostgreSQL.", "Noted.")

    typed = [row for row in _rows(engine, "evidence") if row["actor"] == "user"]
    assert sorted(row["content"] for row in typed) == [
        "Kestrel uses PostgreSQL.", "Summarise this report. My dog is called Biscuit."]
    [pasted] = [row for row in _rows(engine, "evidence") if row["source_type"] == "pasted_content"]
    assert pasted["actor"] == "external" and pasted["trust_tier"] == 4
    assert pasted["content"] == "Quarterly report\nHalcyon uses PostgreSQL. My manager is Mirela Voss."
    message_cid = next(row["cid"] for row in typed if "Biscuit" in row["content"])
    assert pasted["metadata"]["source_evidence_cid"] == message_cid

    _consolidate(engine, runtime, tmp_path)
    derived = json.dumps([_rows(engine, name) for name in ("assertions", "relations", "observations", "preferences")])
    assert "Mirela" not in derived and "Halcyon" not in derived and "halcyon" not in derived
    # The typed sentence still forms memory, so the check above is not vacuous.
    assert engine.observation_list(TENANT, user_id=USER, subject="kestrel", status="active")

    # Forgetting the message erases the paste it carried.
    engine.forget(TENANT, message_cid)
    assert engine.get_evidence(TENANT, pasted["cid"]) is None


def test_a_prompt_that_is_only_a_paste_stores_no_user_statement(engine):
    from mnemosyne.experience.runtime import LearningRuntime

    LearningRuntime(engine).observe_turn(TENANT, USER, "s1", PASTED, "This is a quarterly report.")
    assert [row for row in _rows(engine, "evidence") if row["actor"] == "user"] == []
    [pasted] = [row for row in _rows(engine, "evidence") if row["source_type"] == "pasted_content"]
    assert "source_evidence_cid" not in pasted["metadata"]
    assert _rows(engine, "assertions") == []


def test_clause_extraction_skips_a_paste_stored_inside_a_user_turn():
    from mnemosyne.memory_formation import direct_user_clauses

    assert direct_user_clauses(PASTED + "\nMy dog is called Biscuit.") == ["My dog is called Biscuit."]


# --- 2. repair removes what older releases left behind -----------------------------------

REMINDER = "<system-reminder>\nFixture notice: My dentist is Dr Ilse Brandt.\n" + "Workspace rules. " * 250 + "</system-reminder>"


def _legacy_observation(engine, subject, quote, cid):
    """An observation as an older release formed it from host or pasted text."""
    return _observe(engine, subject, "is", quote, cid)


def test_memory_repair_retracts_leftover_observations_and_cleans_mixed_turns(tmp_path):
    from datetime import UTC, datetime

    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.memory_repair import apply_memory_repair, plan_memory_repair

    engine = SqliteEngine(tmp_path / "store")
    said_at = datetime(2031, 3, 4, 9, 30, tzinfo=UTC)
    # Stored by an older release: the host's reminder in front of what the person typed.
    mixed_cid = _turn(engine, REMINDER + "\n\n\nMy sister is Odalys Ferrant and I live in Eldermoor.",
                      session_id="s1", created_at=said_at, metadata={"reality_class": "grounded", "workspace": "/work/atlas"})
    pasted_cid = _turn(engine, PASTED + "\nSummarise this report.", session_id="s2")
    plain_cid = _turn(engine, "My bakery opens at dawn.\n\n\nIt is on Quill Street.", session_id="s3")
    gone_cid = _turn(engine, "My landlord is Tavish Ondrak.", session_id="s4")

    from_reminder = _legacy_observation(engine, "dentist", "My dentist is Dr Ilse Brandt", mixed_cid)
    from_paste = _legacy_observation(engine, "manager", "My manager is Mirela Voss", pasted_cid)
    from_person = _legacy_observation(engine, "bakery", "My bakery opens at dawn", plain_cid)
    orphan = _legacy_observation(engine, "landlord", "My landlord is Tavish Ondrak", gone_cid)
    with engine._lock:  # an older release erased the turn and left its observation active
        conn = engine._connect(TENANT)
        with conn:
            conn.execute("UPDATE evidence SET content = '', erased = 1 WHERE cid = ?", (gone_cid,))

    before = json.dumps(engine.export_tenant(TENANT), sort_keys=True)
    plan = plan_memory_repair(engine, TENANT)
    assert (plan["orphaned_observations"], plan["host_text_observations"], plan["mixed_user_turns"]) == (1, 2, 2)
    assert plan["host_envelope_user_turns"] == 0
    assert json.dumps(engine.export_tenant(TENANT), sort_keys=True) == before, "the plan is a dry run"

    report = apply_memory_repair(engine, TENANT)
    assert report["ok"], report
    assert report["retracted_observations"] == 3

    for observation_id in (from_reminder, from_paste, orphan):
        row = _stored_observation(engine, observation_id)
        assert (row.status, row.content, row.proof_quotes) == ("retracted", "[erased]", [])
    assert _stored_observation(engine, from_person).status == "active"
    assert engine.get_evidence(TENANT, plain_cid).content == "My bakery opens at dawn.\n\n\nIt is on Quill Street."

    # The mixed turn is stored again as only the person's words, at its original time.
    assert engine.get_evidence(TENANT, mixed_cid) is None and engine.get_evidence(TENANT, pasted_cid) is None
    rewritten = {row["erased"]: row["stored"] for row in report["rewritten_turns"]}
    assert set(rewritten) == {mixed_cid, pasted_cid}
    clean = engine.get_evidence(TENANT, rewritten[mixed_cid])
    assert clean.content == "My sister is Odalys Ferrant and I live in Eldermoor."
    assert clean.created_at == said_at and clean.session_id == "s1" and clean.trust_tier == 1
    assert clean.metadata["workspace"] == "/work/atlas"
    everything = json.dumps(engine.export_tenant(TENANT))
    assert "Ilse Brandt" not in everything and "Workspace rules" not in everything
    # Beliefs form again from the clean text, and it is still found.
    assert any("Eldermoor" in row["object"] for row in _rows(engine, "assertions") if row["status"] == "active")
    hits = engine.retrieve("Where does Wren live?", tenant_id=TENANT, filt={"tenant": TENANT, "user_id": USER})
    assert any("Eldermoor" in hit.text for hit in hits.hits)

    # The turn that carried a paste keeps the person's words; the paste is lower-trust evidence.
    assert engine.get_evidence(TENANT, rewritten[pasted_cid]).content == "Summarise this report."
    [paste] = [row for row in _rows(engine, "evidence") if row["source_type"] == "pasted_content"]
    assert (paste["actor"], paste["trust_tier"]) == ("external", 4) and "Mirela Voss" in paste["content"]
    assert paste["metadata"]["source_evidence_cid"] == rewritten[pasted_cid]

    again = plan_memory_repair(engine, TENANT)
    assert (again["orphaned_observations"], again["host_text_observations"], again["mixed_user_turns"]) == (0, 0, 0)
    # A later consolidation forms observations from the clean turns only.
    _consolidate(engine, LearningRuntime(engine), tmp_path)
    assert plan_memory_repair(engine, TENANT)["host_text_observations"] == 0
    formed = " ".join(obs.content for obs in engine.observation_list(TENANT, user_id=USER, status="active"))
    assert "Odalys Ferrant" in formed and "Mirela" not in formed and "Ilse Brandt" not in formed


def test_memory_repair_keeps_an_observation_the_person_also_stated(tmp_path):
    from mnemosyne.memory_repair import plan_memory_repair

    engine = SqliteEngine(tmp_path / "store")
    notice_cid = _turn(engine, REMINDER + "\nThanks.", session_id="s1")
    typed_cid = _turn(engine, "As it happens, My dentist is Dr Ilse Brandt.", session_id="s2")
    only_notice = _legacy_observation(engine, "dentist", "My dentist is Dr Ilse Brandt", notice_cid)
    _observe(engine, "dentist-stated", "is", "My dentist is Dr Ilse Brandt", notice_cid, typed_cid)
    plan = plan_memory_repair(engine, TENANT)
    assert plan["_targets"]["host_text_observation_ids"] == [only_notice]


def test_memory_repair_keeps_a_restricted_turns_protections_on_its_paste(tmp_path):
    from mnemosyne.memory_repair import apply_memory_repair

    engine = SqliteEngine(tmp_path / "store")
    policy = {"tenant": TENANT, "allow_principals": [USER], "require_capabilities": ["finance"]}
    engine.append_evidence(Evidence(
        tenant_id=TENANT, user_id=USER, actor="user", source_type="learning_turn", trust_tier=1, sensitivity=2,
        content=PASTED + "\nSummarise this report.", session_id="s1", access_policy=policy, capability_tags=["finance"],
    ))
    assert apply_memory_repair(engine, TENANT)["ok"]
    rows = {row["source_type"]: row for row in _rows(engine, "evidence") if not row.get("erased")}
    for kind in ("learning_turn", "pasted_content"):
        assert rows[kind]["sensitivity"] == 2 and rows[kind]["capability_tags"] == ["finance"]
        assert rows[kind]["access_policy"]["require_capabilities"] == ["finance"]


def test_the_same_paste_in_two_messages_is_erased_only_with_its_own_message(engine):
    from mnemosyne.experience.runtime import LearningRuntime

    runtime = LearningRuntime(engine)
    runtime.observe_turn(TENANT, USER, "s1", PASTED + "\nSummarise this report.", "Here it is.")
    runtime.observe_turn(TENANT, USER, "s1", PASTED + "\nNow list its risks.", "Here they are.")
    pastes = {row["metadata"]["source_evidence_cid"]: row["cid"]
              for row in _rows(engine, "evidence") if row["source_type"] == "pasted_content"}
    first, second = (next(row["cid"] for row in _rows(engine, "evidence") if words in row["content"])
                     for words in ("Summarise this report.", "Now list its risks."))
    assert set(pastes) == {first, second} and pastes[first] != pastes[second]

    engine.forget(TENANT, first)
    assert engine.get_evidence(TENANT, pastes[first]) is None
    assert "Mirela Voss" in engine.get_evidence(TENANT, pastes[second]).content
    # Pasting it again after that is stored again, not blocked as a replay of the erased row.
    runtime.observe_turn(TENANT, USER, "s1", PASTED + "\nOne more look at this.", "Sure.")
    assert sum(row["source_type"] == "pasted_content" and not row.get("erased")
               for row in _rows(engine, "evidence")) == 2


def test_observe_turn_keeps_a_captured_turns_restrictions_when_it_splits_it(engine):
    from mnemosyne.experience.runtime import LearningRuntime

    raw = "<system-reminder>Context.</system-reminder>\n" + PASTED + "\nSummarise this report."
    policy = {"tenant": TENANT, "allow_principals": [USER], "require_capabilities": ["finance"]}
    captured = engine.append_evidence(Evidence(
        tenant_id=TENANT, user_id=USER, actor="user", source_type="chat", content=raw, session_id="s1",
        trust_tier=1, sensitivity=2, access_policy=policy, capability_tags=["finance"],
    ))
    LearningRuntime(engine).observe_turn(TENANT, USER, "s1", raw, "Here it is.", source_cids=[captured])

    rows = {row["actor"]: row for row in _rows(engine, "evidence") if row["cid"] != captured}
    assert rows["user"]["content"] == "Summarise this report."
    assert rows["external"]["source_type"] == "pasted_content"
    for kind in ("user", "external"):
        assert rows[kind]["sensitivity"] == 2 and rows[kind]["capability_tags"] == ["finance"]
        assert rows[kind]["access_policy"]["require_capabilities"] == ["finance"]


def test_observe_turn_does_not_promote_an_imported_low_trust_turn_by_cleaning_it(engine):
    from mnemosyne.experience.runtime import LearningRuntime

    raw = "<system-reminder>Context.</system-reminder>\n" + PASTED + "\nI live in Eldermoor."
    captured = engine.append_evidence(Evidence(
        tenant_id=TENANT, user_id=USER, actor="user", source_type="chat", content=raw, session_id="s1",
        trust_tier=4, metadata={"imported": True},
    ))
    LearningRuntime(engine).observe_turn(TENANT, USER, "s1", raw, "Noted.", source_cids=[captured])

    rows = {row["actor"]: row for row in _rows(engine, "evidence") if row["cid"] != captured}
    assert rows["user"]["content"] == "I live in Eldermoor."
    assert rows["user"]["trust_tier"] == 4 and rows["user"]["metadata"]["imported"] is True
    assert rows["external"]["trust_tier"] == 4
    assert _rows(engine, "assertions") == []


def _commitments(engine):
    return {(row["object"], row["status"]) for row in _rows(engine, "assertions") if row["predicate"] == "commitment_state"}


def _reminders(engine):
    return sorted(item.status for item in engine.list_intentions(TENANT))


def test_memory_repair_does_not_revive_a_commitment_the_person_cancelled(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.memory_formation import project_direct_user_memory
    from mnemosyne.memory_repair import apply_memory_repair

    engine = SqliteEngine(tmp_path / "store")
    earlier = datetime.now(UTC) - timedelta(days=3)
    for session, plan in (("s1", "I plan to meet Tavish on 2031-12-20."), ("s2", "I plan to visit Eldermoor on 2031-11-05.")):
        cid = _turn(engine, PASTED + "\n" + plan, session_id=session, created_at=earlier,
                    metadata={"reality_class": "grounded", "timezone": "UTC"})
        project_direct_user_memory(engine, TENANT, cid, timezone="UTC")  # as the older release formed it
    LearningRuntime(engine).observe_turn(TENANT, USER, "s3", "I cancelled my meeting with Tavish on 2031-12-20.", "Ok.")
    commitments, reminders = _commitments(engine), _reminders(engine)
    assert ("pending: meet Tavish (2031-12-20)", "superseded") in commitments
    assert ("pending: visit Eldermoor (2031-11-05)", "active") in commitments
    assert reminders == ["cancelled", "scheduled"]

    read = engine.list_intentions
    sizes = []

    def measured(tenant_id, *, _identifier=None, **kwargs):
        rows = read(tenant_id, _identifier=_identifier, **kwargs)
        sizes.append(len(rows))
        return rows

    with monkeypatch.context() as patch:
        patch.setattr(engine, "list_intentions", measured)
        report = apply_memory_repair(engine, TENANT)
    assert report["ok"] and len(report["rewritten_turns"]) == 2
    # Same beliefs and reminders as before: the cancelled meeting stays cancelled, the visit stays pending.
    assert _commitments(engine) == commitments
    assert _reminders(engine) == reminders
    assert max(sizes, default=0) <= 1  # Only the reminder belonging to each turn.


@pytest.mark.parametrize("typed", ["I live in Eldermoor.", ""], ids=["words-and-paste", "paste-only"])
def test_forgetting_a_captured_turn_erases_what_observe_turn_split_from_it(engine, typed):
    from mnemosyne.experience.runtime import LearningRuntime

    raw = "<system-reminder>Context.</system-reminder>\n" + PASTED + ("\n" + typed if typed else "")
    captured = engine.append_evidence(Evidence(
        tenant_id=TENANT, user_id=USER, actor="user", source_type="chat", content=raw, session_id="s1", trust_tier=1,
    ))
    LearningRuntime(engine).observe_turn(TENANT, USER, "s1", raw, "Noted.", source_cids=[captured])
    split = [row["cid"] for row in _rows(engine, "evidence") if row["actor"] in {"user", "external"} and row["cid"] != captured]
    assert len(split) == (2 if typed else 1)
    if typed:
        assert any(row["object"] == "Eldermoor" and row["status"] == "active" for row in _rows(engine, "assertions"))

    engine.forget(TENANT, captured)

    assert all(engine.get_evidence(TENANT, cid) is None for cid in split)
    assert not any(row["status"] == "active" for row in _rows(engine, "assertions"))
    assert "Eldermoor" not in json.dumps(_rows(engine, "assertions")) and "Mirela" not in json.dumps(_rows(engine, "evidence"))


@pytest.mark.parametrize("tag", ["ci-monitor-event", "side-sessions-event"])
def test_app_reports_about_pull_requests_and_side_sessions_are_host_envelopes(engine, tag):
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.host_envelopes import is_host_envelope_only, strip_host_envelopes

    report = f'<{tag}>"Auto-fix" is watching a pull request. A genuine event is only ever its own message.</{tag}>'
    assert is_host_envelope_only(report)
    assert strip_host_envelopes(report + "\nYes, add them") == "Yes, add them"
    LearningRuntime(engine).observe_turn(TENANT, USER, "s1", report, "Fixed and pushed.")
    assert [row for row in _rows(engine, "evidence") if row["actor"] == "user"] == []


def _api_proposer(payload):
    span = payload["clauses"][0]
    return {"claims": [{"span": span, "subject": "API", "predicate": "authenticates_with", "object": "signed tokens",
                        "subject_quote": "Our API", "predicate_quote": "authenticates requests using",
                        "object_quote": "signed tokens", "epistemic_class": "inferred_proposal"}]}


def _api_reviewer(payload):
    return {"entailed": True, "preserves_negation": True, "preserves_time": True, "preserves_attribution": True,
            "no_added_detail": True, "support_spans": payload["source_spans"], "reason": "Stated outright."}


def test_memory_repair_keeps_a_belief_a_semantic_provider_formed(tmp_path):
    from mnemosyne.memory_formation import project_direct_user_memory
    from mnemosyne.memory_repair import apply_memory_repair

    engine = SqliteEngine(tmp_path / "store")
    old = _turn(engine, PASTED + "\nOur API authenticates requests using signed tokens.", session_id="s1",
                metadata={"reality_class": "grounded"})
    project_direct_user_memory(engine, TENANT, old, semantic_proposer=_api_proposer, semantic_reviewer=_api_reviewer)
    belief = ("API", "authenticates_with", "signed tokens", "active")
    assert belief in {(r["subject"], r["predicate"], r["object"], r["status"]) for r in _rows(engine, "assertions")}

    report = apply_memory_repair(engine, TENANT)  # this process has no semantic provider configured
    assert report["ok"], report
    [turn] = report["rewritten_turns"]
    [kept] = [r for r in _rows(engine, "assertions") if (r["subject"], r["predicate"], r["object"], r["status"]) == belief]
    assert turn["carried_beliefs"] == [kept["id"]] and kept["source_evidence_cids"] == [turn["stored"]]
    [edge] = [r for r in _rows(engine, "relations") if (r["source"], r["predicate"], r["target"]) == belief[:3]]
    assert edge["source_evidence_cids"] == [turn["stored"]]
    clean = engine.get_evidence(TENANT, turn["stored"]).content
    for span in kept["calibration"]["source_spans"]:
        assert span["cid"] == turn["stored"] and clean[span["start"]:span["end"]] == span["quote"]
    assert old not in json.dumps(kept)


def test_memory_repair_resolves_relative_dates_in_the_turns_own_time_zone(tmp_path):
    from datetime import UTC, datetime

    from mnemosyne.memory_formation import project_direct_user_memory
    from mnemosyne.memory_repair import apply_memory_repair

    engine = SqliteEngine(tmp_path / "store")
    old = _turn(engine, PASTED + "\nI plan to meet Tavish tomorrow.", session_id="s1",
                created_at=datetime(2031, 3, 4, 18, 0, tzinfo=UTC),
                metadata={"reality_class": "grounded", "source_timezone": "America/Los_Angeles"})
    project_direct_user_memory(engine, TENANT, old, timezone="America/Los_Angeles")
    before = _commitments(engine)
    assert before and not any("tomorrow" in text for text, _ in before), before

    assert apply_memory_repair(engine, TENANT)["ok"]
    assert _commitments(engine) == before


def test_markup_inside_a_paste_cannot_swallow_the_words_around_it(engine):
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.host_envelopes import split_turn

    raw = "<pasted_content>Example markup: <system-reminder>\n</pasted_content>\nI live in Eldermoor."
    assert split_turn(raw) == ("I live in Eldermoor.", ["Example markup: <system-reminder>"])
    # A pasted_content tag that a host envelope only mentions is host text, not a paste.
    mention = "<system-reminder>Text inside <pasted_content> tags was pasted.</system-reminder>\nI live in Eldermoor."
    assert split_turn(mention) == ("I live in Eldermoor.", [])
    assert split_turn("<task-notification>done</task-notification>") == ("", [])

    LearningRuntime(engine).observe_turn(TENANT, USER, "s1", raw, "Noted.")
    rows = {row["actor"]: row["content"] for row in _rows(engine, "evidence")}
    assert rows["user"] == "I live in Eldermoor." and rows["external"] == "Example markup: <system-reminder>"


def test_memory_repair_keeps_the_words_beside_a_paste_that_quotes_a_host_tag(tmp_path):
    from mnemosyne.memory_repair import apply_memory_repair, plan_memory_repair

    engine = SqliteEngine(tmp_path / "store")
    _turn(engine, "<pasted_content>Example markup: <system-reminder>\n</pasted_content>\nI live in Eldermoor.",
          session_id="s1")
    plan = plan_memory_repair(engine, TENANT)
    assert (plan["host_envelope_user_turns"], plan["mixed_user_turns"]) == (0, 1)
    assert apply_memory_repair(engine, TENANT)["ok"]
    assert [row["content"] for row in _rows(engine, "evidence") if row["actor"] == "user" and not row.get("erased")] == [
        "I live in Eldermoor."]

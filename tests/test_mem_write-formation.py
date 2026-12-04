"""Write-path formation: natural updates, retractions and third-party facts."""
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.memory_formation import project_direct_user_memory
from mnemosyne.models import Evidence
from mnemosyne.sqlite_engine import SqliteEngine

START = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    store = LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "memory")
    yield store
    store.close()


def capture(engine, text, day=0, user="alice"):
    cid = engine.append_evidence(Evidence(
        tenant_id="t", user_id=user, actor="user", source_type="chat", content=text,
        created_at=START + timedelta(days=day), trust_tier=1,
        document_segment_id=sha256(f"{user}-{day}-{text}".encode()).hexdigest(),
        access_policy={"tenant": "t", "allow_principals": [user]},
    ))
    return cid, project_direct_user_memory(engine, "t", cid)


def run(engine, *texts):
    for day, text in enumerate(texts):
        capture(engine, text, day)
    export = engine.export_tenant("t")
    active = {(r["subject"], r["predicate"], r["object"]) for r in export["assertions"] if r["status"] == "active"}
    targets = {r["target"] for r in export["relations"] if not r.get("valid_to")}
    return active, targets


@pytest.mark.parametrize("texts,expected", [
    (("I use VS Code.", "I don't use VS Code anymore."), {("user", "do_not_use", "VS Code")}),
    (("I'm a vegetarian.", "I'm not a vegetarian anymore."), {("user", "not_is_a", "vegetarian")}),
    (("I'm allergic to peanuts.", "I'm no longer allergic to peanuts."), {("user", "not_allergic_to", "peanuts")}),
    (("I'm a vegetarian.", "I'm no longer a vegetarian."), {("user", "not_is_a", "vegetarian")}),
    (("I used to live in Paris, but now I live in Berlin.",), {("user", "residence", "Berlin")}),
    (("I used to live in Paris but now I live in Berlin.",), {("user", "residence", "Berlin")}),
    (("I work at Acme.", "I left Acme and now I work at Globex."), {("user", "work_at", "Globex")}),
    (("My timezone is CET.", "Suppose I moved to New York, so my timezone is EST."), {("user", "timezone", "CET")}),
    (("I use VS Code.", "I use Neovim too."), {("user", "use", "VS Code"), ("user", "use", "Neovim")}),
    (("I live in Paris now.", "I live in Paris now."), {("user", "residence", "Paris")}),
    (("I love Apocalypse Now.",), {("user", "love", "Apocalypse Now")}),
    (("I like coffee.", "I don't like coffee anymore.", "I like coffee again."), {("user", "like", "coffee")}),
])
def test_natural_updates_retract_old_value(engine, texts, expected):
    active, targets = run(engine, *texts)
    assert active == expected
    # Compound updates keep a graph edge for the new value.
    assert {obj for _, _, obj in expected} <= targets


def test_reprojection_repairs_adverb_polluted_value(engine, monkeypatch):
    import re
    from mnemosyne import episodic_facts
    from mnemosyne.memory_formation import reproject_direct_user_memory

    monkeypatch.setattr(episodic_facts, "_STATE_ADVERB_TAIL", re.compile(r"(?!x)x"))
    cid, _ = capture(engine, "I work at Globex lately.")
    assert run(engine)[0] == {("user", "work_at", "Globex lately")}
    monkeypatch.undo()
    reproject_direct_user_memory(engine, "t", cid)
    assert run(engine)[0] == {("user", "work_at", "Globex")}


@pytest.mark.parametrize("texts,expected", [
    (("I use Vim as my editor.", "I no longer use Vim."), {("user", "not_use", "Vim")}),
    (("I use Vim as my editor.", "I don't use Vim anymore."), {("user", "do_not_use", "Vim")}),
    (("I use Vim.", "I no longer use vim."), {("user", "not_use", "vim")}),
    (("I work at Initech.", "I now work at Globex."), {("user", "work_at", "Globex")}),
    (("I work at Initech.", "I currently work at Globex."), {("user", "work_at", "Globex")}),
    (("I work at Initech.", "I work at Globex right now."), {("user", "work_at", "Globex")}),
    (("I work at Initech.", "I work at Globex for now."), {("user", "work_at", "Globex")}),
    (("I live in Denver.", "I now live in Lisbon."), {("user", "residence", "Lisbon")}),
    (("My favorite editor is Vim.", "My favorite editor is now Zed."), {("user", "favorite_editor", "Zed")}),
    (("I use Vim.", "I use Zed now."), {("user", "use", "Vim"), ("user", "use", "Zed")}),
    (("I speak French.", "I speak Spanish now."), {("user", "speak", "French"), ("user", "speak", "Spanish")}),
    (("I like coffee.", "I don't like coffee with milk."),
     {("user", "like", "coffee"), ("user", "do_not_like", "coffee with milk")}),
    (("I like coffee with milk.", "I don't like coffee."), {("user", "do_not_like", "coffee")}),
])
def test_change_phrasings_supersede_and_controls_stay_additive(engine, texts, expected):
    assert run(engine, *texts)[0] == expected


def test_object_comparison_is_case_insensitive_and_negation_directional():
    from mnemosyne.assertion_semantics import assertions_conflict, assertions_same_value

    def row(predicate, obj):
        return {"predicate": predicate, "object": obj, "valid_from": None, "valid_to": None}
    assert assertions_same_value(row("use", "Vim"), row("use", " vim "))
    assert assertions_conflict(row("like", "coffee with milk"), row("do_not_like", "coffee"))
    assert not assertions_conflict(row("like", "coffee"), row("do_not_like", "coffee with milk"))
    assert not assertions_conflict(row("like", "coffeehouse"), row("do_not_like", "coffee"))


@pytest.mark.parametrize("texts,expected", [
    (("My sister Anna lives in Berlin and works at Siemens.",),
     {("user", "has_family", "Anna"), ("Anna", "lives_in", "Berlin"), ("Anna", "works_at", "Siemens")}),
    (("My friend Bea lives in Rome.",), {("user", "has_friend", "Bea"), ("Bea", "lives_in", "Rome")}),
    (("Priya is my manager.",), {("user", "has_manager", "Priya")}),
    (("My manager is Priya.",), {("user", "has_manager", "Priya")}),
    (("My sister's name is Anna.",), {("user", "has_family", "Anna")}),
    (("I have two kids, Mia and Leo.",),
     {("user", "count", "2 kids"), ("user", "has_family", "Mia"), ("user", "has_family", "Leo")}),
    (("My sister Anna lives in Berlin.", "Anna lives in Munich."),
     {("user", "has_family", "Anna"), ("Anna", "lives_in", "Munich")}),
    (("Redis works at scale.",), set()),
    (("Postgres lives in the eu-west region.",), set()),
    (("My friend says Anna lives in Paris.",), set()),
    (("Anna might live in Berlin.",), set()),
    (("Anna lives in Berlin.",), set()),
])
def test_third_party_person_facts(engine, texts, expected):
    assert run(engine, *texts)[0] == expected


def test_cross_turn_person_fact_depends_on_introduction(engine):
    intro, _ = capture(engine, "My sister Anna visited.")
    later, result = capture(engine, "Anna moved to Munich.", day=1)
    rows = {r["id"]: r for r in engine.export_tenant("t")["assertions"]}
    moved = [rows[i] for i in result["assertion_ids"] if rows[i]["predicate"] == "moved_to"]
    assert [(r["subject"], r["object"]) for r in moved] == [("Anna", "Munich")]
    assert {span["cid"] for span in moved[0]["calibration"]["source_spans"]} == {intro, later}
    assert capture(engine, "Anna moved to Munich.", day=1)[1]["created_count"] == 0
    engine.forget("t", intro)
    assert all(r["status"] != "active" or r["predicate"] != "moved_to" for r in engine.export_tenant("t")["assertions"])


@pytest.mark.parametrize("texts,expected,ambiguous", [
    (("I adopted a dog last week. Her name is Luna.",), {("user", "has_pet", "Luna")}, False),
    (("My sister Anna visited. She lives in Rome.",),
     {("user", "has_family", "Anna"), ("Anna", "lives_in", "Rome")}, False),
    (("My sister Anna visited.", "She lives in Rome."),
     {("user", "has_family", "Anna"), ("Anna", "lives_in", "Rome")}, False),
    (("My sister Anna met Bea. She lives in Rome.",), {("user", "has_family", "Anna")}, True),
    (("My sister Anna and my friend Bea met. She lives in Rome.",), {("user", "has_family", "Anna")}, True),
    (("She lives in Rome.",), set(), True),
    # "It" never binds to a person.
    (("My sister Anna lives in Berlin. It is a big city.",),
     {("user", "has_family", "Anna"), ("Anna", "lives_in", "Berlin")}, True),
    (("My sister Anna lives in Berlin.", "It is down again."),
     {("user", "has_family", "Anna"), ("Anna", "lives_in", "Berlin")}, True),
])
def test_he_she_bind_only_to_a_single_uncrowded_person(engine, texts, expected, ambiguous):
    results = [capture(engine, text, day)[1] for day, text in enumerate(texts)]
    assert run(engine)[0] == expected
    rejected = [item["reason"] for result in results for item in result["rejected_proposals"]]
    assert ("ambiguous_entity_reference" in rejected) is ambiguous


@pytest.mark.parametrize("text,expected", [
    ("Currently I live in Lisbon.", ("residence", "Lisbon")),
    ("Currently, I live in Lisbon.", ("residence", "Lisbon")),
    ("As of last week I live in Lisbon.", ("residence", "Lisbon")),
    ("These days I use Rust.", ("use", "Rust")),
    ("Personally, I prefer tabs.", ("prefer", "tabs")),
    ("I'm not sure about the logo, but I love the blue palette.", ("love", "the blue palette")),
    ("I live in Lisbon even if the rent is high.", ("residence", "Lisbon")),
    ("If I moved to Berlin I would learn German.", None),
    ("Currently I think I prefer tabs.", None),
    ("Honestly I might move to Rome.", None),
    ("Yesterday I said I live in Paris.", None),
    ("Today I ran pytest successfully.", None),
    ("Now my friend says I live in Paris.", None),
    ("Since I moved to Lisbon the weather has been great.", None),
    ("should I use Postgres or MySQL", None),
    ("I live in Lisbon if the visa comes through.", None),
])
def test_time_and_stance_leads_reach_the_extractor(engine, text, expected):
    active = run(engine, text)[0]
    assert active == ({("user", *expected)} if expected else set())


def test_lead_phrased_update_supersedes(engine):
    assert run(engine, "I live in Paris.", "As of last week I live in Lisbon.")[0] == {("user", "residence", "Lisbon")}


def test_phatic_turns_are_kept_but_not_recalled(engine):
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.pipeline import is_low_information_turn

    runtime = LearningRuntime(engine)
    for session in ("s1", "s2"):
        for text in ("hi", "thanks", "ok", "yes", "lol"):
            runtime.observe_turn("t", "alice", session, text, "")
    runtime.observe_turn("t", "alice", "s1", "My sister Anna works at Siemens.", "")
    rows = [e for e in engine.export_tenant("t")["evidence"] if e["source_type"] == "learning_turn"]
    phatic = [e for e in rows if e["content"] == "hi"]
    assert len(phatic) == 2 and all(e["metadata"].get("memory_role") == "phatic" for e in phatic)

    def evidence_texts(query, **filt):
        hits = engine.retrieve(query, "t", filt={"user_id": "alice", "principal": "alice", **filt}).hits
        return {hit.text for hit in hits if hit.kind == "evidence"}
    assert not evidence_texts("hi") & {"hi", "thanks", "ok", "yes", "lol"}
    assert "hi" in evidence_texts("hi", include_operational=True)
    assert "My sister Anna works at Siemens." in evidence_texts("Where does Anna work?")
    assert not any(is_low_information_turn(text) for text in ("Morning", "No dairy", "Yes, the blue one", "42", "Danke"))

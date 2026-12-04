"""Entity identity: homonyms, role references, aliases and undoing wrong links."""
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.memory_formation import project_direct_user_memory
from mnemosyne.models import Evidence
from mnemosyne.sqlite_engine import SqliteEngine


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    store = LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "store")
    yield store
    store.close()


def capture(engine, text, *, hour=0, session="one"):
    cid = engine.append_evidence(Evidence(
        tenant_id="t", user_id="alice", actor="user", source_type="chat", content=text,
        created_at=datetime(2026, 11, 9, tzinfo=UTC) + timedelta(hours=hour),
        document_segment_id=sha256(repr((text, hour, session)).encode()).hexdigest(),
        session_id=session, trust_tier=1, metadata={"workspace": "/work/project"},
        access_policy={"tenant": "t", "allow_principals": ["alice"]},
    ))
    return cid, project_direct_user_memory(engine, "t", cid)


def active(engine):
    return [row for row in engine.export_tenant("t")["assertions"] if row["status"] == "active"]


def test_forgetting_one_homonym_introduction_keeps_the_other_persons_facts(engine):
    first, _ = capture(engine, "Alex is my coworker.")
    capture(engine, "Alex works at Google.", hour=1)
    second, _ = capture(engine, "Alex is my neighbor.", hour=2, session="two")
    capture(engine, "Alex works at Meta.", hour=3, session="two")
    capture(engine, "Alex lives in Lisbon.", hour=4, session="two")
    engine.forget("t", first)
    facts = {(row["predicate"], row["object"]): row for row in active(engine) if row["subject"] == "Alex"}
    assert {("works_at", "Meta"), ("lives_in", "Lisbon")} <= set(facts)
    assert second in facts[("works_at", "Meta")]["source_evidence_cids"]
    assert first not in facts[("lives_in", "Lisbon")]["source_evidence_cids"]


def test_a_person_and_a_server_with_one_name_are_never_merged(engine):
    capture(engine, "My coworker Atlas lives in Paris.")
    capture(engine, "My server is Atlas.", hour=1)
    _, result = capture(engine, "Atlas lives in Berlin.", hour=2)
    assert result["count"] == 0
    assert "ambiguous_entity_reference" in {item["reason"] for item in result["rejected_proposals"]}
    assert ("Atlas", "lives_in", "Paris") in {(row["subject"], row["predicate"], row["object"]) for row in active(engine)}


@pytest.mark.parametrize(("intro", "reference", "name"), [
    ("My manager is Dana.", "My manager lives in Boston.", "Dana"),
    ("Dana is my manager.", "My manager works at Google.", "Dana"),
    ("My sister is Maya.", "My sister lives in Boston.", "Maya"),
    ("My coworker is Priya.", "My coworker lives in Boston.", "Priya"),
    ("My friend is Sam.", "My friend works at Google.", "Sam"),
])
def test_role_reference_resolves_to_the_introduced_person(engine, intro, reference, name):
    capture(engine, intro)
    _, result = capture(engine, reference, hour=1)
    subjects = {row["subject"] for row in active(engine) if row["id"] in result["assertion_ids"]}
    assert subjects == {name}  # no duplicate keyed on the bare role word


def test_new_role_holder_does_not_supersede_the_previous_holders_facts(engine):
    capture(engine, "My manager is Dana.")
    capture(engine, "My manager lives in Boston.", hour=1)
    capture(engine, "My new manager is Sam.", hour=2)
    capture(engine, "My manager lives in Denver.", hour=3)
    lives = {(row["subject"], row["object"]) for row in active(engine) if row["predicate"] == "lives_in"}
    assert lives == {("Dana", "Boston"), ("Sam", "Denver")}


def test_two_friends_make_the_role_reference_ambiguous(engine):
    capture(engine, "My friend is Sam.")
    capture(engine, "My friend is Bob.", hour=1)
    assert {row["object"] for row in active(engine) if row["predicate"] == "has_friend"} == {"Sam", "Bob"}
    _, result = capture(engine, "My friend works at Google.", hour=2)
    assert "ambiguous_entity_reference" in {item["reason"] for item in result["rejected_proposals"]}
    assert not [row for row in active(engine) if row["subject"] in {"Sam", "Bob"} and row["predicate"] == "works_at"]


@pytest.mark.parametrize(("intro", "alias", "follow_up", "old"), [
    ("My project is Hermes.", "Hermes was renamed to Iris.", "Iris uses Postgres.", "Hermes"),
    ("My project is Hermes.", "We changed the name of Hermes to Iris.", "Iris uses Postgres.", "Hermes"),
    ("My project is Hermes.", "We rebranded Hermes as Iris.", "Iris uses Postgres.", "Hermes"),
    ("My project is Hermes.", "We renamed the Hermes project to Iris.", "Iris uses Postgres.", "Hermes"),
    ("Our service api-gw runs on ECS.", "We renamed api-gw to edge-proxy.", "edge-proxy uses Postgres.", "api-gw"),
    ("My friend Robert lives in Austin.", "Robert goes by Bob.", "Bob uses Linux.", "Robert"),
    ("My friend Robert lives in Austin.", "Robert is also known as Bob.", "Bob uses Linux.", "Robert"),
    ("My friend Robert lives in Austin.", "Bob is short for Robert.", "Bob uses Linux.", "Robert"),
])
def test_rename_and_nickname_phrasings_link_to_the_original_entity(engine, intro, alias, follow_up, old):
    capture(engine, intro)
    capture(engine, alias, hour=1)
    _, result = capture(engine, follow_up, hour=2)
    assert [row["subject"] for row in active(engine) if row["predicate"] == "entity_alias"] == [old]
    assert {row["subject"] for row in active(engine) if row["id"] in result["assertion_ids"]} == {old}


def test_alias_recognition_rejects_adjectives_and_non_people(engine):
    _, result = capture(engine, "My project is open-source.")
    assert result["count"] == 0
    _, result = capture(engine, "Our service end-to-end latency is high.", hour=1)
    assert not [row for row in active(engine) if row["predicate"] == "has_service"]
    capture(engine, "My server is Atlas.", hour=2)
    _, result = capture(engine, "Atlas goes by Borealis.", hour=3)
    assert "ambiguous_or_unknown_rename" in {item["reason"] for item in result["rejected_proposals"]}
    _, result = capture(engine, "We renamed Zephyr to Borealis.", hour=4)
    assert not [row for row in active(engine) if row["predicate"] == "entity_alias"]


def test_case_variants_of_a_known_name_update_one_entity(engine):
    capture(engine, "My server is Atlas.")
    capture(engine, "Atlas runs Debian.", hour=1)
    capture(engine, "ATLAS runs Ubuntu.", hour=2)
    capture(engine, "atlas runs Fedora.", hour=3)
    # "runs" is additive since w3/belief-semantics, so all three stay; the point is one subject.
    assert {(row["subject"], row["object"]) for row in active(engine) if row["predicate"] == "runs"} == {
        ("Atlas", "Debian"), ("Atlas", "Ubuntu"), ("Atlas", "Fedora")}


def test_entity_unmerge_withdraws_a_capture_time_rename_and_rehomes_its_facts(engine):
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.memory_formation import reproject_direct_user_memory

    capture(engine, "My project is Hermes.")
    rename, _ = capture(engine, "We renamed Hermes to Iris.", hour=1)
    later, _ = capture(engine, "Iris uses Postgres.", hour=2)
    result = MemoryTools(engine).entity_unmerge("t", "iris")
    assert result["reprojected_cids"] == [later]
    reproject_direct_user_memory(engine, "t", rename)  # a replay must not bring the link back
    assert not [row for row in active(engine) if row["predicate"] == "entity_alias"]
    assert all(row.get("access_policy", {}).get("expires_at") for row in engine.export_tenant("t")["relations"]
               if row["predicate"] == "entity_alias")  # the graph edge is withdrawn too
    [fact] = [row for row in active(engine) if row["predicate"] == "uses"]
    assert (fact["subject"], fact["source_evidence_cids"]) == ("Iris", [later])


def test_forgetting_a_rename_keeps_the_users_own_later_statement(engine):
    from mnemosyne.mcp_tools import MemoryTools

    capture(engine, "My project is Hermes.")
    rename, _ = capture(engine, "We renamed Hermes to Iris.", hour=1)
    later, _ = capture(engine, "Iris uses Postgres.", hour=2)
    result = MemoryTools(engine).forget("t", rename)
    assert result["reprojected_sources"] == [later]
    [fact] = [row for row in active(engine) if row["predicate"] == "uses"]
    assert (fact["subject"], fact["source_evidence_cids"]) == ("Iris", [later])
    assert "renamed" not in str(engine.export_tenant("t")["assertions"])

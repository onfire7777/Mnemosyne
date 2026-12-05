"""Subject-dependent cardinality, additive consolidation ownership and numbered fact subjects."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from mnemosyne.assertion_semantics import assertion_is_additive, assertions_conflict
from mnemosyne.consolidation import ConsolidationJob, _extract_simple_fact, _PreparedFact
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.memory_formation import project_direct_user_memory
from mnemosyne.models import Assertion, Evidence, utc_now
from mnemosyne.sqlite_engine import SqliteEngine


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    store = LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "store")
    yield store
    store.close()


def say(engine, text, hour):
    cid = engine.append_evidence(Evidence(
        tenant_id="t", user_id="alice", actor="user", source_type="chat", content=text,
        created_at=datetime(2026, 11, 9, tzinfo=UTC) + timedelta(hours=hour),
        document_segment_id=sha256(repr((text, hour)).encode()).hexdigest(), session_id="s",
        trust_tier=1, metadata={"workspace": "/work"}, access_policy={"tenant": "t", "allow_principals": ["alice"]},
    ))
    project_direct_user_memory(engine, "t", cid)


def run_facts(engine):
    return {(row["subject"], row["object"]): row["status"] for row in engine.export_tenant("t")["assertions"]
            if row["predicate"] in {"run", "runs"}}


def test_a_person_runs_many_things(engine):
    say(engine, "I run a blog.", 0)
    say(engine, "I run a podcast.", 5)
    assert run_facts(engine) == {("user", "a blog"): "active", ("user", "a podcast"): "active"}


def test_a_typed_person_runs_many_things(engine):
    say(engine, "My sister is Sarah.", 0)
    say(engine, "Sarah runs a bakery.", 5)
    say(engine, "Sarah runs a cafe.", 10)
    assert run_facts(engine) == {("Sarah", "a bakery"): "active", ("Sarah", "a cafe"): "active"}


def test_a_host_runs_one_system(engine):
    say(engine, "My deployment server is Atlas. It runs Debian.", 0)
    say(engine, "Atlas runs Fedora.", 5)
    assert run_facts(engine) == {("Atlas", "Debian"): "superseded", ("Atlas", "Fedora"): "active"}


def test_only_the_person_subject_is_typed(engine):
    # A host named in the same sentence as a person keeps exclusive "run".
    say(engine, "My sister is Sarah.", 0)
    say(engine, "Sarah runs a bakery and Atlas runs Debian.", 5)
    say(engine, "Atlas runs Fedora.", 10)
    assert run_facts(engine) == {("Sarah", "a bakery"): "active", ("Atlas", "Debian"): "superseded",
                                 ("Atlas", "Fedora"): "active"}


def test_subject_rule_on_row_mappings():
    # Postgres compares mapping rows; the rule reads subject and calibration from them too.
    def row(subject, obj, **calibration):
        return {"subject": subject, "predicate": "runs", "object": obj, "calibration": calibration,
                "valid_from": None, "valid_to": None}
    assert not assertions_conflict(row("user", "a blog"), row("user", "a podcast"))
    assert not assertions_conflict(row("Sarah", "a bakery", subject_kind="person"), row("Sarah", "a cafe"))
    assert assertions_conflict(row("Atlas", "Debian"), row("Atlas", "Fedora"))
    assert assertion_is_additive("runs", "user") and not assertion_is_additive("runs")


def capture_tool(engine, content):
    return engine.append_evidence(Evidence(
        "t", "alice", "tool", "learning_tool_result", content, trust_tier=3, created_at=utc_now() - timedelta(minutes=5),
        metadata={"tool_observation": {"name": "exec_command", "source": "tool", "command": "cat README.md",
                                       "cwd": "/work/Atlas", "exit_code": 0, "status": "completed", "output": content}},
        access_policy={"allow_principals": ["alice"]},
    ))


def consolidate(engine, obj, predicate="hosts"):
    cid = capture_tool(engine, f"Atlas {predicate.replace('_', ' ')} {obj}.")
    job = ConsolidationJob("t", "signature", "Atlas services", "Atlas", predicate, obj, [cid], trust_tier=3)
    _PreparedFact(job, None, {"allow_principals": ["alice"]}).apply(engine, "main")


def seed_unowned(engine, obj, predicate="hosts"):
    engine.upsert_assertion(Assertion(
        tenant_id="t", subject="Atlas", predicate=predicate, object=obj, status="active",
        trust_tier=3, valid_from=utc_now() - timedelta(days=1), access_policy={"tenant": "t"},
    ))


def test_additive_consolidation_keeps_its_owner_beside_an_unowned_value(engine):
    seed_unowned(engine, "the dashboard")
    consolidate(engine, "the wiki")
    state = {row["object"]: row for row in engine.export_tenant("t")["assertions"]}
    assert state["the dashboard"]["status"] == state["the wiki"]["status"] == "active"
    assert state["the dashboard"]["user_id"] is None and state["the wiki"]["user_id"] == "alice"


def test_additive_consolidation_joins_an_unowned_twin(engine):
    seed_unowned(engine, "the dashboard")
    consolidate(engine, "The dashboard")
    [row] = engine.export_tenant("t")["assertions"]
    assert row["user_id"] is None and row["status"] == "active" and len(row["source_evidence_cids"]) == 1


def test_additive_consolidation_revises_an_unowned_value_it_contradicts(engine):
    # "prefer" is additive, yet a swapped comparative retracts the old choice: continue the unowned lineage.
    seed_unowned(engine, "Postgres over MySQL", predicate="prefers")
    consolidate(engine, "MySQL over Postgres", predicate="prefers")
    state = {row["object"]: row for row in engine.export_tenant("t")["assertions"]}
    assert state["Postgres over MySQL"]["status"] == "superseded"
    assert state["MySQL over Postgres"]["status"] == "active" and state["MySQL over Postgres"]["user_id"] is None


def test_additive_negation_revises_an_unowned_value_on_the_keyed_path():
    # Keyed group read only: the SQL as_of fallback reads one predicate spelling (pre-existing).
    engine = LocalMemoryEngine()
    seed_unowned(engine, "the dashboard")
    consolidate(engine, "the dashboard", predicate="does_not_host")
    state = {row["predicate"]: row for row in engine.export_tenant("t")["assertions"]}
    assert state["hosts"]["status"] == "superseded"
    assert state["does_not_host"]["status"] == "active" and state["does_not_host"]["user_id"] is None


def test_numbered_names_stay_whole_in_extracted_facts():
    text = "Entity 5\nEntity 5 is ochre. Entity 5 lives in Perth. Apollo 11 landed on Moon."
    assert _extract_simple_fact(text, strip_title=True) == [
        ("Apollo 11", "landed on", "Moon"), ("Entity 5", "is", "ochre"), ("Entity 5", "lives in", "Perth"),
    ]
    # A date before a name and a count after an object are not name parts.
    text = "x\nOn May 3 Atlas moved to Perth. Sarah moved to Berlin 3 years ago. Bob met Entity 5."
    assert _extract_simple_fact(text, strip_title=True) == [
        ("Atlas", "moved to", "Perth"), ("Bob", "met", "Entity 5"), ("Sarah", "moved to", "Berlin"),
    ]

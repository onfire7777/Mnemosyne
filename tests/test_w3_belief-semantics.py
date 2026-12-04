"""Wave-3 belief-semantics regressions (Local and SQLite parity)."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Assertion, Evidence, parse_dt
from mnemosyne.sqlite_engine import SqliteEngine

T1 = parse_dt("2026-02-01T00:00:00Z")
T2 = parse_dt("2026-03-01T00:00:00Z")
TENANT = "t-belief"


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path: Path):
    return LocalMemoryEngine() if request.param == "local" else SqliteEngine(tmp_path / "root")


def _cid(engine, content: str = "Grounded note about the beacon.") -> str:
    return engine.append_evidence(Evidence(
        tenant_id=TENANT, user_id="u", actor="user", source_type="chat", content=content,
        access_policy={"tenant": TENANT}, created_at=T1,
    ))


def _assertion(*, id: str, object: str, valid_from, cids, trust_tier: int = 1,
               subject: str = "beacon", predicate: str = "is") -> Assertion:
    return Assertion(
        tenant_id=TENANT, user_id="u", subject=subject, predicate=predicate, object=object,
        confidence=0.7, trust_tier=trust_tier, valid_from=valid_from, status="active",
        source_evidence_cids=cids, access_policy={"tenant": TENANT}, id=id,
    )


def _rows(engine) -> dict[str, dict]:
    return {row["id"]: row for row in engine.export_tenant(TENANT)["assertions"]}


# --- [deeper-consolidation-belief:1] tiers 0 and 1 form one revision band ----------


def test_later_tier1_restatement_supersedes_tier0_correction(engine):
    cid = _cid(engine)
    engine.upsert_assertion(_assertion(id="old", object="topaz", valid_from=T1, cids=[cid], trust_tier=0))
    engine.upsert_assertion(_assertion(id="new", object="ruby", valid_from=T2, cids=[cid], trust_tier=1))
    rows = _rows(engine)
    assert rows["new"]["status"] == "active"
    assert rows["old"]["status"] == "superseded"
    assert parse_dt(rows["old"]["valid_to"]) == T2


def test_late_older_tier0_fact_does_not_truncate_newer_tier1_fact(engine):
    cid = _cid(engine)
    engine.upsert_assertion(_assertion(id="new", object="ruby", valid_from=T2, cids=[cid], trust_tier=1))
    engine.upsert_assertion(_assertion(id="old", object="topaz", valid_from=T1, cids=[cid], trust_tier=0))
    rows = _rows(engine)
    assert rows["new"]["status"] == "active"
    assert rows["new"]["valid_to"] is None
    assert rows["old"]["status"] == "superseded"
    assert parse_dt(rows["old"]["valid_to"]) == T2


def test_newer_tier2_fact_still_cannot_supersede_tier0_fact(engine):
    cid = _cid(engine)
    engine.upsert_assertion(_assertion(id="old", object="topaz", valid_from=T1, cids=[cid], trust_tier=0))
    engine.upsert_assertion(_assertion(id="new", object="ruby", valid_from=T2, cids=[cid], trust_tier=2))
    rows = _rows(engine)
    assert rows["old"]["status"] == "active"
    assert rows["new"]["status"] == "superseded"


# --- [deeper-consolidation-belief:2] forgetting an update reopens what it replaced -----


def _user_source(engine, content: str, created_at) -> str:
    return engine.append_evidence(Evidence(
        tenant_id=TENANT, user_id="alice", actor="user", source_type="chat", content=content,
        trust_tier=1, access_policy={"tenant": TENANT, "allow_principals": ["alice"]}, created_at=created_at,
    ))


def _residences(engine) -> dict[str, dict]:
    return {row["object"]: row for row in engine.export_tenant(TENANT)["assertions"]
            if row["predicate"] == "residence"}


def test_forgetting_an_update_reinstates_the_value_it_replaced(engine):
    from mnemosyne.memory_formation import project_direct_user_memory

    project_direct_user_memory(engine, TENANT, _user_source(engine, "I live in Boston.", T1))
    seattle = _user_source(engine, "I live in Seattle.", T2)
    project_direct_user_memory(engine, TENANT, seattle)
    assert _residences(engine)["Boston"]["status"] == "superseded"

    report = engine.forget(TENANT, seattle)
    boston = _residences(engine)["Boston"]
    assert boston["status"] == "active"
    assert boston["valid_to"] is None and boston["superseded_by"] is None
    assert parse_dt(boston["valid_from"]) == T1
    assert report["propagated"]["reinstated_assertions"] == [boston["id"]]
    relations = [row for row in engine.export_tenant(TENANT)["relations"] if row["target"] == "Boston"]
    assert relations and all(row["valid_to"] is None for row in relations)
    assert "[erased]" in {row["object"] for row in engine.export_tenant(TENANT)["assertions"]}


def test_forgetting_a_higher_trust_winner_does_not_promote_a_rejected_claim(engine):
    keep = _cid(engine, "first")
    winner = _cid(engine, "second")
    engine.upsert_assertion(_assertion(id="win", object="topaz", valid_from=T1, cids=[winner], trust_tier=1))
    engine.upsert_assertion(_assertion(id="rej", object="ruby", valid_from=T2, cids=[keep], trust_tier=3))
    assert _rows(engine)["rej"]["status"] == "superseded"
    engine.forget(TENANT, winner)
    assert _rows(engine)["rej"]["status"] == "superseded"


# --- [deeper-consolidation-belief:3] opposite choices of one preference conflict -------


def _active_objects(engine, predicate: str) -> set[str]:
    return {row["object"].casefold() for row in engine.export_tenant(TENANT)["assertions"]
            if row["predicate"] == predicate and row["status"] == "active"}


@pytest.mark.parametrize("first,second,expected", [
    ("I prefer dark mode.", "I prefer light mode.", {"light mode"}),
    ("I prefer tabs over spaces.", "I prefer spaces over tabs.", {"spaces over tabs"}),
    ("I prefer coffee in the morning.", "I prefer tea in the morning.", {"tea in the morning"}),
    ("I prefer coffee in the morning.", "I prefer coffee in the evening.",
     {"coffee in the morning", "coffee in the evening"}),
    ("I prefer tea over coffee.", "I prefer coffee over juice.", {"tea over coffee", "coffee over juice"}),
    ("I prefer dark chocolate.", "I prefer dark roast.", {"dark chocolate", "dark roast"}),
    ("I prefer tabs.", "I prefer spaces.", {"tabs", "spaces"}),
])
def test_preference_choices_within_one_context_supersede(engine, first, second, expected):
    from mnemosyne.memory_formation import project_direct_user_memory

    project_direct_user_memory(engine, TENANT, _user_source(engine, first, T1))
    project_direct_user_memory(engine, TENANT, _user_source(engine, second, T2))
    assert _active_objects(engine, "prefer") == expected


# --- [deeper-consolidation-belief:4] a later confirmation settles a contest ------------


def _contest(engine) -> str:
    cid = _cid(engine)
    engine.upsert_assertion(_assertion(id="a", object="topaz", valid_from=T1, cids=[cid]))
    engine.upsert_assertion(_assertion(id="b", object="ruby", valid_from=T1, cids=[cid]))
    assert {row["status"] for row in _rows(engine).values()} == {"contested"}
    return cid


def test_later_independent_mention_resolves_contest(engine):
    _contest(engine)
    fresh = _cid(engine, "A second note about the beacon.")
    engine.upsert_assertion(_assertion(id="a2", object="topaz", valid_from=T2, cids=[fresh]))
    rows = _rows(engine)
    assert rows["a"]["status"] == "active"
    assert "hypothesis_prob" not in rows["a"]["calibration"]
    assert parse_dt(rows["a"]["calibration"]["last_confirmed_at"]) == T2
    assert rows["b"]["status"] == "superseded"
    assert rows["b"]["superseded_by"] == "a"
    assert parse_dt(rows["b"]["valid_to"]) == T2


@pytest.mark.parametrize("trust_tier,same_source", [(1, True), (2, False)])
def test_replay_or_less_trusted_mention_leaves_contest_open(engine, trust_tier, same_source):
    cid = _contest(engine)
    source = cid if same_source else _cid(engine, "A second note about the beacon.")
    engine.upsert_assertion(_assertion(id="a2", object="topaz", valid_from=T2, cids=[source], trust_tier=trust_tier))
    rows = _rows(engine)
    assert rows["a"]["status"] == rows["b"]["status"] == "contested"


def test_schema_fast_path_rechecks_corroboration_on_reinforce(engine):
    def congruent(id, content, session, valid_from):
        cid = engine.append_evidence(Evidence(
            tenant_id=TENANT, user_id="u", actor="user", source_type="chat", content=content,
            session_id=session, access_policy={"tenant": TENANT}, created_at=T1,
        ))
        item = _assertion(id=id, object="topaz", valid_from=valid_from, cids=[cid])
        item.calibration = {"schema_congruent": True}
        engine.upsert_assertion(item)

    congruent("a", "Beacon is topaz.", "s1", T1)
    assert _rows(engine)["a"]["status"] == "contested"
    congruent("a2", "The beacon light is topaz coloured.", "s2", T2)
    row = _rows(engine)["a"]
    assert row["status"] == "active"
    assert row["calibration"]["schema_fast_path"]["corroboration_count"] == 2


# --- [deeper-consolidation-belief:5 / working-prospective:6] working consolidation -----


def _working(engine):
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.security import SessionIdentity, TrustTier

    tools = MemoryTools(engine)
    cid = engine.append_evidence(Evidence(
        tenant_id=TENANT, user_id="u", actor="user", source_type="chat", content="Working memory ground truth.",
        session_id="s1", access_policy={"tenant": TENANT}, created_at=T1,
    ))
    common = dict(
        tenant_id=TENANT, session_id="s1", user_id="u", agent_id="agent", task_id="release-42", branch="main",
        session_identity=SessionIdentity(tenant_id=TENANT, user_id="u", role="agent", agent_id="agent",
                                         source_trust_tier=int(TrustTier.NORMAL), session_id="s1"),
    )

    def seed(kind, content, seconds, *, replace=None, **extra):
        write = tools.working_replace if replace else tools.working_seed
        if replace:
            extra["supersedes_item_id"] = replace
        return write(**common, kind=kind, content=content, evidence_ids=[cid], ttl_seconds=15,
                     created_at=(T1 + timedelta(seconds=seconds)).isoformat(), **extra)["item"]["item_id"]

    def call(name, **extra):
        if name == "working_expire":
            extra.update(role="consolidator", source_trust_tier=0, session_identity=SessionIdentity(
                tenant_id=TENANT, user_id="u", role="consolidator", agent_id="agent",
                source_trust_tier=0, session_id="s1"))
        return getattr(tools, name)(**{**common, **extra})

    return seed, call


def test_working_conclusions_coexist_and_constraints_stay_task_bound(engine):
    seed, call = _working(engine)
    seed("intermediate_conclusion", "The cache is cold on startup", 0)
    seed("intermediate_conclusion", "The index rebuild is slow", 1)
    seed("active_constraint", "Do not modify tests in this PR", 2)
    seed("active_goal", "Ship release 42", 3)
    call("working_consolidate", as_of=(T1 + timedelta(seconds=10)).isoformat())
    closed = call("working_expire", expired_at=(T1 + timedelta(seconds=30)).isoformat(), consolidate=True)
    assert len(closed["items"]) == 4
    rows = engine.export_tenant(TENANT)
    conclusions = [row for row in rows["assertions"] if row["predicate"] == "conclusion"]
    assert len(conclusions) == 2 and {row["status"] for row in conclusions} == {"active"}
    assert not any(pref["category"] == "constraint" for pref in rows["preferences"])
    for predicate in ("constraint", "active_goal"):
        row = next(row for row in rows["assertions"] if row["predicate"] == predicate)
        assert row["subject"] == "release-42" and row["valid_to"] is not None
        assert row["scope"] == {"task_id": "release-42", "session_id": "s1"}


def test_durable_working_constraint_still_becomes_a_preference(engine):
    seed, call = _working(engine)
    first = seed("active_constraint", "Never log raw session tokens", 0)
    seed("active_constraint", "Never log raw session tokens anywhere", 1, replace=first, metadata={"durable": True})
    res = call("working_consolidate", as_of=(T1 + timedelta(seconds=10)).isoformat())
    assert [pref["statement"] for pref in res["preferences"]] == ["Never log raw session tokens anywhere"]


# --- [deeper-write-path:2] naturally multi-valued durable predicates accumulate --------


@pytest.mark.parametrize("first,second,both", [
    ("I love sushi.", "I love hiking.", True),
    ("I avoid gluten.", "I avoid dairy.", True),
    ("I study math.", "I study physics.", True),
    ("I hate meetings.", "I hate traffic.", True),
    ("I live in Paris.", "I live in Berlin.", False),
])
def test_multi_valued_durable_predicates_keep_both_values(engine, first, second, both):
    from mnemosyne.memory_formation import project_direct_user_memory

    for text, at in ((first, T1), (second, T2)):
        project_direct_user_memory(engine, TENANT, _user_source(engine, text, at))
    active = [row for row in engine.export_tenant(TENANT)["assertions"] if row["status"] == "active"]
    assert len(active) == (2 if both else 1)


def test_inflected_predicates_share_one_semantic_key():
    from mnemosyne.assertion_semantics import assertion_predicate_key

    for spelling, base in (("requires", "require"), ("loves", "love"), ("studied", "study"), ("depends_on", "depend_on")):
        assert assertion_predicate_key(spelling) == assertion_predicate_key(base)


# --- [deeper-retrieval-temporal:3] bounded present states end and keep the lasting value


@pytest.mark.parametrize("text,days", [
    ("I live in Tokyo for the next two weeks while on a work trip.", 14),
    ("I live in Rome until March 10.", 9),
    ("I live in Oslo this month.", 30),
    ("I live in Tokyo for the next chapter of my life.", None),
    ("I've lived in Tokyo for two years.", None),
    ("I live in Tokyo temporarily.", None),
])
def test_bounded_present_window_resolves_only_stated_ends(text, days):
    from mnemosyne.episodic_facts import _bounded_present_window

    end = _bounded_present_window(text, T2)
    assert (end is None) if days is None else (end.date() - T2.date()).days == days


def test_temporary_residence_ends_without_retiring_the_lasting_one(engine):
    from mnemosyne.episodic_facts import build_episodic_user_digest
    from mnemosyne.memory_formation import project_direct_user_memory
    from mnemosyne.models import Assertion

    project_direct_user_memory(engine, TENANT, _user_source(engine, "I live in Lisbon.", T1))
    project_direct_user_memory(engine, TENANT, _user_source(
        engine, "I live in Tokyo for the next two weeks while on a work trip.", T2))
    rows = _residences(engine)
    assert set(rows) == {"Lisbon", "Tokyo"}
    assert rows["Lisbon"]["status"] == rows["Tokyo"]["status"] == "active"
    assert rows["Lisbon"]["valid_to"] is None
    assert parse_dt(rows["Tokyo"]["valid_to"]) == T2 + timedelta(days=14)

    facts = [Assertion.from_dict(row) for row in rows.values()]

    def current(as_of):
        digest = build_episodic_user_digest(facts, as_of=as_of)
        return {fact.value for fact in digest.facts if fact.category == "residence" and fact.is_current}

    assert current(T2 + timedelta(days=3)) == {"Tokyo"}
    assert current(T2 + timedelta(days=90)) == {"Lisbon"}
    assert current(None) == {"Lisbon"}  # the trip ended long before today

"""Erasure completeness on every engine: derived-record writes and merges, gate cases, re-capture after forget.

Local and SQLite always run; PostgreSQL runs when MNEMOSYNE_POSTGRES_DSN is set (a fresh tenant per test).
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence, Relation
from mnemosyne.sqlite_engine import SqliteEngine

T0 = datetime(2026, 11, 1, tzinfo=UTC)


@pytest.fixture(params=["local", "sqlite", "postgres"])
def store(request, tmp_path):
    if request.param == "local":
        engine = LocalMemoryEngine()
    elif request.param == "sqlite":
        engine = SqliteEngine(tmp_path / "store")
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
        pytest.importorskip("psycopg")
        from mnemosyne.postgres_engine import PostgresEngine

        engine = PostgresEngine(dsn)
    yield engine, f"fz-erase-{uuid4().hex[:12]}", request.param
    engine.close()


def _policy(tenant):
    return {"tenant": tenant, "allow_principals": ["alice"]}


def _say(engine, tenant, text, hours, branch="main"):
    return engine.append_evidence(Evidence(tenant, "alice", "user", "chat", text, trust_tier=1,
                                           created_at=T0 + timedelta(hours=hours), access_policy=_policy(tenant)),
                                  branch=branch)


def _edge(tenant, source, target, cids, predicate="owns"):
    return Relation(tenant, source, predicate, target, valid_from=T0, source_evidence_cids=list(cids),
                    access_policy=_policy(tenant))


def _relations(engine, tenant, branch="main"):
    return [row for row in engine.export_tenant(tenant)["relations"] if row.get("branch", "main") == branch]


def _erased(row):
    return (row["source"], row["predicate"], row["target"], row["source_evidence_cids"]) == (
        "[erased]", "erased", "[erased]", []) and row["valid_to"] is not None


# --- 1. relation writes and merges never re-add erased evidence -----------------------------------------


def test_a_stale_relation_write_never_re_adds_an_erased_source(store):
    engine, tenant, _ = store
    gone = _say(engine, tenant, "Ann owns a red boat.", 0)
    kept = _say(engine, tenant, "Ann sails her boat on Sundays.", 1)
    edge = _edge(tenant, "Ann", "red boat", [gone, kept])
    engine.add_relation(edge)
    stale = Relation.from_dict(edge.to_dict())  # held open across the erasure
    engine.forget(tenant, gone, "main", requested_by="test")
    engine.add_relation(stale)
    [row] = [row for row in _relations(engine, tenant) if row["id"] == edge.id]
    assert (row["source"], row["target"], row["source_evidence_cids"]) == ("Ann", "red boat", [kept])
    assert stale.source_evidence_cids == [gone, kept]  # the caller's object is left alone

    # An edge whose only source was erased lands as the tombstone forget leaves, never as the erased edge.
    orphan = _edge(tenant, "Ann", "the red boat", [gone], predicate="painted")
    engine.add_relation(orphan)
    [row] = [row for row in _relations(engine, tenant) if row["id"] == orphan.id]
    assert _erased(row)

    # An edge forget scrubbed stays scrubbed, whatever a stale copy cites.
    engine.forget(tenant, kept, "main", requested_by="test")
    engine.add_relation(Relation.from_dict(stale.to_dict()))
    [row] = [row for row in _relations(engine, tenant) if row["id"] == edge.id]
    assert _erased(row)
    assert "boat" not in str(_relations(engine, tenant))


@pytest.mark.parametrize("kind", ["scratch", "canary"])
def test_merging_a_branch_forked_before_an_erasure_never_re_adds_an_erased_edge(store, kind):
    engine, tenant, _ = store
    gone = _say(engine, tenant, "Bea owns a green kayak.", 0)
    kept = _say(engine, tenant, "Bea paddles her kayak daily.", 1)
    engine.add_relation(_edge(tenant, "Bea", "green kayak", [gone]))
    engine.add_relation(_edge(tenant, "Bea", "kayak", [gone, kept], predicate="paddles"))
    branch = f"fork-{uuid4().hex[:8]}"
    engine.branch(branch, "main", kind=kind, tenant_id=tenant)
    engine.add_relation(_edge(tenant, "Bea", "the kayak green", [gone], predicate="painted"), branch=branch)
    engine.forget(tenant, gone, "main", requested_by="test")
    engine.merge(branch, "main", tenant_id=tenant)
    main = _relations(engine, tenant)
    assert all(gone not in row["source_evidence_cids"] for row in main)
    assert "green" not in str(main)
    live = [row for row in main if not _erased(row)]
    assert [(row["predicate"], row["target"], row["source_evidence_cids"]) for row in live] == [
        ("paddles", "kayak", [kept])]


# --- the sweep: other derived writers never store a stale copy built on erased evidence ------------------


def test_a_stale_observation_or_model_citing_erased_evidence_lands_scrubbed(store):
    from mnemosyne.observations import Observation

    engine, tenant, _ = store
    gone = _say(engine, tenant, "Cleo keeps bees on the roof.", 0)
    kept = _say(engine, tenant, "Cleo sells honey at the market.", 1)
    engine.forget(tenant, gone, "main", requested_by="test")
    engine.observation_upsert(tenant, Observation(  # a synthesis begun before the erasure
        tenant_id=tenant, user_id="alice", subject="Cleo", topic="bees", observation_id="obs-bees",
        content="Cleo keeps bees on the roof and sells honey.", source_evidence_cids=[gone, kept]))
    [obs] = [obs for obs in engine.observation_list(tenant, status="all") if obs.observation_id == "obs-bees"]
    assert (obs.status, obs.content, obs.source_evidence_cids) == ("retracted", "[erased]", [])

    now = datetime.now(UTC).isoformat()
    saved = engine.save_mental_model_record(tenant, "model-bees", {
        "tenant_id": tenant, "branch": "main", "model_id": "model-bees", "owner_id": "alice", "name": "Cleo",
        "question": "What does Cleo keep?", "created_at": now, "updated_at": now, "status": "fresh", "scope": {},
        "revisions": [], "answer": "Cleo keeps bees on the roof.", "corpus_fingerprint": "f",
        "source_evidence_cids": [gone, kept]})
    assert (saved["answer"], saved["status"], saved["source_evidence_cids"], saved["version"]) == (
        None, "stale", [], 1)
    assert "roof" not in str(saved)


def test_a_stale_preference_or_entity_citing_erased_evidence_never_stores_it(store):
    from mnemosyne.models import Preference

    engine, tenant, _ = store
    gone = _say(engine, tenant, "Dov drinks oolong every night.", 0)
    kept = _say(engine, tenant, "Dov likes tea.", 1)
    engine.forget(tenant, gone, "main", requested_by="test")  # a preference/entity write begun before it lands after
    trimmed = engine.add_preference(Preference(tenant, "alice", "domain", "Dov likes tea.",
                                               source_evidence_cids=[gone, kept], access_policy=_policy(tenant)))
    blank = engine.add_preference(Preference(tenant, "alice", "domain", "Dov drinks oolong every night.",
                                             source_evidence_cids=[gone], access_policy=_policy(tenant)))
    prefs = {row["id"]: row for row in engine.export_tenant(tenant)["preferences"]}
    assert prefs[trimmed]["source_evidence_cids"] == [kept] and prefs[trimmed]["status"] == "active"
    assert (prefs[blank]["statement"], prefs[blank]["status"], prefs[blank]["source_evidence_cids"]) == (
        "[erased]", "retracted", [])

    assert engine.register_entity(tenant, "oolong habit", summary="drinks oolong every night",
                                  source_evidence_cids=[gone]) == {}
    row = engine.register_entity(tenant, "Dov", summary="likes tea", source_evidence_cids=[gone, kept])
    assert row["source_evidence_cids"] == [kept]
    assert "oolong" not in str(engine.export_tenant(tenant)["entities"])


def test_a_profile_entry_citing_erased_evidence_is_refused(tmp_path):
    from mnemosyne.mcp_tools import MemoryTools

    tools = MemoryTools(LocalMemoryEngine())
    tenant = "t-profile"
    cid = tools.capture(tenant, "alice", "user", "chat", "I prefer tea over coffee.")["cid"]
    tools.forget(tenant, cid)
    with pytest.raises(ValueError, match="erased evidence"):
        tools.profile_add(tenant, "alice", "explicit_preference", "Prefers tea over coffee.",
                          source_evidence_cids=[cid], role="operator", source_trust_tier=0)
    assert "tea" not in str([entry.to_dict() for entry in tools.user_model.entries.values()])


# --- 2. gate cases built on erased evidence are dropped -------------------------------------------------


def _runtime(engine, tenant, kind, tmp_path):
    if kind == "postgres":
        from mnemosyne.postgres_runtime_state import PostgresRuntimeState

        return PostgresRuntimeState(os.environ["MNEMOSYNE_POSTGRES_DSN"], tenant_id=tenant)
    from mnemosyne.runtime_state import RuntimeState

    return RuntimeState(tmp_path / "runtime.json", tenant_id=tenant)


def test_forget_drops_gate_cases_built_on_the_erased_words_and_keeps_the_rest(store, tmp_path):
    from mnemosyne.gate import RegressionCase
    from mnemosyne.mcp_tools import MemoryTools

    engine, tenant, kind = store
    state = _runtime(engine, tenant, kind, tmp_path)
    tools = MemoryTools(engine, runtime_state=state)
    secret = _say(engine, tenant, "My locker code is 4417 at the Riverside gym.", 0)
    _say(engine, tenant, "The Riverside gym opens at six.", 1)
    state.save_gate_cases([
        RegressionCase("built-on-secret", "locker", "What is my locker code?", "locker code is 4417", protected=True),
        RegressionCase("still-held", "gym", "When does the gym open?", "Riverside gym", protected=True),
        RegressionCase("synthetic", "x", "anything", "4417", origin="synthetic", mode="shadow"),
        RegressionCase("unrelated", "pets", "What pet?", "a grey cat"),
    ])
    report = tools.forget(tenant, secret)
    assert report["erased"] and report["dropped_gate_cases"] == ["built-on-secret"]
    remaining = [case.id for case in state.load_gate_cases()]
    assert sorted(remaining) == ["still-held", "synthetic", "unrelated"]
    assert "locker code" not in str([case.to_dict() for case in state.load_gate_cases()])


def test_residue_reports_then_drops_gate_cases_an_older_forget_left(store, tmp_path):
    from mnemosyne.gate import RegressionCase
    from mnemosyne.residue import residue_cleanup

    engine, tenant, kind = store
    state = _runtime(engine, tenant, kind, tmp_path)
    text = "My passport number ends in 0912."
    cid = _say(engine, tenant, text, 0)
    _say(engine, tenant, "I renewed a passport last spring.", 1)
    state.save_gate_cases([
        RegressionCase("whole-source", "passport", "passport?", text, protected=True),
        RegressionCase("still-held", "passport", "renewed?", "renewed a passport"),
    ])
    engine.forget(tenant, cid, "main", requested_by="test")  # an engine-level forget: the suite is untouched
    report = residue_cleanup(engine, state, skip_compaction=True)  # dry run by default
    assert report["counts"]["erased_gate_cases"] == 1 and report["samples"]["erased_gate_cases"] == ["whole-source"]
    assert len(state.load_gate_cases()) == 2
    applied = residue_cleanup(engine, state, apply=True, skip_compaction=True)
    assert applied["after"]["erased_gate_cases"] == 0
    assert [case.id for case in state.load_gate_cases()] == ["still-held"]


# --- 3. a fresh user statement after forget is stored under a new cid; replays stay blocked -------------


def test_a_fresh_user_statement_after_forget_gets_a_new_cid_and_replays_stay_blocked(store):
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.models import Assertion

    engine, tenant, _ = store
    tools = MemoryTools(engine)
    text = "I keep a red canoe at the lake."
    first = tools.capture(tenant, "alice", "user", "chat", text)
    tools.forget(tenant, first["cid"])

    replay = tools.capture(tenant, "alice", "user", "chat", text)  # no flag: a replay of erased words
    assert (replay["created"], replay["idempotent"]) == (False, False)
    fresh = tools.capture(tenant, "alice", "user", "chat", text, fresh_user_statement=True)
    assert fresh["created"] and fresh["cid"] != first["cid"]
    assert engine.evidence_is_erased(tenant, first["cid"])  # the old cid is never un-erased
    assert engine.get_evidence(tenant, fresh["cid"]).content == text
    again = tools.capture(tenant, "alice", "user", "chat", text, fresh_user_statement=True)
    assert (again["cid"], again["idempotent"], again["created"]) == (fresh["cid"], True, False)
    later = tools.capture(tenant, "alice", "user", "chat", text)  # an unflagged replay still meets the tombstone
    assert (later["created"], later["idempotent"]) == (False, False)

    # The new source is cited like any other.
    fact = Assertion(tenant_id=tenant, subject="user", predicate="keeps", object="a red canoe", user_id="alice",
                     source_evidence_cids=[fresh["cid"]], valid_from=T0, access_policy=_policy(tenant))
    engine.upsert_assertion(fact)
    [row] = [row for row in engine.export_tenant(tenant)["assertions"] if row["id"] == fact.id]
    assert (row["status"], row["source_evidence_cids"]) == ("active", [fresh["cid"]])

    # Forgetting the restatement too moves the next fresh statement on again.
    tools.forget(tenant, fresh["cid"])
    third = tools.capture(tenant, "alice", "user", "chat", text, fresh_user_statement=True)
    assert third["created"] and third["cid"] not in {first["cid"], fresh["cid"]}


@pytest.mark.parametrize("arguments", [
    {"actor": "assistant"}, {"mentioned_at": "2026-01-01T00:00:00+00:00"}, {"trust_tier": 2}])
def test_only_the_users_own_live_words_may_be_a_fresh_statement(arguments):
    from mnemosyne.mcp_tools import MemoryTools

    tools = MemoryTools(LocalMemoryEngine())
    with pytest.raises(ValueError, match="fresh_user_statement"):
        tools.capture(**{"tenant_id": "t", "user_id": "alice", "actor": "user", "source_type": "chat",
                         "content": "I keep a red canoe.", "fresh_user_statement": True, **arguments})


def test_a_chat_export_reimport_stays_blocked_after_a_fresh_statement(tmp_path):
    import json as jsonlib

    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.shared_profile import initialize_profile
    from tests.test_chat_export_import import claude_conversation, run_import, stored

    path = tmp_path / "profile.json"
    record = initialize_profile(path, user="lee")
    export = tmp_path / "conversations.json"
    export.write_text(jsonlib.dumps([claude_conversation()]), encoding="utf-8")
    run_import(path, export, "--apply")
    target = next(row for row in stored(record) if row.metadata["import_message_id"] == "claude.ai:m4")
    engine = SqliteEngine(record.store)
    try:
        tools = MemoryTools(engine)
        tools.forget(record.tenant_id, target.cid)
        fresh = tools.capture(record.tenant_id, record.user_id, "user", "chat", target.content, trust_tier=1,
                              fresh_user_statement=True)
        assert fresh["created"] and fresh["cid"] != target.cid
    finally:
        engine.close()

    again = run_import(path, export, "--apply")
    assert again["imported"] == 0 and again["not_stored"] == 1
    assert "claude.ai:m4" not in {row.metadata["import_message_id"] for row in stored(record)}
    engine = SqliteEngine(record.store)
    try:
        assert engine.evidence_is_erased(record.tenant_id, target.cid)
        assert engine.get_evidence(record.tenant_id, fresh["cid"]).content == target.content
    finally:
        engine.close()


@pytest.mark.parametrize("store", ["postgres"], indirect=True)
@pytest.mark.parametrize("record", ["assertion", "relation", "preference", "entity"])
def test_postgres_tombstones_cover_every_accepted_spelling_of_a_citation(store, record):
    from mnemosyne.models import Preference
    from tests.records import seed_assertion

    engine, tenant, _ = store
    gone = _say(engine, tenant, "Ann keeps orchids.", 0)
    engine.forget(tenant, gone)
    refs = [gone, "cidv1:" + gone, gone.upper()]
    if record == "entity":
        assert engine.register_entity(tenant, "orchids", source_evidence_cids=refs) == {}
        return
    if record == "relation":
        engine.add_relation(_edge(tenant, "Ann", "orchids", refs))
    elif record == "preference":
        engine.add_preference(Preference(tenant, "alice", "domain", "orchids", source_evidence_cids=refs))
    else:
        seed_assertion(engine, tenant, "Ann", "keeps", "orchids", user_id="alice", source_evidence_cids=refs)
    row, = engine.export_tenant(tenant)[record + "s"]
    assert not row["source_evidence_cids"]
    assert "orchids" not in str(row)


@pytest.mark.parametrize("store", ["postgres"], indirect=True)
@pytest.mark.parametrize("alias_in", ["request", "dependency"])
def test_forget_alias_cascades_through_canonical_dependencies(store, alias_in):
    from tests.records import seed_assertion

    engine, tenant, _ = store
    cid = _say(engine, tenant, "Ari shared the registry.", 0)
    alias = "cidv1:" + cid.upper()
    child = engine.append_evidence(Evidence(
        tenant, "alice", "assistant", "consolidation-summary", "Ari shared the registry.",
        metadata={"source_evidence_cids": [alias if alias_in == "dependency" else cid]},
    ))
    seed_assertion(engine, tenant, "Ari", "shared", "the registry", source_evidence_cids=[cid])
    assert engine.forget(tenant, alias if alias_in == "request" else cid)["erased"]
    assert engine.evidence_is_erased(tenant, child)
    row, = engine.export_tenant(tenant)["assertions"]
    assert row["status"] == "retracted" and row["object"] == "[erased]"


def test_bad_lineage_entry_does_not_mask_a_real_parent_during_forget(store):
    engine, tenant, _ = store
    cid = _say(engine, tenant, "Eva keeps a sketchbook.", 0)
    child = engine.append_evidence(Evidence(
        tenant, "alice", "assistant", "summary", "Eva keeps a sketchbook.",
        metadata={"summary": {"source_evidence_cids": [None, cid]}},
    ))
    engine.forget(tenant, cid)
    assert engine.evidence_is_erased(tenant, child)

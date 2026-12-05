"""Three-engine parity for the consolidation tenant-fact check, and the residue repair of legacy semantics damage.

Local and SQLite always run; PostgreSQL runs when MNEMOSYNE_POSTGRES_DSN is set (a fresh tenant per test).
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from mnemosyne.assertion_semantics import predicate_group_spellings
from mnemosyne.consolidation import ConsolidationJob, _PreparedFact
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Assertion, Evidence, Relation, utc_now
from mnemosyne.residue import _legacy_semantics, residue_cleanup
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
    yield engine, f"pl-sem-{uuid4().hex[:12]}", request.param
    engine.close()


def _policy(tenant):
    return {"tenant": tenant, "allow_principals": ["alice"]}


def _unowned(engine, tenant, obj, predicate="hosts", subject="Atlas", **extra):
    item = Assertion(tenant_id=tenant, subject=subject, predicate=predicate, object=obj, status="active",
                     trust_tier=3, valid_from=utc_now() - timedelta(days=1), access_policy={"tenant": tenant}, **extra)
    engine.upsert_assertion(item)
    return item.id


def _consolidate(engine, tenant, obj, predicate):
    cid = engine.append_evidence(Evidence(
        tenant, "alice", "tool", "learning_tool_result", f"Atlas {predicate.replace('_', ' ')} {obj}.", trust_tier=3,
        created_at=utc_now() - timedelta(minutes=5), access_policy=_policy(tenant),
        metadata={"tool_observation": {"name": "exec_command", "source": "tool", "command": "cat README.md",
                                       "cwd": "/work/Atlas", "exit_code": 0, "status": "completed",
                                       "output": f"Atlas {predicate} {obj}."}}))
    job = ConsolidationJob(tenant, "signature", "Atlas services", "Atlas", predicate, obj, [cid], trust_tier=3)
    _PreparedFact(job, None, _policy(tenant)).apply(engine, "main")


def _rows(engine, tenant):
    return engine.export_tenant(tenant)["assertions"]


def test_group_spellings_cover_every_spelling_and_polarity_of_one_slot():
    stored = ["hosts", "host", "does_not_host", "never_hosts", "hosted_by", "runs", "hosts"]
    assert predicate_group_spellings("hosts", stored) == ["hosts", "host", "does_not_host", "never_hosts"]
    assert predicate_group_spellings("run", stored) == ["runs"]


def test_tenant_fact_is_current_reads_the_whole_group(store):
    engine, tenant, _ = store
    _unowned(engine, tenant, "the dashboard")
    _unowned(engine, tenant, "Debian", predicate="runs")
    engine.upsert_assertion(Assertion(tenant_id=tenant, subject="Atlas", predicate="owns", object="a key", user_id="bob",
                                      access_policy={"tenant": tenant}))
    _unowned(engine, tenant, "staging", predicate="deploys", scope={"workspace": "/w"})
    current = engine.tenant_fact_is_current
    assert current(tenant, "main", "Atlas", "host", None)  # another spelling of the same slot
    assert current(tenant, "main", "Atlas", "does_not_host", "the dashboard")  # a negation retracts it
    assert current(tenant, "main", "Atlas", "host", "The dashboard.")  # joins the same value
    assert not current(tenant, "main", "Atlas", "hosts", "the wiki")  # an additive sibling sits beside it
    assert current(tenant, "main", "Atlas", "run", "Fedora")  # a host runs one system: revises
    assert not current(tenant, "main", "Atlas", "own", None)  # owned facts are not the tenant's
    assert not current(tenant, "main", "Atlas", "deploy", None)  # nor scoped ones
    assert not current(tenant, "main", "Nobody", "hosts", None)


@pytest.mark.parametrize("seeded,predicate,obj", [
    ("hosts", "does_not_host", "the dashboard"),  # negation, another spelling
    ("runs", "run", "Fedora"),  # exclusive for a host, another spelling
])
def test_consolidation_revises_an_unowned_fact_under_another_spelling(store, seeded, predicate, obj):
    engine, tenant, _ = store
    old = _unowned(engine, tenant, "the dashboard" if seeded == "hosts" else "Debian", predicate=seeded)
    _consolidate(engine, tenant, obj, predicate)
    rows = {row["id"]: row for row in _rows(engine, tenant)}
    assert rows.pop(old)["status"] == "superseded"
    [new] = rows.values()
    assert (new["predicate"], new["status"], new["user_id"]) == (predicate, "active", None)


# --- residue repair of legacy semantics damage ----------------------------------------------------------


def _say(engine, tenant, text, hours):
    return engine.append_evidence(Evidence(tenant, "alice", "user", "chat", text, trust_tier=1,
                                           created_at=T0 + timedelta(hours=hours), access_policy=_policy(tenant)))


def _legacy(engine, tenant, subject, predicate, obj, cid, hours, **fields):
    """A row as the old rules wrote it, with the edge consolidation writes beside it."""
    calibration = fields.pop("calibration", {"projection_kind": "consolidated_fact"})
    item = Assertion(tenant_id=tenant, subject=subject, predicate=predicate, object=obj, user_id="alice",
                     source_evidence_cids=[cid], valid_from=T0 + timedelta(hours=hours), access_policy=_policy(tenant),
                     calibration=calibration, **fields)
    engine.add_relation(Relation(tenant, subject, predicate, obj, source_evidence_cids=[cid],
                                 valid_from=item.valid_from, access_policy=_policy(tenant)))
    engine.upsert_assertion(item)
    return item


def _supersede(engine, loser, winner):
    """The old exclusive rule: the loser ends where its sibling began and its edge closes with it."""
    engine.upsert_assertion(Assertion.from_dict({**loser.to_dict(), "status": "superseded",
                                                 "valid_to": winner.valid_from.isoformat(), "superseded_by": winner.id}))


def _repair(engine, tenant, kind, apply):
    """Postgres runs the per-tenant step: residue_cleanup walks every tenant of the shared test database."""
    if kind != "postgres":
        return residue_cleanup(engine, apply=apply, skip_compaction=True)
    counts = {"numbered_name_facts": 0, "person_run_supersessions": 0}
    samples: dict[str, list[str]] = {}
    _legacy_semantics(engine, tenant, counts, samples, apply)
    return {"counts": counts, "samples": samples}


def _numbered_store(engine, tenant):
    perth, berlin, oslo = (_say(engine, tenant, f"Entity {n} lives in {city}.", hours)
                           for n, city, hours in ((5, "Perth", 0), (7, "Berlin", 1), (9, "Oslo", 2)))
    first = _legacy(engine, tenant, "Entity", "lives in", "Perth", perth, 0)
    second = _legacy(engine, tenant, "Entity", "lives in", "Berlin", berlin, 1)  # revised the sibling's residence
    erased = _legacy(engine, tenant, "Entity", "lives in", "Oslo", oslo, 2)
    engine.forget(tenant, oslo, "main", requested_by="test")
    whole = _legacy(engine, tenant, "Apollo 11", "landed on", "Moon",
                    _say(engine, tenant, "Apollo 11 landed on Moon.", 3), 3)
    return first, second, erased, whole


def _audited(engine, monkeypatch):
    events = []
    real = engine.record_audit_event
    monkeypatch.setattr(engine, "record_audit_event", lambda *a, **k: (events.append(a[2:4]), real(*a, **k))[1])
    return events


def test_numbered_name_facts_are_rederived_from_their_sources(store, monkeypatch):
    engine, tenant, kind = store
    first, second, erased, whole = _numbered_store(engine, tenant)
    before = {row["id"]: row["status"] for row in _rows(engine, tenant)}
    assert before[first.id] == "superseded" and before[second.id] == "active"

    dry = _repair(engine, tenant, kind, apply=False)
    assert dry["counts"]["numbered_name_facts"] == 2
    assert set(dry["samples"]["numbered_name_facts"]) == {first.id, second.id}
    assert {row["id"]: row["status"] for row in _rows(engine, tenant)} == before  # the scan changes nothing

    events = _audited(engine, monkeypatch)
    _repair(engine, tenant, kind, apply=True)
    assert {("withdraw_assertion", first.id), ("withdraw_assertion", second.id)} <= set(events)
    rows = {row["id"]: row for row in _rows(engine, tenant)}
    for damaged in (first, second):  # kept with custody, never deleted
        assert rows[damaged.id]["status"] == "retracted"
        assert rows[damaged.id]["calibration"]["withdrawn_reason"] == "numbered_name_rederived"
    assert rows[whole.id]["status"] == "active"
    assert rows[erased.id]["status"] == "retracted"  # the forget retracted it; the repair never re-reads it
    current = {(row["subject"], row["object"]): row for row in rows.values() if row["status"] == "active"}
    assert set(current) == {("Entity 5", "Perth"), ("Entity 7", "Berlin"), ("Apollo 11", "Moon")}
    rederived = current[("Entity 5", "Perth")]
    assert rederived["user_id"] == "alice" and rederived["source_evidence_cids"] == first.source_evidence_cids
    assert rederived["calibration"]["projection_kind"] == "consolidated_fact"
    assert not any(row["subject"].startswith("Entity 9") for row in rows.values())  # erased content stays erased
    live = {(edge["source"], edge["target"]) for edge in engine.export_tenant(tenant)["relations"]
            if edge["valid_to"] is None and not (edge["access_policy"] or {}).get("expires_at")}
    assert ("Entity", "Berlin") not in live and {("Entity 5", "Perth"), ("Entity 7", "Berlin")} <= live
    assert _repair(engine, tenant, kind, apply=False)["counts"]["numbered_name_facts"] == 0


def _run_store(engine, tenant):
    say = {text: _say(engine, tenant, text, hours) for text, hours in (
        ("My sister is Sarah.", 0), ("I run a blog.", 1), ("I run a podcast.", 2), ("Sarah runs a bakery.", 3),
        ("Sarah runs a cafe.", 4), ("Atlas runs Debian.", 5), ("Atlas runs Fedora.", 6),
        ("I run a shop.", 7), ("I do not run a shop.", 8), ("I run a stall.", 9), ("I run a kiosk.", 10))}
    direct = {"epistemic_class": "direct_user"}
    _legacy(engine, tenant, "user", "has_family", "Sarah", say["My sister is Sarah."], 0, scope={"relation": "sister"},
            calibration={**direct, "entity_kind": "person", "entity_mentions": ["Sarah"]})
    pairs = {}
    for subject, older, newer, base in (("user", "a blog", "a podcast", 1), ("Sarah", "a bakery", "a cafe", 3),
                                        ("Atlas", "Debian", "Fedora", 5), ("user", "a stall", "a kiosk", 9)):
        verb = "run" if subject == "user" else "runs"
        prefix = "I run" if subject == "user" else f"{subject} runs"
        loser = _legacy(engine, tenant, subject, verb, older, say[f"{prefix} {older}."], base, calibration=direct)
        winner = _legacy(engine, tenant, subject, verb, newer, say[f"{prefix} {newer}."], base + 1, calibration=direct)
        if subject != "Atlas":  # the host's revision is what today's rule writes too
            _supersede(engine, loser, winner)
        pairs[subject, older] = loser
    shop = _legacy(engine, tenant, "user", "run", "a shop", say["I run a shop."], 7, calibration=direct)
    _legacy(engine, tenant, "user", "does_not_run", "a shop", say["I do not run a shop."], 8, calibration=direct)
    pairs["user", "a shop"] = shop
    engine.forget(tenant, say["I run a kiosk."], "main", requested_by="test")  # the stall reopens through erasure
    return pairs


def test_person_run_facts_superseded_by_a_sibling_are_reopened(store, monkeypatch):
    engine, tenant, kind = store
    pairs = _run_store(engine, tenant)
    status = {row["id"]: row["status"] for row in _rows(engine, tenant)}
    blog, bakery, debian, shop, stall = (pairs[key].id for key in (
        ("user", "a blog"), ("Sarah", "a bakery"), ("Atlas", "Debian"), ("user", "a shop"), ("user", "a stall")))
    assert status[blog] == status[bakery] == status[debian] == status[shop] == "superseded"
    assert status[stall] == "active"  # the erasure path already reopened it

    dry = _repair(engine, tenant, kind, apply=False)
    assert dry["counts"]["person_run_supersessions"] == 2
    assert set(dry["samples"]["person_run_supersessions"]) == {blog, bakery}

    events = _audited(engine, monkeypatch)
    _repair(engine, tenant, kind, apply=True)
    assert {("reopen_assertion", blog), ("reopen_assertion", bakery)} <= set(events)
    rows = {row["id"]: row for row in _rows(engine, tenant)}
    for reopened in (blog, bakery):
        assert rows[reopened]["status"] == "active" and rows[reopened]["valid_to"] is None
        assert rows[reopened]["superseded_by"] is None
    assert rows[bakery]["calibration"]["subject_kind"] == "person"  # later writes keep it beside its sibling
    assert rows[debian]["status"] == rows[shop]["status"] == "superseded"  # a host, and a real retraction
    edges = {(edge["source"], edge["target"]): edge for edge in engine.export_tenant(tenant)["relations"]}
    assert edges["user", "a blog"]["valid_to"] is None and edges["Sarah", "a bakery"]["valid_to"] is None
    assert edges["Atlas", "Debian"]["valid_to"] is not None
    assert _repair(engine, tenant, kind, apply=False)["counts"]["person_run_supersessions"] == 0
    # A later sibling, typed as formation types it today, stays beside the reopened row.
    engine.upsert_assertion(Assertion(tenant_id=tenant, subject="Sarah", predicate="runs", object="a gym",
                                      user_id="alice", valid_from=T0 + timedelta(days=1),
                                      access_policy=_policy(tenant), calibration={"subject_kind": "person"}))
    assert {row["object"] for row in _rows(engine, tenant)
            if row["subject"] == "Sarah" and row["status"] == "active"} == {"a bakery", "a cafe", "a gym"}


def test_person_run_facts_the_user_replaced_on_purpose_stay_superseded(store):
    engine, tenant, kind = store
    direct = {"epistemic_class": "direct_user"}
    newsletter = _legacy(engine, tenant, "user", "run", "a newsletter", _say(engine, tenant, "I run a newsletter.", 0),
                         0, calibration=direct)
    _legacy(engine, tenant, "user", "run", "a zine", _say(engine, tenant, "I run a zine.", 1), 1,
            calibration={**direct, "replaces_assertion_id": newsletter.id})  # MCP supersede
    club = _legacy(engine, tenant, "user", "run", "a club", _say(engine, tenant, "I run a club.", 2), 2,
                   calibration=direct)
    fix = engine.append_evidence(Evidence(tenant, "alice", "user", "correction", "I run a league, not a club.",
                                          trust_tier=0, created_at=T0 + timedelta(hours=3),
                                          access_policy=_policy(tenant)))
    league = _legacy(engine, tenant, "user", "run", "a league", fix, 3, calibration=direct, trust_tier=0)
    _supersede(engine, club, league)  # the old exclusive rule applied to the correction
    status = {row["id"]: row["status"] for row in _rows(engine, tenant)}
    assert status[newsletter.id] == status[club.id] == "superseded"
    assert _repair(engine, tenant, kind, apply=True)["counts"]["person_run_supersessions"] == 0
    status = {row["id"]: row["status"] for row in _rows(engine, tenant)}
    assert status[newsletter.id] == status[club.id] == "superseded"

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
from mnemosyne.gate import RegressionCase
from mnemosyne.models import Assertion, Evidence, Relation, utc_now
from mnemosyne.residue import CATEGORIES, _legacy_semantics, _rederive, residue_cleanup
from mnemosyne.runtime_state import RuntimeState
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


def _say(engine, tenant, text, hours, source_type="chat"):
    return engine.append_evidence(Evidence(tenant, "alice", "user", source_type, text, trust_tier=1,
                                           created_at=T0 + timedelta(hours=hours), access_policy=_policy(tenant)))


def _legacy(engine, tenant, subject, predicate, obj, cid, hours, **fields):
    """A row as the old rules wrote it, with the edge consolidation writes beside it."""
    calibration = fields.pop("calibration", {"projection_kind": "consolidated_fact"})
    cids = [cid] if isinstance(cid, str) else list(cid)
    item = Assertion(tenant_id=tenant, subject=subject, predicate=predicate, object=obj, user_id="alice",
                     source_evidence_cids=cids, valid_from=T0 + timedelta(hours=hours), access_policy=_policy(tenant),
                     calibration=calibration, **fields)
    engine.add_relation(Relation(tenant, subject, predicate, obj, source_evidence_cids=cids,
                                 valid_from=item.valid_from, access_policy=_policy(tenant)))
    engine.upsert_assertion(item)
    return item


def _supersede(engine, loser, winner):
    """The old exclusive rule: the loser ends where its sibling began and its edge closes with it."""
    engine.upsert_assertion(Assertion.from_dict({**loser.to_dict(), "status": "superseded",
                                                 "valid_to": winner.valid_from.isoformat(), "superseded_by": winner.id}))


def _repair(engine, tenant, kind, apply, state=None):
    """Postgres runs the per-tenant step: residue_cleanup walks every tenant of the shared test database."""
    if kind != "postgres":
        return residue_cleanup(engine, state, apply=apply, skip_compaction=True)
    counts = dict.fromkeys(CATEGORIES, 0)
    samples: dict[str, list[str]] = {}
    _rederive(engine, tenant, counts, samples, apply)
    _legacy_semantics(engine, tenant, counts, samples, apply,
                      gate_cases=state.load_gate_cases() if state is not None else None)
    listed = samples.pop("unmarked_consolidated_facts_candidates", None)
    refused = {key[:-len("_refused")]: samples.pop(key) for key in list(samples) if key.endswith("_refused")}
    return {"counts": counts, "samples": samples, **({"refused": refused} if refused else {}),
            **({"candidates": {"unmarked_consolidated_facts": listed}} if listed else {})}


def _gate_state(tmp_path, *cases):
    """Runtime state holding the promotion gate's cases, as the queue worker loads them."""
    state = RuntimeState(tmp_path / "runtime.json")
    state.save_gate_cases([RegressionCase(id=f"case-{query}", signature=query.lower(), query=query,
                                          expected_substring=expected, protected=True) for query, expected in cases])
    return state


def _numbered_store(engine, tenant):
    perth, berlin, oslo = (_say(engine, tenant, f"Entity {n} lives in {city}.", hours)
                           for n, city, hours in ((5, "Perth", 0), (7, "Berlin", 1), (9, "Oslo", 2)))
    # An independent second source: today's gate promotes only externally corroborated facts.
    noted = _say(engine, tenant, "Entity 5 lives in Perth, as noted.", 0.5, source_type="episode")
    first = _legacy(engine, tenant, "Entity", "lives in", "Perth", [perth, noted], 0)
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


def test_numbered_name_facts_are_rederived_through_todays_gate(store, monkeypatch, tmp_path):
    engine, tenant, kind = store
    state = _gate_state(tmp_path, ("Entity 5", "Perth"))
    first, second, erased, whole = _numbered_store(engine, tenant)
    before = {row["id"]: row["status"] for row in _rows(engine, tenant)}
    assert before[first.id] == "superseded" and before[second.id] == "active"

    dry = _repair(engine, tenant, kind, apply=False)
    assert dry["counts"]["numbered_name_facts"] == 2
    assert set(dry["samples"]["numbered_name_facts"]) == {first.id, second.id}
    assert {row["id"]: row["status"] for row in _rows(engine, tenant)} == before  # the scan changes nothing

    events = _audited(engine, monkeypatch)
    report = _repair(engine, tenant, kind, apply=True, state=state)
    assert {("withdraw_assertion", first.id), ("withdraw_assertion", second.id)} <= set(events)
    # "Entity 7 lives in Berlin" has one source: the corroboration rail refuses it, so it is reported, not written.
    assert ("rederive_refused", second.id) in events and ("rederive_refused", first.id) not in events
    assert report["refused"] == {"numbered_name_facts": [second.id]}
    rows = {row["id"]: row for row in _rows(engine, tenant)}
    for damaged in (first, second):  # kept with custody, never deleted
        assert rows[damaged.id]["status"] == "retracted"
        assert rows[damaged.id]["calibration"]["withdrawn_reason"] == "numbered_name_rederived"
    assert rows[whole.id]["status"] == "active"
    assert rows[erased.id]["status"] == "retracted"  # the forget retracted it; the repair never re-reads it
    current = {(row["subject"], row["object"]): row for row in rows.values() if row["status"] == "active"}
    assert set(current) == {("Entity 5", "Perth"), ("Apollo 11", "Moon")}
    rederived = current[("Entity 5", "Perth")]
    assert rederived["user_id"] == "alice" and set(rederived["source_evidence_cids"]) == set(first.source_evidence_cids)
    assert rederived["calibration"]["projection_kind"] == "consolidated_fact"
    assert not any(row["subject"].startswith(("Entity 7", "Entity 9")) for row in rows.values())
    live = {(edge["source"], edge["target"]) for edge in engine.export_tenant(tenant)["relations"]
            if edge["valid_to"] is None and not (edge["access_policy"] or {}).get("expires_at")}
    assert ("Entity", "Berlin") not in live and ("Entity 7", "Berlin") not in live and ("Entity 5", "Perth") in live
    assert _repair(engine, tenant, kind, apply=False, state=state)["counts"]["numbered_name_facts"] == 0


def test_numbered_name_facts_with_no_gate_case_are_withdrawn_and_reported(store):
    engine, tenant, kind = store
    first, second, _, _ = _numbered_store(engine, tenant)
    report = _repair(engine, tenant, kind, apply=True)  # no gate cases: today's gate promotes nothing
    assert sorted(report["refused"]["numbered_name_facts"]) == sorted([first.id, second.id])
    assert not any(row["subject"].startswith("Entity ") and row["status"] == "active" for row in _rows(engine, tenant))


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


def test_person_run_facts_a_more_trusted_sibling_superseded_stay_superseded(store):
    engine, tenant, kind = store
    direct = {"epistemic_class": "direct_user"}
    stall = _legacy(engine, tenant, "user", "run", "a stall", _say(engine, tenant, "I run a stall.", 0), 0,
                    calibration=direct, trust_tier=3)
    kiosk = _legacy(engine, tenant, "user", "run", "a kiosk", _say(engine, tenant, "I run a kiosk.", 1), 1,
                    calibration=direct, trust_tier=1)
    _supersede(engine, stall, kiosk)  # the old exclusive rule, by a more trusted sibling
    assert _repair(engine, tenant, kind, apply=True)["counts"]["person_run_supersessions"] == 0
    assert {row["id"]: row["status"] for row in _rows(engine, tenant)}[stall.id] == "superseded"


# --- an upsert never clears a stored row's end unless it reopens it ----------------------------------------


def _row(engine, tenant, identifier):
    return next(row for row in _rows(engine, tenant) if row["id"] == identifier)


def _end(row, name):
    from mnemosyne.models import parse_dt

    moment = parse_dt(row[name])
    return None if moment is None else moment.astimezone(UTC)


def test_a_stale_copy_never_clears_an_end_and_only_reopen_does(store):
    engine, tenant, _ = store
    end = T0 + timedelta(days=2)
    rows = {}
    for subject in ("Ann", "Bob"):
        item = Assertion(tenant_id=tenant, subject=subject, predicate="owns", object="a boat", user_id="alice",
                         status="active", valid_from=T0, access_policy=_policy(tenant))
        engine.upsert_assertion(item)
        rows[subject] = item
    stale_ann, stale_bob = (Assertion.from_dict(rows[key].to_dict()) for key in ("Ann", "Bob"))  # copies held open
    engine.upsert_assertion(Assertion.from_dict({**stale_ann.to_dict(), "status": "retracted",
                                                 "expired_at": end.isoformat()}))
    engine.upsert_assertion(Assertion.from_dict({**stale_bob.to_dict(), "status": "superseded",
                                                 "valid_to": end.isoformat(), "superseded_by": str(uuid4())}))

    for stale in (stale_ann, stale_bob):  # re-upserting the open copies: the ends and closed statuses hold
        engine.upsert_assertion(Assertion.from_dict({**stale.to_dict(), "confidence": 0.9}))
    ann, bob = _row(engine, tenant, stale_ann.id), _row(engine, tenant, stale_bob.id)
    assert (ann["status"], _end(ann, "expired_at"), ann["confidence"]) == ("retracted", end, 0.9)
    assert (bob["status"], _end(bob, "valid_to")) == ("superseded", end) and bob["superseded_by"]

    later, earlier = end + timedelta(days=1), end - timedelta(days=1)
    engine.upsert_assertion(Assertion.from_dict({**stale_ann.to_dict(), "status": "retracted",
                                                 "expired_at": later.isoformat()}))  # loosening is clearing too
    engine.upsert_assertion(Assertion.from_dict({**stale_bob.to_dict(), "status": "superseded",
                                                 "valid_to": earlier.isoformat()}))  # tightening is allowed
    assert _end(_row(engine, tenant, stale_ann.id), "expired_at") == end
    assert _end(_row(engine, tenant, stale_bob.id), "valid_to") == earlier

    for stale in (stale_ann, stale_bob):  # the explicit un-supersede path
        engine.upsert_assertion(stale, reopen=True)
    for identifier in (stale_ann.id, stale_bob.id):
        row = _row(engine, tenant, identifier)
        assert (row["status"], row["valid_to"], row["expired_at"], row["superseded_by"]) == ("active", None, None, None)


# --- synthesized observations filed under a numeral-less key --------------------------------------------


def test_numbered_name_observations_are_resynthesized_under_the_numbered_key(store, tmp_path):
    from mnemosyne.observations import Observation

    engine, tenant, kind = store
    perth = _say(engine, tenant, "Entity 5 lives in Perth.", 0)
    apollo = _say(engine, tenant, "Apollo 11 landed on Moon.", 1)
    old, whole = str(uuid4()), str(uuid4())
    for identifier, subject, topic, content, cid in ((old, "entity", "lives_in", "Entity lives in Perth", perth),
                                                     (whole, "apollo-11", "landed_on", "Apollo 11 landed on Moon", apollo)):
        engine.observation_upsert(tenant, Observation(tenant_id=tenant, observation_id=identifier, user_id="alice",
                                                      subject=subject, topic=topic, content=content,
                                                      source_evidence_cids=[cid], access_policy=_policy(tenant)), "main")

    dry = _repair(engine, tenant, kind, apply=False)
    assert dry["counts"]["numbered_name_observations"] == 1 and dry["samples"]["numbered_name_observations"] == [old]
    assert engine.observation_get(tenant, old).status == "active"  # dry run by default

    _repair(engine, tenant, kind, apply=True)
    assert engine.observation_get(tenant, old).status == "retracted"
    assert engine.observation_get(tenant, old).source_evidence_cids == [perth]  # custody kept
    assert engine.observation_get(tenant, whole).status == "active"
    [rekeyed] = engine.observation_list(tenant, "main", subject="entity-5", topic="lives_in")
    assert rekeyed.content.startswith("Entity 5 lives in Perth") and rekeyed.source_evidence_cids == [perth]
    assert _repair(engine, tenant, kind, apply=False)["counts"]["numbered_name_observations"] == 0


def test_reprojection_corrects_an_excluded_citation_without_exporting_the_tenant(store, monkeypatch):
    from mnemosyne import memory_formation as formation

    engine, tenant, _ = store
    quote = "I work at Globex."
    text = f"> {quote}\n{quote}"
    cid = _say(engine, tenant, text, 0)
    with monkeypatch.context() as legacy:
        legacy.setattr(formation, "_clause_offsets", lambda _: {quote: 2})
        [identifier] = formation.project_direct_user_memory(engine, tenant, cid)["assertion_ids"]
    assert _row(engine, tenant, identifier)["calibration"]["source_spans"][0]["start"] == 2

    with monkeypatch.context() as scoped:
        scoped.setattr(engine, "export_tenant", lambda *_: pytest.fail("a scoped repair read the full tenant archive"))
        repair = formation.reproject_direct_user_memory(engine, tenant, cid)
        again = formation.reproject_direct_user_memory(engine, tenant, cid)
    row = _row(engine, tenant, identifier)
    assert repair["retired_assertion_ids"] == [identifier] and row["status"] == "active"
    assert row["calibration"]["source_spans"] == [
        {"cid": cid, "quote": quote, "start": text.rindex(quote), "end": len(text)}
    ]
    assert again["retired_assertion_ids"] == [] and again["retired_relation_ids"] == []


def test_reprojection_regenerates_a_retired_fact_under_its_own_id(store, monkeypatch):
    from mnemosyne import semantic_memory
    from mnemosyne.memory_formation import project_direct_user_memory, reproject_direct_user_memory

    engine, tenant, _ = store
    monkeypatch.setattr(semantic_memory, "DERIVATION_VERSION", "semantic-memory-v2")  # an older projection
    cid = _say(engine, tenant, "I work at Globex.", 0)
    project_direct_user_memory(engine, tenant, cid)
    [old] = [row for row in _rows(engine, tenant) if row["status"] == "active"]
    monkeypatch.undo()
    assert reproject_direct_user_memory(engine, tenant, cid)["retired_assertion_ids"] == [old["id"]]
    row = _row(engine, tenant, old["id"])  # the tombstone is reopened by its regeneration, not left retracted
    assert (row["status"], row["expired_at"], row["object"]) == ("active", None, "Globex")
    assert row["calibration"]["derivation_version"] == semantic_memory.DERIVATION_VERSION


def test_a_stale_copy_never_brings_back_an_erased_fact(store):
    engine, tenant, _ = store
    cid = _say(engine, tenant, "Ann owns a red boat.", 0)
    item = Assertion(tenant_id=tenant, subject="Ann", predicate="owns", object="a red boat", user_id="alice",
                     source_evidence_cids=[cid], valid_from=T0, access_policy=_policy(tenant),
                     calibration={"source_quote": "Ann owns a red boat."})
    engine.upsert_assertion(item)
    stale = Assertion.from_dict(item.to_dict())  # held open across the erasure
    engine.forget(tenant, cid, "main", requested_by="test")
    for reopen in (False, True):  # erasure is final, even on the reopen path
        engine.upsert_assertion(Assertion.from_dict(stale.to_dict()), reopen=reopen)
        row = _row(engine, tenant, item.id)
        assert (row["status"], row["subject"], row["object"], row["source_evidence_cids"]) == (
            "retracted", "[erased]", "[erased]", [])
        assert row["calibration"]["dependency_erased"] and "source_quote" not in row["calibration"]
        assert row["expired_at"] is not None


# --- a stale copy never re-adds erased evidence; an existing id is replaced alike on every engine --------


def test_a_stale_copy_of_a_partly_erased_row_never_re_adds_the_erased_source(store):
    engine, tenant, _ = store
    gone = _say(engine, tenant, "Ann owns a red boat.", 0)
    kept = _say(engine, tenant, "Ann sails her boat on Sundays.", 1)
    item = Assertion(tenant_id=tenant, subject="Ann", predicate="owns", object="a red boat", user_id="alice",
                     source_evidence_cids=[gone, kept], valid_from=T0, access_policy=_policy(tenant),
                     calibration={"source_quote": "Ann owns a red boat.",
                                  "support_spans": [{"cid": gone, "start": 0, "end": 20, "quote": "Ann owns a red boat."},
                                                    {"cid": kept, "start": 0, "end": 12, "quote": "Ann sails he"}]})
    engine.upsert_assertion(item)
    stale = Assertion.from_dict(item.to_dict())  # held open across the erasure
    engine.forget(tenant, gone, "main", requested_by="test")
    for reopen in (False, True):
        engine.upsert_assertion(Assertion.from_dict(stale.to_dict()), reopen=reopen)
        row = _row(engine, tenant, item.id)
        assert (row["status"], row["object"], row["source_evidence_cids"]) == ("active", "a red boat", [kept])
        assert "source_quote" not in row["calibration"]
        assert [span["cid"] for span in row["calibration"]["support_spans"]] == [kept]
        assert gone not in str(row)

    # A row whose only source was erased lands as the tombstone forget leaves, never as the erased fact.
    orphan = Assertion(tenant_id=tenant, subject="Ann", predicate="painted", object="the red boat", user_id="alice",
                       source_evidence_cids=[gone], valid_from=T0, access_policy=_policy(tenant),
                       calibration={"source_quote": "Ann owns a red boat."})
    engine.upsert_assertion(orphan)
    row = _row(engine, tenant, orphan.id)
    assert (row["status"], row["subject"], row["predicate"], row["object"], row["source_evidence_cids"]) == (
        "retracted", "[erased]", "erased", "[erased]", [])
    assert row["calibration"]["dependency_erased"] and "source_quote" not in row["calibration"]
    assert row["expired_at"] is not None


def test_merge_copies_only_live_evidence_missing_from_its_destination(store):
    engine, tenant, _ = store
    existing = _say(engine, tenant, "The ticket is for Tuesday.", 0)
    engine.branch("draft", tenant_id=tenant)
    gone, fresh = [engine.append_evidence(Evidence(tenant, "alice", "user", "chat", text), "draft")
                   for text in ("The old gate was A3.", "The new gate is C9.")]
    assert engine.forget(tenant, gone, branch="draft", requested_by="alice")["erased"]
    assert engine.merge("draft", tenant_id=tenant).evidence_added == 1
    assert engine.merge("draft", tenant_id=tenant).evidence_added == 0
    assert engine.get_evidence(tenant, gone) is None
    assert {row["cid"] for row in engine.export_tenant(tenant)["evidence"]
            if row["branch"] == "main"} == {existing, fresh}


@pytest.mark.parametrize("kind", ["scratch", "canary"])
def test_merging_a_branch_forked_before_an_erasure_never_re_adds_the_erased_source(store, kind):
    engine, tenant, _ = store
    gone = _say(engine, tenant, "Bea owns a green kayak.", 0)
    kept = _say(engine, tenant, "Bea paddles her kayak daily.", 1)
    item = Assertion(tenant_id=tenant, subject="Bea", predicate="owns", object="a green kayak", user_id="alice",
                     source_evidence_cids=[gone, kept], valid_from=T0, access_policy=_policy(tenant),
                     calibration={"source_quote": "Bea owns a green kayak."})
    engine.upsert_assertion(item)
    branch = f"fork-{uuid4().hex[:8]}"
    engine.branch(branch, "main", kind=kind, tenant_id=tenant)
    engine.upsert_assertion(Assertion(  # new on the branch, citing only what main erases next
        tenant_id=tenant, subject="Bea", predicate="painted", object="the kayak green", user_id="alice",
        source_evidence_cids=[gone], valid_from=T0, access_policy=_policy(tenant)), branch=branch)
    engine.forget(tenant, gone, "main", requested_by="test")
    engine.merge(branch, "main", tenant_id=tenant)
    main = [row for row in _rows(engine, tenant) if row["branch"] == "main"]
    assert all(gone not in row["source_evidence_cids"] and "green" not in str(row["calibration"]) for row in main)
    assert {row["object"] for row in main if row["status"] == "active"} == {"a green kayak"}
    assert _row(engine, tenant, item.id)["source_evidence_cids"] == [kept]


def test_re_upserting_an_existing_id_replaces_its_content_on_every_engine(store):
    engine, tenant, _ = store
    item = Assertion(tenant_id=tenant, subject="Cy", predicate="drives", object="a van", user_id="alice",
                     valid_from=T0, scope={"place": "home"}, access_policy=_policy(tenant))
    engine.upsert_assertion(item)
    later = T0 + timedelta(days=3)
    engine.upsert_assertion(Assertion.from_dict({
        **item.to_dict(), "subject": "Cyrus", "predicate": "rides", "object": "a bike",
        "scope": {"place": "work"}, "valid_from": later.isoformat(), "version": 4}))
    row = _row(engine, tenant, item.id)
    assert (row["subject"], row["predicate"], row["object"], row["user_id"], row["scope"], row["version"]) == (
        "Cyrus", "rides", "a bike", "alice", {"place": "work"}, 4)
    assert _end(row, "valid_from") == later


# --- merge carries an explicit reopen, never a stale copy's missing end --------------------------------


def _closed(engine, tenant, subject, expired_at):
    item = Assertion(tenant_id=tenant, subject=subject, predicate="owns", object="a cabin", user_id="alice",
                     status="active", valid_from=T0, access_policy=_policy(tenant))
    engine.upsert_assertion(item)
    if expired_at is not None:
        _retract(engine, item, expired_at)
    return item


def _retract(engine, item, expired_at, branch="main"):
    engine.upsert_assertion(Assertion.from_dict({**item.to_dict(), "status": "retracted",
                                                 "expired_at": expired_at.isoformat()}), branch=branch)


def _on(engine, tenant, branch, subject):
    [row] = [row for row in _rows(engine, tenant) if row["branch"] == branch and row["subject"] == subject]
    return row


def test_interrupted_relation_merge_leaves_no_partial_evidence_or_facts(store, monkeypatch):
    engine, tenant, _ = store
    _say(engine, tenant, "The studio is in Sydney.", 1)
    engine.branch("draft", tenant_id=tenant)
    cid = engine.append_evidence(Evidence(tenant, "alice", "user", "chat", "The studio moved to Osaka."),
                                 branch="draft")
    engine.upsert_assertion(Assertion(tenant, "studio", "location", "Osaka", user_id="alice",
                                      source_evidence_cids=[cid]), branch="draft")
    engine.add_relation(Relation(tenant, "studio", "location", "Osaka", source_evidence_cids=[cid]),
                        branch="draft")
    original = engine.export_tenant(tenant)

    def interrupt(*args):
        raise OSError("interrupted merge")

    with monkeypatch.context() as patch:
        patch.setattr(f"{type(engine).__module__}._merge_relation_overlap_component", interrupt)
        with pytest.raises(OSError, match="interrupted merge"):
            engine.merge("draft", tenant_id=tenant)
    assert engine.export_tenant(tenant) == original
    report = engine.merge("draft", tenant_id=tenant)
    assert (report.evidence_added, report.assertions_added, report.relations_added) == (1, 1, 1)


def test_fork_and_merge_preserve_both_directions_of_a_correction(store):
    engine, tenant, _ = store
    old = _say(engine, tenant, "The studio is in Sydney.", 1)
    engine.branch("other", tenant_id=tenant)
    new = _say(engine, tenant, "The studio moved to Osaka.", 2)
    previous = _legacy(engine, tenant, "studio", "location", "Sydney", old, 1, status="active")
    current = _legacy(engine, tenant, "studio", "location", "Osaka", new, 2, status="active",
                      calibration={"replaces_assertion_id": previous.id})
    _supersede(engine, previous, current)
    engine.branch("draft", tenant_id=tenant)
    engine.branch("review", frm="draft", tenant_id=tenant)
    engine.merge("review", into="other", tenant_id=tenant)
    rows = _rows(engine, tenant)
    for branch in ("main", "draft", "review", "other"):
        facts = {row["object"]: row for row in rows if row["branch"] == branch}
        assert set(facts) == {"Sydney", "Osaka"}
        first, second = facts["Sydney"], facts["Osaka"]
        assert first["status"] == "superseded" and second["status"] == "active"
        assert first["superseded_by"] == second["id"], branch
        assert second["calibration"]["replaces_assertion_id"] == first["id"], branch


def _reopen_on(engine, tenant, branch, subject):
    row = _on(engine, tenant, branch, subject)
    engine.upsert_assertion(Assertion.from_dict({**row, "status": "active", "expired_at": None, "valid_to": None,
                                                 "superseded_by": None}), branch=branch, reopen=True)


@pytest.mark.parametrize("kind", ["scratch", "canary"])
def test_merge_carries_a_reopen_but_never_clears_a_closure_main_made_later(store, kind):
    engine, tenant, _ = store
    first, second = T0 + timedelta(days=1), T0 + timedelta(days=2)
    reopened = _closed(engine, tenant, "Dee", first)  # closed before the fork, reopened on the branch
    stale = _closed(engine, tenant, "Eve", None)  # open at the fork, closed on main afterwards
    reclosed = _closed(engine, tenant, "Fay", first)  # reopened on the branch, but main closed it again since
    branch = f"fork-{uuid4().hex[:8]}"
    engine.branch(branch, "main", kind=kind, tenant_id=tenant)
    _reopen_on(engine, tenant, branch, "Dee")
    _reopen_on(engine, tenant, branch, "Fay")
    assert _on(engine, tenant, branch, "Dee")["status"] == "active"
    _retract(engine, stale, first)
    _reopen_on(engine, tenant, "main", "Fay")
    _retract(engine, reclosed, second)

    engine.merge(branch, "main", tenant_id=tenant)
    for subject, status, end in (("Dee", "active", None), ("Eve", "retracted", first), ("Fay", "retracted", second)):
        row = _on(engine, tenant, "main", subject)
        assert (row["status"], _end(row, "expired_at")) == (status, end), subject
    assert _on(engine, tenant, "main", "Dee")["id"] == reopened.id
    engine.merge(branch, "main", tenant_id=tenant)  # a repeated merge converges
    assert [_on(engine, tenant, "main", subject)["status"] for subject in ("Dee", "Eve", "Fay")] == [
        "active", "retracted", "retracted"]


@pytest.mark.parametrize("kind", ["scratch", "canary"])
def test_a_stale_copy_never_replays_a_reopen_main_took_and_closed_again_identically(store, kind):
    engine, tenant, _ = store
    first = T0 + timedelta(days=1)
    item = _closed(engine, tenant, "Gus", first)
    branch = f"fork-{uuid4().hex[:8]}"
    engine.branch(branch, "main", kind=kind, tenant_id=tenant)
    _reopen_on(engine, tenant, branch, "Gus")
    engine.merge(branch, "main", tenant_id=tenant)
    assert _on(engine, tenant, "main", "Gus")["status"] == "active"
    _retract(engine, item, first)  # main closes it again with the very same closure, from a copy without the marker
    engine.merge(branch, "main", tenant_id=tenant)
    row = _on(engine, tenant, "main", "Gus")
    assert (row["status"], _end(row, "expired_at")) == ("retracted", first)


def test_a_reopen_merges_up_through_nested_branches_onto_the_original_row(store):
    engine, tenant, _ = store
    item = _closed(engine, tenant, "Ivy", T0 + timedelta(days=1))
    outer, inner = f"outer-{uuid4().hex[:8]}", f"inner-{uuid4().hex[:8]}"
    engine.branch(outer, "main", tenant_id=tenant)
    engine.branch(inner, outer, tenant_id=tenant)
    _reopen_on(engine, tenant, inner, "Ivy")
    engine.merge(inner, outer, tenant_id=tenant)
    assert _on(engine, tenant, outer, "Ivy")["status"] == "active"
    engine.merge(outer, "main", tenant_id=tenant)
    assert (_on(engine, tenant, "main", "Ivy")["status"], _on(engine, tenant, "main", "Ivy")["id"]) == (
        "active", item.id)


@pytest.mark.parametrize("kind", ["scratch", "canary"])
def test_a_stale_copy_never_re_closes_a_row_the_target_reopened_after_the_fork(store, kind):
    engine, tenant, _ = store
    first, second = T0 + timedelta(days=1), T0 + timedelta(days=2)
    _closed(engine, tenant, "Jo", first)  # closed at the fork; main reopens it afterwards
    _closed(engine, tenant, "Kit", first)  # main reopens it, the branch closes it anew
    branch = f"fork-{uuid4().hex[:8]}"
    engine.branch(branch, "main", kind=kind, tenant_id=tenant)
    _reopen_on(engine, tenant, "main", "Jo")
    _reopen_on(engine, tenant, "main", "Kit")
    _reopen_on(engine, tenant, branch, "Kit")
    _retract(engine, Assertion.from_dict(_on(engine, tenant, branch, "Kit")), second, branch=branch)

    for _ in range(2):  # a repeated merge converges
        engine.merge(branch, "main", tenant_id=tenant)
        for subject, status, end in (("Jo", "active", None), ("Kit", "retracted", second)):
            row = _on(engine, tenant, "main", subject)
            assert (row["status"], _end(row, "expired_at")) == (status, end), subject


@pytest.mark.parametrize("kind", ["scratch", "canary"])
def test_a_stale_copy_with_an_older_reopen_marker_never_re_closes_a_post_fork_reopen(store, kind):
    engine, tenant, _ = store
    first, second = T0 + timedelta(days=1), T0 + timedelta(days=2)
    item = _closed(engine, tenant, "Uma", first)
    _reopen_on(engine, tenant, "main", "Uma")  # an older reopen: the copy carries its marker
    _retract(engine, Assertion.from_dict(_on(engine, tenant, "main", "Uma")), second)
    branch = f"fork-{uuid4().hex[:8]}"
    engine.branch(branch, "main", kind=kind, tenant_id=tenant)
    _reopen_on(engine, tenant, "main", "Uma")  # main reopens the closure the copy still holds
    for _ in range(2):  # the second merge must not be undone by the first one's marker
        engine.merge(branch, "main", tenant_id=tenant)
        row = _row(engine, tenant, item.id)
        assert (row["status"], _end(row, "expired_at")) == ("active", None)


def test_a_reopen_made_before_the_fork_leaves_the_copy_s_later_closure_alone(store):
    engine, tenant, _ = store
    first = T0 + timedelta(days=1)
    item = _closed(engine, tenant, "Lou", first)
    _reopen_on(engine, tenant, "main", "Lou")  # reopened, then the branch forks and closes it again
    branch = f"fork-{uuid4().hex[:8]}"
    engine.branch(branch, "main", tenant_id=tenant)
    _retract(engine, Assertion.from_dict(_on(engine, tenant, branch, "Lou")), first, branch=branch)
    engine.merge(branch, "main", tenant_id=tenant)
    row = _row(engine, tenant, item.id)
    assert (row["status"], _end(row, "expired_at")) == ("retracted", first)


def test_an_upsert_given_another_branch_s_id_never_rewrites_that_branch_s_row(store):
    engine, tenant, kind = store
    item = Assertion(tenant_id=tenant, subject="Mo", predicate="owns", object="a canoe", user_id="alice",
                     valid_from=T0, access_policy=_policy(tenant))
    engine.upsert_assertion(item)
    branch = f"fork-{uuid4().hex[:8]}"
    engine.branch(branch, "main", tenant_id=tenant)
    later = Assertion(tenant_id=tenant, subject="Ned", predicate="owns", object="a raft", user_id="alice",
                      valid_from=T0, access_policy=_policy(tenant))
    engine.upsert_assertion(later)  # on main only: the branch holds no copy of it

    for original, obj in ((item, "a red canoe"), (later, "a blue raft")):
        engine.upsert_assertion(Assertion.from_dict({**original.to_dict(), "object": obj}), branch=branch)
        assert _row(engine, tenant, original.id)["object"] == original.object  # main's row is untouched
        [own] = [row for row in _rows(engine, tenant) if row["branch"] == branch and row["subject"] == original.subject]
        assert own["object"] == obj  # the branch holds it once: its copy, or a new row of its own

    engine.merge(branch, "main", tenant_id=tenant)
    main = {row["subject"]: row for row in _rows(engine, tenant) if row["branch"] == "main" and row["status"] == "active"}
    assert (main["Mo"]["id"], main["Mo"]["object"]) == (item.id, "a red canoe")
    assert (main["Ned"]["id"], main["Ned"]["object"]) == (later.id, "a blue raft")


def test_an_id_from_a_sibling_or_unrelated_branch_merges_onto_the_row_local_holds_it_under(store):
    engine, tenant, _ = store
    first, second, third = (f"{name}-{uuid4().hex[:8]}" for name in ("first", "second", "third"))
    engine.branch(first, "main", tenant_id=tenant)
    engine.branch(second, "main", tenant_id=tenant)
    item = Assertion(tenant_id=tenant, subject="Ola", predicate="owns", object="a kayak", user_id="alice",
                     valid_from=T0, access_policy=_policy(tenant))
    engine.upsert_assertion(item, branch=first)  # new on first; second, its sibling, upserts the same id
    engine.upsert_assertion(Assertion.from_dict({**item.to_dict(), "object": "a red kayak"}), branch=second)
    engine.branch(third, second, tenant_id=tenant)  # forked from the sibling: it holds the id through its copy
    engine.upsert_assertion(Assertion.from_dict({**item.to_dict(), "object": "a blue kayak"}), branch=third)

    def held(branch):
        return [row["object"] for row in _rows(engine, tenant) if row["branch"] == branch and row["subject"] == "Ola"]

    assert (held(first), held(second), held(third)) == (["a kayak"], ["a red kayak"], ["a blue kayak"])
    counts = []
    for frm, obj in ((second, "a red kayak"), (first, "a kayak"), (third, "a blue kayak")):
        report = engine.merge(frm, "main", tenant_id=tenant)
        counts.append((report.assertions_added, report.assertions_merged))
        assert held("main") == [obj]  # every merge lands on the one row main holds the id under
    assert counts == [(1, 0), (0, 1), (0, 1)]
    engine.upsert_assertion(Assertion.from_dict({**item.to_dict(), "object": "a green kayak"}))  # first's id, on main
    assert (held("main"), held(first)) == (["a green kayak"], ["a kayak"])


# --- Postgres: copies record their origin; older branches are resolved on their first merge ------------------


def _pg_sql(engine, tenant, sql, args=()):
    from mnemosyne.postgres_engine import _stable_uuid

    db_tenant = _stable_uuid("tenant", tenant)
    with engine.connect() as conn, conn.cursor() as cur:
        engine._set_tenant(cur, db_tenant)
        cur.execute(sql, tuple(db_tenant if arg is _TENANT else arg for arg in args))
        return cur.fetchall() if cur.description else None


_TENANT = object()


def _relation_sql(store, sql, *args):
    engine, tenant, kind = store
    if kind == "postgres":
        return _pg_sql(engine, tenant, sql.replace("?", "%s"), args)
    with engine._connect(tenant) as db:
        return [tuple(row) for row in db.execute(sql, tuple(tenant if x is _TENANT else x for x in args))]


def _atlas_graph(store, branch="main", at=None):
    engine, tenant, _ = store
    return engine.graph_ppr(["Atlas"], 1, tenant_id=tenant, branch=branch, as_of=at, use_cache=True,
                            filt={"user_id": "alice", "principal": "alice"})


def _route(store, **shortcut):
    from mnemosyne.mcp_tools import MemoryTools

    engine, tenant, _ = store
    cid = _say(engine, tenant, "Travel itinerary.", 1)

    def add(start, end, **history):
        return engine.add_relation(Relation(tenant, start, "links", end, valid_from=T0,
                                            source_evidence_cids=[cid], **history))

    stops = ["Atlas", "Bora", "Calla", "Denali", "Everest"]
    ids = [add(a, b) for a, b in zip(stops, stops[1:])]
    if shortcut:
        add("Atlas", "Denali", **shortcut)
    return MemoryTools(engine), ids


def test_hop_count_uses_the_same_live_edges_as_ranking(store):
    _, tenant, _ = store
    tools, ids = _route(store, valid_to=T0 + timedelta(days=1))
    result = tools.graph_query(tenant, ["Atlas"], hops=2, user_id="alice")
    assert {h["id"] for h in result["hits"]} == set(ids[:2])
    assert result["beyond_hop_limit"] == 2


def test_masked_endpoints_are_not_searchable_or_shared_graph_nodes(store):
    engine, tenant, _ = store
    tools, ids = _route(store)
    cid = _say(engine, tenant, "Restricted stops.", 2)
    mask = {"min_role_for_raw": "operator", "redact_fields": ["target"]}

    def masked(start, end):
        return engine.add_relation(Relation(tenant, start, "links", end, valid_from=T0,
                                            access_policy=mask, source_evidence_cids=[cid]))

    spur = masked("Atlas", "Secret-stop")
    masked("Denali", "Secret-stop")
    mask = {**mask, "redact_fields": [".target"]}
    masked("Everest", "Other-stop")

    def query(name, role="reader"):
        return {hit.id for hit in engine.graph_ppr([name], 12, tenant_id=tenant, branch="main",
                                                   filt={"role": role, "user_id": "alice"})}

    assert spur in query("Secret-stop", "operator")
    assert query("Secret-stop") == set()
    assert query("Other-stop") == set()
    hits = tools.graph_query(tenant, ["Atlas"], hops=2, user_id="alice")["hits"]
    assert {h["id"] for h in hits} == {spur, *ids[:2]}
    assert next(h for h in hits if h["id"] == spur)["metadata"]["target"] == "[REDACTED:target]"


def test_quarantined_shortcut_is_ignored_even_with_a_masked_edge(store):
    from mnemosyne.retrieval import RetrievalAdapters

    engine, tenant, _ = store
    tools, ids = _route(store, access_policy={"min_role_for_raw": "operator", "redact_fields": ["target"]})
    cid = engine.append_evidence(Evidence(tenant, "alice", "user", "chat", "Unconfirmed shortcut.",
                                          metadata={"quarantine_reason": "unconfirmed"}, created_at=T0))
    engine.add_relation(Relation(tenant, "Atlas", "skips", "Denali", valid_from=T0, source_evidence_cids=[cid]))
    ranked = [hit for hit in engine.graph_ppr(["Atlas"], 12, tenant_id=tenant, branch="main",
                                               filt={"user_id": "alice"}) if hit.kind == "relation"]

    class Replay:
        def search(self, *args, **kwargs):
            return ranked

    assert len(ranked) == 5
    [masked] = {hit.id for hit in ranked} - set(ids)
    for adapter in (None, Replay()):
        engine.adapters = RetrievalAdapters(graph_retriever=adapter)
        result = tools.graph_query(tenant, ["Atlas"], hops=2, user_id="alice")
        assert {h["id"] for h in result["hits"]} == {masked, *ids[:2]}
        assert result["beyond_hop_limit"] == 2


def test_hop_limited_query_never_exports_unrelated_memories(store, monkeypatch):
    engine, tenant, _ = store
    tools, ids = _route(store)
    monkeypatch.setattr(engine, "export_tenant_filtered", lambda *_: pytest.fail("exported every record"))
    for hops, k in ((1, 4), (3, 1), (4, 8)):
        result = tools.graph_query(tenant, ["Atlas"], hops=hops, k=k, user_id="alice")
        assert {h["id"] for h in result["hits"]} == set(ids[:min(hops, k)])
        assert result["beyond_hop_limit"] == len(ids) - hops


def test_replaying_public_relation_fields_cannot_resurrect_a_withdrawal(store):
    engine, tenant, _ = store
    cid = _say(engine, tenant, "Atlas hosts events.", 1)
    rel = Relation(tenant, "Atlas", "hosts", "events", valid_from=T0, source_evidence_cids=[cid])
    assert "status" not in rel.to_dict()  # still readable as an old public record
    engine.add_relation(rel)
    assert [r.id for r in _atlas_graph(store)] == [rel.id]
    engine.add_relation(Relation.from_dict({**rel.to_dict(), "status": "retracted"}))
    assert not _atlas_graph(store)
    rel.confidence = 0.8
    engine.add_relation(rel)
    assert not _atlas_graph(store)
    [stored] = [r for r in engine.export_tenant(tenant)["relations"] if r["id"] == rel.id]
    assert stored["status"] == "retracted" and stored["confidence"] == pytest.approx(0.8)


@pytest.mark.parametrize("store", ["sqlite", "postgres"], indirect=True)
def test_sql_branch_keeps_relationship_history_and_hides_withdrawn_edges(store):
    engine, tenant, _ = store
    cid = _say(engine, tenant, "Atlas hosts events.", 1)
    engine.add_relation(Relation(tenant, "Atlas", "hosts", "events", source_evidence_cids=[cid]))
    [active] = _atlas_graph(store)
    assert active.kind == "relation"
    _relation_sql(store, "UPDATE relations SET weight=0.25, status='retracted', recorded_at=?, expired_at=?, "
                  "justification_id=? WHERE tenant_id=? AND branch='main' AND id=?", T0.isoformat(),
                  (T0 + timedelta(days=1)).isoformat(), str(uuid4()), _TENANT, active.id)
    engine.branch("draft", tenant_id=tenant)
    sql = "SELECT weight, status, recorded_at, expired_at, justification_id FROM relations WHERE tenant_id=? AND branch=?"
    [original] = _relation_sql(store, sql, _TENANT, "main")
    assert original[1] == "retracted"
    assert _relation_sql(store, sql, _TENANT, "draft") == [original]
    for branch in ("main", "draft"):
        assert _atlas_graph(store, branch) == []


@pytest.mark.parametrize("store", ["sqlite", "postgres"], indirect=True)
def test_expiry_cuts_off_cached_relationships_at_the_same_instant_after_merge(store):
    engine, tenant, _ = store
    cid = _say(engine, tenant, "Atlas hosts events.", 1)
    engine.branch("draft", tenant_id=tenant)
    rid = engine.add_relation(Relation(tenant, "Atlas", "hosts", "events", valid_from=T0,
                                       source_evidence_cids=[cid]), branch="draft")
    end = T0 + timedelta(days=1)
    assert [r.id for r in _atlas_graph(store, "draft", end)] == [rid]
    _relation_sql(store, "UPDATE relations SET expired_at=?, weight=0.5, recorded_at=?, justification_id=? "
                  "WHERE tenant_id=? AND id=?", end.isoformat(), T0.isoformat(), str(uuid4()), _TENANT, rid)
    assert engine.merge("draft", tenant_id=tenant).relations_added == 1
    for branch in ("main", "draft"):
        for at, expected in ((end - timedelta(microseconds=1), 1), (end, 0), (end - timedelta(hours=1), 1)):
            assert len(_atlas_graph(store, branch, at)) == expected, (branch, at)
    sql = "SELECT weight, recorded_at, expired_at, justification_id FROM relations WHERE tenant_id=? AND branch=?"
    assert _relation_sql(store, sql, _TENANT, "main") == _relation_sql(store, sql, _TENANT, "draft")


@pytest.mark.parametrize("store", ["postgres"], indirect=True)
def test_postgres_relation_id_cannot_overwrite_the_copy_on_another_branch(store):
    engine, tenant, _ = store
    cid = _say(engine, tenant, "Atlas hosts events.", 1)
    rid = engine.add_relation(Relation(tenant, "Atlas", "hosts", "events", source_evidence_cids=[cid]))
    engine.branch("draft", tenant_id=tenant)
    changed = Relation(tenant, "Atlas", "hosts", "workshops", source_evidence_cids=[cid], id=rid)
    with pytest.raises(ValueError, match="branch"):
        engine.add_relation(changed, branch="draft")
    rows = _relation_sql(store, "SELECT branch,target FROM relations WHERE tenant_id=? ORDER BY branch", _TENANT)
    assert rows == [("draft", "events"), ("main", "events")]


def _pg_has_origin(engine):
    with engine.connect() as conn, conn.cursor() as cur:
        return engine._ensure_branch_origin_schema(cur)


def _pg_age_branch(engine, tenant, branch, *, legacy):
    """Make ``branch`` look as branch() left it before copies recorded origins (``legacy``: random ids too)."""
    if _pg_has_origin(engine):
        _pg_sql(engine, tenant, "UPDATE assertions SET branch_origin_id = NULL WHERE tenant_id = %s AND branch = %s",
                (_TENANT, branch))
        _pg_sql(engine, tenant, "UPDATE branches SET copy_origins_recorded = false WHERE tenant_id = %s AND name = %s",
                (_TENANT, branch))
    if legacy:  # copies were inserted with the branch row: one transaction, one now()
        _pg_sql(engine, tenant, "UPDATE assertions a SET id = gen_random_uuid(), recorded_time = b.created_at "
                "FROM branches b WHERE a.tenant_id = %s AND a.branch = %s AND b.tenant_id = a.tenant_id "
                "AND b.name = a.branch", (_TENANT, branch))


@pytest.mark.parametrize("legacy", [False, True])
def test_postgres_merge_maps_copies_of_an_older_branch_onto_their_originals(store, legacy):
    engine, tenant, kind = store
    if kind != "postgres":
        pytest.skip("Postgres copy ids")
    first = T0 + timedelta(days=1)
    kept = _closed(engine, tenant, "Oz", None)  # main closes it after the fork
    _closed(engine, tenant, "Pia", None)  # untouched
    branch = f"fork-{uuid4().hex[:8]}"
    engine.branch(branch, "main", tenant_id=tenant)
    if _pg_has_origin(engine):
        origins = _pg_sql(engine, tenant, "SELECT branch_origin_id FROM assertions WHERE tenant_id = %s "
                          "AND branch = %s", (_TENANT, branch))
        assert {str(row[0]) for row in origins} == {row["id"] for row in _rows(engine, tenant) if row["branch"] == "main"}
    _pg_age_branch(engine, tenant, branch, legacy=legacy)
    _retract(engine, kept, first)
    engine.upsert_assertion(Assertion(tenant_id=tenant, subject="Quin", predicate="owns", object="a dory",
                                      user_id="alice", valid_from=T0, access_policy=_policy(tenant)), branch=branch)

    for _ in range(2):
        report = engine.merge(branch, "main", tenant_id=tenant)
        main = [row for row in _rows(engine, tenant) if row["branch"] == "main"]
        assert sorted(row["subject"] for row in main) == ["Oz", "Pia", "Quin"]  # copies land on their originals
        assert (_row(engine, tenant, kept.id)["status"], _end(_row(engine, tenant, kept.id), "expired_at")) == (
            "retracted", first)  # the closure main made after the fork holds
        assert sorted(report.assertion_id_map.values()) == sorted(row["id"] for row in main)
    if _pg_has_origin(engine):  # resolved once, then read from the recorded origins
        [(recorded,)] = _pg_sql(engine, tenant, "SELECT copy_origins_recorded FROM branches WHERE tenant_id = %s "
                                "AND name = %s", (_TENANT, branch))
        assert recorded


def test_postgres_a_legacy_copy_an_older_merge_already_cloned_keeps_its_clone(store):
    engine, tenant, kind = store
    if kind != "postgres":
        pytest.skip("Postgres copy ids")
    from mnemosyne.postgres_engine import _merge_clone_assertion_id

    first, second = T0 + timedelta(days=1), T0 + timedelta(days=2)
    item = _closed(engine, tenant, "Rex", None)
    branch = f"fork-{uuid4().hex[:8]}"
    engine.branch(branch, "main", tenant_id=tenant)
    _pg_age_branch(engine, tenant, branch, legacy=True)
    _retract(engine, item, first)
    [copy_row] = [row for row in _rows(engine, tenant) if row["branch"] == branch]
    clone = Assertion.from_dict({**copy_row, "id": _merge_clone_assertion_id(copy_row["id"], "main"), "branch": "main"})
    engine.upsert_assertion(clone)  # what the clone path left on main before
    _retract(engine, Assertion.from_dict(copy_row), second, branch=branch)
    engine.merge(branch, "main", tenant_id=tenant)
    for identifier, end in ((clone.id, second), (item.id, first)):  # the branch's closure reaches its clone
        row = _row(engine, tenant, identifier)
        assert (row["status"], _end(row, "expired_at")) == ("retracted", end)


# --- consolidation provenance: every fact carries derived_by, and the legacy repair judges by it ----------------


def _consolidated_rows(engine, tenant):
    return {row["object"]: row for row in _rows(engine, tenant) if row["subject"] == "Atlas"}


def test_consolidation_marks_owned_and_unowned_facts(store):
    engine, tenant, _ = store
    _consolidate(engine, tenant, "the wiki", "serves")  # owned: alice's source, no tenant fact to continue
    _unowned(engine, tenant, "Debian", predicate="runs")
    _consolidate(engine, tenant, "Fedora", "runs")  # continues the tenant-level fact: unowned
    rows = _consolidated_rows(engine, tenant)
    owned, unowned = rows["the wiki"], rows["Fedora"]
    assert owned["user_id"] == "alice" and owned["calibration"]["projection_kind"] == "consolidated_fact"
    assert unowned["user_id"] is None and "projection_kind" not in unowned["calibration"]
    assert owned["calibration"]["derived_by"] == unowned["calibration"]["derived_by"] == "consolidation"
    assert "derived_by" not in rows["Debian"]["calibration"]  # another writer's row stays unmarked


def test_the_legacy_repair_judges_a_marked_unowned_fact(store):
    engine, tenant, kind = store
    ids = {}
    for name, calibration in (("response", {"derived_by": "consolidation"}), ("result", {})):
        code = engine.append_evidence(Evidence(tenant, "alice", "tool", "learning_tool_result",
                                               f"assert {name} is not None", trust_tier=3, access_policy=_policy(tenant)))
        item = Assertion(tenant_id=tenant, subject=f"assert {name}", predicate="is", object="not None",
                         source_evidence_cids=[code], status="active", valid_from=T0, calibration=calibration,
                         access_policy=_policy(tenant))
        engine.upsert_assertion(item)
        ids[name] = item.id

    dry = _repair(engine, tenant, kind, apply=False)  # the unmarked one is no fact consolidation is known to have written
    assert dry["counts"]["stale_extractions"] == 1 and dry["samples"]["stale_extractions"] == [ids["response"]]
    _repair(engine, tenant, kind, apply=True)
    assert _row(engine, tenant, ids["response"])["status"] == "superseded"  # withdrawn, custody kept
    assert _row(engine, tenant, ids["result"])["status"] == "active"


def _legacy_unowned(engine, tenant, monkeypatch, obj):
    """An unowned fact as consolidation wrote it before facts carried the marker."""
    from mnemosyne import consolidation

    with monkeypatch.context() as patch:
        patch.setattr(consolidation, "CONSOLIDATION_PROVENANCE", {})
        _consolidate(engine, tenant, obj, "runs")
    return _consolidated_rows(engine, tenant)[obj]


def test_unmarked_unowned_facts_consolidation_rederives_are_listed_and_only_marked(store, monkeypatch):
    engine, tenant, kind = store
    _unowned(engine, tenant, "Debian", predicate="runs")
    legacy = _legacy_unowned(engine, tenant, monkeypatch, "Fedora")
    assert legacy["user_id"] is None and "derived_by" not in legacy["calibration"]
    # Exact or nothing: a spelling the extractor does not read, an extra source that does not state it,
    # another writer's calibration, an owner, or an erased source each keep a row out.
    other = _say(engine, tenant, "Nothing to see here.", 1)
    stated = _say(engine, tenant, "Orion runs Fedora.", 2)
    gone = _say(engine, tenant, "Orion runs Fedora.", 3)
    kept = []
    for fields in ({"object": "fedora", "source_evidence_cids": [stated]},
                   {"source_evidence_cids": [stated, other]},
                   {"source_evidence_cids": [stated], "calibration": {"epistemic_class": "direct_user"}},
                   {"source_evidence_cids": [stated], "user_id": "alice"},
                   {"source_evidence_cids": [gone]}):
        item = Assertion(**{"tenant_id": tenant, "subject": "Orion", "predicate": "runs", "object": "Fedora",
                            "status": "superseded", "valid_from": T0, "valid_to": T0 + timedelta(hours=1),
                            "access_policy": _policy(tenant), **fields})
        engine.upsert_assertion(item)
        kept.append(item.id)
    engine.forget(tenant, gone, "main", requested_by="test")
    before = {row["id"]: row for row in _rows(engine, tenant)}

    dry = _repair(engine, tenant, kind, apply=False)
    assert dry["counts"]["unmarked_consolidated_facts"] == 1
    assert dry["candidates"]["unmarked_consolidated_facts"] == [{"tenant_id": tenant, "branch": "main",
                                                                 "id": legacy["id"]}]
    assert {row["id"]: row for row in _rows(engine, tenant)} == before  # the report changes nothing

    events = _audited(engine, monkeypatch)
    report = _repair(engine, tenant, kind, apply=True)
    assert report["counts"]["stale_extractions"] == report["counts"]["numbered_name_facts"] == 0
    assert ("mark_consolidated_fact", legacy["id"]) in events
    after = {row["id"]: row for row in _rows(engine, tenant)}
    marked = after.pop(legacy["id"])
    expected = before.pop(legacy["id"])
    # Only the marker moved: status, times (transaction time included), sources and owner are as stored.
    assert marked == {**expected, "calibration": {**expected["calibration"], "derived_by": "consolidation"}}
    assert after == before
    assert _repair(engine, tenant, kind, apply=False)["counts"]["unmarked_consolidated_facts"] == 0


def test_a_marked_row_the_same_run_reopens_keeps_its_marker(store):
    engine, tenant, kind = store
    sister = _say(engine, tenant, "My sister is Sarah.", 0)
    rows = []
    for hours, (text, obj) in enumerate((("Sarah runs Acme Bakery.", "Acme Bakery"),
                                         ("Sarah runs Beta Bakery.", "Beta Bakery")), start=1):
        cid = _say(engine, tenant, text, hours)
        item = Assertion(tenant_id=tenant, subject="Sarah", predicate="runs", object=obj, source_evidence_cids=[cid],
                         valid_from=T0 + timedelta(hours=hours), access_policy={"tenant": tenant})
        engine.upsert_assertion(item)
        rows.append(item)
    # Unowned and unmarked, as older consolidation wrote them; the old exclusive rule closed the first.
    engine.upsert_assertion(Assertion(tenant_id=tenant, subject="user", predicate="has_family", object="Sarah",
                                      source_evidence_cids=[sister], valid_from=T0, access_policy={"tenant": tenant},
                                      scope={"relation": "sister"}, calibration={"entity_kind": "person"}))
    _supersede(engine, *rows)
    dry = _repair(engine, tenant, kind, apply=False)
    assert dry["counts"]["person_run_supersessions"] == 1 and dry["counts"]["unmarked_consolidated_facts"] == 2

    _repair(engine, tenant, kind, apply=True)
    found = {row["id"]: row for row in _rows(engine, tenant)}
    assert [found[row.id]["status"] for row in rows] == ["active", "active"]  # reopened beside its sibling
    assert all(found[row.id]["calibration"]["derived_by"] == "consolidation" for row in rows)

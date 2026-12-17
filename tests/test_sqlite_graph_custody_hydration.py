"""Graph hydration loads the complete custody closure, not unrelated logs."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from mnemosyne import engine as engine_module
from mnemosyne import sqlite_engine as sqlite_module
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence, Relation
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import seed_assertion, seed_evidence, seed_relation


def test_graph_source_uses_the_writers_day_once_per_revision(tmp_path, monkeypatch):
    with SqliteEngine(tmp_path) as engine:
        cid = seed_evidence(engine, "t", "u", "The depot opened yesterday.",
                            created_at=datetime(2026, 3, 4, 1, tzinfo=UTC),
                            metadata={"source_timezone": "America/New_York"})
        relation = seed_relation(engine, "t", "depot", "in", "town", source_evidence_cids=[cid])
        calls = []
        parse = engine_module.extract_write_time_dates

        def counted(*args, **kwargs):
            calls.append(args[0])
            return parse(*args, **kwargs)

        monkeypatch.setattr(engine_module, "extract_write_time_dates", counted)
        for seed in ("town", "depot"):
            edge, source = engine.graph_ppr([seed], 2, tenant_id="t")
            assert edge.id == source.metadata["graph_lifted_from_relation"] == relation
            assert source.id == cid and source.metadata["temporal_anchors"] == ["2026-03-02"]
            source.metadata["temporal_anchors"].clear()
        assert len(calls) <= 1


def test_warm_graph_loses_a_path_at_its_ancestors_deadline(tmp_path, expiry_clock, monkeypatch):
    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
    deadline = expiry_clock[0] + timedelta(minutes=1)
    with SqliteEngine(tmp_path) as engine:
        source = seed_evidence(engine, "t", "u", "The archive is in the depot",
                               metadata={"valid_until": deadline.isoformat()})
        for note in ("archive summary", "depot link"):
            source = seed_evidence(engine, "t", "u", note, metadata={"source_evidence_cids": [source]})
        public = seed_evidence(engine, "t", "u", "The depot is in town")
        first = seed_relation(engine, "t", "archive", "in", "depot",
                              source_evidence_cids=[source], valid_from=expiry_clock[0])
        second = seed_relation(engine, "t", "depot", "in", "town",
                               source_evidence_cids=[public], valid_from=expiry_clock[0])
        scans = 0
        scan = LocalMemoryEngine._graph_relation_rows

        def counted(*args):
            nonlocal scans
            scans += 1
            return scan(*args)

        monkeypatch.setattr(LocalMemoryEngine, "_graph_relation_rows", counted)

        def edges(seed):
            return {h.id for h in engine.graph_ppr([seed], 5, tenant_id="t") if h.kind == "relation"}

        assert edges("archive") == edges("town") == {first, second}
        assert scans == 1
        expiry_clock[0] = deadline
        # Rechecking only the first hit would still expose the second path from archive.
        assert not edges("archive")
        assert edges("town") == {second}
        expiry_clock[0] -= timedelta(microseconds=1)
        assert edges("archive") == {first, second}


def test_graph_hydration_retains_transitive_sources_and_privacy(tmp_path, monkeypatch):
    local = LocalMemoryEngine()
    sqlite = SqliteEngine(tmp_path / "store")
    engines = (local, sqlite)
    source = Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="note",
        content="archive is stored in docs", trust_tier=1,
        access_policy={"tenant": "t", "allow_principals": ["u"]},
    )
    source_cids = [engine.append_evidence(source) for engine in engines]
    assert source_cids[0] == source_cids[1]
    source_cid = source_cids[0]
    derived = Evidence(
        tenant_id="t", user_id="u", actor="system", source_type="provider-proposal",
        content="archive location: docs", trust_tier=1,
        metadata={"source_evidence_cids": [source_cid]},
        access_policy={"tenant": "t"},
    )
    unrelated = Evidence(
        tenant_id="t", user_id="u", actor="tool", source_type="learning_tool_result",
        content="unrelated transcript " * 10000, trust_tier=1,
    )
    derived_cids = []
    for engine in engines:
        derived_cids.append(engine.append_evidence(derived))
        engine.append_evidence(unrelated)
    assert derived_cids[0] == derived_cids[1]
    derived_cid = derived_cids[0]
    relation = Relation(
        tenant_id="t", source="archive", predicate="located_in", target="docs",
        source_evidence_cids=[derived_cid],
    )
    for engine in engines:
        engine.add_relation(relation)

    hydrated = []
    decode = sqlite_module._evidence_from_row

    def track(row):
        hydrated.append(row["cid"])
        return decode(row)

    monkeypatch.setattr(sqlite_module, "_evidence_from_row", track)
    scope = {"user_id": "u", "principal": "u"}

    def query(engine, filt=scope):
        return engine.graph_ppr(["archive"], 5, tenant_id="t", branch="main", filt=filt)

    actual = query(sqlite)
    expected = query(local)
    assert actual and [(x.id, x.score, x.provenance) for x in actual] == [
        (x.id, x.score, x.provenance) for x in expected
    ]
    assert set(hydrated) == {source_cid, derived_cid}
    assert not query(sqlite, {"user_id": "other", "principal": "other"})

    # A source retirement/erasure must invalidate the graph, even though the
    # relation's immediate source is the still-retained derived row.
    for engine in engines:
        engine.forget("t", source_cid)
    assert not query(sqlite)
    assert not query(local)
    sqlite.close()


@pytest.mark.parametrize("old,new,tracked", [("u", "other", False), (1, 1.0, True), (True, 1, True)])
def test_changed_principal_invalidates_warm_relation_and_lexical_results(tmp_path, old, new, tracked):
    # Imported numeric identities can compare equal in Python but name different readers.
    def policy(identity):
        return {"tenant": "t", "allow_principals": [identity]}

    with SqliteEngine(tmp_path) as engine:
        cid = seed_evidence(engine, "t", "u", "Café runs on lattes", access_policy=policy(old))
        rel = seed_relation(engine, "t", "café", "offers", "latte", source_evidence_cids=[cid])

        def fetch(principal):
            scope = {"tenant_id": "t", "user_id": str(principal), "principal": str(principal)}
            return ([h.id for h in engine.graph_ppr(["café"], 3, filt=scope)],
                    [h.id for h in engine.lexical_search("Café", 3, scope)])

        assert fetch(old) == ([rel, cid], [cid])
        with engine._connect("t") as conn:
            if not tracked:
                conn.execute("DROP TRIGGER memory_source_evidence_update")
            conn.execute("UPDATE evidence SET access_policy=? WHERE cid=?", (json.dumps(policy(new)), cid))
        assert fetch(old) == ([], [])
        assert fetch(new) == ([rel, cid], [cid])


@pytest.mark.parametrize("allowed,other", [(["u"], ("u",)), ("🌵", "\ud83c\udf35")])
def test_distinct_principals_cannot_share_a_json_graph_key(tmp_path, allowed, other):
    # Different identities may have the same ASCII JSON encoding.
    with SqliteEngine(tmp_path) as engine:
        cid = seed_evidence(engine, "t", "u", "Cedar is green", access_policy={"allow_principals": [str(allowed)]})
        relation = seed_relation(engine, "t", "cedar", "is", "green", source_evidence_cids=[cid])

        def lookup(principal):
            return [h.id for h in engine.graph_ppr(["cedar"], 1, tenant_id="t", filt={"principal": principal})]

        assert lookup(other) == []
        assert lookup(allowed) == [relation]
        assert lookup(other) == []


def test_revised_principal_invalidates_a_warm_assertion(tmp_path):
    with SqliteEngine(tmp_path) as engine:
        key = seed_assertion(engine, "t", "Café", "offers", "latte", status="active",
                             access_policy={"allow_principals": [1]})

        def ids(identity):
            return [h.id for h in engine.lexical_search("latte", 2, {"tenant_id": "t", "principal": identity})]

        assert ids("1") == [key]
        with engine._connect("t") as conn:
            conn.execute("UPDATE assertions SET access_policy=? WHERE id=?", ('{"allow_principals":[1.0]}', key))
        assert ids("1") == []
        assert ids("1.0") == [key]

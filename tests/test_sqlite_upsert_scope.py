"""A SQLite assertion write reads its own group, and must write what a whole-branch read writes.

``SqliteEngine.upsert_assertion`` runs the in-memory engine's upsert over an oracle hydrated from
SQL. The write reads candidate assertions with the same subject, owner and predicate
group, plus the evidence they cite. The reference reads every fact and evidence
row in the branch. Both close old relations inside the same transaction.

Each case drives two stores through the same seeded writes. One hydrates the scoped oracle, the
other the whole branch (the reference). Their exports must be equal apart from wall-clock stamps
and generated ids. The mix spells attributes several ways, gives facts different owners and
scopes, re-upserts stored ids (also under another subject), names explicit replacement targets,
cites missing evidence and keeps relations whose source differs from the subject only in case
or padding, which the supersession sync still closes.
"""

from __future__ import annotations

import random
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Assertion, Contradiction, Evidence, Preference, Relation, parse_dt
from mnemosyne.sqlite_engine import SqliteEngine

TENANT = "scope-prop"
START = parse_dt("2026-01-01T00:00:00Z")
SUBJECTS = ["S0", "S1", "S2"]
PREDICATES = ["lives_in", "residence", "resides_in", "likes", "like", "does_not_like", "is", "owns"]
OBJECTS = ["red", "blue", "green"]
VOLATILE = {"transaction_time", "last_accessed", "justification_id", "at", "created_at", "recorded_at"}


class WholeBranchOracle(SqliteEngine):
    """The reference: every upsert hydrates the tenant's whole branch."""

    def _assertion_oracle(self, conn, tenant_id, branch, incoming):
        from mnemosyne._assertion_sources import AssertionSources
        from mnemosyne.sqlite_engine import _assertion_from_row, _evidence_from_row

        params = (tenant_id, branch)
        facts = conn.execute("SELECT * FROM assertions WHERE tenant_id = ? AND branch = ? ORDER BY rowid", params)
        sources = conn.execute("SELECT * FROM evidence WHERE tenant_id = ? AND branch = ?", params)
        loaded = AssertionSources(conn, tenant_id, branch)
        loaded.rows = {row["cid"]: _evidence_from_row(row) for row in sources}
        return list(map(_assertion_from_row, facts)), loaded


def _scrub(value: Any, *, audit: bool = False) -> Any:
    if isinstance(value, dict):
        return {key: _scrub(item, audit=audit or key == "audit_log") for key, item in value.items()
                if key not in VOLATILE and not (audit and key == "id")}
    if isinstance(value, list):
        return [_scrub(item, audit=audit) for item in value]
    return value


def _drive(engine: SqliteEngine, seed: int) -> tuple[list[Any], dict[str, Any]]:
    rng = random.Random(seed)
    cids = [
        engine.append_evidence(Evidence(
            tenant_id=TENANT, user_id="u1", actor=actor, source_type="chat", content=f"source {index}",
            metadata={"reality_class": reality}, trust_tier=tier, access_policy={"tenant": TENANT},
            created_at=START,
        ))
        for index, (actor, reality, tier) in enumerate([
            ("user", "grounded", 0), ("user", "grounded", 1), ("assistant", "self_generated", 5),
            ("tool", "external", 3), ("user", "simulated", 2),
        ])
    ] + ["missing-evidence"]
    for index in range(rng.randint(4, 10)):
        subject = rng.choice(SUBJECTS)
        engine.add_relation(Relation(
            id=f"r{index}", tenant_id=TENANT,
            source=rng.choice([subject, subject.lower(), f" {subject} "]),
            predicate=rng.choice(PREDICATES), target=rng.choice(OBJECTS + ["RED "]),
            valid_from=START, source_evidence_cids=rng.sample(cids[:5], rng.randint(0, 2)),
        ))
    outcomes: list[Any] = []
    stored: list[str] = []
    for index in range(rng.randint(30, 60)):
        reuse = stored and rng.random() < 0.15
        calibration: dict[str, Any] = {}
        if stored and rng.random() < 0.1:
            calibration["replaces_assertion_id"] = rng.choice(stored)
        fact = Assertion(
            id=rng.choice(stored) if reuse else f"a{index}",
            tenant_id=TENANT, user_id=rng.choice([None, None, "u1", "u2"]),
            subject=rng.choice(SUBJECTS), predicate=rng.choice(PREDICATES), object=rng.choice(OBJECTS),
            scope=rng.choice([{}, {}, {"workspace": "/w"}]), calibration=calibration,
            confidence=rng.choice([0.5, 0.7, 0.9]), trust_tier=rng.randint(0, 2),
            status=(status := rng.choice(["active", "active", "candidate", "contested", "retracted", "superseded"])),
            valid_from=START + timedelta(days=rng.randint(0, 6)),
            valid_to=START + timedelta(days=rng.randint(1, 8)) if status == "superseded" and rng.random() < 0.7 else None,
            source_evidence_cids=rng.sample(cids, rng.randint(0, 3)), access_policy={"tenant": TENANT},
        )
        try:
            outcomes.append(engine.upsert_assertion(fact))
            if fact.id not in stored:
                stored.append(fact.id)
        except ValueError as error:
            outcomes.append(str(error))
    return outcomes, _scrub(engine.export_tenant(TENANT))


@pytest.mark.parametrize("seed", range(30))
def test_scoped_upsert_writes_exactly_what_a_whole_branch_read_writes(seed: int, tmp_path: Path) -> None:
    scoped = SqliteEngine(tmp_path / "scoped")
    reference = WholeBranchOracle(tmp_path / "reference")
    try:
        outcomes, export = _drive(scoped, seed)
        expected_outcomes, expected = _drive(reference, seed)
    finally:
        scoped.close()
        reference.close()
    assert outcomes == expected_outcomes
    assert any(row["status"] == "superseded" for row in expected["assertions"]), "the mix must supersede"
    for name in expected:
        assert export[name] == expected[name], f"seed {seed}: {name} differs from the whole-branch reference"


def test_scoped_writes_and_lookups_do_not_read_the_rest_of_the_store(tmp_path: Path) -> None:
    """Count work in SQLite instead of comparing wall times on busy CI hosts."""
    with SqliteEngine(tmp_path / "store") as engine:
        conn = engine._connect(TENANT)
        steps = 0

        def progress():
            nonlocal steps
            steps += 1
            return 0

        def write(index):
            return engine.upsert_assertion(Assertion(
                TENANT, "Atlas", f"configuration.key_{index}", str(index), user_id="u1",
                status="active", valid_from=START, access_policy={"tenant": TENANT},
                source_evidence_cids=[f"{index:064x}", f"{index + 1000:064x}"],
            ))

        def cost(operation):
            nonlocal steps
            steps = 0
            conn.set_progress_handler(progress, 10)
            try:
                result = operation()
            finally:
                conn.set_progress_handler(None, 0)
            assert result and steps
            return steps

        engine.branch("trial", tenant_id=TENANT)
        engine.append_evidence(Evidence(TENANT, "u1", "assistant", "thought", "café"), branch="trial")

        def branch_budget():
            usage = engine._self_generation_budget_usage(conn, tenant_id=TENANT, branch="trial")
            assert usage == (1, 5)
            return usage

        names = engine.upsert_assertion(Assertion(
            TENANT, "user", "entity_alias", "Atlas", user_id="u1", status="active", valid_from=START,
            calibration={"epistemic_class": "direct_user"},
        ))

        def read_names():
            rows = engine.knowledge_source_batch(TENANT, user_id="u1", entity_bearing=True)
            assert [r["id"] for r in rows] == [names]
            return rows

        def read_citations():
            ids = [f"{index:064x}" for index in (2, 1002, 1006)]
            rows = engine.assertions_citing(TENANT, ids)
            assert [row.object for row in rows] == ["2", "6"]
            return rows

        def cited_by(collection):
            results = engine.knowledge_source_batch(TENANT, collection=collection, citing=f"{1002:064x}")
            assert [r["source_evidence_cids"] for r in results] == [[f"{i:064x}" for i in (2, 1002)]]
            return results

        def preference(index):
            return engine.add_preference(Preference(TENANT, "u1", "format", f"Deliver report {index}"))

        tools = MemoryTools(engine)
        first = preference(-1)
        conflict = engine.add_contradiction(Contradiction(TENANT, "one", "two"))

        def find_preference():
            ids = tools._active_preference_ids(TENANT, "u1", "\tDELIVER Report -1 ")
            assert ids == [first]
            return ids

        def find_conflict():
            existing = engine.add_contradiction(Contradiction(TENANT, "two", "one"))
            assert existing == conflict
            return existing

        references = [engine.append_evidence(Evidence(TENANT, "u1", "user", "note", f"source {i}")) for i in range(4)]

        def read_sources():
            found = engine._citation_rows(TENANT, "main", references)
            assert set(found) == set(references)
            return found

        def replace_home(day):
            cid = references[day]
            def move(city, offset):
                engine.upsert_assertion(Assertion(
                    TENANT, "user", "residence", city, user_id="u1", status="active",
                    valid_from=START + timedelta(days=2 * day + offset), source_evidence_cids=[cid],
                ))

            move("Rome", 0)
            edge = engine.add_relation(Relation(TENANT, " User ", "lives_in", "Rome", valid_from=START,
                                                source_evidence_cids=[*references[2:], cid]))
            move("Zurich", 1)
            [row] = engine.knowledge_source_batch(TENANT, collection="relations", ids=[edge])
            return parse_dt(row["valid_to"]) == START + timedelta(days=2 * day + 1)

        def measure(start, end, day):
            for i in range(start, end):
                write(i)
                engine.add_relation(Relation(TENANT, "Example", "uses", str(i),
                                             source_evidence_cids=[f"{i:064x}", f"{i + 1000:064x}"]))
                preference(i)
                engine.append_evidence(Evidence(TENANT, "u1", "user", "note", f"unrelated {i}"))
                engine.add_contradiction(Contradiction(TENANT, "one", str(i)))
            return {
                "fact": cost(lambda: write(end)), "aliases": cost(read_names),
                "supersession": cost(lambda: replace_home(day)),
                "projection": cost(lambda: cited_by("assertions")),
                "related edges": cost(lambda: cited_by("relations")),
                "citations": cost(read_citations), "preference": cost(lambda: preference(end)),
                "preference match": cost(find_preference), "branch budget": cost(branch_budget),
                "unordered contradiction": cost(find_conflict), "sources": cost(read_sources),
            }

        early = measure(0, 24, day=0)
        for operation, steps_taken in measure(25, 525, day=1).items():
            assert steps_taken < 3 * early[operation], operation


def test_citation_page_is_independent_of_the_sqlite_parameter_limit(tmp_path):
    with SqliteEngine(tmp_path / "store") as engine:
        ids = [f"{index:064x}" for index in range(80)]
        fact = engine.upsert_assertion(Assertion(
            TENANT, "Atlas", "colour", "orange", status="active", source_evidence_cids=[ids[-1]],
        ))
        live = engine.append_evidence(Evidence(TENANT, "u1", "user", "note", "requested"))
        removed = engine.append_evidence(Evidence(TENANT, "u1", "user", "note", "removed"))
        engine.forget(TENANT, removed)
        engine._connect(TENANT).setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32)
        assert [row.id for row in engine.assertions_citing(TENANT, ids)] == [fact]
        page = engine._citation_rows(TENANT, "main", [live, *ids, removed, live])
        assert list(page) == [live] and page[live]["user_id"] == "u1"
        exported = engine.export_tenant(TENANT, {*ids, fact, live, removed})
        assert [row["id"] for row in exported["assertions"]] == [fact]
        assert [row["cid"] for row in exported["evidence"]] == [live]
        malformed = [key + "\x00extra" for key in (fact, live)]
        assert not engine._citation_rows(TENANT, "main", malformed)
        assert not engine.knowledge_source_batch(TENANT, ids=malformed)
        filtered = engine.export_tenant(TENANT, set(malformed))
        assert filtered["assertions"] == filtered["evidence"] == []

        # The indexed slots are a shortcut. Later references still count, once per row.
        tail = engine.upsert_assertion(Assertion(
            TENANT, "Vega", "uses", "Redis", user_id="u1", status="active", source_evidence_cids=ids))
        edge = engine.add_relation(Relation(TENANT, "Vega", "uses", "Redis", source_evidence_cids=ids))
        for table, key in (("assertions", tail), ("relations", edge)):
            for citation in (ids[0], ids[1], ids[-1]):
                rows = engine.knowledge_source_batch(TENANT, collection=table, ids=[*ids, key, key], citing=citation)
                assert [row["id"] for row in rows] == [key]
            assert not engine.knowledge_source_batch(TENANT, collection=table, citing=ids[0] + "\x00extra")
            assert not engine.knowledge_source_batch(TENANT, collection=table, citing="f" + ids[0][1:])


def test_reinforcement_needs_neither_relation_scan_nor_vector_payloads(tmp_path):

    with SqliteEngine(tmp_path) as engine:
        cid = engine.append_evidence(Evidence(TENANT, "u", "user", "chat", "Source", embedding=[0.5] * 64))
        engine.add_relation(Relation(TENANT, "user", "lives_in", "Paris", source_evidence_cids=[cid]))
        first = engine.upsert_assertion(Assertion(TENANT, "user", "residence", "Paris",
                                                  confidence=0.3, source_evidence_cids=[cid]))
        assert engine.set_assertion_embedding(TENANT, first, [0.25] * 64)
        reads = set()

        def record(action, table, column, *_):
            if action == sqlite3.SQLITE_READ:
                reads.add((table, column))
            return sqlite3.SQLITE_OK

        conn = engine._connect(TENANT)
        conn.set_authorizer(record)
        try:
            repeated = engine.upsert_assertion(Assertion(
                TENANT, "user", "residence", "Paris", confidence=0.95, source_evidence_cids=[cid],
            ))
        finally:
            conn.set_authorizer(None)
        assert repeated == first and engine.export_tenant(TENANT)["assertions"][0]["confidence"] == 0.95
        assert ("assertions", "predicate") in reads
        assert ("evidence", "embedding") not in reads
        assert "relations" not in {table for table, _ in reads}

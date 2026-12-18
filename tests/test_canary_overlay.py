"""Thin canaries must leave main exactly as full canary branches do.

Each case drives two in-memory engines through the same seeded sequence of promotion-gate
cycles (canary from main, candidate upserts and relations on it, merge or discard), mixed with
direct writes to main that leave retracted, superseded and differently trusted facts behind.
One engine runs with thin canaries, the other with ``MNEMOSYNE_THIN_CANARIES=0`` (the legacy
full branches). Their main branches must be identical after canonical relabelling, excluding
only the bookkeeping the golden harness documents (merged canaries, per-merge replay rows).

The mix includes retracted facts next to active facts of a lower trust tier.
A closed fact must stay closed, even when its earlier source was more trusted.

A second mix spells one attribute several ways ("lives_in" and "residence", "likes" and
"does_not_like"), adds additive predicates and gives facts different owners. Revision compares
semantic predicates, so a canary must copy every spelling of the attribute it revises: a canary
that copied only the exact predicate would show the gate no supersession and still supersede
at merge.
"""

from __future__ import annotations

import random
from typing import Any

import pytest

from eval.perf.golden_equivalence import (
    BOOKKEEPING_OPS,
    MERGE_REPLAY_KEYS,
    REPLAY_MARK,
    canonical,
    deterministic_runtime,
    diff,
)
from mnemosyne.canary_overlay import THIN_CANARIES_ENV

TENANT = "overlay-prop"
SUBJECTS = ["S0", "S1", "S2", "S3"]
OBJECTS = ["red", "blue", "green", "amber"]
# Spellings of two attributes (one of them additive, with its negation) and a plain one.
PREDICATES = ["lives_in", "residence", "resides_in", "likes", "like", "does_not_like", "is"]
OWNERS = [None, None, "u1", "u2"]


def _ops(seed: int, *, semantic: bool = False) -> list[tuple[Any, ...]]:
    rng = random.Random(seed)
    ops: list[tuple[Any, ...]] = []

    def spelling() -> tuple[Any, ...]:
        # Drawn only for the semantic mix, so the plain mix keeps its seeded sequences.
        return (rng.choice(PREDICATES), rng.choice(OWNERS)) if semantic else ()

    def main_write(statuses: list[str]) -> tuple[Any, ...]:
        return ("main", rng.choice(SUBJECTS), rng.choice(OBJECTS), rng.randint(0, 2), rng.choice(statuses),
                rng.random() < 0.7, *spelling())

    for _ in range(rng.randint(2, 7)):
        ops.append(main_write(["candidate", "candidate", "retracted", "superseded"]))
    for cycle in range(rng.randint(8, 22)):
        writes = [(rng.choice(SUBJECTS), rng.choice(OBJECTS), rng.randint(0, 2), rng.random() < 0.7, *spelling())
                  for _ in range(rng.randint(1, 3))]
        relations = [(rng.choice(SUBJECTS), rng.choice(PREDICATES if semantic else ["links", "owns"]),
                      rng.choice(OBJECTS if semantic else SUBJECTS))
                     for _ in range(rng.randint(0, 2))]
        # What the gate does on a canary before deciding: retrieve, recording access.
        read = (rng.choice(SUBJECTS), rng.random() < 0.5) if rng.random() < 0.85 else None
        ops.append(("gate", f"canary-prop-{cycle}", writes, relations, rng.random() < 0.8, read))
        if rng.random() < 0.12:
            ops.append(main_write(["candidate", "retracted"]))
    return ops


def _run(ops: list[tuple[Any, ...]], thin: bool, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], dict[str, Any]]:
    monkeypatch.setenv(THIN_CANARIES_ENV, "1" if thin else "0")
    with deterministic_runtime() as clock:
        from mnemosyne.engine import LocalMemoryEngine
        from mnemosyne.models import Assertion, Relation

        engine = LocalMemoryEngine()

        def fact(subject: str, obj: str, tier: int, status: str = "candidate",
                 predicate: str = "is", owner: str | None = None) -> Any:
            return Assertion(tenant_id=TENANT, user_id=owner, subject=subject, predicate=predicate, object=obj,
                             trust_tier=tier, status=status)

        reads: list[Any] = []
        for op in ops:
            if op[0] == "main":
                _, subject, obj, tier, status, tick, *spelled = op
                if tick:
                    clock.tick()
                engine.upsert_assertion(fact(subject, obj, tier, status, *spelled))
                continue
            _, name, writes, relations, merge, read = op
            clock.tick()
            engine.branch(name, frm="main", kind="canary", tenant_id=TENANT)
            for subject, obj, tier, tick, *spelled in writes:
                if tick:
                    clock.tick()
                engine.upsert_assertion(fact(subject, obj, tier, "candidate", *spelled), branch=name)
            for source, predicate, target in relations:
                engine.add_relation(Relation(tenant_id=TENANT, source=source, predicate=predicate, target=target),
                                    branch=name)
            if read is not None:
                # A draft must see the same prior merges as a full copy.
                clock.tick()
                subject, deep = read
                reads.append(engine.retrieve(f"what is {subject}", tenant_id=TENANT, branch=name, deep=deep).to_dict())
            clock.tick()
            if merge:
                engine.merge(name, "main", tenant_id=TENANT)
            else:
                engine.discard(name, tenant_id=TENANT)

        stats = dict(engine.overlay_stats)
        state = {
            "assertions": [a.to_dict() for a in engine.assertions.values() if a.branch == "main"],
            "relations": [r.to_dict() for r in engine.relations.values() if r.branch == "main"],
            "justifications": [j.to_dict() for j in engine.justifications.values()],
            "contradictions": [c.to_dict() for c in engine.contradictions.values()],
            "audit": [row for row in engine.audit_log
                      if row.get("op") not in BOOKKEEPING_OPS and not row.get(REPLAY_MARK)],
            "merges": [{k: v for k, v in row.items() if k not in MERGE_REPLAY_KEYS} for row in engine.merge_log],
        }
        return canonical({"state": {TENANT: state}, "reads": reads}), stats


@pytest.mark.parametrize("seed", range(40))
def test_thin_canaries_leave_main_exactly_as_full_branches(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    ops = _ops(seed)
    thin, stats = _run(ops, True, monkeypatch)
    full, legacy_stats = _run(ops, False, monkeypatch)
    assert legacy_stats["created"] == 0, "the legacy run must not use overlays"
    gates = [op for op in ops if op[0] == "gate"]
    assert stats["created"] == len(gates)
    assert stats["merged"] == sum(1 for op in gates if op[4])
    problems = diff(full, thin)
    assert not problems, f"seed {seed}: thin canaries drifted from full branches:\n" + "\n".join(problems)


@pytest.mark.parametrize("seed", range(40))
def test_thin_canaries_match_full_branches_across_predicate_spellings(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    ops = _ops(seed, semantic=True)
    thin, stats = _run(ops, True, monkeypatch)
    full, legacy_stats = _run(ops, False, monkeypatch)
    assert legacy_stats["created"] == 0 and stats["created"] == sum(1 for op in ops if op[0] == "gate")
    problems = diff(full, thin)
    assert not problems, f"seed {seed}: thin canaries drifted from full branches:\n" + "\n".join(problems)


@pytest.mark.parametrize("old, new, old_object, new_object", [
    ("lives_in", "residence", "Paris", "Berlin"),
    ("likes", "does_not_like", "coffee", "coffee"),
    ("residence", "residence", "Paris", "Berlin"),
])
@pytest.mark.parametrize("thin", [True, False])
def test_a_canary_shows_the_gate_a_revision_under_another_spelling(
    old: str, new: str, old_object: str, new_object: str, thin: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The supersession rail reads the canary: it must see what the merge will do."""
    from datetime import UTC, datetime, timedelta

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Assertion

    monkeypatch.setenv(THIN_CANARIES_ENV, "1" if thin else "0")
    start = datetime(2026, 1, 1, tzinfo=UTC)
    engine = LocalMemoryEngine()
    current = engine.upsert_assertion(Assertion(
        tenant_id=TENANT, user_id="u", subject="user", predicate=old, object=old_object, status="active",
        valid_from=start))
    engine.branch("canary-spelling", frm="main", kind="canary", tenant_id=TENANT)
    engine.upsert_assertion(Assertion(
        tenant_id=TENANT, user_id="u", subject="user", predicate=new, object=new_object, status="active",
        valid_from=start + timedelta(days=1)), branch="canary-spelling")
    assert engine.superseded_fact_ids_on_branch(TENANT, "canary-spelling", {current}) == {current}
    engine.merge("canary-spelling", "main", tenant_id=TENANT)
    assert engine.superseded_fact_ids_on_branch(TENANT, "main", {current}) == {current}


@pytest.mark.parametrize("owner", [None, "u"])
@pytest.mark.parametrize("thin", [True, False])
def test_a_merged_revision_closes_the_old_facts_relation_on_main(
    thin: bool, owner: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fact superseded on a canary must not keep its edge open in main's graph.

    The canary closes its copy of the relation. The merge replays the superseded copy, which
    takes no part in revision, and then unions relation windows, where an open window wins: the
    replay itself has to end the relation on main.
    """
    from datetime import UTC, datetime, timedelta

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Assertion, Evidence, Relation

    monkeypatch.setenv(THIN_CANARIES_ENV, "1" if thin else "0")
    start = datetime(2026, 1, 1, tzinfo=UTC)
    engine = LocalMemoryEngine()
    for step, city in enumerate(["Dakar", "Hanoi", "Dakar", "Hanoi", "Tbilisi"]):
        moment = start + timedelta(minutes=step)
        cid = engine.append_evidence(Evidence(
            tenant_id=TENANT, user_id="u", actor="user", source_type="doc", created_at=moment,
            content=f"Statement {step}: Entity lives in {city}.", access_policy={"tenant": TENANT}))
        name = f"canary-city-{step}"
        engine.branch(name, frm="main", kind="canary", tenant_id=TENANT)
        engine.upsert_assertion(Assertion(
            tenant_id=TENANT, user_id=owner, subject="Entity", predicate="lives in", object=city, status="active",
            valid_from=moment, source_evidence_cids=[cid], access_policy={"tenant": TENANT}), branch=name)
        engine.add_relation(Relation(
            tenant_id=TENANT, source="Entity", predicate="lives in", target=city, valid_from=moment,
            source_evidence_cids=[cid], access_policy={"tenant": TENANT}), branch=name)
        engine.merge(name, "main", tenant_id=TENANT)
    facts = sorted((item.object, item.status) for item in engine.assertions.values() if item.branch == "main")
    assert facts == [("Dakar", "superseded")] * 2 + [("Hanoi", "superseded")] * 2 + [("Tbilisi", "active")]
    edges = {(item.target, item.valid_to is None) for item in engine.relations.values() if item.branch == "main"}
    assert edges == {("Dakar", False), ("Hanoi", False), ("Tbilisi", True)}


def test_retracted_trusted_fact_is_replayed_from_the_canary_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A retracted tier-0 fact cannot replace a current tier-1 fact on a later merge."""
    ops: list[tuple[Any, ...]] = [
        ("main", "S0", "red", 0, "retracted", True),
        ("gate", "canary-a", [("S0", "blue", 1, True)], [], True, None),
        ("gate", "canary-b", [("S1", "green", 0, True)], [], True, ("S0", False)),
        ("gate", "canary-c", [("S2", "amber", 0, True)], [], True, ("S0", True)),
    ]
    thin, _ = _run(ops, True, monkeypatch)
    full, _ = _run(ops, False, monkeypatch)
    assert not diff(full, thin)
    statuses = {row["object"]: row["status"] for row in thin["state"][TENANT]["assertions"]}
    assert statuses["blue"] == "active" and statuses["red"] == "retracted"


@pytest.mark.parametrize("materialize", [False, True])
def test_repeat_reads_count_only_on_the_canary(monkeypatch, materialize):
    from mnemosyne.engine import LocalMemoryEngine
    from tests.records import seed_assertion, seed_evidence

    monkeypatch.setenv(THIN_CANARIES_ENV, "1")
    engine = LocalMemoryEngine()
    policy = {"tenant": TENANT}
    cid = seed_evidence(engine, TENANT, "u", "The ferry stops at East Quay.", access_policy=policy,
                        metadata={"lifecycle": {"salience": 0.37}})
    aid = seed_assertion(engine, TENANT, "ferry", "stops at", "East Quay", user_id="u", status="active",
                         source_evidence_cids=[cid], access_policy=policy)
    engine.branch("draft", kind="canary", tenant_id=TENANT)
    for previous in (0, 1):
        result = engine.retrieve("Where does the ferry stop?", tenant_id=TENANT, branch="draft", filt={"user_id": "u"})
        hits = {hit.id: hit for hit in result.hits}
        assert result.explain["read_marks"] == {"assertions": 1, "evidence": 1}
        assert hits[aid].metadata["access_count"] == previous
        assert hits[cid].metadata.get("lifecycle", {}).get("access_count", 0) == previous
        lifecycle = engine.get_evidence(TENANT, cid, "draft").metadata["lifecycle"]
        assert lifecycle["access_count"] == previous + 1
        assert lifecycle["salience"] == 0.37
    assert engine.overlay_stats["materialized"] == 0
    if materialize:
        _ = engine.assertions  # Convert the draft before merging it.
        assert engine.get_evidence(TENANT, cid, "draft").metadata["lifecycle"]["access_count"] == 2
    engine.merge("draft", tenant_id=TENANT)
    assert engine.get_evidence(TENANT, cid).metadata.get("lifecycle", {}).get("access_count", 0) == 0
    assert engine._get_projection_for_adapter(TENANT, "main", "assertion", aid).access_count == 0


def test_corrected_fact_survives_subsequent_unrelated_canary_merges(monkeypatch):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Assertion, Evidence

    monkeypatch.setenv(THIN_CANARIES_ENV, "1")
    engine = LocalMemoryEngine()
    cids = [engine.append_evidence(Evidence(TENANT, "u", "user", "chat", f"The studio is in {city}."))
            for city in ("Sydney", "Osaka")]
    previous = engine.upsert_assertion(Assertion(
        TENANT, "studio", "location", "Sydney", user_id="u", status="active", source_evidence_cids=cids[:1]))
    engine.branch("move", kind="canary", tenant_id=TENANT)
    current = engine.upsert_assertion(Assertion(
        TENANT, "studio", "location", "Osaka", user_id="u", status="active", source_evidence_cids=cids[1:],
        calibration={"replaces_assertion_id": previous}), "move")
    engine.merge("move", tenant_id=TENANT)
    for name in ("next", "later"):
        engine.branch(name, kind="canary", tenant_id=TENANT)
        engine.merge(name, tenant_id=TENANT)
    facts = {row["id"]: row for row in engine.export_tenant(TENANT)["assertions"] if row["branch"] == "main"}
    assert engine.overlay_stats["merged"] == 3
    assert set(facts) == {previous, current}
    assert (facts[previous]["status"], facts[previous]["superseded_by"]) == ("superseded", current)
    assert (facts[current]["status"], facts[current]["calibration"]["replaces_assertion_id"]) == ("active", previous)


def test_interrupted_canary_publication_is_atomic_and_retryable(monkeypatch):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Assertion, Relation

    monkeypatch.setenv(THIN_CANARIES_ENV, "1")
    engine = LocalMemoryEngine()
    engine.branch("draft", kind="canary", tenant_id=TENANT)
    aid = engine.upsert_assertion(Assertion(TENANT, "studio", "location", "Osaka"), "draft")
    rid = engine.add_relation(Relation(TENANT, "studio", "location", "Osaka"), "draft")
    before = list(engine.audit_log)
    original = engine._record_merge

    def fail(*args):
        original(*args)
        raise OSError("interrupted merge")

    with monkeypatch.context() as patch:
        patch.setattr(engine, "_record_merge", fail)
        with pytest.raises(OSError, match="interrupted merge"):
            engine.merge("draft", tenant_id=TENANT)
    assert not engine.merge_log and engine.audit_log == before
    for store, key in ((engine._assertion_items, aid), (engine._relation_items, rid)):
        assert not store.in_branch(TENANT, "main")
        assert {r.id for r in store.in_branch(TENANT, "draft").values()} == {key}
    report = engine.merge("draft", tenant_id=TENANT)
    assert (report.assertions_added, report.relations_added) == (1, 1)
    assert len(engine.merge_log) == engine.overlay_stats["merged"] == 1


def test_canary_publication_removes_only_its_private_vector_copies(monkeypatch):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Assertion

    monkeypatch.setenv(THIN_CANARIES_ENV, "1")
    engine = LocalMemoryEngine()
    fact = Assertion(TENANT, "studio", "location", "Sydney")
    aid = engine.upsert_assertion(fact)
    assert engine.set_assertion_embedding(TENANT, aid, [1.0] * 1024, space="stored-studio-v1")
    engine.branch("work", kind="canary", tenant_id=TENANT)
    engine.upsert_assertion(fact, "work")
    draft, main = [("assertion", TENANT, branch, aid) for branch in ("work", "main")]
    assert draft in engine._item_embeddings and engine._item_embedding_spaces[draft] == "stored-studio-v1"
    engine.merge("work", tenant_id=TENANT)
    assert engine.overlay_stats["merged"] == 1
    for table in (engine._item_embeddings, engine._item_embedding_spaces):
        assert draft not in table and main in table


@pytest.mark.parametrize("operation", ["branch", "discard"])
def test_failed_canary_registry_write_keeps_branch_and_receipts_in_sync(operation, monkeypatch):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Assertion

    monkeypatch.setenv(THIN_CANARIES_ENV, "1")
    engine = LocalMemoryEngine()
    if operation == "discard":
        engine.branch("trial", kind="canary", tenant_id=TENANT)
        engine.upsert_assertion(Assertion(TENANT, "studio", "location", "Osaka"), "trial")
    audit = engine._audit
    before = list(engine.audit_log)

    def fail(*args, **kwargs):
        audit(*args, **kwargs)
        raise OSError("receipt failed")

    def write():
        if operation == "branch":
            engine.branch("trial", kind="canary", tenant_id=TENANT)
        else:
            engine.discard("trial", tenant_id=TENANT)

    with monkeypatch.context() as patch:
        patch.setattr(engine, "_audit", fail)
        with pytest.raises(OSError, match="receipt failed"):
            write()
    assert engine.audit_log == before
    assert ("trial" in engine.list_branches(TENANT)) == ("trial" in engine._overlays) == (operation == "discard")
    assert len(engine._assertion_items.in_branch(TENANT, "trial")) == (1 if operation == "discard" else 0)
    write()
    assert ("trial" in engine.list_branches(TENANT)) == (operation == "branch")
    assert not engine._assertion_items.in_branch(TENANT, "trial")


def test_saving_a_maintained_answer_keeps_the_canary_addressable_until_discard(monkeypatch):
    from mnemosyne.engine import LocalMemoryEngine
    from tests.test_mental_model_storage import record

    monkeypatch.setenv(THIN_CANARIES_ENV, "1")
    engine = LocalMemoryEngine()
    engine.branch("trial", kind="canary", tenant_id=TENANT)
    saved = engine.save_mental_model_record(TENANT, "m", record(TENANT, branch="trial"), branch="trial")
    engine.merge("trial", tenant_id=TENANT)
    assert "trial" in engine.list_branches(TENANT)
    assert engine.get_mental_model_record(TENANT, "m", "trial") == saved
    assert engine.get_mental_model_record(TENANT, "m") is None
    engine.discard("trial", tenant_id=TENANT)
    engine.branch("trial", kind="canary", tenant_id=TENANT)
    assert engine.get_mental_model_record(TENANT, "m", "trial") is None

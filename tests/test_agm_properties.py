"""Lease #13 — AGM expansion/revision/contraction + ATMS labels (I2 / FR-10)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from mnemosyne.belief import AGM_OPERATIONS, BeliefRevisionCore, agm_operation
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Assertion

TENANT = "tenant-agm"
USER = "user-agm"


def _assertion(
    subject: str,
    predicate: str,
    object_value: str,
    *,
    confidence: float = 0.8,
    valid_from: datetime | None = None,
) -> Assertion:
    return Assertion(
        tenant_id=TENANT,
        user_id=USER,
        subject=subject,
        predicate=predicate,
        object=object_value,
        confidence=confidence,
        valid_from=valid_from or datetime(2026, 1, 1, tzinfo=UTC),
        status="active",
        trust_tier=3,
        access_policy={"tenant": TENANT},
    )


def test_agm_operations_map_includes_contraction() -> None:
    assert AGM_OPERATIONS["ADD"] == "expansion"
    assert AGM_OPERATIONS["SUPERSEDE"] == "revision"
    assert AGM_OPERATIONS["CONTRACTION"] == "contraction"
    assert agm_operation("CONTRACTION") == "contraction"
    assert agm_operation("NOOP") == "none"


def test_revise_surfaces_agm_operation_and_atms_labels() -> None:
    engine = LocalMemoryEngine()
    core = BeliefRevisionCore(engine)
    report = core.revise(_assertion("ship", "status", "docked"), rule="seed")
    assert report.operation == "ADD"
    assert report.agm_operation == "expansion"
    assert report.assertion_id in report.atms_by_assertion_id
    assert report.atms_by_assertion_id[report.assertion_id] == "in"


def test_expansion_keeps_belief_in() -> None:
    engine = LocalMemoryEngine()
    core = BeliefRevisionCore(engine)
    r = core.revise(_assertion("alpha", "is", "1", confidence=0.7))
    assert r.agm_operation == "expansion"
    assert core.atms_label(TENANT, r.assertion_id) == "in"
    statuses = {a.id: a.status for a in engine.assertions.values() if a.tenant_id == TENANT}
    assert statuses[r.assertion_id] == "active"


def test_revision_minimal_change_supersede() -> None:
    engine = LocalMemoryEngine()
    core = BeliefRevisionCore(engine)
    first = core.revise(_assertion("project", "status", "draft", confidence=0.6))
    assert first.agm_operation == "expansion"
    newer = _assertion("project", "status", "shipped", confidence=0.95)
    newer.valid_from = datetime(2026, 3, 1, tzinfo=UTC)
    second = core.revise(newer, rule="newer fact")
    assert second.operation == "SUPERSEDE"
    assert second.agm_operation == "revision"
    assert second.atms_by_assertion_id[second.assertion_id] == "in"
    # Prior peer remains in store; new belief is in
    assert core.atms_label(TENANT, second.assertion_id) == "in"


def test_contraction_retracts_root_and_cascade_dependents() -> None:
    engine = LocalMemoryEngine()
    core = BeliefRevisionCore(engine)
    source = core.revise(_assertion("primary", "says", "A"))
    derived = _assertion("derived", "is", "A-dependent")
    dep = core.add_derived_belief(
        derived,
        dependency_ids=[source.assertion_id],
        rule="if source then conclusion",
    )
    report = core.contract(TENANT, source.assertion_id, reason="operator contraction")
    assert report.operation == "CONTRACTION"
    assert report.agm_operation == "contraction"
    assert source.assertion_id in report.affected_assertion_ids
    assert dep.assertion_id in report.affected_assertion_ids
    # ATMS: both out after contraction cascade
    assert report.atms_by_assertion_id[source.assertion_id] == "out"
    assert report.atms_by_assertion_id[dep.assertion_id] == "out"
    assert core.atms_label(TENANT, source.assertion_id) == "out"
    assert core.atms_label(TENANT, dep.assertion_id) == "out"
    exported = engine.export_tenant(TENANT)
    statuses = {item["id"]: item["status"] for item in exported["assertions"]}
    assert statuses[source.assertion_id] == "retracted"
    assert statuses[dep.assertion_id] == "retracted"


def test_contraction_scopes_cascade_to_requested_branch() -> None:
    """contract(branch=X) must not retract assertions on another branch."""
    engine = LocalMemoryEngine()
    engine.branch("experiment", frm="main", kind="scratch")
    core = BeliefRevisionCore(engine)
    main_report = core.revise(_assertion("topic", "is", "main-value"), branch="main")
    other = _assertion("topic", "is", "other-value")
    other.branch = "experiment"
    other_report = core.revise(other, branch="experiment")
    report = core.contract(
        TENANT, other_report.assertion_id, reason="drop experiment", branch="experiment"
    )
    assert report.agm_operation == "contraction"
    assert core.atms_label(TENANT, other_report.assertion_id, branch="experiment") == "out"
    assert core.atms_label(TENANT, main_report.assertion_id, branch="main") == "in"
    statuses = {
        (a.id, a.branch): a.status
        for a in engine.assertions.values()
        if a.tenant_id == TENANT
    }
    assert statuses[(main_report.assertion_id, "main")] == "active"
    assert statuses[(other_report.assertion_id, "experiment")] == "retracted"


def test_contraction_isolates_engine_branch_clones_same_id() -> None:
    """engine.branch() clones assertions with the same id — cascade must not collapse them."""
    engine = LocalMemoryEngine()
    core = BeliefRevisionCore(engine)
    seed = core.revise(_assertion("clone-topic", "is", "shared"))
    engine.branch("scratch", frm="main", kind="scratch")
    # Same assertion id now exists on main and scratch
    clones = [
        a for a in engine.assertions.values() if a.tenant_id == TENANT and a.id == seed.assertion_id
    ]
    assert {a.branch for a in clones} == {"main", "scratch"}
    report = core.contract(TENANT, seed.assertion_id, reason="contract main only", branch="main")
    assert report.agm_operation == "contraction"
    statuses = {
        (a.id, a.branch): a.status
        for a in engine.assertions.values()
        if a.tenant_id == TENANT and a.id == seed.assertion_id
    }
    assert statuses[(seed.assertion_id, "main")] == "retracted"
    assert statuses[(seed.assertion_id, "scratch")] == "active"
    assert core.atms_label(TENANT, seed.assertion_id, branch="main") == "out"
    assert core.atms_label(TENANT, seed.assertion_id, branch="scratch") == "in"


def test_atms_label_branch_scopes_derived_belief_clone_dependencies() -> None:
    """Derived belief + clone: contracting main source must not leave scratch ATMS wrong."""
    engine = LocalMemoryEngine()
    core = BeliefRevisionCore(engine)
    source = core.revise(_assertion("dep-root", "says", "A"))
    derived = _assertion("dep-child", "is", "A-dependent")
    child = core.add_derived_belief(
        derived,
        dependency_ids=[source.assertion_id],
        rule="if source then conclusion",
    )
    engine.branch("scratch", frm="main", kind="scratch")
    # Contract only main source — scratch keeps source+child active
    core.contract(TENANT, source.assertion_id, reason="contract main source", branch="main")
    assert core.atms_label(TENANT, source.assertion_id, branch="main") == "out"
    assert core.atms_label(TENANT, child.assertion_id, branch="main") == "out"
    # Scratch clones still active; child ATMS must use scratch-local dep status (in)
    assert core.atms_label(TENANT, source.assertion_id, branch="scratch") == "in"
    assert core.atms_label(TENANT, child.assertion_id, branch="scratch") == "in"


def test_contraction_retains_unrelated_belief_consistency() -> None:
    """Contracting one belief must not retract an independent expansion."""
    engine = LocalMemoryEngine()
    core = BeliefRevisionCore(engine)
    keep = core.revise(_assertion("unrelated", "fact", "stable"))
    drop = core.revise(_assertion("ephemeral", "fact", "gone"))
    report = core.contract(TENANT, drop.assertion_id, reason="drop ephemeral")
    assert report.agm_operation == "contraction"
    assert core.atms_label(TENANT, keep.assertion_id) == "in"
    assert core.atms_label(TENANT, drop.assertion_id) == "out"
    statuses = {
        a.id: a.status
        for a in engine.assertions.values()
        if a.tenant_id == TENANT
    }
    assert statuses[keep.assertion_id] == "active"
    assert statuses[drop.assertion_id] == "retracted"


def test_derivation_reports_and_audits_its_actual_dependencies():
    engine = LocalMemoryEngine()
    core = BeliefRevisionCore(engine)
    root = core.revise(_assertion("party", "venue", "lighthouse")).assertion_id
    core.contract(TENANT, root)
    child = core.add_derived_belief(_assertion("party", "access", "stairs"), [root])
    label = core.atms_label(TENANT, child.assertion_id)
    assert child.atms_by_assertion_id[child.assertion_id] == label == "out"
    receipt, = (row for row in engine.audit_log if row["target_id"] == child.justification_id)
    assert receipt["diff"]["dependencies"] == [root]


def test_one_revision_publishes_one_complete_snapshot(tmp_path, monkeypatch):
    store = tmp_path / "beliefs.json"
    published = []
    replace = Path.replace

    def publish(path, target):
        if target == store:
            published.append(path.read_bytes())
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", publish)
    with LocalMemoryEngine(store_path=store) as engine:
        core = BeliefRevisionCore(engine)
        root = core.revise(_assertion("party", "venue", "lighthouse"))
        published.clear()
        child = core.add_derived_belief(_assertion("party", "access", "stairs"), [root.assertion_id])
        assert published == [store.read_bytes()]
    with LocalMemoryEngine(store_path=store) as reader:
        key = reader._branch_key(TENANT, "main", child.assertion_id)
        assert reader.assertions[key].justification_id == child.justification_id
        assert reader.justifications[child.justification_id].dependency_ids == [root.assertion_id]


@pytest.mark.parametrize("fault", ["support", "publish", "contract"])
def test_interrupted_revision_is_invisible_and_retryable(tmp_path, monkeypatch, fault):
    store = tmp_path / "beliefs.json"
    with LocalMemoryEngine(store_path=store) as engine:
        core = BeliefRevisionCore(engine)
        root = core.revise(_assertion("party", "venue", "lighthouse"))
        original, disk = engine.export_tenant(TENANT), store.read_bytes()
        corrected = _assertion("party", "venue", "hotel", valid_from=datetime(2026, 3, 1, tzinfo=UTC))

        def apply():
            if fault == "contract":
                return core.contract(TENANT, root.assertion_id)
            return core.revise(corrected)

        def fail(*args, **kwargs):
            raise OSError("interrupted write")

        with monkeypatch.context() as patch:
            if fault == "support":
                patch.setattr(engine, "add_justification", fail)
            else:
                patch.setattr(Path, "replace", fail)
            with pytest.raises(OSError, match="interrupted write"):
                apply()
        assert store.read_bytes() == disk
        assert engine.export_tenant(TENANT) == original
        assert apply().operation == ("CONTRACTION" if fault == "contract" else "SUPERSEDE")
        assert core.atms_label(TENANT, root.assertion_id) == "out"
    with LocalMemoryEngine(store_path=store) as reader:
        assert BeliefRevisionCore(reader).atms_label(TENANT, root.assertion_id) == "out"


def test_chain_retraction_visits_each_reachable_assertion_once(monkeypatch):
    from mnemosyne.branch_index import BranchIndexedStore

    engine = LocalMemoryEngine()
    core = BeliefRevisionCore(engine)
    chain = [core.revise(_assertion("source", "says", "day")).assertion_id]
    for i in range(72):
        step = core.add_derived_belief(_assertion(str(i), "says", "day"), chain[-1:])
        chain.append(step.assertion_id)
    visited = 0
    items = BranchIndexedStore.items

    def count_rows(store):
        nonlocal visited
        for row in items(store):
            if store is engine.assertions:
                visited += 1
            yield row

    monkeypatch.setattr(BranchIndexedStore, "items", count_rows)
    assert core.cascade_invalidate(TENANT, chain[0], branch="main") == chain
    assert visited <= 2 * len(chain)

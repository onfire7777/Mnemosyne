"""The supersession rail reads the candidate branch without copying the tenant.

``capture-batch --consolidate`` sends every fact candidate through the promotion gate, and
the gate's pre-merge check used to export the whole tenant (``export_tenant`` ->
``dataclasses.asdict`` on every memory) once per candidate. The store grows with every
document, so batch ingest went quadratic. The rail now reads only the active facts it
budgets. These tests pin that the answer, every gate decision and the rail budget are
exactly what the export path produced, and that the check no longer scales with the
number of documents in the store.
"""

from __future__ import annotations

import random
import time
from contextlib import closing
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest

from eval.g0.write_gating import _BudgetExtractor, _append, _budget_case, _worker
from mnemosyne import models
from mnemosyne.consolidation import ConsolidationWorker, ProviderProposalLedger
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Assertion, utc_now
from mnemosyne.security import TrustTier
from tests.records import database_peer, sql_reads, trace_sql

TENANT = "rail-read-tenant"
OTHER = "rail-read-other-tenant"


def _legacy_rail_read(
    self: ConsolidationWorker, tenant_id: str, budget: Any, candidate_branch: str, engine=None
) -> set[str]:
    """The pre-fix behaviour: deep-copy the tenant and filter the export."""
    return budget.branch_superseded_ids((engine or self.engine).export_tenant(tenant_id), candidate_branch)


def _fact(tenant: str, subject: str, obj: str, cid: str, *, trust_tier: int, valid_from: Any = None) -> Assertion:
    kwargs: dict[str, Any] = {}
    if valid_from is not None:
        kwargs["valid_from"] = valid_from
    return Assertion(
        tenant_id=tenant,
        subject=subject,
        predicate="value is",
        object=obj,
        source_evidence_cids=[cid],
        status="active",
        trust_tier=trust_tier,
        access_policy={"tenant": tenant},
        **kwargs,
    )


# --------------------------------------------------------------------------- differential


def _track_full_exports(engine, monkeypatch):
    exports = []
    original = engine.export_tenant

    def measured(tenant_id, ids=None):
        if ids is None:
            exports.append(tenant_id)
        return original(tenant_id, ids)

    monkeypatch.setattr(engine, "export_tenant", measured)
    return exports


def test_worker_rechecks_sources_and_replays_proposals_without_exporting_history(engine, monkeypatch):
    tenant = f"sleep-{uuid4()}"
    worker = ConsolidationWorker(engine, [_budget_case()], consolidation_min_steps=0)
    source = _append(engine, tenant, "delivery by train")
    erased = _append(engine, tenant, "private draft")
    engine.forget(tenant, erased)
    engine.upsert_assertion(_fact(tenant, "Delivery", "train", source, trust_tier=int(TrustTier.NORMAL)))
    ledger = ProviderProposalLedger(engine)
    request = dict(tenant_id=tenant, branch="main", role="evidence_summarizer", strategy="rail",
                   request={"evidence": [{"cid": source, "sensitivity": 0, "access_policy": {"tenant": tenant}}]})
    first = ledger.load_or_run(**request, run=lambda: {"summary": "By train."})
    exports = _track_full_exports(engine, monkeypatch)
    with trace_sql(engine, tenant) as queries:
        admitted = worker._select_sleep_cids(tenant, "main", [source, erased], now=utc_now(), user_id="g0-eval")
        replay = ledger.load_or_run(**request, run=lambda: pytest.fail("live proposal was missed"))
    assert admitted == ([source], {erased: "erased"}, None)
    assert replay["summary"] == "By train."
    assert replay["_proposal_record"]["replayed"] and replay["_proposal_record"]["cid"] == first["_proposal_record"]["cid"]
    assert not exports and not sql_reads(queries, "audit_log", "deletion_log", "merge_log")


def test_mutation_limits_exclude_retired_sources_without_exporting_the_tenant(engine, monkeypatch):
    tenant = f"budget-{uuid4()}"
    worker = ConsolidationWorker(engine, [_budget_case()], consolidation_min_steps=0)
    live = _append(engine, tenant, "active")
    current = _append(engine, tenant, "still current", metadata={"summary": {"retired_at": None, "superseded_by": []}})
    expired = _append(engine, tenant, "retired")
    erased = _append(engine, tenant, "erased")
    engine.retire_evidence(tenant, expired)
    engine.forget(tenant, erased)
    for index, summary in enumerate(({"status": "StAlE"}, {"retired_at": "yesterday"}, {"superseded_by": live})):
        _append(engine, tenant, f"obsolete {index}", metadata={"summary": summary})
    fact = engine.upsert_assertion(_fact(tenant, "Atlas", "one", live, trust_tier=int(TrustTier.NORMAL)))
    engine.branch("candidate", frm="main", kind="canary", tenant_id=tenant)
    new = engine.append_evidence(models.Evidence(tenant, "g0-eval", "user", "chat", "correction"), branch="candidate")
    engine.upsert_assertion(_fact(tenant, "Atlas", "two", new, trust_tier=int(TrustTier.DIRECT_USER)), branch="candidate")
    exports = _track_full_exports(engine, monkeypatch)
    with trace_sql(engine, tenant) as queries:
        budget = worker._new_mutation_rail_budget(tenant, "main")
        superseded = worker._branch_superseded_fact_ids(tenant, budget, "candidate")
    assert budget.active_fact_ids == {fact}
    assert budget.active_memory_cids == {live, current}
    assert superseded == {fact}
    assert not exports and not sql_reads(queries, "audit_log", "deletion_log", "merge_log")


def test_cleanup_limits_cannot_mix_facts_before_erasure_with_memories_after(engine):
    peer = database_peer(engine)
    if peer is None:
        pytest.skip("requires independent database connections")
    with closing(peer):
        tenant = f"budget-{uuid4()}"
        cid = _append(engine, tenant, "active")
        fact = engine.upsert_assertion(_fact(tenant, "Atlas", "one", cid, trust_tier=int(TrustTier.NORMAL)))
        before = ({fact}, {cid})
        assert engine._mutation_scope(tenant, "main") == before
        started = False

        def forget_once(sql):
            nonlocal started
            if not started and sql_reads([sql], "evidence"):
                started = True
                peer.forget(tenant, cid)

        with trace_sql(engine, tenant, before=forget_once):
            during = engine._mutation_scope(tenant, "main")
        after = engine._mutation_scope(tenant, "main")
        assert started and after == (set(), set())
        assert during in (before, after)


def test_rail_read_equals_the_export_snapshot_on_random_branch_states() -> None:
    """Fast read == export filter, across tenants, branches and every supersession outcome."""
    non_empty = 0
    for seed in range(12):
        rng = random.Random(seed)
        engine = LocalMemoryEngine()
        worker = ConsolidationWorker(engine, [_budget_case()], consolidation_min_steps=0)
        subjects: dict[str, int] = {}
        for tenant in (TENANT, OTHER):
            subjects[tenant] = rng.randint(3, 9)
            for index in range(subjects[tenant]):
                cid = _append(engine, tenant, f"Entity {index} value is alpha.")
                engine.upsert_assertion(_fact(tenant, f"Entity {index}", "alpha", cid, trust_tier=int(TrustTier.NORMAL)))
        budget = worker._new_mutation_rail_budget(TENANT, "main")
        assert budget.active_fact_ids, "the budget must see active facts to make the check meaningful"

        branches: dict[str, set[str]] = {TENANT: {"main"}, OTHER: {"main"}}
        for step in range(rng.randint(8, 20)):
            tenant = rng.choice((TENANT, OTHER))
            if rng.random() < 0.3:
                name = f"canary-{rng.randint(0, 3)}"
                engine.branch(name, frm="main", kind="canary", tenant_id=tenant)
                branches[tenant].add(name)
                continue
            branch = rng.choice(sorted(branches[tenant]))
            index = rng.randrange(subjects[tenant])
            cid = _append(engine, tenant, f"Entity {index} value is step {step}.")
            outcome = rng.choice(("trust_supersede", "trust_rejected", "recency_supersede", "historical", "reinforce"))
            if outcome == "trust_supersede":
                fact = _fact(tenant, f"Entity {index}", f"v{step}", cid, trust_tier=int(TrustTier.DIRECT_USER))
            elif outcome == "trust_rejected":
                fact = _fact(tenant, f"Entity {index}", f"v{step}", cid, trust_tier=int(TrustTier.UNTRUSTED_EXTERNAL))
            elif outcome == "recency_supersede":
                fact = _fact(tenant, f"Entity {index}", f"v{step}", cid, trust_tier=int(TrustTier.NORMAL),
                             valid_from=utc_now() + timedelta(days=1 + step))
            elif outcome == "historical":
                fact = _fact(tenant, f"Entity {index}", f"v{step}", cid, trust_tier=int(TrustTier.NORMAL),
                             valid_from=utc_now() - timedelta(days=365))
            else:
                fact = _fact(tenant, f"Entity {index}", "alpha", cid, trust_tier=int(TrustTier.NORMAL))
            engine.upsert_assertion(fact, branch=branch)

        snapshot = worker._export_snapshot(TENANT)
        for name in sorted(branches[TENANT] | branches[OTHER] | {"no-such-branch"}):
            fast = worker._branch_superseded_fact_ids(TENANT, budget, name)
            assert fast == budget.branch_superseded_ids(snapshot, name), (seed, name)
            non_empty += bool(fast)
    assert non_empty >= 5, "the random states never superseded a budgeted fact - the test would prove nothing"


# --------------------------------------------------------------------------- end to end


def _scenario(rate: float | None, count: int, engine=None, tenant=TENANT, *, require_ignition=False) -> tuple[Any, Any]:
    """``count`` active alpha facts, then corroborated beta candidates that supersede them."""
    if engine is None:
        engine = LocalMemoryEngine()
    replacements: list[str] = []
    for index in range(count):
        cid = _append(engine, tenant, f"Entity {index} value is alpha.")
        engine.upsert_assertion(_fact(tenant, f"Entity {index}", "alpha", cid, trust_tier=int(TrustTier.NORMAL)))
        replacements.append(
            _append(engine, tenant, f"Entity {index} value is beta.", metadata={"consolidation": {"prediction_error": 1.0}})
        )
        replacements.append(
            _append(
                engine,
                tenant,
                f"Independent note: Entity {index} value is beta.",
                metadata={"consolidation": {"prediction_error": 1.0}},
                source_type="note",
            )
        )
    worker = _worker(
        engine,
        max_supersession_rate=rate,
        gate_cases=[_budget_case()],
        candidate_extractor=_BudgetExtractor(count),
    )
    worker.gate.require_ignition = require_ignition
    run = worker.run_queue_payload(
        {
            "tenant_id": tenant,
            "source_evidence_cids": replacements,
            "prediction_error": {"score": 1.0},
            "passes": ["extractor", "resolver", "belief_reviser", "promotion_gate"],
        }
    )
    return engine, run


@pytest.mark.parametrize("rate, allowed, veto", [(0., 0, False), (.5, 1, False), (1., 2, False), (1., 0, True)])
def test_branch_copies_charge_the_original_active_facts(engine, rate, allowed, veto):
    tenant = f"rails-{uuid4().hex}"
    _, run = _scenario(rate, 2, engine, tenant, require_ignition=veto)
    rail = next(item["details"] for item in run.pass_results if item["name"] == "mutation_rails")
    main = [r for r in engine.export_tenant(tenant)["assertions"] if r["branch"] == "main"]
    changed = {r["id"] for r in main if r["object"] == "alpha" and r["status"] == "superseded"}
    assert len(changed) == rail["supersessions_used"] == allowed
    assert changed == set(rail["superseded_fact_ids"])
    assert sum(r["object"] == "beta" and r["status"] == "active" for r in main) == allowed
    assert bool(rail["violations"]) == (allowed < 2 and not veto)
    if veto:
        assert len(run.candidate_results) == 2
        assert all("ignition_not_ready" in str(row["failed_cases"]) for row in run.candidate_results)


def _normalized(engine: LocalMemoryEngine, run: Any) -> dict[str, Any]:
    """Everything the gate decided, with random assertion ids replaced by their statements."""
    statements = {item.id: f"{item.subject} {item.predicate} {item.object}" for item in engine.assertions.values()}
    rails = dict(next(item["details"] for item in run.pass_results if item["name"] == "mutation_rails"))
    rails["superseded_fact_ids"] = sorted(statements[item] for item in rails["superseded_fact_ids"])
    main = sorted(
        (item.subject, item.predicate, item.object, item.status)
        for item in engine.assertions.values()
        if item.tenant_id == TENANT and item.branch == "main"
    )
    return {"candidates": list(run.candidate_results), "rails": rails, "main": main, "skipped": list(run.skipped)}


def _count_exports(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls = [0]
    original = LocalMemoryEngine.export_tenant

    def counted(self: LocalMemoryEngine, tenant_id: str) -> dict[str, Any]:
        calls[0] += 1
        return original(self, tenant_id)

    monkeypatch.setattr(LocalMemoryEngine, "export_tenant", counted)
    return calls


@pytest.mark.parametrize("rate", [0.0, 0.25, 0.5, 1.0, None])
@pytest.mark.parametrize("count", [4, 6])
def test_gate_decisions_are_identical_to_the_export_snapshot_path(
    monkeypatch: pytest.MonkeyPatch, rate: float | None, count: int
) -> None:
    exports = _count_exports(monkeypatch)
    engine_new, run_new = _scenario(rate, count)
    new_exports = exports[0]

    monkeypatch.setattr(ConsolidationWorker, "_branch_superseded_fact_ids", _legacy_rail_read)
    exports[0] = 0
    engine_old, run_old = _scenario(rate, count)
    old_exports = exports[0]

    new, old = _normalized(engine_new, run_new), _normalized(engine_old, run_old)
    assert new == old
    # Every candidate reached the rail on the old path (one export each); none export now.
    assert old_exports - new_exports == count
    if rate == 0.0:
        assert new["rails"]["violations"], "rate 0 must trip the supersession rail"
        assert not any(item["promoted"] for item in new["candidates"])
    if rate == 1.0:
        assert not new["rails"]["violations"]
        assert all(item["promoted"] for item in new["candidates"])
        assert len(new["rails"]["superseded_fact_ids"]) == count
    if rate == 0.5:
        promoted = sum(bool(item["promoted"]) for item in new["candidates"])
        assert 0 < promoted < count, "a half budget must promote some candidates and stop the rest"


def test_budget_extractor_keeps_numbered_siblings_and_alternative_values_separate():
    engine = LocalMemoryEngine()
    texts = ("Entity 1 value is beta.", "Entity 11 value is beta.", "Entity 10 value is beta.",
             "Entity 1 value is alpha.", "Independent note: Entity 1 value is beta.")
    cids = [_append(engine, TENANT, text) for text in texts]
    rows = [engine.get_evidence(TENANT, cid) for cid in cids]
    proposals = _BudgetExtractor(12).extract(TENANT, {}, rows)["candidates"]
    assert proposals[1]["source_evidence_cids"] == [cids[0], cids[4]]
    assert proposals[10]["source_evidence_cids"] == [cids[2]]
    assert proposals[11]["source_evidence_cids"] == [cids[1]]


def test_rail_exports_no_longer_grow_with_the_number_of_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    exports = _count_exports(monkeypatch)
    seen = {}
    for count in (3, 12):
        exports[0] = 0
        _, run = _scenario(1.0, count)
        assert len(run.candidate_results) == count
        assert all(item["promoted"] for item in run.candidate_results)
        seen[count] = exports[0]
    assert seen[3] == seen[12], seen


# --------------------------------------------------------------------------- scaling


def _store(docs: int, facts: int) -> tuple[ConsolidationWorker, Any, str]:
    engine = LocalMemoryEngine()
    for index in range(docs):
        _append(engine, TENANT, f"Corpus document {index} about subject {index % 97}.")
    for index in range(facts):
        cid = _append(engine, TENANT, f"Entity {index} value is alpha.")
        engine.upsert_assertion(_fact(TENANT, f"Entity {index}", "alpha", cid, trust_tier=int(TrustTier.NORMAL)))
    worker = ConsolidationWorker(engine, [_budget_case()], consolidation_min_steps=0)
    budget = worker._new_mutation_rail_budget(TENANT, "main")
    branch = "canary-scaling"
    engine.branch(branch, frm="main", kind="canary", tenant_id=TENANT)
    cid = _append(engine, TENANT, "Entity 0 value is beta.")
    engine.upsert_assertion(_fact(TENANT, "Entity 0", "beta", cid, trust_tier=int(TrustTier.DIRECT_USER)), branch=branch)
    return worker, budget, branch


def test_rail_check_cost_does_not_grow_with_the_corpus_250_vs_2000_documents(monkeypatch: pytest.MonkeyPatch) -> None:
    copies = [0]
    for cls in (models.Evidence, models.Assertion, models.Relation):
        original = cls.to_dict

        def counted(self: Any, _original: Any = original) -> dict[str, Any]:
            copies[0] += 1
            return _original(self)

        monkeypatch.setattr(cls, "to_dict", counted)

    fast_copies, legacy_copies, fast_seconds = {}, {}, {}
    for docs in (250, 2000):
        worker, budget, branch = _store(docs, facts=40)
        copies[0] = 0
        fast = worker._branch_superseded_fact_ids(TENANT, budget, branch)
        fast_copies[docs] = copies[0]
        copies[0] = 0
        legacy = _legacy_rail_read(worker, TENANT, budget, branch)
        legacy_copies[docs] = copies[0]
        superseded_entity_0 = {
            item.id
            for item in worker.engine.assertions.values()
            if item.branch == "main" and item.subject == "Entity 0" and item.object == "alpha"
        }
        assert fast == legacy == superseded_entity_0
        best = float("inf")
        for _ in range(7):
            start = time.perf_counter()
            worker._branch_superseded_fact_ids(TENANT, budget, branch)
            best = min(best, time.perf_counter() - start)
        fast_seconds[docs] = best

    # The fix copies nothing, whatever the corpus size ...
    assert fast_copies == {250: 0, 2000: 0}
    # ... while the export it replaces copied every document of the tenant.
    assert legacy_copies[2000] > 4 * legacy_copies[250], legacy_copies
    # Only the 40 budgeted facts are looked up, so 8x the documents costs about the same.
    assert fast_seconds[2000] < 3 * fast_seconds[250] + 0.002, fast_seconds

"""Phase-2 Task 6 — SqliteEngine branch / merge / discard and the durable
``SqliteQueue`` lease lane, pinned against the ``LocalMemoryEngine`` parity
oracle and the ``InProcessQueue`` surface.

Coverage:

* the cross-engine merge parity shapes ``test_parity_merge_branch_into_main``
  asserts — ``evidence_added`` / ``assertions_added`` / ``assertions_merged`` /
  ``relations_added`` / ``conflicts == []`` / ``merged_on_main`` — plus the
  MergeReport POSITIONAL field order (from_branch, into_branch, evidence_added,
  assertions_added, assertions_merged, relations_added, conflicts);
* the replay-upsert reinforce path (same-object merge → ``assertions_merged``);
* branch isolation vs Local (branch writes never leak to main and vice versa;
  evidence keeps its cid across branches, assertions/relations get fresh ids);
* discard removes ONLY that branch (registry + rows), leaving main and siblings;
* a ``PromotionGate``-against-SqliteEngine smoke through ``.branches`` /
  ``_reset_branch``;
* ``SqliteQueue`` lease priority order + complete/fail/dead lifecycle +
  visibility (a leased job is never re-leased) parity vs ``InProcessQueue``, and
  a ``QueueWorker`` drain;
* the T3-review handoff: a real-tenant merge audit (never ``"*"``) reconstructs
  ``export_tenant``'s merge_log identically to Local and never bleeds across
  tenant files.
"""
from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.gate import PromotionGate
from mnemosyne.models import Assertion, Evidence, MergeReport, Relation
from mnemosyne.queue import InProcessQueue, QueueWorker, SqliteQueue
from mnemosyne.sqlite_engine import SqliteEngine

TENANT = "tenant-topaz"
USER = "analyst"


def _engines(tmp_path: Path) -> tuple[SqliteEngine, LocalMemoryEngine]:
    # Deterministic HashingEmbeddingProvider + default policy on both, so every
    # derived field (cid, reality class, embedding) is byte-identical.
    return SqliteEngine(tmp_path / "root"), LocalMemoryEngine()


def _evidence(tenant: str, content: str) -> Evidence:
    return Evidence(
        tenant_id=tenant,
        user_id=USER,
        actor="user",
        source_type="chat",
        content=content,
        access_policy={"tenant": tenant},
    )


def _assertion(tenant: str, *, subject: str, object: str, branch: str, cids: list[str], trust_tier: int = 1) -> Assertion:
    return Assertion(
        tenant_id=tenant,
        user_id=USER,
        branch=branch,
        subject=subject,
        predicate="is",
        object=object,
        confidence=0.9,
        trust_tier=trust_tier,
        source_evidence_cids=cids,
        access_policy={"tenant": tenant},
        status="active",
    )


def _relation(tenant: str, *, branch: str, cids: list[str]) -> Relation:
    return Relation(
        tenant_id=tenant,
        branch=branch,
        source="beacon",
        predicate="emits",
        target="topaz glow",
        source_evidence_cids=cids,
        access_policy={"tenant": tenant},
    )


def _merge_scenario(engine, tenant: str) -> tuple[MergeReport, bool]:
    """The ``test_parity_merge_branch_into_main`` scenario: branch off empty
    main, write one evidence/assertion/relation on the branch, merge into main."""
    engine.branch("cand", frm="main", tenant_id=tenant)
    cid = engine.append_evidence(
        _evidence(tenant, "Branch merge evidence about the topaz beacon."), branch="cand"
    )
    engine.upsert_assertion(
        _assertion(tenant, subject="beacon", object="topaz", branch="cand", cids=[cid]), branch="cand"
    )
    engine.add_relation(_relation(tenant, branch="cand", cids=[cid]), branch="cand")
    report = engine.merge("cand", into="main", tenant_id=tenant)
    merged_on_main = engine.get_evidence(tenant, cid, branch="main") is not None
    return report, merged_on_main


# --- merge parity ------------------------------------------------------------


def test_merge_branch_into_main_shapes(tmp_path: Path) -> None:
    sqlite_engine, local = _engines(tmp_path)
    s_report, s_merged = _merge_scenario(sqlite_engine, TENANT)
    oracle_report, oracle_merged = _merge_scenario(local, TENANT)

    # The exact shapes test_parity_merge_branch_into_main asserts.
    assert s_report.evidence_added == 1
    assert s_report.assertions_added == 1
    assert s_report.assertions_merged == 0
    assert s_report.relations_added == 1
    assert s_report.conflicts == []
    assert s_report.from_branch == "cand"
    assert s_report.into_branch == "main"
    assert s_merged is True

    # Cross-engine: the whole MergeReport dict matches the Local oracle, EXCEPT
    # assertion_id_map, whose keys/values are per-run random assertion ids (each
    # engine ran its own _merge_scenario). Both engines preserve the source id
    # for a no-peer merge, so each map is a single identity entry.
    s_dict = s_report.to_dict()
    oracle_dict = oracle_report.to_dict()
    s_map = s_dict.pop("assertion_id_map")
    oracle_map = oracle_dict.pop("assertion_id_map")
    assert s_dict == oracle_dict
    assert s_merged == oracle_merged
    for id_map in (s_map, oracle_map):
        assert len(id_map) == 1
        [(source_id, dest_id)] = id_map.items()
        assert dest_id == source_id


def test_merge_report_field_order_is_positional() -> None:
    # R1: MergeReport(frm, into, evidence_added, assertions_added,
    # assertions_merged, relations_added, conflicts) — positional field order.
    report = MergeReport("frm", "into", 1, 2, 3, 4, [])
    assert report.from_branch == "frm"
    assert report.into_branch == "into"
    assert report.evidence_added == 1
    assert report.assertions_added == 2
    assert report.assertions_merged == 3
    assert report.relations_added == 4
    assert report.conflicts == []
    # assertion_id_map is a TRAILING field: the seven historical positional args
    # still construct a valid report and it defaults to an empty map.
    assert report.assertion_id_map == {}
    assert list(report.to_dict()) == [
        "from_branch",
        "into_branch",
        "evidence_added",
        "assertions_added",
        "assertions_merged",
        "relations_added",
        "conflicts",
        "assertion_id_map",
    ]


def test_merge_same_object_reinforces_as_merged(tmp_path: Path) -> None:
    # Replay-upsert semantics: a branch assertion whose (subject, predicate,
    # object) already exists active on main reinforces (no new row) → counts as
    # assertions_merged, not assertions_added — identical to Local.
    def scenario(engine, tenant):
        cid = engine.append_evidence(_evidence(tenant, "Main note about the beacon."))
        engine.upsert_assertion(_assertion(tenant, subject="beacon", object="topaz", branch="main", cids=[cid]))
        engine.branch("cand", frm="main", tenant_id=tenant)
        return engine.merge("cand", into="main", tenant_id=tenant)

    sqlite_engine, local = _engines(tmp_path)
    s = scenario(sqlite_engine, TENANT)
    oracle = scenario(local, TENANT)
    assert s.assertions_merged == 1
    assert s.assertions_added == 0
    # Everything but assertion_id_map matches the Local oracle. The map itself is
    # engine-specific: SqliteEngine mints a fresh id when branch() clones main's
    # assertion (so the reinforced source id differs from its main destination),
    # while Local preserves it (identity). Both are complete source->destination
    # maps with exactly one entry pointing at the single reinforced main row.
    s_dict = s.to_dict()
    oracle_dict = oracle.to_dict()
    s_map = s_dict.pop("assertion_id_map")
    oracle_map = oracle_dict.pop("assertion_id_map")
    assert s_dict == oracle_dict
    for id_map in (s_map, oracle_map):
        assert len(id_map) == 1
        [dest_id] = id_map.values()
        assert isinstance(dest_id, str) and dest_id


def test_repeated_merges_leave_the_history_local_leaves(tmp_path: Path) -> None:
    # branch() gives its copies fresh ids. A merge has to replay a copy onto the
    # row it came from: a superseded copy takes no part in revision, so under its
    # fresh id every merge added one more row per superseded fact - the history
    # doubled with each merge of anything at all. Local keeps ids and is the oracle.
    from datetime import UTC, datetime, timedelta

    start = datetime(2026, 1, 1, tzinfo=UTC)

    def scenario(engine, tenant):
        for step, city in enumerate(["Dakar", "Hanoi", "Dakar", "Hanoi", "Tbilisi"]):
            moment = start + timedelta(minutes=step)
            cid = engine.append_evidence(_evidence(tenant, f"Statement {step}: Entity lives in {city}."))
            name = f"canary-{step}"
            engine.branch(name, frm="main", kind="canary", tenant_id=tenant)
            engine.upsert_assertion(Assertion(
                tenant_id=tenant, user_id=USER, subject="Entity", predicate="lives in", object=city,
                status="active", valid_from=moment, source_evidence_cids=[cid],
                access_policy={"tenant": tenant}), branch=name)
            engine.add_relation(Relation(
                tenant_id=tenant, source="Entity", predicate="lives in", target=city, valid_from=moment,
                source_evidence_cids=[cid], access_policy={"tenant": tenant}), branch=name)
            engine.merge(name, into="main", tenant_id=tenant)
        for step in range(6):  # merges that touch nothing of the chain
            name = f"unrelated-{step}"
            engine.branch(name, frm="main", kind="canary", tenant_id=tenant)
            engine.upsert_assertion(Assertion(
                tenant_id=tenant, user_id=USER, subject=f"Other {step}", predicate="status", object="fine",
                status="active", valid_from=start, access_policy={"tenant": tenant}), branch=name)
            engine.merge(name, into="main", tenant_id=tenant)
        exported = engine.export_tenant(tenant)
        facts = sorted((row["subject"], row["object"], row["status"], row["valid_to"], row["version"])
                       for row in exported["assertions"] if row["branch"] == "main")
        edges = sorted((row["target"], row["valid_from"], row["valid_to"])
                       for row in exported["relations"] if row["branch"] == "main")
        chains = {row["id"]: row["superseded_by"] for row in exported["assertions"] if row["branch"] == "main"}
        return facts, edges, chains

    sqlite_engine, local = _engines(tmp_path)
    facts, edges, chains = scenario(sqlite_engine, TENANT)
    oracle_facts, oracle_edges, _ = scenario(local, TENANT)
    assert facts == oracle_facts
    assert edges == oracle_edges
    assert sum(1 for row in facts if row[2] == "superseded") == 4
    # every supersession link names a row that is on main, not a branch copy
    assert all(target is None or target in chains for target in chains.values())


# --- branch isolation --------------------------------------------------------


def test_branch_isolation_vs_local(tmp_path: Path) -> None:
    def observe(engine, tenant):
        base = engine.append_evidence(_evidence(tenant, "Shared base note on main."))
        engine.branch("cand", frm="main", tenant_id=tenant)
        cand_only = engine.append_evidence(_evidence(tenant, "Candidate-only note."), branch="cand")
        main_only = engine.append_evidence(_evidence(tenant, "Main-only note."))
        return {
            "base_on_main": engine.get_evidence(tenant, base, branch="main") is not None,
            "base_on_cand": engine.get_evidence(tenant, base, branch="cand") is not None,
            "cand_only_on_cand": engine.get_evidence(tenant, cand_only, branch="cand") is not None,
            "cand_only_leaked_to_main": engine.get_evidence(tenant, cand_only, branch="main") is not None,
            "main_only_on_main": engine.get_evidence(tenant, main_only, branch="main") is not None,
            "main_only_leaked_to_cand": engine.get_evidence(tenant, main_only, branch="cand") is not None,
        }

    sqlite_engine, local = _engines(tmp_path)
    s = observe(sqlite_engine, TENANT)
    oracle = observe(local, TENANT)
    assert s == oracle
    # Concrete isolation guarantees (the shape parity above pins them to Local).
    assert s["base_on_cand"] is True  # copied at branch time
    assert s["cand_only_on_cand"] is True
    assert s["cand_only_leaked_to_main"] is False
    assert s["main_only_on_main"] is True
    assert s["main_only_leaked_to_cand"] is False


def test_branch_keeps_evidence_cid_fresh_ids_for_assertions_relations(tmp_path: Path) -> None:
    sqlite_engine, _ = _engines(tmp_path)
    cid = sqlite_engine.append_evidence(_evidence(TENANT, "Main note about the beacon."))
    sqlite_engine.upsert_assertion(
        _assertion(TENANT, subject="beacon", object="topaz", branch="main", cids=[cid])
    )
    sqlite_engine.add_relation(_relation(TENANT, branch="main", cids=[cid]))
    sqlite_engine.branch("cand", frm="main", tenant_id=TENANT)

    export = sqlite_engine.export_tenant(TENANT)
    ev_by_branch = {(e["branch"], e["cid"]) for e in export["evidence"]}
    # evidence keeps its cid across branches (same cid on main and cand).
    assert ("main", cid) in ev_by_branch
    assert ("cand", cid) in ev_by_branch

    a_main = {a["id"] for a in export["assertions"] if a["branch"] == "main"}
    a_cand = {a["id"] for a in export["assertions"] if a["branch"] == "cand"}
    r_main = {r["id"] for r in export["relations"] if r["branch"] == "main"}
    r_cand = {r["id"] for r in export["relations"] if r["branch"] == "cand"}
    assert a_main and a_cand and a_main.isdisjoint(a_cand)  # fresh uuid4 ids
    assert r_main and r_cand and r_main.isdisjoint(r_cand)


def test_branch_preserves_persisted_evidence_and_fts_order(tmp_path: Path) -> None:
    from mnemosyne.sqlite_schema import pack_embedding

    engine, _ = _engines(tmp_path)
    first = engine.append_evidence(_evidence(TENANT, "I will review the beacon tomorrow."))
    engine.append_evidence(_evidence(TENANT, "Review a different topic."))
    operational = _evidence(TENANT, "beacon marked as an operational result")
    operational.source_type = "learning_tool_result"
    engine.append_evidence(operational)
    conn = engine._connect(TENANT)
    from mnemosyne.sqlite_engine import _EVIDENCE_INSERT, _evidence_insert_values

    with conn:
        conn.execute("UPDATE evidence SET embedding=? WHERE tenant_id=? AND branch='main' AND cid=?",
                     (pack_embedding([0.25, 0.5], dtype="f16"), TENANT, first))
        # Cross several copy chunks with keys deliberately out of insertion order.
        conn.executemany(_EVIDENCE_INSERT, (
            _evidence_insert_values(Evidence(TENANT, USER, "user", "chat", f"Note {i}", cid=f"{i:064x}"))
            for i in range(150, 0, -1)
        ))
    engine.branch("canary", kind="canary", tenant_id=TENANT)
    def rows(branch):
        return [{key: value for key, value in dict(row).items() if key != "branch"}
                for row in conn.execute("SELECT * FROM evidence WHERE tenant_id=? AND branch=? ORDER BY rowid",
                                        (TENANT, branch))]
    assert rows("canary") == rows("main")
    assert [r[0] for r in conn.execute(
        "SELECT cid FROM evidence_fts WHERE evidence_fts MATCH 'beacon' AND tenant_id=? AND branch=?",
        (TENANT, "canary"),
    )] == [first]
    assert not engine.merge("canary", tenant_id=TENANT).evidence_added
    assert rows("canary") == rows("main")


@pytest.mark.parametrize(("column", "invalid"), [
    ("metadata", "{broken"),
    ("document_segment_id", "invalid segment"),
    ("embedding", b"truncated"),
    ("created_at", "invalid date"),
])
def test_malformed_evidence_aborts_atomic_branch(tmp_path, column, invalid):
    engine, _ = _engines(tmp_path)
    cid = engine.append_evidence(_evidence(TENANT, "A source note."))
    conn = engine._connect(TENANT)
    with conn:
        conn.execute(f"UPDATE evidence SET {column}=? WHERE cid=?", (invalid, cid))
    with pytest.raises(ValueError):
        engine.branch("candidate", kind="canary", tenant_id=TENANT)
    assert "candidate" not in engine.list_branches(TENANT)
    assert conn.execute("SELECT count(*) FROM evidence WHERE branch='candidate'").fetchone()[0] == 0


def test_branch_normalizes_legacy_timestamp(tmp_path):
    engine, _ = _engines(tmp_path)
    cid = engine.append_evidence(_evidence(TENANT, "A legacy note."))
    conn = engine._connect(TENANT)
    with conn:
        conn.execute("UPDATE evidence SET created_at=? WHERE cid=?", ("2026-01-01T12:00:00-05:00", cid))
    engine.branch("candidate", kind="canary", tenant_id=TENANT)
    assert conn.execute(
        "SELECT created_at FROM evidence WHERE cid=? AND branch=?", (cid, "candidate")
    ).fetchone()[0] == "2026-01-01T17:00:00Z"


def test_nonexistent_parent_does_not_create_a_second_tenants_branch(engine):
    tenant, other = (str(uuid4()) for _ in range(2))
    engine.branch("private", tenant_id=tenant)
    with pytest.raises(ValueError, match="unknown branch"):
        engine.branch("scratch", frm="private", tenant_id=other)
    assert not {"private", "scratch"}.intersection(engine.list_branches(other))
    assert "private" in engine.list_branches(tenant)


@pytest.mark.parametrize("operation", ["discard", "merge", "source", "fact", "relation"])
def test_local_writes_reject_a_branch_owned_only_by_another_tenant(operation):
    engine = LocalMemoryEngine()
    engine.branch("private", tenant_id="red")
    calls = {
        "discard": lambda: engine.discard("private", tenant_id="blue"),
        "merge": lambda: engine.merge("private", tenant_id="blue"),
        "source": lambda: engine.append_evidence(_evidence("blue", "Other note"), "private"),
        "fact": lambda: engine.upsert_assertion(Assertion("blue", "A", "is", "B"), "private"),
        "relation": lambda: engine.add_relation(Relation("blue", "A", "is", "B"), "private"),
    }
    before = engine.export_all()
    with pytest.raises(ValueError, match="unknown branch"):
        calls[operation]()
    assert engine.export_all() == before


def test_local_legacy_receipts_use_the_specific_merge_even_after_reordering():
    engine = LocalMemoryEngine()
    results = {}
    for tenant in ("red", "blue"):
        engine.branch("draft", tenant_id=tenant)
        engine.upsert_assertion(Assertion(tenant, "test", "is", tenant), "draft")
        results[tenant] = engine.merge("draft", tenant_id=tenant).to_dict()
    engine.merge_log = list(reversed(list(results.values())))  # Old reports carried no tenant.
    engine.merge_log.append({**results["red"], "assertion_id_map": {"stray": "unverified"}})
    for tenant, report in results.items():
        assert engine.export_tenant(tenant)["merge_log"] == [report]
    assert engine.export_tenant("unknown")["merge_log"] == []


def test_one_merge_does_not_authorize_another_report_for_the_same_branch():
    engine = LocalMemoryEngine()
    report, _ = _merge_scenario(engine, TENANT)
    old = report.to_dict()
    # The only retained branch receipt is for the original. A second, unverifiable
    # report cannot inherit its identity just because the other tenant is gone.
    engine.merge_log = [old, {**old, "assertion_id_map": {"private": "unverified"}}]
    assert engine.export_tenant(TENANT)["merge_log"] == [old]


def test_branch_is_idempotent(tmp_path: Path) -> None:
    sqlite_engine, _ = _engines(tmp_path)
    sqlite_engine.append_evidence(_evidence(TENANT, "Main note."))
    sqlite_engine.branch("cand", frm="main", tenant_id=TENANT)
    before = sqlite_engine.export_tenant(TENANT)
    sqlite_engine.branch("cand", frm="main", tenant_id=TENANT)  # no-op
    sqlite_engine.branch("main", frm="main", tenant_id=TENANT)  # name == frm no-op
    after = sqlite_engine.export_tenant(TENANT)
    assert len(before["evidence"]) == len(after["evidence"])
    assert sorted(sqlite_engine.branches) == ["cand", "main"]


# --- discard -----------------------------------------------------------------


def test_discard_removes_only_that_branch(tmp_path: Path) -> None:
    def observe(engine, tenant):
        cid = engine.append_evidence(_evidence(tenant, "Base note on main."))
        engine.branch("b1", frm="main", tenant_id=tenant)
        engine.branch("b2", frm="main", tenant_id=tenant)
        b1_cid = engine.append_evidence(_evidence(tenant, "b1-only note."), branch="b1")
        b2_cid = engine.append_evidence(_evidence(tenant, "b2-only note."), branch="b2")
        engine.discard("b1", tenant_id=tenant)
        return {
            "b1_gone": engine.get_evidence(tenant, b1_cid, branch="b1") is None,
            "b2_intact": engine.get_evidence(tenant, b2_cid, branch="b2") is not None,
            "main_intact": engine.get_evidence(tenant, cid, branch="main") is not None,
            "branches": sorted(getattr(engine, "branches", {})),
        }

    sqlite_engine, local = _engines(tmp_path)
    s = observe(sqlite_engine, TENANT)
    oracle = observe(local, TENANT)
    assert s == oracle
    assert s["b1_gone"] is True
    assert s["b2_intact"] is True
    assert s["main_intact"] is True
    assert s["branches"] == ["b2", "main"]


def test_branch_merge_discard_require_tenant_and_guard_main(tmp_path: Path) -> None:
    sqlite_engine, _ = _engines(tmp_path)
    with pytest.raises(ValueError, match="requires tenant_id"):
        sqlite_engine.branch("cand", tenant_id="")
    with pytest.raises(ValueError, match="requires tenant_id"):
        sqlite_engine.merge("cand", into="main", tenant_id=None)
    with pytest.raises(ValueError, match="requires tenant_id"):
        sqlite_engine.discard("cand", tenant_id="")
    with pytest.raises(ValueError, match="main branch cannot be discarded"):
        sqlite_engine.discard("main", tenant_id=TENANT)
    with pytest.raises(ValueError, match="unknown branch"):
        sqlite_engine.branch("cand", frm="ghost", tenant_id=TENANT)


# --- PromotionGate smoke -----------------------------------------------------


def test_promotion_gate_reset_branch_smoke(tmp_path: Path) -> None:
    sqlite_engine, _ = _engines(tmp_path)
    sqlite_engine.append_evidence(_evidence(TENANT, "Base note."))
    sqlite_engine.branch("cand", frm="main", kind="canary", tenant_id=TENANT)

    # .branches is dict-shaped exactly like LocalMemoryEngine's registry.
    branches = sqlite_engine.branches
    assert isinstance(branches, dict)
    assert set(branches["cand"]) == {"from", "kind", "created_at"}
    assert branches["cand"]["from"] == "main"

    gate = PromotionGate(sqlite_engine, cases=[])
    assert "cand" in sqlite_engine.branches
    gate._reset_branch("cand", TENANT)
    assert "cand" not in sqlite_engine.branches
    # _reset_branch on an absent branch is a no-op (does not raise).
    gate._reset_branch("cand", TENANT)


# --- SqliteQueue lifecycle parity vs InProcessQueue --------------------------


def test_sqlite_queue_lease_priority_order_matches_inprocess(tmp_path: Path) -> None:
    priorities = [
        {"write_priority": {"effective_score": 0.2}},
        {"write_priority": {"effective_score": 0.9}},
        {"write_priority": {"score": 0.5}},
        {"other": "no-priority"},  # → 0.0
    ]

    def lease_order(queue):
        for payload in priorities:
            queue.enqueue("job", payload)
        seen = []
        while (job := queue.lease()) is not None:
            seen.append(_priority(job))
        return seen

    sqlite_queue = SqliteQueue(tmp_path / "q", "qt")
    inproc = InProcessQueue()
    sqlite_order = lease_order(sqlite_queue)
    inproc_order = lease_order(inproc)
    assert sqlite_order == inproc_order
    assert sqlite_order == [0.9, 0.5, 0.2, 0.0]  # strictly priority-desc


def _priority(job) -> float:
    wp = job.payload.get("write_priority") or {}
    return float(wp.get("effective_score", wp.get("score", 0.0)))


def test_sqlite_queue_visibility_and_lifecycle_parity(tmp_path: Path) -> None:
    def run(queue):
        job = queue.enqueue("job", {}, max_attempts=2)
        first = queue.lease()
        # Visibility: the leased job is 'running' and is NOT handed out again.
        assert first.id == job.id
        assert first.status == "running"
        assert first.attempts == 1
        assert queue.lease() is None
        queue.fail(job.id, "boom")  # attempts(1) < max(2) → retry, re-leasable
        after_first_fail = queue.snapshot()
        second = queue.lease()
        assert second.id == job.id
        assert second.attempts == 2
        queue.fail(job.id, "boom again")  # attempts(2) >= max(2) → dead
        # A second job that completes cleanly in the same queue.
        queue.enqueue("job", {})
        leased = queue.lease()
        queue.complete(leased.id)
        return after_first_fail, queue.snapshot()

    sqlite_queue = SqliteQueue(tmp_path / "q", "qt")
    inproc = InProcessQueue()
    s_retry, s_final = run(sqlite_queue)
    i_retry, i_final = run(inproc)
    assert s_retry == i_retry == {"retry": 1}
    # A finished job leaves the durable queue; the in-process queue keeps it for this run's report.
    assert s_final == {"dead": 1}
    assert i_final == {"dead": 1, "complete": 1}


def test_sqlite_queue_worker_drains_with_result(tmp_path: Path) -> None:
    queue = SqliteQueue(tmp_path / "q", "qt")
    queue.enqueue("echo", {"x": 7})
    worker = QueueWorker(queue, {"echo": lambda payload: {"echoed": payload["x"]}})
    drained = worker.drain(limit=5)
    assert [job.kind for job in drained] == ["echo"]
    assert drained[0].status == "complete"
    assert drained[0].result == {"echoed": 7}
    # The result lives on the returned job only: the finished row leaves the queue.
    assert queue.snapshot() == {}
    assert queue.list_jobs() == []


def test_sqlite_queue_no_handler_fails_job(tmp_path: Path) -> None:
    def run(queue):
        queue.enqueue("mystery", {})
        worker = QueueWorker(queue, {})
        job = worker.run_once()  # no handler → single fail; attempts(1) < 3 → retry
        return job.status, queue.snapshot()

    sqlite_status, sqlite_snap = run(SqliteQueue(tmp_path / "q", "qt"))
    inproc_status, inproc_snap = run(InProcessQueue())
    assert sqlite_snap == inproc_snap == {"retry": 1}
    assert sqlite_status == inproc_status


# --- T3-review handoff: "*"-tenant merge audit does not diverge exports -------


def test_star_tenant_merge_audit_export_no_divergence(tmp_path: Path) -> None:
    def merge_on(engine, tenant):
        _merge_scenario(engine, tenant)

    sqlite_engine, local = _engines(tmp_path)
    merge_on(sqlite_engine, "tenant-A")
    merge_on(local, "tenant-A")
    # A second tenant with NO merges must reconstruct an EMPTY merge_log — the
    # export_tenant filter admits audits whose tenant_id ∈ {tenant, "*"}, and a
    # real-tenant merge audit (never "*") must not bleed into tenant-B.
    sqlite_engine.append_evidence(_evidence("tenant-B", "B has no merges."))
    local.append_evidence(_evidence("tenant-B", "B has no merges."))

    a_sqlite = sqlite_engine.export_tenant("tenant-A")
    a_local = local.export_tenant("tenant-A")
    assert len(a_sqlite["merge_log"]) == 1
    assert len(a_local["merge_log"]) == 1

    def _without_map(entries: list[dict]) -> tuple[list[dict], list[dict]]:
        stripped, maps = [], []
        for entry in entries:
            entry = dict(entry)
            maps.append(entry.pop("assertion_id_map"))
            stripped.append(entry)
        return stripped, maps

    sqlite_stripped, sqlite_maps = _without_map(a_sqlite["merge_log"])
    local_stripped, local_maps = _without_map(a_local["merge_log"])
    # Everything but the (per-run-random-id) assertion_id_map matches Local.
    assert sqlite_stripped == local_stripped
    # Each engine's map is a single source->source identity entry (no-peer merge).
    for id_map in (*sqlite_maps, *local_maps):
        assert len(id_map) == 1
        [(source_id, dest_id)] = id_map.items()
        assert dest_id == source_id

    # The merge audit is recorded under the REAL tenant, not "*".
    merge_audits = [row for row in a_sqlite["audit_log"] if row.get("op") == "merge"]
    assert merge_audits and all(row["tenant_id"] == "tenant-A" for row in merge_audits)

    assert sqlite_engine.export_tenant("tenant-B")["merge_log"] == []
    assert local.export_tenant("tenant-B")["merge_log"] == []


def test_merge_assertion_id_map_persists_across_sqlite_reopen(tmp_path: Path) -> None:
    root = tmp_path / "root"
    engine = SqliteEngine(root)
    report, merged = _merge_scenario(engine, TENANT)
    assert merged is True
    assert report.assertion_id_map
    [(source_id, dest_id)] = report.assertion_id_map.items()
    assert dest_id == source_id  # SQLite preserves the source id for a no-peer merge.

    # Reconnect a fresh engine at the same root: the persisted merge audit must
    # reconstruct the complete assertion_id_map.
    reopened = SqliteEngine(root)
    merge_log = reopened.export_tenant(TENANT)["merge_log"]
    assert len(merge_log) == 1
    assert merge_log[0]["assertion_id_map"] == report.assertion_id_map


def test_discarded_canary_releases_its_search_data(tmp_path, monkeypatch):
    import gc
    import weakref

    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
    engine, _ = _engines(tmp_path)
    engine.append_evidence(_evidence(TENANT, "Shared audit trail."))
    name = "weekly-check"
    engine.branch(name, tenant_id=TENANT, kind="canary")
    private = engine.append_evidence(_evidence(TENANT, "Temporarily testing Indigo."), branch=name)
    scope = {"tenant_id": TENANT, "branch": name, "include_operational": True}
    # The same branch name in a different tenant must stay warm.
    engine.append_evidence(_evidence("green", "Other tenant."))
    engine.branch(name, tenant_id="green")
    sibling = {**scope, "tenant_id": "green"}
    other = engine._scan_oracle(sibling)
    scan = weakref.ref(engine._scan_oracle(scope))
    graph = weakref.ref(engine._graph_oracle(TENANT, name, scope))
    engine._segment_vector_map(TENANT, name)
    assert scan() and graph() and (TENANT, name) in engine._segment_vector_memo
    assert engine.lexical_search("Indigo", 1, scope)[0].id == private

    engine.discard(name, tenant_id=TENANT)
    gc.collect()
    assert scan() is None and graph() is None
    assert (TENANT, name) not in engine._segment_vector_memo
    assert engine._scan_oracle(sibling) is other
    engine.branch(name, tenant_id=TENANT, kind="canary")
    assert private not in {hit.id for hit in engine.lexical_search("Indigo", 4, scope)}
    engine.close()


def test_discard_protects_the_validated_snapshot_from_other_writers(tmp_path, monkeypatch):
    import sqlite3

    engine, _ = _engines(tmp_path)
    engine.branch("review", tenant_id=TENANT)
    peer = SqliteEngine(engine.root_dir)
    writer = peer._connect(TENANT)
    writer.execute("PRAGMA busy_timeout=0")
    original = engine._require_branch
    attempted = []

    def interleave(*args):
        original(*args)
        with writer, pytest.raises(sqlite3.OperationalError) as exc:
            writer.execute("UPDATE branches SET kind='protected' WHERE name='review'")
        attempted.append(exc.value.sqlite_errorcode)

    monkeypatch.setattr(engine, "_require_branch", interleave)
    try:
        engine.discard("review", tenant_id=TENANT)
        assert attempted == [sqlite3.SQLITE_BUSY]
        assert "review" not in peer.list_branches(TENANT)
    finally:
        peer.close()

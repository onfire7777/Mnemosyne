"""Source erasure removes project payloads from retained audit snapshots."""
import json
from copy import deepcopy
from uuid import uuid4

import pytest

from mnemosyne.erasure_ids import redact_source_audit_payload
from mnemosyne.experience.runtime import LearningRuntime


@pytest.mark.parametrize("mode", ["tombstone_recompute", "hard_delete_legal"])
def test_observed_project_output_erased_from_audit_and_learning_copies(engine, mode, monkeypatch):
    # Projection of tool output is opt-in; this test covers erasing projected output.
    monkeypatch.setenv("MNEMOSYNE_PROJECT_OBSERVATIONS", "1")
    tenant = "audit-erasure-" + uuid4().hex
    marker = "erasure_probe_value"
    runtime = LearningRuntime(engine)
    observed = runtime.observe_turn(tenant, "owner", "session", "Inspect project configuration", "",
        tool_events=[{"name": "shell", "source": "tool", "command": "cat config.json", "cwd": "/work",
                      "call_id": "read-config", "check_id": "config", "exit_code": 0,
                      "output": json.dumps({"setting": marker}),
                      "experiment_environment": {"version": 1, "kind": "python", "files": {"config.py": marker}}}])
    before = engine.export_tenant(tenant)
    source = next(row for row in before["evidence"] if row["actor"] == "tool")
    assert marker in json.dumps(before)
    projections = [row for row in before["assertions"] if marker in json.dumps(row)]
    assert projections, "The runtime must actually form the observed project claim"
    projection_ids = {row["id"] for row in projections}
    audits = [row for row in before["audit_log"] if row.get("target_id") in projection_ids]
    assert audits
    result = engine.forget(tenant, source["cid"], requested_by="legal", erasure_mode=mode)
    assert result["erased"]
    after = engine.export_tenant(tenant)
    assert marker not in json.dumps(after)
    state = runtime.writer.read(tenant)
    assert marker not in json.dumps(state)
    assert state["episodes"][observed["episode_id"]]["status"] == "erased"
    for prior in audits:
        retained = next(row for row in after["audit_log"] if row["id"] == prior["id"])
        assert retained["op"] == prior["op"]
        assert retained["target_id"] == prior["target_id"]
        assert retained["diff"]["source_payload_erased"] is True


def test_audit_scrub_handles_nested_reinforcement_and_preserves_unrelated_branch():
    snapshot = {"before": {"calibration": {"verification_contract": {"source_cid": "deleted", "object": "private"}}},
                "after": {"statement": "private"}, "branch": "main", "source": "assertion"}
    original = deepcopy(snapshot)
    assert redact_source_audit_payload(snapshot, {"deleted"}) == {"source_payload_erased": True}
    assert snapshot == original
    assert redact_source_audit_payload(snapshot, {"unrelated"}) == snapshot
    assert redact_source_audit_payload({**snapshot, "branch": "other"}, {"deleted"}) == {**snapshot, "branch": "other"}
    assert redact_source_audit_payload({"statement": "legacy"}, {"deleted"}, target_affected=True) == {
        "source_payload_erased": True}


def test_an_erasure_on_a_second_branch_keeps_the_first_branchs_report(engine):
    """A forget's own audit row is its custody report; the next branch must not wipe it."""
    from mnemosyne.models import Assertion, Evidence

    tenant = "audit-erasure-" + uuid4().hex
    cid = engine.append_evidence(Evidence(
        tenant_id=tenant, user_id="owner", actor="user", source_type="note",
        content="The archive opens on Mondays.", access_policy={"tenant": tenant}))
    engine.upsert_assertion(Assertion(
        tenant_id=tenant, subject="archive", predicate="opens", object="Mondays", status="active",
        source_evidence_cids=[cid], access_policy={"tenant": tenant}))
    engine.branch("review", frm="main", tenant_id=tenant)
    assert engine.forget(tenant, cid, requested_by="owner", branch="main")["erased"]
    first = next(row for row in engine.export_tenant(tenant)["audit_log"] if row["op"] == "forget")
    assert first["diff"]["retracted_assertions"]
    assert engine.forget(tenant, cid, requested_by="owner", branch="review")["erased"]
    reports = [row for row in engine.export_tenant(tenant)["audit_log"] if row["op"] == "forget"]
    assert len(reports) == 2
    assert reports[0]["diff"] == first["diff"]
    assert all(row["diff"]["retracted_assertions"] for row in reports)


@pytest.mark.parametrize("mode", ["tombstone_recompute", "hard_delete_legal"])
def test_forget_scrubs_the_sources_metadata_patch_but_keeps_unrelated_edits(engine, mode):
    from tests.records import seed_evidence

    tenant = "patch-audit-" + uuid4().hex
    for label in ("removed", "kept"):
        cid = seed_evidence(engine, tenant, "owner", f"trip {label}")
        if label == "removed":
            target = cid
        assert engine.update_evidence_metadata(tenant, cid, {"note": {"city": f"itinerary-{label}"}})

    def edits():
        return [r for r in engine.export_tenant(tenant)["audit_log"] if r["op"] == "update_evidence_metadata"]

    before = edits()
    assert len(before) == 2 and "itinerary-removed" in repr(before)
    assert engine.forget(tenant, target, requested_by="legal", erasure_mode=mode)["erased"]
    after = edits()
    assert len(after) == 2 and "itinerary-kept" in repr(after)
    assert "itinerary-removed" not in repr(after)


def test_forget_scrubs_observation_labels_even_if_its_payload_was_already_scrubbed():
    from collections import defaultdict

    from mnemosyne._engine_custody import ErasureLog
    from mnemosyne.privacy import ErasureMode

    scrub = ErasureLog("tenant", "user", "deleted", {"deleted"}, defaultdict(list, retracted_observations=["obs"]),
                       "main", ErasureMode.TOMBSTONE_RECOMPUTE).scrub
    row = {"op": "observation_upsert", "observation_id": "obs", "standing": 1,
           "diff": {"source_payload_erased": True}, "subject": "private", "topic": "trip"}
    clean = scrub(row)
    assert clean == {"op": "observation_upsert", "observation_id": "obs", "standing": 1,
                     "diff": {"source_payload_erased": True}}
    assert row["subject"] == "private"
    other = dict(row, branch="draft")
    assert scrub(other) == other


@pytest.mark.parametrize("mode", ["tombstone_recompute", "hard_delete_legal"])
def test_forget_scrubs_capture_and_duplicate_labels_without_losing_other_custody(engine, mode):
    from tests.records import seed_evidence

    tenant = "label-erase-" + uuid4().hex
    label = "sensitive-origin-name"

    def write():
        return seed_evidence(engine, tenant, "alice", "violet", source_identity=label)

    cid = write()
    assert write() == cid
    keep = seed_evidence(engine, tenant, "alice", "rose", source_identity="independent-origin")

    def events():
        return [r for r in engine.export_tenant(tenant)["audit_log"] if r["op"].startswith("append_evidence")]

    before = events()
    assert len(before) == 3 and label in repr(before)
    assert engine.forget(tenant, cid, requested_by="legal", erasure_mode=mode)["erased"]
    after = events()
    assert len(after) == len(before)
    assert label not in repr(after)
    assert [r for r in after if r["target_id"] == keep] == [r for r in before if r["target_id"] == keep]
    if mode == "hard_delete_legal":
        assert cid not in repr(after)
    else:
        assert write() == cid
        assert label not in repr(events())
        assert engine.get_evidence(tenant, cid) is None


def test_permanent_erasure_replaces_old_tombstone_references_in_retained_logs(engine):
    from tests.records import seed_evidence

    tenant = "upgrade-erase-" + uuid4().hex
    cid, keep = (seed_evidence(engine, tenant, "alice", word) for word in ("violet", "rose"))
    for target in (cid, keep):
        assert engine.forget(tenant, target)["erased"]

    def records():
        data = engine.export_tenant(tenant)
        return data["deletion_log"], [row for row in data["audit_log"] if row["op"] == "forget"]

    old, old_events = records()
    assert len(old) == len(old_events) == 2 and cid in repr(old) and cid in repr(old_events)
    result = engine.forget(tenant, cid, requested_by="legal", erasure_mode="hard_delete_legal")
    assert result["erased"] and result["cid"] == cid
    log, events = records()
    assert len(log) == len(events) == 3
    assert cid not in repr((log, events))
    for previous, current in ((old, log), (old_events, events)):
        assert [row for row in previous if keep in repr(row)] == [row for row in current if keep in repr(row)]


def test_scrub_follows_all_nested_lineage_spellings(engine):
    from tests.records import seed_evidence

    tenant = "nested-" + uuid4().hex
    cid = seed_evidence(engine, tenant, "alice", "violet")
    fields = ["source_evidence_cid", "source_summary_cids", "child_summary_cids", "input_cids"]
    for field in fields:
        source = cid if field.endswith("_cid") else [cid]
        diff = {"proposal": {"snapshot": "sensitive draft", field: source}}
        engine.record_audit_event(tenant, "writer", "publish_snapshot", field, diff)
    assert engine.forget(tenant, cid)["erased"]
    events = [r for r in engine.export_tenant(tenant)["audit_log"] if r["op"] == "publish_snapshot"]
    assert [e["diff"] for e in events] == [{"source_payload_erased": True}] * len(fields)


def test_audit_lineage_accepts_the_same_byte_key_aliases_as_postgres():
    cid = "af01" * 16
    for alias in (cid.upper(), "cidv1:" + cid, " ".join([cid[:8], cid[8:]])):
        diff = {"snapshot": "draft", "source_cids": ["unrelated", alias]}
        assert redact_source_audit_payload(diff, {cid}) == {"source_payload_erased": True}


def test_hard_delete_redacts_branch_merge_history_without_a_tenant_column():
    from mnemosyne.engine import LocalMemoryEngine
    from tests.records import seed_evidence

    engine, tenant = LocalMemoryEngine(), "single"
    cid = seed_evidence(engine, tenant, "alice", "violet")
    engine.record_audit_event("*", "engine", "merge", "work", {"source_cids": [cid]})
    # Old merge reports have no tenant field. Local exports join them to their branch's audit.
    engine.merge_log.append({"from_branch": "work", "conflicts": [{"evidence_ids": [cid]}]})
    before = engine.export_tenant(tenant)
    assert cid in repr(before["merge_log"])
    assert engine.forget(tenant, cid, requested_by="legal", erasure_mode="hard_delete_legal")["erased"]
    after = engine.export_tenant(tenant)
    assert len(after["merge_log"]) == 1
    assert cid not in repr((after["merge_log"], engine.audit_log))
    assert cid in repr(before["merge_log"])


@pytest.mark.parametrize("mode", ["tombstone_recompute", "hard_delete_legal"])
def test_erasure_skips_unrelated_receipts_and_still_finds_nested_aliases(engine, mode, monkeypatch):
    from mnemosyne._engine_custody import ErasureLog
    from mnemosyne.engine import LocalMemoryEngine
    from tests.records import seed_evidence

    tenant = "audit-index-" + uuid4().hex
    cid = seed_evidence(engine, tenant, "alice", "violet")
    for i in range(32):
        seed_evidence(engine, tenant, "alice", f"unrelated {i}", sensitivity=4)
    for alias in ("cidv1:" + cid.upper(), " ".join([cid[:6], cid[6:]]), cid[:4] + "\t" + cid[4:]):
        engine.record_audit_event(tenant, "worker", "snapshot", "old", {"before": {"evidence_ids": [alias]}})

    reads, redact = 0, ErasureLog.redact

    def track(self, record, **kwargs):
        nonlocal reads
        reads += kwargs.get("audit", False)
        return redact(self, record, **kwargs)

    monkeypatch.setattr(ErasureLog, "redact", track)
    assert engine.forget(tenant, cid, requested_by="legal", erasure_mode=mode)["erased"]
    rows = engine.export_tenant(tenant)["audit_log"]
    snapshots = [r["diff"] for r in rows if r["op"] == "snapshot"]
    assert snapshots == [{"source_payload_erased": True}] * 3
    assert sum(r["op"] == "append_evidence" and "source_type" in r["diff"] for r in rows) == 32
    if not isinstance(engine, LocalMemoryEngine):
        # SQL stores need not materialize every JSON object in a tenant's history.
        assert reads <= 5


def test_legacy_metadata_audits_with_prefixed_byte_targets_are_erased(engine):
    from tests.records import seed_evidence

    tenant = "alias-label-" + uuid4().hex
    cid = seed_evidence(engine, tenant, "alice", "violet")
    engine.record_audit_event(tenant, "legacy", "update_evidence_metadata", "cidv1:" + cid.upper(),
                              {"patch": {"label": "previous name"}})
    assert engine.forget(tenant, cid)["erased"]
    patches = [r["diff"] for r in engine.export_tenant(tenant)["audit_log"] if r["op"] == "update_evidence_metadata"]
    assert patches == [{"source_payload_erased": True}]

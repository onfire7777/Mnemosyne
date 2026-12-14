"""Immediate source writes must not outlive a failed local-store commit."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

import mnemosyne.engine as engine_module
from mnemosyne.cid_lists import evidence_epoch
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.ids import evidence_cid
from mnemosyne.journal import CIDJournal, journal_filename
from mnemosyne.models import Assertion, Contradiction, Evidence, Justification, Preference, Relation
from mnemosyne.policy import OperatingPolicy


def test_public_audit_write_and_exports_have_detached_nested_values():
    engine = LocalMemoryEngine()
    diff = {"decision": {"votes": [1]}}
    engine.record_audit_event("t", "owner", "review", "item", diff)
    diff["decision"]["votes"].append(2)
    for exported in (engine.export_tenant("t"), engine.export_all()):
        entry, = exported["audit_log"]
        assert entry["diff"]["decision"]["votes"] == [1]
        entry["diff"]["decision"]["votes"].clear()
        entry["actor"] = "changed"
    entry, = engine.export_tenant("t")["audit_log"]
    assert entry["actor"] == "owner" and entry["diff"]["decision"]["votes"] == [1]


@pytest.mark.parametrize("operation", [
    lambda e: e.record_audit_event("t", "owner", "review", "item", {}),
    lambda e: e.add_contradiction(Contradiction("t", "one", "two")),
    lambda e: e.add_justification(Justification("t", "one")),
    lambda e: e.add_preference(Preference("t", "owner", "format", "Markdown")),
    lambda e: e.add_relation(Relation("t", "one", "points to", "two")),
], ids=["audit", "contradiction", "justification", "preference", "relation"])
def test_failed_local_write_leaves_no_record_or_receipt(monkeypatch, operation):
    engine = LocalMemoryEngine()
    before = engine.export_tenant("t")

    def unavailable():
        raise OSError("disk full")
    monkeypatch.setattr(engine, "_persist", unavailable)
    with pytest.raises(OSError, match="disk full"):
        operation(engine)
    assert engine.export_tenant("t") == before


def evidence(content: str, *, actor: str = "user") -> Evidence:
    return Evidence(
        tenant_id="tenant", user_id="owner", actor=actor,
        source_type="chat", source_identity="source", content=content,
        metadata={"document": {"revision": 1}},
        access_policy={"tenant": "tenant"},
    )


def cid_for(row: Evidence) -> str:
    return evidence_cid(
        row.content, tenant_id=row.tenant_id, user_id=row.user_id,
        source_type=row.source_type, content_pointer=row.content_pointer,
        modality=row.modality, sensitivity=row.sensitivity,
    )


def fail_commit(monkeypatch: pytest.MonkeyPatch, *, stage: str) -> None:
    def fail(*_args, **_kwargs):
        raise OSError(f"injected {stage} failure")

    if stage == "fsync":
        monkeypatch.setattr(engine_module.os, "fsync", fail)
    else:
        monkeypatch.setattr(Path, "replace", fail)


@pytest.mark.parametrize("action", ["branch", "merge", "discard"])
def test_failed_branch_commit_can_be_retried_without_reopening(tmp_path, monkeypatch, action):
    store = tmp_path / "memory.json"
    with LocalMemoryEngine(store) as engine:
        if action != "branch":
            engine.branch("draft", tenant_id="t")
        branch = "main" if action == "branch" else "draft"
        cid = engine.append_evidence(Evidence("t", "u", "user", "chat", "oak", embedding=[0, 1]), branch)
        assert engine.set_evidence_segment_vectors("t", cid, [(0, 3, [1, 0])], branch)
        engine.upsert_assertion(Assertion("t", "wood", "is", "oak", source_evidence_cids=[cid]), branch)
        engine.add_relation(Relation("t", "wood", "is", "oak", source_evidence_cids=[cid]), branch)
        original = engine.export_all(), copy.deepcopy(engine._segment_vectors), store.read_bytes()
        operate = getattr(engine, action)
        with monkeypatch.context() as patch:
            fail_commit(patch, stage="replace")
            with pytest.raises(OSError, match="injected replace"):
                operate("draft", tenant_id="t")
        assert (engine.export_all(), engine._segment_vectors, store.read_bytes()) == original
        operate("draft", tenant_id="t")
        retained = {"main", "draft"} if action != "discard" else set()
        assert {key[1] for key in engine._segment_vectors} == retained
        assert {row.branch for row in engine.assertions.values()} == retained


def test_failed_move_preserves_live_fact_and_relation_then_updates_both_on_retry(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    then, now = (datetime(year, 1, 1, tzinfo=UTC) for year in (2020, 2026))
    with LocalMemoryEngine(tmp_path / "memory.json") as engine:
        engine.upsert_assertion(Assertion("t", "user", "residence", "Boise", valid_from=then))
        engine.add_relation(Relation("t", "user", "lives_in", "Boise", valid_from=then))
        saved = engine.export_tenant("t")
        fact, = engine.assertions.values()
        edge, = engine.relations.values()
        move = Assertion("t", "user", "residence", "Portland", valid_from=now)
        with monkeypatch.context() as patch:
            fail_commit(patch, stage="replace")
            with pytest.raises(OSError, match="injected replace failure"):
                engine.upsert_assertion(move)
        assert fact.valid_to is edge.valid_to is None
        assert engine.export_tenant("t") == saved
        engine.upsert_assertion(move)
        assert fact.valid_to == edge.valid_to == now


@pytest.mark.parametrize("stage", ["fsync", "replace"])
@pytest.mark.parametrize("operation", ["new", "duplicate", "erased", "deferred"])
def test_failed_append_preserves_rows_audit_store_and_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, operation: str,
) -> None:
    path = tmp_path / "store.json"
    journal = tmp_path / "journal"
    policy = OperatingPolicy(self_generation_budget_max_events=1)
    with LocalMemoryEngine(path, policy=policy, journal_dir=journal) as engine:
        engine.append_evidence(evidence("An already committed source."))
        incoming = evidence("A source whose write will fail.")
        if operation in {"duplicate", "erased"}:
            cid = engine.append_evidence(incoming)
            if operation == "erased":
                engine.forget("tenant", cid)
        elif operation == "deferred":
            engine.append_evidence(evidence("Existing generated source.", actor="assistant"))
            incoming.actor = "assistant"
        cid = cid_for(incoming)
        before = engine.export_all()
        before_audit = copy.deepcopy(engine.audit_log)
        before_version = engine._store_version
        dates = engine._temporal_anchors_cache().copy(), engine._temporal_intervals_cache().copy()
        before_store = path.read_bytes()
        journal_path = journal / journal_filename("tenant")
        before_journal = journal_path.read_bytes()

        with monkeypatch.context() as failed:
            fail_commit(failed, stage=stage)
            with pytest.raises(OSError, match=f"injected {stage} failure"):
                engine.append_evidence(incoming)

        assert engine.export_all() == before
        assert engine.audit_log == before_audit
        assert engine._store_version == before_version
        assert (engine._temporal_anchors_cache(), engine._temporal_intervals_cache()) == dates
        assert path.read_bytes() == before_store
        assert journal_path.read_bytes() == before_journal
        if operation != "duplicate":
            assert engine.get_evidence("tenant", cid) is None

        # Retrying a failed write remains a real append, or its original safe
        # no-op; it must not mistake leaked memory for a committed duplicate.
        assert engine.append_evidence(incoming) == cid
        expected_op = {
            "new": "append_evidence",
            "duplicate": "append_evidence.noop_dedup",
            "erased": "append_evidence.blocked_erased_replay",
            "deferred": "append_evidence.self_generation_budget_deferred",
        }[operation]
        assert engine.audit_log[-1]["op"] == expected_op
        assert len(engine.audit_log) == len(before_audit) + 1
        assert (engine.get_evidence("tenant", cid) is not None) == (
            operation in {"new", "duplicate"}
        )
        assert sum(row["cid"] == cid for row in CIDJournal(journal_path).records()) == (
            0 if operation == "deferred" else 1
        )
        final = engine.export_all()
    with LocalMemoryEngine(path) as reopened:
        assert reopened.export_all() == final


@pytest.mark.parametrize("stage", ["fsync", "replace"])
def test_failed_metadata_write_restores_source_and_keeps_epoch_monotonic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    path = tmp_path / "store.json"
    with LocalMemoryEngine(path) as engine:
        cid = engine.append_evidence(evidence("The source remains at revision one."))
        before = engine.get_evidence("tenant", cid)
        before_export = engine.export_all()
        before_audit = copy.deepcopy(engine.audit_log)
        before_version = engine._store_version
        before_epoch = evidence_epoch()
        before_store = path.read_bytes()

        with monkeypatch.context() as failed:
            fail_commit(failed, stage=stage)
            with pytest.raises(OSError, match=f"injected {stage} failure"):
                engine.update_evidence_metadata(
                    "tenant", cid,
                    {"document": {"revision": 2}, "summary": {"status": "retired"}},
                )

        assert engine.get_evidence("tenant", cid) == before
        assert engine.export_all() == before_export
        assert engine.audit_log == before_audit
        assert engine._store_version == before_version
        assert evidence_epoch() > before_epoch
        assert path.read_bytes() == before_store
        assert engine.update_evidence_metadata("tenant", cid, {"document": {"revision": 2}})
        assert len(engine.audit_log) == len(before_audit) + 1
    with LocalMemoryEngine(path) as reopened:
        assert reopened.get_evidence("tenant", cid).metadata["document"] == {"revision": 2}


def test_metadata_patch_and_audit_do_not_share_mutable_input(tmp_path: Path) -> None:
    path = tmp_path / "store.json"
    with LocalMemoryEngine(path) as engine:
        cid = engine.append_evidence(evidence("A versioned source."))
        patch = {"document": {"revision": 2, "tags": ["published"]}}
        assert engine.update_evidence_metadata("tenant", cid, patch)
        committed = engine.get_evidence("tenant", cid)
        audit = copy.deepcopy(engine.audit_log)
        store = path.read_bytes()
        epoch = evidence_epoch()
        version = engine._store_version

        patch["document"]["revision"] = 999
        patch["document"]["tags"].append("caller mutation")
        assert engine.get_evidence("tenant", cid) == committed
        assert engine.audit_log == audit
        assert path.read_bytes() == store
        assert evidence_epoch() == epoch
        assert engine._store_version == version

        # An audit event is an independent historical snapshot, even if later
        # engine work changes a nested value on the current source row.
        stored = engine.evidence[engine._evidence_key("tenant", "main", cid)]
        stored.metadata["document"]["tags"].append("internal later change")
        assert engine.audit_log == audit


@pytest.mark.parametrize("operation", ["append", "metadata"])
def test_serialization_failure_does_not_publish_source_changes(
    tmp_path: Path, operation: str,
) -> None:
    path = tmp_path / "store.json"
    with LocalMemoryEngine(path) as engine:
        cid = engine.append_evidence(evidence("Existing serializable source."))
        before = engine.export_all()
        before_store = path.read_bytes()
        with pytest.raises(TypeError, match="not JSON serializable"):
            if operation == "append":
                incoming = evidence("A source with invalid metadata.")
                incoming.metadata["invalid"] = {object()}
                engine.append_evidence(incoming)
            else:
                engine.update_evidence_metadata("tenant", cid, {"invalid": {object()}})
        assert engine.export_all() == before
        assert path.read_bytes() == before_store


def test_post_commit_journal_error_does_not_undo_committed_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "store.json"
    incoming = evidence("The ledger commit precedes the journal append.")
    cid = cid_for(incoming)

    def fail(*_args, **_kwargs):
        raise OSError("injected journal failure")

    with LocalMemoryEngine(path, journal_dir=tmp_path / "journal") as engine:
        # The write primitive under both CIDJournal.append and owned_append.
        monkeypatch.setattr(CIDJournal, "_append_locked", fail)
        with pytest.raises(OSError, match="injected journal failure"):
            engine.append_evidence(incoming)
        assert engine.get_evidence("tenant", cid) is not None
        assert engine.audit_log[-1]["op"] == "append_evidence"
    with LocalMemoryEngine(path) as reopened:
        assert reopened.get_evidence("tenant", cid) is not None

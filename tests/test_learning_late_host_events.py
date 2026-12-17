"""Late host evidence amends derived outcomes through the existing native gates."""

import json
import random
from copy import deepcopy
from uuid import uuid4

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience.guards import LearningGuardError, validate
from mnemosyne.experience.runtime import LearningRuntime
from mnemosyne.experience.store import LearningStore, empty_state
from mnemosyne.hosts.codex import _tool_event


def fixture(outcome=True):
    runtime = LearningRuntime(LocalMemoryEngine())
    context = runtime.prepare_context("t", "u", "s", "Check fixture")
    events = [] if outcome is None else [_tool_event("checker", {"verdict": outcome}, tool_id="first")]
    result = runtime.observe_turn("t", "u", "s", "Check fixture", "Result",
                                  receipt_ids=[context["receipt_id"]], tool_events=events)
    runtime.resolve("t", result["episode_id"])
    return runtime, result["episode_id"]


@pytest.mark.parametrize("initial,late,expected", [(True, False, -1), (None, True, 1)])
def test_late_evidence_changes_only_derived_outcome_and_is_idempotent(initial, late, expected):
    runtime, identifier = fixture(initial)
    original = runtime.episode("t", identifier)
    event = _tool_event("checker", {"verdict": late}, tool_id="late")
    assert runtime.reconcile_host_tool_events("t", "u", "s", identifier, [event])["amended"] == 1
    repaired = runtime.episode("t", identifier)
    assert repaired["status"] == "resolved" and repaired["reward"] == expected
    assert repaired["tool_events"] == [*original["tool_events"], event]
    for field in ("id", "user_text", "assistant_text", "receipt_ids", "prediction", "used_skills", "used_lessons"):
        assert repaired.get(field) == original.get(field)
    assert len(repaired["late_event_source_cids"]) == 1
    source = runtime.engine.get_evidence("t", repaired["late_event_source_cids"][0])
    assert source.metadata["source_episode_id"] == identifier
    before = runtime.writer.read("t")
    assert runtime.reconcile_host_tool_events("t", "u", "s", identifier, [event])["amended"] == 0
    assert runtime.writer.read("t") == before


@pytest.mark.parametrize("mutation", ["owner", "session", "self_grade", "missing_id", "existing_call"])
def test_invalid_late_event_is_rejected_without_state_mutation(mutation):
    runtime, identifier = fixture()
    before = runtime.writer.read("t")
    event = _tool_event("checker", {"verdict": False}, tool_id="late")
    if mutation == "self_grade":
        event["source"] = "provider_self_grade"
    elif mutation == "missing_id":
        event.pop("call_id")
    elif mutation == "existing_call":
        event["call_id"] = event["tool_use_id"] = "first"
    with pytest.raises(ValueError):
        runtime.reconcile_host_tool_events("t", "other" if mutation == "owner" else "u",
            "other" if mutation == "session" else "s", identifier, [event])
    assert runtime.writer.read("t") == before


@pytest.mark.parametrize("mutation", ["reward_override", "replace_event", "wrong_episode", "wrong_owner", "missing_source"])
def test_x3_accepts_only_exact_source_bound_reprocessing(mutation):
    runtime, identifier = fixture()
    before = runtime.writer.read("t")
    runtime.reconcile_host_tool_events("t", "u", "s", identifier,
        [_tool_event("checker", {"verdict": False}, tool_id="late")])
    after = runtime.writer.read("t")
    source_id = after["episodes"][identifier]["late_event_source_cids"][0]
    source_override = None
    if mutation == "reward_override":
        after["episodes"][identifier].update(reward=1, rpe=1)
    elif mutation == "replace_event":
        after["episodes"][identifier]["tool_events"][0]["verdict"] = False
    else:
        source_override = deepcopy(runtime.engine.get_evidence("t", source_id))
        if mutation == "wrong_episode":
            source_override.metadata["source_episode_id"] = "another"
        elif mutation == "wrong_owner":
            source_override.user_id = "other"

    def lookup(cid):
        if mutation == "missing_source" and cid == source_id:
            return None
        if source_override is not None and cid == source_id:
            return source_override
        return runtime.engine.get_evidence("t", cid)

    with pytest.raises(LearningGuardError, match="X3"):
        validate(before, after, "outcome_reprocess", source_lookup=lookup)


def test_erased_episode_cannot_receive_late_evidence():
    runtime, identifier = fixture()
    source = runtime.episode("t", identifier)["source_cids"][0]
    runtime.engine.forget("t", source)
    with pytest.raises(ValueError, match="live owned"):
        runtime.reconcile_host_tool_events("t", "u", "s", identifier,
            [_tool_event("checker", {"verdict": True}, tool_id="late")])


@pytest.mark.parametrize("late", [False, True])
def test_tool_page_rolls_back_on_interruption_then_retries_once(engine, monkeypatch, late):
    tenant = f"tools-{uuid4()}"
    runtime = LearningRuntime(engine)
    events = [_tool_event("checker", {"output": f"proof {i}", "verdict": True}, tool_id=str(i))
              for i in range(3)]
    if late:
        key = runtime.observe_turn(tenant, "u", "s", "Check", "Started")["episode_id"]

    def capture():
        if late:
            runtime.reconcile_host_tool_events(tenant, "u", "s", key, events)
            return key
        return runtime.observe_turn(tenant, "u", "s", "Check", "Checked", tool_events=events,
                                    observation_id="codex:turn")["episode_id"]

    saved, append = [], engine.append_evidence

    def interrupted(source, *args, **kwargs):
        cid = append(source, *args, **kwargs)
        if source.actor == "tool":
            saved.append(cid)
            if len(saved) == 2:
                raise OSError("interrupted batch")
        return cid

    with monkeypatch.context() as patch:
        patch.setattr(engine, "append_evidence", interrupted)
        with pytest.raises(OSError, match="interrupted batch"):
            capture()
    assert len(saved) == 2
    assert all(engine.get_evidence(tenant, cid) is None for cid in saved)
    first = capture()
    assert capture() == first
    episode = runtime.episode(tenant, first)
    assert [e["call_id"] for e in episode["tool_events"]] == ["0", "1", "2"]
    assert set(saved) <= set(episode["source_cids"])


def test_late_audit_growth_replay_rollback_and_erasure(engine):
    """A one-call update must not seal the entire transcript twice."""
    tenant = f"late-{uuid4()}"
    runtime = LearningRuntime(engine)
    first = runtime.observe_turn(tenant, "u", "s", "Run checks", "Working")
    episode_id = first["episode_id"]
    runtime.resolve(tenant, episode_id)
    rng = random.Random(175)
    sentinel = "private-check-result"

    def amend(i):
        output = sentinel + " " + rng.randbytes(2048).hex()
        event = _tool_event("checker", {"verdict": True, "output": output}, tool_id=f"call-{i}")
        runtime.reconcile_host_tool_events(tenant, "u", "s", episode_id, [event])
        return runtime.episode(tenant, episode_id)

    versions = [runtime.episode(tenant, episode_id), *(amend(i) for i in range(8))]
    sealed = [json.dumps(row) for row in engine.export_tenant(tenant)["audit_log"]
              if row["op"] == "learning.outcome_reprocess"]
    assert len(sealed) == 8 and all(sentinel not in row for row in sealed)

    def repairs():
        return [row for row in LearningRuntime(engine).writer.store.history(tenant)
                if row["op"] == "learning.outcome_reprocess"]

    history = repairs()
    for event, old, new in zip(history, versions[:-1], versions[1:], strict=True):
        patch = next(change for change in event["changes"] if change["key"] == episode_id)
        for side, version in (("before", old), ("after", new)):
            assert patch[side] == {k: version[k] for k in patch["before"].keys() | patch["after"].keys()
                                   if k in version}
            assert patch[side]["tool_events"] == version["tool_events"]
    with pytest.raises(ValueError, match="conflicts"):
        runtime.rollback(tenant, history[1]["id"])
    runtime.rollback(tenant, history[-1]["id"])
    assert runtime.episode(tenant, episode_id) == versions[-2]
    amended = amend(9)
    patch = next(change for change in repairs()[-1]["changes"] if change["key"] == episode_id)
    assert patch["before"]["tool_events"] == versions[-2]["tool_events"]
    assert patch["after"]["tool_events"] == amended["tool_events"]
    assert runtime.explain(tenant, episode_id)["audit"] == [
        row for row in runtime.writer.store.history(tenant) if any(
            change["key"] == episode_id for change in row["changes"]
        )
    ]
    engine.forget(tenant, amended["late_event_source_cids"][0])
    assert sentinel not in str(repairs()) and all(row["erased"] for row in repairs())
    assert len(sealed[-1]) < 2 * len(sealed[0])


def test_late_history_keeps_independent_prefixes_and_rejects_broken_chains():
    runtime, first = fixture()
    second = runtime.observe_turn("t", "u", "s", "Other", "Working")["episode_id"]
    for index in range(3):
        for key in (first, second):
            event = _tool_event("checker", {"verdict": True}, tool_id=f"{key}-{index}")
            runtime.reconcile_host_tool_events("t", "u", "s", key, [event])
    store = runtime.writer.store
    records = [row for row in runtime.engine.audit_log if row["op"] == "learning.outcome_reprocess"]
    for key, row in zip((first, second), records[-2:], strict=True):
        (restored,) = store.history("t", audit_id=row["target_id"])
        patch = next(change for change in restored["changes"] if change["key"] == key)
        assert patch["after"]["tool_events"] == runtime.episode("t", key)["tool_events"]

    # Simulate a truncated backup. Replaying a prefix from the wrong revision
    # could silently restore an entirely different outcome.
    runtime.engine.audit_log.remove(records[2])
    before = runtime.episode("t", first)
    with pytest.raises(ValueError, match="audit prefix"):
        runtime.rollback("t", records[-2]["target_id"])
    assert runtime.episode("t", first) == before
    (other,) = store.history("t", audit_id=records[-1]["target_id"])
    assert other["id"] == records[-1]["target_id"]


def test_append_audit_preserves_types_and_every_erasure_reference():
    # Boolean, integer and float compare equal in Python but carry different
    # evidence in JSON. Only a byte-equivalent prefix may be elided.
    state = empty_state()
    old = {"tool_events": [{"value": True}], "source_cids": ["old"]}
    new = {"tool_events": [{"value": 1}, {"value": 1.0}], "source_cids": ["added", "old"]}
    event = {"op": "learning.outcome_reprocess", "changes": [
        {"partial": True, "key": "e", "collection": "episodes", "before": old, "after": new}
    ]}
    sealed = LearningStore._seal_event(state, event)
    opened = LearningStore._open_event(state, sealed)
    assert json.dumps(opened["changes"], sort_keys=True) == json.dumps(event["changes"], sort_keys=True)
    for cid in new["source_cids"]:
        revoked = deepcopy(state)
        LearningStore._revoke_audit_keys(revoked, [cid])
        hidden = LearningStore._open_event(revoked, sealed)
        assert hidden["erased"]
        assert hidden["changes"][0]["before"] is hidden["changes"][0]["after"] is None


def test_sqlite_late_repair_allows_a_concurrent_capture_and_preserves_both(tmp_path, monkeypatch):
    from mnemosyne.sqlite_engine import SqliteEngine

    first, second = (LearningRuntime(SqliteEngine(tmp_path)) for _ in range(2))
    episode = first.observe_turn("t", "u", "s", "Run tests", "Running")["episode_id"]
    second.engine._connect("t").execute("PRAGMA busy_timeout=0")
    concurrent = {}
    seal = LearningStore._seal_event

    def capture_during_repair(state, event):
        if event["op"] == "learning.outcome_reprocess" and not concurrent:
            concurrent.update(second.observe_turn("t", "u", "next", "Save my work", "Saved"))
        return seal(state, event)

    monkeypatch.setattr(LearningStore, "_seal_event", staticmethod(capture_during_repair))
    check = _tool_event("checker", {"verdict": True}, tool_id="late")
    first.reconcile_host_tool_events("t", "u", "s", episode, [check])
    assert first.episode("t", concurrent["episode_id"])["user_text"] == "Save my work"
    assert second.episode("t", episode)["tool_events"] == [check]
    events = second.writer.store.history("t")
    assert [row["op"] for row in events].count("learning.outcome_reprocess") == 1
    assert [row["revision"] for row in events] == list(range(1, len(events) + 1))


def test_audit_erasure_follows_nested_ids_without_treating_tool_names_as_ids():
    state = empty_state()
    linked = {
        "collection": "episodes", "key": "episode",
        "before": {"details": [{"source_cids": (["old"],)}]},
        "after": {"tool_events": [{"target_id": "new"}, {"target_id": "new"}]},
    }
    unrelated = {
        "collection": "receipts", "key": "receipt", "before": None,
        "after": {"available_tools": ["old", "new", "episode"]},
    }
    sealed = LearningStore._seal_event(state, {"op": "change", "changes": [linked, unrelated]})
    for term in ("old", "new", "episode"):
        revoked = deepcopy(state)
        LearningStore._revoke_audit_keys(revoked, [term])
        hidden, kept = LearningStore._open_event(revoked, sealed)["changes"]
        assert hidden["redacted"] and hidden["before"] is hidden["after"] is None
        assert kept == unrelated

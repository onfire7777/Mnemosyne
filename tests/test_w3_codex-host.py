import json
from datetime import UTC, datetime

import pytest

from tests.test_codex_lifecycle import LocalHost


def _steered_transcript(tmp_path, items, *, task_complete=False):
    """One Codex turn whose items are ("user"|"final", text) in order."""
    rows = [{"type": "session_meta", "payload": {"id": "session", "session_id": "session"}},
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn"}}]
    for index, (kind, text) in enumerate(items):
        item = ({"type": "UserMessage"} if kind == "user"
                else {"type": "AgentMessage", "phase": "final"})
        item.update(id=f"item-{index}", content=[{"type": "text", "text": text}])
        rows.append({"type": "event_msg", "payload": {
            "type": "item_completed", "thread_id": "session", "turn_id": "turn", "item": item}})
    if task_complete:
        rows.append({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn"}})
    for row in rows:
        row["timestamp"] = datetime.now(UTC).isoformat()
    path = tmp_path / "transcript.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    return path


def _user_texts(host):
    return sorted(row["user_text"] for row in host.episodes())


@pytest.mark.parametrize("prepared_for", ["Deploy to staging; our staging DB is on port 5433.", "also bump the version"])
def test_steering_messages_in_one_turn_are_each_captured(tmp_path, prepared_for):
    host = LocalHost(tmp_path)
    host.event("UserPromptSubmit", turn_id="turn", prompt=prepared_for)
    transcript = _steered_transcript(tmp_path, [
        ("user", "Deploy to staging; our staging DB is on port 5433."), ("final", "deployed"),
        ("user", "also bump the version"), ("final", "bumped"),
    ])
    host.event("Stop", transcript_path=str(transcript))
    episodes = host.episodes()
    assert len(episodes) == 2
    # The turn keeps its one receipt whichever of its messages memory was prepared for.
    assert sum(bool(row.get("receipt_ids")) for row in episodes) == 1
    assert any("5433" in text for text in _user_texts(host))
    host.event("Stop", transcript_path=str(transcript))
    assert len(host.episodes()) == 2


def test_stop_between_steering_messages_adds_only_the_new_exchange(tmp_path):
    host = LocalHost(tmp_path)
    first = [("user", "Deploy to staging; our staging DB is on port 5433."), ("final", "deployed")]
    host.event("Stop", transcript_path=str(_steered_transcript(tmp_path, first)))
    assert len(host.episodes()) == 1
    second = [*first, ("user", "also bump the version")]
    host.event("Stop", transcript_path=str(_steered_transcript(tmp_path, second)))
    assert len(host.episodes()) == 1  # its answer may still arrive
    host.event("Stop", transcript_path=str(_steered_transcript(tmp_path, [*second, ("final", "bumped")])))
    host.event("Stop", transcript_path=str(_steered_transcript(tmp_path, [*second, ("final", "bumped")])))
    assert len(host.episodes()) == 2
    assert any("bump the version" in text for text in _user_texts(host))


@pytest.mark.parametrize("first_captured", [False, True])
def test_recovery_waits_for_the_answer_belonging_to_a_followup(tmp_path, first_captured):
    host = LocalHost(tmp_path)
    first = [("user", "Ship it"), ("final", "Shipped")]
    path = _steered_transcript(tmp_path, first)
    host.event("UserPromptSubmit", turn_id="turn", prompt="Ship it", transcript_path=str(path))
    if first_captured:
        host.event("Stop", turn_id="turn")
    second = [*first, ("user", "Check the version too")]
    _steered_transcript(tmp_path, second)
    assert host.adapter.recover_completed()["captured_turns"] == 0
    assert len(host.episodes()) == int(first_captured)
    _steered_transcript(tmp_path, [*second, ("final", "Version confirmed")])
    assert not host.adapter.recover_completed()["errors"]
    assert host.adapter.recover_completed()["checked_sessions"] == 0
    assert len(host.episodes()) == 2
    assert sum(len(e["receipt_ids"]) for e in host.episodes()) == 1
    assert {e["user_text"]: [r.content for cid in e["source_cids"]
            if (r := host.engine.get_evidence("t", cid)).actor == "assistant"] for e in host.episodes()} == {
        "Ship it": ["Shipped"], "Check the version too": ["Version confirmed"],
    }


def test_worker_finishes_a_session_end_that_the_hook_could_not(tmp_path):
    import os

    host = LocalHost(tmp_path)
    transcript = _steered_transcript(tmp_path, [("user", "ship it"), ("final", "shipped")])
    host.event("Stop", transcript_path=str(transcript))
    path = next((tmp_path / "state").glob("session-*.json"))
    state = json.loads(path.read_text())
    path.write_text(json.dumps({**state, "end_requested": True}))  # the killed SessionEnd hook
    host.adapter.recover_completed()
    assert json.loads(path.read_text()).get("ended_at")
    os.utime(path, (0, 0))
    assert host.adapter.recover_completed()["gc_sessions"] == 1


def test_session_end_hook_detaches_its_child(tmp_path, monkeypatch):
    import importlib.util
    import subprocess
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    monkeypatch.setitem(sys.modules, "runtime", SimpleNamespace(
        STATE=tmp_path, TENANT="t", USER="u", invoke=None, locked=None, open_facade=None))
    source = Path(__file__).resolve().parents[1] / "integrations/codex/hook.py"
    spec = importlib.util.spec_from_file_location("isolated_codex_hook_w3", source)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    started = []

    class Child:
        def __init__(self, command, **kwargs):
            self.stdin = SimpleNamespace(write=lambda data: started.append((kwargs, json.loads(data))),
                                         close=lambda: None)

    monkeypatch.setattr(subprocess, "Popen", Child)
    assert hook.supervise({"hook_event_name": "SessionEnd", "session_id": "session"}) == {}
    kwargs, payload = started[0]
    assert kwargs["start_new_session"] and payload == {"hook_event_name": "SessionEnd", "session_id": "session"}
    assert not (tmp_path / "host-attempts.jsonl").exists()


def _session_state(tmp_path):
    path = next((tmp_path / "state").glob("session-*.json"))
    return path, json.loads(path.read_text())


def test_orphaned_tool_events_are_retired_with_counts_only(tmp_path):
    host = LocalHost(tmp_path)
    transcript = _steered_transcript(tmp_path, [("user", "ship it"), ("final", "shipped")])
    host.event("Stop", transcript_path=str(transcript))
    path, state = _session_state(tmp_path)
    events = [{"source": "tool", "tool_use_id": f"call-{n}", "output": "SECRET OUTPUT"} for n in range(2)]
    state.update(turn_id="current", pending_tool_events={"gone": events, "fresh": events, "current": events},
                 pending_tool_events_at={"gone": "2020-01-01T00:00:00+00:00",
                                         "fresh": datetime.now(UTC).isoformat()})
    path.write_text(json.dumps(state))
    host.adapter.recover_completed()
    path, state = _session_state(tmp_path)
    assert set(state["pending_tool_events"]) == {"fresh", "current"}
    assert state["retired_tool_events"]["count"] == 2 and state["retired_tool_events"]["turns"] == 1
    assert "SECRET" not in json.dumps(state["retired_tool_events"])


def test_parked_tool_events_are_bounded_per_turn():
    from mnemosyne.hosts.codex import _PENDING_EVENTS_CAP, CodexAdapter

    state = {"turn_id": "current", "prompt": "p"}
    for n in range(_PENDING_EVENTS_CAP + 10):
        CodexAdapter._queue_tool_event(state, {"turn_id": "older", "tool_event": {"tool_use_id": f"call-{n}"}})
    assert len(state["pending_tool_events"]["older"]) == _PENDING_EVENTS_CAP
    assert state["pending_tool_events"]["older"][-1]["tool_use_id"] == f"call-{_PENDING_EVENTS_CAP + 9}"
    assert state["retired_tool_events"]["count"] == 10


def test_late_events_with_a_custody_failure_are_retired_after_three_tries(tmp_path):
    host = LocalHost(tmp_path)
    transcript = _steered_transcript(tmp_path, [("user", "ship it"), ("final", "shipped")])
    host.event("Stop", transcript_path=str(transcript))
    foreign = host.runtime.observe_turn("t", "u", "another-session", "request", "answer")
    path, state = _session_state(tmp_path)
    state["late_tool_events"] = {"late": {"episode_id": foreign.get("episode_id", foreign.get("id")),
                                          "status": "pending_native_reconciliation",
                                          "tool_events": [{"source": "tool", "tool_use_id": "call"}]}}
    path.write_text(json.dumps(state))
    for _ in range(2):
        host.adapter.recover_completed()
    assert "late" in _session_state(tmp_path)[1]["late_tool_events"]
    host.adapter.recover_completed()
    path, state = _session_state(tmp_path)
    assert not state["late_tool_events"]
    assert state["retired_late_events"]["by_error"] == {"ValueError": 1}


def test_recall_server_spends_only_the_clients_remaining_budget(monkeypatch):
    import threading
    import time
    import types

    import pytest
    from tests.recall_host import load_recall_server

    server = load_recall_server()
    calls = []
    monkeypatch.setattr(server, "recall", lambda *args: (calls.append("provider"), "provider"))
    monkeypatch.setattr(server, "local_invoke", lambda *args: calls.append("local"))
    warm = types.SimpleNamespace(facade=None, lock=threading.Lock(), scoped_embedder=None)
    # An older client sends no budget: retrieval runs as before.
    assert server._execute_recall(warm, "search", {}, "s", "codex", 1.0)[1] == "provider"
    # Too little budget left for provider retrieval: answer by local recall.
    warm.scoped_embedder = types.SimpleNamespace(embed_query=lambda _: calls.append("embedding"))
    query = {"query": "last project"}
    expires_at = time.monotonic() + 1.0
    assert server._execute_recall(warm, "search", query, "s", "codex", 1.0, expires_at=expires_at)[1] == "local"
    # The client already gave up: no retrieval at all.
    with pytest.raises(server._ClientAbandoned):
        server._execute_recall(warm, "search", query, "s", "codex", 1.0, expires_at=time.monotonic() - 0.1)
    assert calls == ["provider", "local"]


def test_prompt_time_reads_only_the_transcript_header(tmp_path, monkeypatch):
    import pytest

    import mnemosyne.hosts.codex as codex

    def full_parse(*args):
        raise AssertionError("UserPromptSubmit must not parse every transcript turn")

    monkeypatch.setattr(codex, "_read_transcript", full_parse)
    host = LocalHost(tmp_path)
    transcript = _steered_transcript(tmp_path, [("user", "ship it"), ("final", "shipped")])
    host.event("UserPromptSubmit", turn_id="next", prompt="next request", transcript_path=str(transcript))
    path, state = _session_state(tmp_path)
    assert state["transcript_path"] == str(transcript.resolve()) and "unsupported_origin" not in state
    rows = transcript.read_text().splitlines()
    rows[0] = json.dumps({"type": "session_meta", "payload": {"id": "session", "session_id": "session",
                                                             "source": "subagent"}})
    transcript.write_text("\n".join(rows) + "\n")
    assert host.event("UserPromptSubmit", turn_id="sub", prompt="x", transcript_path=str(transcript)) == {}
    assert _session_state(tmp_path)[1]["unsupported_origin"] == "subagent"
    rows[0] = json.dumps({"type": "session_meta", "payload": {"id": "other", "session_id": "other"}})
    transcript.write_text("\n".join(rows) + "\n")
    with pytest.raises(ValueError):
        host.event("UserPromptSubmit", turn_id="bad", prompt="x", transcript_path=str(transcript))


def test_unclaimed_tool_event_buckets_are_bounded_and_cleared_at_session_end(tmp_path):
    from mnemosyne.hosts.codex import _UNCLAIMED_BUCKETS_CAP

    host = LocalHost(tmp_path)
    transcript = _steered_transcript(tmp_path, [("user", "ship it"), ("final", "shipped")])
    host.event("Stop", transcript_path=str(transcript))
    path, state = _session_state(tmp_path)
    fresh = datetime.now(UTC).isoformat()
    state["pending_tool_events"] = {f"lost-{n}": [{"tool_use_id": f"call-{n}"}] for n in range(20)}
    state["pending_tool_events_at"] = dict.fromkeys(state["pending_tool_events"], fresh)
    path.write_text(json.dumps(state))
    host.event("Stop", transcript_path=str(transcript))
    kept = _session_state(tmp_path)[1]["pending_tool_events"]
    assert list(kept) == [f"lost-{n}" for n in range(20 - _UNCLAIMED_BUCKETS_CAP, 20)]
    host.event("SessionEnd", transcript_path=str(transcript))
    state = _session_state(tmp_path)[1]
    assert not state["pending_tool_events"] and state["ended_at"]
    assert state["retired_tool_events"]["turns"] == 20


def test_unchanged_queue_save_does_not_rewrite_runtime_state(tmp_path):
    from mnemosyne.runtime_state import RuntimeState

    state = RuntimeState(tmp_path / "store.runtime.json")
    queue = state.load_queue()
    state.save_queue(queue)
    assert not state.path.exists()  # nothing changed, nothing written
    state.save()
    before = state.path.stat().st_mtime_ns
    state.save_queue(queue)
    assert state.path.stat().st_mtime_ns == before
    other = RuntimeState(state.path)
    other.data["metrics"]["counters"]["seen"] = 1
    state.data["metrics"]["counters"]["mine"] = 1  # a dirty section is still written
    state.save_queue(queue)
    assert json.loads(state.path.read_text())["metrics"]["counters"]["mine"] == 1


def test_drift_history_is_bounded_and_stays_idempotent():
    from mnemosyne.user_model import UserModel, UserModelEntry

    model = UserModel()
    model.add_entry(UserModelEntry(id="old", tenant_id="t", user_id="u", kind="explicit_preference",
                                   statement="prefers vim for editing", source_evidence_cids=["c0"]))
    long = "I switched to neovim for editing. " + "Details follow. " * 300
    for n in range(12):
        model.add_entry(UserModelEntry(id=f"new-{n}", tenant_id="t", user_id="u", kind="explicit_preference",
                                       statement=f"Note {n}: {long}", source_evidence_cids=[f"c{n}"]))
    history = model.entries["old"].scope["drift_history"]
    assert len(history) == 8
    assert all(len(row["new_statement"]) <= 512 and len(row["old_statement"]) <= 512 for row in history)
    # Re-adding a statement already recorded with that evidence does not decay it again.
    model = UserModel()
    model.add_entry(UserModelEntry(id="old", tenant_id="t", user_id="u", kind="explicit_preference",
                                   statement="prefers vim for editing", source_evidence_cids=["c0"]))
    model.add_entry(UserModelEntry(id="new", tenant_id="t", user_id="u", kind="explicit_preference",
                                   statement=long, source_evidence_cids=["c1"]))
    confidence = model.entries["old"].confidence
    model.entries["new"].status = "superseded"  # so only the drift record can stop a second decay
    model.add_entry(UserModelEntry(id="again", tenant_id="t", user_id="u", kind="explicit_preference",
                                   statement=long, source_evidence_cids=["c1"]))
    assert model.entries["old"].confidence == confidence


def test_stop_naming_one_turn_keeps_events_of_other_completed_turns(tmp_path):
    host = LocalHost(tmp_path)
    rows = [{"type": "session_meta", "payload": {"id": "session", "session_id": "session"}}]
    for turn in ("earlier", "turn"):
        rows.append({"type": "event_msg", "payload": {"type": "task_started", "turn_id": turn}})
        for kind in ("UserMessage", "AgentMessage"):
            rows.append({"type": "event_msg", "payload": {
                "type": "item_completed", "thread_id": "session", "turn_id": turn,
                "item": {"type": kind, "phase": "final", "content": [{"type": "text", "text": turn}]}}})
    transcript = tmp_path / "two-turns.jsonl"
    transcript.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    host.event("UserPromptSubmit", turn_id="turn", prompt="turn")
    path, state = _session_state(tmp_path)
    state.update(end_requested=True, pending_tool_events={"earlier": [{"source": "tool", "tool_use_id": "call"}]},
                 pending_tool_events_at={"earlier": "2020-01-01T00:00:00+00:00"})
    path.write_text(json.dumps(state))
    host.event("Stop", turn_id="turn", transcript_path=str(transcript))
    # "earlier" completed but is not observed yet; recovery still needs its parked events.
    assert "earlier" in _session_state(tmp_path)[1]["pending_tool_events"]

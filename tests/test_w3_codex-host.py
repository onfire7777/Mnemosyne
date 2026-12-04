import json
from datetime import UTC, datetime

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


def test_steering_messages_in_one_turn_are_each_captured(tmp_path):
    host = LocalHost(tmp_path)
    host.event("UserPromptSubmit", turn_id="turn", prompt="also bump the version")
    transcript = _steered_transcript(tmp_path, [
        ("user", "Deploy to staging; our staging DB is on port 5433."), ("final", "deployed"),
        ("user", "also bump the version"), ("final", "bumped"),
    ])
    host.event("Stop", transcript_path=str(transcript))
    episodes = host.episodes()
    assert len(episodes) == 2
    # The receipt stays bound to the exchange whose prompt prepared it.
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

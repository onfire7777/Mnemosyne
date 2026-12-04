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

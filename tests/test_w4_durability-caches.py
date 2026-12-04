"""Wave-4 durability and cache regressions."""

import sqlite3

from mnemosyne.sqlite_engine import SqliteEngine
from mnemosyne.sqlite_schema import configure_connection


def test_sqlite_engine_connection_truncates_wal_on_reset(tmp_path):
    engine = SqliteEngine(tmp_path / "store")
    try:
        assert engine._connect("t").execute("PRAGMA journal_size_limit").fetchone()[0] == 0
    finally:
        engine.close()


def test_forgotten_bytes_do_not_survive_in_the_wal_tail_after_a_held_snapshot(tmp_path):
    path = tmp_path / "t.db"
    writer = sqlite3.connect(path, isolation_level=None)
    configure_connection(writer)
    writer.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM t").fetchone()  # pins a snapshot, so the WAL grows past it
    for i in range(1500):
        writer.execute("INSERT INTO t (body) VALUES (?)", ("x" * 3000 + str(i),))
    writer.execute("INSERT INTO t (body) VALUES ('ZEBRA-SECRET-MARKER')")
    writer.execute("DELETE FROM t WHERE body = 'ZEBRA-SECRET-MARKER'")
    reader.execute("COMMIT")
    reader.close()
    for i in range(1200):  # cycle the WAL: autocheckpoint resets it and the limit truncates the stale tail
        writer.execute("INSERT INTO t (body) VALUES (?)", ("y" * 3000 + str(i),))
    wal = (tmp_path / "t.db-wal").read_bytes()
    writer.close()
    assert b"ZEBRA-SECRET-MARKER" not in wal


def _claude_hook(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "claude_hook_w4", Path(__file__).resolve().parents[1] / "integrations/claude_code/hook.py")
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.setattr(hook, "STATE", tmp_path / "claude")
    monkeypatch.setattr(hook, "warm_read", lambda tool, arguments, timeout: {"_context_text": "x"})
    return hook


def _age(path, seconds):
    import os
    import time

    os.utime(path, (time.time() - seconds, time.time() - seconds))


def test_claude_recover_replays_failed_turns_once_and_collects_finished_queues(tmp_path, monkeypatch):
    import json

    hook = _claude_hook(tmp_path, monkeypatch)
    observed, fail = [], {"first"}

    def runtime(tool, arguments, timeout):
        if arguments["user_text"] in fail:
            raise RuntimeError("observe_turn failed (exit 1)")
        observed.append((arguments["session_id"], arguments["user_text"], arguments["assistant_text"]))
        return {}

    monkeypatch.setattr(hook, "runtime", runtime)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("")
    hook.on_prompt({"prompt": "first", "transcript_path": str(transcript)}, "claude-s")
    hook.on_prompt({"prompt": "second", "transcript_path": str(transcript)}, "claude-s")
    first = json.loads(hook.state_path("claude-s").read_text())[0]
    transcript.write_text(json.dumps({"type": "assistant", "timestamp": first["submitted_at"],
                                      "message": {"content": [{"type": "text", "text": "reply one"}]}}) + "\n")
    try:
        hook.on_stop({"transcript_path": str(transcript), "last_assistant_message": "reply two"}, "claude-s")
    except RuntimeError:
        pass
    assert observed == [("claude-s", "second", "reply two")]
    path = hook.state_path("claude-s")
    hook.recover()  # a fresh queue file may belong to an active session
    assert len(observed) == 1
    fail.clear()
    _age(path, 700)
    hook.recover()
    hook.recover()
    assert observed[1:] == [("claude-s", "first", "reply one")]
    assert json.loads(path.read_text()) == []
    _age(path, 90000)
    hook.recover()
    assert not path.exists() and not path.with_suffix(".lock").exists()


def test_claude_recover_waits_for_an_idle_transcript_before_replaying_the_last_turn(tmp_path, monkeypatch):
    import json

    hook = _claude_hook(tmp_path, monkeypatch)
    observed = []
    monkeypatch.setattr(hook, "runtime", lambda tool, arguments, timeout: observed.append(arguments) or {})
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("")
    hook.on_prompt({"prompt": "question", "transcript_path": str(transcript)}, "claude-s")
    turn = json.loads(hook.state_path("claude-s").read_text())[0]
    transcript.write_text(json.dumps({"type": "assistant", "timestamp": turn["submitted_at"],
                                      "message": {"content": [{"type": "text", "text": "partial"}]}}) + "\n")
    _age(hook.state_path("claude-s"), 700)  # Stop never came
    hook.recover()
    assert observed == []  # the transcript is still being written
    _age(transcript, 2000)
    hook.recover()
    assert [row["observation_id"] for row in observed] == ["claude:" + turn["turn"]]

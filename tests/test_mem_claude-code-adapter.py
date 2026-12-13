"""Shipped Claude Code memory hook and its opt-in settings installer."""
import importlib.util
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.hosts.codex import CodexAdapter
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Evidence
from mnemosyne.security import SessionIdentity

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "integrations/claude_code/hook.py"
SECRET = "sk-" + "a1b2c3d4e5f6g7h8i9j0"


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _hook(tmp_path, monkeypatch, results=()):
    hook = _load(HOOK, "claude_code_hook_under_test")
    monkeypatch.setattr(hook, "STATE", tmp_path / "claude")
    calls, results = [], list(results)
    monkeypatch.setattr(hook, "warm_read", lambda tool, arguments, timeout: results.pop(0))
    monkeypatch.setattr(hook, "runtime", lambda tool, arguments, timeout: calls.append((tool, arguments)) or {})
    return hook, calls


def _context(query, **arguments):
    engine = LocalMemoryEngine()
    tools = MemoryTools(engine)
    identity = SessionIdentity("t", "u", "agent", 1, agent_id="claude", session_id="claude-s")
    for text in ("I moved to Lisbon in March.", "My dog is called Pixel.", "I prefer tea over coffee."):
        engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat", content=text,
            session_id="claude-s", trust_tier=0, access_policy={"tenant": "t", "allow_principals": ["u"]}))
    return tools.prepare_context("t", "u", "claude-s", query, session_identity=identity, **arguments)


def _row(kind, at, content, **extra):
    return json.dumps({"type": kind, "timestamp": at, "message": {"content": content}, **extra})


def test_prompt_injects_headed_compiled_digest_without_ids(tmp_path, monkeypatch):
    smaller = []
    for query in ("what is my dog called", "where do I live", "tea or coffee"):
        result = _context(query)
        hook, _ = _hook(tmp_path, monkeypatch, [result])
        output = hook.on_prompt({"prompt": query}, "claude-s")
        if output is None:  # nothing admitted for this prompt: the hook injects nothing
            assert not CodexAdapter._context_text(result)
            continue
        text = output["hookSpecificOutput"]["additionalContext"]
        assert text.startswith(hook.HEADER)
        assert not re.search(r"\b[0-9a-f]{64}\b", text)
        assert len(text.encode()) <= len(CodexAdapter._context_text(result).encode()) + len(hook.HEADER) + 1
        smaller.append(len(text) < len(result["_context_text"]))
    assert any(smaller)  # a query with no compiled memory keeps the legacy packet


def test_prompt_block_carries_the_receipt_and_ids_report_use_needs(tmp_path, monkeypatch):
    hook, _ = _hook(tmp_path, monkeypatch)
    monkeypatch.setattr(hook, "warm_read", lambda tool, arguments, timeout: _context(
        arguments["query"], delivery_envelope=arguments["delivery_envelope"]))
    text = hook.on_prompt({"prompt": "what is my dog called"}, "claude-s")["hookSpecificOutput"]["additionalContext"]
    [turn] = json.loads(hook.state_path("claude-s").read_text())
    assert turn["receipt_id"] in text and "report_use" in text and "(used_items: [M1])" in text


def test_queued_turns_observe_once_with_receipts_tools_and_redaction(tmp_path, monkeypatch):
    hook, calls = _hook(tmp_path, monkeypatch, [{"receipt_id": "r1", "_context_text": "x"},
                                                {"receipt_id": "r2", "_context_text": "y"}])
    hook.on_prompt({"prompt": "first " + SECRET}, "claude-s")
    hook.on_prompt({"prompt": "second"}, "claude-s")
    first, second = json.loads(hook.state_path("claude-s").read_text())
    transcript = tmp_path / "t.jsonl"
    # Rows inside the first turn's window: reply, tool call, its result, and a sidechain row.
    start = first["submitted_at"]
    rows = [
        _row("assistant", start, [{"type": "text", "text": "reply one " + SECRET},
                                  {"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "ls"}}]),
        _row("user", start, [{"type": "tool_result", "tool_use_id": "tu1", "is_error": True}],
             toolUseResult={"stdout": "out " + SECRET, "stderr": "err"}),
        _row("assistant", start, [{"type": "tool_use", "id": "tu2", "name": "Read", "input": {}}], isSidechain=True),
        _row("user", start, [{"type": "tool_result", "tool_use_id": "tu2", "content": "side"}], isSidechain=True),
    ]
    transcript.write_text("\n".join(rows) + "\n")
    payload = {"transcript_path": str(transcript), "last_assistant_message": "reply two"}
    hook.on_stop(payload, "claude-s")
    assert [call[0] for call in calls] == ["observe_turn", "observe_turn"]
    one, two = (call[1] for call in calls)
    assert one["observation_id"] == "claude:" + first["turn"] and two["observation_id"] == "claude:" + second["turn"]
    assert one["receipt_ids"] == ["r1"] and two["receipt_ids"] == ["r2"]
    assert one["assistant_text"].startswith("reply one") and two["assistant_text"] == "reply two"
    assert [event["tool_use_id"] for event in one["tool_events"]] == ["tu1"]
    assert one["tool_events"][0]["status"] == "failed" and two["tool_events"] == []
    assert SECRET not in json.dumps([one, two])
    hook.on_stop(payload, "claude-s")
    assert len(calls) == 2


def test_bash_test_runs_are_graded_from_the_transcript(tmp_path, monkeypatch):
    hook, _ = _hook(tmp_path, monkeypatch)
    at, bash = "2026-01-05T10:00:00Z", {"type": "tool_use", "name": "Bash", "input": {"command": "python -m pytest -q"}}
    done = {"stdout": "3 passed in 0.10s", "stderr": "", "interrupted": False}
    rows = [json.loads(row) for row in (
        _row("assistant", at, [{**bash, "id": "ok"}, {**bash, "id": "bad"}, {**bash, "id": "cut"}, {**bash, "id": "bg"}]),
        _row("user", at, [{"type": "tool_result", "tool_use_id": "ok"}], toolUseResult=done, cwd="/work/alpha"),
        _row("user", at, [{"type": "tool_result", "tool_use_id": "bad", "is_error": True,
                           "content": "Exit code 1\n1 failed, 2 passed in 0.10s"}],
             toolUseResult="Error: Exit code 1\n1 failed, 2 passed in 0.10s", cwd="/work/alpha"),
        _row("user", at, [{"type": "tool_result", "tool_use_id": "cut"}], toolUseResult={**done, "interrupted": True}),
        _row("user", at, [{"type": "tool_result", "tool_use_id": "bg"}], toolUseResult={**done, "backgroundTaskId": "b1"}),
    )]
    ok, bad, cut, background = hook.tool_events([(None, row) for row in rows])
    assert (ok["passed"], ok["failed"], ok["exit_code"], ok["cwd"]) == (3, 0, 0, "/work/alpha")
    assert (bad["passed"], bad["failed"], bad["exit_code"]) == (2, 1, 1)
    assert "passed" not in cut and "passed" not in background  # no exit code is known for these


def test_malformed_transcript_and_skipped_inputs(tmp_path, monkeypatch):
    hook, calls = _hook(tmp_path, monkeypatch, [{"_context_text": "x"}])
    assert hook.on_prompt({"prompt": "/clear"}, "claude-s") is None
    hook.on_prompt({"prompt": "question"}, "claude-s")
    (tmp_path / "bad.jsonl").write_text('{"type": "assistant", "timestamp"')
    hook.on_stop({"transcript_path": str(tmp_path / "bad.jsonl")}, "claude-s")
    assert calls == []  # empty reply: nothing recorded, the turn stays queued
    hook.on_stop({"transcript_path": str(tmp_path / "bad.jsonl"), "last_assistant_message": "done"}, "claude-s")
    assert calls[0][1]["tool_events"] == [] and calls[0][1]["assistant_text"] == "done"


def test_warm_request_identity_and_fail_open(tmp_path, monkeypatch):
    hook = _load(HOOK, "claude_code_hook_socket")
    with tempfile.TemporaryDirectory(dir="/tmp") as short:
        path = Path(short) / "recall.sock"
        seen = []
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            listener.listen(1)

            def serve():
                connection, _ = listener.accept()
                with connection:
                    seen.append(json.loads(connection.makefile("rb").readline()))
                    connection.sendall(b'{"result": {"ok": true}}\n')

            thread = threading.Thread(target=serve)
            thread.start()
            monkeypatch.setattr(hook, "SOCKET", path)
            assert hook.warm_read("prepare_context", {"session_id": "claude-s", "query": "q"}, 5) == {"ok": True}
            thread.join()
    assert seen[0]["agent_id"] == "claude" and seen[0]["session_id"] == "claude-s"
    environment = {**os.environ, "MNEMOSYNE_HOST_STATE": str(tmp_path), "MNEMOSYNE_HOST_ROOT": str(tmp_path)}
    payload = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "hello"})
    failed = subprocess.run([sys.executable, str(HOOK)], input=payload, text=True, capture_output=True, env=environment)
    assert failed.returncode == 0 and failed.stdout == ""
    assert len((tmp_path / "claude/claude-hook-errors.log").read_text().splitlines()) == 1
    internal = subprocess.run([sys.executable, str(HOOK)], input=payload, text=True, capture_output=True,
                              env={**environment, "MNEMOSYNE_INTERNAL": "1"})
    assert internal.returncode == 0 and internal.stdout == ""
    assert len((tmp_path / "claude/claude-hook-errors.log").read_text().splitlines()) == 1


def test_claude_hooks_merge_keeps_existing_and_is_idempotent(tmp_path):
    installer = _load(REPO / "integrations/codex/install.py", "install_claude_hooks_under_test")
    settings = tmp_path / "settings.json"
    existing = {"type": "command", "command": "other-hook"}
    settings.write_text(json.dumps({"model": "x", "hooks": {"Stop": [{"hooks": [existing]}]}}))
    hook = tmp_path / "claude/hook.py"
    assert installer.update_claude_hooks(settings, hook, tmp_path / "backup") is not None
    assert json.loads((tmp_path / "backup/claude_settings.json").read_text())["hooks"]["Stop"] == [{"hooks": [existing]}]
    data = json.loads(settings.read_text())
    assert data["model"] == "x" and data["hooks"]["Stop"][0] == {"hooks": [existing]}
    assert [len(data["hooks"][event]) for event in ("UserPromptSubmit", "Stop")] == [1, 2]
    assert str(hook) in data["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    assert installer.update_claude_hooks(settings, hook, tmp_path / "backup") is None
    assert json.loads(settings.read_text()) == data


def test_failed_turn_does_not_block_later_turns_and_bad_lines_are_skipped(tmp_path, monkeypatch):
    hook, calls = _hook(tmp_path, monkeypatch, [{"_context_text": "x"}, {"_context_text": "y"}])
    attempts = []

    def runtime(tool, arguments, timeout):
        attempts.append(arguments["observation_id"])
        if arguments["user_text"] == "poison":
            raise RuntimeError("observe_turn failed (exit 1)")
        calls.append((tool, arguments))
        return {}

    monkeypatch.setattr(hook, "runtime", runtime)
    hook.on_prompt({"prompt": "poison"}, "claude-s")
    transcript = tmp_path / "t.jsonl"
    payload = {"transcript_path": str(transcript), "last_assistant_message": "r"}
    try:  # a failed last turn stays queued for one more try
        hook.on_stop(payload, "claude-s")
    except RuntimeError:
        pass
    hook.on_prompt({"prompt": "fine"}, "claude-s")
    poison = json.loads(hook.state_path("claude-s").read_text())[0]
    transcript.write_text(_row("assistant", poison["submitted_at"], [{"type": "text", "text": "reply"}]) + "\n")
    try:  # failing again as an earlier turn, it stays queued and does not block the later turn
        hook.on_stop(payload, "claude-s")
    except RuntimeError:
        pass
    assert len(attempts) == 3 and [call[1]["user_text"] for call in calls] == ["fine"]
    [queued] = json.loads(hook.state_path("claude-s").read_text())
    assert queued["turn"] == poison["turn"] and queued["attempts"] == 2
    try:  # the third failure drops it
        hook.on_stop(payload, "claude-s")
    except RuntimeError:
        pass
    assert len(attempts) == 4 and json.loads(hook.state_path("claude-s").read_text()) == []
    transcript = tmp_path / "partial.jsonl"
    transcript.write_text(_row("assistant", "2026-01-01T00:00:00Z", [{"type": "text", "text": "kept"}]) + '\n{"type"')
    assert [row["message"]["content"][0]["text"] for _, row in hook.transcript_rows(transcript)] == ["kept"]


def test_turns_queued_by_the_smaller_hook_are_recorded(tmp_path, monkeypatch):
    hook, calls = _hook(tmp_path, monkeypatch)
    hook.save(hook.state_path("claude-s"), {"turns": [
        {"prompt": "where is the kettle", "turn": "a1", "submitted_at": hook.datetime.now(hook.UTC).isoformat()}]})
    hook.on_stop({"last_assistant_message": "On the shelf."}, "claude-s")
    hook.recover()  # the worker's pass reads the same file
    assert [(call[1]["user_text"], call[1]["assistant_text"]) for call in calls] == [("where is the kettle", "On the shelf.")]
    assert json.loads(hook.state_path("claude-s").read_text()) == []

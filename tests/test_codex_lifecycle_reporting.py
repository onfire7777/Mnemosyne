"""Explicit use and durable host evidence, without crediting retrieval alone."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mnemosyne.hosts.codex import _read_transcript, _tool_event, reparse_retained_events
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.models import Evidence
from mnemosyne.skills import SkillStore
from tests.test_codex_lifecycle import LocalHost, command, write_transcript


def test_recovery_only_parses_results_for_the_turn_being_captured(tmp_path, monkeypatch):
    from mnemosyne.hosts import codex

    host = LocalHost(tmp_path)
    path = write_transcript(tmp_path, [
        (key, f"Check {key}", [command("1 passed", identifier=key)], "ok") for key in ("a", "b")
    ])
    reads = []

    def read(*args, **kw):
        reads.append(kw["tool_id"])
        return _tool_event(*args, **kw)

    monkeypatch.setattr(codex, "_tool_event", read)
    host.event("SessionStart", transcript_path=str(path))
    assert not reads
    host.event("Stop", turn_id="b", transcript_path=str(path))
    assert reads == ["b"]
    assert host.adapter.recover_completed()["captured_turns"] == 1
    assert host.adapter.recover_completed()["captured_turns"] == 0
    assert reads == ["b", "a"]
    assert sorted(e["tool_use_id"] for ep in host.episodes() for e in ep["tool_events"]) == ["a", "b"]


def test_replay_merges_each_identified_execution_in_linear_work():
    from mnemosyne.hosts.codex import _merge_events

    reads = 0

    class Event(dict):
        def get(self, key, *default):
            nonlocal reads
            reads += key == "tool_use_id"
            return super().get(key, *default)

    live = [Event(tool_use_id=str(i), command="pytest", exit_code=0, cwd="/workspace") for i in range(200)]
    replay = [dict(tool_use_id=str(i), command="pytest", exit_code=0, output="1 passed") for i in reversed(range(250))]
    merged = _merge_events(live, replay)
    assert reads < 5 * len(live)
    assert merged == [dict(e, output="1 passed") for e in live] + replay[:50]
    # Legacy hooks did not include call ids. Match the first compatible record,
    # even when two identified executions printed the same output.
    assert _merge_events(merged, [{"command": "pytest", "output": "1 passed"}, replay[-1]]) == [replay[-1], *merged[1:]]


@pytest.mark.parametrize("ending", ["task_complete", "final_answer"])
def test_async_replies_keep_the_turn_open_for_steering_and_real_results(tmp_path, ending):
    host = LocalHost(tmp_path)
    path = write_transcript(tmp_path, [("turn", "Keep optimizing", [], None)])
    meta, start, prompt = map(json.loads, path.read_text().splitlines())

    def item(**values):
        return {**prompt, "payload": {**prompt["payload"], "item": values}}

    interim = item(type="AgentMessage", phase="final_answer", delivery="async",
                   content=[{"type": "text", "text": "Still checking."}])
    path.write_text("".join(json.dumps(row) + "\n" for row in [meta, start, interim, prompt, interim]))
    result = host.event("UserPromptSubmit", turn_id="turn", prompt="Keep optimizing", transcript_path=str(path))
    assert host.adapter.recover_completed()["captured_turns"] == 0
    assert not host.episodes()
    refreshed = host.event("HostCapabilities", turn_id="turn", receipt_id=result["_mnemosyne_delivery"]["receipt_id"],
                           available_tools=["shell"])
    outcome = item(**command("1 failed in 1.21s", exit_code=1))
    final = (item(type="AgentMessage", phase="final_answer", content=[{"type": "text", "text": "Found a bug."}])
             if ending == "final_answer" else
             {**start, "payload": {"type": "task_complete", "turn_id": "turn", "last_agent_message": "Found a bug."}})
    with path.open("a") as stream:
        for row in (outcome, final):
            stream.write(json.dumps(row) + "\n")
    assert host.adapter.recover_completed()["captured_turns"] == 1
    assert host.adapter.recover_completed()["captured_turns"] == 0
    episode, = host.episodes()
    sources = [host.engine.get_evidence("t", cid) for cid in episode["source_cids"]]
    assert [row.content for row in sources if row.actor == "assistant"] == ["Found a bug."]
    assert episode["receipt_ids"] == [refreshed["receipt_id"]]
    assert episode["reward"] == -1 and episode["tool_events"][0]["failed"] == 1


def test_memory_reads_do_not_claim_application(tmp_path):
    host = LocalHost(tmp_path)
    host.event("UserPromptSubmit", turn_id="turn", prompt="Read reference material")
    for tool, arguments in [("skill_get", {"skill_id": "skill"}),
                            ("knowledge_page_get", {"page_id": "page"}),
                            ("observation_get", {"observation_id": "observation"})]:
        host.event("PostToolUse", tool_name="mnemosyne." + tool,
                   tool_input=arguments, tool_response={})
    transcript = write_transcript(tmp_path, [("turn", "Read reference material", [{
        "type": "McpToolCall", "id": "read", "server": "mnemosyne", "tool": "skill_get",
        "arguments": {"skill_id": "skill"}, "status": "completed", "result": {},
    }], "I read it.")])
    assert _read_transcript(transcript, "session")[0]["used_skills"] == []
    host.event("Stop", transcript_path=str(transcript))
    episode = host.episodes()[-1]
    assert episode["used_skills"] == [] and episode["cited_cids"] == []
    assert not host.runtime.writer.read("t")["credit"]


def test_explicit_skill_use_is_receipt_bound_and_keeps_independent_check(tmp_path):
    host = LocalHost(tmp_path)
    host.engine.policy.learning_exploration_rate = 1
    host.engine.policy.token_budget = 16000
    cid = host.engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user",
        source_type="import", content="Read the release checklist."))
    source = tmp_path / "release.md"
    source.write_text("---\nname: release-guide\n---\nRead the release checklist.")
    store = SkillStore(str(tmp_path / "skills.sqlite"))
    store.import_skill(str(source), "", memory={"tenant": "t", "user": "u", "cids": [cid]})
    tools = MemoryTools(host.engine, skill_store=store)
    host.runtime = tools._learning_runtime()
    output = host.event("UserPromptSubmit", turn_id="turn", prompt="release-guide")
    context = json.loads(output["hookSpecificOutput"]["additionalContext"].split("\n", 1)[1])
    skill = context["skills"][0]["id"]
    for fields in ({"used_skills": ["not-served"]},
                   {"used_skills": [skill], "verifications": [{"skill_id": skill, "verdict": True}]}):
        with pytest.raises(ValueError):
            host.event("MemoryUse", receipt_id=context["receipt_id"], **fields)
    result = host.event("MemoryUse", receipt_id=context["receipt_id"], used_skills=[skill],
        verifications=[{"skill_id": skill, "call_id": "check", "check_id": "release-check"}])
    assert result["used_skills"] == [skill] and result["verified"] is False
    host.event("PostToolUse", tool_name="release_checker", tool_use_id="check",
        tool_response={"structuredContent": {"verdict": True, "check_id": "release-check",
            "receipt_id": context["receipt_id"], "target_ids": [skill]}})
    host.event("Stop", last_assistant_message="Checked release checklist.")
    episode = host.episodes()[-1]
    assert episode["used_skills"] == [skill]
    assert episode["target_outcomes"][skill]["value"] == 1
    assert not host.runtime.writer.read("t")["credit"]


def test_long_turn_persists_each_result_once_and_recovers_in_order(tmp_path, monkeypatch):
    from mnemosyne.experience.signals import _retained_reader

    host = LocalHost(tmp_path)
    host.event("UserPromptSubmit", turn_id="turn", prompt="Run checks")
    path = next((tmp_path / "state").glob("session-*.json"))
    save, written = host.adapter._save, 0

    def record(dest, state):
        nonlocal written
        save(dest, state)
        written += dest.stat().st_size

    monkeypatch.setattr(host.adapter, "_save", record)
    output = "first\u2028second\u0085third\u2029last\n" + "x" * 1024
    for i in range(96):
        host.event("PostToolUse", turn_id="turn", tool_name="checker", tool_use_id=str(i),
                   tool_response={"output": output, "exit_code": 0})
    spool = path.with_suffix(".spool.jsonl")
    assert written + (spool.stat().st_size if spool.exists() else 0) < 4 * 96 * len(output)
    # A fresh process has only the session files and no transcript fallback.
    host.engine.close()
    recovered = LocalHost(tmp_path)
    recovered.event("Stop", last_assistant_message="Checked")
    episode, = recovered.episodes()
    read = _retained_reader(episode, lambda cid: recovered.engine.get_evidence("t", cid))
    assert [(row["call_id"], read(row)) for row in episode["tool_events"]] == [
        (str(i), output) for i in range(96)]
    assert not spool.exists()


def test_spool_is_retained_until_durable_state_commit(tmp_path):
    host = LocalHost(tmp_path)
    host.event("UserPromptSubmit", turn_id="turn", prompt="Run checks")
    path = next((tmp_path / "state").glob("session-*.json"))
    event = _tool_event("shell", {"exit_code": 0, "output": "line\u2028separator\n2 passed in 1s"},
                        tool_id="check", command="pytest")
    host.adapter._append_spool(path, {"turn_id": "turn", "tool_event": event})
    before = json.loads(path.read_text())
    host.adapter._drain_spool(path, before)
    assert path.with_suffix(".spool.jsonl").exists()
    # Simulate interruption before _save: recovery starts from durable state.
    recovered = json.loads(path.read_text())
    host.adapter._drain_spool(path, recovered)
    host.adapter._drain_spool(path, recovered)
    assert [row["call_id"] for row in recovered["tool_events"]] == ["check"]
    host.adapter._save(path, recovered)
    assert not path.with_suffix(".spool.jsonl").exists()
    host.event("Stop", last_assistant_message="Checks passed.")
    assert host.episodes()[-1]["reward"] == 1


@pytest.mark.parametrize("spooled", [False, True])
def test_late_tool_event_retains_original_turn_after_new_prompt(tmp_path, spooled):
    host = LocalHost(tmp_path)
    host.event("UserPromptSubmit", turn_id="first", prompt="Run checks")
    host.event("UserPromptSubmit", turn_id="second", prompt="Another request")
    event = _tool_event("checker", {"verdict": False}, tool_id="first-check")
    if spooled:
        path = next((tmp_path / "state").glob("session-*.json"))
        host.adapter._append_spool(path, {"turn_id": "first", "tool_event": event})
    else:
        host.event("PostToolUse", turn_id="first", tool_name="checker",
                   tool_use_id="first-check", tool_response={"verdict": False})
    transcript = write_transcript(tmp_path, [
        ("first", "Run checks", [], "Failed."), ("second", "Another request", [], "Done.")])
    host.event("Stop", transcript_path=str(transcript))
    episodes = host.episodes()
    assert episodes[0]["reward"] == -1
    assert [event["call_id"] for event in episodes[0]["tool_events"]] == ["first-check"]
    assert episodes[1]["tool_events"] == []
    host.event("Stop", transcript_path=str(transcript))
    assert len(host.episodes()) == 2


def test_superseded_context_is_not_returned_as_current(tmp_path):
    host = LocalHost(tmp_path)
    invoke = host.adapter.invoke
    newer = {}

    def interrupted(facade, name, arguments, session):
        if name == "prepare_context" and arguments["query"] == "First request":
            newer.update(host.event("UserPromptSubmit", turn_id="second", prompt="Second request"))
        return invoke(facade, name, arguments, session)

    host.adapter.invoke = interrupted
    assert host.event("UserPromptSubmit", turn_id="first", prompt="First request") == {}
    state = json.loads(next((tmp_path / "state").glob("session-*.json")).read_text())
    assert state["turn_id"] == "second"
    assert state["receipt_id"] == newer["_mnemosyne_delivery"]["receipt_id"]
    assert "first" not in state["prepared_turns"]


@pytest.mark.parametrize("spooled", [False, True])
def test_late_finalized_turn_evidence_reconciles_original_episode(tmp_path, spooled):
    host = LocalHost(tmp_path)
    host.event("UserPromptSubmit", turn_id="first", prompt="Run checks")
    host.event("PostToolUse", turn_id="first", tool_name="checker", tool_use_id="fast-check",
               tool_response={"verdict": True})
    host.event("Stop", last_assistant_message="Fast check passed.")
    original = host.episodes()[0]
    assert original["reward"] == 1
    host.event("UserPromptSubmit", turn_id="second", prompt="Another request")
    path = next((tmp_path / "state").glob("session-*.json"))
    event = _tool_event("checker", {"verdict": False}, tool_id="late-failed-check")
    if spooled:
        host.adapter._append_spool(path, {"turn_id": "first", "tool_event": event})
    else:
        host.event("PostToolUse", turn_id="first", tool_name="checker", tool_use_id="late-failed-check",
                   tool_response={"verdict": False})
    host.event("Stop", last_assistant_message="Current turn completed.")
    state = json.loads(path.read_text())
    assert state["late_tool_events"] == {}
    repaired = host.runtime.episode("t", original["id"])
    assert repaired["reward"] == -1
    assert [item["call_id"] for item in repaired["tool_events"]] == ["fast-check", "late-failed-check"]
    assert repaired["tool_events"][:1] == original["tool_events"]
    assert repaired["receipt_ids"] == original["receipt_ids"]
    assert repaired["prediction"] == original["prediction"]
    assert not path.with_suffix(".spool.jsonl").exists()
    assert host.episodes()[1]["tool_events"] == []
    host.event("Stop", last_assistant_message="Current turn completed.")
    assert host.runtime.episode("t", original["id"]) == repaired
    report = host.adapter.recover_completed()
    assert report["pending_late_event_sessions"] == 0
    assert report["pending_late_events"] == 0


def test_reparse_keeps_original_external_runner_kind():
    event = {"source": "tool", "command": "ruff check src", "exit_code": 0,
             "output": "All checks passed!", "call_id": "actual"}
    parsed = reparse_retained_events([event])[0]
    assert parsed["runner"] == "ruff" and parsed["passed"] == 1
    assert "_runner" not in parsed and parsed["call_id"] == "actual"
    assert "receipt_id" not in parsed and "target_ids" not in parsed


def test_runner_detection_parses_each_command_once_and_respects_unittest_results(monkeypatch):
    from mnemosyne.hosts import codex

    commands = []
    original = codex.shlex.shlex

    def counted(text, *args, **kwargs):
        commands.append(text)
        return original(text, *args, **kwargs)

    monkeypatch.setattr(codex.shlex, "shlex", counted)
    rows = [
        ("env MODE=test python -m unittest", 0, "OK (skipped=1, expected failures=1)"),
        ("python3.12 -m unittest", 1, "FAILED (unexpected successes=1)"),
        ("python -m unittest", 0, "OK (failures=1)"),
        ("cat pytest.log", 0, "3 passed in 0.2s"),
        ("py'test' -q", 0, "3 passed in 0.2s"),
        ("ruff check src", 0, "All checks passed!"),
    ]
    events = [{"source": "tool", "command": cmd, "exit_code": code,
               "output": f"Ran 3 tests in 0.23s\n\n{summary}"} for cmd, code, summary in rows]
    parsed = reparse_retained_events(events)
    assert [(row.get("runner"), row.get("passed"), row.get("failed")) for row in parsed] == [
        ("unittest", 1, 0), ("unittest", 2, 1), (None, None, None), (None, None, None),
        ("pytest", 3, 0), ("ruff", 1, 0),
    ]
    assert len(commands) <= len(rows)


def test_timeout_diagnostics_are_stage_and_session_scoped_without_payload(tmp_path, monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "runtime", SimpleNamespace(
        STATE=tmp_path, TENANT="t", USER="u", invoke=None, locked=None, open_facade=None))
    source = Path(__file__).resolve().parents[1] / "integrations/codex/hook.py"
    spec = importlib.util.spec_from_file_location("isolated_codex_hook", source)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)

    def timeout(command, payload, **kwargs):
        hook._write_stage(payload, "prepare_context", "session", "turn")
        return None, {"attempts": [{"mode": "local", "status": "timeout"}]}

    monkeypatch.setattr("mnemosyne.hosts.deadlines.run_bounded", timeout)
    hook.supervise({"hook_event_name": "UserPromptSubmit", "session_id": "session",
                    "turn_id": "turn", "prompt": "PRIVATE CONTENT MUST NOT BE LOGGED"})
    text = (tmp_path / "host-attempts.jsonl").read_text()
    row = json.loads(text)
    assert row["session_id"] == "session" and row["turn_id"] == "turn"
    assert row["last_stage"]["stage"] == "prepare_context"
    assert "PRIVATE CONTENT" not in text
    assert not list(tmp_path.glob("hook-stage-*.json"))


@pytest.mark.parametrize(("now", "expected"), [(103.0, 11.25), (114.5, 0.0)])
def test_prompt_local_retry_uses_only_remaining_time(tmp_path, monkeypatch, now, expected):
    import subprocess
    source = Path(__file__).resolve().parents[1] / "integrations/codex/hook.py"
    spec = importlib.util.spec_from_file_location("codex_hook_remaining_budget", source)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.setattr(hook.time, "monotonic", lambda: now)
    calls = []

    def local(command, **kwargs):
        calls.append(kwargs)
        assert kwargs["env"]["MNEMOSYNE_LOCAL_RECALL"] == "1"
        return subprocess.CompletedProcess(command, 0, stdout='{"_mnemosyne_delivery":{"receipt_id":"test"}}')

    monkeypatch.setattr(subprocess, "run", local)
    previous = {"mode": "provider", "status": "socket_error", "seconds": 0.2}
    response, execution = hook._run_local_fallback(["fixture"], {}, 114.25, [previous])
    assert execution["attempts"][0] == previous
    assert execution["attempts"][1]["deadline_seconds"] == expected
    if expected:
        assert len(calls) == 1 and calls[0]["timeout"] == expected
        assert response["_mnemosyne_delivery"]["receipt_id"] == "test"
    else:
        assert not calls and response is None
        assert execution["attempts"][1]["status"] == "deadline_exhausted"


def test_slow_prompt_is_single_preparation_and_reader_checks_the_chat(tmp_path, monkeypatch):
    import io
    import subprocess
    import time
    source = Path(__file__).resolve().parents[1] / "integrations/codex/hook.py"
    spec = importlib.util.spec_from_file_location("codex_hook_pending", source)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    hook.STATE = tmp_path
    starts = []

    def worker(*args, **kwargs):
        starts.append(args)
        assert kwargs["start_new_session"]
        return SimpleNamespace(stdin=io.StringIO())

    monkeypatch.setattr(subprocess, "Popen", worker)
    request = {"session_id": "chat", "turn_id": "turn", "hook_event_name": "UserPromptSubmit", "prompt": "Summarize."}
    pending = hook._submit_prompt(request, time.monotonic())
    assert "--await-context" in pending["hookSpecificOutput"]["additionalContext"]
    assert "_mnemosyne_delivery" not in pending
    assert hook._submit_prompt(request, time.monotonic()) == pending
    assert len(starts) == 1 and not (tmp_path / "deliveries.jsonl").exists()
    result = {"hookSpecificOutput": {"additionalContext": "fixture"}, "_mnemosyne_delivery": {"receipt_id": "observed"}}
    (hook._prompt_job_path("chat", "turn") / "result.json").write_text(json.dumps(result))
    monkeypatch.setenv("CODEX_THREAD_ID", "another-chat")
    with pytest.raises(PermissionError, match="another chat"):
        hook._await_prompt("chat", "turn")
    monkeypatch.setenv("CODEX_THREAD_ID", "chat")
    assert hook._await_prompt("chat", "turn") == result
    assert hook._submit_prompt(request, time.monotonic() + 1) == result
    assert len(starts) == 1


def test_pending_delivery_is_confirmed_by_the_worker_after_readonly_ack(tmp_path):
    import os
    import threading
    source = Path(__file__).resolve().parents[1] / "integrations/codex/hook.py"
    spec = importlib.util.spec_from_file_location("codex_hook_reader_ack", source)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    hook.STATE = tmp_path
    job = tmp_path / "job"
    job.mkdir(mode=0o700)
    os.mkfifo(job / "receipt-ack", 0o600)
    delivery = {"session_id": "chat", "turn_id": "turn", "receipt_id": "proof"}
    worker = threading.Thread(target=hook._serve_reader_ack, args=(job, delivery))
    worker.start()
    assert not (tmp_path / "deliveries.jsonl").exists()
    hook._acknowledge_printed_context(job, "proof")
    worker.join(timeout=2)
    assert not worker.is_alive()
    hook._acknowledge_printed_context(job, "proof")
    records = [json.loads(line) for line in (tmp_path / "deliveries.jsonl").read_text().splitlines()]
    assert len(records) == 1
    assert records[0]["receipt_id"] == "proof" and records[0]["status"] == "returned"


def test_unchanged_compatibility_migration_refreshes_without_a_write(tmp_path, monkeypatch):
    from mnemosyne.experience.writer import LearningWriter
    from mnemosyne.learning import LearningSystem
    from mnemosyne.runtime_state import migrate_legacy_learning

    host = LocalHost(tmp_path)
    system = LearningSystem(host.engine)
    system.load_native(["t"])
    observed = host.runtime.observe_turn("t", "u", "new-chat", "Later request", "Response")
    calls = []
    read = host.runtime.writer.read

    def counted_read(tenant):
        calls.append(tenant)
        return read(tenant)

    def forbidden_write(*args, **kwargs):
        raise AssertionError("unchanged migration must not make a guarded write")

    monkeypatch.setattr(host.runtime.writer, "read", counted_read)
    monkeypatch.setattr(LearningWriter, "apply", forbidden_write)
    assert migrate_legacy_learning(host.runtime, system, "t") == {"archived": 0}
    assert calls == ["t"]
    assert observed["episode_id"] in system.trajectories


def test_changed_compatibility_migration_still_persists_through_native_writer(tmp_path):
    from mnemosyne.learning import LearningSystem
    from mnemosyne.runtime_state import migrate_legacy_learning

    host = LocalHost(tmp_path)
    observed = host.runtime.observe_turn("t", "u", "chat", "Original request", "Response")
    system = LearningSystem(host.engine)
    system.load_native(["t"])
    system.trajectories[observed["episode_id"]].task = "Corrected request"
    migrate_legacy_learning(host.runtime, system, "t")
    assert host.runtime.episode("t", observed["episode_id"])["user_text"] == "Corrected request"

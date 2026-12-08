"""The Claude Code hook records what the person typed, once, even when a capture fails.

Every name and place here is fictional.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / "integrations" / "claude" / "hook.py"
SESSION = "claude-session-1"
NOTICE = (
    "<task-notification>\n<task-id>k3v9</task-id>\n<status>completed</status>\n"
    "<summary>Background build finished.</summary>\n</task-notification>"
)
PASTED = '<pasted_content id="c7">\nMy manager is Mirela Voss.\n</pasted_content id="c7">'


@pytest.fixture
def hook(tmp_path, monkeypatch):
    """The hook module with its state in a temp directory and both runtime paths recorded."""
    monkeypatch.setenv("MNEMOSYNE_HOST_ROOT", str(tmp_path / "root"))
    monkeypatch.setenv("MNEMOSYNE_HOST_STATE", str(tmp_path / "state"))
    spec = importlib.util.spec_from_file_location("_test_claude_hook", HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.calls = []

    def runtime(tool, arguments, timeout):
        module.calls.append((tool, arguments))
        return {}

    monkeypatch.setattr(module, "runtime", runtime)
    monkeypatch.setattr(module, "warm_read", lambda tool, arguments, timeout: None)
    return module


def _observed(hook):
    return [arguments for tool, arguments in hook.calls if tool == "observe_turn"]


def _stop(hook, reply):
    return hook.on_stop({"last_assistant_message": reply}, SESSION)


def test_app_generated_prompt_does_not_replace_a_prompt_awaiting_its_reply(hook):
    hook.on_prompt({"prompt": "My bakery is in Eldermoor."}, SESSION)
    hook.on_prompt({"prompt": NOTICE}, SESSION)  # a background task ended before Claude answered
    _stop(hook, "Noted: your bakery is in Eldermoor.")

    [turn] = _observed(hook)
    assert turn["user_text"] == "My bakery is in Eldermoor."
    assert turn["assistant_text"] == "Noted: your bakery is in Eldermoor."

    # Once the reply is recorded, a notice starts its own turn and the engine strips it.
    hook.on_prompt({"prompt": NOTICE}, SESSION)
    _stop(hook, "The build finished.")
    assert [row["user_text"] for row in _observed(hook)] == ["My bakery is in Eldermoor.", NOTICE]
    assert len({row["observation_id"] for row in _observed(hook)}) == 2


def _fail_captures(hook, monkeypatch):
    """Make observe_turn fail; returns a function that restores it."""
    working = hook.runtime

    def failing(tool, arguments, timeout):
        if tool == "observe_turn":
            raise RuntimeError("observe_turn failed (exit 1)")
        return working(tool, arguments, timeout)

    monkeypatch.setattr(hook, "runtime", failing)
    return lambda: monkeypatch.setattr(hook, "runtime", working)


def test_failed_capture_is_retried_at_the_next_stop(hook, monkeypatch):
    hook.on_prompt({"prompt": "My sister is Odalys Ferrant."}, SESSION)
    restore = _fail_captures(hook, monkeypatch)
    with pytest.raises(RuntimeError):
        _stop(hook, "Nice to hear about Odalys.")
    assert _observed(hook) == []

    restore()
    hook.on_prompt({"prompt": NOTICE}, SESSION)  # an app notice arrives before the retry
    _stop(hook, "The build finished.")
    first, second = _observed(hook)
    assert (first["user_text"], first["assistant_text"]) == ("My sister is Odalys Ferrant.", "Nice to hear about Odalys.")
    assert (second["user_text"], second["assistant_text"]) == (NOTICE, "The build finished.")

    _stop(hook, "Anything else?")  # already recorded: not sent twice
    assert len(_observed(hook)) == 2


def test_failed_capture_survives_the_persons_next_prompt(hook, monkeypatch):
    hook.on_prompt({"prompt": "My sister is Odalys Ferrant."}, SESSION)
    restore = _fail_captures(hook, monkeypatch)
    with pytest.raises(RuntimeError):
        _stop(hook, "Nice to hear about Odalys.")
    hook.on_prompt({"prompt": "My bakery is in Eldermoor."}, SESSION)
    with pytest.raises(RuntimeError):
        _stop(hook, "Noted: Eldermoor.")  # still failing: both turns are kept

    restore()
    hook.on_prompt({"prompt": "What did I tell you?"}, SESSION)
    _stop(hook, "About your sister and your bakery.")
    assert [(row["user_text"], row["assistant_text"]) for row in _observed(hook)] == [
        ("My sister is Odalys Ferrant.", "Nice to hear about Odalys."),
        ("My bakery is in Eldermoor.", "Noted: Eldermoor."),
        ("What did I tell you?", "About your sister and your bakery."),
    ]
    assert len({row["observation_id"] for row in _observed(hook)}) == 3


def test_state_written_by_the_older_hook_is_still_recorded(hook):
    hook.save(hook.state_path(SESSION), {"prompt": "My bakery is in Eldermoor.", "turn": "abc123",
                                         "submitted_at": "2031-03-04T09:30:00+00:00"})
    _stop(hook, "Noted.")
    [turn] = _observed(hook)
    assert (turn["user_text"], turn["observation_id"]) == ("My bakery is in Eldermoor.", "claude:abc123")


def test_pasted_blocks_reach_the_engine_whole(hook):
    prompt = PASTED + "\nSummarise this report."
    hook.on_prompt({"prompt": prompt}, SESSION)
    _stop(hook, "Here is the summary.")
    assert _observed(hook)[0]["user_text"] == prompt


def test_pasted_blocks_are_dropped_for_a_release_that_would_read_them_as_first_person(hook, monkeypatch):
    import mnemosyne.host_envelopes as envelopes

    monkeypatch.delattr(envelopes, "split_pasted_content")  # a release older than the engine handling
    assert hook.user_text(PASTED + "\nSummarise this report.") == "Summarise this report."
    assert hook.user_text(PASTED) == PASTED  # the paste is the whole message


def test_hook_and_engine_together_keep_a_paste_out_of_first_person_memory(hook, monkeypatch):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.experience.runtime import LearningRuntime

    engine = LocalMemoryEngine()

    def runtime(tool, arguments, timeout):
        if tool == "observe_turn":
            LearningRuntime(engine).observe_turn(
                "t", "wren", arguments["session_id"], arguments["user_text"], arguments["assistant_text"],
                observation_id=arguments["observation_id"],
            )
        return {}

    monkeypatch.setattr(hook, "runtime", runtime)
    hook.on_prompt({"prompt": PASTED + "\nMy dog is called Biscuit."}, SESSION)
    _stop(hook, "Here is the summary.")

    exported = engine.export_tenant("t")
    assert [row["content"] for row in exported["evidence"] if row["actor"] == "user"] == ["My dog is called Biscuit."]
    assert [row["source_type"] for row in exported["evidence"] if row["actor"] == "external"] == ["pasted_content"]
    assert "Mirela" not in json.dumps(exported["assertions"])


def test_main_ignores_internal_runs_and_unknown_events(hook, monkeypatch):
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"hook_event_name": "SessionStart", "session_id": "x"})))
    assert hook.main() is None
    monkeypatch.setenv("MNEMOSYNE_INTERNAL", "1")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
        {"hook_event_name": "UserPromptSubmit", "session_id": "x", "prompt": "My bakery is in Eldermoor."})))
    assert hook.main() is None and hook.calls == []

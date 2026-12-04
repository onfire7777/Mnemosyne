"""Regression tests for the wave-4 learning-procedures batch."""

import json

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience.candidates import bound_to_other_workspace, observed_steps
from mnemosyne.experience.runtime import LearningRuntime

REPO_A = "/work/repo-a"


def _fail_then_pass(cwd):
    return [
        {"name": "shell", "source": "tool", "command": "make test", "cwd": cwd,
         "status": "failed", "exit_code": 2, "output": "make: *** No rule to make target test.  Stop."},
        {"name": "shell", "source": "tool", "command": "uv run pytest -q", "cwd": cwd,
         "status": "completed", "exit_code": 0, "output": "Resolved 12 packages"},
        {"name": "shell", "source": "tool", "command": "pytest -q", "cwd": cwd,
         "status": "completed", "exit_code": 0, "output": "5 passed", "passed": 5, "failed": 0},
    ]


def _learn(runtime, query, events_for, workspace=REPO_A, count=2):
    for index in range(count):
        context = runtime.prepare_context("t", "u", f"s{index}", query, ["shell"], workspace=workspace)
        captured = runtime.observe_turn("t", "u", f"s{index}", query, "Done.",
                                        receipt_ids=[context["receipt_id"]],
                                        tool_events=events_for(workspace))
        runtime.resolve("t", captured["episode_id"])
    runtime.consolidate("t")
    return runtime.writer.read("t")


def test_induced_procedure_drops_failed_step_and_stays_in_its_workspace():
    runtime = LearningRuntime(LocalMemoryEngine())
    runtime.engine.policy.learning_exploration_rate = 0.0
    runtime.engine.policy.learning_exploration_floor = 0.0
    state = _learn(runtime, "Set up the environment and run the tests", _fail_then_pass)
    procedures = [row for row in state["artifacts"].values() if row["kind"] == "procedure"]
    assert procedures
    for procedure in procedures:
        commands = [json.loads(step)["command"] for step in procedure["steps"]]
        assert "make test" not in commands
    # Credit assignment still sees the failed attempt.
    episode = next(iter(state["episodes"].values()))
    assert any("make test" in step for step in observed_steps(episode))
    steps = procedures[0]["steps"]
    assert bound_to_other_workspace(steps, "/work/js-repo-b")
    assert not bound_to_other_workspace(steps, REPO_A)
    assert not bound_to_other_workspace(steps, REPO_A + "/sub")
    assert not bound_to_other_workspace(steps, None)
    assert procedures[0]["gate_passed"]
    query = "Set up the environment and run the tests"
    home = [runtime.prepare_context("t", "u", f"a{i}", query, ["shell"], workspace=REPO_A)
            for i in range(4)]
    assert any(context["procedures"] for context in home)
    other = [runtime.prepare_context("t", "u", f"b{i}", query, ["shell"], workspace="/work/js-repo-b")
             for i in range(4)]
    assert not any(context["procedures"] for context in other)

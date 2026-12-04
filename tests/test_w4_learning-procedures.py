"""Regression tests for the wave-4 learning-procedures batch."""

import json

import pytest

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


def _pip_then_test(cwd):
    return [
        {"name": "shell", "source": "tool", "command": "pip install -r requirements.txt", "cwd": cwd,
         "status": "completed", "exit_code": 0, "output": "Successfully installed"},
        {"name": "shell", "source": "tool", "command": "pytest -q", "cwd": cwd,
         "status": "completed", "exit_code": 0, "output": "5 passed", "passed": 5, "failed": 0},
    ]


def test_verified_effectful_learned_procedure_is_served_with_effects_and_needs_operator_approval():
    from mnemosyne.mcp_tools import MemoryTools

    tools = MemoryTools(LocalMemoryEngine())
    runtime = tools._learning_runtime()
    runtime.engine.policy.learning_exploration_rate = 0.0
    runtime.engine.policy.learning_exploration_floor = 0.0
    query = "Install dependencies and run the tests"
    state = _learn(runtime, query, _pip_then_test)
    procedure = next(row for row in state["artifacts"].values() if row["kind"] == "procedure")
    assert procedure["gate_passed"] and procedure["needs_approval"] and not procedure["approved"]
    contexts = [runtime.prepare_context("t", "u", f"a{i}", query, ["shell"], workspace=REPO_A)
                for i in range(4)]
    served = [row for context in contexts for row in context["procedures"]]
    assert served and all(row["effects_need_approval"] and row["effects"] for row in served)
    risky = [runtime.prepare_context("t", "u", f"h{i}", query, ["shell"], risk_level="high",
                                     workspace=REPO_A) for i in range(4)]
    assert not any(context["procedures"] for context in risky)
    assert procedure["id"] in runtime.status("t")["pending_effect_approvals"]
    with pytest.raises(PermissionError):
        tools.learning_pin("t", procedure["id"], role="agent", source_trust_tier=1, approve_effects=True)
    tools.learning_pin("t", procedure["id"], role="operator", source_trust_tier=0, approve_effects=True)
    approved = runtime.writer.read("t")["artifacts"][procedure["id"]]
    assert approved["approved"] and approved["pinned"]
    assert procedure["id"] not in runtime.status("t")["pending_effect_approvals"]


def _gotcha(cwd, *, fix="uv sync", fixed_cwd=None):
    return [
        {"name": "shell", "source": "tool", "command": "pip install -r requirements.txt", "cwd": cwd,
         "status": "failed", "exit_code": 1,
         "output": "\nerror: externally-managed-environment\nThis environment is externally managed"},
        {"name": "shell", "source": "tool", "command": fix, "cwd": fixed_cwd or cwd,
         "status": "completed", "exit_code": 0, "output": "Resolved 12 packages"},
        {"name": "shell", "source": "tool", "command": "pytest -q", "cwd": cwd,
         "status": "completed", "exit_code": 0, "output": "5 passed", "passed": 5, "failed": 0},
    ]


def _lessons(events_for):
    runtime = LearningRuntime(LocalMemoryEngine())
    state = _learn(runtime, "Install dependencies and run the tests", events_for)
    return runtime, [row for row in state["artifacts"].values() if row["kind"] == "lesson"]


def test_failure_then_different_fix_becomes_a_grounded_lesson():
    runtime, lessons = _lessons(_gotcha)
    assert len(lessons) == 1
    lesson = lessons[0]
    assert lesson["gate_passed"]
    bad, error, fixed = lesson["steps"]
    assert json.loads(bad)["command"] == "pip install -r requirements.txt"
    assert error == "error: externally-managed-environment"
    assert json.loads(fixed)["command"] == "uv sync"
    assert len(lesson["source_quotes"]) == 3
    for quote in lesson["source_quotes"]:
        assert runtime.engine.get_evidence("t", quote["cid"]).actor == "tool"


def test_retries_failing_tests_and_other_cwds_are_not_recovery_lessons():
    def retry(cwd):
        events = _gotcha(cwd)
        events.insert(2, {**events[0], "status": "completed", "exit_code": 0, "output": "ok"})
        return events

    def failing_tests(cwd):
        return [
            {"name": "shell", "source": "tool", "command": "pytest -x", "cwd": cwd, "status": "failed",
             "exit_code": 1, "output": "1 failed", "passed": 0, "failed": 1},
            {"name": "shell", "source": "tool", "command": "pytest -q", "cwd": cwd, "status": "completed",
             "exit_code": 0, "output": "5 passed", "passed": 5, "failed": 0},
        ]

    for events_for in (retry, failing_tests, lambda cwd: _gotcha(cwd, fixed_cwd=cwd + "/other")):
        assert not _lessons(events_for)[1]


def test_trajectory_log_redacts_credentials_before_lessons_quote_them():
    from mnemosyne.mcp_tools import MemoryTools

    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    step = {"name": "shell", "status": "failed", "error": "fatal: repository not found",
            "command": f"git clone https://x-access-token:{token}@github.com/acme/api.git"}
    tools = MemoryTools(LocalMemoryEngine())
    logged = tools.trajectory_log("t", "u", "s", "clone the api repo", [step], "failure", -1.0, "v1")
    lesson = tools.lesson_induce(logged["id"])
    assert token not in lesson["content"]
    found = tools.lesson_search("clone", tenant_id="t", user_id="u")["lessons"]
    assert found and not any(token in row["content"] for row in found)
    assert token not in json.dumps(tools.learning.trajectories[logged["id"]].steps)


def _echo_runtime(tmp_path, backend):
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = SqliteEngine(tmp_path / "memory") if backend == "sqlite" else LocalMemoryEngine()
    runtime = LearningRuntime(engine)
    captured = runtime.observe_turn("t", "u", "s0", "My dentist appointment is on Tuesday at 3pm.", "Noted.")
    return runtime, runtime.writer.read("t")["episodes"][captured["episode_id"]]["source_cids"][0]


def _ask(runtime, session, reply, query="When is my dentist appointment?"):
    from mnemosyne.hosts.codex import CodexAdapter

    context = runtime.prepare_context("t", "u", session, query, [])
    text = CodexAdapter._context_text(context)
    captured = runtime.observe_turn("t", "u", session, query, reply, receipt_ids=[context["receipt_id"]])
    cids = runtime.writer.read("t")["episodes"][captured["episode_id"]]["source_cids"]
    rows = [runtime.engine.get_evidence("t", cid) for cid in cids]
    return text, next((row for row in rows if row is not None and row.actor == "assistant"), None)


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_restated_served_memory_is_tagged_as_echo_and_not_reinjected(tmp_path, backend):
    runtime, user_cid = _echo_runtime(tmp_path, backend)
    restatement = "Your dentist appointment is on Tuesday at 3pm."
    _, echo = _ask(runtime, "s1", restatement)
    assert echo.metadata["memory_role"] == "memory_echo"
    assert echo.metadata["echo_of"] == [user_cid]
    for session in ("s2", "s3"):
        text, _ = _ask(runtime, session, restatement)
        assert "My dentist appointment is on Tuesday" in text
        assert restatement not in text
    for index, reply in enumerate((
        "Your dentist appointment is on Tuesday at 3pm. I also booked a taxi for 2:30pm.",
        "Your dentist appointment is not on Tuesday.",
    )):
        _, row = _ask(runtime, f"m{index}", reply)
        assert row.metadata.get("memory_role") != "memory_echo"


def test_unverifiable_dream_associations_are_not_queued_purged_or_reinjected():
    from mnemosyne.experience.hypotheses import typed_hypothesis

    runtime = LearningRuntime(LocalMemoryEngine())
    query = "The server is healthy in region 0."
    for index in range(2):
        row = runtime.observe_turn("t", "u", f"dream-{index}", f"The server is healthy in region {index}.", "",
                                   tool_events=[{"name": "benchmark_verifier", "success": True,
                                                 "output": f"The server is healthy and reachable in region {index}."}])
        runtime.record_signal("t", episode_id=row["episode_id"], kind="verifier", value=1, final=True)
    runtime.consolidate("t")
    state = runtime.writer.read("t")
    assert not any("may relate to" in row["content"] for row in state["policy"].get("hypotheses", {}).values())
    episode = next(row for row in state["episodes"].values() if row["user_text"] == query)
    base = {"source_cids": episode["source_cids"][:1], "source_episode_ids": [episode["id"]],
            "task_class": episode["task_class"], "user_id": "u", "conditions": []}
    legacy = typed_hypothesis(runtime, "t", {**base, "id": "dream:legacy",
                                             "content": "Sandbox replay hypothesis: server may relate to region."},
                              kind="factual")
    finished = typed_hypothesis(runtime, "t", {**base, "id": "finished", "content": "server healthy"},
                                kind="factual")
    finished.update(review_exhausted=True, review_complete=True, status="inconclusive")
    runtime.writer.apply("t", "queue_review", lambda current: current["policy"].setdefault(
        "hypotheses", {}).update({"dream:legacy": legacy, "finished": finished}))
    requests = runtime.prepare_context("t", "u", "q0", query, [])["verification_requests"]
    assert "dream:legacy" not in {row.get("id") for row in requests}  # legacy word pairs are hidden before the purge too
    assert "finished" not in {row.get("id") for row in requests}
    runtime.consolidate("t")
    assert "dream:legacy" not in runtime.writer.read("t")["policy"]["hypotheses"]
    context = runtime.prepare_context("t", "u", "q1", query, [])
    assert "may relate to" not in json.dumps(context["verification_requests"])


def _environment_runtime(files, failed, runner="unittest"):
    engine = LocalMemoryEngine()
    calls = []
    engine._learning_configuration = {"environment_experiment_proposer": lambda **payload: calls.append(payload)}
    runtime = LearningRuntime(engine)
    environment = {"version": 1, "kind": "python", "runner": runner, "files": files,
                   "tests": ["test_calc.py"], "original_failed_tests": failed}
    receipt = runtime.prepare_context("t", "u", "s", "fix calc", ["checker"])
    runtime.observe_turn("t", "u", "s", "fix calc", "", receipt_ids=[receipt["receipt_id"]],
                         tool_events=[{"name": "checker", "source": "tool", "verdict": False, "output": "1 failed",
                                       "check_id": "calc", "experiment_environment": environment}])
    return runtime, calls


def _single_miss(runtime):
    from mnemosyne.experience.environment_experiments import environment_retry_pending

    state = runtime.writer.read("t")
    (miss,) = state["policy"]["environment_proposal_misses"].values()
    assert not environment_retry_pending(state)
    return miss


def test_unreproducible_environment_failure_is_never_sent_to_the_proposer():
    from mnemosyne.experience.environment_experiments import MAX_MISSES

    files = {"calc.py": "def add(a, b): return a - b\n",
             "test_calc.py": "import unittest\nimport mnemosyne_absent_package\nfrom calc import add\n"
                             "class Tests(unittest.TestCase):\n def test_sum(self): self.assertEqual(add(3, 2), 5)\n"}
    runtime, calls = _environment_runtime(files, ["test_calc.Tests.test_sum"])
    runtime.consolidate("t")
    miss = _single_miss(runtime)
    assert not calls
    assert miss["n"] == MAX_MISSES and miss["reason"] == "original_failure_not_reproduced"


def test_missing_pytest_runner_is_never_sent_to_the_proposer(monkeypatch):
    import importlib.util

    from mnemosyne.experience import environment_experiments

    find_spec = importlib.util.find_spec
    monkeypatch.setattr(environment_experiments.importlib.util, "find_spec",
                        lambda name, *args: None if name == "pytest" else find_spec(name, *args))
    files = {"calc.py": "def add(a, b): return a - b\n",
             "test_calc.py": "from calc import add\ndef test_sum(): assert add(3, 2) == 5\n"}
    runtime, calls = _environment_runtime(files, ["test_calc.py::test_sum"], runner="pytest")
    runtime.consolidate("t")
    assert not calls and _single_miss(runtime)["reason"] == "runner_unavailable"


def test_sandbox_denied_process_spawn_is_inconclusive_not_a_rejection():
    from mnemosyne.experience.environment_experiments import comparison

    baseline = {"passed": 0, "failed": 1, "total": 1, "failed_tests": ["t"], "process_denied": True}
    candidate = {**baseline}
    assert comparison(baseline, candidate)["reason"] == "process_spawn_unsupported"
    assert comparison({**baseline, "process_denied": False}, {**candidate, "process_denied": False})["status"] == "not_improved"


def test_sandbox_denied_baseline_is_never_sent_to_the_proposer(monkeypatch):
    from mnemosyne.experience import environment_experiments

    failed = ["test_calc.Tests.test_sum"]
    monkeypatch.setattr(environment_experiments, "_python_variant", lambda environment, replacement: {
        "passed": 0, "failed": 1, "total": 1, "failed_tests": failed, "process_denied": True})
    files = {"calc.py": "def add(a, b): return a - b\n",
             "test_calc.py": "import unittest\nfrom calc import add\n"
                             "class Tests(unittest.TestCase):\n def test_sum(self): self.assertEqual(add(3, 2), 5)\n"}
    runtime, calls = _environment_runtime(files, failed)
    runtime.consolidate("t")
    assert not calls and _single_miss(runtime)["reason"] == "process_spawn_unsupported"


def test_environment_hypothesis_binds_its_environment_by_digest():
    from mnemosyne.experience.receipts import digest

    env = {"version": 1, "kind": "sqlite", "setup": ["CREATE TABLE counters (n INTEGER)", "INSERT INTO counters VALUES (-1)"],
           "baseline": ["UPDATE counters SET n=n"], "checks": [{"query": "SELECT n FROM counters", "expected_rows": [[0]]}],
           "alternatives": [{"id": "fixed", "statements": ["UPDATE counters SET n=MAX(0,n)"]}]}
    runtime = LearningRuntime(LocalMemoryEngine())
    receipt = runtime.prepare_context("t", "u", "s", "fix counter", ["checker"])
    runtime.observe_turn("t", "u", "s", "fix counter", "", receipt_ids=[receipt["receipt_id"]],
                         tool_events=[{"name": "checker", "source": "tool", "verdict": False, "output": "negative",
                                       "check_id": "counter", "experiment_environment": env}])
    runtime.consolidate("t")
    (row,) = runtime.writer.read("t")["policy"]["hypotheses"].values()
    check = row["review_contract"]["sandbox_check"]
    assert "environment" not in check and check["environment_sha256"] == digest(env)
    assert row["environment_result"]["status"] == "improved"

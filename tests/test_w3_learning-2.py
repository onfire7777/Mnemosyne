"""Regression tests for wave-3 learning-2 fixes."""

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience.guards import LearningGuardError
from mnemosyne.experience.runtime import LearningRuntime


def _calibration_freeze():
    runtime = LearningRuntime(LocalMemoryEngine())
    contexts = [runtime.prepare_context(
        "calibration", "alice", f"forecast-{index}", "Calculate 2 plus 2",
        available_tools=["calculator"], task_type="batch-calibration",
    ) for index in range(100)]
    for index, context in enumerate(contexts):
        observed = runtime.observe_turn(
            "calibration", "alice", f"forecast-{index}", "Calculate 2 plus 2", "",
            tool_events=[{"name": "calculator", "source": "tool", "status": "ok",
                          "verdict": True, "output": "4"}],
            receipt_ids=[context["receipt_id"]],
        )
        runtime.resolve("calibration", observed["episode_id"])
    with pytest.raises(LearningGuardError, match="X5"):
        runtime.consolidate("calibration")
    return runtime


def test_statistical_monitor_defect_can_be_verified_and_resumed():
    runtime = _calibration_freeze()
    assert runtime.status("calibration")["frozen"]
    [defect] = runtime.defects("calibration")
    assert defect["operation"] == "monitor" and defect["class"] == "X5"
    runtime.verify_defect("calibration", defect["id"], "abc123", True)
    status = runtime.resume("calibration")
    assert not status["frozen"] and status["open_defects"] == 0


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_calibrate_job_without_scores_is_skipped_and_keeps_recall(tmp_path, backend):
    from mnemosyne.jobs import RuntimeJobHandlers
    from mnemosyne.models import Evidence
    from mnemosyne.queue import InProcessQueue
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = LocalMemoryEngine() if backend == "local" else SqliteEngine(tmp_path)
    engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="chat",
        content="My dentist appointment is on Friday at 3pm.", trust_tier=0,
        access_policy={"tenant": "t"},
    ))
    query = "When is my dentist appointment?"
    before = engine.retrieve(query, tenant_id="t").abstained
    assert before is False
    result = RuntimeJobHandlers(engine, InProcessQueue(), gate_cases=[]).run_calibration({"tenant_id": "t"})
    assert result.status == "skipped" and result.details["applied"] is False
    assert engine._calibration_for("t", "fact") is None
    assert engine.retrieve(query, tenant_id="t").abstained == before


def _idle_lesson(days, *, verified=30, control_successes=2):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from mnemosyne.experience.runtime import stat_key

    class Runtime:
        engine = SimpleNamespace(policy=SimpleNamespace(learning_probation_outcomes={}))

        def _enabled(self, state, component):
            return False

    created = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    lesson = {"id": "L1", "kind": "lesson", "revision": 1, "task_class": "T", "state": "active",
              "origin": "learned", "created_at": created, "gate_passed": True,
              "source_cids": ["c"], "source_episode_ids": ["e"]}
    stats = {stat_key("lesson", "L1", 1, "T"): {
        "alpha": 31, "beta": 1, "n": 30, "served_n": 30, "served_successes": 30,
        "control_n": 10, "control_successes": control_successes,
        "verified_n": verified, "verified_successes": verified, "last_outcome_at": created}}
    state = {"artifacts": {"L1": lesson}, "stats": stats, "receipts": {}, "episodes": {},
             "policy": {}, "credit": {}}
    return Runtime(), state


@pytest.mark.parametrize("days", [15, 31, 60])
def test_supported_learned_lesson_survives_idle_time(days):
    from mnemosyne.experience.sleep import _lifecycle

    runtime, state = _idle_lesson(days)
    _lifecycle(runtime, state, "t")
    assert state["artifacts"]["L1"]["state"] == "active"


@pytest.mark.parametrize(("days", "expected"), [(15, "demoted"), (31, "archived")])
def test_unsupported_learned_lesson_still_ages_out(days, expected):
    from mnemosyne.experience.sleep import _lifecycle

    runtime, state = _idle_lesson(days, verified=0)
    _lifecycle(runtime, state, "t")
    lesson = state["artifacts"]["L1"]
    assert lesson["state"] == expected
    assert lesson.get("archive_reason") == ("idle" if expected == "archived" else None)


def _record_correction(runtime):
    query = "Report the nightly status"
    context = runtime.prepare_context("t", "u", "chat", query, task_type="build-summary")
    result = runtime.observe_turn("t", "u", "chat", query, "Build passed.",
                                  receipt_ids=[context["receipt_id"]])
    runtime.record_signal("t", episode_id=result["episode_id"], kind="correction",
                          value=-1, evidence="Use a JSON object for build summaries.", final=True)


@pytest.mark.parametrize(("state", "reason", "relearned"),
                         [("archived", "idle", True), ("retired", None, False),
                          ("archived", None, False)])
def test_idle_archived_lesson_is_relearned_as_new_revision(state, reason, relearned):
    runtime = LearningRuntime(LocalMemoryEngine())
    _record_correction(runtime)
    runtime.consolidate("t")
    [lesson] = [a for a in runtime.writer.read("t")["artifacts"].values() if a["kind"] == "lesson"]

    def withdraw(current):
        current["artifacts"][lesson["id"]]["state"] = state
        if reason:
            current["artifacts"][lesson["id"]]["archive_reason"] = reason

    runtime.writer.apply("t", "lifecycle", withdraw)
    _record_correction(runtime)
    runtime.consolidate("t")
    children = [a for a in runtime.writer.read("t")["artifacts"].values()
                if a.get("parent_revision") == lesson["id"]]
    assert bool(children) is relearned
    if relearned:
        assert children[0]["revision"] == lesson["revision"] + 1
        assert children[0]["state"] in {"candidate", "probation"}


def test_forecast_calibration_is_monotone_and_fit_on_judged_outcomes():
    from mnemosyne.experience.runtime import calibrate_prediction

    state = {"policy": {"calibration_version": 3, "calibration_bins": {
        "6": {"n": 25, "successes": 20.0}, "8": {"n": 20, "successes": 6.0}}}}
    grid = [calibrate_prediction(index / 100, state) for index in range(101)]
    assert all(a <= b for a, b in zip(grid, grid[1:]))

    runtime = LearningRuntime(LocalMemoryEngine())
    context = runtime.prepare_context("t", "u", "s", "new task", task_type="task")
    episode = runtime.observe_turn("t", "u", "s", "new task", "done",
                                   receipt_ids=[context["receipt_id"]])
    runtime.record_signal("t", episode_id=episode["episode_id"], kind="acceptance",
                          value=True, final=True)
    policy = runtime.writer.read("t")["policy"]
    assert policy["calibration_version"] == 3
    assert policy["calibration_bins"]["5"]["n"] == 1


@pytest.mark.parametrize("bad", [
    {"scores": [False]}, {"scores": "09"}, {"scores": {"1": "wrong shape"}},
    {"scores": [.25], "target_coverage": True}, {"scores": [.25], "examples": "bad"},
])
def test_malformed_calibration_job_preserves_the_previous_threshold(bad):
    from mnemosyne.calibration import CalibrationSet
    from mnemosyne.jobs import RuntimeJobHandlers
    from mnemosyne.queue import InProcessQueue

    engine = LocalMemoryEngine()
    prior = CalibrationSet("t", "fact", [.85])
    engine.set_calibration(prior)
    result = RuntimeJobHandlers(engine, InProcessQueue()).run_calibration({"tenant_id": "t", **bad})
    assert result.status in ("skipped", "failed") and not result.details["applied"]
    assert engine._calibration_for("t", "fact") == prior

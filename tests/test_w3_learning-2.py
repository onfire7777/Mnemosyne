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

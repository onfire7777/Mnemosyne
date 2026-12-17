"""The Codex runtime wires the environment-experiment proposer only on MNEMOSYNE_ENVIRONMENT_EXPERIMENTS."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

RUNTIME = Path(__file__).resolve().parents[1] / "integrations/codex/runtime_template.py"


def _learning_configuration(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict:
    monkeypatch.setenv("MNEMOSYNE_USER", "owner")
    monkeypatch.setenv("MNEMOSYNE_HOST_ROOT", str(tmp_path))
    monkeypatch.delenv("MNEMOSYNE_LOCAL_RECALL", raising=False)
    spec = importlib.util.spec_from_file_location("runtime_env_experiments_opt_in", RUNTIME)
    runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime)
    facade = SimpleNamespace(engine=SimpleNamespace(), tools=SimpleNamespace(parametric=SimpleNamespace()),
                             runtime_state=SimpleNamespace(load_gate_cases=None))
    monkeypatch.setattr(runtime, "MnemosyneMcpServer", lambda **_kwargs: facade)
    monkeypatch.setattr(runtime, "HaikuGroundedProvider", lambda: SimpleNamespace(propose_environment_experiment=dict))
    monkeypatch.setattr(runtime, "secret", lambda: "s" * 32)
    monkeypatch.setattr(runtime, "configure_reader_environment", lambda: None)
    monkeypatch.setattr(runtime, "configure_retrieval", lambda _facade: None)
    parametric = ModuleType("parametric")
    parametric.LocalMemoryTrainer = lambda *args: None
    monkeypatch.setitem(sys.modules, "parametric", parametric)
    assert runtime.open_facade() is facade
    return facade.engine._learning_configuration


@pytest.mark.parametrize("value", [None, "", "0", "false", "off", "no"])
def test_environment_experiment_proposer_is_off_by_default(value, monkeypatch, tmp_path):
    if value is None:
        monkeypatch.delenv("MNEMOSYNE_ENVIRONMENT_EXPERIMENTS", raising=False)
    else:
        monkeypatch.setenv("MNEMOSYNE_ENVIRONMENT_EXPERIMENTS", value)
    configuration = _learning_configuration(monkeypatch, tmp_path)
    assert "environment_experiment_proposer" not in configuration
    # The other learners stay wired.
    assert callable(configuration["experiment_proposer"])
    assert callable(configuration["semantic_proposer"])


@pytest.mark.parametrize("value", ["1", "true", "YES", " on "])
def test_environment_experiment_proposer_is_wired_when_opted_in(value, monkeypatch, tmp_path):
    monkeypatch.setenv("MNEMOSYNE_ENVIRONMENT_EXPERIMENTS", value)
    propose = _learning_configuration(monkeypatch, tmp_path)["environment_experiment_proposer"]
    assert propose(task="example", files={"a.py": "pass"}) == {"task": "example", "files": {"a.py": "pass"}}

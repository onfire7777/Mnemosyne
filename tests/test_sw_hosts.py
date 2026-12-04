"""Host-adapter regressions: maintenance LaunchAgent, install owner, subagent recall, failure-recall debounce."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import plistlib

REPO = Path(__file__).resolve().parents[1]


def _load(relative: str, name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _host(tmp_path: Path) -> Path:
    dest = tmp_path / "mnemosyne/codex"
    dest.mkdir(parents=True)
    (dest / "reader.json").write_text('{"provider": "openrouter", "model": "haiku"}\n')
    return dest


def test_install_launchagents_renders_maintenance_agent_and_keeps_an_operator_made_one(tmp_path):
    installer = _load("integrations/codex/install.py", "install_sw_hosts")
    dest, launchd, state = _host(tmp_path), tmp_path / "LaunchAgents", tmp_path / "state"
    installer.install(dest, tmp_path / "bak1", install_launchagents_flag=True, launchd_dir=launchd, state_dir=state,
                      providers_python=tmp_path / "py")
    plist = launchd / "com.jake.mnemosyne-maintenance.plist"
    rendered = plistlib.loads(plist.read_bytes())
    assert rendered["Label"] == "com.jake.mnemosyne-maintenance"
    assert rendered["ProgramArguments"][1] == str(dest / "worker.py")
    assert rendered["StartInterval"] == 60
    assert rendered["EnvironmentVariables"]["MNEMOSYNE_HOST_STATE"] == str(state)
    assert plist.stat().st_mode & 0o777 == 0o600

    # A hand-made agent keeps its interpreter and environment; the old file is backed up.
    plist.write_bytes(plistlib.dumps({"Label": "com.jake.mnemosyne-maintenance",
                                      "ProgramArguments": ["/opt/venv/bin/python", "worker.py"],
                                      "EnvironmentVariables": {"PATH": "/opt/bin"}}))
    installer.install(dest, tmp_path / "bak2", install_launchagents_flag=True, launchd_dir=launchd, state_dir=state,
                      providers_python=tmp_path / "py")
    updated = plistlib.loads(plist.read_bytes())
    assert updated["ProgramArguments"] == ["/opt/venv/bin/python", str(dest / "worker.py")]
    assert updated["EnvironmentVariables"]["PATH"] == "/opt/bin"
    assert (tmp_path / "bak2/launchd/com.jake.mnemosyne-maintenance.plist").is_file()

    # A custom label names every rendered agent.
    installer.install(dest, tmp_path / "bak3", install_launchagents_flag=True, launchd_dir=launchd, state_dir=state,
                      providers_python=tmp_path / "py", launchd_label="alice")
    assert {"com.alice.mnemosyne-embedding.plist", "com.alice.mnemosyne-maintenance.plist"} <= {
        path.name for path in launchd.iterdir()}

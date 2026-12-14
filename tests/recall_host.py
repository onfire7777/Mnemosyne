"""Load a fresh pair of host scripts without touching a developer's installed runtime."""
import importlib.util
import sys
from pathlib import Path

import pytest


def load_script(name, file):
    source = Path(__file__).resolve().parents[1] / "integrations/codex" / file
    spec = importlib.util.spec_from_file_location(name, source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_recall_server(*, root="/nonexistent", state="/nonexistent", invoke=None, extra_agents=""):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sys, "path", sys.path.copy())
        patch.setenv("MNEMOSYNE_USER", "test-user")
        patch.setenv("MNEMOSYNE_AGENT_ID", "codex")
        patch.setenv("MNEMOSYNE_HOST_ROOT", str(root))
        patch.setenv("MNEMOSYNE_HOST_STATE", str(state))
        patch.setenv("MNEMOSYNE_HOST_AGENTS", extra_agents)
        runtime = load_script("runtime", "runtime_template.py")
        if invoke is not None:
            runtime.invoke = invoke
        patch.setitem(sys.modules, "runtime", runtime)
        return load_script("recall_server_under_test", "recall_server.py")

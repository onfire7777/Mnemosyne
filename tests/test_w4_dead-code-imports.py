from __future__ import annotations

import copy

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience.candidates import verification_requests
from mnemosyne.experience.runtime import LearningRuntime

TASK = "update the deploy script for staging"


def _runtime_with_resolved_turns() -> LearningRuntime:
    runtime = LearningRuntime(LocalMemoryEngine())
    facts = [
        "Staging deploys run through the helm chart in infra/charts.",
        "The staging database listens on port 5433.",
    ]
    for n in range(4):
        receipt = runtime.prepare_context("t", "u", f"s{n}", TASK, ["shell"])
        episode = runtime.observe_turn(
            "t", "u", f"s{n}", f"{TASK}. Note: {facts[n % 2]}", "Done.",
            receipt_ids=[receipt["receipt_id"]],
            tool_events=[{"name": "shell", "source": "tool", "verdict": True, "output": "3 passed"}],
        )
        runtime.resolve("t", episode["episode_id"])
    runtime.consolidate("t")
    return runtime


def test_consolidate_no_longer_stores_or_serves_sandbox_dream_hypotheses():
    runtime = _runtime_with_resolved_turns()
    hypotheses = runtime.writer.read("t")["policy"].get("hypotheses", {})
    assert not [key for key in hypotheses if key.startswith("dream:")]
    context = runtime.prepare_context("t", "u", "probe", TASK, ["shell"])
    assert "Sandbox replay hypothesis" not in context["_context_text"]


def test_legacy_dream_rows_are_not_served_but_real_reviews_are():
    runtime = _runtime_with_resolved_turns()
    state = runtime.writer.read("t")
    episode = next(iter(state["episodes"].values()))
    row = {"content": "Sandbox replay hypothesis: passed may relate to staging.",
           "source_cids": episode["source_cids"], "task_class": episode["task_class"],
           "user_id": "u", "conditions": [], "status": "inconclusive", "steps": []}
    hypotheses = state["policy"].setdefault("hypotheses", {})
    hypotheses["dream:x"] = {**copy.deepcopy(row), "id": "dream:x"}
    hypotheses["review:x"] = {**copy.deepcopy(row), "id": "review:x"}
    ids = {item["id"] for item in verification_requests(
        runtime, "t", "u", episode["task_class"], TASK, state=state)}
    assert "dream:x" not in ids
    assert "review:x" in ids


def test_compiler_context_recall_path_does_not_import_numpy():
    import subprocess
    import sys

    probe = (
        "import sys\n"
        "from mnemosyne.compiler_context import compile_host_sections, compile_retrieved_context\n"
        "cid = 'a' * 64\n"
        "compiled = compile_retrieved_context('Atlas status?', hits=[{'id': cid, 'kind': 'evidence',"
        " 'text': 'Atlas is green.', 'source_cids': [cid]}])\n"
        "compile_host_sections({}, {})\n"
        "assert 'Atlas is green' in str(compiled), compiled\n"
        "assert 'numpy' not in sys.modules\n"
    )
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_engines_take_self_generation_helpers_from_standing_without_workspace():
    import subprocess
    import sys

    probe = (
        "import sys\n"
        "import mnemosyne.engine, mnemosyne.sqlite_engine\n"
        "assert 'mnemosyne.workspace' not in sys.modules\n"
        "from mnemosyne import standing, workspace\n"
        "assert workspace.source_backed_summary is standing.source_backed_summary\n"
        "assert workspace.self_generation_budget_report is standing.self_generation_budget_report\n"
        "assert standing.self_generation_budget_report(current_events=2)['reason'] == 'self_generation_budget_exceeded'\n"
    )
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_stable_uuid_moved_to_ids_keeps_values_and_postgres_alias():
    import uuid

    from mnemosyne import ids, postgres_engine

    assert postgres_engine._stable_uuid is ids.stable_uuid
    assert postgres_engine._uuid_or_none is ids.uuid_or_none
    assert ids.stable_uuid("user", "alice") == str(uuid.uuid5(uuid.NAMESPACE_URL, "mnemosyne:user:alice"))
    raw = "6F9619FF-8B86-D011-B42D-00C04FC964FF"
    assert ids.stable_uuid("user", raw) == raw.lower()
    assert ids.uuid_or_none("") is None and ids.uuid_or_none("nope") is None


def test_sqlite_tools_and_experience_modules_skip_postgres_and_skills_imports(tmp_path):
    import subprocess
    import sys

    probe = (
        "import sys\n"
        "from mnemosyne.mcp_server import MnemosyneMcpServer\n"
        f"MnemosyneMcpServer(store_path={str(tmp_path / 'sq')!r}, backend='sqlite')._build_tools()\n"
        "import mnemosyne.experience.candidates, mnemosyne.experience.sleep\n"
        "loaded = [m for m in ('mnemosyne.postgres_engine', 'mnemosyne.postgres_runtime_state',"
        " 'mnemosyne.skills', 'mnemosyne.frameworks') if m in sys.modules]\n"
        "assert not loaded, loaded\n"
    )
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_cli_builds_learning_subcommands_only_when_named(tmp_path):
    import subprocess
    import sys

    from mnemosyne import cli

    lean = cli.build_parser(learning_commands=False)
    choices = next(a for a in lean._actions if a.dest == "command").choices
    assert "prepare-context" not in choices and "queue-snapshot" in choices
    full = next(a for a in cli.build_parser()._actions if a.dest == "command").choices
    assert "prepare-context" in full

    probe = (
        "import sys\n"
        "from mnemosyne.cli import main\n"
        f"main(['--store', {str(tmp_path / 'mem.json')!r}, 'queue-snapshot'])\n"
        "assert 'mnemosyne.mcp_tools' not in sys.modules\n"
    )
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    named = subprocess.run(
        [sys.executable, "-m", "mnemosyne.cli", "--store", str(tmp_path / "mem.json"), "learning-status", "--help"],
        capture_output=True, text=True,
    )
    assert named.returncode == 0 and "--tenant-id" in named.stdout, named.stderr

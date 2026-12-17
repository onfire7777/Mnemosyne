"""Learning ledger writes cost what they change, not how much history exists."""

import functools
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mnemosyne.experience import guards
from mnemosyne.experience.guards import LearningGuardError

ROOT = Path(__file__).resolve().parents[1]
GUARD_SUITES = [
    "tests/test_learning_guards.py",
    "tests/test_learning_fault_injection.py",
    "tests/test_learning_late_host_events.py",
    "tests/test_learning_defect_replay.py",
    "tests/test_mem_learning_credit.py",
    "tests/test_learning_sequences.py",
]


def _dual_validate(full, before, after, operation, *, source_lookup=None, changed=None, index=None):
    """Run incremental (cached and from scratch) and full validation; all must agree
    whenever the stored ``before`` state is itself valid, as every committed write is."""

    def outcome(state=after, **kwargs):
        try:
            full(before, state, operation, source_lookup=source_lookup, **kwargs)
        except LearningGuardError as error:
            return error
        return None

    if outcome(before, changed=None) is not None:  # audits of invalid history are full-only
        return full(before, after, operation, source_lookup=source_lookup)

    scratch = guards.changed_records(before, after)
    results = [
        outcome(changed=scratch if changed is None else changed, index=index),
        outcome(changed=scratch),
        outcome(),
    ]
    codes = [getattr(result, "code", None) for result in results]
    assert codes[0] == codes[1] == codes[2], (operation, codes)
    if results[2] is not None:
        raise results[2]


def pytest_configure(config):
    """Plugin hook used only when this module is loaded with ``-p`` by the parity test."""
    from mnemosyne.experience import writer

    dual = functools.partial(_dual_validate, guards.validate)
    guards.validate = writer.validate = dual


def test_incremental_validation_accepts_and_rejects_exactly_like_full_validation():
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider",
         "-p", "tests.test_sw_learning_ledger_perf", *GUARD_SUITES],
        cwd=ROOT, capture_output=True, text=True, timeout=900,
    )
    assert result.returncode == 0, result.stdout[-6000:] + result.stderr[-2000:]


def _episode(identifier, **fields):
    return {"id": identifier, "tenant_id": "t", "user_id": "u", "session_id": "s",
            "task_class": "chores", "status": "open", "receipt_ids": [],
            "signals": [{"kind": "tests", "value": 1.0, "weight": 0.9, "source": "ci"}],
            "prediction": 0.5, **fields}


def test_guard_work_per_write_follows_changed_rows_not_ledger_size(tmp_path, monkeypatch):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.experience.writer import LearningWriter
    from mnemosyne.sqlite_engine import SqliteEngine

    calls = []
    real_require = guards.require
    monkeypatch.setattr(guards, "require", lambda *args: (calls.append(1), real_require(*args))[1])

    def checks_for_one_write(engine, size):
        writer = LearningWriter(engine)
        writer.apply("t", "observe", lambda state: state["episodes"].update(
            {f"old-{i}": _episode(f"old-{i}") for i in range(size)}))
        calls.clear()
        writer.apply("t", "observe", lambda state: state["episodes"].update(new=_episode("new")))
        return len(calls)

    for make in (lambda name: SqliteEngine(tmp_path / name), lambda name: LocalMemoryEngine()):
        assert checks_for_one_write(make("small"), 10) == checks_for_one_write(make("large"), 2000)


def test_one_nested_edit_does_not_revisit_every_prior_episode():
    from mnemosyne.experience.store import _CowDict, _to_plain

    class Key(str):
        reads = 0

        def __hash__(self):
            Key.reads += 1
            return super().__hash__()

    original = {Key(str(i)): {"signals": []} for i in range(2048)}
    view = _CowDict(original)
    Key.reads = 0
    view["9"]["signals"].append("verified")
    view["new"] = {"signals": ["pending"]}
    assert guards.changed_records({"episodes": original}, {"episodes": view})["episodes"] == {"9", "new"}
    saved = _to_plain(view, original)
    assert Key.reads < 100
    view["9"]["signals"].clear()
    view["new"]["signals"].clear()
    assert saved["9"]["signals"] == ["verified"] and saved["new"]["signals"] == ["pending"]
    assert original["9"]["signals"] == [] and "new" not in original


def test_full_audit_still_rejects_an_unchanged_bad_row_that_incremental_skips():
    from copy import deepcopy

    from tests.fault_injection.learning import baseline, source_lookup

    before = baseline()
    before["episodes"]["episode"]["signals"][0]["source"] = "assistant"  # history that never passed X7
    after = deepcopy(before)
    after["episodes"]["new"] = _episode("new")
    guards.validate(before, after, "observe", source_lookup=source_lookup,
                    changed=guards.changed_records(before, after))
    try:
        guards.validate(before, after, "observe", source_lookup=source_lookup)
    except LearningGuardError as error:
        assert error.code == "X7"
    else:
        raise AssertionError("the full audit must recheck every stored row")


def test_unedited_compatibility_view_skips_the_baseline_walk_but_edits_still_persist(tmp_path, monkeypatch):
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.learning import LearningSystem
    from mnemosyne.runtime_state import migrate_legacy_learning
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = SqliteEngine(tmp_path)
    runtime, learning = LearningRuntime(engine), LearningSystem(engine)
    runtime.writer.apply("t", "observe", lambda state: state["episodes"].update(
        {key: _episode(key, tool_events=[]) for key in ("a", "b")}))
    walked = []
    real_check = LearningSystem._item_unmodified_from_baseline
    monkeypatch.setattr(LearningSystem, "_item_unmodified_from_baseline",
                        lambda self, *args: (walked.append(1), real_check(self, *args))[1])

    def migrate():
        walked.clear()
        migrate_legacy_learning(runtime, learning, "t")
        return len(walked)

    migrate()  # loads the view
    with monkeypatch.context() as patch:
        patch.setattr(learning, "_refresh", lambda *_: pytest.fail("rebuilt a current view"))
        assert migrate() == 0 and set(learning.trajectories) == {"a", "b"}
    runtime.writer.apply("t", "observe", lambda state: state["episodes"].update(c=_episode("c")))
    assert migrate() == 0 and "c" in learning.trajectories  # native writes still refresh the view
    learning.trajectories["a"].task = "edited by an old client"
    learning.trajectories["b"].steps.append({"name": "lint"})
    assert migrate()
    episodes = runtime.writer.read("t")["episodes"]
    assert episodes["a"]["user_text"] == "edited by an old client"
    assert episodes["b"]["tool_events"] == [{"name": "lint"}]


def test_first_tool_on_an_older_episode_survives_a_native_update(tmp_path):
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.learning import LearningSystem
    from mnemosyne.runtime_state import migrate_legacy_learning
    from mnemosyne.sqlite_engine import SqliteEngine

    with SqliteEngine(tmp_path) as engine:
        runtime, learning = LearningRuntime(engine), LearningSystem(engine)
        runtime.writer.apply("t", "observe", lambda state: state["episodes"].update(a=_episode("a")))
        migrate_legacy_learning(runtime, learning, "t")
        learning.trajectories["a"].steps.append({"name": "lint"})
        runtime.writer.apply("t", "observe", lambda state: state["episodes"]["a"].update(user_text="new"))
        migrate_legacy_learning(runtime, learning, "t")
        row = runtime.writer.read("t")["episodes"]["a"]
        assert row["tool_events"] == [{"name": "lint"}]
        assert row["user_text"] == "new"


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_another_connections_learning_writes_patch_the_cached_snapshot(tmp_path, backend):
    from uuid import uuid4

    from mnemosyne.experience.writer import LearningWriter

    if backend == "sqlite":
        from mnemosyne.sqlite_engine import SqliteEngine

        def engine():
            return SqliteEngine(tmp_path)
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN") or pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
        from mnemosyne.postgres_engine import PostgresEngine

        def engine():
            return PostgresEngine(dsn)

    tenant = f"t-{uuid4().hex}"
    here, there = LearningWriter(engine()), LearningWriter(engine())
    here.apply(tenant, "observe", lambda state: (
        state["episodes"].update({f"e{i}": _episode(f"e{i}") for i in range(50)}),
        state["defects"].update(gone={"id": "gone"})))
    cached = here.read(tenant)["episodes"]._origin
    there.apply(tenant, "observe", lambda state: (
        state["episodes"].update(e1={**state["episodes"]["e1"], "user_text": "edited elsewhere"},
                                 new=_episode("new")),
        backend == "sqlite" and state["defects"].pop("gone")))  # the Postgres app role cannot delete here
    patched = here.read(tenant)
    assert patched["episodes"]["e1"]["user_text"] == "edited elsewhere"
    assert "new" in patched["episodes"] and ("gone" in patched["defects"]) == (backend == "postgres")
    assert dict.get(patched["episodes"], "e2") is cached["e2"]  # patched, not reloaded
    here.apply(tenant, "observe", lambda state: state["episodes"].update(last=_episode("last")))
    reader = LearningWriter(engine())
    latest = here.store.history(tenant)[-1]
    assert there.store.history(tenant, target="last") == [latest]
    assert reader.store.history(tenant, audit_id=latest["id"]) == [latest]
    fresh = reader.read(tenant)
    assert {name: dict(rows) for name, rows in here.read(tenant).items()} == {
        name: dict(rows) for name, rows in fresh.items()}


def test_outcome_ceilings_carry_across_a_foreign_write_only_when_outcomes_were_added():
    from copy import deepcopy

    from tests.fault_injection.learning import baseline

    old = baseline()
    bounds = guards._outcome_bounds(old["episodes"].values(), old["receipts"])
    index = {"episodes": old["episodes"], "receipts": old["receipts"], "bounds": bounds}
    added = {**old, "episodes": {**old["episodes"], "more": {
        **deepcopy(old["episodes"]["episode"]), "id": "more", "receipt_ids": [], "reward": -1.0, "rpe": -2.0}}}
    assert guards._carried_bounds(added, index) == guards._outcome_bounds(
        added["episodes"].values(), added["receipts"])
    rewritten = {**old, "episodes": {"episode": deepcopy(old["episodes"]["episode"])}}
    assert guards._carried_bounds(rewritten, index) is None  # a resolved outcome may have changed


@pytest.fixture
def ledger(engine):
    from uuid import uuid4
    from mnemosyne.experience.writer import LearningWriter

    return LearningWriter(engine), f"copies-{uuid4()}"


@pytest.mark.parametrize("copy_row", [
    dict, lambda row: row | {}, lambda row: {} | row, lambda row: row.copy(),
    lambda row: {"signals": list(reversed(row["signals"]))},
    lambda row: {"signals": row["signals"] + []},
    lambda row: {"signals": [] + row["signals"]},
    lambda row: {"signals": row["signals"] * 1},
    lambda row: {"signals": 1 * row["signals"]},
], ids=["dict", "union", "reverse-union", "copy", "reverse", "append", "prepend", "repeat", "left-repeat"])
def test_ordinary_copies_never_expose_cached_learning_rows(ledger, copy_row):
    writer, tenant = ledger
    writer.apply(tenant, "observe", lambda rows: rows["episodes"].update(a=_episode("a", tenant_id=tenant)))
    view = writer.read(tenant)["episodes"]["a"]
    snapshot = copy_row(view)
    snapshot["signals"][0]["value"] = -1.0
    assert view["signals"][0]["value"] == -1.0  # shallow copies share this reader's children
    assert writer.read(tenant)["episodes"]["a"]["signals"][0]["value"] == 1.0


def test_local_failed_audit_leaves_the_previous_learning_state(monkeypatch):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.experience.writer import LearningWriter

    engine = LocalMemoryEngine()
    writer = LearningWriter(engine)
    writer.apply("t", "observe", lambda rows: rows["episodes"].update(a=_episode("a")))
    prior = writer.read("t")
    history = list(engine.audit_log)

    def unavailable(*args, **kwargs):
        raise OSError("audit unavailable")

    monkeypatch.setattr(engine, "_audit", unavailable)
    with pytest.raises(OSError, match="audit unavailable"):
        writer.apply("t", "observe", lambda rows: rows["episodes"].update(b=_episode("b")))
    assert writer.read("t") == prior
    assert engine.audit_log == history


def test_ledger_write_owns_nested_inputs_and_keeps_batch_order(ledger):
    writer, tenant = ledger
    supplied = {key: _episode(key, tenant_id=tenant) for key in ("later", "early", "middle", "last")}
    writer.apply(tenant, "observe", lambda rows: rows["episodes"].update(supplied))
    supplied["early"]["signals"][0]["source"] = "changed after validation"
    stored = writer.read(tenant)["episodes"]
    assert stored["early"]["signals"][0]["source"] == "ci"
    assert list(stored) == list(supplied)

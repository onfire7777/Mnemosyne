"""Regression tests for the perf-leftovers sweep (hot-path work that must not change results)."""

import sqlite3
import time

import pytest

from mnemosyne.experience.runtime import LearningRuntime
from mnemosyne.models import Evidence


def _sqlite_fact(tmp_path):
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = SqliteEngine(tmp_path / "sqlite")
    engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="note",
        content="The Zephyr launch code is cobalt.", access_policy={"tenant": "t"}))
    return engine


def test_deferred_receipt_does_not_wait_on_a_foreign_write_lock(tmp_path):
    engine = _sqlite_fact(tmp_path)
    runtime = LearningRuntime(engine)
    runtime.prepare_context("t", "u", "warm", "Zephyr launch code", task_type="lookup")
    other = sqlite3.connect(engine._tenant_db_path("t"), timeout=0, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        served = runtime.prepare_context("t", "u", "s", "Zephyr launch code",
                                         task_type="lookup", defer_writes=True)
        assert time.monotonic() - started < 1.0
        assert served["receipt_id"] not in runtime.writer.read("t")["receipts"]
    finally:
        other.execute("ROLLBACK")
        other.close()
    runtime.flush_pending_writes()
    stored = runtime.writer.read("t")["receipts"][served["receipt_id"]]
    assert stored["session_id"] == "s"
    assert stored["context_delivery"] == served["context_delivery"]
    # The default keeps today's blocking write: the receipt exists on return.
    blocking = runtime.prepare_context("t", "u", "s2", "Zephyr launch code", task_type="lookup")
    assert blocking["receipt_id"] in runtime.writer.read("t")["receipts"]
    engine.close()


def test_recall_server_does_not_rerun_busy_errors_in_local_mode(monkeypatch):
    import importlib.util
    import sys
    import types
    from pathlib import Path

    stub = types.ModuleType("runtime")
    stub.AGENT, stub.ROOT, stub.STATE = "codex", Path("/nonexistent"), Path("/nonexistent")
    stub.configure_retrieval = stub.open_facade = None

    def busy(*_args):
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise error

    stub.invoke = busy
    monkeypatch.setitem(sys.modules, "runtime", stub)
    path = Path(__file__).resolve().parents[1] / "integrations/codex/recall_server.py"
    spec = importlib.util.spec_from_file_location("recall_server_busy_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    reruns = []
    monkeypatch.setattr(module, "local_invoke", lambda *args: reruns.append(args) or {})
    with pytest.raises(sqlite3.OperationalError):
        module.recall(object(), "search", {}, "s", "codex")
    assert reruns == []


def test_source_change_log_prune_keeps_the_readable_window(tmp_path):
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = SqliteEngine(tmp_path / "sqlite")
    for index in range(20):
        engine.append_evidence(Evidence(
            tenant_id="t", user_id="u", actor="user", source_type="note",
            content=f"Note number {index} about the garden.", access_policy={"tenant": "t"}))
    current = engine.mental_model_source_revision("t")
    inside = engine.mental_model_source_changes("t", "main", current - 5)
    assert engine.prune_source_changes("t", keep=8, batch=3) > 0
    conn = engine._connect("t")
    oldest = conn.execute("SELECT MIN(revision) FROM memory_source_changes WHERE tenant_id='t'").fetchone()[0]
    assert oldest >= current - 8
    assert engine.mental_model_source_changes("t", "main", current - 5) == inside
    assert engine.mental_model_source_changes("t", "main", current - 12) == [("*", "*", "*")]
    assert engine.prune_source_changes("t", keep=8) == 0
    engine.close()

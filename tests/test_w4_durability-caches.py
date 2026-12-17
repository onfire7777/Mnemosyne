"""Wave-4 durability and cache regressions."""

import sqlite3

from mnemosyne.sqlite_engine import SqliteEngine
from mnemosyne.sqlite_schema import configure_connection


def test_sqlite_engine_connection_truncates_wal_on_reset(tmp_path):
    engine = SqliteEngine(tmp_path / "store")
    try:
        assert engine._connect("t").execute("PRAGMA journal_size_limit").fetchone()[0] == 0
    finally:
        engine.close()


def test_forgotten_bytes_do_not_survive_in_the_wal_tail_after_a_held_snapshot(tmp_path):
    path = tmp_path / "t.db"
    writer = sqlite3.connect(path, isolation_level=None)
    configure_connection(writer)
    writer.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM t").fetchone()  # pins a snapshot, so the WAL grows past it
    for i in range(1500):
        writer.execute("INSERT INTO t (body) VALUES (?)", ("x" * 3000 + str(i),))
    writer.execute("INSERT INTO t (body) VALUES ('ZEBRA-SECRET-MARKER')")
    writer.execute("DELETE FROM t WHERE body = 'ZEBRA-SECRET-MARKER'")
    reader.execute("COMMIT")
    reader.close()
    for i in range(1200):  # cycle the WAL: autocheckpoint resets it and the limit truncates the stale tail
        writer.execute("INSERT INTO t (body) VALUES (?)", ("y" * 3000 + str(i),))
    wal = (tmp_path / "t.db-wal").read_bytes()
    writer.close()
    assert b"ZEBRA-SECRET-MARKER" not in wal


def _claude_hook(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "claude_hook_w4", Path(__file__).resolve().parents[1] / "integrations/claude_code/hook.py")
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    monkeypatch.setattr(hook, "STATE", tmp_path / "claude")
    monkeypatch.setattr(hook, "warm_read", lambda tool, arguments, timeout: {"_context_text": "x"})
    return hook


def _age(path, seconds):
    import os
    import time

    os.utime(path, (time.time() - seconds, time.time() - seconds))


def test_claude_recover_replays_failed_turns_once_and_collects_finished_queues(tmp_path, monkeypatch):
    import json

    hook = _claude_hook(tmp_path, monkeypatch)
    observed, fail = [], {"first"}

    def runtime(tool, arguments, timeout):
        if arguments["user_text"] in fail:
            raise RuntimeError("observe_turn failed (exit 1)")
        observed.append((arguments["session_id"], arguments["user_text"], arguments["assistant_text"]))
        return {}

    monkeypatch.setattr(hook, "runtime", runtime)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("")
    hook.on_prompt({"prompt": "first", "transcript_path": str(transcript)}, "claude-s")
    hook.on_prompt({"prompt": "second", "transcript_path": str(transcript)}, "claude-s")
    first = json.loads(hook.state_path("claude-s").read_text())[0]
    transcript.write_text(json.dumps({"type": "assistant", "timestamp": first["submitted_at"],
                                      "message": {"content": [{"type": "text", "text": "reply one"}]}}) + "\n")
    try:
        hook.on_stop({"transcript_path": str(transcript), "last_assistant_message": "reply two"}, "claude-s")
    except RuntimeError:
        pass
    assert observed == [("claude-s", "second", "reply two")]
    path = hook.state_path("claude-s")
    hook.recover()  # a fresh queue file may belong to an active session
    assert len(observed) == 1
    fail.clear()
    _age(path, 700)
    hook.recover()
    hook.recover()
    assert observed[1:] == [("claude-s", "first", "reply one")]
    assert json.loads(path.read_text()) == []
    _age(path, 90000)
    hook.recover()
    assert not path.exists() and not path.with_suffix(".lock").exists()


def test_claude_recover_waits_for_an_idle_transcript_before_replaying_the_last_turn(tmp_path, monkeypatch):
    import json

    hook = _claude_hook(tmp_path, monkeypatch)
    observed = []
    monkeypatch.setattr(hook, "runtime", lambda tool, arguments, timeout: observed.append(arguments) or {})
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("")
    hook.on_prompt({"prompt": "question", "transcript_path": str(transcript)}, "claude-s")
    turn = json.loads(hook.state_path("claude-s").read_text())[0]
    transcript.write_text(json.dumps({"type": "assistant", "timestamp": turn["submitted_at"],
                                      "message": {"content": [{"type": "text", "text": "partial"}]}}) + "\n")
    _age(hook.state_path("claude-s"), 700)  # Stop never came
    hook.recover()
    assert observed == []  # the transcript is still being written
    _age(transcript, 2000)
    hook.recover()
    assert [row["observation_id"] for row in observed] == ["claude:" + turn["turn"]]


def test_runtime_state_publishes_through_one_fixed_private_temp_name(tmp_path, monkeypatch):
    import os

    from mnemosyne.runtime_state import RuntimeState

    state = RuntimeState(tmp_path / "db.runtime.json")
    replaced, real_replace = [], os.replace

    def replace(source, destination):
        replaced.append((source, os.stat(source).st_mode & 0o777))
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", replace)
    state.save()
    state.save()
    assert {str(source) for source, _ in replaced} == {str(tmp_path / "db.runtime.json.tmp")}
    assert all(mode == 0o600 for _, mode in replaced)
    assert sorted(item.name for item in tmp_path.iterdir()) == ["db.runtime.json", "db.runtime.json.lock"]


def test_passage_sidecar_save_sweeps_only_stale_temp_copies(tmp_path):
    from mnemosyne.passages import _save_passage_sidecar

    class Index:
        def to_bytes(self):
            return b"index"

    sidecar = tmp_path / ".passage_bm25_abc.mnpb"
    stale, fresh = (tmp_path / f"{sidecar.name}.{pid}.1.tmp" for pid in (11, 12))
    stale.write_text("old copy")
    fresh.write_text("a concurrent writer")
    _age(stale, 120)
    _save_passage_sidecar(sidecar, 1, Index())
    assert sidecar.exists() and fresh.exists() and not stale.exists()


def test_residue_cleanup_counts_and_removes_stale_temp_copies(tmp_path):
    from mnemosyne.residue import residue_cleanup
    from mnemosyne.runtime_state import RuntimeState

    engine = SqliteEngine(tmp_path / "store")
    state = RuntimeState(tmp_path / "db.runtime.json")
    state.save()
    leftovers = [tmp_path / "db.runtime.jsonhr78feat", tmp_path / "db.runtime.json.tmp",
                 tmp_path / "store" / ".passage_bm25_6bed8b7f6e8eb6eb.mnpb.123.456.tmp"]
    for item in leftovers:
        item.write_text("forgotten text")
        _age(item, 120)
    fresh = tmp_path / "db.runtime.jsonabcd1234"
    fresh.write_text("a save in progress")
    try:
        dry = residue_cleanup(engine, state)
        assert dry["counts"]["stale_temp_files"] == 3 and all(item.exists() for item in leftovers)
        applied = residue_cleanup(engine, state, apply=True)
        assert applied["ok"] and not any(item.exists() for item in leftovers)
        assert fresh.exists() and (tmp_path / "db.runtime.json").exists() and (tmp_path / "db.runtime.json.lock").exists()
    finally:
        engine.close()


def _hermes():
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.hosts.hermes import HermesAdapter

    runtime = LearningRuntime(LocalMemoryEngine())
    return runtime, HermesAdapter(runtime, tenant_id="t", user_id="u")


def test_hermes_late_or_mismatched_prefetch_is_never_credited(monkeypatch):
    from mnemosyne.hosts import hermes

    runtime, adapter = _hermes()
    adapter.initialize("s")
    monkeypatch.setattr(hermes, "_PREFETCH_DEADLINE_S", -1.0)  # every prefetch arrives after the host gave up
    assert adapter.prefetch("compute value") == ""
    late = adapter.sync_turn("compute value", "done")
    assert runtime.episode("t", late["episode_id"])["receipt_ids"] == []
    monkeypatch.setattr(hermes, "_PREFETCH_DEADLINE_S", 6.0)
    adapter.prefetch("first question")
    assert adapter._pending["s"]
    other = adapter.sync_turn("second question", "done")  # interrupted turn, then a prompt that skipped prefetch
    assert runtime.episode("t", other["episode_id"])["receipt_ids"] == []
    adapter.shutdown()


def test_hermes_subagent_gets_memory_without_a_pending_receipt():
    from mnemosyne.models import Evidence

    runtime, adapter = _hermes()
    runtime.engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="note",
                                            content="The compute value is 42.", access_policy={"tenant": "t"}))
    adapter.initialize("s", agent_context="subagent")
    assert "42" in adapter.prefetch("what is the compute value")
    assert adapter._pending == {}
    adapter.shutdown()


def test_prefetch_keeps_no_copy_of_forgotten_memory():
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.models import Evidence
    from mnemosyne.prefetch import AnticipatoryPrefetcher, PrefetchCandidate

    engine = LocalMemoryEngine()
    cid = engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat",
                                          content="My dentist is Dr. Alvarez.", access_policy={"tenant": "t"}))
    prefetcher = AnticipatoryPrefetcher(engine)
    [result] = prefetcher.prefetch("t", [PrefetchCandidate("who is my dentist", 0.9, "likely next query")])
    assert result.executed and result.retrieval.hits
    engine.forget("t", cid)
    assert vars(prefetcher).keys() == {"engine", "gate"}  # nothing retained between calls


def test_query_embedding_waiter_shares_the_owner_failure_without_caching_it():
    from threading import Event

    import pytest

    from mnemosyne.hosts.query_embedding import ScopedQueryEmbeddingProvider

    calls = []
    started, waiting = Event(), Event()

    class DownEmbedder:
        query_prefix = "q: "

        @property
        def timeout_seconds(self):
            waiting.set()  # A reader has joined the running call with its own deadline.
            return 5

        def embed_sensitive(self, text):
            calls.append(text)
            started.set()
            assert waiting.wait(5)
            raise TimeoutError("provider timed out")

    provider = ScopedQueryEmbeddingProvider(DownEmbedder())
    try:
        provider.prefetch_query("who is my dentist")
        assert started.wait(5)
        for attempts in (1, 2):
            with pytest.raises(TimeoutError, match="provider timed out"):
                provider.embed_query("who is my dentist")
            assert calls == ["q: who is my dentist"] * attempts
    finally:
        provider.close()

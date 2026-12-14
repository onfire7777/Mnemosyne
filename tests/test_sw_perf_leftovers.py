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


@pytest.mark.parametrize("withdraw", ["forget", "retire_evidence"])
def test_deferred_receipt_requires_a_live_source_at_commit(tmp_path, monkeypatch, withdraw):
    engine = _sqlite_fact(tmp_path)
    runtime = LearningRuntime(engine)
    queued = []
    monkeypatch.setattr(runtime.writer, "apply_deferred",
                        lambda tenant, operation, mutation: queued.append((tenant, operation, mutation)))
    served = runtime.prepare_context("t", "u", "s", "Zephyr launch code",
                                     task_type="lookup", defer_writes=True)
    (tenant, operation, mutation), = queued
    cid = next(hit["id"] for hit in served["hits"])
    getattr(engine, withdraw)("t", cid)
    runtime.writer.apply(tenant, operation, mutation)  # the background writer runs late
    assert served["receipt_id"] not in runtime.writer.read("t")["receipts"]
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


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_capture_reads_do_not_grow_with_unrelated_facts(tmp_path, monkeypatch, backend):
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.memory_formation import project_direct_user_memory
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = LocalMemoryEngine() if backend == "local" else SqliteEngine(tmp_path / "store")
    seeded = 0

    def capture(text, session="s"):
        cid = engine.append_evidence(Evidence(
            tenant_id="t", user_id="u", actor="user", source_type="chat", content=text,
            session_id=session, trust_tier=1, access_policy={"tenant": "t", "allow_principals": ["u"]}))
        return project_direct_user_memory(engine, "t", cid)

    def seed(total):
        nonlocal seeded
        while seeded < total:
            capture(f"I like tea number {seeded}.", session=f"seed-{seeded}")
            seeded += 1

    def reads(text):
        rows, exports = [], []
        batch, export = engine.knowledge_source_batch, engine.export_tenant
        monkeypatch.setattr(engine, "knowledge_source_batch",
                            lambda *a, **kw: rows.append(len(found := batch(*a, **kw))) or found)
        monkeypatch.setattr(engine, "export_tenant", lambda *a, **kw: exports.append(1) or export(*a, **kw))
        capture(text, session=f"probe-{seeded}")
        monkeypatch.undo()
        assert exports == []
        return len(rows), sum(rows)

    seed(10)
    small = reads("Sounds good, thanks."), reads("I like coffee.")
    seed(60)
    assert (reads("Sounds good, thanks."), reads("I like cocoa.")) == small
    engine.close()


def test_recapture_on_a_branch_copy_keeps_retired_rows_retained(tmp_path):
    from mnemosyne.memory_formation import project_direct_user_memory
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = SqliteEngine(tmp_path / "store")
    cid = engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="chat", content="I like green tea.",
        trust_tier=1, access_policy={"tenant": "t", "allow_principals": ["u"]}))
    assert project_direct_user_memory(engine, "t", cid)["created_count"] > 0
    engine.branch("b", tenant_id="t")

    def branch_assertions():
        return sorted(row["id"] for row in engine.export_tenant("t")["assertions"] if row["branch"] == "b")

    copied = branch_assertions()
    # The copy has a new id: only the status-agnostic citing read can find it.
    assert project_direct_user_memory(engine, "t", cid, branch="b")["assertion_ids"] == copied
    with engine._lock:
        engine._connect("t").execute("UPDATE assertions SET status = 'retracted' WHERE branch = 'b'")
        engine._connect("t").commit()
    project_direct_user_memory(engine, "t", cid, branch="b")
    assert branch_assertions() == copied
    engine.close()


def test_local_lexical_search_owns_its_bm25_stats_and_forget_purges_them(monkeypatch):
    from mnemosyne import text
    from mnemosyne.engine import LocalMemoryEngine

    engine = LocalMemoryEngine()
    cids = [engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="note",
        content=f"The garden plot {index} grows tomatoes.", access_policy={"tenant": "t"}))
        for index in range(5)]
    filt = {"tenant_id": "t", "branch": "main"}
    first = [(hit.id, hit.score) for hit in engine.lexical_search("tomatoes garden", 5, filt)]
    assert engine._bm25_stats_cache
    text._bm25_doc_stats.cache_clear()
    calls = []
    real = text.tokenize
    monkeypatch.setattr(text, "tokenize", lambda value: calls.append(value) or real(value))
    assert [(hit.id, hit.score) for hit in engine.lexical_search("tomatoes garden", 5, filt)] == first
    # Only the query is tokenized: documents come from the engine's own text-keyed stats.
    assert calls == ["tomatoes garden"]
    monkeypatch.undo()
    engine.forget("t", cids[0])
    assert not any("plot 0" in key for key in engine._bm25_stats_cache.counts)


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_prompt_observations_reach_past_the_newest_100_and_recheck_custody(tmp_path, monkeypatch, backend):
    from datetime import UTC, datetime, timedelta

    from mnemosyne.answering import AnswerReadContext
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.observations import Observation, ProofQuote
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = LocalMemoryEngine() if backend == "local" else SqliteEngine(tmp_path / "store")
    start = datetime(2026, 1, 1, tzinfo=UTC)
    cids = []
    for index in range(150):
        topic = "violin lessons" if index == 0 else f"errand {index}"
        quote = f"The {topic} happen on day {index}."
        cid = engine.append_evidence(Evidence(
            tenant_id="t", user_id="u", actor="user", source_type="conversation", content=quote,
            access_policy={"tenant": "t"}))
        cids.append(cid)
        engine.observation_upsert("t", observation=Observation(
            tenant_id="t", user_id="u", subject="schedule", topic=topic, content=quote, branch="main",
            proof_quotes=[ProofQuote(cid=cid, quote=quote, start=0, end=len(quote))],
            source_evidence_cids=[cid], independent_source_count=1, standing=0.85,
            created_at=start + timedelta(hours=index), updated_at=start + timedelta(hours=index)))
    ctx = AnswerReadContext(tenant_id="t", user_id="u", role="reader")

    def served():
        found, _ = MemoryTools._read_synthesized_context(engine, ctx, "When are the violin lessons?")
        return [row["topic"] for row in found]

    assert "violin lessons" in served()  # the oldest of 150 observations
    lists, gets = [], []
    listing, getting = engine.observation_list, engine.observation_get
    monkeypatch.setattr(engine, "observation_list", lambda *a, **kw: lists.append(1) or listing(*a, **kw))
    monkeypatch.setattr(engine, "observation_get", lambda *a, **kw: gets.append(1) or getting(*a, **kw))
    assert "violin lessons" in served()
    assert lists == [] and len(gets) <= 6  # warm: no listing, custody only on served rows
    engine.forget("t", cids[0])
    assert "violin lessons" not in served()
    engine.close()


def test_observation_context_cache_keeps_a_bounded_number_of_readers():
    from mnemosyne.answering import _OBSERVATION_CACHE_KEYS, AnswerReadContext, cached_active_observations
    from mnemosyne.engine import LocalMemoryEngine

    engine = LocalMemoryEngine()
    for index in range(_OBSERVATION_CACHE_KEYS + 5):
        ctx = AnswerReadContext(tenant_id="t", user_id=f"u{index}", role="reader")
        cached_active_observations(engine, "t", "main", ctx.user_id, ctx.to_filter())
    assert len(engine._observation_context_cache) == _OBSERVATION_CACHE_KEYS


def test_identifier_parts_are_indexed_and_the_fts_prefilter_still_matches_the_full_scan(tmp_path, monkeypatch):
    import mnemosyne.sqlite_engine as sqlite_engine
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.text import tokenize

    assert tokenize("API_PORT=8443") == ["api_port", "api", "port", "8443"]
    assert tokenize("10_000 v1.2.3") == ["10_000", "v1.2.3"]  # letterless and dotted tokens stay whole
    monkeypatch.setattr(sqlite_engine, "_FTS5_BYPASS_THRESHOLD", 1)
    local, sqlite = LocalMemoryEngine(), sqlite_engine.SqliteEngine(tmp_path / "store")
    texts = ["Set API_PORT=8443 for the staging api.", "The max_pool_size is 20 connections."]
    texts += [f"Grocery note {index}: buy apples and bread." for index in range(10)]
    for content in texts:
        for engine in (local, sqlite):
            engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="note",
                                            content=content, access_policy={"tenant": "t"}))
    prefiltered = []
    real = sqlite._fts_candidate_cids_clauses
    monkeypatch.setattr(sqlite, "_fts_candidate_cids_clauses",
                        lambda *a: prefiltered.append(1) or real(*a))
    filt = {"tenant_id": "t", "branch": "main"}
    for query in ["port", "staging api port", "api_port", "pool size", "max_pool_size"]:
        want = [(hit.id, round(hit.score, 9)) for hit in local.lexical_search(query, 5, filt)]
        assert want and [(hit.id, round(hit.score, 9)) for hit in sqlite.lexical_search(query, 5, filt)] == want
    assert len(prefiltered) == 5
    sqlite.close()


def test_stores_indexed_with_underscores_as_token_chars_are_reindexed_on_open(tmp_path):
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = SqliteEngine(tmp_path / "store")
    engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="note",
                                    content="Set API_PORT=8443.", access_policy={"tenant": "t"}))
    conn = engine._connect("t")
    with engine._lock, conn:  # rebuild the index the way older releases created it
        conn.execute("DROP TABLE evidence_fts")
        conn.execute("CREATE VIRTUAL TABLE evidence_fts USING fts5(cid UNINDEXED, tenant_id UNINDEXED, "
                     "branch UNINDEXED, content, tokenize = \"unicode61 tokenchars '_'\")")
        conn.execute("INSERT INTO evidence_fts(rowid, cid, tenant_id, branch, content) "
                     "SELECT rowid, cid, tenant_id, branch, content FROM evidence")
        conn.execute("DELETE FROM meta WHERE key = 'schema_fast_stamp'")
    assert conn.execute("SELECT count(*) FROM evidence_fts WHERE evidence_fts MATCH 'port'").fetchone()[0] == 0
    engine.close()
    reopened = SqliteEngine(tmp_path / "store")
    conn = reopened._connect("t")
    assert "tokenchars" not in conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'evidence_fts'").fetchone()[0]
    assert conn.execute("SELECT count(*) FROM evidence_fts WHERE evidence_fts MATCH 'port'").fetchone()[0] == 1
    reopened.close()

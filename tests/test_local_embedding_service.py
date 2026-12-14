"""Unit & AF_UNIX integration tests for embedding_service.py, UnixSocketEmbeddingProvider, and media_embedding.py."""
from __future__ import annotations

from dataclasses import replace
import importlib.util
import json
import os
from pathlib import Path
import socket
import sqlite3
import stat
import sys
import tempfile
import threading
import urllib.request

import pytest

from mnemosyne.hosts.query_embedding import (
    UnixSocketEmbeddingProvider,
    VectorSpaceMismatchError,
    inspect_store_vector_space,
    local_embedding_provider_from_env,
)
from mnemosyne.knowledge_pages import KnowledgePage
from mnemosyne.models import Assertion, Evidence, Preference
from mnemosyne.observations import Observation
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import seed_assertion, seed_evidence

SERVICE_PATH = Path(__file__).resolve().parents[1] / "integrations/codex/embedding_service.py"
MEDIA_PATH = Path(__file__).resolve().parents[1] / "integrations/codex/media_embedding.py"


@pytest.fixture(autouse=True)
def _isolate_mnemosyne_env():
    saved = {k: v for k, v in os.environ.items() if k.startswith("MNEMOSYNE_")}
    for key in tuple(saved):
        os.environ.pop(key, None)
    try:
        yield
    finally:
        for key in tuple(os.environ):
            if key.startswith("MNEMOSYNE_"):
                os.environ.pop(key, None)
        os.environ.update(saved)


def _load_embedding_service():
    spec = importlib.util.spec_from_file_location("embedding_service_under_test", SERVICE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_discover_and_resolve_local_model_priority_and_presets(tmp_path, monkeypatch):
    emb = _load_embedding_service()
    hub = tmp_path / "hf_hub"
    hub.mkdir()
    monkeypatch.delenv("MNEMOSYNE_LOCAL_EMBEDDING_MODEL", raising=False)

    # Empty cache falls back to BAAI/bge-small-en-v1.5 (384-d).
    assert emb.discover_cached_local_models(hub) == []
    resolved_empty = emb.resolve_local_model(hf_hub_dir=hub)
    assert resolved_empty["model"] == "BAAI/bge-small-en-v1.5"
    assert resolved_empty["dims"] == 384

    # Cached BAAI/bge-small-en-v1.5 is discovered.
    (hub / "models--BAAI--bge-small-en-v1.5/snapshots/abc").mkdir(parents=True)
    assert emb.discover_cached_local_models(hub) == ["BAAI/bge-small-en-v1.5"]
    assert emb.resolve_local_model(hf_hub_dir=hub)["model"] == "BAAI/bge-small-en-v1.5"

    # Explicit Qwen/Qwen3-Embedding-0.6B MRL-1024 and MRL-512 stay supported.
    qwen = emb.resolve_local_model("Qwen/Qwen3-Embedding-0.6B", 512, hf_hub_dir=hub)
    assert qwen["model"] == "Qwen/Qwen3-Embedding-0.6B"
    assert qwen["dims"] == 512
    assert "Instruct:" in qwen["query_prefix"]

    # Priority order when Qwen3-0.6B is also cached.
    (hub / "models--Qwen--Qwen3-Embedding-0.6B/snapshots/def").mkdir(parents=True)
    assert emb.discover_cached_local_models(hub) == [
        "Qwen/Qwen3-Embedding-0.6B",
        "BAAI/bge-small-en-v1.5",
    ]

    with pytest.raises(ValueError, match="out of range"):
        emb.resolve_local_model("BAAI/bge-small-en-v1.5", 1024, hf_hub_dir=hub)
    with pytest.raises(ValueError, match="out of range"):
        emb.resolve_local_model("BAAI/bge-small-en-v1.5", 0, hf_hub_dir=hub)


def test_handle_rpc_request_contracts_and_error_privacy():
    emb = _load_embedding_service()
    backend = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384, query_prefix="Q: ")

    health = emb.handle_rpc_request(backend, {"op": "health"})
    assert health["status"] == "ok"
    assert health["model"] == "BAAI/bge-small-en-v1.5"
    assert health["dimensions"] == 384
    assert health["vector_space_id"] == "BAAI/bge-small-en-v1.5@384"

    single = emb.handle_rpc_request(backend, {"op": "embed", "input": "hello world", "model": "BAAI/bge-small-en-v1.5", "dimensions": 384})
    assert len(single["embedding"]) == 384

    batch = emb.handle_rpc_request(backend, {"op": "embed", "input": ["a", "b"], "dimensions": 384})
    assert len(batch["data"]) == 2
    assert [row["index"] for row in batch["data"]] == [0, 1]

    secret = "TOP_SECRET_USER_TEXT_12345"
    for bad_req in (
        "not a dict",
        {"op": "delete"},
        {"op": "embed", "input": ""},
        {"op": "embed", "input": []},
        {"op": "embed", "input": ["ok", ""]},
        {"op": "embed", "input": ["x"] * (emb.MAX_BATCH + 1)},
        {"op": "embed", "input": secret, "model": "Qwen/Qwen3-Embedding-0.6B"},
        {"op": "embed", "input": secret, "dimensions": True},
        {"op": "embed", "input": secret, "dimensions": 128},
        {"op": "embed", "input": secret, "dimensions": 999},
    ):
        reply = emb.handle_rpc_request(backend, bad_req)
        assert "error" in reply
        assert secret not in json.dumps(reply)

    assert emb.handle_rpc_request(backend, {"op": "embed", "input": "x", "dimensions": True}) == {
        "error": "invalid_dimensions"
    }
    assert emb.handle_rpc_request(backend, {"op": "embed", "input": "x", "dimensions": 0}) == {
        "error": "invalid_dimensions"
    }
    assert emb.handle_rpc_request(backend, {"op": "embed", "input": "x", "dimensions": 128}) == {
        "error": "vector_space_mismatch"
    }
    assert emb.handle_rpc_request(backend, {"op": "embed", "input": "x", "dimensions": 768}) == {
        "error": "vector_space_mismatch"
    }


def test_unix_socket_server_provider_roundtrip_and_zero_egress(monkeypatch):
    emb = _load_embedding_service()
    backend = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384, query_prefix="Represent: ")

    def _forbid_network(*args, **kwargs):
        raise AssertionError("External network egress is forbidden in local embedding mode")

    monkeypatch.setattr(socket, "getaddrinfo", _forbid_network)
    monkeypatch.setattr(urllib.request, "urlopen", _forbid_network)

    with tempfile.TemporaryDirectory(dir="/tmp", prefix="mn-emb-") as tmp_dir:
        sock_dir = Path(tmp_dir) / "state"
        sock_path = sock_dir / "embedding.sock"
        server = emb.EmbeddingUnixServer(sock_path, backend)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            assert stat.S_IMODE(sock_dir.stat().st_mode) == 0o700
            assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600

            monkeypatch.setenv("MNEMOSYNE_EMBEDDING_SOCKET", str(sock_path))
            monkeypatch.setenv("MNEMOSYNE_EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5")
            monkeypatch.setenv("MNEMOSYNE_EMBEDDING_DIMS", "384")
            monkeypatch.setenv("MNEMOSYNE_EMBEDDING_QUERY_PREFIX", "Represent: ")
            monkeypatch.setenv("MNEMOSYNE_LOCAL_EMBEDDING_TIMEOUT", "2.5")

            provider = local_embedding_provider_from_env()
            assert provider.socket_path == str(sock_path)
            assert provider.timeout_seconds == 2.5

            health = provider.health()
            assert health["model"] == "BAAI/bge-small-en-v1.5"
            assert health["dimensions"] == 384

            v1 = provider.embed("private note")
            v2 = provider.embed_sensitive("private note")
            assert len(v1) == 384
            assert v1 == v2

            # embed_query prefix idempotency.
            assert provider.embed_query("query") == provider.embed_query("Represent: query")

            # embed_many chunks across max_batch.
            chunked = replace(provider, max_batch=2, timeout_seconds=1.5)
            many = chunked.embed_many(["one", "two", "three", "four", "five"])
            assert len(many) == 5 and all(len(v) == 384 for v in many)

            # Fail-closed vector-space mismatch on model, dims < daemon, and dims > daemon.
            wrong_model = replace(provider, model="Qwen/Qwen3-Embedding-0.6B")
            with pytest.raises(VectorSpaceMismatchError):
                wrong_model.health()
            with pytest.raises(VectorSpaceMismatchError):
                wrong_model.embed("hello")

            for bad_dims in (128, 768):
                wrong_dims = replace(provider, dims=bad_dims)
                with pytest.raises(VectorSpaceMismatchError):
                    wrong_dims.health()
                with pytest.raises(VectorSpaceMismatchError):
                    wrong_dims.embed("hello")
                with pytest.raises(VectorSpaceMismatchError):
                    wrong_dims.embed_query("hello")
                with pytest.raises(VectorSpaceMismatchError):
                    wrong_dims.embed_many(["hello"])

            # Empty query validation must run before query_prefix is prepended.
            with pytest.raises(ValueError, match="non-empty"):
                provider.embed_query("")
            with pytest.raises(ValueError, match="non-empty"):
                provider.embed_query_sensitive("")
        finally:
            server.shutdown()
            server.server_close()

    with pytest.raises(ValueError, match="loopback"):
        emb._start_loopback_http(backend, host="0.0.0.0", port=0)


def test_embedding_unix_server_concurrent_burst_no_connection_refused():
    from concurrent.futures import ThreadPoolExecutor

    emb = _load_embedding_service()
    assert emb.EmbeddingUnixServer.request_queue_size >= 128
    backend = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384, query_prefix="Represent: ")

    with tempfile.TemporaryDirectory(dir="/tmp", prefix="mn-burst-") as tmp_dir:
        sock_path = Path(tmp_dir) / "embedding.sock"
        server = emb.EmbeddingUnixServer(sock_path, backend)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            provider = UnixSocketEmbeddingProvider(
                socket_path=str(sock_path),
                model="BAAI/bge-small-en-v1.5",
                dims=384,
                query_prefix="Represent: ",
                timeout_seconds=5.0,
            )

            def _task(idx: int):
                if idx % 2 == 0:
                    return provider.embed_query(f"query-{idx}")
                return provider.embed_many([f"doc-{idx}-a", f"doc-{idx}-b"])[0]

            with ThreadPoolExecutor(max_workers=12) as pool:
                results = list(pool.map(_task, range(24)))
            assert len(results) == 24
            assert all(len(vec) == 384 for vec in results)
        finally:
            server.shutdown()
            server.server_close()


def test_from_env_validation(monkeypatch, tmp_path):
    monkeypatch.setenv("MNEMOSYNE_HOST_STATE", str(tmp_path))
    monkeypatch.delenv("MNEMOSYNE_EMBEDDING_SOCKET", raising=False)
    monkeypatch.delenv("MNEMOSYNE_EMBEDDING_MODEL", raising=False)
    monkeypatch.delenv("MNEMOSYNE_EMBEDDING_DIMS", raising=False)
    monkeypatch.delenv("MNEMOSYNE_LOCAL_EMBEDDING_TIMEOUT", raising=False)
    monkeypatch.delenv("MNEMOSYNE_EMBEDDING_QUERY_PREFIX", raising=False)

    p = UnixSocketEmbeddingProvider.from_env()
    assert p.socket_path == str(tmp_path / "embedding.sock")
    assert p.model == "BAAI/bge-small-en-v1.5"
    assert p.dims == 384
    assert p.timeout_seconds == 5.0

    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_MODEL", "Qwen/Qwen3-Embedding-0.6B")
    assert UnixSocketEmbeddingProvider.from_env().dims == 1024
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_MODEL", "google/embeddinggemma-300m")
    assert UnixSocketEmbeddingProvider.from_env().dims == 768
    monkeypatch.delenv("MNEMOSYNE_EMBEDDING_MODEL", raising=False)

    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_DIMS", "-5")
    with pytest.raises(ValueError, match="positive integer"):
        UnixSocketEmbeddingProvider.from_env()
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_DIMS", "384")

    monkeypatch.setenv("MNEMOSYNE_LOCAL_EMBEDDING_TIMEOUT", "nan")
    with pytest.raises(ValueError, match="positive finite float"):
        UnixSocketEmbeddingProvider.from_env()


def test_migration_withholds_derived_text_before_calling_a_provider(tmp_path):
    from tests.test_retrieval_index_repairs import _indirect_targets

    engine = SqliteEngine(tmp_path / "store")
    try:
        _indirect_targets(engine, "t")
        good = seed_evidence(engine, "t", "u", "Open note")
        targets = _load_embedding_service()._collect_reembed_targets(engine, "t")
        assert [(group, row["id"]) for group, rows in targets.items() for row in rows] == [("evidence", good)]
    finally:
        engine.close()


def test_migration_partitions_sensitive_sources_and_rejects_unsupported_provider(tmp_path):
    emb = _load_embedding_service()
    engine = SqliteEngine(tmp_path / "store")
    public, private = [], []

    class Provider:
        def embed_many(self, texts):
            public.extend(texts)
            return [[1., 0.] for _ in texts]

    try:
        cid = seed_evidence(engine, "t", "u", "Private note", access_policy={"data_class": "health"})
        seed_evidence(engine, "t", "u", "Public note")
        engine.upsert_assertion(Assertion("t", "The appointment", "is", "tomorrow",
                                          status="active", source_evidence_cids=[cid], user_id="u"))
        provider = Provider()
        options = dict(model="test", dims=2, confirm_reembed=True)
        with pytest.raises(ValueError, match="sensitive"):
            emb.reembed_store(engine, "t", provider, **options)
        assert not public and not engine.get_evidence("t", cid).embedding
        provider.embed_sensitive = lambda text: private.append(text) or [0., 1.]
        emb.reembed_store(engine, "t", provider, **options)
        assert public == ["Public note"]
        assert private == ["Private note", "The appointment is tomorrow"]
    finally:
        engine.close()


def test_managed_page_migration_uses_authorized_claims(tmp_path):
    from mnemosyne.knowledge_maintenance import SCHEMA

    emb = _load_embedding_service()
    engine = SqliteEngine(tmp_path / "store")
    try:
        cid = seed_evidence(engine, "tenant", "user", "Atlas runs on Linux.")
        for page_id, allowed in (("allowed", True), ("withheld", False)):
            engine.knowledge_page_create("tenant", KnowledgePage(
                tenant_id="tenant", user_id="user", page_id=page_id,
                title="Atlas", path=page_id, content_markdown="## Generated index with citations",
                source_evidence_cids=[cid],
                maintenance={"schema": SCHEMA, "claims": [{
                    "subject": "Atlas", "predicate": "runs_on", "object": "Linux",
                    "embedding_allowed": allowed,
                }]},
            ))
        targets = emb._collect_reembed_targets(engine, "tenant", "ALL")["knowledge_pages"]
        assert [(row["id"], row["text"]) for row in targets] == [("allowed", "Atlas\nAtlas runs on Linux")]
    finally:
        engine.close()


def test_reembed_store_multibranch_wal_backup_and_phase1_rollback(tmp_path):
    emb = _load_embedding_service()
    engine = SqliteEngine(tmp_path / "store")
    try:
        old_vec = [1.0, 0.0, 0.0, 0.0]
        # Seed main branch across all 5 tables + excluded rows.
        cid_main = seed_evidence(
            engine, "t1", "u1", "Main branch memory text",
            embedding=old_vec, branch="main",
        )
        seed_evidence(
            engine, "t1", "u1", "Excluded tool output",
            actor="tool", source_type="learning_tool_result", branch="main",
        )
        a_id = engine.upsert_assertion(
            Assertion(
                tenant_id="t1",
                user_id="u1",
                subject="Mnemosyne",
                predicate="uses",
                object="bge-small",
                status="active",
                branch="main",
            ),
            branch="main",
        )
        engine.set_assertion_embedding("t1", a_id, old_vec, "main", only_if_missing=False)
        o_id = engine.observation_upsert(
            "t1",
            Observation(
                observation_id="obs-1",
                tenant_id="t1",
                user_id="u1",
                subject="Mnemosyne",
                topic="embedding",
                content="Local socket daemon",
                source_evidence_cids=[cid_main],
                proof_quotes=[{"cid": cid_main, "quote": "Main branch memory text"}],
                branch="main",
            ),
            branch="main",
        )
        engine.set_observation_embedding("t1", o_id, old_vec, "main", only_if_missing=False)
        targets = emb._collect_reembed_targets(engine, "t1", "main")
        observation = next(row for row in targets["observations"] if row["id"] == o_id)
        assert observation["text"] == "Local socket daemon"

        p_id = engine.add_preference(
            Preference(
                id="pref-1",
                tenant_id="t1",
                user_id="u1",
                category="runtime",
                statement="Prefer zero-egress local embeddings",
            )
        )
        engine.set_preference_embedding("t1", p_id, old_vec, only_if_missing=False)
        kp_id = engine.knowledge_page_create(
            "t1",
            KnowledgePage(
                page_id="kp-1",
                tenant_id="t1",
                user_id="u1",
                path="embeddings/local",
                title="Embeddings",
                content_markdown="Local MPS FP16",
                source_evidence_cids=[cid_main],
                branch="main",
            ),
            branch="main",
        )
        engine.set_knowledge_page_embedding("t1", kp_id, old_vec, "main", only_if_missing=False)
        # Seed a second branch ('gbrain-history') with 4-d embedding.
        engine.branch("gbrain-history", frm="main", tenant_id="t1")
        cid_gb = engine.append_evidence(
            Evidence(
                tenant_id="t1",
                user_id="u1",
                actor="import",
                source_type="gbrain_fact",
                content="Historical branch memory",
                embedding=old_vec,
                branch="gbrain-history",
            ),
            branch="gbrain-history",
        )
        conn = engine._connect("t1")
        with conn:
            conn.execute(
                "INSERT INTO embedding_cache (tenant_id, cache_key, model_id, embedding, dims, sensitivity, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("t1", "k1", "old", b"x", 4, 0, "2026-01-01T00:00:00Z"),
            )

        backend = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384)

        # Must refuse without confirm_reembed=True.
        with pytest.raises(ValueError, match="confirm_reembed"):
            emb.reembed_store(engine, "t1", backend, model="BAAI/bge-small-en-v1.5", dims=384)

        # Dry run across ALL branches reports counts without mutating.
        dry = emb.reembed_store(
            engine, "t1", backend, model="BAAI/bge-small-en-v1.5", dims=384, branch="ALL", dry_run=True
        )
        assert dry["planned_counts"] == {
            "evidence": 3,
            "assertions": 2,
            "observations": 1,
            "preferences": 1,
            "knowledge_pages": 1,
        }
        assert set(dry["branches"]) == {"gbrain-history", "main"}
        assert len(engine.get_evidence("t1", cid_main, "main").embedding) == 4

        # Phase-1 failure leaves store 100% untouched.
        class FailingProvider:
            def embed_many(self, texts):
                raise RuntimeError("boom during phase 1")

        with pytest.raises(RuntimeError, match="boom"):
            emb.reembed_store(
                engine,
                "t1",
                FailingProvider(),
                model="BAAI/bge-small-en-v1.5",
                dims=384,
                branch="ALL",
                confirm_reembed=True,
            )
        assert len(engine.get_evidence("t1", cid_main, "main").embedding) == 4
        assert len(engine.get_evidence("t1", cid_gb, "gbrain-history").embedding) == 4

        # Successful ALL-branch re-embed creates WAL-safe backup and updates every branch/table.
        backup_file = tmp_path / "backups/t1.db"
        res = emb.reembed_store(
            engine,
            "t1",
            backend,
            model="BAAI/bge-small-en-v1.5",
            dims=384,
            branch="ALL",
            confirm_reembed=True,
            backup_path=backup_file,
        )
        assert res["after_space"]["dimensions"] == [384]
        assert res["after_space"]["mixed"] is False
        assert res["embedded_counts"]["preferences"] == 1  # tenant-wide processed once
        assert res["embedded_counts"]["evidence"] == 3
        assert res["embedded_counts"]["assertions"] == 2
        assert res["source_content_verified"] is True

        # Verify backup captured pre-reembed 4-d data cleanly as a standalone SQLite DB.
        assert backup_file.exists()
        assert stat.S_IMODE(backup_file.stat().st_mode) == 0o600
        with sqlite3.connect(backup_file) as bak_conn:
            cnt = bak_conn.execute("SELECT COUNT(*) FROM evidence WHERE tenant_id = 't1'").fetchone()[0]
            assert cnt >= 3

        assert len(engine.get_evidence("t1", cid_main, "main").embedding) == 384
        assert len(engine.get_evidence("t1", cid_gb, "gbrain-history").embedding) == 384
        assert inspect_store_vector_space(engine, "t1", branch="gbrain-history")["dimensions"] == [384]
        assert conn.execute("SELECT COUNT(*) FROM embedding_cache WHERE tenant_id = 't1'").fetchone()[0] == 0
        assert a_id and o_id and p_id and kp_id
    finally:
        engine.close()


def test_render_retrieval_config_clears_stale_env_and_works_with_adapters(tmp_path, monkeypatch):
    emb = _load_embedding_service()
    rendered = emb.render_retrieval_config(
        mode="local",
        model="BAAI/bge-small-en-v1.5",
        dims=384,
        root=tmp_path,
        state=tmp_path / "state",
    )
    cfg_path = tmp_path / "retrieval_config.py"
    cfg_path.write_text(rendered, encoding="utf-8")

    spec = importlib.util.spec_from_file_location("rendered_local_cfg", cfg_path)
    cfg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cfg)

    provider = cfg.embedding_provider()
    assert isinstance(provider, UnixSocketEmbeddingProvider)
    assert provider.dims == 384

    # Seed stale OpenRouter env vars and confirm configure_environment() removes them cleanly.
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_URL", "https://openrouter.ai/api/v1/embeddings")
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_API_KEY", "sk-stale")
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_CACHE_PATH", "/tmp/old.sqlite")
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_CACHE_SCOPE", "old-scope")
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_EXTRA_BODY_JSON", "{}")
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_MODEL_REVISION", "rev1")

    cfg.configure_environment()
    assert os.environ["MNEMOSYNE_EMBEDDING_PROVIDER"] == "local"
    assert os.environ["MNEMOSYNE_EMBEDDING_DIMS"] == "384"
    assert os.environ["MNEMOSYNE_EMBEDDING_MODEL"] == "BAAI/bge-small-en-v1.5"
    for stale in (
        "MNEMOSYNE_EMBEDDING_URL",
        "MNEMOSYNE_EMBEDDING_API_KEY",
        "MNEMOSYNE_EMBEDDING_CACHE_PATH",
        "MNEMOSYNE_EMBEDDING_CACHE_SCOPE",
        "MNEMOSYNE_EMBEDDING_EXTRA_BODY_JSON",
        "MNEMOSYNE_EMBEDDING_MODEL_REVISION",
    ):
        assert stale not in os.environ

    from mnemosyne.retrieval import retrieval_adapters_from_env
    adapters = retrieval_adapters_from_env()
    assert adapters.embedding.dims == 384


def test_media_embedding_uses_retrieval_config_provider(tmp_path, monkeypatch):
    # Write a fake retrieval_config.py beside a copied media_embedding.py in tmp_path.
    codex_dir = tmp_path / "codex"
    codex_dir.mkdir()
    (codex_dir / "retrieval_config.py").write_text(
        "class _Fake:\n"
        "    def embed_sensitive(self, text):\n"
        "        return [0.25] * 4\n"
        "def embedding_provider():\n"
        "    return _Fake()\n",
        encoding="utf-8",
    )
    media_copy = codex_dir / "media_embedding.py"
    media_copy.write_text(MEDIA_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    asset = tmp_path / "note.txt"
    asset.write_text("diagram caption", encoding="utf-8")

    monkeypatch.syspath_prepend(str(codex_dir))
    saved_rc = sys.modules.pop("retrieval_config", None)
    try:
        spec = importlib.util.spec_from_file_location("media_embedding_under_test", media_copy)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        out = mod.embed_media_request({"media_type": "text/plain", "metadata": {"caption": "cap"}}, asset)
        assert out == {"embedding": [0.25, 0.25, 0.25, 0.25]}
    finally:
        sys.modules.pop("retrieval_config", None)
        if saved_rc is not None:
            sys.modules["retrieval_config"] = saved_rc


def test_offline_reembedding_rolls_back_all_branches_and_cache_on_readback_failure(tmp_path, monkeypatch):
    emb = _load_embedding_service()
    engine = SqliteEngine(tmp_path / "store")
    try:
        old = [1.0, 0.0]
        engine.branch("draft", tenant_id="tenant")
        items = [(branch, engine.append_evidence(Evidence(tenant_id="tenant", user_id="user", actor="user",
                  source_type="chat", branch=branch, content="Evidence for " + branch, embedding=old), branch=branch))
                 for branch in ("main", "draft")]
        conn = engine._connect("tenant")
        with conn:
            conn.execute("INSERT INTO embedding_cache (tenant_id,cache_key,model_id,embedding,dims,sensitivity,created_at)"
                         " VALUES ('tenant','cache','old',X'00',2,0,'2026-01-01T00:00:00Z')")
        backend = emb.DeterministicTestBackend("new", 4)
        def interrupt(*args):
            assert all(len(engine.get_evidence("tenant", cid, branch).embedding) == 4 for branch, cid in items)
            assert conn.execute("SELECT count(*) FROM embedding_cache").fetchone()[0] == 0
            raise RuntimeError("interrupted readback")
        with monkeypatch.context() as patch:
            patch.setattr(emb, "_verify_sqlite_table_dims", interrupt)
            with pytest.raises(RuntimeError, match="interrupted readback"):
                emb.reembed_store(engine, "tenant", backend, model="new", dims=4, branch="ALL", confirm_reembed=True)
        assert not conn.in_transaction
        assert all(engine.get_evidence("tenant", cid, branch).embedding == old for branch, cid in items)
        assert conn.execute("SELECT count(*) FROM embedding_cache").fetchone()[0] == 1
        result = emb.reembed_store(engine, "tenant", backend, model="new", dims=4, branch="ALL", confirm_reembed=True)
        assert result["after_space"]["dimensions"] == [4]
    finally:
        engine.close()

def test_sqlite_branch_preserves_packed_assertion_vector(tmp_path):
    engine = SqliteEngine(tmp_path / "store")
    try:
        aid = seed_assertion(engine, "t", "release", "uses", "local embedding", user_id="u")
        assert engine.set_assertion_embedding("t", aid, [0.0, 1.0], "main")
        engine.branch("fork", tenant_id="t")
        rows = dict(engine._connect("t").execute(
            "SELECT branch, embedding FROM assertions WHERE tenant_id = ?", ("t",)
        ))
        assert rows["main"] and rows["fork"] == rows["main"]
    finally:
        engine.close()

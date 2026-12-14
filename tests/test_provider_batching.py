"""Lane B3: batch embedding client + consolidation embedder batching parity.

The batch paths are transport optimizations only — every test here pins the
invariant that batched embedding returns vectors identical to (and in the same
order as) sequential per-item ``embed`` calls.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from hashlib import sha256
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from mnemosyne.consolidation import (
    DEFAULT_EMBED_BATCH_SIZE,
    ConsolidationWorker,
    _embed_batch_size,
    embed_texts_batched,
)
from mnemosyne.models import Evidence
from mnemosyne.retrieval import (
    _HTTP_EMBEDDING_CACHE,
    _HTTP_EMBEDDING_CACHE_LOCK,
    HashingEmbeddingProvider,
    HttpEmbeddingProvider,
)
from mnemosyne.text import hashing_embedding


def _raw_vector(text: str) -> list[float]:
    """Deterministic non-zero per-text vector, shared by both server routes."""
    return [float(b) + 1.0 for b in sha256(text.encode("utf-8")).digest()[:4]]


class _EmbedHandler(BaseHTTPRequestHandler):
    """Stub of services/embedding/app.py `handle_embed`: string input returns
    the compact ``{"embedding": [...]}`` shape, list input returns the
    OpenAI-style ``{"data": [{"index": i, "embedding": [...]}]}`` shape."""

    def do_POST(self) -> None:  # noqa: N802 - stdlib callback name.
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        raw = payload.get("input")
        self.server.requests.append(raw)  # type: ignore[attr-defined]
        if isinstance(raw, list):
            if not self.server.batch_enabled:  # type: ignore[attr-defined]
                self._send(
                    int(self.server.batch_error_status),  # type: ignore[attr-defined]
                    {"error": "list input not supported"},
                )
                return
            data = [
                {"object": "embedding", "index": i, "embedding": _raw_vector(text)}
                for i, text in enumerate(raw)
            ]
            if self.server.reverse_batch_order:  # type: ignore[attr-defined]
                data = list(reversed(data))
            self._send(200, {"object": "list", "data": data})
            return
        self._send(200, {"embedding": _raw_vector(raw)})

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:  # keep test output quiet
        return


@pytest.fixture
def embed_server() -> Iterator[ThreadingHTTPServer]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _EmbedHandler)
    server.batch_enabled = True  # type: ignore[attr-defined]
    server.batch_error_status = 400  # type: ignore[attr-defined]
    server.reverse_batch_order = False  # type: ignore[attr-defined]
    server.requests = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _provider(
    server: ThreadingHTTPServer,
    dims: int = 4,
    *,
    cache_size: int = 0,
    model: str | None = None,
    model_revision: str | None = None,
    cache_path: str | None = None,
    cache_ttl_seconds: float = 86400.0,
    cache_scope: str = "default",
) -> HttpEmbeddingProvider:
    return HttpEmbeddingProvider(
        url=f"http://127.0.0.1:{server.server_address[1]}/embed",
        dims=dims,
        cache_size=cache_size,
        model=model,
        model_revision=model_revision,
        cache_path=cache_path,
        cache_ttl_seconds=cache_ttl_seconds,
        cache_scope=cache_scope,
    )


def _clear_http_embedding_cache() -> None:
    with _HTTP_EMBEDDING_CACHE_LOCK:
        _HTTP_EMBEDDING_CACHE.clear()


def test_embed_many_matches_sequential_in_one_batch_request(embed_server: ThreadingHTTPServer) -> None:
    provider = _provider(embed_server)
    texts = ["alpha", "beta", "gamma", "delta"]
    sequential = [provider.embed(text) for text in texts]
    embed_server.requests.clear()
    batched = provider.embed_many(texts)
    assert batched == sequential
    assert embed_server.requests == [texts]


def test_embed_many_restores_order_from_index_fields(embed_server: ThreadingHTTPServer) -> None:
    embed_server.reverse_batch_order = True
    provider = _provider(embed_server)
    texts = ["one", "two", "three"]
    assert provider.embed_many(texts) == [provider.embed(text) for text in texts]


def test_embed_many_falls_back_sequentially_without_batch_route(embed_server: ThreadingHTTPServer) -> None:
    provider = _provider(embed_server)
    texts = ["alpha", "beta", "gamma"]
    expected = [provider.embed(text) for text in texts]
    embed_server.batch_enabled = False
    embed_server.requests.clear()
    assert provider.embed_many(texts) == expected
    # One rejected batch probe, then one single-item request per text, in order.
    assert embed_server.requests == [texts, *texts]


def test_embed_many_does_not_mask_server_failures(embed_server: ThreadingHTTPServer) -> None:
    embed_server.batch_enabled = False
    embed_server.batch_error_status = 500
    provider = _provider(embed_server)
    with pytest.raises(ValueError, match="HTTP 500"):
        provider.embed_many(["alpha", "beta"])


def test_embed_many_single_and_empty_inputs(embed_server: ThreadingHTTPServer) -> None:
    provider = _provider(embed_server)
    assert provider.embed_many([]) == []
    assert embed_server.requests == []
    assert provider.embed_many(["solo"]) == [provider.embed("solo")]
    # Single-item batches take the single-input route (no list payloads sent).
    assert all(isinstance(request, str) for request in embed_server.requests)


def test_http_embedding_cache_reuses_warm_items_inside_batch(embed_server: ThreadingHTTPServer) -> None:
    uncached = _provider(embed_server, cache_size=0)
    texts = ["warm", "cold", "warm", "second"]
    expected = [uncached.embed(text) for text in texts]

    provider = _provider(embed_server, cache_size=8, model_revision="sha256:cache-a")
    assert provider.embed("warm") == expected[0]
    embed_server.requests.clear()

    assert provider.embed_many(texts) == expected
    assert embed_server.requests == [["cold", "second"]]


def test_http_embedding_cache_key_includes_model_revision(embed_server: ThreadingHTTPServer) -> None:
    rev_a = _provider(embed_server, cache_size=8, model="embed-model", model_revision="sha256:a")
    rev_b = _provider(embed_server, cache_size=8, model="embed-model", model_revision="sha256:b")

    first = rev_a.embed("stable")
    embed_server.requests.clear()

    assert rev_a.embed("stable") == first
    assert embed_server.requests == []
    assert rev_b.embed("stable") == first
    assert embed_server.requests == ["stable"]


def test_http_embedding_cache_size_zero_disables_reuse(embed_server: ThreadingHTTPServer) -> None:
    provider = _provider(embed_server, cache_size=0)

    assert provider.embed("repeat") == provider.embed("repeat")
    assert embed_server.requests == ["repeat", "repeat"]
    embed_server.requests.clear()

    provider.embed_many(["repeat", "other"])
    assert embed_server.requests == [["repeat", "other"]]


def test_http_embedding_durable_cache_survives_provider_instances(
    embed_server: ThreadingHTTPServer,
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "embedding-cache.sqlite"
    first = _provider(
        embed_server,
        cache_size=8,
        cache_path=str(cache_path),
        cache_scope="tenant-a",
        model_revision="sha256:durable-a",
    )
    expected = first.embed("durable")
    _clear_http_embedding_cache()
    embed_server.requests.clear()

    second = _provider(
        embed_server,
        cache_size=8,
        cache_path=str(cache_path),
        cache_scope="tenant-a",
        model_revision="sha256:durable-a",
    )
    assert second.embed("durable") == expected
    assert embed_server.requests == []
    assert second.cache_report()["durable_entries"] == 1


def test_http_embedding_durable_cache_is_scoped(
    embed_server: ThreadingHTTPServer,
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "embedding-cache.sqlite"
    _provider(
        embed_server,
        cache_size=8,
        cache_path=str(cache_path),
        cache_scope="tenant-a",
        model_revision="sha256:scope-a",
    ).embed("same text")
    _clear_http_embedding_cache()
    embed_server.requests.clear()

    scoped_b = _provider(
        embed_server,
        cache_size=8,
        cache_path=str(cache_path),
        cache_scope="tenant-b",
        model_revision="sha256:scope-a",
    )
    scoped_b.embed("same text")
    assert embed_server.requests == ["same text"]


def test_http_embedding_durable_cache_honors_ttl(
    embed_server: ThreadingHTTPServer,
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "embedding-cache.sqlite"
    provider = _provider(
        embed_server,
        cache_size=8,
        cache_path=str(cache_path),
        cache_scope="tenant-ttl",
        cache_ttl_seconds=1.0,
        model_revision="sha256:ttl-a",
    )
    provider.embed("expires")
    with sqlite3.connect(cache_path) as conn:
        conn.execute("UPDATE http_embedding_cache SET created_at = created_at - 5")
    _clear_http_embedding_cache()
    embed_server.requests.clear()

    provider.embed("expires")
    assert embed_server.requests == ["expires"]


def test_http_embedding_durable_cache_skips_secret_like_text(
    embed_server: ThreadingHTTPServer,
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "embedding-cache.sqlite"
    secret_text = "token " + "ghp_" + "abcdefghijklmnopqrstuvwxyz123456"
    provider = _provider(
        embed_server,
        cache_size=8,
        cache_path=str(cache_path),
        cache_scope="tenant-secret",
        model_revision="sha256:secret-a",
    )
    provider.embed(secret_text)
    provider.embed(secret_text)
    assert embed_server.requests == [secret_text] * 2
    _clear_http_embedding_cache()
    embed_server.requests.clear()

    provider.embed(secret_text)
    assert embed_server.requests == [secret_text]
    with sqlite3.connect(cache_path) as conn:
        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'http_embedding_cache'"
        ).fetchone()
        row = conn.execute("SELECT COUNT(*) FROM http_embedding_cache").fetchone() if table else (0,)
    assert row == (0,)


def test_http_embedding_cache_report_does_not_create_durable_file(
    embed_server: ThreadingHTTPServer,
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "missing-cache.sqlite"
    provider = _provider(
        embed_server,
        cache_size=8,
        cache_path=str(cache_path),
        cache_scope="tenant-report",
    )

    assert provider.cache_report()["durable_entries"] == 0
    assert not cache_path.exists()


def test_hashing_provider_embed_many_matches_per_item() -> None:
    provider = HashingEmbeddingProvider(dims=16)
    texts = ["alpha", "beta", "gamma"]
    assert provider.embed_many(texts) == [hashing_embedding(text, dims=16) for text in texts]


class _RecordingBatchProvider:
    def __init__(self, dims: int = 8):
        self.dims = dims
        self.chunk_sizes: list[int] = []

    def embed(self, text: str) -> list[float]:
        return hashing_embedding(text, dims=self.dims)

    def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.chunk_sizes.append(len(texts))
        return [self.embed(text) for text in texts]


def test_embed_texts_batched_chunks_by_env_and_preserves_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MNEMOSYNE_EMBED_BATCH_SIZE", "3")
    provider = _RecordingBatchProvider()
    texts = [f"text {i}" for i in range(8)]
    vectors = embed_texts_batched(provider, texts)
    assert vectors == [hashing_embedding(text, dims=8) for text in texts]
    assert provider.chunk_sizes == [3, 3, 2]


def test_embed_texts_batched_uses_per_item_embed_without_batch_capability() -> None:
    provider = SimpleNamespace(embed=lambda text: hashing_embedding(text, dims=8))
    texts = ["a", "b", "c"]
    assert embed_texts_batched(provider, texts, batch_size=2) == [
        hashing_embedding(text, dims=8) for text in texts
    ]


def test_embed_batch_size_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MNEMOSYNE_EMBED_BATCH_SIZE", raising=False)
    assert _embed_batch_size() == DEFAULT_EMBED_BATCH_SIZE
    monkeypatch.setenv("MNEMOSYNE_EMBED_BATCH_SIZE", "5")
    assert _embed_batch_size() == 5
    monkeypatch.setenv("MNEMOSYNE_EMBED_BATCH_SIZE", "not-a-number")
    assert _embed_batch_size() == DEFAULT_EMBED_BATCH_SIZE
    monkeypatch.setenv("MNEMOSYNE_EMBED_BATCH_SIZE", "-2")
    assert _embed_batch_size() == DEFAULT_EMBED_BATCH_SIZE


class _StubEmbedEngine:
    """Just enough engine surface for ConsolidationWorker._embed_evidence."""

    def __init__(self, dims: int):
        self.adapters = SimpleNamespace(embedding=HashingEmbeddingProvider(dims=dims))
        self.calls: list[tuple[str, list[float]]] = []

    def set_evidence_embedding(
        self,
        tenant_id: str,
        cid: str,
        vector: list[float],
        *,
        branch: str,
        actor: str,
        source: str,
        space: str | None = None,
    ) -> bool:
        self.calls.append((cid, list(vector)))
        return True


def _evidence(index: int, **overrides: Any) -> Evidence:
    fields: dict[str, Any] = {
        "tenant_id": "tenant-batch",
        "user_id": "user-batch",
        "actor": "user",
        "source_type": "note",
        "content": f"evidence content {index}",
        "cid": f"cid-{index}",
    }
    fields.update(overrides)
    return Evidence(**fields)


def test_embedder_pass_batched_vectors_match_per_item_hashing(monkeypatch: pytest.MonkeyPatch) -> None:
    # Chunk size below the item count forces multiple chunks through the seam.
    monkeypatch.setenv("MNEMOSYNE_EMBED_BATCH_SIZE", "2")
    dims = 32
    engine = _StubEmbedEngine(dims=dims)
    worker = ConsolidationWorker(engine, gate_cases=[])
    pending = [_evidence(i) for i in range(5)]
    evidence = [
        *pending,
        _evidence(97, embedding=[1.0] * dims),  # already embedded: untouched
        _evidence(98, cid=None),  # no cid: skipped entirely
    ]
    result = worker._embed_evidence("tenant-batch", "main", evidence)
    assert result["backend_supported"] is True
    assert result["embedded"] == 5
    assert result["already_embedded"] == 1
    assert result["embedded_cids"] == [item.cid for item in pending]
    # Engine writes happen in evidence order with the canonical per-item vectors.
    assert engine.calls == [
        (item.cid, hashing_embedding(item.content, dims=dims)) for item in pending
    ]
    for item in pending:
        assert item.embedding == hashing_embedding(item.content, dims=dims)


@pytest.mark.parametrize("provider_kind", ["hashing", "shared-output"])
def test_missing_vectors_are_independently_mutable_and_preserve_holes(provider_kind):
    from mnemosyne.retrieval_maintenance import embed_missing

    expected = hashing_embedding("orchard", dims=8)
    shared = expected.copy()
    provider = (HashingEmbeddingProvider(dims=8) if provider_kind == "hashing" else
                SimpleNamespace(embed_many=lambda texts: [shared] * len(texts)))
    items = [("orchard", "public"), ("never embed", "none"), ("orchard", "public")]
    first, blocked, last = embed_missing(provider, items)
    assert blocked is None and first == last == expected
    first[0] += 10
    assert last == shared == expected
    assert embed_missing(provider, items)[0] == expected


def test_hashing_consolidation_keeps_private_sources_out_of_cache_and_respects_opt_out():
    from mnemosyne.text import _hashing_embedding_cached

    engine = _StubEmbedEngine(dims=32)
    private = _evidence(1, sensitivity=2)
    blocked = _evidence(2, access_policy={"embed_ok": False})
    derived = _evidence(3, metadata={"source_evidence_cids": [blocked.cid]})
    engine.get_evidence = lambda tenant, cid, branch: blocked if cid == blocked.cid else None
    _hashing_embedding_cached.cache_clear()
    result = ConsolidationWorker(engine, gate_cases=[])._embed_evidence(
        "tenant-batch", "main", [private, blocked, derived],
    )
    assert _hashing_embedding_cached.cache_info().currsize == 0
    assert engine.calls == [(private.cid, hashing_embedding(private.content, dims=32))]
    assert result["embedded_cids"] == [private.cid]
    assert blocked.embedding is None and derived.embedding is None


@pytest.mark.parametrize("provider_kind", ["one-at-a-time", "batch-iterator"])
def test_reused_provider_buffer_cannot_change_previous_vectors(provider_kind, monkeypatch):
    from mnemosyne.retrieval_maintenance import embed_missing, fill_embeddings

    monkeypatch.setenv("MNEMOSYNE_EMBED_BATCH_SIZE", "2")
    buffer = [0.0, 1.0]

    def embed(text):
        buffer[0] = float(text)
        return buffer

    provider = SimpleNamespace(embed=embed)
    if provider_kind == "batch-iterator":
        provider.embed_many = lambda texts: map(embed, texts)
    texts = ["1", "2", "3"]
    expected = [[1.0, 1.0], [2.0, 1.0], [3.0, 1.0]]
    items = [(text, "public") for text in texts]
    ranked = [None] * len(items)
    fill_embeddings(provider, ranked, ((i, text, part) for i, (text, part) in enumerate(items)))
    returned = embed_missing(provider, items)
    stored = embed_texts_batched(provider, texts)
    buffer[0] = -1.0
    assert ranked == returned == stored == expected


@pytest.mark.parametrize("store", ["local", "sqlite"])
def test_consolidation_keeps_a_concurrent_vector_in_another_space(tmp_path, store):
    from dataclasses import replace
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.sqlite_engine import SqliteEngine

    with (LocalMemoryEngine() if store == "local" else SqliteEngine(tmp_path)) as engine:
        engine.adapters = replace(engine.adapters, embedding=HashingEmbeddingProvider(dims=32))
        item = _evidence(1)
        cid = engine.append_evidence(item)
        snapshot = engine.get_evidence(item.tenant_id, cid)
        assert snapshot.embedding is None
        current = [0.0, 1.0] * 16
        assert engine.set_evidence_embedding(item.tenant_id, cid, current, space="adopted-model")
        result = ConsolidationWorker(engine, gate_cases=[])._embed_evidence(item.tenant_id, "main", [snapshot])
        saved = engine.get_evidence(item.tenant_id, cid)
        assert saved.embedding == current and saved.metadata["embedding_space"] == "adopted-model"
        assert snapshot.embedding is None and not result["embedded_cids"]


def test_cold_duplicates_pay_once_and_never_alias(embed_server, tmp_path):
    provider = _provider(embed_server, cache_size=20, cache_path=str(tmp_path / "batch.db"), cache_scope="pay-once")
    embed_server.reverse_batch_order = True
    texts = ["copper", "bronze", "bronze", "copper", "silver"]
    expected = _provider(embed_server).embed_many(texts)
    embed_server.requests.clear()
    got = provider.embed_many(texts)
    assert got == expected
    assert embed_server.requests == [["copper", "bronze", "silver"]]
    got[0][0] += 100
    assert got[3] == expected[3]
    assert provider.embed_many(texts) == expected
    _clear_http_embedding_cache()
    assert provider.embed_many(texts) == expected
    assert len(embed_server.requests) == 1


def test_batch_reopen_uses_one_cache_read_and_one_write_transaction(embed_server, tmp_path):
    from mnemosyne.retrieval import _http_embedding_disk_cache_connect

    provider = _provider(embed_server, cache_size=300, cache_path=str(tmp_path / "batch.db"), cache_scope="batch-io")
    conn = _http_embedding_disk_cache_connect(provider)
    sql = []
    conn.set_trace_callback(lambda s: sql.append(s.split()[0].upper()))
    try:
        texts = [f"paper planet {i}" for i in range(180)]
        expected = provider.embed_many(texts)
        assert len(expected) == len(texts) and provider.cache_report()["durable_entries"] == len(texts)
        assert sql.count("COMMIT") == 1
        _clear_http_embedding_cache()
        sql.clear()
        assert provider.embed_many(texts) == expected and len(embed_server.requests) == 1
        assert sql.count("SELECT") == 1
    finally:
        conn.set_trace_callback(None)


def test_warm_vector_expires_at_the_original_disk_deadline(embed_server, tmp_path, monkeypatch):
    from mnemosyne import retrieval

    provider = _provider(embed_server, cache_path=str(tmp_path / "cache.db"), cache_size=8, cache_ttl_seconds=100)
    monkeypatch.setattr(retrieval, "time", SimpleNamespace(time=lambda: now))
    now = 100
    first = provider.embed("stale")
    _clear_http_embedding_cache()
    now = 199
    assert provider.embed("stale") == first and len(embed_server.requests) == 1
    now = 201
    assert provider.embed("stale") == first and len(embed_server.requests) == 2


@pytest.mark.parametrize("raw", ["[NaN, 0, 1, 0]", "[true, 1, 2, 3]", '"abcd"', '{"1":1,"2":2,"3":3,"4":4}',
                                 "[0, 0, 0, 0]", "f32", "f16", "f64", "time"])
def test_corrupt_cache_value_is_replaced_by_real_embedding(embed_server, tmp_path, raw):
    import struct

    path = tmp_path / "bad-cache.sqlite"
    provider = _provider(embed_server, cache_size=8, cache_path=str(path))
    first = provider.embed("recover")
    _clear_http_embedding_cache()
    with sqlite3.connect(path) as conn:
        if raw in ("f16", "f32", "f64"):
            blob = struct.pack("<4" + {"f16": "e", "f32": "f", "f64": "d"}[raw], 1, 2, 3, float("inf"))
            conn.execute("UPDATE http_embedding_cache SET vector_blob=?", (blob,))
        elif raw == "time":
            conn.execute("UPDATE http_embedding_cache SET created_at='broken'")
        else:
            conn.execute("UPDATE http_embedding_cache SET vector_blob=NULL, vector_json=?", (raw,))
    assert provider.embed("recover") == first and len(embed_server.requests) == 2
    _clear_http_embedding_cache()
    assert provider.embed("recover") == first and len(embed_server.requests) == 2

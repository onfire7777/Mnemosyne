"""Privacy admission + purge invariants for the HTTP embedding caches.

Mirrors the SqliteEngine A1 rule: sensitivity-tiered (non-public-partition)
text must never enter the process-global LRU or the durable cache, and
erasure purges the provider's cache scope.
"""

from mnemosyne import retrieval
from mnemosyne.postgres_engine import _partition_embed
from mnemosyne.retrieval import HttpEmbeddingProvider


class _CountingPost:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, url, payload, api_key, timeout):  # noqa: ANN001 - test stub
        self.calls += 1
        return {"embedding": [1.0, 2.0, 3.0, 4.0]}


def _provider(tmp_path, scope: str) -> HttpEmbeddingProvider:
    return HttpEmbeddingProvider(
        url="http://embedder.test/embed",
        dims=4,
        cache_path=str(tmp_path / "cache.sqlite3"),
        cache_scope=scope,
    )


def _scope_keys(scope: str) -> list:
    with retrieval._HTTP_EMBEDDING_CACHE_LOCK:
        return [key for key in retrieval._HTTP_EMBEDDING_CACHE if key[0] == scope]


def test_embed_sensitive_never_touches_either_cache_tier(tmp_path, monkeypatch):
    post = _CountingPost()
    monkeypatch.setattr(retrieval, "_post_json", post)
    provider = _provider(tmp_path, "privacy-test-sensitive")

    first = provider.embed_sensitive("tier-3 private fact")
    second = provider.embed_sensitive("tier-3 private fact")

    assert first == second
    assert post.calls == 2, "sensitive embeds must never be served from cache"
    assert _scope_keys("privacy-test-sensitive") == []
    assert provider.cache_report().get("durable_entries", 0) == 0


def test_purge_cache_clears_memory_and_durable_scope(tmp_path, monkeypatch):
    post = _CountingPost()
    monkeypatch.setattr(retrieval, "_post_json", post)
    provider = _provider(tmp_path, "privacy-test-purge")

    provider.embed("public fact")
    provider.embed("public fact")
    assert post.calls == 1, "second call must be a cache hit"
    assert len(_scope_keys("privacy-test-purge")) == 1
    assert provider.cache_report().get("durable_entries", 0) == 1

    provider.purge_cache()

    assert _scope_keys("privacy-test-purge") == []
    assert provider.cache_report().get("durable_entries", 0) == 0
    provider.embed("public fact")
    assert post.calls == 2, "purged entries must not be served"


def test_partition_embed_routes_private_content_around_the_cache(tmp_path, monkeypatch):
    post = _CountingPost()
    monkeypatch.setattr(retrieval, "_post_json", post)
    provider = _provider(tmp_path, "privacy-test-partition")

    _partition_embed(provider, "private statement", "private")
    _partition_embed(provider, "private statement", "private")
    assert post.calls == 2, "private partition must bypass the cache"
    assert _scope_keys("privacy-test-partition") == []

    _partition_embed(provider, "public statement", "public")
    _partition_embed(provider, "public statement", "public")
    assert post.calls == 3, "public partition keeps cache admission"


def test_partition_embed_falls_back_for_plain_providers():
    class _Plain:
        def embed(self, text: str) -> list[float]:
            return [1.0, 0.0]

    assert _partition_embed(_Plain(), "anything", "private") == [1.0, 0.0]


def test_partition_embed_bypasses_hash_cache_for_private_input(monkeypatch):
    from mnemosyne import text

    provider = retrieval.HashingEmbeddingProvider(dims=64)
    cached = text._hashing_embedding_cached
    seen = []

    def recording(value, dims):
        seen.append(value)
        return cached(value, dims)

    monkeypatch.setattr(text, "_hashing_embedding_cached", recording)
    for value, partition in (("garden", "private"), ("flowers", "public")):
        assert _partition_embed(provider, value, partition) == list(text._hashing_embedding_pure(value, 64))
    assert seen == ["flowers"]


def test_routing_body_cannot_reuse_another_models_vector(tmp_path, monkeypatch):
    from dataclasses import replace

    def route(url, payload, key, timeout):
        return {"embedding": [1.0, 0.0] if payload["model"] == "a" else [0.0, 1.0]}

    monkeypatch.setattr(retrieval, "_post_json", route)
    provider = _provider(tmp_path, "body-routes")
    a, b = (replace(provider, extra_body_json=body) for body in ('{"model":"a"}', '{"model":"b"}'))
    assert a.embed("shared") == [1, 0, 0, 0]
    assert b.embed("shared") == [0, 1, 0, 0]
    with retrieval._HTTP_EMBEDDING_CACHE_LOCK:
        retrieval._HTTP_EMBEDDING_CACHE.clear()
    assert a.embed("shared") == [1, 0, 0, 0]
    assert b.embed("shared") == [0, 1, 0, 0]
    assert provider.cache_report()["durable_entries"] == 2


def test_purge_during_embedding_never_repopulates_either_cache(tmp_path, monkeypatch):
    provider = _provider(tmp_path, "erase-in-flight")

    def during(url, payload, key, timeout):
        provider.purge_cache()
        if isinstance(payload["input"], list):
            return {"data": [{"embedding": [1.0]} for _ in payload["input"]]}
        return {"embedding": [1.0]}

    monkeypatch.setattr(retrieval, "_post_json", during)
    for texts in (["forgotten"], ["left", "right"]):
        assert provider.embed_many(texts) == [[1, 0, 0, 0]] * len(texts)
        assert provider.cache_report()["durable_entries"] == 0
        assert not _scope_keys("erase-in-flight")


def test_extreme_finite_vectors_retain_direction(tmp_path, monkeypatch):
    import math

    provider = _provider(tmp_path, "large-small")
    for magnitude in (1.7e308, 1e-300):
        def extreme(*args, scale=magnitude):
            return {"embedding": [scale, -scale]}

        monkeypatch.setattr(retrieval, "_post_json", extreme)
        vector = provider.embed(str(magnitude))
        assert math.isclose(math.hypot(*vector), 1.0)
        assert vector[0] > 0 and vector[0] == -vector[1]


def test_two_openers_can_upgrade_a_json_cache_without_losing_the_hit(tmp_path, monkeypatch):
    import sqlite3

    post = _CountingPost()
    monkeypatch.setattr(retrieval, "_post_json", post)
    provider = _provider(tmp_path, "old-schema")
    provider.embed("previous text")
    conn, _ = retrieval._HTTP_EMBEDDING_DISK_CONNS.pop(provider.cache_path)
    with conn:
        conn.execute("UPDATE http_embedding_cache SET vector_json='[0,0,1,0]'")
        conn.execute("ALTER TABLE http_embedding_cache DROP COLUMN vector_blob")
    conn.close()
    retrieval._HTTP_EMBEDDING_CACHE.clear()
    connect = sqlite3.connect

    class RacingConnection(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.lstrip().upper().startswith("ALTER TABLE"):
                # Another process tries to upgrade immediately after this one's schema read.
                other = connect(provider.cache_path, timeout=0)
                try:
                    other.execute("ALTER TABLE http_embedding_cache ADD COLUMN vector_blob BLOB")
                except sqlite3.OperationalError as exc:
                    assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
                finally:
                    other.close()
            return super().execute(sql, *args)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=RacingConnection, **kw))
    assert provider.embed("previous text") == [0, 0, 1, 0]
    provider.embed("another text")
    assert post.calls == 2
    assert provider.cache_report()["durable_entries"] == 2


def test_packed_hits_preserve_all_bits_expiry_and_eviction(tmp_path, monkeypatch):
    import struct
    from collections import deque
    from dataclasses import replace
    from types import SimpleNamespace

    calls = []

    def send(url, payload, key, timeout):
        calls.append(payload["input"])
        return {"embedding": [1.0, -0.0, 2.0 ** -45, 0.123456789]}

    monkeypatch.setattr(retrieval, "_post_json", send)
    monkeypatch.setattr(retrieval, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(retrieval, "_HTTP_CACHE_PACK_AFTER", 0)
    monkeypatch.setattr(retrieval, "_HTTP_RECENT", deque(maxlen=1))
    for file, dtype in ((False, "f32"), (True, "f16"), (True, "f32"), (True, "f64")):
        calls.clear()
        monkeypatch.setenv("MNEMOSYNE_EMBEDDING_CACHE_DTYPE", dtype)
        p = replace(_provider(tmp_path, f"pack-{file}-{dtype}"), cache_size=2, cache_ttl_seconds=9)
        if not file:
            p = replace(p, cache_path=None)
        now = 100
        first = p.embed("alpha")
        known = struct.pack("<4d", *first)
        first[0] = 0
        p.embed("beta")
        now += 8
        left, right = p.embed_many(["alpha", "alpha"])
        left[0] = 0
        assert struct.pack("<4d", *right) == known
        assert struct.pack("<4d", *p.embed("alpha")) == known
        p.embed("gamma")
        assert calls == ["alpha", "beta", "gamma"]
        assert [k[-1] for k in _scope_keys(p.cache_scope)] == [
            retrieval._http_embedding_cache_digest(text) for text in ("alpha", "gamma")
        ]
        now += 2
        assert struct.pack("<4d", *p.embed("alpha")) == known
        assert calls[-1] == "alpha"
        p.purge_cache()
        assert not _scope_keys(p.cache_scope)
        assert p.cache_report().get("durable_entries", 0) == 0

"""Opt-in semantic retrieval: stub models only, no downloads and no network."""

from __future__ import annotations


class StubModel:
    """Counts fastembed calls; vectors depend only on the text."""

    def __init__(self, dims: int = 4) -> None:
        self.dims = dims
        self.calls: list[tuple[str, list[str]]] = []

    def _vec(self, text: str, salt: int = 0) -> list[float]:
        return [float((len(text) + i + salt) % 5 + 1) for i in range(self.dims)]

    def embed(self, texts):
        self.calls.append(("embed", list(texts)))
        return [self._vec(text) for text in texts]

    def query_embed(self, texts):
        self.calls.append(("query_embed", list(texts)))
        return [self._vec(text, salt=1) for text in texts]


def test_fastembed_provider_has_query_sensitive_paths_and_bounded_public_cache():
    from mnemosyne.quantized_vectors import FastEmbedLocalProvider

    model = StubModel()
    provider = FastEmbedLocalProvider(_model=model, dims=4, cache_size=2)
    first = provider.embed_many(["a", "bb", "a"])
    assert model.calls == [("embed", ["a", "bb"])]
    assert provider.embed("a") == first[0] and len(model.calls) == 1
    provider.embed("ccc")  # evicts the least recently used entry ("bb")
    provider.embed("bb")
    assert model.calls[-1] == ("embed", ["bb"])

    model.calls.clear()
    provider.embed_sensitive("private note")
    provider.embed_sensitive("private note")
    assert model.calls == [("embed", ["private note"])] * 2
    assert "private note" not in provider._cache
    provider.embed_query("question")
    assert model.calls[-1] == ("query_embed", ["question"])
    assert provider.embed_query_sensitive("q") == provider.embed_query("q")


def test_local_similarity_reranker_embeds_candidates_in_one_batch():
    from mnemosyne.models import Hit
    from mnemosyne.quantized_vectors import FastEmbedLocalProvider
    from mnemosyne.retrieval import LocalSimilarityReranker

    hits = [
        Hit(id=f"e{i}", kind="evidence", tenant_id="t", branch="main", text=text, score=0.1, channel="dense")
        for i, text in enumerate(["I work as a pediatric nurse", "My car is a blue hatchback", "I am allergic to peanuts"])
    ]
    model = StubModel()
    batched = LocalSimilarityReranker(embedding_provider=FastEmbedLocalProvider(_model=model, dims=4))
    ranked = batched.rerank("what is my profession", hits, 3)
    assert [kind for kind, _ in model.calls] == ["query_embed", "embed"]
    assert len(model.calls[1][1]) == 3

    class PerItem:
        name, dims = "per-item", 4

        def __init__(self):
            self.inner = FastEmbedLocalProvider(_model=StubModel(), dims=4)

        def embed(self, text):
            return self.inner.embed(text)

        def embed_query(self, text):
            return self.inner.embed_query(text)

    sequential = LocalSimilarityReranker(embedding_provider=PerItem()).rerank("what is my profession", hits, 3)
    assert [(hit.id, hit.score) for hit in ranked] == [(hit.id, hit.score) for hit in sequential]


class StubTextEmbedding(StubModel):
    """Stands in for fastembed.TextEmbedding; records how it was loaded."""

    loads: list[dict] = []

    def __init__(self, **kwargs):
        super().__init__(dims=8)
        StubTextEmbedding.loads.append(kwargs)


def _stub_fastembed(monkeypatch):
    import sys
    from types import SimpleNamespace

    StubTextEmbedding.loads = []
    monkeypatch.setitem(sys.modules, "fastembed", SimpleNamespace(TextEmbedding=StubTextEmbedding))


def _pin(root, space_id, model="stub-model"):
    import json

    (root / "embedding-space.json").write_text(json.dumps(
        {"provider": "fastembed", "model": model, "dims": 8, "space_id": space_id}))


def test_unpinned_store_keeps_fresh_hashing_and_a_foreign_pin_never_reuses_stored_vectors(tmp_path, monkeypatch):
    from contextlib import closing

    from mnemosyne.quantized_vectors import FastEmbedLocalProvider
    from mnemosyne.retrieval import HashingEmbeddingProvider, configure_runtime_retrieval
    from mnemosyne.sqlite_engine import SqliteEngine

    _stub_fastembed(monkeypatch)
    with closing(SqliteEngine(tmp_path)) as engine:
        configure_runtime_retrieval(engine, fresh_local_embeddings=True)
        assert type(engine.adapters.embedding) is HashingEmbeddingProvider and engine.adapters.embedding.dims == 1024
        assert engine.adapters.reuse_stored_embeddings is False
        configure_runtime_retrieval(engine)
        assert engine.adapters.reuse_stored_embeddings is True
    assert StubTextEmbedding.loads == []

    # Same width as the default hashing read, different space: stored vectors stay unused.
    _pin(tmp_path, "fastembed:other-model@1024", model="other-model")
    with closing(SqliteEngine(tmp_path)) as engine:
        configure_runtime_retrieval(engine)
        assert type(engine.adapters.embedding) is HashingEmbeddingProvider
        assert engine.adapters.reuse_stored_embeddings is False
        configure_runtime_retrieval(engine, fresh_local_embeddings=True)  # model width 8 != pinned 1024
        assert type(engine.adapters.embedding) is HashingEmbeddingProvider
        assert engine.adapters.reuse_stored_embeddings is False

    _pin(tmp_path, "fastembed:stub-model@8")
    with closing(SqliteEngine(tmp_path)) as engine:
        configure_runtime_retrieval(engine, fresh_local_embeddings=True)
        assert isinstance(engine.adapters.embedding, FastEmbedLocalProvider)
        assert engine.adapters.reranker.embedding_provider is engine.adapters.embedding
        assert engine.adapters.reuse_stored_embeddings is True
    assert StubTextEmbedding.loads[-1] == {"model_name": "stub-model", "local_files_only": True}

    import sys
    monkeypatch.delitem(sys.modules, "fastembed")
    monkeypatch.setattr("builtins.__import__", _no_fastembed(__import__))
    with closing(SqliteEngine(tmp_path)) as engine:  # model unavailable offline: today's fresh hashing read
        configure_runtime_retrieval(engine, fresh_local_embeddings=True)
        assert type(engine.adapters.embedding) is HashingEmbeddingProvider
        assert engine.adapters.reuse_stored_embeddings is False


def _no_fastembed(real_import):
    def guarded(name, *args, **kwargs):
        if name == "fastembed":
            raise ImportError("fastembed is not installed")
        return real_import(name, *args, **kwargs)
    return guarded


def test_enable_reembeds_authorised_rows_pins_space_and_profile_hosts_use_it(tmp_path, monkeypatch):
    from contextlib import closing

    from mnemosyne.hosts.hermes import HermesAdapter
    from mnemosyne.models import Evidence
    from mnemosyne.owner_mcp import build_owner_sdk_server
    from mnemosyne.quantized_vectors import FastEmbedLocalProvider, load_fastembed_provider
    from mnemosyne.retrieval import HashingEmbeddingProvider, configure_runtime_retrieval
    from mnemosyne.retrieval_maintenance import maintain_retrieval_index
    from mnemosyne.shared_profile import (
        disable_semantic_embeddings, enable_semantic_embeddings, initialize_profile,
    )
    from mnemosyne.sqlite_engine import SqliteEngine

    _stub_fastembed(monkeypatch)
    profile_path = tmp_path / "profile.json"
    profile = initialize_profile(profile_path, user="lee")
    hashing = HashingEmbeddingProvider(dims=1024)
    rows = {"public": ("I work as a pediatric nurse", 0, {}), "private": ("my blood test results", 2, {}),
            "none": ("never embed this", 0, {"embed_ok": False}), "forgotten": ("an old address", 0, {})}
    with closing(SqliteEngine(profile.store)) as writer:
        cids = {
            key: writer.append_evidence(Evidence(
                tenant_id=profile.tenant_id, user_id=profile.user_id, actor="user", source_type="chat",
                content=text, sensitivity=sensitivity, access_policy=policy,
                embedding=hashing.embed(text) if policy.get("embed_ok") is not False else None,
            ))
            for key, (text, sensitivity, policy) in rows.items()
        }
        writer.forget(profile.tenant_id, cids["forgotten"])

    provider = load_fastembed_provider("stub-model", allow_download=True)
    assert StubTextEmbedding.loads == [{"model_name": "stub-model"}]
    result = enable_semantic_embeddings(profile, "stub-model", provider)
    assert result["embedding_space"]["space_id"] == "fastembed:stub-model@8"
    with closing(SqliteEngine(profile.store)) as reader:
        vectors = {key: getattr(reader.get_evidence(profile.tenant_id, cid), "embedding", None)
                   for key, cid in cids.items()}
        raw = reader._connect(profile.tenant_id).execute(
            "SELECT embedding FROM evidence WHERE cid = ?", (cids["forgotten"],)).fetchone()
        assert raw[0] is None  # erasure: a forgotten memory never regains a vector
    assert vectors["public"] == provider.embed(rows["public"][0])
    # Maintenance's reader ceiling keeps sensitive rows out of stored indexes; the stale
    # hashing vector is gone and the row is embedded in-process when an authorised read needs it.
    assert vectors["private"] is None
    assert vectors["none"] is None and vectors["forgotten"] is None

    # A hashing-space writer can no longer add vectors beside the model's.
    with closing(SqliteEngine(profile.store)) as other:
        configure_runtime_retrieval(other)
        late = other.append_evidence(Evidence(tenant_id=profile.tenant_id, user_id=profile.user_id, actor="user",
                                              source_type="chat", content="a later note"))
        report = maintain_retrieval_index(other, profile.tenant_id, profile.user_id)
        assert report["indexed"] == 0 and other.get_evidence(profile.tenant_id, late).embedding is None

    scope = {"tenant_id": profile.tenant_id, "user_id": profile.user_id, "branch": "main"}
    server = build_owner_sdk_server(lambda ctx, name: profile.session("fixture"),
                                    backend="sqlite", store_path=profile.store, queue_tenant=profile.tenant_id)
    hermes = HermesAdapter()
    try:
        home = tmp_path / "hermes"
        hermes.save_config({"shared_profile": str(profile_path)}, home)
        hermes.initialize("session", platform="cli", hermes_home=home)
        for engine in (server.mnemosyne_mcp_facade.engine, hermes.runtime.engine):
            assert isinstance(engine.adapters.embedding, FastEmbedLocalProvider)
            hits = engine.vector_search("what is my job", 5, scope)
            assert cids["public"] in [hit.id for hit in hits]
            assert any(hit.metadata.get("stored_embedding_used") for hit in hits)
    finally:
        hermes.shutdown()
        server.mnemosyne_mcp_facade.close()

    assert disable_semantic_embeddings(profile) == {"embedding_space": None}
    assert not (profile.store / "embedding-space.json").exists()
    with closing(SqliteEngine(profile.store)) as reader:
        assert reader.get_evidence(profile.tenant_id, cids["public"]).embedding is None


def test_profile_embeddings_enable_requires_consent_before_any_model_load(tmp_path, monkeypatch, capsys):
    import argparse
    import json

    from mnemosyne import profile_cli
    from mnemosyne.shared_profile import initialize_profile

    _stub_fastembed(monkeypatch)
    initialize_profile(tmp_path / "profile.json")
    parser = argparse.ArgumentParser()
    profile_cli.add_arguments(parser)
    profile_cli.run(parser.parse_args(["embeddings", "enable", "--profile", str(tmp_path / "profile.json")]))
    assert json.loads(capsys.readouterr().out)["status"] == "confirmation_required"
    assert StubTextEmbedding.loads == []
    profile_cli.run(parser.parse_args(["show", "--profile", str(tmp_path / "profile.json")]))
    assert json.loads(capsys.readouterr().out)["retrieval"].startswith("keyword + hashing only")


def test_unpinned_store_refuses_model_vectors_beside_another_width(tmp_path):
    from contextlib import closing
    from dataclasses import replace

    from mnemosyne.models import Evidence
    from mnemosyne.quantized_vectors import FastEmbedLocalProvider
    from mnemosyne.retrieval import HashingEmbeddingProvider, embeddings_writable
    from mnemosyne.retrieval_maintenance import maintain_retrieval_index
    from mnemosyne.sqlite_engine import SqliteEngine

    with closing(SqliteEngine(tmp_path)) as engine:
        engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat",
                                        content="old note", embedding=HashingEmbeddingProvider(dims=1024).embed("x")))
        late = engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat",
                                               content="new note"))
        model = FastEmbedLocalProvider(_model=StubModel(dims=8), dims=8)
        assert embeddings_writable(engine, HashingEmbeddingProvider(dims=256))  # default path unchanged
        assert not embeddings_writable(engine, model)
        engine.adapters = replace(engine.adapters, embedding=model)
        report = maintain_retrieval_index(engine, "t", "u")
        assert report["indexed"] == 0 and engine.get_evidence("t", late).embedding is None


def test_fastembed_purge_cache_drops_cached_text():
    from mnemosyne.quantized_vectors import FastEmbedLocalProvider

    provider = FastEmbedLocalProvider(_model=StubModel(), dims=4)
    provider.embed("an erased note")
    provider.purge_cache()
    assert "an erased note" not in provider._cache

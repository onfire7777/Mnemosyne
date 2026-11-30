from contextlib import closing
from dataclasses import replace

from mnemosyne.hosts.hermes import HermesAdapter
from mnemosyne.models import Evidence
from mnemosyne.owner_mcp import build_owner_sdk_server
from mnemosyne.retrieval import HashingEmbeddingProvider
from mnemosyne.shared_profile import initialize_profile
from mnemosyne.sqlite_engine import SqliteEngine


def test_profile_readers_rank_existing_sources_in_one_local_vector_space(tmp_path, monkeypatch):
    profile_path = tmp_path / "profile.json"
    profile = initialize_profile(profile_path, user="lee")
    query = "quasar"
    hashing = HashingEmbeddingProvider(dims=1024)
    query_vec = hashing.embed(query)
    scope = {"tenant_id": profile.tenant_id, "user_id": profile.user_id, "branch": "main"}
    contents = ["quasar", "saffron textiles"]
    foreign_vectors = [[0.0] * len(query_vec), query_vec]
    with closing(SqliteEngine(profile.store)) as writer:
        cids = [
            writer.append_evidence(Evidence(
                tenant_id=profile.tenant_id, user_id=profile.user_id, actor="user", source_type="chat",
                content=content, embedding=vector, metadata={"embedding_model": "another-model"},
            ))
            for content, vector in zip(contents, foreign_vectors, strict=True)
        ]

    # Retain ordinary MCP/engine semantics. Even with the same width as the
    # query, the previously materialized document vectors rank the unrelated row.
    with closing(SqliteEngine(profile.store)) as conventional:
        conventional.adapters = replace(conventional.adapters, embedding=hashing)
        assert [hit.id for hit in conventional.vector_search(query, 2, scope)] == [cids[1]]

    # A provider selected by a different host must not make profile search
    # rebuild this corpus via a remote embedding endpoint.
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_PROVIDER", "http")
    monkeypatch.delenv("MNEMOSYNE_EMBEDDING_URL", raising=False)
    server = build_owner_sdk_server(lambda ctx, name: profile.session("fixture"),
                                    backend="sqlite", store_path=profile.store, queue_tenant=profile.tenant_id)
    hermes = HermesAdapter()
    try:
        home = tmp_path / "hermes"
        hermes.save_config({"shared_profile": str(profile_path)}, home)
        hermes.initialize("session", platform="cli", hermes_home=home)
        for engine in (server.mnemosyne_mcp_facade.engine, hermes.runtime.engine):
            hits = engine.vector_search(query, 2, scope)
            assert [hit.id for hit in hits] == [cids[0]]
            assert hits[0].metadata["stored_embedding_used"] is False
            selected = engine._mmr(query, hits, 1, scope)
            assert selected[0].metadata["stored_embedding_used"] is False
        with closing(SqliteEngine(profile.store)) as reader:
            assert [reader.get_evidence(profile.tenant_id, cid).embedding for cid in cids] == foreign_vectors
    finally:
        hermes.shutdown()
        server.mnemosyne_mcp_facade.close()

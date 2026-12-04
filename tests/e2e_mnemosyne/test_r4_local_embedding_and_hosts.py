"""Opaque-box E2E tests for R4 (F11, F12, F13): local zero-egress embedding, multi-host fast path, and migration."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import importlib.util
import json
import math
import os
from pathlib import Path
import plistlib
import socket
import stat
import sys
import threading
import tomllib
from types import SimpleNamespace
from typing import Any
import uuid

from unittest.mock import patch

import pytest

from mnemosyne.hosts.query_embedding import (
    ScopedQueryEmbeddingProvider,
    UnixSocketEmbeddingProvider,
    VectorSpaceMismatchError,
    inspect_store_vector_space,
)
from mnemosyne.knowledge_pages import KnowledgePage
from mnemosyne.mcp_server import MnemosyneMcpServer
from mnemosyne.models import Assertion, Evidence, Preference
from mnemosyne.observations import Observation
from mnemosyne.retrieval import RetrievalAdapters, retrieval_adapters_from_env
from mnemosyne.sqlite_engine import SqliteEngine
from tests.e2e_mnemosyne.harness import (
    DeterministicReranker,
    build_codex_hook_payload,
    build_host_config_dir,
    close_engine_safely,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
EMBEDDING_SERVICE_PATH = REPO_ROOT / "integrations/codex/embedding_service.py"
RECALL_SERVER_PATH = REPO_ROOT / "integrations/codex/recall_server.py"
RUNTIME_TEMPLATE_PATH = REPO_ROOT / "integrations/codex/runtime_template.py"
INSTALL_PATH = REPO_ROOT / "integrations/codex/install.py"


def _load_module(path: Path, alias: str) -> Any:
    spec = importlib.util.spec_from_file_location(alias, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_recall_server_isolated(
    monkeypatch: pytest.MonkeyPatch,
    *,
    runtime_module: Any | None = None,
    extra_agents: str | None = None,
) -> Any:
    if extra_agents is None:
        monkeypatch.delenv("MNEMOSYNE_HOST_AGENTS", raising=False)
    else:
        monkeypatch.setenv("MNEMOSYNE_HOST_AGENTS", extra_agents)

    if runtime_module is None:
        stub = SimpleNamespace(
            AGENT="codex",
            ROOT=Path("/nonexistent-e2e-root"),
            STATE=Path("/nonexistent-e2e-state"),
            configure_retrieval=lambda facade: None,
            invoke=lambda facade, tool, arguments, session_id=None, agent_id=None: {
                "ok": True,
                "tool": tool,
                "agent_id": agent_id,
            },
            open_facade=None,
        )
    else:
        stub = runtime_module

    saved = sys.modules.get("runtime")
    sys.modules["runtime"] = stub  # type: ignore[assignment]
    try:
        return _load_module(RECALL_SERVER_PATH, f"_e2e_recall_server_{uuid.uuid4().hex[:8]}")
    finally:
        if saved is None:
            sys.modules.pop("runtime", None)
        else:
            sys.modules["runtime"] = saved


def _unix_rpc(sock_path: Path, payload: dict[str, Any] | str | bytes, *, timeout: float = 3.0) -> dict[str, Any]:
    raw_bytes = (
        payload
        if isinstance(payload, bytes)
        else ((payload if isinstance(payload, str) else json.dumps(payload)) + "\n").encode("utf-8")
    )
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(sock_path))
        client.sendall(raw_bytes)
        line = client.makefile("rb").readline()
    assert line, "Expected non-empty JSON reply from Unix socket server"
    return json.loads(line)


@pytest.fixture(autouse=True)
def _isolate_mnemosyne_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith(("MNEMOSYNE_", "HF_")):
            if key in {"MNEMOSYNE_POSTGRES_DSN", "MNEMOSYNE_E2E_LIVE_PG", "MNEMOSYNE_E2E_LIVE_SOCKET", "MNEMOSYNE_USER"}:
                continue
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MNEMOSYNE_USER", "jake")  # the legacy host has no default owner


# =============================================================================
# Feature F11 (R4.1): Local Zero-Egress Embedding Fast Path
# =============================================================================


def test_tier1_f11_unix_socket_embedding_server_and_provider_roundtrip(
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 1 (F11): EmbeddingUnixServer + UnixSocketEmbeddingProvider serve health, single, and batch L2 vectors."""
    emb = _load_module(EMBEDDING_SERVICE_PATH, "_e2e_emb_f11_1")
    backend = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384, query_prefix="Represent: ")
    state_dir = short_socket_dir / "s"
    sock_path = state_dir / "embedding.sock"
    server = emb.EmbeddingUnixServer(sock_path, backend)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600

        monkeypatch.setenv("MNEMOSYNE_EMBEDDING_SOCKET", str(sock_path))
        monkeypatch.setenv("MNEMOSYNE_EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5")
        monkeypatch.setenv("MNEMOSYNE_EMBEDDING_DIMS", "384")
        monkeypatch.setenv("MNEMOSYNE_EMBEDDING_QUERY_PREFIX", "Represent: ")
        provider = UnixSocketEmbeddingProvider.from_env()

        health = provider.health()
        assert health["status"] == "ok"
        assert health["model"] == "BAAI/bge-small-en-v1.5"
        assert health["dimensions"] == 384
        assert health["vector_space_id"] == "BAAI/bge-small-en-v1.5@384"

        single = provider.embed("local mps memory note")
        sensitive = provider.embed_sensitive("local mps memory note")
        assert len(single) == 384
        assert single == sensitive
        assert math.isclose(math.sqrt(sum(v * v for v in single)), 1.0, rel_tol=1e-5)

        q1 = provider.embed_query("memory note")
        q2 = provider.embed_query("Represent: memory note")
        q3 = provider.embed_query_sensitive("memory note")
        assert q1 == q2 == q3

        batch = replace(provider, max_batch=2).embed_many(["alpha", "beta", "gamma", "delta"])
        assert len(batch) == 4
        assert all(len(vec) == 384 for vec in batch)
        assert all(math.isclose(math.sqrt(sum(v * v for v in vec)), 1.0, rel_tol=1e-5) for vec in batch)
    finally:
        server.shutdown()
        server.server_close()


def test_tier1_f11_default_local_model_resolves_bge_small_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 1 (F11): Empty isolated HF cache resolves offline to BAAI/bge-small-en-v1.5 (384-d) without downloads."""
    emb = _load_module(EMBEDDING_SERVICE_PATH, "_e2e_emb_f11_2")
    empty_hub = tmp_path / "hf_hub"
    empty_hub.mkdir()
    monkeypatch.setenv("HF_HUB_CACHE", str(empty_hub))
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf_home"))

    assert emb.discover_cached_local_models(empty_hub) == []
    resolved = emb.resolve_local_model(hf_hub_dir=empty_hub)
    assert resolved["model"] == "BAAI/bge-small-en-v1.5"
    assert resolved["dims"] == 384
    assert resolved["native_dims"] == 384

    (empty_hub / "models--BAAI--bge-small-en-v1.5/snapshots/snap1").mkdir(parents=True)
    assert emb.discover_cached_local_models(empty_hub) == ["BAAI/bge-small-en-v1.5"]
    assert emb.resolve_local_model(hf_hub_dir=empty_hub)["model"] == "BAAI/bge-small-en-v1.5"


@pytest.mark.parametrize("mrl_dims", [1024, 512, 256])
def test_tier1_f11_qwen3_mrl_presets_end_to_end(
    mrl_dims: int,
    short_socket_path: Path,
) -> None:
    """Tier 1 (F11): Qwen/Qwen3-Embedding-0.6B MRL presets (1024/512/256) work end-to-end over Unix socket."""
    emb = _load_module(EMBEDDING_SERVICE_PATH, f"_e2e_emb_f11_qwen_{mrl_dims}")
    preset = emb.MODEL_PRESETS["Qwen/Qwen3-Embedding-0.6B"]
    assert preset["native_dims"] == 1024
    assert mrl_dims in preset["mrl_dims"]

    resolved = emb.resolve_local_model("Qwen/Qwen3-Embedding-0.6B", mrl_dims)
    assert resolved["model"] == "Qwen/Qwen3-Embedding-0.6B"
    assert resolved["dims"] == mrl_dims
    assert resolved["query_prefix"].startswith("Instruct:")

    backend = emb.DeterministicTestBackend(
        "Qwen/Qwen3-Embedding-0.6B",
        mrl_dims,
        query_prefix=resolved["query_prefix"],
    )
    server = emb.EmbeddingUnixServer(short_socket_path, backend)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        provider = UnixSocketEmbeddingProvider(
            socket_path=str(short_socket_path),
            model="Qwen/Qwen3-Embedding-0.6B",
            dims=mrl_dims,
            query_prefix=resolved["query_prefix"],
        )
        health = provider.health()
        assert health["dimensions"] == mrl_dims
        assert health["vector_space_id"] == f"Qwen/Qwen3-Embedding-0.6B@{mrl_dims}"
        vec = provider.embed_query("advisory lock parity")
        assert len(vec) == mrl_dims
        assert math.isclose(math.sqrt(sum(v * v for v in vec)), 1.0, rel_tol=1e-5)
    finally:
        server.shutdown()
        server.server_close()


# The rendered configuration writes process-wide provider settings during this test.
@patch.dict(os.environ)
def test_tier1_f11_render_retrieval_config_and_configure_retrieval_interactive_timeout(
    tmp_path: Path,
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 1 (F11): render_retrieval_config(mode='local') + configure_retrieval build ScopedQueryEmbeddingProvider and clear OpenRouter keys."""
    host_cfg = build_host_config_dir(tmp_path, mode="local", agent_id="codex")
    monkeypatch.setenv("MNEMOSYNE_HOST_ROOT", str(host_cfg["root"]))
    monkeypatch.setenv("MNEMOSYNE_HOST_STATE", str(short_socket_dir))
    monkeypatch.setenv("MNEMOSYNE_INTERACTIVE_READ", "1")
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_URL", "https://openrouter.ai/api/v1/embeddings")
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_API_KEY", "sk-stale-openrouter")

    rt = _load_module(RUNTIME_TEMPLATE_PATH, "_e2e_rt_f11_4")
    emb = _load_module(EMBEDDING_SERVICE_PATH, "_e2e_emb_f11_4")
    (host_cfg["codex_dir"] / "retrieval_config.py").write_text(
        emb.render_retrieval_config(
            mode="local",
            model="BAAI/bge-small-en-v1.5",
            dims=384,
            root=host_cfg["root"],
            state=short_socket_dir,
        ),
        encoding="utf-8",
    )

    facade = SimpleNamespace(
        engine=SimpleNamespace(adapters=RetrievalAdapters()),
        tools=SimpleNamespace(ingestion=SimpleNamespace(media_embedding_provider=None)),
    )
    monkeypatch.syspath_prepend(str(host_cfg["codex_dir"]))
    saved_rc = sys.modules.pop("retrieval_config", None)
    try:
        rt.configure_retrieval(facade)
    finally:
        sys.modules.pop("retrieval_config", None)
        if saved_rc is not None:
            sys.modules["retrieval_config"] = saved_rc

    scoped = facade.engine.adapters.embedding
    assert isinstance(scoped, ScopedQueryEmbeddingProvider)
    assert isinstance(scoped.provider, UnixSocketEmbeddingProvider)
    assert scoped.provider.timeout_seconds <= 1.5
    assert scoped.provider.socket_path == str(short_socket_dir / "embedding.sock")
    assert os.environ["MNEMOSYNE_EMBEDDING_PROVIDER"] == "local"
    assert "MNEMOSYNE_EMBEDDING_URL" not in os.environ
    assert "MNEMOSYNE_EMBEDDING_API_KEY" not in os.environ


def test_tier1_f11_recall_server_hedged_embedder_disables_hedge_and_optional_live_socket(
    short_socket_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 1 (F11): HedgedEmbedder disables concurrent MPS hedge on UnixSocketEmbeddingProvider and retries OSError."""
    rs = _load_recall_server_isolated(monkeypatch)
    calls: list[str] = []

    class _FlakySocketBackend:
        model = "BAAI/bge-small-en-v1.5"
        dims = 384
        native_dims = 384
        query_prefix = ""
        backend_name = "deterministic"
        device = "cpu"
        dtype_name = "float32"

        def encode(self, texts: list[str], target_dims: int | None = None) -> list[list[float]]:
            calls.extend(texts)
            return [[1.0] + [0.0] * 383 for _ in texts]

    emb = _load_module(EMBEDDING_SERVICE_PATH, "_e2e_emb_f11_5")
    server = emb.EmbeddingUnixServer(short_socket_path, _FlakySocketBackend())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        provider = UnixSocketEmbeddingProvider(
            socket_path=str(short_socket_path),
            model="BAAI/bge-small-en-v1.5",
            dims=384,
        )
        hedged = rs.HedgedEmbedder(provider, 0.5, 1.5)
        assert hedged.hedge_after is None

        vec = hedged.embed("single local socket call")
        assert len(vec) == 384
        assert len(calls) == 1

        # Transient OSError (e.g., daemon restarting) retries cleanly within deadline.
        from dataclasses import dataclass

        attempts = 0

        @dataclass(frozen=True)
        class _TransientSocketProvider(UnixSocketEmbeddingProvider):
            def embed(self, text: str) -> list[float]:
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise ConnectionResetError("transient restart")
                return super().embed(text)

        flaky_provider = _TransientSocketProvider(
            socket_path=str(short_socket_path),
            model="BAAI/bge-small-en-v1.5",
            dims=384,
        )
        hedged_retry = rs.HedgedEmbedder(flaky_provider, 0.5, 1.5)
        assert hedged_retry.hedge_after is None
        retried_vec = hedged_retry.embed("retry transient oserror")
        assert len(retried_vec) == 384
        assert attempts == 2
    finally:
        server.shutdown()
        server.server_close()

    if os.environ.get("MNEMOSYNE_E2E_LIVE_SOCKET") == "1":
        live_sock = Path(
            os.environ.get(
                "MNEMOSYNE_LIVE_EMBEDDING_SOCKET",
                str(Path.home() / ".local/state/mnemosyne/embedding.sock"),
            )
        )
        assert live_sock.exists(), f"Live embedding socket missing: {live_sock}"
        live_provider = UnixSocketEmbeddingProvider(socket_path=str(live_sock), verify_space=False)
        live_health = live_provider.health()
        assert live_health.get("status") == "ok"
        live_vec = live_provider.embed("e2e read-only live socket probe")
        assert len(live_vec) == int(live_health["dimensions"])


def test_tier2_f11_missing_socket_raises_cleanly_without_secret_leak(
    short_socket_path: Path,
) -> None:
    """Tier 2 (F11): Nonexistent Unix socket fails closed with OSError without network fallback or leaking secrets."""
    assert not short_socket_path.exists()
    provider = UnixSocketEmbeddingProvider(socket_path=str(short_socket_path))
    secret_note = "PRIVATE_API_TOKEN_XYZ_987"
    with pytest.raises((OSError, ConnectionError)) as exc_info:
        provider.embed_sensitive(secret_note)
    assert secret_note not in str(exc_info.value)


def test_tier2_f11_corrupt_json_oversized_and_unknown_op_rejected_safely(
    short_socket_path: Path,
) -> None:
    """Tier 2 (F11): Corrupt JSON, oversized requests, and unknown ops return structured errors without crashing server."""
    emb = _load_module(EMBEDDING_SERVICE_PATH, "_e2e_emb_f11_t2_2")
    backend = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384)
    server = emb.EmbeddingUnixServer(short_socket_path, backend)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        corrupt = _unix_rpc(short_socket_path, "{bad json")
        assert "error" in corrupt

        secret = "TOP_SECRET_QUERY_STRING_4455"
        unknown_op = _unix_rpc(short_socket_path, {"op": "exec_shell", "input": secret})
        assert "error" in unknown_op
        assert secret not in json.dumps(unknown_op)

        oversized_payload = b'{"op":"embed","input":"' + (b"a" * (emb.MAX_REQUEST_BYTES + 128)) + b'"}\n'
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(3.0)
            client.connect(str(short_socket_path))
            client.sendall(oversized_payload)
            raw_reply = client.makefile("rb").readline()
        if raw_reply:
            parsed = json.loads(raw_reply)
            assert "error" in parsed

        # Server must still answer valid health/embed calls after malformed/oversized requests.
        health = _unix_rpc(short_socket_path, {"op": "health"})
        assert health["status"] == "ok"
    finally:
        server.shutdown()
        server.server_close()


def test_tier2_f11_empty_batch_invalid_dims_and_vector_space_mismatch(
    short_socket_path: Path,
) -> None:
    """Tier 2 (F11): Empty batches, invalid inputs, mismatched dims, and model mismatches fail closed."""
    emb = _load_module(EMBEDDING_SERVICE_PATH, "_e2e_emb_f11_t2_3")
    backend = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384)
    server = emb.EmbeddingUnixServer(short_socket_path, backend)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for bad_req in (
            {"op": "embed", "input": []},
            {"op": "embed", "input": ""},
            {"op": "embed", "input": 12345},
            {"op": "embed", "input": "valid", "dimensions": 1024},
            {"op": "embed", "input": "valid", "dimensions": True},
        ):
            reply = _unix_rpc(short_socket_path, bad_req)
            assert "error" in reply

        provider = UnixSocketEmbeddingProvider(
            socket_path=str(short_socket_path),
            model="BAAI/bge-small-en-v1.5",
            dims=384,
        )
        assert provider.embed_many([]) == []
        with pytest.raises(ValueError, match="non-empty"):
            provider.embed("")
        with pytest.raises(ValueError, match="non-empty"):
            provider.embed_many(["ok", ""])

        wrong_model = replace(provider, model="Qwen/Qwen3-Embedding-0.6B")
        with pytest.raises(VectorSpaceMismatchError):
            wrong_model.health()
        with pytest.raises(VectorSpaceMismatchError):
            wrong_model.embed("mismatch")

        wrong_dims = replace(provider, dims=256)
        with pytest.raises(VectorSpaceMismatchError):
            wrong_dims.embed("dims mismatch")
    finally:
        server.shutdown()
        server.server_close()


def test_tier2_f11_scoped_query_embedding_provider_isolates_vector_spaces() -> None:
    """Tier 2 (F11): ScopedQueryEmbeddingProvider keys its cache by (space_id, text) so changing model/dims never serves stale vectors."""

    class _CountingProvider:
        def __init__(self, model: str, dims: int) -> None:
            self.model = model
            self.dims = dims
            self.query_prefix = ""
            self.calls = 0

        def embed(self, text: str) -> list[float]:
            self.calls += 1
            return [float(self.dims)] * self.dims

        def embed_sensitive(self, text: str) -> list[float]:
            return self.embed(text)

    p_384 = _CountingProvider("BAAI/bge-small-en-v1.5", 384)
    scoped = ScopedQueryEmbeddingProvider(p_384, owner_query_cache=True)

    v1 = scoped.embed_query("same query text")
    v2 = scoped.embed_query("same query text")
    assert v1 == v2 and len(v1) == 384 and p_384.calls == 1

    # Switch underlying provider to a different vector space.
    p_1024 = _CountingProvider("Qwen/Qwen3-Embedding-0.6B", 1024)
    scoped.provider = p_1024
    v3 = scoped.embed_query("same query text")
    assert len(v3) == 1024
    assert p_1024.calls == 1
    assert v3[0] == 1024.0


def test_tier2_f11_env_local_normalization_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 2 (F11): MNEMOSYNE_EMBEDDING_PROVIDER='local'/'local_unix' stays zero-egress and invalid env fails closed."""
    rt = _load_module(RUNTIME_TEMPLATE_PATH, "_e2e_rt_f11_t2_5")
    monkeypatch.setenv("MNEMOSYNE_HOST_STATE", str(tmp_path))
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_PROVIDER", "local_unix")
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_DIMS", "384")

    rt._normalize_embedding_env()
    assert os.environ["MNEMOSYNE_EMBEDDING_PROVIDER"] == "local"
    adapters = retrieval_adapters_from_env()
    vec = adapters.embedding.embed("deterministic zero egress local query")
    assert len(vec) == 384

    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_DIMS", "0")
    with pytest.raises(ValueError, match="positive integer"):
        UnixSocketEmbeddingProvider.from_env()
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_DIMS", "384")
    monkeypatch.setenv("MNEMOSYNE_LOCAL_EMBEDDING_TIMEOUT", "nan")
    with pytest.raises(ValueError, match="positive finite float"):
        UnixSocketEmbeddingProvider.from_env()


# =============================================================================
# Feature F12 (R4.2): Multi-Host HOST_AGENTS Widening
# =============================================================================


def test_tier1_f12_host_agents_includes_claude_codex_antigravity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 1 (F12): recall_server.HOST_AGENTS includes claude, codex, and antigravity."""
    rs = _load_recall_server_isolated(monkeypatch)
    assert {"claude", "codex", "antigravity"}.issubset(rs.HOST_AGENTS)


def test_tier1_f12_shared_warm_recall_sock_serves_all_three_hosts(
    tmp_path: Path,
    short_socket_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 1 (F12): Shared warm recall.sock serves prepare_context/search/deep_search across claude, codex, and antigravity."""
    engine = SqliteEngine(
        tmp_path / "sqlite",
        adapters=RetrievalAdapters(reranker=DeterministicReranker()),
    )
    tenant = "personal"
    cid = engine.append_evidence(
        Evidence(
            tenant_id=tenant,
            user_id="jake",
            actor="user",
            source_type="chat",
            content="Mnemosyne warm recall socket serves claude, codex, and antigravity hosts.",
        )
    )
    assert len(cid) == 64

    seen: list[tuple[str, str, str | None]] = []
    seen_lock = threading.Lock()

    def real_invoke(facade: Any, tool: str, arguments: dict[str, Any], session_id: str | None = None, agent_id: str | None = None) -> dict[str, Any]:
        with seen_lock:
            seen.append((str(agent_id), tool, session_id))
        query = str(arguments.get("query", ""))
        res = facade.engine.retrieve(query, tenant_id=tenant)
        return {"hits": [{"id": h.id, "text": h.text} for h in res.hits], "agent_id": agent_id, "tool": tool}

    runtime_stub = SimpleNamespace(
        AGENT="codex",
        ROOT=tmp_path,
        STATE=short_socket_path.parent,
        configure_retrieval=lambda facade: None,
        invoke=real_invoke,
        open_facade=None,
    )
    rs = _load_recall_server_isolated(monkeypatch, runtime_module=runtime_stub)

    srv = rs.Server(str(short_socket_path), rs.Handler)
    srv.facade = SimpleNamespace(engine=engine)
    srv.lock = threading.Lock()
    srv.embedder = None
    srv.scoped_embedder = None
    srv.default_embed_timeout = 1.5
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        # Sequential across all 3 tools and 3 hosts
        for agent in ("claude", "codex", "antigravity"):
            for tool in ("prepare_context", "search", "deep_search"):
                resp = _unix_rpc(
                    short_socket_path,
                    {
                        "tool": tool,
                        "arguments": {"query": "warm recall socket hosts"},
                        "session_id": f"sess-{agent}",
                        "agent_id": agent,
                    },
                )
                assert resp["mode"] == "provider"
                assert resp["result"]["agent_id"] == agent
                assert resp["result"]["tool"] == tool
                assert any(h["id"] == cid for h in resp["result"]["hits"])

        # Concurrent requests across all 3 hosts
        def call_host(agent: str) -> dict[str, Any]:
            return _unix_rpc(
                short_socket_path,
                {
                    "tool": "search",
                    "arguments": {"query": "warm recall socket"},
                    "session_id": f"conc-{agent}",
                    "agent_id": agent,
                },
            )

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(call_host, ["claude", "codex", "antigravity"]))
        assert {r["result"]["agent_id"] for r in results} == {"claude", "codex", "antigravity"}
        assert len(seen) == 12
    finally:
        srv.shutdown()
        srv.server_close()
        close_engine_safely(engine)


def test_tier1_f12_codex_user_prompt_succeeds_over_recall_sock(
    tmp_path: Path,
    short_socket_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 1 (F12): codex_user_prompt succeeds for agent_id='codex' via recall.sock returning compact context envelope."""
    facade = MnemosyneMcpServer(
        backend="sqlite",
        store_path=str(tmp_path / "codex-memory"),
        session_secret="e2e-test-session-secret-0123456789",
        require_session=False,
    )
    facade.engine.append_evidence(
        Evidence(
            tenant_id="personal",
            user_id="jake",
            actor="user",
            source_type="chat",
            content="Codex user prompt hook uses compact compiled context.",
        )
    )

    def _invoke(fac: Any, name: str, arguments: dict[str, Any], session_id: str | None = None, agent_id: str | None = None) -> dict[str, Any]:
        return fac.tools.prepare_context(
            tenant_id="personal",
            user_id="jake",
            session_id=session_id or "s-codex",
            query=arguments["query"],
            available_tools=arguments.get("available_tools"),
            workspace=arguments.get("workspace"),
            delivery_envelope=arguments.get("delivery_envelope"),
        )

    runtime_stub = SimpleNamespace(
        AGENT="codex",
        ROOT=tmp_path,
        STATE=short_socket_path.parent,
        configure_retrieval=lambda fac: None,
        invoke=_invoke,
        open_facade=None,
    )
    rs = _load_recall_server_isolated(monkeypatch, runtime_module=runtime_stub)

    srv = rs.Server(str(short_socket_path), rs.Handler)
    srv.facade = facade
    srv.lock = threading.Lock()
    srv.embedder = None
    srv.scoped_embedder = None
    srv.default_embed_timeout = 1.5
    srv.state_dir = tmp_path / "codex_adapter_state"
    srv.state_dir.mkdir(parents=True, exist_ok=True)
    srv.tenant_id = "personal"
    srv.user_id = "jake"
    srv.hook_script = tmp_path / "hook.py"
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        payload = build_codex_hook_payload(
            "UserPromptSubmit",
            session_id="sess-codex-prompt",
            turn_id="turn-1",
            prompt="What context format does Codex user prompt use?",
            cwd=str(tmp_path),
        )
        resp = _unix_rpc(
            short_socket_path,
            {
                "tool": "codex_user_prompt",
                "payload": payload,
                "agent_id": "codex",
            },
        )
        assert resp["mode"] == "provider"
        out = resp["result"]
        assert "hookSpecificOutput" in out
        assert "additionalContext" in out["hookSpecificOutput"]
        assert "_mnemosyne_delivery" in out
        assert out["_mnemosyne_delivery"]["session_id"] == "sess-codex-prompt"
        assert out["_mnemosyne_delivery"]["receipt_id"]
    finally:
        srv.shutdown()
        srv.server_close()
        close_engine_safely(facade)


def test_tier1_f12_mnemosyne_host_agents_env_widens_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 1 (F12): MNEMOSYNE_HOST_AGENTS widens HOST_AGENTS while keeping default hosts intact."""
    rs = _load_recall_server_isolated(monkeypatch, extra_agents="zed, cursor , ")
    assert {"claude", "codex", "antigravity", "zed", "cursor"}.issubset(rs.HOST_AGENTS)


def test_tier1_f12_runtime_template_warm_socket_read_preserves_host_identities(
    short_socket_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 1 (F12): runtime_template._warm_socket_read preserves claude, codex, and antigravity agent_ids."""
    rt = _load_module(RUNTIME_TEMPLATE_PATH, "_e2e_rt_f12_5")
    received: list[dict[str, Any]] = []
    ready = threading.Event()

    def serve_requests() -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(short_socket_path))
            listener.listen(4)
            ready.set()
            for _ in range(3):
                conn, _ = listener.accept()
                with conn:
                    line = conn.makefile("rb").readline()
                    received.append(json.loads(line))
                    conn.sendall((json.dumps({"result": {"ok": True}, "mode": "provider"}) + "\n").encode("utf-8"))

    thread = threading.Thread(target=serve_requests, daemon=True)
    thread.start()
    assert ready.wait(timeout=2.0)

    monkeypatch.setattr(rt, "WARM_SOCKET", short_socket_path)
    for host_agent in ("claude", "codex", "antigravity"):
        monkeypatch.setattr(rt, "AGENT", host_agent)
        res = rt._warm_socket_read("prepare_context", {"query": "ping"}, f"sess-{host_agent}")
        assert res is not None and res["ok"] is True

    thread.join(timeout=2.0)
    assert [row["agent_id"] for row in received] == ["claude", "codex", "antigravity"]


def test_tier2_f12_unknown_or_empty_agent_id_rejected(
    short_socket_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 2 (F12): Unknown or empty agent_id is rejected with PermissionError and no query echo."""
    rs = _load_recall_server_isolated(monkeypatch)
    rs_default = rs
    srv = rs_default.Server(str(short_socket_path), rs_default.Handler)
    srv.facade = SimpleNamespace(engine=SimpleNamespace(adapters=SimpleNamespace()))
    srv.lock = threading.Lock()
    srv.embedder = None
    srv.scoped_embedder = None
    srv.default_embed_timeout = 1.5
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        for bad_agent in ("unknown_bot", "evil-host"):
            resp = _unix_rpc(
                short_socket_path,
                {
                    "tool": "search",
                    "arguments": {"query": "SECRET_TEXT_DO_NOT_LEAK"},
                    "agent_id": bad_agent,
                },
            )
            assert resp == {"error": "PermissionError"}
            assert "SECRET_TEXT_DO_NOT_LEAK" not in json.dumps(resp)

        # Empty string falls back to module AGENT; verify explicit unknown AGENT also rejected.
        monkeypatch.setattr(rs_default, "AGENT", "unknown_fallback_agent")
        empty_resp = _unix_rpc(
            short_socket_path,
            {"tool": "search", "arguments": {"query": "q"}, "agent_id": ""},
        )
        assert empty_resp == {"error": "PermissionError"}
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("host_agent", ["claude", "antigravity"])
def test_tier2_f12_codex_user_prompt_rejected_for_non_codex_hosts(
    host_agent: str,
    short_socket_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 2 (F12): codex_user_prompt rejects non-codex host agents with PermissionError."""
    rs = _load_recall_server_isolated(monkeypatch)
    srv = rs.Server(str(short_socket_path), rs.Handler)
    srv.facade = SimpleNamespace(engine=SimpleNamespace(adapters=SimpleNamespace()))
    srv.lock = threading.Lock()
    srv.embedder = None
    srv.scoped_embedder = None
    srv.default_embed_timeout = 1.5
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        resp = _unix_rpc(
            short_socket_path,
            {
                "tool": "codex_user_prompt",
                "payload": {"hook_event_name": "UserPromptSubmit"},
                "agent_id": host_agent,
            },
        )
        assert resp == {"error": "PermissionError"}
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("disallowed_tool", ["observe_turn", "forget", "delete", "capture", "unknown_tool"])
def test_tier2_f12_non_read_tools_rejected_on_recall_sock(
    disallowed_tool: str,
    short_socket_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 2 (F12): Write/mutating/unknown tools are rejected with PermissionError on recall.sock."""
    rs = _load_recall_server_isolated(monkeypatch)
    srv = rs.Server(str(short_socket_path), rs.Handler)
    srv.facade = SimpleNamespace(engine=SimpleNamespace(adapters=SimpleNamespace()))
    srv.lock = threading.Lock()
    srv.embedder = None
    srv.scoped_embedder = None
    srv.default_embed_timeout = 1.5
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        resp = _unix_rpc(
            short_socket_path,
            {"tool": disallowed_tool, "arguments": {}, "agent_id": "codex"},
        )
        assert resp == {"error": "PermissionError"}
    finally:
        srv.shutdown()
        srv.server_close()


def test_tier2_f12_malformed_missing_tool_and_oversized_payload_handled_safely(
    short_socket_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 2 (F12): Malformed JSON, missing tool, and oversized payloads return error without killing server."""
    rs = _load_recall_server_isolated(monkeypatch)
    srv = rs.Server(str(short_socket_path), rs.Handler)
    srv.facade = SimpleNamespace(engine=SimpleNamespace(adapters=SimpleNamespace()))
    srv.lock = threading.Lock()
    srv.embedder = None
    srv.scoped_embedder = None
    srv.default_embed_timeout = 1.5
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        malformed = _unix_rpc(short_socket_path, "{invalid json")
        assert "error" in malformed

        missing_tool = _unix_rpc(short_socket_path, {"arguments": {"query": "hi"}, "agent_id": "codex"})
        assert missing_tool == {"error": "PermissionError"}

        oversized = json.dumps(
            {"tool": "search", "arguments": {"query": "x" * (rs.MAX_REQUEST + 512)}, "agent_id": "codex"}
        ) + "\n"
        oversized_resp = _unix_rpc(short_socket_path, oversized)
        assert "error" in oversized_resp

        # Verify server loop survived all invalid inputs.
        ok = _unix_rpc(short_socket_path, {"tool": "search", "arguments": {"query": "ok"}, "agent_id": "antigravity"})
        assert ok["result"]["ok"] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_tier2_f12_warm_socket_unavailable_or_timeout_falls_back_gracefully(
    short_socket_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 2 (F12): Missing or unresponsive warm socket returns None cleanly in _warm_socket_read with zero external egress."""
    rt = _load_module(RUNTIME_TEMPLATE_PATH, "_e2e_rt_f12_t2_5")
    monkeypatch.setattr(rt, "AGENT", "antigravity")

    # 1. Missing socket returns None.
    monkeypatch.setattr(rt, "WARM_SOCKET", short_socket_path)
    assert rt._warm_socket_read("search", {"query": "hello"}, "s1", timeout=0.2) is None

    # 2. Listening socket that stalls past timeout returns None cleanly.
    ready = threading.Event()
    release = threading.Event()

    def stall_once() -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(short_socket_path))
            listener.listen(1)
            ready.set()
            conn, _ = listener.accept()
            with conn:
                release.wait(timeout=2.0)

    thread = threading.Thread(target=stall_once, daemon=True)
    thread.start()
    try:
        assert ready.wait(timeout=2.0)
        assert rt._warm_socket_read("search", {"query": "hello"}, "s2", timeout=0.1) is None
    finally:
        release.set()
        thread.join(timeout=2.0)


# =============================================================================
# Feature F13 (R4.3): Live Store & Host Config Migration
# =============================================================================


def test_tier1_f13_reembed_store_migrates_all_tables_via_unix_socket(
    tmp_path: Path,
    short_socket_path: Path,
) -> None:
    """Tier 1 (F13): reembed_store migrates 4096-d store to 384-d UnixSocketEmbeddingProvider across all 5 tables + clears cache."""
    emb = _load_module(EMBEDDING_SERVICE_PATH, "_e2e_emb_f13_1")
    engine = SqliteEngine(tmp_path / "store")
    old_vec = [1.0] + [0.0] * 4095
    try:
        cid = engine.append_evidence(
            Evidence(
                tenant_id="personal",
                user_id="jake",
                actor="user",
                source_type="chat",
                content="Migrated evidence text for local 384-d embeddings.",
                embedding=old_vec,
                branch="main",
            )
        )
        aid = engine.upsert_assertion(
            Assertion(
                tenant_id="personal",
                user_id="jake",
                subject="Mnemosyne",
                predicate="uses",
                object="local_socket",
                status="active",
                source_evidence_cids=[cid],
                branch="main",
            ),
            branch="main",
        )
        engine.set_assertion_embedding("personal", aid, old_vec, "main", only_if_missing=False)
        oid = engine.observation_upsert(
            "personal",
            Observation(
                observation_id="obs-mig-1",
                tenant_id="personal",
                user_id="jake",
                subject="Mnemosyne",
                topic="migration",
                content="Observation preserved across re-embedding.",
                source_evidence_cids=[cid],
                proof_quotes=[{"cid": cid, "quote": "Migrated evidence text for local 384-d embeddings."}],
                branch="main",
            ),
            branch="main",
        )
        engine.set_observation_embedding("personal", oid, old_vec, "main", only_if_missing=False)
        pid = engine.add_preference(
            Preference(
                id="pref-mig-1",
                tenant_id="personal",
                user_id="jake",
                category="runtime",
                statement="Prefer zero-egress local embeddings",
            )
        )
        engine.set_preference_embedding("personal", pid, old_vec, only_if_missing=False)
        kpid = engine.knowledge_page_create(
            "personal",
            KnowledgePage(
                page_id="kp-mig-1",
                tenant_id="personal",
                user_id="jake",
                path="architecture/local-embeddings",
                title="Local Embeddings",
                content_markdown="Run bge-small-en-v1.5 over Unix socket.",
                source_evidence_cids=[cid],
                branch="main",
            ),
            branch="main",
        )
        engine.set_knowledge_page_embedding("personal", kpid, old_vec, "main", only_if_missing=False)
        conn = engine._connect("personal")
        with conn:
            conn.execute(
                "INSERT INTO embedding_cache (tenant_id, cache_key, model_id, embedding, dims, sensitivity, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("personal", "old-k", "openrouter-4096", b"stale", 4096, 0, "2026-01-01T00:00:00Z"),
            )

        backend = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384)
        server = emb.EmbeddingUnixServer(short_socket_path, backend)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            provider = UnixSocketEmbeddingProvider(
                socket_path=str(short_socket_path),
                model="BAAI/bge-small-en-v1.5",
                dims=384,
            )
            backup_db = tmp_path / "backups/personal.db"
            res = emb.reembed_store(
                engine,
                "personal",
                provider,
                model="BAAI/bge-small-en-v1.5",
                dims=384,
                branch="ALL",
                confirm_reembed=True,
                backup_path=backup_db,
            )
            assert res["after_space"]["dimensions"] == [384]
            assert res["after_space"]["mixed"] is False
            assert res["source_content_verified"] is True
            assert res["embedded_counts"] == {
                "evidence": 1,
                "assertions": 1,
                "observations": 1,
                "preferences": 1,
                "knowledge_pages": 1,
            }
            assert backup_db.exists()
            assert inspect_store_vector_space(engine, "personal", branch="ALL")["dimensions"] == [384]
            assert conn.execute("SELECT COUNT(*) FROM embedding_cache WHERE tenant_id = 'personal'").fetchone()[0] == 0
            assert engine.get_evidence("personal", cid).content == "Migrated evidence text for local 384-d embeddings."
            assert engine.observation_get("personal", oid) is not None
            assert engine.knowledge_page_get("personal", page_id=kpid) is not None
        finally:
            server.shutdown()
            server.server_close()
    finally:
        close_engine_safely(engine)


def test_tier1_f13_reembed_store_dry_run_does_not_mutate_store(
    tmp_path: Path,
) -> None:
    """Tier 1 (F13): reembed_store(dry_run=True) plans embeddings in-memory without mutating vectors or cache."""
    emb = _load_module(EMBEDDING_SERVICE_PATH, "_e2e_emb_f13_2")
    engine = SqliteEngine(tmp_path / "store")
    try:
        cid = engine.append_evidence(
            Evidence(
                tenant_id="personal",
                user_id="jake",
                actor="user",
                source_type="chat",
                content="Dry run check",
                embedding=[1.0, 0.0, 0.0, 0.0],
            )
        )
        backend = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384)
        dry = emb.reembed_store(
            engine,
            "personal",
            backend,
            model="BAAI/bge-small-en-v1.5",
            dims=384,
            dry_run=True,
        )
        assert dry["dry_run"] is True
        assert dry["planned_counts"]["evidence"] == 1
        assert len(engine.get_evidence("personal", cid).embedding) == 4
        assert inspect_store_vector_space(engine, "personal")["dimensions"] == [4]
    finally:
        close_engine_safely(engine)


def test_tier1_f13_fresh_install_defaults_local_and_writes_isolated_plist(
    tmp_path: Path,
) -> None:
    """Tier 1 (F13): Fresh install() defaults to local mode, renders retrieval_config.py, and writes isolated LaunchAgent plist."""
    installer = _load_module(INSTALL_PATH, "_e2e_install_f13_3")
    dest = tmp_path / "mnemosyne/codex"
    dest.mkdir(parents=True)
    (dest / "reader.json").write_text('{"provider": "openrouter", "model": "haiku"}\n', encoding="utf-8")
    launchd_dir = tmp_path / "LaunchAgents"
    state_dir = tmp_path / "state"
    providers_py = tmp_path / "providers/venv/bin/python"

    manifest = installer.install(
        dest,
        tmp_path / "backup",
        install_launchagents_flag=True,
        launchd_dir=launchd_dir,
        state_dir=state_dir,
        providers_python=providers_py,
    )
    assert manifest["embedding_mode"] == "local"
    assert (dest / "retrieval_config.py").is_file()
    assert "UnixSocketEmbeddingProvider" in (dest / "retrieval_config.py").read_text(encoding="utf-8")
    plist_path = launchd_dir / "com.jake.mnemosyne-embedding.plist"
    assert plist_path.is_file()
    plist_data = plistlib.loads(plist_path.read_bytes())
    assert plist_data["EnvironmentVariables"]["HF_HUB_OFFLINE"] == "1"
    assert plist_data["ProgramArguments"][0] == str(providers_py)
    assert str(state_dir / "embedding.sock") in plist_data["ProgramArguments"]


def test_tier1_f13_update_host_configs_surgically_preserves_unrelated_keys(
    tmp_path: Path,
) -> None:
    """Tier 1 (F13): update_host_configs & install surgically migrate Codex TOML, Claude JSON, and Antigravity JSON."""
    installer = _load_module(INSTALL_PATH, "_e2e_install_f13_4")
    dest = tmp_path / "mnemosyne/codex"
    dest.mkdir(parents=True)
    (dest / "reader.json").write_text('{"provider": "openrouter", "model": "haiku"}\n', encoding="utf-8")
    (dest / "retrieval_config.py").write_text("OLD = 1\n", encoding="utf-8")

    codex_toml = tmp_path / "codex_config.toml"
    codex_toml.write_text(
        'model = "gpt-5"\n\n'
        '[mcp_servers.other]\ncommand = "echo"\n\n'
        '[mcp_servers.mnemosyne]\ncommand = "python3"\n\n'
        '[mcp_servers.mnemosyne.env]\n'
        'CUSTOM_KEEP = "yes"\n'
        'MNEMOSYNE_EMBEDDING_URL = "https://openrouter.ai/api/v1/embeddings"\n'
        'MNEMOSYNE_EMBEDDING_MODEL = "qwen/qwen3-embedding-8b"\n'
        'MNEMOSYNE_EMBEDDING_DIMS = "4096"\n',
        encoding="utf-8",
    )
    claude_json = tmp_path / "claude.json"
    claude_json.write_text(
        json.dumps(
            {
                "keepSection": {"alpha": 1},
                "mcpServers": {
                    "mnemosyne": {
                        "command": "python3",
                        "env": {
                            "MNEMOSYNE_AGENT_ID": "claude",
                            "MNEMOSYNE_EMBEDDING_URL": "https://openrouter.ai/api/v1/embeddings",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    ag_json = tmp_path / "antigravity_mcp.json"
    ag_json.write_text(
        json.dumps(
            {
                "other": [1, 2, 3],
                "mcpServers": {
                    "memory": {
                        "command": "python3",
                        "env": {
                            "MNEMOSYNE_AGENT_ID": "antigravity",
                            "MNEMOSYNE_EMBEDDING_DIMS": "4096",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    state_dir = tmp_path / "state"
    installer.install(
        dest,
        tmp_path / "backup",
        embedding_mode="local",
        embedding_model="BAAI/bge-small-en-v1.5",
        embedding_dims=384,
        confirm_vector_space_switch=True,
        state_dir=state_dir,
        update_host_configs_flag=True,
        codex_config=codex_toml,
        claude_config=claude_json,
        antigravity_config=ag_json,
    )

    parsed_toml = tomllib.loads(codex_toml.read_text(encoding="utf-8"))
    assert parsed_toml["model"] == "gpt-5"
    assert parsed_toml["mcp_servers"]["other"]["command"] == "echo"
    assert parsed_toml["mcp_servers"]["mnemosyne"]["env"]["CUSTOM_KEEP"] == "yes"
    assert parsed_toml["mcp_servers"]["mnemosyne"]["env"]["MNEMOSYNE_EMBEDDING_PROVIDER"] == "local"
    assert "MNEMOSYNE_EMBEDDING_URL" not in parsed_toml["mcp_servers"]["mnemosyne"]["env"]

    parsed_claude = json.loads(claude_json.read_text(encoding="utf-8"))
    assert parsed_claude["keepSection"] == {"alpha": 1}
    assert parsed_claude["mcpServers"]["mnemosyne"]["env"]["MNEMOSYNE_EMBEDDING_PROVIDER"] == "local"
    assert "MNEMOSYNE_EMBEDDING_URL" not in parsed_claude["mcpServers"]["mnemosyne"]["env"]

    parsed_ag = json.loads(ag_json.read_text(encoding="utf-8"))
    assert parsed_ag["other"] == [1, 2, 3]
    assert parsed_ag["mcpServers"]["memory"]["env"]["MNEMOSYNE_AGENT_ID"] == "antigravity"
    assert parsed_ag["mcpServers"]["memory"]["env"]["MNEMOSYNE_EMBEDDING_DIMS"] == "384"


def test_tier1_f13_post_migration_recall_retrieves_via_local_unix_socket(
    tmp_path: Path,
    short_socket_dir: Path,
) -> None:
    """Tier 1 (F13): After reembed_store + render_retrieval_config(mode='local'), retrieve() recalls migrated memories via Unix socket."""
    emb = _load_module(EMBEDDING_SERVICE_PATH, "_e2e_emb_f13_5")
    store_dir = tmp_path / "store"
    seed_engine = SqliteEngine(store_dir)
    try:
        cid = seed_engine.append_evidence(
            Evidence(
                tenant_id="personal",
                user_id="jake",
                actor="user",
                source_type="chat",
                content="Migrated PostgreSQL advisory lock note for zero-egress semantic retrieval.",
                embedding=[1.0] + [0.0] * 4095,
            )
        )
    finally:
        close_engine_safely(seed_engine)

    class _KeywordAwareBackend:
        model = "BAAI/bge-small-en-v1.5"
        dims = 384
        native_dims = 384
        query_prefix = "Represent: "
        backend_name = "deterministic"
        device = "cpu"
        dtype_name = "float32"

        def encode(self, texts: list[str], target_dims: int | None = None) -> list[list[float]]:
            out = []
            for text in texts:
                vec = [0.0] * 384
                lower = text.lower()
                if (
                    "advisory" in lower
                    or "postgresql" in lower
                    or "fence" in lower
                    or "concurrency" in lower
                ):
                    vec[0] = 1.0
                else:
                    vec[1] = 1.0
                out.append(vec)
            return out

    emb_sock = short_socket_dir / "embedding.sock"
    server = emb.EmbeddingUnixServer(emb_sock, _KeywordAwareBackend())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        rendered = emb.render_retrieval_config(
            mode="local",
            model="BAAI/bge-small-en-v1.5",
            dims=384,
            root=tmp_path,
            state=short_socket_dir,
        )
        cfg_path = tmp_path / "retrieval_config.py"
        cfg_path.write_text(rendered, encoding="utf-8")
        cfg_mod = _load_module(cfg_path, "_e2e_rendered_cfg_f13_5")
        provider = cfg_mod.embedding_provider()

        mig_engine = SqliteEngine(
            store_dir,
            adapters=RetrievalAdapters(embedding=provider, reranker=DeterministicReranker()),
        )
        try:
            emb.reembed_store(
                mig_engine,
                "personal",
                provider,
                model="BAAI/bge-small-en-v1.5",
                dims=384,
                confirm_reembed=True,
            )
            res = mig_engine.retrieve("PostgreSQL advisory lock retrieval", tenant_id="personal")
            assert res.hits
            assert any(h.id == cid for h in res.hits)

            # Lexical-mismatch semantic query: zero FTS5 token overlap with stored evidence,
            # proving the re-embedded 384-d dense vectors over embedding.sock drive recall.
            res_semantic = mig_engine.retrieve("fence concurrency", tenant_id="personal")
            semantic_hits = [h for h in res_semantic.hits if h.id == cid]
            assert semantic_hits
            assert "dense" in semantic_hits[0].channel or float(
                semantic_hits[0].metadata.get("dense_score", 0.0)
            ) > 0.0
        finally:
            close_engine_safely(mig_engine)
    finally:
        server.shutdown()
        server.server_close()


def test_tier2_f13_reembed_store_without_confirm_or_dry_run_fails_closed(
    tmp_path: Path,
) -> None:
    """Tier 2 (F13): reembed_store without dry_run=True and without confirm_reembed=True raises ValueError leaving store untouched."""
    emb = _load_module(EMBEDDING_SERVICE_PATH, "_e2e_emb_f13_t2_1")
    engine = SqliteEngine(tmp_path / "store")
    try:
        cid = engine.append_evidence(
            Evidence(
                tenant_id="personal",
                user_id="jake",
                actor="user",
                source_type="chat",
                content="Untouched vector",
                embedding=[1.0, 0.0, 0.0, 0.0],
            )
        )
        backend = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384)
        with pytest.raises(ValueError, match="confirm_reembed"):
            emb.reembed_store(engine, "personal", backend, model="BAAI/bge-small-en-v1.5", dims=384)
        assert len(engine.get_evidence("personal", cid).embedding) == 4
    finally:
        close_engine_safely(engine)


def test_tier2_f13_install_vector_space_switch_and_reembed_fail_closed_without_confirm(
    tmp_path: Path,
) -> None:
    """Tier 2 (F13): install() switching mode or requesting reembed without confirm_vector_space_switch=True fails closed."""
    installer = _load_module(INSTALL_PATH, "_e2e_install_f13_t2_2")
    dest = tmp_path / "mnemosyne/codex"
    dest.mkdir(parents=True)
    (dest / "reader.json").write_text('{"provider": "openrouter", "model": "haiku"}\n', encoding="utf-8")
    (dest / "retrieval_config.py").write_text("SENTINEL = 'preserve-me'\n", encoding="utf-8")

    with pytest.raises(ValueError, match="confirm_vector_space_switch"):
        installer.install(dest, tmp_path / "bak_switch", embedding_mode="local")
    assert (dest / "retrieval_config.py").read_text(encoding="utf-8") == "SENTINEL = 'preserve-me'\n"

    with pytest.raises(ValueError, match="confirm_vector_space_switch"):
        installer.install(dest, tmp_path / "bak_reembed", reembed=True, store_path=tmp_path / "store")
    assert (dest / "retrieval_config.py").read_text(encoding="utf-8") == "SENTINEL = 'preserve-me'\n"


def test_tier2_f13_missing_or_corrupt_store_rejected_without_partial_backups(
    tmp_path: Path,
    short_socket_path: Path,
) -> None:
    """Tier 2 (F13): Missing confirmation or non-SQLite/corrupt store is rejected cleanly during reembed without leaving partial backups."""
    emb = _load_module(EMBEDDING_SERVICE_PATH, "_e2e_emb_f13_t2_3")
    missing_store = tmp_path / "does_not_exist"
    backup_path = tmp_path / "backups/missing.db"

    backend = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384)
    server = emb.EmbeddingUnixServer(short_socket_path, backend)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Re-embed without --confirm-reembed fails closed before touching store or writing backup.
        with pytest.raises(ValueError, match="confirm"):
            emb._main(
                [
                    "reembed",
                    "--store",
                    str(missing_store),
                    "--tenant",
                    "personal",
                    "--socket",
                    str(short_socket_path),
                    "--backup",
                    str(backup_path),
                ]
            )
        assert not backup_path.exists()

        corrupt_dir = tmp_path / "corrupt_store"
        corrupt_dir.mkdir()
        (corrupt_dir / "personal.db").write_text("this is not a sqlite database\n", encoding="utf-8")
        with pytest.raises(Exception):
            emb._main(
                [
                    "reembed",
                    "--store",
                    str(corrupt_dir),
                    "--tenant",
                    "personal",
                    "--socket",
                    str(short_socket_path),
                    "--confirm-reembed",
                    "--backup",
                    str(backup_path),
                ]
            )
        assert not backup_path.exists()
    finally:
        server.shutdown()
        server.server_close()


def test_tier2_f13_reembed_phase1_failure_or_dim_mismatch_aborts_atomically(
    tmp_path: Path,
) -> None:
    """Tier 2 (F13): Provider crash or mismatched vector dims during Phase 1 aborts atomically leaving original vectors intact."""
    emb = _load_module(EMBEDDING_SERVICE_PATH, "_e2e_emb_f13_t2_4")
    engine = SqliteEngine(tmp_path / "store")
    try:
        cid = engine.append_evidence(
            Evidence(
                tenant_id="personal",
                user_id="jake",
                actor="user",
                source_type="chat",
                content="Atomic abort check",
                embedding=[0.5, 0.5, 0.5, 0.5],
            )
        )

        class _WrongDimProvider:
            def embed_many(self, texts: list[str]) -> list[list[float]]:
                return [[1.0, 0.0] for _ in texts]

        with pytest.raises((ValueError, VectorSpaceMismatchError)):
            emb.reembed_store(
                engine,
                "personal",
                _WrongDimProvider(),
                model="BAAI/bge-small-en-v1.5",
                dims=384,
                confirm_reembed=True,
            )
        assert len(engine.get_evidence("personal", cid).embedding) == 4

        class _CrashProvider:
            def embed_many(self, texts: list[str]) -> list[list[float]]:
                raise ConnectionError("daemon crashed mid-phase-1")

        with pytest.raises(ConnectionError, match="daemon crashed"):
            emb.reembed_store(
                engine,
                "personal",
                _CrashProvider(),
                model="BAAI/bge-small-en-v1.5",
                dims=384,
                confirm_reembed=True,
            )
        assert len(engine.get_evidence("personal", cid).embedding) == 4
    finally:
        close_engine_safely(engine)


def test_tier2_f13_malformed_host_config_fails_without_corrupting_siblings(
    tmp_path: Path,
) -> None:
    """Tier 2 (F13): Corrupt JSON in one host config fails cleanly without corrupting sibling Codex/Antigravity configs."""
    installer = _load_module(INSTALL_PATH, "_e2e_install_f13_t2_5")
    codex_toml = tmp_path / "codex_config.toml"
    original_toml = (
        '[mcp_servers.mnemosyne.env]\n'
        'MNEMOSYNE_EMBEDDING_URL = "https://openrouter.ai/api/v1/embeddings"\n'
    )
    codex_toml.write_text(original_toml, encoding="utf-8")

    corrupt_claude = tmp_path / "claude.json"
    corrupt_claude.write_text("{corrupt json", encoding="utf-8")

    missing_ag = tmp_path / "nonexistent_dir/mcp_config.json"

    with pytest.raises(json.JSONDecodeError):
        installer.update_host_configs(
            state_dir=tmp_path / "state",
            backup=tmp_path / "bak",
            model="BAAI/bge-small-en-v1.5",
            dims=384,
            codex_config=codex_toml,
            claude_config=corrupt_claude,
            antigravity_config=missing_ag,
        )
    assert corrupt_claude.read_text(encoding="utf-8") == "{corrupt json"
    assert isinstance(tomllib.loads(codex_toml.read_text(encoding="utf-8")), dict)
    assert not missing_ag.exists()


# =============================================================================
# Intra-Area Tier 3 Pairwise Tests (R4: F11 + F12 + F13)
# =============================================================================


def test_tier3_r4_f11_f12_multi_host_recall_sock_backed_by_live_embedding_sock(
    tmp_path: Path,
    short_socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier 3 (F11 + F12): Live EmbeddingUnixServer + UnixSocketEmbeddingProvider + recall.sock serve claude/codex/antigravity end-to-end."""
    emb = _load_module(EMBEDDING_SERVICE_PATH, "_e2e_emb_t3_1")
    emb_sock = short_socket_dir / "emb.sock"
    recall_sock = short_socket_dir / "rec.sock"

    backend = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384)
    emb_server = emb.EmbeddingUnixServer(emb_sock, backend)
    emb_thread = threading.Thread(target=emb_server.serve_forever, daemon=True)
    emb_thread.start()

    provider = UnixSocketEmbeddingProvider(
        socket_path=str(emb_sock),
        model="BAAI/bge-small-en-v1.5",
        dims=384,
        timeout_seconds=1.5,
    )
    scoped = ScopedQueryEmbeddingProvider(provider, owner_query_cache=True)
    engine = SqliteEngine(
        tmp_path / "sqlite",
        adapters=RetrievalAdapters(embedding=scoped, reranker=DeterministicReranker()),
    )
    try:
        cid = engine.append_evidence(
            Evidence(
                tenant_id="personal",
                user_id="jake",
                actor="user",
                source_type="chat",
                content="Shared local MPS socket embedding serves all three hosts cleanly.",
            )
        )

        def invoke_search(fac: Any, tool: str, arguments: dict[str, Any], session_id: str | None = None, agent_id: str | None = None) -> dict[str, Any]:
            res = fac.engine.retrieve(str(arguments.get("query", "")), tenant_id="personal")
            return {"agent_id": agent_id, "hits": [h.id for h in res.hits]}

        rt_stub = SimpleNamespace(
            AGENT="codex",
            ROOT=tmp_path,
            STATE=short_socket_dir,
            configure_retrieval=lambda fac: None,
            invoke=invoke_search,
            open_facade=None,
        )
        rs = _load_recall_server_isolated(monkeypatch, runtime_module=rt_stub)
        rec_server = rs.Server(str(recall_sock), rs.Handler)
        rec_server.facade = SimpleNamespace(engine=engine)
        rec_server.lock = threading.Lock()
        rec_server.embedder = rs.HedgedEmbedder(provider, 0.5, 1.5)
        rec_server.scoped_embedder = scoped
        rec_server.default_embed_timeout = 1.5
        rec_thread = threading.Thread(target=rec_server.serve_forever, daemon=True)
        rec_thread.start()
        try:
            assert rec_server.embedder.hedge_after is None
            for agent in ("claude", "codex", "antigravity"):
                reply = _unix_rpc(
                    recall_sock,
                    {
                        "tool": "search",
                        "arguments": {"query": "local MPS socket embedding"},
                        "session_id": f"t3-{agent}",
                        "agent_id": agent,
                    },
                )
                assert reply["mode"] == "provider"
                assert reply["result"]["agent_id"] == agent
                assert cid in reply["result"]["hits"]
        finally:
            rec_server.shutdown()
            rec_server.server_close()
    finally:
        emb_server.shutdown()
        emb_server.server_close()
        close_engine_safely(engine)


def test_tier3_r4_f11_f13_host_config_reembed_install_and_live_socket_retrieval(
    tmp_path: Path,
    short_socket_dir: Path,
) -> None:
    """Tier 3 (F11 + F13): build_host_config_dir -> reembed_store -> install(local, configs, launchd) -> live socket recall."""
    emb = _load_module(EMBEDDING_SERVICE_PATH, "_e2e_emb_t3_2")
    installer = _load_module(INSTALL_PATH, "_e2e_inst_t3_2")
    host_cfg = build_host_config_dir(tmp_path, mode="openrouter", dims=4096)

    store_dir = host_cfg["root"] / "codex-memory"
    seed_eng = SqliteEngine(store_dir)
    try:
        cid = seed_eng.append_evidence(
            Evidence(
                tenant_id="personal",
                user_id="jake",
                actor="user",
                source_type="chat",
                content="End-to-end migrated host memory retrieved over local socket.",
                embedding=[1.0] + [0.0] * 4095,
            )
        )
    finally:
        close_engine_safely(seed_eng)

    launchd_dir = tmp_path / "LaunchAgents"
    codex_toml = tmp_path / "codex.toml"
    codex_toml.write_text('[mcp_servers.mnemosyne.env]\nMNEMOSYNE_EMBEDDING_DIMS = "4096"\n', encoding="utf-8")
    claude_json = tmp_path / "claude.json"
    claude_json.write_text(json.dumps({"mcpServers": {"mnemosyne": {"env": {"MNEMOSYNE_EMBEDDING_DIMS": "4096"}}}}), encoding="utf-8")
    ag_json = tmp_path / "ag.json"
    ag_json.write_text(json.dumps({"mcpServers": {"memory": {"env": {"MNEMOSYNE_EMBEDDING_DIMS": "4096"}}}}), encoding="utf-8")

    emb_sock = short_socket_dir / "embedding.sock"
    backend = emb.DeterministicTestBackend("BAAI/bge-small-en-v1.5", 384)
    server = emb.EmbeddingUnixServer(emb_sock, backend)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        provider = UnixSocketEmbeddingProvider(
            socket_path=str(emb_sock),
            model="BAAI/bge-small-en-v1.5",
            dims=384,
        )
        manifest = installer.install(
            host_cfg["codex_dir"],
            tmp_path / "backup",
            embedding_mode="local",
            embedding_model="BAAI/bge-small-en-v1.5",
            embedding_dims=384,
            confirm_vector_space_switch=True,
            install_launchagents_flag=True,
            launchd_dir=launchd_dir,
            state_dir=short_socket_dir,
            update_host_configs_flag=True,
            codex_config=codex_toml,
            claude_config=claude_json,
            antigravity_config=ag_json,
            reembed=True,
            store_path=store_dir,
            reembed_provider=provider,
        )
        assert manifest["reembed"]["after_space"]["dimensions"] == [384]
        assert (launchd_dir / "com.jake.mnemosyne-embedding.plist").is_file()
        assert json.loads(ag_json.read_text(encoding="utf-8"))["mcpServers"]["memory"]["env"]["MNEMOSYNE_EMBEDDING_SOCKET"] == str(emb_sock)

        verify_eng = SqliteEngine(
            store_dir,
            adapters=RetrievalAdapters(embedding=provider, reranker=DeterministicReranker()),
        )
        try:
            res = verify_eng.retrieve("migrated host memory local socket", tenant_id="personal")
            assert any(h.id == cid for h in res.hits)
        finally:
            close_engine_safely(verify_eng)
    finally:
        server.shutdown()
        server.server_close()

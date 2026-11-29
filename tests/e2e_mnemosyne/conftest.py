"""Shared pytest fixtures for the opaque-box Mnemosyne E2E test suite."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest

from mnemosyne.retrieval import RetrievalAdapters
from tests.e2e_mnemosyne.harness import (
    DeterministicEmbeddingProvider,
    DeterministicGroundedStub,
    DeterministicReranker,
    LoopbackEmbeddingServer,
    LoopbackRerankerServer,
    close_engine_safely,
    create_local_engine,
    create_pg_engine,
    create_sqlite_engine,
    resolve_pg_dsn,
    short_unix_socket_path,
    unique_tenant_id,
    zero_egress_guard,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.policy import OperatingPolicy
    from mnemosyne.postgres_engine import PostgresEngine
    from mnemosyne.sqlite_engine import SqliteEngine


@dataclass(frozen=True, slots=True)
class EngineBundle:
    """Uniform cross-engine bundle yielded by the parametrized engine_bundle fixture."""

    backend: str
    engine: Any
    tenant_id: str
    capabilities: frozenset[str]


def _capabilities_for(backend: str) -> frozenset[str]:
    if backend == "postgres":
        return frozenset({"sql_fts", "graph_ppr_cache_table", "rls", "live_db"})
    if backend == "sqlite":
        return frozenset({"sqlite_file", "fts5"})
    return frozenset({"in_memory"})


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "allow_external_egress: opt out of the autouse zero_egress guard for a specific test",
    )
    config.addinivalue_line(
        "markers",
        "live_pg: test requires a live PostgreSQL instance (skips cleanly if unavailable)",
    )


@pytest.fixture(autouse=True)
def zero_egress(request: pytest.FixtureRequest) -> Iterator[None]:
    """Enforce zero outbound non-loopback network egress on every E2E test by default."""
    if request.node.get_closest_marker("allow_external_egress") is not None:
        yield
        return
    with zero_egress_guard():
        yield


@pytest.fixture
def e2e_tenant_id() -> str:
    """Unique per-test tenant identifier for strict isolation."""
    return unique_tenant_id("e2e")


@pytest.fixture
def deterministic_embedder() -> DeterministicEmbeddingProvider:
    return DeterministicEmbeddingProvider()


@pytest.fixture
def deterministic_reranker() -> DeterministicReranker:
    return DeterministicReranker()


@pytest.fixture
def deterministic_grounded_stub() -> DeterministicGroundedStub:
    return DeterministicGroundedStub()


@pytest.fixture
def local_engine(
    tmp_path: Path,
    deterministic_embedder: DeterministicEmbeddingProvider,
    deterministic_reranker: DeterministicReranker,
) -> Iterator[LocalMemoryEngine]:
    adapters = RetrievalAdapters(
        embedding=deterministic_embedder,
        reranker=deterministic_reranker,
    )
    engine = create_local_engine(tmp_path, adapters=adapters)
    try:
        yield engine
    finally:
        close_engine_safely(engine)


@pytest.fixture
def sqlite_engine(
    tmp_path: Path,
    deterministic_embedder: DeterministicEmbeddingProvider,
    deterministic_reranker: DeterministicReranker,
) -> Iterator[SqliteEngine]:
    adapters = RetrievalAdapters(
        embedding=deterministic_embedder,
        reranker=deterministic_reranker,
    )
    engine = create_sqlite_engine(tmp_path, adapters=adapters)
    try:
        yield engine
    finally:
        close_engine_safely(engine)


@pytest.fixture
def pg_dsn() -> str:
    dsn = resolve_pg_dsn()
    if dsn is None:
        pytest.skip(
            "Live PostgreSQL unavailable (MNEMOSYNE_POSTGRES_DSN unset or unreachable, "
            "or MNEMOSYNE_E2E_LIVE_PG=0)"
        )
    return dsn


@pytest.fixture
def pg_engine(
    pg_dsn: str,
) -> Iterator[PostgresEngine]:
    engine = create_pg_engine(pg_dsn)
    try:
        yield engine
    finally:
        close_engine_safely(engine)


@pytest.fixture
def engine_factory(
    tmp_path: Path,
    deterministic_embedder: DeterministicEmbeddingProvider,
    deterministic_reranker: DeterministicReranker,
) -> Iterator[Callable[..., Any]]:
    """Create isolated engines on demand and automatically close them on teardown."""
    created: list[Any] = []
    counter = 0

    def make(
        backend: str = "local",
        *,
        adapters: RetrievalAdapters | None = None,
        policy: OperatingPolicy | None = None,
    ) -> Any:
        nonlocal counter
        counter += 1
        eff_adapters = adapters or RetrievalAdapters(
            embedding=deterministic_embedder,
            reranker=deterministic_reranker,
        )
        if backend == "local":
            eng = create_local_engine(
                tmp_path,
                store_name=f"local-{counter}.json",
                policy=policy,
                adapters=eff_adapters,
            )
        elif backend == "sqlite":
            eng = create_sqlite_engine(
                tmp_path,
                dir_name=f"sqlite-{counter}",
                policy=policy,
                adapters=eff_adapters,
            )
        elif backend == "postgres":
            dsn = resolve_pg_dsn()
            if dsn is None:
                pytest.skip("Live PostgreSQL unavailable for postgres engine_factory")
            eng = create_pg_engine(
                dsn, policy=policy, adapters=adapters
            )
        else:
            raise ValueError(f"Unsupported engine backend: {backend!r}")
        created.append(eng)
        return eng

    try:
        yield make
    finally:
        for eng in reversed(created):
            close_engine_safely(eng)


@pytest.fixture(params=["local", "sqlite", "postgres"])
def engine_bundle(
    request: pytest.FixtureRequest,
    engine_factory: Callable[..., Any],
) -> EngineBundle:
    backend = str(request.param)
    eng = engine_factory(backend)
    return EngineBundle(
        backend=backend,
        engine=eng,
        tenant_id=unique_tenant_id(f"e2e_{backend}"),
        capabilities=_capabilities_for(backend),
    )


@pytest.fixture
def short_socket_dir() -> Iterator[Path]:
    """Provide a short (<85-byte) temporary directory under /tmp for macOS AF_UNIX sockets."""
    with short_unix_socket_path("probe.sock") as sock_path:
        yield sock_path.parent


@pytest.fixture
def short_socket_path() -> Iterator[Path]:
    """Provide a macOS-safe (<100-byte) AF_UNIX socket path under /tmp."""
    with short_unix_socket_path("e2e.sock") as sock_path:
        yield sock_path


@pytest.fixture
def loopback_reranker_server() -> Iterator[LoopbackRerankerServer]:
    with LoopbackRerankerServer() as server:
        yield server


@pytest.fixture
def loopback_embedding_server() -> Iterator[LoopbackEmbeddingServer]:
    with LoopbackEmbeddingServer() as server:
        yield server

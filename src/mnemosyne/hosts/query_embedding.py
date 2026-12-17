"""Request-owned query vectors, local Unix-socket embedding client, and vector-space guards."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from functools import cached_property
import hashlib
import json
import math
import os
from pathlib import Path
import re
import socket
import threading
from typing import Any

from mnemosyne.models import OPERATIONAL_SOURCE_TYPES, OPERATIONAL_SOURCE_TYPES_SQL


class VectorSpaceMismatchError(ValueError):
    """Raised when an embedding provider's model/dimensions do not match the store's vector space."""


@dataclass(frozen=True)
class VectorSpaceIdentity:
    """Canonical identity for one embedding vector space (never mix spaces without re-embedding)."""

    model: str
    dims: int
    provider_kind: str = "http"
    query_prefix: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("vector space model must be a non-empty string")
        if type(self.dims) is not int or self.dims <= 0:
            raise ValueError("vector space dims must be a positive integer")

    @property
    def space_id(self) -> str:
        return f"{self.model}@{self.dims}"

    def cache_scope(self, tenant_id: str = "personal") -> str:
        # Preserve exact legacy live OpenRouter Qwen3-8B 4096-d cache scope.
        if self.model == "qwen/qwen3-embedding-8b" and self.dims == 4096:
            return f"{tenant_id}-qwen3-8b-4096"
        slug = re.sub(r"[^a-z0-9]+", "-", self.model.lower()).strip("-") or "model"
        return f"{tenant_id}-{slug}-{self.dims}"


def _normalize_l2(values: Sequence[float], dims: int) -> list[float]:
    if len(values) != dims:
        raise VectorSpaceMismatchError(
            f"embedding vector has {len(values)} dimensions, expected {dims}"
        )
    clipped = [float(values[i]) for i in range(dims)]
    if any(not math.isfinite(v) for v in clipped):
        raise ValueError("embedding vector contains non-finite values")
    norm = math.sqrt(math.fsum(v * v for v in clipped))
    if norm <= 0.0:
        raise ValueError("embedding vector has zero norm")
    return [v / norm for v in clipped]


def assert_vector_space_compatible(
    expected: VectorSpaceIdentity,
    actual_dims: Sequence[int] | set[int] | int | None,
    *,
    actual_model: str | None = None,
) -> None:
    """Fail closed if persisted vectors belong to a different model or dimension space."""
    if isinstance(actual_dims, int):
        dims_set = {actual_dims} if actual_dims > 0 else set()
    elif actual_dims:
        dims_set = {int(d) for d in actual_dims if int(d) > 0}
    else:
        dims_set = set()
    if dims_set and dims_set != {expected.dims}:
        found = ", ".join(str(d) for d in sorted(dims_set))
        raise VectorSpaceMismatchError(
            f"Store contains embeddings with dimensions [{found}] which cannot be mixed with "
            f"{expected.space_id}. Run an explicit offline re-embed (embedding_service.py reembed "
            f"--confirm-reembed) before switching vector spaces."
        )
    if actual_model and actual_model.strip() and actual_model.strip() != expected.model:
        raise VectorSpaceMismatchError(
            f"Store/daemon model {actual_model!r} does not match expected vector space "
            f"{expected.space_id}. Keep vector spaces strictly separated or run an explicit re-embed."
        )


def inspect_store_vector_space(
    engine: Any,
    tenant_id: str,
    branch: str | None = "main",
) -> dict[str, Any]:
    """Inspect active embedding dimensions per table without reading or returning private text."""
    from mnemosyne.sqlite_schema import unpack_embedding

    counts_by_dim: dict[int, int] = {}
    tables_report: dict[str, dict[str, Any]] = {}
    all_branches = branch is None or branch == "ALL"

    if hasattr(engine, "_connect"):
        conn = engine._connect(tenant_id)
        if all_branches:
            queries = (
                (
                    "evidence",
                    "SELECT embedding FROM evidence WHERE tenant_id = ? "
                    "AND erased = 0 AND retired_at IS NULL AND modality = 'text' "
                    f"AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL}",
                    (tenant_id,),
                ),
                (
                    "assertions",
                    "SELECT embedding FROM assertions WHERE tenant_id = ? "
                    "AND status IN ('active', 'contested')",
                    (tenant_id,),
                ),
                (
                    "observations",
                    "SELECT embedding FROM observations WHERE tenant_id = ? "
                    "AND status = 'active'",
                    (tenant_id,),
                ),
                (
                    "preferences",
                    "SELECT embedding FROM preferences WHERE tenant_id = ? "
                    "AND COALESCE(json_extract(record, '$.status'), 'active') = 'active'",
                    (tenant_id,),
                ),
                (
                    "knowledge_pages",
                    "SELECT embedding FROM knowledge_pages WHERE tenant_id = ? "
                    "AND status = 'active'",
                    (tenant_id,),
                ),
            )
        else:
            queries = (
                (
                    "evidence",
                    "SELECT embedding FROM evidence WHERE tenant_id = ? AND branch = ? "
                    "AND erased = 0 AND retired_at IS NULL AND modality = 'text' "
                    f"AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL}",
                    (tenant_id, branch),
                ),
                (
                    "assertions",
                    "SELECT embedding FROM assertions WHERE tenant_id = ? AND branch = ? "
                    "AND status IN ('active', 'contested')",
                    (tenant_id, branch),
                ),
                (
                    "observations",
                    "SELECT embedding FROM observations WHERE tenant_id = ? AND branch = ? "
                    "AND status = 'active'",
                    (tenant_id, branch),
                ),
                (
                    "preferences",
                    "SELECT embedding FROM preferences WHERE tenant_id = ? "
                    "AND COALESCE(json_extract(record, '$.status'), 'active') = 'active'",
                    (tenant_id,),
                ),
                (
                    "knowledge_pages",
                    "SELECT embedding FROM knowledge_pages WHERE tenant_id = ? AND branch = ? "
                    "AND status = 'active'",
                    (tenant_id, branch),
                ),
            )
        lock = getattr(engine, "_lock", None)
        for table, sql, params in queries:
            try:
                if lock is not None:
                    with lock:
                        rows = conn.execute(sql, params).fetchall()
                else:
                    rows = conn.execute(sql, params).fetchall()
            except Exception:
                tables_report[table] = {"embedded": 0, "unembedded": 0, "dims": []}
                continue
            embedded = 0
            unembedded = 0
            t_dims: set[int] = set()
            for row in rows:
                blob = row[0]
                if blob is None:
                    unembedded += 1
                    continue
                vec = unpack_embedding(blob)
                if not vec:
                    unembedded += 1
                    continue
                dim = len(vec)
                embedded += 1
                t_dims.add(dim)
                counts_by_dim[dim] = counts_by_dim.get(dim, 0) + 1
            tables_report[table] = {
                "embedded": embedded,
                "unembedded": unembedded,
                "dims": sorted(t_dims),
            }
    else:
        exported = engine.export_tenant(tenant_id)
        ev_embedded = 0
        ev_unembedded = 0
        ev_dims: set[int] = set()
        for row in exported.get("evidence", []):
            if (not all_branches and row.get("branch", "main") != branch) or row.get("erased") or row.get("retired_at"):
                continue
            if row.get("source_type") in OPERATIONAL_SOURCE_TYPES:
                continue
            emb = row.get("embedding")
            if emb:
                dim = len(emb)
                ev_embedded += 1
                ev_dims.add(dim)
                counts_by_dim[dim] = counts_by_dim.get(dim, 0) + 1
            else:
                ev_unembedded += 1
        tables_report["evidence"] = {
            "embedded": ev_embedded,
            "unembedded": ev_unembedded,
            "dims": sorted(ev_dims),
        }

    dims_sorted = sorted(counts_by_dim)
    return {
        "tenant_id": tenant_id,
        "branch": "ALL" if all_branches else branch,
        "dimensions": dims_sorted,
        "counts_by_dim": counts_by_dim,
        "tables": tables_report,
        "mixed": len(dims_sorted) > 1,
    }


_DEFAULT_LOCAL_MODEL = "BAAI/bge-small-en-v1.5"
_DEFAULT_LOCAL_DIMS = 384
_DEFAULT_LOCAL_DIMS_BY_MODEL: dict[str, int] = {
    "Qwen/Qwen3-Embedding-0.6B": 1024,
    "google/embeddinggemma-300m": 768,
    "BAAI/bge-small-en-v1.5": 384,
}
_DEFAULT_LOCAL_QUERY_PREFIXES: dict[str, str] = {
    "BAAI/bge-small-en-v1.5": "Represent this sentence for searching relevant passages: ",
    "Qwen/Qwen3-Embedding-0.6B": (
        "Instruct: Given a query, retrieve relevant passages that answer the query\nQuery: "
    ),
    "google/embeddinggemma-300m": "task: search result | query: ",
}


def _parse_positive_int(raw: str, name: str) -> int:
    stripped = raw.strip()
    if not stripped or not stripped.isdigit():
        raise ValueError(f"{name} must be a positive integer")
    value = int(stripped)
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _parse_positive_float(raw: str, name: str) -> float:
    stripped = raw.strip()
    if not stripped:
        raise ValueError(f"{name} must be a positive finite float")
    value = float(stripped)
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(f"{name} must be a positive finite float")
    return value


@dataclass(frozen=True)
class UnixSocketEmbeddingProvider:
    """Zero-egress local embedding client over a private 0600 Unix domain socket.

    Frozen dataclass so ``dataclasses.replace(provider, timeout_seconds=...)`` works
    identically to :class:`HttpEmbeddingProvider` inside ``recall_server.py``.
    """

    socket_path: str
    model: str = _DEFAULT_LOCAL_MODEL
    dims: int = _DEFAULT_LOCAL_DIMS
    query_prefix: str = _DEFAULT_LOCAL_QUERY_PREFIXES[_DEFAULT_LOCAL_MODEL]
    timeout_seconds: float = 5.0
    name: str = "unix-local-embedding"
    max_batch: int = 64
    verify_space: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.socket_path, str) or not self.socket_path.strip():
            raise ValueError("socket_path must be a non-empty string")
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("model must be a non-empty string")
        if type(self.dims) is not int or self.dims <= 0:
            raise ValueError("dims must be a positive integer")
        if (
            not isinstance(self.timeout_seconds, (int, float))
            or isinstance(self.timeout_seconds, bool)
            or not math.isfinite(float(self.timeout_seconds))
            or float(self.timeout_seconds) <= 0.0
        ):
            raise ValueError("timeout_seconds must be a positive finite number")
        if type(self.max_batch) is not int or self.max_batch <= 0:
            raise ValueError("max_batch must be a positive integer")

    @classmethod
    def from_env(
        cls,
        *,
        prefix: str = "MNEMOSYNE",
        state_dir: str | Path | None = None,
    ) -> UnixSocketEmbeddingProvider:
        """Build a zero-egress UnixSocketEmbeddingProvider strictly from local env settings."""
        if state_dir is not None:
            default_state = Path(state_dir).expanduser()
        else:
            default_state = Path(
                os.environ.get(f"{prefix}_HOST_STATE", Path.home() / ".local/state/mnemosyne")
            ).expanduser()
        raw_socket = os.environ.get(f"{prefix}_EMBEDDING_SOCKET")
        if raw_socket is None:
            socket_path = str(default_state / "embedding.sock")
        else:
            socket_path = os.path.expanduser(raw_socket.strip())
            if not socket_path:
                raise ValueError(f"{prefix}_EMBEDDING_SOCKET must not be empty when set")
        raw_model = os.environ.get(f"{prefix}_EMBEDDING_MODEL")
        model = _DEFAULT_LOCAL_MODEL if raw_model is None else raw_model.strip()
        if not model:
            raise ValueError(f"{prefix}_EMBEDDING_MODEL must not be empty when set")
        raw_dims = os.environ.get(f"{prefix}_EMBEDDING_DIMS")
        dims = (
            _DEFAULT_LOCAL_DIMS_BY_MODEL.get(model, _DEFAULT_LOCAL_DIMS)
            if raw_dims is None
            else _parse_positive_int(raw_dims, f"{prefix}_EMBEDDING_DIMS")
        )
        raw_prefix = os.environ.get(f"{prefix}_EMBEDDING_QUERY_PREFIX")
        if raw_prefix is not None:
            query_prefix = raw_prefix
        else:
            query_prefix = _DEFAULT_LOCAL_QUERY_PREFIXES.get(model, "")
        raw_timeout = os.environ.get(f"{prefix}_LOCAL_EMBEDDING_TIMEOUT")
        timeout_seconds = (
            5.0
            if raw_timeout is None
            else _parse_positive_float(raw_timeout, f"{prefix}_LOCAL_EMBEDDING_TIMEOUT")
        )
        return cls(
            socket_path=socket_path,
            model=model,
            dims=dims,
            query_prefix=query_prefix,
            timeout_seconds=timeout_seconds,
        )

    @cached_property
    def vector_space(self) -> VectorSpaceIdentity:
        return VectorSpaceIdentity(
            model=self.model,
            dims=self.dims,
            provider_kind="local_unix",
            query_prefix=self.query_prefix,
        )

    def _rpc(self, payload: dict[str, Any]) -> dict[str, Any]:
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(self.timeout_seconds)
            client.connect(os.path.expanduser(self.socket_path))
            client.sendall(encoded)
            raw = client.makefile("rb").readline(16 << 20)
        if not raw:
            raise ConnectionError("local embedding daemon closed connection without a reply")
        try:
            reply = json.loads(raw)
        except ValueError as exc:
            raise ValueError("local embedding daemon returned malformed JSON") from exc
        if not isinstance(reply, dict):
            raise ValueError("local embedding daemon reply must be a JSON object")
        if "error" in reply:
            if reply["error"] == "vector_space_mismatch":
                raise VectorSpaceMismatchError(f"local embedding daemon error: {reply['error']}")
            raise RuntimeError(f"local embedding daemon error: {reply['error']}")
        return reply

    def _check_reply_space(self, reply: dict[str, Any]) -> None:
        if not self.verify_space:
            return
        reply_model = reply.get("model")
        reply_dims = reply.get("dimensions")
        if isinstance(reply_model, str) and reply_model and reply_model != self.model:
            raise VectorSpaceMismatchError(
                f"Local embedding daemon serves {reply_model!r}, expected {self.model!r}."
            )
        if type(reply_dims) is int and reply_dims != self.dims:
            raise VectorSpaceMismatchError(
                f"Local embedding daemon returned dims={reply_dims}, expected {self.dims}."
            )

    def health(self) -> dict[str, Any]:
        reply = self._rpc({"op": "health"})
        self._check_reply_space(reply)
        return reply

    def _embed_one(self, text: str, *, sensitive: bool) -> list[float]:
        if not isinstance(text, str) or not text:
            raise ValueError("embedding input must be a non-empty string")
        reply = self._rpc(
            {
                "op": "embed",
                "input": text,
                "model": self.model,
                "dimensions": self.dims,
                "sensitive": sensitive,
            }
        )
        self._check_reply_space(reply)
        raw_vec = reply.get("embedding")
        if not isinstance(raw_vec, list):
            raise ValueError("local embedding daemon response missing embedding vector")
        return _normalize_l2(raw_vec, self.dims)

    def embed(self, text: str) -> list[float]:
        return self._embed_one(text, sensitive=False)

    def embed_sensitive(self, text: str) -> list[float]:
        return self._embed_one(text, sensitive=True)

    def embed_many(self, texts: Sequence[str], *, sensitive: bool = False) -> list[list[float]]:
        items = list(texts)
        if not items:
            return []
        if any(not isinstance(item, str) or not item for item in items):
            raise ValueError("embedding batch inputs must be non-empty strings")
        step = max(1, int(self.max_batch))
        out: list[list[float]] = []
        for start in range(0, len(items), step):
            chunk = items[start : start + step]
            reply = self._rpc(
                {
                    "op": "embed",
                    "input": chunk,
                    "model": self.model,
                    "dimensions": self.dims,
                    "sensitive": sensitive,
                }
            )
            self._check_reply_space(reply)
            data = reply.get("data")
            if not isinstance(data, list) or len(data) != len(chunk):
                raise ValueError("local embedding daemon returned mismatched batch size")
            ordered = sorted(data, key=lambda row: int(row["index"]))
            for expected_idx, row in enumerate(ordered):
                if int(row.get("index", -1)) != expected_idx:
                    raise ValueError("local embedding daemon returned out-of-order batch indices")
                out.append(_normalize_l2(row["embedding"], self.dims))
        return out

    def embed_query(self, query: str) -> list[float]:
        if not isinstance(query, str) or not query:
            raise ValueError("query must be a non-empty string")
        prefix = self.query_prefix
        text = query if (not prefix or query.startswith(prefix)) else prefix + query
        return self.embed(text)

    def embed_query_sensitive(self, query: str) -> list[float]:
        if not isinstance(query, str) or not query:
            raise ValueError("query must be a non-empty string")
        prefix = self.query_prefix
        text = query if (not prefix or query.startswith(prefix)) else prefix + query
        return self.embed_sensitive(text)


def local_embedding_provider_from_env(
    prefix: str = "MNEMOSYNE",
    *,
    state_dir: str | Path | None = None,
) -> UnixSocketEmbeddingProvider:
    """Convenience factory returning a zero-egress :class:`UnixSocketEmbeddingProvider` from env."""
    return UnixSocketEmbeddingProvider.from_env(prefix=prefix, state_dir=state_dir)


OPENROUTER_QWEN3_8B_MODEL = "qwen/qwen3-embedding-8b"
OPENROUTER_QWEN3_8B_URL = "https://openrouter.ai/api/v1/embeddings"
OPENROUTER_QWEN3_8B_QUERY_PREFIX = (
    "Instruct: Given a query, retrieve relevant passages that answer the query\nQuery: "
)
OPENROUTER_QWEN3_MRL_DIMS = (4096, 2048, 1024, 512, 256)


def build_openrouter_mrl_provider(
    *,
    api_key: str,
    dims: int = 4096,
    model: str = OPENROUTER_QWEN3_8B_MODEL,
    url: str = OPENROUTER_QWEN3_8B_URL,
    cache_path: str | None = None,
    tenant_id: str = "personal",
    timeout_seconds: float = 60.0,
    provider_order: Sequence[str] = ("SiliconFlow", "Nebius"),
) -> tuple[Any, VectorSpaceIdentity]:
    """Build an OpenRouter Qwen3-8B provider (4096-d legacy or opt-in MRL-1024) with isolated scope."""
    from mnemosyne.retrieval import HttpEmbeddingProvider

    if model == OPENROUTER_QWEN3_8B_MODEL and dims not in OPENROUTER_QWEN3_MRL_DIMS:
        raise ValueError(
            f"Unsupported Qwen3-8B MRL dimension {dims}; expected one of {OPENROUTER_QWEN3_MRL_DIMS}"
        )
    space = VectorSpaceIdentity(
        model=model,
        dims=dims,
        provider_kind="openrouter",
        query_prefix=OPENROUTER_QWEN3_8B_QUERY_PREFIX,
    )
    extra: dict[str, Any] = {
        "provider": {"order": list(provider_order), "allow_fallbacks": True},
    }
    if dims != 4096:
        extra["dimensions"] = dims
    provider = HttpEmbeddingProvider(
        url,
        model=model,
        api_key=api_key,
        dims=dims,
        query_prefix=space.query_prefix,
        timeout_seconds=timeout_seconds,
        cache_path=cache_path,
        cache_scope=space.cache_scope(tenant_id),
        extra_body_json=json.dumps(extra, separators=(",", ":")),
    )
    return provider, space


@dataclass(slots=True)
class _QueryWork:
    # Most requests have a single reader. Allocate a condition only on contention.
    shared: Future[tuple[float, ...]] | None = None


class ScopedQueryEmbeddingProvider:
    """Share query work inside one facade, optionally using an owner's cache.

    Supports thread-safe in-flight deduplication so background query prefetch
    and downstream wiki/vector retrieval share a single provider call. Source
    embeddings retain the wrapped provider's public/private policy; private
    page content is never entered into this query cache. Cache entries are
    scoped by vector space (model + dims) so switching models never mixes vectors.
    """

    _MAX_QUERIES = 256

    def __init__(self, provider, *, owner_query_cache=False):
        self._lock = threading.Lock()
        self._prefetch_pool: ThreadPoolExecutor | None = None
        self.owner_query_cache = owner_query_cache
        self._digest = hashlib.sha256(os.urandom(32))
        self.provider = provider

    @property
    def provider(self):
        return self._provider

    @provider.setter
    def provider(self, provider):
        # Running requests finish for their own readers. A queued request may
        # neither start on a different service nor publish into its cache.
        with self._lock:
            self._provider = provider
            self._queries: OrderedDict[tuple[str, int, str, bytes], tuple[float, ...]] = OrderedDict()
            self._inflight: dict[tuple[str, int, str, bytes], _QueryWork | None] = {}

    def __getattr__(self, name):
        return getattr(self.provider, name)

    @property
    def vector_space(self) -> VectorSpaceIdentity | None:
        space = getattr(self.provider, "vector_space", None)
        if isinstance(space, VectorSpaceIdentity):
            return space
        model = getattr(self.provider, "model", None) or getattr(self.provider, "name", None)
        dims = getattr(self.provider, "dims", None)
        if isinstance(model, str) and model and type(dims) is int and dims > 0:
            return VectorSpaceIdentity(
                model=model,
                dims=dims,
                query_prefix=str(getattr(self.provider, "query_prefix", "") or ""),
            )
        return None

    def embed(self, text):
        return self.provider.embed(text)

    def embed_sensitive(self, text):
        return self.provider.embed_sensitive(text)

    def embed_many(self, texts: Sequence[str]):
        if hasattr(self.provider, "embed_many"):
            return self.provider.embed_many(texts)
        return [self.provider.embed(text) for text in texts]

    def _query(self, text, *, prefetch=False, queued=None):
        with self._lock:
            provider, pending = self._provider, self._inflight
            if queued is None:
                prefix = getattr(provider, "query_prefix", "") or ""
                if prefix:
                    text = text.removeprefix(prefix)
                # Never retain raw prompts in the LRU or rebuild a long
                # prefixed prompt for a cache hit.
                digest = self._digest.copy()
                digest.update(text.encode("utf-8", "surrogatepass"))
                space = getattr(provider, "vector_space", None)
                if not isinstance(space, VectorSpaceIdentity):
                    space = provider
                model = getattr(space, "model", None) or getattr(space, "name", "")
                key = model, getattr(space, "dims", 0), prefix, digest.digest()
                cached = self._queries.get(key)
                if cached is not None:
                    self._queries.move_to_end(key)
                    return None if prefetch else list(cached)
                if prefetch:
                    if key not in pending:
                        if self._prefetch_pool is None:
                            self._prefetch_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="query-embed-prefetch")
                        self._prefetch_pool.submit(self._query, text, queued=(pending, key))
                        pending[key] = None
                    return
            else:
                generation, key = queued
                # A foreground caller can claim queued work before a worker is free.
                if generation is not pending or key not in pending or pending[key] is not None:
                    return
            job = pending.get(key)
            if job is None:
                pending[key] = job = _QueryWork()
                waiter = None
            else:
                if job.shared is None:
                    job.shared = Future()
                waiter = job.shared
        if waiter is not None:
            # The caller's budget never cancels another client's request.
            return list(waiter.result(timeout=getattr(provider, "timeout_seconds", None)))
        try:
            embed = provider.embed if self.owner_query_cache else provider.embed_sensitive
            vector = tuple(embed(key[2] + text))
        except BaseException as error:
            with self._lock:
                del pending[key]
            if job.shared is not None:
                job.shared.set_exception(error)
            raise
        with self._lock:
            del pending[key]
            if pending is self._inflight:
                self._queries[key] = vector
                if len(self._queries) > self._MAX_QUERIES:
                    self._queries.popitem(last=False)
        if job.shared is not None:
            job.shared.set_result(vector)
        if queued is None:
            return list(vector)

    def prefetch_query(self, text: str) -> None:
        """Queue at most one copy per query, even if both workers are busy."""
        if isinstance(text, str) and text.strip():
            self._query(text, prefetch=True)

    def embed_query(self, text):
        return self._query(text)

    def embed_query_sensitive(self, text):
        """Explicit query channel; source strings can never impersonate it."""
        return self.embed_query(text)

    def close(self) -> None:
        with self._lock:
            pool = self._prefetch_pool
            self._prefetch_pool = None
            self._inflight = {}
            self._queries.clear()
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

"""Quantized two-stage vector prefiltering and local dense/reranker auto-discovery.

Provides:
1. ``QuantizedVectorIndex``:
   - 1-bit packed binary codes (Hamming similarity, 32x smaller than fp32 before padding)
   - Symmetric ``int8`` scalar quantization (4x smaller than fp32)
   - Cosine rescoring of float32 vectors with double-precision accumulators; ``int8_rescore`` (what
     ``auto`` uses with native acceleration) widens the shortlist for near ties.
     The binary stage is explicit opt-in
     (``binary_int8_rescore``) and its recall depends on the data.
   - Deterministic binary serialization (``to_bytes`` / ``from_bytes``) and erasure-safe ``remove_ids``
2. Local adapter auto-discovery (``discover_local_embedding_provider``,
   ``discover_local_reranker``, ``auto_local_retrieval_adapters``):
   - Discovers explicitly named cached ``fastembed`` models with ``local_files_only``
     or loopback-only local daemons (e.g. ``127.0.0.1:8766`` cross-encoder, ``127.0.0.1:8765`` embedding)
     and falls back deterministically to ``HashingEmbeddingProvider`` / ``LocalSimilarityReranker``.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import struct
import threading
import urllib.parse
import urllib.request
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    import numpy as np
else:
    try:
        import numpy as np
    except ImportError:  # Base installs may discover HTTP models without NumPy.
        np = None

from mnemosyne import text as text_kernels
from mnemosyne.network_safety import (
    safe_urlopen,
    validate_fetch_url,
)
from mnemosyne.retrieval import (
    EmbeddingProvider,
    HashingEmbeddingProvider,
    HttpEmbeddingProvider,
    HttpReranker,
    LocalSimilarityReranker,
    Reranker,
    RetrievalAdapters,
)

QuantizedMode = Literal["auto", "exact", "int8_rescore", "binary_int8_rescore"]

if np is not None and not hasattr(np, "bitwise_count"):
    _POPCOUNT_LUT = np.array([i.bit_count() for i in range(256)], dtype=np.uint8)
_SERIAL_MAGIC = b"MNQ1"


def _l2_normalize_rows(mat: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    return np.divide(mat, norms, out=np.zeros_like(mat, dtype=np.float32), where=norms > 1e-12)


def _l2_normalize_vec(vec: Sequence[float] | np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-12 or not math.isfinite(norm):
        return np.zeros_like(arr, dtype=np.float32)
    return (arr / norm).astype(np.float32, copy=False)


def _quantize_int8_rows(unit_f32: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    if unit_f32.size == 0:
        return (
            np.empty(unit_f32.shape, dtype=np.int8),
            np.empty((unit_f32.shape[0],), dtype=np.float32),
        )
    max_abs = np.max(np.abs(unit_f32), axis=1)
    scales = np.where(max_abs > 1e-8, max_abs / 127.0, 1.0 / 127.0).astype(np.float32)
    q = unit_f32 / scales[:, None]
    np.rint(q, out=q)
    np.clip(q, -127.0, 127.0, out=q)
    return q.astype(np.int8), scales


def _pack_binary_rows(unit_f32: np.ndarray) -> np.ndarray:
    return np.packbits(unit_f32 > 0, axis=1)


def _shortlist(pool, costs, budget, k=1, margin=0):
    """Keep all boundary ties. A coarse match can hide the best exact score."""
    if margin:
        ranked = np.partition(costs, (k - 1, budget - 1))
        cutoff = max(ranked[budget - 1], ranked[k - 1] + margin)
    else:
        cutoff = np.partition(costs, budget - 1)[budget - 1]
    keep = costs <= cutoff
    if keep.all():
        return pool
    return np.flatnonzero(keep) if pool is None else pool[keep]


class QuantizedVectorIndex:
    """Two-/three-stage quantized vector index with exact float32 rescoring.

    Maintains aligned arrays for ``ids``, 1-bit packed sign bits, symmetric per-row
    ``int8`` codes + scales, and exact L2-normalized ``float32`` vectors (optional on
    deserialization when operating purely from int8 reconstruction).
    """

    def __init__(
        self,
        dims: int,
        *,
        int8_oversample: int = 4,
        int8_min_candidates: int = 64,
        binary_oversample: int = 16,
        binary_min_candidates: int = 256,
    ) -> None:
        if np is None:
            raise ImportError("QuantizedVectorIndex requires the optional numpy dependency")
        if dims <= 0:
            raise ValueError("dims must be positive")
        self.dims = int(dims)
        self.int8_oversample = max(1, int(int8_oversample))
        self.int8_min_candidates = max(8, int(int8_min_candidates))
        self.binary_oversample = max(2, int(binary_oversample))
        self.binary_min_candidates = max(32, int(binary_min_candidates))

        self._ids: list[str] = []
        self._id_to_pos: dict[str, int] = {}
        self._f32 = np.empty((0, self.dims), dtype=np.float32)
        self._int8 = np.empty((0, self.dims), dtype=np.int8)
        self._scales = np.empty((0,), dtype=np.float32)
        self._binary = np.empty((0, (self.dims + 7) // 8), dtype=np.uint8)
        self._native: Any = None

    def _ensure_native(self) -> Any:
        native_cls = getattr(text_kernels.NATIVE, "NativeQuantizedIndex", None)
        # Older wheels can discard the true nearest neighbor at a coarse cutoff.
        if not getattr(native_cls, "PRECISE_COSINE", False) or not self._ids:
            return None
        if self._native is None:
            # Share immutable, contiguous buffers across NumPy and detached Rust workers.
            # Copy one matrix at a time so the temporary peak is bounded by the larger one.
            def freeze(rows, dtype):
                if isinstance(rows.base, bytes) and rows.dtype == dtype and rows.nbytes == len(rows.base):
                    return rows  # Already backed by a single packed section from from_bytes().
                return np.ndarray(rows.shape, dtype=dtype, buffer=rows.astype(dtype, copy=False).tobytes())

            self._f32 = freeze(self._f32, "<f4")
            self._int8 = freeze(self._int8, np.int8)
            self._native = native_cls.from_packed_buffers(
                self.dims,
                len(self._ids),
                self._binary.tobytes(),
                self._int8.base,
                self._scales.astype("<f4", copy=False).tobytes(),
                self._f32.base,
            )
        return self._native

    def __len__(self) -> int:
        return len(self._ids)

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(self._ids)

    def memory_bytes(self) -> dict[str, int]:
        """Report byte footprint per representation tier."""
        return {
            "binary_bytes": int(self._binary.nbytes),
            "int8_bytes": int(self._int8.nbytes + self._scales.nbytes),
            "float32_bytes": int(self._f32.nbytes),
        }

    @classmethod
    def from_vectors(
        cls,
        ids: Sequence[str],
        vectors: Sequence[Sequence[float]] | np.ndarray,
        **kwargs: Any,
    ) -> QuantizedVectorIndex:
        if np is None:
            raise ImportError("QuantizedVectorIndex requires the optional numpy dependency")
        arr = np.asarray(vectors, dtype=np.float32)
        if arr.ndim != 2 or arr.shape[0] != len(ids):
            raise ValueError("vectors must be a 2D array aligned with ids")
        idx = cls(dims=int(arr.shape[1]), **kwargs)
        idx.add_many(ids, arr)
        return idx

    def add_many(
        self,
        ids: Sequence[str],
        vectors: Sequence[Sequence[float]] | np.ndarray,
    ) -> None:
        """Insert or update vectors by ID, preserving deterministic order."""
        if len(ids) == 0:
            return
        arr = np.asarray(vectors, dtype=np.float32)
        if arr.ndim != 2 or arr.shape[0] != len(ids) or arr.shape[1] != self.dims:
            raise ValueError(
                f"expected shape ({len(ids)}, {self.dims}), got {arr.shape}"
            )
        unit = _l2_normalize_rows(arr)
        q_i8, scales = _quantize_int8_rows(unit)
        b_u8 = _pack_binary_rows(unit)

        # Last write wins. A first build with distinct IDs can reuse the
        # newly normalized arrays without copying the entire matrix again.
        positions = {str(item_id): i for i, item_id in enumerate(ids)}
        if not self._ids and len(positions) == len(ids):
            self._ids = list(positions)
            self._id_to_pos = positions
            self._f32, self._int8, self._scales, self._binary = unit, q_i8, scales, b_u8
        else:
            added, updates, source = [], [], []
            for key, row in positions.items():
                if key in self._id_to_pos:
                    updates.append(self._id_to_pos[key])
                    source.append(row)
                else:
                    self._id_to_pos[key] = len(self._ids)
                    self._ids.append(key)
                    added.append(row)
            for name, data in (("_f32", unit), ("_int8", q_i8), ("_scales", scales), ("_binary", b_u8)):
                current = getattr(self, name)
                if added:
                    current = np.concatenate((current, data[added]))
                elif not current.flags.writeable:
                    current = current.copy()
                if updates:
                    current[updates] = data[source]
                setattr(self, name, current)
        self._native = None

    def remove_ids(self, ids_to_remove: Sequence[str] | set[str]) -> int:
        """Physically purge vector rows for erased/redacted items."""
        remove_set = {str(x) for x in ids_to_remove} & self._id_to_pos.keys()
        if not remove_set:
            return 0
        keep_mask = np.array(
            [item_id not in remove_set for item_id in self._ids], dtype=bool
        )
        self._ids = [item_id for item_id in self._ids if item_id not in remove_set]
        self._id_to_pos = {item_id: i for i, item_id in enumerate(self._ids)}
        self._f32 = self._f32[keep_mask]
        self._int8 = self._int8[keep_mask]
        self._scales = self._scales[keep_mask]
        self._binary = self._binary[keep_mask]
        self._native = None
        return len(remove_set)

    def search(
        self,
        query_vec: Sequence[float] | np.ndarray,
        k: int = 10,
        *,
        mode: QuantizedMode = "auto",
        allowed_ids: set[str] | None = None,
        min_score: float = 0.0,
    ) -> list[tuple[str, float]]:
        """Return ``(id, exact_cosine_score)`` pairs sorted descending."""
        n = len(self._ids)
        if k <= 0 or n == 0:
            return []
        q_f32 = _l2_normalize_vec(query_vec)
        if q_f32.shape[0] != self.dims:
            raise ValueError(
                f"query vector dims {q_f32.shape[0]} != index dims {self.dims}"
            )
        if not np.any(q_f32):
            return []

        candidate_idx = None
        if allowed_ids is not None:
            positions = self._id_to_pos
            candidate_idx = [pos for key in allowed_ids if (pos := positions.get(key)) is not None]
            if not candidate_idx:
                return []

        active_n = len(candidate_idx) if candidate_idx is not None else n
        native_idx = self._ensure_native()
        # NumPy's optimized float matrix product avoids int32 promotion.
        # Hamming search is opt-in because it can miss dense neighbors.
        chosen_mode = mode
        if mode == "auto":
            chosen_mode = "int8_rescore" if native_idx is not None and active_n >= 64 else "exact"

        bin_budget = max(self.binary_oversample * k, self.binary_min_candidates)
        i8_budget = max(self.int8_oversample * k, self.int8_min_candidates)
        if native_idx is not None:
            raw_pairs = native_idx.search(
                np.ascontiguousarray(q_f32, dtype="<f4").tobytes(),
                int(k),
                str(chosen_mode),
                candidate_idx,
                float(min_score),
                int(bin_budget),
                int(i8_budget),
            )
            scored_pairs = [(self._ids[pos], float(val)) for pos, val in raw_pairs]
            scored_pairs.sort(key=lambda pair: (-pair[1], pair[0]))
            return scored_pairs[:k]

        pool = None if candidate_idx is None else np.sort(np.asarray(candidate_idx, dtype=np.intp))
        if chosen_mode == "binary_int8_rescore" and bin_budget < active_n:
            bits = self._binary if pool is None else self._binary[pool]
            xor = np.bitwise_xor(bits, np.packbits(q_f32 > 0))
            counts = np.bitwise_count(xor, out=xor) if hasattr(np, "bitwise_count") else _POPCOUNT_LUT[xor]
            distance = counts.sum(axis=1, dtype=np.int32)
            pool = _shortlist(pool, distance, bin_budget)
            active_n = n if pool is None else pool.size

        if (chosen_mode in {"int8_rescore", "binary_int8_rescore"} and i8_budget < active_n
                and self.dims <= (2**31 - 1) // (128 * 127)):
            query, scale = _quantize_int8_rows(q_f32[None, :])
            rows = self._int8 if pool is None else self._int8[pool]
            scales = self._scales if pool is None else self._scales[pool]
            dots = np.matmul(rows, query[0], dtype=np.int32)
            # Allow for both endpoints of the quantization error interval.
            half = math.sqrt(self.dims) * 0.5001
            a, b = half * float(scales.max()), half * float(scale[0])
            error = a + b + a * b + 4 * self.dims * np.finfo(np.float32).eps
            costs = -dots.astype(np.float32) * (scales * scale[0])
            pool = _shortlist(pool, costs, i8_budget, k, 2 * error)

        # A rounded unit vector need not have length one. Only the contenders
        # need a second pass, but either side of the cutoff can move.
        rows = self._f32 if pool is None else self._f32[pool]
        if len(rows) > k:
            coarse = rows @ q_f32
            error = 4.0 * self.dims * np.finfo(np.float32).eps
            cutoff = max(min_score - error, np.partition(coarse, -k)[-k] - 2 * error)
            pos = np.flatnonzero(coarse >= cutoff)
            if len(pos) < len(rows):
                rows = rows[pos]
                pool = pos if pool is None else pool[pos]
        scores = np.einsum("ij,j->i", rows, q_f32, dtype=np.float64)
        norm = np.einsum("ij,ij->i", rows, rows, dtype=np.float64)
        norm *= np.einsum("i,i->", q_f32, q_f32, dtype=np.float64)
        np.sqrt(norm, out=norm)
        np.divide(scores, norm, out=scores, where=norm > 0)
        np.clip(scores, -1., 1., out=scores)
        eligible = scores > min_score
        if np.count_nonzero(eligible) > k:
            valid = scores[eligible]
            valid.partition(-k)
            eligible &= scores >= valid[-k]
        pos = np.flatnonzero(eligible)
        rows = pos if pool is None else pool[pos]
        pairs = [(self._ids[i], score) for i, score in zip(rows.tolist(), scores[pos].tolist())]
        pairs.sort(key=lambda pair: (-pair[1], pair[0]))
        return pairs[:k]

    def to_bytes(self, *, include_float32: bool = True) -> bytes:
        """Serialize quantized index to compact deterministic bytes."""
        header = json.dumps(
            {
                "dims": self.dims,
                "count": len(self._ids),
                "include_float32": bool(include_float32),
                "int8_oversample": self.int8_oversample,
                "int8_min_candidates": self.int8_min_candidates,
                "binary_oversample": self.binary_oversample,
                "binary_min_candidates": self.binary_min_candidates,
                "ids": self._ids,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        parts = [
            _SERIAL_MAGIC,
            struct.pack("<I", len(header)),
            header,
            np.ascontiguousarray(self._binary),
            np.ascontiguousarray(self._int8),
            np.ascontiguousarray(self._scales, dtype="<f4"),
        ]
        if include_float32:
            parts.append(np.ascontiguousarray(self._f32, dtype="<f4"))
        return b"".join(parts)

    @classmethod
    def from_bytes(cls, payload: bytes) -> QuantizedVectorIndex:
        """Restore ``QuantizedVectorIndex`` from ``to_bytes()`` output."""
        if len(payload) < 8 or payload[:4] != _SERIAL_MAGIC:
            raise ValueError("invalid quantized vector index magic header")
        header_len = struct.unpack("<I", payload[4:8])[0]
        offset = 8 + header_len
        if len(payload) < offset:
            raise ValueError("truncated quantized vector index header")
        meta = json.loads(payload[8:offset].decode("utf-8"))
        dims = int(meta["dims"])
        count = int(meta["count"])
        include_f32 = bool(meta.get("include_float32", True))
        idx = cls(
            dims=dims,
            int8_oversample=int(meta.get("int8_oversample", 4)),
            int8_min_candidates=int(meta.get("int8_min_candidates", 64)),
            binary_oversample=int(meta.get("binary_oversample", 16)),
            binary_min_candidates=int(meta.get("binary_min_candidates", 256)),
        )
        idx._ids = [str(x) for x in meta["ids"]]
        if len(idx._ids) != count:
            raise ValueError("quantized vector index id count mismatch")
        idx._id_to_pos = {item_id: i for i, item_id in enumerate(idx._ids)}
        if len(idx._id_to_pos) != count:
            raise ValueError("duplicate quantized vector index id")

        bin_width = (dims + 7) // 8
        row_bytes = bin_width + dims + 4 + (4 * dims if include_f32 else 0)
        if len(payload) != offset + count * row_bytes:
            raise ValueError("quantized vector index payload size mismatch")

        def read(dtype, *shape):
            nonlocal offset
            start = offset
            offset += math.prod(shape) * np.dtype(dtype).itemsize
            return np.ndarray(shape, dtype=dtype, buffer=bytes(payload[start:offset]))

        idx._binary = read(np.uint8, count, bin_width)
        idx._int8 = read(np.int8, count, dims)
        idx._scales = read("<f4", count)
        if include_f32:
            idx._f32 = read("<f4", count, dims)
        else:
            # Reconstruct L2-normalized float32 approximation from int8 + scales
            dequant = idx._int8.astype(np.float32) * idx._scales[:, None]
            idx._f32 = _l2_normalize_rows(dequant)
        return idx


def _scan_packed(query, rows, dims, mask, bits):
    name = f"dense_scan_f{bits}_packed"
    native = getattr(text_kernels.NATIVE, name, None)
    if np is None:
        if native is None:
            raise ImportError(f"{name} requires mnemosyne_native or numpy")
        return native(struct.pack(f"<{dims}f", *map(float, query)), rows, dims, mask)

    q = np.ascontiguousarray(query, dtype="<f4").reshape(-1)
    if native is not None:
        return native(q.tobytes(), rows, dims, mask)
    if dims < 0 or q.size != dims:
        raise ValueError(f"query vector dims {q.size} != index dims {dims}")
    mat = np.frombuffer(rows, dtype=f"<f{bits // 8}").reshape(len(mask), dims)
    scores = (mat.astype(np.float32, copy=False) @ q).tolist()
    return [score if keep else None for score, keep in zip(scores, mask, strict=True)]


def dense_scan_f32_packed(
    query_vec: Sequence[float] | np.ndarray,
    rows_f32: bytes,
    dims: int,
    row_mask: bytes,
) -> list[float | None]:
    """SIMD/NEON packed float32 dot-product scan with pure-NumPy fallback."""
    return _scan_packed(query_vec, rows_f32, int(dims), row_mask, 32)


def dense_scan_f16_packed(
    query_vec: Sequence[float] | np.ndarray,
    rows_f16: bytes,
    dims: int,
    row_mask: bytes,
) -> list[float | None]:
    """SIMD/NEON packed float16 dot-product scan with pure-NumPy fallback."""
    return _scan_packed(query_vec, rows_f16, int(dims), row_mask, 16)


@dataclass(frozen=True, slots=True)
class FastEmbedLocalProvider:
    """In-process local ONNX embedding adapter via ``fastembed`` when installed."""

    _model: Any
    dims: int
    name: str = "local-fastembed"
    cache_size: int = 4096
    # embed/embed_many cache in process memory like HttpEmbeddingProvider's LRU; embed_sensitive bypasses it.
    _cache: OrderedDict = field(default_factory=OrderedDict, compare=False, repr=False)
    _lock: Any = field(default_factory=threading.Lock, compare=False, repr=False)

    def _run(self, texts: list[str], *, query: bool = False) -> list[list[float]]:
        run = getattr(self._model, "query_embed", None) if query else None
        vecs = list((run if callable(run) else self._model.embed)(texts))
        if len(vecs) != len(texts):
            raise ValueError("fastembed returned a different number of vectors than texts")
        return [_l2_normalize_vec(v).tolist() for v in vecs]

    def embed(self, text: str) -> list[float]:
        return self.embed_many([text])[0]

    def embed_many(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        with self._lock:
            found = {text: self._cache[text] for text in texts if text in self._cache}
            for text in found:
                self._cache.move_to_end(text)
        missing = [text for text in dict.fromkeys(texts) if text not in found]
        if missing:
            found.update(zip(missing, self._run(missing), strict=True))
            with self._lock:
                for text in missing:
                    self._cache[text] = found[text]
                while len(self._cache) > max(0, self.cache_size):
                    self._cache.popitem(last=False)
        return [list(found[text]) for text in texts]

    def purge_cache(self) -> None:
        """Called after source erasure, as for HttpEmbeddingProvider, so erased text does not linger."""
        with self._lock:
            self._cache.clear()

    def embed_sensitive(self, text: str) -> list[float]:
        return self._run([text])[0]  # in-process and uncached: nothing leaves or lingers

    def embed_query(self, text: str) -> list[float]:
        return self._run([text], query=True)[0]

    def embed_query_sensitive(self, text: str) -> list[float]:
        return self.embed_query(text)


def _is_loopback_url(url: str) -> bool:
    # Validate the original endpoint before urljoin can discard unsafe parts.
    if not url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        return (
            parsed.scheme in {"http", "https"}
            and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
            and parsed.username is None
            and parsed.password is None
            and not parsed.fragment
            and (parsed.port is None or 0 < parsed.port <= 65535)
        )
    except ValueError:
        return False


def _probe_loopback_json(url: str, timeout_seconds: float = 0.25) -> dict[str, Any] | None:
    if not _is_loopback_url(url) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        return None
    try:
        validated = validate_fetch_url(
            url,
            allow_insecure_localhost=True,
            purpose="local retrieval discovery",
            loopback_only=True,
        )
        req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
        with safe_urlopen(req, validated=validated, timeout=timeout_seconds) as resp:
            if resp.status != 200 or resp.headers.get_content_type() != "application/json":
                return None
            payload = resp.read(65537)
            if len(payload) > 65536:
                return None
            data = json.loads(payload.decode("utf-8"))
            return data if isinstance(data, dict) else None
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        return None


def _probe_endpoint_health(endpoint: str, timeout_seconds: float) -> dict[str, Any] | None:
    if not _is_loopback_url(endpoint):
        return None
    return _probe_loopback_json(urllib.parse.urljoin(endpoint, "/health"), timeout_seconds)


def _semantic_health_metadata(
    health: dict[str, Any] | None, capability: str, *, backends: set[str]
) -> dict[str, Any] | None:
    """A healthy web server is not evidence of a loaded semantic model."""
    if not health or health.get("status") != "ok":
        return None
    metadata = health.get(capability)
    if not isinstance(metadata, dict):
        return None
    model = metadata.get("model")
    backend = metadata.get("backend")
    if not isinstance(model, str) or not model.strip():
        return None
    if not isinstance(backend, str) or backend not in backends:
        return None
    return metadata


def _embedding_health_dims(metadata: dict[str, Any]) -> int | None:
    widths = [metadata[key] for key in ("dimensions", "dims") if key in metadata]
    if not widths or any(type(width) is not int or width <= 0 for width in widths):
        return None
    if len(set(widths)) != 1:
        return None
    return widths[0]


def load_fastembed_provider(model_name: str, *, allow_download: bool = False) -> FastEmbedLocalProvider:
    """Load a fastembed model from the local cache; only an explicit opt-in may download it."""
    if np is None:
        raise ImportError("fastembed embeddings require numpy")
    from fastembed import TextEmbedding  # type: ignore[import-not-found]

    fe_model = TextEmbedding(model_name=model_name, **({} if allow_download else {"local_files_only": True}))
    sample = np.asarray(list(fe_model.embed(["probe"]))[0], dtype=np.float32)
    if sample.ndim != 1 or not sample.size or not np.isfinite(sample).all() or not np.any(sample):
        raise ValueError("cached embedding model returned an invalid probe vector")
    return FastEmbedLocalProvider(_model=fe_model, dims=int(len(sample)), name=f"fastembed:{model_name}")


def discover_local_embedding_provider(
    *,
    default_dims: int = 256,
    probe_timeout_seconds: float = 0.25,
    allow_loopback_http: bool = True,
    allow_inprocess_onnx: bool = True,
) -> EmbeddingProvider:
    """Auto-discover a safe local dense embedding provider, falling back to hashing."""
    if allow_inprocess_onnx and np is not None:
        model_name = os.environ.get("MNEMOSYNE_FASTEMBED_MODEL", "").strip()
        if model_name:
            try:
                return load_fastembed_provider(model_name)
            except Exception:
                pass

    if allow_loopback_http:
        explicit_url = os.environ.get(
            "MNEMOSYNE_LOCAL_EMBEDDING_URL", "http://127.0.0.1:8765/v1/embeddings"
        )
        health = _probe_endpoint_health(explicit_url, probe_timeout_seconds)
        emb_meta = _semantic_health_metadata(
            health, "embedding", backends={"sentence-transformers", "fastembed"}
        )
        detected_dims = _embedding_health_dims(emb_meta) if emb_meta is not None else None
        if emb_meta is not None and detected_dims is not None:
            from mnemosyne.hosts.query_embedding import _DEFAULT_LOCAL_QUERY_PREFIXES

            reported_prefix = emb_meta.get("query_prefix")
            return HttpEmbeddingProvider(
                url=explicit_url,
                model=emb_meta["model"],
                dims=detected_dims,
                timeout_seconds=10.0,
                name=f"local-http-embedding:{emb_meta['model']}",
                loopback_only=True,
                query_prefix=reported_prefix if isinstance(reported_prefix, str)
                else _DEFAULT_LOCAL_QUERY_PREFIXES.get(emb_meta["model"], ""),
            )

    return HashingEmbeddingProvider(dims=default_dims)


def discover_local_reranker(
    *,
    fallback_embedding: EmbeddingProvider | None = None,
    probe_timeout_seconds: float = 0.25,
    allow_loopback_http: bool = True,
) -> Reranker:
    """Auto-discover a loopback cross-encoder reranker, falling back to LocalSimilarityReranker."""
    if allow_loopback_http:
        rerank_url = os.environ.get(
            "MNEMOSYNE_LOCAL_RERANKER_URL", "http://127.0.0.1:8766/rerank"
        )
        health = _probe_endpoint_health(rerank_url, probe_timeout_seconds)
        rk_meta = _semantic_health_metadata(health, "reranker", backends={"cross-encoder"})
        if rk_meta is not None:
            model_name = rk_meta["model"]
            return HttpReranker(
                url=rerank_url,
                model=model_name,
                timeout_seconds=10.0,
                name=f"local-cross-encoder:{model_name}",
                query_prefix="",
                score_kind="logit",
                loopback_only=True,
                max_query_chars=640,
            )

    emb = fallback_embedding or HashingEmbeddingProvider()
    return LocalSimilarityReranker(embedding_provider=emb)


def auto_local_retrieval_adapters(
    *,
    default_dims: int = 256,
    probe_timeout_seconds: float = 0.25,
    allow_loopback_http: bool = True,
    allow_inprocess_onnx: bool = True,
) -> RetrievalAdapters:
    """Build ``RetrievalAdapters`` using local dense/cross-encoder discovery with safe fallback."""
    embedding = discover_local_embedding_provider(
        default_dims=default_dims,
        probe_timeout_seconds=probe_timeout_seconds,
        allow_loopback_http=allow_loopback_http,
        allow_inprocess_onnx=allow_inprocess_onnx,
    )
    reranker = discover_local_reranker(
        fallback_embedding=embedding,
        probe_timeout_seconds=probe_timeout_seconds,
        allow_loopback_http=allow_loopback_http,
    )
    return RetrievalAdapters(
        embedding=embedding,
        reranker=reranker,
    )

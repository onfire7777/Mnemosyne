"""Opaque-box E2E test harness: zero-egress guard, deterministic doubles, engine/socket helpers, and payload builders."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
import contextlib
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import threading
from typing import TYPE_CHECKING, Any
import urllib.parse
import urllib.request
import uuid

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.episodic_facts import _normalize_open_predicate, _normalize_open_subject
from mnemosyne.models import Evidence, Hit
from mnemosyne.policy import OperatingPolicy
from mnemosyne.retrieval import EmbeddingProvider, Reranker, RetrievalAdapters
from mnemosyne.sqlite_engine import SqliteEngine

if TYPE_CHECKING:
    from mnemosyne.observations import Observation
    from mnemosyne.postgres_engine import PostgresEngine

LIVE_PG_SOCKET_DIR = "/Users/admin/.hermes/cache/scratch/mn-quality-pg-w8s6jmqx/socket"
LIVE_PG_DEFAULT_DSN = (
    f"postgresql://consolidator_user@/mn_quality?host={LIVE_PG_SOCKET_DIR}"
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")

_READ_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "being",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "for",
        "from",
        "had",
        "has",
        "have",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "may",
        "might",
        "my",
        "no",
        "not",
        "of",
        "on",
        "or",
        "our",
        "out",
        "should",
        "so",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "to",
        "us",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "whom",
        "whose",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
    }
)

_NEG_CONTRACTION_MAP: dict[str, str] = {
    "don't": "do not",
    "doesn't": "does not",
    "didn't": "did not",
    "isn't": "is not",
    "aren't": "are not",
    "wasn't": "was not",
    "weren't": "were not",
    "haven't": "have not",
    "hasn't": "has not",
    "hadn't": "had not",
    "won't": "will not",
    "can't": "can not",
    "cannot": "can not",
    "couldn't": "could not",
    "wouldn't": "would not",
    "shouldn't": "should not",
}
_NEG_CONTRACTION_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in _NEG_CONTRACTION_MAP) + r")\b",
    re.I,
)

_CONCEPT_GROUPS: tuple[tuple[str, frozenset[str]], ...] = (
    (
        "postgres",
        frozenset(
            {
                "postgres",
                "postgresql",
                "psycopg",
                "advisory",
                "lock",
                "deadlock",
                "fencing",
                "rls",
                "schema",
                "sql",
                "database",
            }
        ),
    ),
    (
        "embedding",
        frozenset(
            {
                "embedding",
                "embeddings",
                "embed",
                "vector",
                "vectors",
                "cosine",
                "bge",
                "qwen",
                "mps",
                "coreml",
                "onnx",
                "socket",
            }
        ),
    ),
    (
        "rerank",
        frozenset(
            {
                "rerank",
                "reranker",
                "cross",
                "encoder",
                "logit",
                "logits",
                "neural",
                "sigmoid",
            }
        ),
    ),
    (
        "temporal",
        frozenset(
            {
                "date",
                "dates",
                "time",
                "ago",
                "week",
                "weeks",
                "month",
                "months",
                "year",
                "years",
                "yesterday",
                "tomorrow",
                "calendar",
                "iso",
            }
        ),
    ),
    (
        "medical",
        frozenset(
            {
                "doctor",
                "clinic",
                "hospital",
                "appointment",
                "medical",
                "prescription",
                "dentist",
                "patient",
                "medicine",
            }
        ),
    ),
    (
        "coffee",
        frozenset(
            {
                "coffee",
                "espresso",
                "latte",
                "cafe",
                "roast",
                "cappuccino",
                "barista",
            }
        ),
    ),
    (
        "git",
        frozenset(
            {
                "git",
                "diff",
                "commit",
                "commits",
                "branch",
                "merge",
                "repository",
                "repo",
                "patch",
            }
        ),
    ),
    (
        "travel",
        frozenset(
            {
                "flight",
                "airport",
                "hotel",
                "train",
                "ticket",
                "luggage",
                "trip",
                "vacation",
            }
        ),
    ),
    (
        "finance",
        frozenset(
            {
                "budget",
                "invoice",
                "payment",
                "salary",
                "tax",
                "bank",
                "expense",
                "receipt",
            }
        ),
    ),
    (
        "testing",
        frozenset(
            {
                "pytest",
                "test",
                "tests",
                "ruff",
                "lint",
                "fixture",
                "assert",
                "smoke",
            }
        ),
    ),
)


class EgressBlockedError(RuntimeError):
    """Raised when code under E2E test attempts external network egress."""


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    cleaned = host.strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    if cleaned in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    return bool(ip.is_loopback)


def _ensure_socket_target_allowed(sock: socket.socket, address: Any) -> None:
    af_unix = getattr(socket, "AF_UNIX", None)
    if af_unix is not None and sock.family == af_unix:
        return
    if isinstance(address, tuple) and address:
        host = str(address[0])
        if _is_loopback_host(host):
            return
        raise EgressBlockedError(
            f"External socket egress blocked by zero-egress guard: {host!r}"
        )
    raise EgressBlockedError(
        f"Non-loopback socket target blocked by zero-egress guard: {address!r}"
    )


def _ensure_url_allowed(url_or_req: Any) -> None:
    raw = (
        url_or_req.full_url
        if isinstance(url_or_req, urllib.request.Request)
        else str(url_or_req)
    )
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme == "file":
        return
    if parsed.scheme in {"http", "https"} and _is_loopback_host(parsed.hostname):
        return
    raise EgressBlockedError(
        f"External HTTP/URL egress blocked by zero-egress guard: {raw!r}"
    )


@contextlib.contextmanager
def zero_egress_guard() -> Iterator[None]:
    """Block outbound non-loopback network connections while allowing AF_UNIX and loopback."""
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_create_connection = socket.create_connection
    orig_urlopen = urllib.request.urlopen
    orig_http_connect = http.client.HTTPConnection.connect
    orig_https_connect = http.client.HTTPSConnection.connect

    def guarded_connect(self: socket.socket, address: Any) -> Any:
        _ensure_socket_target_allowed(self, address)
        return orig_connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> int:
        _ensure_socket_target_allowed(self, address)
        return orig_connect_ex(self, address)

    def guarded_create_connection(
        address: tuple[str, int],
        *args: Any,
        **kwargs: Any,
    ) -> socket.socket:
        host = str(address[0]) if address else ""
        if not _is_loopback_host(host):
            raise EgressBlockedError(
                f"External create_connection blocked by zero-egress guard: {host!r}"
            )
        return orig_create_connection(address, *args, **kwargs)

    def guarded_urlopen(url: Any, *args: Any, **kwargs: Any) -> Any:
        _ensure_url_allowed(url)
        return orig_urlopen(url, *args, **kwargs)

    def guarded_http_connect(self: http.client.HTTPConnection) -> None:
        if not _is_loopback_host(self.host):
            raise EgressBlockedError(
                f"External HTTPConnection blocked by zero-egress guard: {self.host!r}"
            )
        tunnel_host = getattr(self, "_tunnel_host", None)
        if tunnel_host and not _is_loopback_host(tunnel_host):
            raise EgressBlockedError(
                f"External HTTP tunnel blocked by zero-egress guard: {tunnel_host!r}"
            )
        orig_http_connect(self)

    def guarded_https_connect(self: http.client.HTTPSConnection) -> None:
        if not _is_loopback_host(self.host):
            raise EgressBlockedError(
                f"External HTTPSConnection blocked by zero-egress guard: {self.host!r}"
            )
        tunnel_host = getattr(self, "_tunnel_host", None)
        if tunnel_host and not _is_loopback_host(tunnel_host):
            raise EgressBlockedError(
                f"External HTTPS tunnel blocked by zero-egress guard: {tunnel_host!r}"
            )
        orig_https_connect(self)

    socket.socket.connect = guarded_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = guarded_connect_ex  # type: ignore[method-assign]
    socket.create_connection = guarded_create_connection  # type: ignore[assignment]
    urllib.request.urlopen = guarded_urlopen  # type: ignore[assignment]
    http.client.HTTPConnection.connect = guarded_http_connect  # type: ignore[method-assign]
    http.client.HTTPSConnection.connect = guarded_https_connect  # type: ignore[method-assign]
    try:
        yield
    finally:
        socket.socket.connect = orig_connect  # type: ignore[method-assign]
        socket.socket.connect_ex = orig_connect_ex  # type: ignore[method-assign]
        socket.create_connection = orig_create_connection  # type: ignore[assignment]
        urllib.request.urlopen = orig_urlopen  # type: ignore[assignment]
        http.client.HTTPConnection.connect = orig_http_connect  # type: ignore[method-assign]
        http.client.HTTPSConnection.connect = orig_https_connect  # type: ignore[method-assign]


def _accumulate_hashed_feature(
    vec: list[float],
    feature_key: str,
    weight: float,
    dims: int,
    projections: int = 4,
) -> None:
    digest = hashlib.sha256(feature_key.encode("utf-8")).digest()
    scale = weight / math.sqrt(projections)
    for idx in range(projections):
        offset = idx * 4
        raw_int = int.from_bytes(digest[offset : offset + 4], "big")
        bucket = raw_int % dims
        sign = 1.0 if ((raw_int >> 31) & 1) == 0 else -1.0
        vec[bucket] += sign * scale


def _deterministic_semantic_vector(
    text: str,
    dims: int,
    *,
    prefix_hint: str = "",
) -> list[float]:
    if dims <= 0:
        raise ValueError(f"dims must be positive, got {dims}")
    vec = [0.0] * dims
    tokens = _TOKEN_RE.findall(text.lower())
    token_set = set(tokens)
    for token in tokens:
        _accumulate_hashed_feature(vec, f"tok:{token}", 1.0, dims, projections=4)
    for left, right in zip(tokens, tokens[1:], strict=False):
        _accumulate_hashed_feature(
            vec, f"bi:{left}_{right}", 0.75, dims, projections=4
        )
    for group_name, vocab in _CONCEPT_GROUPS:
        overlap = len(token_set & vocab)
        if overlap:
            _accumulate_hashed_feature(
                vec,
                f"concept:{group_name}",
                2.5 * math.sqrt(overlap),
                dims,
                projections=8,
            )
    if prefix_hint:
        _accumulate_hashed_feature(
            vec, f"prefix:{prefix_hint}", 0.05, dims, projections=2
        )
    norm = math.sqrt(sum(val * val for val in vec))
    if norm == 0.0:
        _accumulate_hashed_feature(
            vec, "empty:__default__", 1.0, dims, projections=8
        )
        norm = math.sqrt(sum(val * val for val in vec))
    return [val / norm for val in vec]


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity between two equal-length vectors."""
    if len(vec_a) != len(vec_b):
        raise ValueError(
            f"Vector dimension mismatch: {len(vec_a)} != {len(vec_b)}"
        )
    dot = sum(a * b for a, b in zip(vec_a, vec_b, strict=True))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


@dataclass(frozen=True)
class DeterministicEmbeddingProvider(EmbeddingProvider):
    """Zero-egress, dataclass-replaceable EmbeddingProvider double."""

    name: str = "deterministic-e2e-embedder"
    dims: int = 384
    model: str = "deterministic-e2e-bge-small"
    query_prefix: str = ""
    timeout_seconds: float = 5.0

    def embed(self, text: str) -> list[float]:
        return _deterministic_semantic_vector(text, self.dims)

    def embed_query(self, query: str) -> list[float]:
        return _deterministic_semantic_vector(
            query, self.dims, prefix_hint=self.query_prefix
        )

    def embed_sensitive(self, text: str) -> list[float]:
        return _deterministic_semantic_vector(text, self.dims)

    def embed_many(self, texts: Sequence[str]) -> list[list[float]]:
        return [self.embed(item) for item in texts]


def _token_and_concept_overlap(query: str, document: str) -> float:
    q_tokens = set(_TOKEN_RE.findall(query.lower()))
    d_tokens = set(_TOKEN_RE.findall(document.lower()))
    if not q_tokens or not d_tokens:
        return 0.0
    lexical = len(q_tokens & d_tokens) / max(len(q_tokens), 1)
    q_concepts = {
        name for name, vocab in _CONCEPT_GROUPS if q_tokens & vocab
    }
    d_concepts = {
        name for name, vocab in _CONCEPT_GROUPS if d_tokens & vocab
    }
    concept = (
        len(q_concepts & d_concepts) / max(len(q_concepts), 1)
        if q_concepts
        else 0.0
    )
    return min(1.0, 0.7 * lexical + 0.3 * concept)


@dataclass(frozen=True)
class DeterministicReranker(Reranker):
    """Zero-egress Reranker double emitting neural score provenance."""

    name: str = "local-cross-encoder:e2e-stub"
    score_kind: str = "logit"
    emit_neural_flag: bool = True
    score_overrides: Mapping[str, float] | None = None

    def _raw_score(self, query: str, hit: Hit) -> float:
        if self.score_overrides:
            if hit.id in self.score_overrides:
                return float(self.score_overrides[hit.id])
            for key, value in self.score_overrides.items():
                if key and key in hit.text:
                    return float(value)
        overlap = _token_and_concept_overlap(query, hit.text)
        if self.score_kind == "logit":
            return -3.0 + 8.0 * overlap
        return 0.05 + 0.9 * overlap

    def rerank(self, query: str, hits: Sequence[Hit], k: int) -> list[Hit]:
        if k <= 0 or not hits:
            return []
        reranked: list[Hit] = []
        for hit in hits:
            raw_score = self._raw_score(query, hit)
            if self.score_kind == "logit":
                clamped = max(-40.0, min(40.0, raw_score))
                sigmoid_score = 1.0 / (1.0 + math.exp(-clamped))
                effective_score = sigmoid_score
                rerank_score_meta = sigmoid_score
            else:
                effective_score = raw_score
                rerank_score_meta = raw_score
            meta = {
                **hit.metadata,
                "reranker": self.name,
                "rerank_score": rerank_score_meta,
                "rerank_raw_score": raw_score,
                "rerank_score_kind": self.score_kind,
            }
            if self.emit_neural_flag:
                meta["rerank_is_neural"] = True
            reranked.append(
                Hit(
                    id=hit.id,
                    kind=hit.kind,
                    tenant_id=hit.tenant_id,
                    branch=hit.branch,
                    text=hit.text,
                    score=effective_score,
                    channel=f"{hit.channel}+rerank",
                    provenance=list(hit.provenance),
                    trust_tier=hit.trust_tier,
                    sensitivity=hit.sensitivity,
                    metadata=meta,
                )
            )
        reranked.sort(key=lambda item: item.score, reverse=True)
        return reranked[:k]


class DeterministicGroundedStub:
    """Zero-egress double for grounded reader, decomposer, proposer, and entailment reviewer."""

    model_name: str = "deterministic-e2e-grounded-stub"

    @property
    def disclosure(self) -> dict[str, Any]:
        return {
            "query_decomposer": {
                "model": f"{self.model_name}-decomposer",
                "transport": "deterministic_stub",
            },
            "grounded_reader": {
                "model": self.model_name,
                "transport": "deterministic_stub",
                "model_weights_accessible": False,
            },
        }

    def decompose(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        evidence = list(payload.get("evidence") or [])
        if evidence:
            return {"queries": []}
        question = str(payload.get("question") or "").strip()
        return {"queries": [question] if question else []}

    def read(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        question = str(payload.get("question") or "")
        q_tokens = {
            tok
            for tok in _TOKEN_RE.findall(question.lower())
            if len(tok) >= 2 and tok not in _READ_STOPWORDS
        }
        if not q_tokens:
            return {"claims": [], "unresolved": True}
        claims: list[dict[str, Any]] = []
        for item in payload.get("evidence") or []:
            if not isinstance(item, Mapping):
                continue
            cid = str(item.get("cid") or "")
            content = str(item.get("content") or "")
            if not cid or not content.strip():
                continue
            for sentence in re.split(r"(?<=[.!?])\s+|\n+", content.strip()):
                s_clean = sentence.strip()
                if not s_clean:
                    continue
                s_tokens = set(_TOKEN_RE.findall(s_clean.lower()))
                if q_tokens & s_tokens:
                    claims.append(
                        {"spans": [{"cid": cid, "quote": s_clean}]}
                    )
                    break
        return {
            "claims": claims,
            "unresolved": len(claims) == 0,
        }

    def propose_memory(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        observed = payload.get("task") == "propose_observed_project_memory"
        epistemic_class = "observed_tool" if observed else "direct_user"
        claims: list[dict[str, Any]] = []
        neg_prefix = (
            r"(?:"
            r"(?:do|does|did|is|are|was|were|has|have|had|can|could|will|would|should)\s+(?:not|never)"
            r"|(?:don['’]t|doesn['’]t|didn['’]t|isn['’]t|aren['’]t|wasn['’]t|weren['’]t"
            r"|haven['’]t|hasn['’]t|hadn['’]t|can['’]t|couldn['’]t|won['’]t|wouldn['’]t|shouldn['’]t)"
            r"|no\s+longer|not|never"
            r")"
        )
        core_verb = (
            r"(?:"
            r"prefers?|uses?|eats?|drinks?|likes?|loves?|hates?|avoids?"
            r"|works?\s+at|lives?\s+in|stores?|supports?|requires?|maintains?|owns?|hosts?"
            r"|deploys?\s+to|connects?\s+to|depends?\s+on|belongs?\s+to"
            r"|moved\s+to|switched\s+to|migrated\s+to|caches?|runs?|serves?|provides?"
            r"|is|are|am|was|were|has|have|had"
            r")"
        )
        copula_neg = (
            r"(?:"
            r"(?:is|are|am|was|were|has|have|had)\s+(?:not|never|no\s+longer)"
            r"|(?:isn['’]t|aren['’]t|wasn['’]t|weren['’]t|haven['’]t|hasn['’]t|hadn['’]t)"
            r")"
        )
        svo_re = re.compile(
            rf"^\s*(?P<subj>[A-Za-z0-9_' -]+?)\s+"
            rf"(?P<pred>(?:{neg_prefix}\s+{core_verb}|{copula_neg}|{core_verb}))\s+"
            rf"(?P<obj>.+?)[.!]?\s*$",
            re.I,
        )

        def _extract_from_quote(span: Mapping[str, Any], text_part: str) -> bool:
            match = svo_re.match(text_part)
            if not match:
                return False
            subj_q = match.group("subj").strip()
            pred_q = match.group("pred").strip()
            obj_q = match.group("obj").strip()
            if not subj_q or not pred_q or not obj_q:
                return False
            subj_norm = _normalize_open_subject(subj_q)
            pred_expanded = _NEG_CONTRACTION_RE.sub(
                lambda m: _NEG_CONTRACTION_MAP[m.group(1).lower().replace("’", "'")],
                pred_q.replace("’", "'"),
            )
            pred_norm = _normalize_open_predicate(pred_expanded)
            claims.append(
                {
                    "span": dict(span),
                    "subject": subj_norm,
                    "predicate": pred_norm,
                    "object": obj_q,
                    "subject_quote": subj_q,
                    "predicate_quote": pred_q,
                    "object_quote": obj_q,
                    "epistemic_class": epistemic_class,
                }
            )
            return True

        for span in payload.get("clauses") or []:
            if not isinstance(span, Mapping):
                continue
            quote = str(span.get("quote") or "")
            if not _extract_from_quote(span, quote):
                for part in re.split(r"(?<=[.!?])\s+|\n+", quote):
                    if part.strip():
                        _extract_from_quote(span, part)
                        if observed and len(claims) >= 4:
                            break
            if observed and len(claims) >= 4:
                break
        return {"claims": claims, "coverage_complete": True}

    def review_memory_entailment(
        self, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        spans = list(payload.get("source_spans") or [])
        claim = payload.get("claim") or {}
        if not spans or not isinstance(claim, Mapping):
            return {
                "entailed": False,
                "preserves_negation": False,
                "preserves_time": False,
                "preserves_attribution": False,
                "no_added_detail": False,
                "support_spans": [],
                "reason": "missing_span_or_claim",
            }
        quote = str(spans[0].get("quote") or "")
        anchors = [
            str(claim.get("subject_quote") or ""),
            str(claim.get("predicate_quote") or ""),
            str(claim.get("object_quote") or ""),
        ]
        grounded = all(anchor and anchor in quote for anchor in anchors)
        neg_quote = bool(
            re.search(r"\b(?:not|never|no longer)\b|n['’]t\b", quote, re.I)
        )
        neg_pred = bool(
            re.search(
                r"(?:^|_)(?:not|never|no_longer)(?:_|$)",
                str(claim.get("predicate") or ""),
            )
        )
        ok = grounded and (neg_quote == neg_pred)
        return {
            "entailed": ok,
            "preserves_negation": neg_quote == neg_pred,
            "preserves_time": ok,
            "preserves_attribution": ok,
            "no_added_detail": ok,
            "support_spans": [dict(spans[0])],
            "reason": "verified_by_deterministic_stub"
            if ok
            else "ungrounded_or_polarity_mismatch",
        }

    def review_memory_entailments(
        self, batch_payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        items = list(batch_payload.get("items") or [])
        return {
            "reviews": [self.review_memory_entailment(item) for item in items]
        }


class DeterministicCandidateExtractor:
    """Zero-egress CandidateExtractor double matching ConsolidationWorker protocol."""

    strategy: str = "e2e_deterministic_candidate_extractor"

    def extract(
        self,
        tenant_id: str,
        payload: dict[str, Any],
        evidence: Sequence[Evidence],
    ) -> dict[str, Any]:
        required_candidate_fields = {
            "signature",
            "query",
            "candidate_subject",
            "candidate_predicate",
            "candidate_object",
        }
        if required_candidate_fields <= set(payload):
            return {
                "candidates": [dict(payload)],
                "details": {
                    "strategy": self.strategy,
                    "passthrough": True,
                },
            }
        candidates: list[dict[str, Any]] = []
        pattern = re.compile(
            r"^\s*([A-Z][A-Za-z0-9_-]*(?:\s+[A-Z][A-Za-z0-9_-]*)?|"
            r"[A-Za-z0-9_.-]+)\s+"
            r"(uses|prefers|runs|is|was|chose|targets|depends on)\s+"
            r"([^.!?\n]+)",
        )
        for item in evidence:
            for sentence in re.split(r"(?<=[.!?])\s+|\n+", item.content.strip()):
                match = pattern.match(sentence.strip())
                if not match:
                    continue
                subj, pred, obj = (
                    match.group(1).strip(),
                    match.group(2).strip().lower().replace(" ", "_"),
                    match.group(3).strip().rstrip(".!"),
                )
                entity_key = re.sub(r"[^a-z0-9]+", "-", subj.lower()).strip("-")
                if not entity_key:
                    entity_key = "unknown-entity"
                candidates.append(
                    {
                        "signature": f"{subj} {pred} {obj}".lower(),
                        "query": subj,
                        "candidate_subject": subj,
                        "candidate_predicate": pred,
                        "candidate_object": obj,
                        "entity_key": entity_key,
                        "trust_tier": item.trust_tier,
                        "sensitivity": item.sensitivity,
                        "access_policy": item.access_policy,
                        "source_evidence_cids": [item.cid] if item.cid else [],
                    }
                )
        return {
            "candidates": candidates,
            "details": {
                "strategy": self.strategy,
                "tenant_id": tenant_id,
                "evidence_count": len(evidence),
            },
        }


class DeterministicEvidenceSummarizer:
    """Zero-egress EvidenceSummarizer double matching ConsolidationWorker protocol."""

    strategy: str = "e2e_deterministic_evidence_summarizer"

    def summarize(
        self, tenant_id: str, evidence: Sequence[Evidence]
    ) -> dict[str, Any] | None:
        if not evidence:
            return None
        combined = " ".join(
            item.content.strip() for item in evidence if item.content.strip()
        )
        first = re.split(r"(?<=[.!?])\s+", combined.strip())[0] if combined else ""
        summary = " ".join(first.split()[:32])
        return {
            "strategy": self.strategy,
            "tenant_id": tenant_id,
            "evidence_count": len(evidence),
            "summary": summary,
            "source_cids": [item.cid for item in evidence if item.cid],
        }


class DeterministicLessonStub:
    """Zero-egress LessonDistiller double matching ConsolidationWorker protocol."""

    strategy: str = "e2e_deterministic_lesson_stub"

    def distill(
        self, tenant_id: str, candidates: Sequence[dict[str, Any]]
    ) -> dict[str, Any]:
        lessons = [
            {
                "lesson_type": "observed-pattern",
                "failure_signature": f"consolidation:{cand['signature']}",
                "content": (
                    f"Source evidence establishes {cand['candidate_subject']} "
                    f"{cand['candidate_predicate']} {cand['candidate_object']}."
                ),
                "votes": 1,
            }
            for cand in candidates
        ]
        return {
            "lessons": lessons,
            "details": {
                "strategy": self.strategy,
                "tenant_id": tenant_id,
                "candidate_count": len(candidates),
            },
        }


class DeterministicProcedureStub:
    """Zero-egress ProcedureInducer double matching ConsolidationWorker protocol."""

    strategy: str = "e2e_deterministic_procedure_stub"

    def induce(
        self, tenant_id: str, candidates: Sequence[dict[str, Any]]
    ) -> dict[str, Any]:
        procedures = [
            {
                "kind": "consolidation-checklist",
                "name": f"Verify {cand['candidate_subject']}",
                "body": (
                    f"1. Inspect source CIDs\n"
                    f"2. Confirm {cand['candidate_subject']} "
                    f"{cand['candidate_predicate']} {cand['candidate_object']}"
                ),
                "signature": {
                    "source": "consolidation",
                    "candidate_signature": cand["signature"],
                    "entity_key": cand.get("entity_key"),
                },
            }
            for cand in candidates
        ]
        return {
            "procedures": procedures,
            "details": {
                "strategy": self.strategy,
                "tenant_id": tenant_id,
                "candidate_count": len(candidates),
            },
        }


class _LoopbackHttpServerBase:
    """Base lifecycle wrapper for in-process 127.0.0.1 HTTP test servers."""

    def __init__(self, handler_cls: type[BaseHTTPRequestHandler]) -> None:
        self.requests: list[dict[str, Any]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self._server.daemon_threads = True
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def health_url(self) -> str:
        return f"{self.base_url}/health"

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._server.serve_forever, daemon=True
            )
            self._thread.start()

    def close(self) -> None:
        if self._thread is not None:
            self._server.shutdown()
            self._thread.join(timeout=2.0)
            self._thread = None
        self._server.server_close()

    def __enter__(self) -> Any:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class LoopbackRerankerServer(_LoopbackHttpServerBase):
    """In-process loopback HTTP cross-encoder reranker server for E2E tests."""

    def __init__(
        self,
        *,
        model: str = "cross-encoder/ms-marco-MiniLM-L-6-v2",
        score_fn: Callable[[str, str], float] | None = None,
    ) -> None:
        self.model = model
        self._score_fn = score_fn
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return None

            def _write_json(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                parent.requests.append({"method": "GET", "path": self.path})
                if self.path == "/health":
                    self._write_json(
                        200,
                        {
                            "status": "ok",
                            "reranker": {
                                "model": parent.model,
                                "backend": "cross-encoder",
                            },
                        },
                    )
                    return
                self._write_json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                body = json.loads(raw) if raw else {}
                parent.requests.append(
                    {"method": "POST", "path": self.path, "body": body}
                )
                if self.path != "/rerank":
                    self._write_json(404, {"error": "not_found"})
                    return
                query = str(body.get("query") or "")
                docs = list(body.get("documents") or [])
                results = []
                for idx, doc in enumerate(docs):
                    if parent._score_fn is not None:
                        score = float(parent._score_fn(query, str(doc)))
                    else:
                        overlap = _token_and_concept_overlap(query, str(doc))
                        score = -3.0 + 8.0 * overlap
                    results.append({"index": idx, "score": score})
                self._write_json(
                    200, {"model": parent.model, "results": results}
                )

        super().__init__(Handler)

    @property
    def url(self) -> str:
        return f"{self.base_url}/rerank"


class LoopbackEmbeddingServer(_LoopbackHttpServerBase):
    """In-process loopback HTTP embedding server for HttpEmbeddingProvider E2E tests."""

    def __init__(
        self,
        *,
        model: str = "BAAI/bge-small-en-v1.5",
        dims: int = 384,
        embedder: EmbeddingProvider | None = None,
    ) -> None:
        self.model = model
        self.dims = dims
        self._embedder = embedder or DeterministicEmbeddingProvider(
            dims=dims, model=model
        )
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return None

            def _write_json(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                parent.requests.append({"method": "GET", "path": self.path})
                if self.path == "/health":
                    self._write_json(
                        200,
                        {
                            "status": "ok",
                            "model": parent.model,
                            "dimensions": parent.dims,
                            "embedding": {
                                "model": parent.model,
                                "dimensions": parent.dims,
                                "backend": "sentence-transformers",
                            },
                        },
                    )
                    return
                self._write_json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                body = json.loads(raw) if raw else {}
                parent.requests.append(
                    {"method": "POST", "path": self.path, "body": body}
                )
                if self.path not in {"/v1/embeddings", "/embed"}:
                    self._write_json(404, {"error": "not_found"})
                    return
                inp = body.get("input")
                texts = [str(inp)] if isinstance(inp, str) else [str(x) for x in (inp or [])]
                data = [
                    {
                        "object": "embedding",
                        "index": idx,
                        "embedding": parent._embedder.embed(text),
                    }
                    for idx, text in enumerate(texts)
                ]
                self._write_json(
                    200,
                    {
                        "object": "list",
                        "model": parent.model,
                        "data": data,
                    },
                )

        super().__init__(Handler)

    @property
    def url(self) -> str:
        return f"{self.base_url}/v1/embeddings"


def unique_tenant_id(prefix: str = "e2e") -> str:
    """Return an isolated per-test tenant identifier."""
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def close_engine_safely(engine: Any) -> None:
    """Close any Mnemosyne engine cleanly (supporting both .close() and .close_connections())."""
    if engine is None:
        return
    close_fn = getattr(engine, "close", None)
    if callable(close_fn):
        close_fn()
        return
    close_conn_fn = getattr(engine, "close_connections", None)
    if callable(close_conn_fn):
        close_conn_fn()


def default_e2e_adapters(
    *,
    embedding: EmbeddingProvider | None = None,
    reranker: Reranker | None = None,
) -> RetrievalAdapters:
    emb = embedding or DeterministicEmbeddingProvider()
    rr = reranker or DeterministicReranker()
    return RetrievalAdapters(embedding=emb, reranker=rr)


def create_local_engine(
    tmp_path: Path,
    *,
    store_name: str = "local-store.json",
    policy: OperatingPolicy | None = None,
    adapters: RetrievalAdapters | None = None,
    read_only: bool = False,
) -> LocalMemoryEngine:
    """Create an isolated LocalMemoryEngine rooted under tmp_path."""
    store_path = Path(tmp_path) / store_name
    return LocalMemoryEngine(
        store_path=store_path,
        policy=policy or OperatingPolicy(),
        adapters=adapters or default_e2e_adapters(),
        read_only=read_only,
    )


def create_sqlite_engine(
    tmp_path: Path,
    *,
    dir_name: str = "sqlite-store",
    policy: OperatingPolicy | None = None,
    adapters: RetrievalAdapters | None = None,
) -> SqliteEngine:
    """Create an isolated SqliteEngine rooted under tmp_path."""
    root_dir = Path(tmp_path) / dir_name
    root_dir.mkdir(parents=True, exist_ok=True)
    return SqliteEngine(
        root_dir=root_dir,
        policy=policy or OperatingPolicy(),
        adapters=adapters or default_e2e_adapters(),
    )


def probe_pg_dsn(dsn: str) -> tuple[bool, str]:
    """Verify psycopg availability and live PostgreSQL connectivity via SELECT 1."""
    try:
        import psycopg
    except ImportError:
        return False, "psycopg is not installed"
    try:
        with psycopg.connect(dsn, connect_timeout=2) as conn:
            row = conn.execute("SELECT 1").fetchone()
            if not row or row[0] != 1:
                return False, "PostgreSQL SELECT 1 returned unexpected result"
    except Exception as exc:  # pragma: no cover - environment dependent
        return False, f"PostgreSQL connection failed: {type(exc).__name__}: {exc}"
    return True, "ok"


def resolve_pg_dsn() -> str | None:
    """Resolve live PostgreSQL DSN via env var or verified local scratch socket."""
    if os.environ.get("MNEMOSYNE_E2E_LIVE_PG") == "0":
        return None
    env_dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN", "").strip()
    if env_dsn:
        ok, _ = probe_pg_dsn(env_dsn)
        return env_dsn if ok else None
    socket_file = Path(LIVE_PG_SOCKET_DIR) / ".s.PGSQL.5432"
    if socket_file.exists():
        ok, _ = probe_pg_dsn(LIVE_PG_DEFAULT_DSN)
        if ok:
            return LIVE_PG_DEFAULT_DSN
    return None


def create_pg_engine(
    dsn: str,
    *,
    policy: OperatingPolicy | None = None,
    adapters: RetrievalAdapters | None = None,
    require_safe_role: bool | None = None,
) -> PostgresEngine:
    """Create a PostgresEngine with safe-role toggle matching test env defaults."""
    from mnemosyne.postgres_engine import PostgresEngine

    if require_safe_role is None:
        require_safe_role = (
            os.environ.get("MNEMOSYNE_POSTGRES_REQUIRE_SAFE_ROLE") == "1"
        )
    pg_adapters = adapters or RetrievalAdapters(
        embedding=DeterministicEmbeddingProvider(
            dims=1024, model="deterministic-e2e-1024"
        ),
        reranker=DeterministicReranker(),
    )
    return PostgresEngine(
        dsn=dsn,
        policy=policy or OperatingPolicy(),
        adapters=pg_adapters,
        require_safe_role=require_safe_role,
    )


def observation_upsert(
    engine: Any, observation: Observation | dict[str, Any], branch: str = "main"
) -> str:
    """Cross-engine parity wrapper calling single-arg observation_upsert."""
    return str(engine.observation_upsert(observation, branch=branch))


@contextlib.contextmanager
def short_unix_socket_path(filename: str = "s.sock") -> Iterator[Path]:
    """Allocate a macOS-safe (<100-byte) AF_UNIX socket path under /tmp and clean it up."""
    with tempfile.TemporaryDirectory(prefix="mn_e2e_", dir="/tmp") as tmpdir:
        sock_path = Path(tmpdir) / filename
        encoded_len = len(str(sock_path).encode("utf-8"))
        if encoded_len >= 100:
            raise ValueError(
                f"Unix socket path too long for macOS sun_path ({encoded_len} bytes): {sock_path}"
            )
        yield sock_path


def build_git_diff_payload(
    *,
    repo: str = "mnemosyne",
    file_path: str = "src/mnemosyne/retrieval.py",
    added_lines: int = 12,
    deleted_lines: int = 4,
    diff_body: str | None = None,
    workspace: str | None = None,
) -> dict[str, Any]:
    """Build an opaque-box git diff tool payload for project observation / recall tests."""
    ws = workspace or f"/tmp/{repo}"
    body = diff_body or (
        f"diff --git a/{file_path} b/{file_path}\n"
        "index a1b2c3d..e4f5a6b 100644\n"
        f"--- a/{file_path}\n"
        f"+++ b/{file_path}\n"
        "@@ -10,4 +10,6 @@\n"
        "-old_threshold = 0.5\n"
        "+new_threshold = 0.65\n"
        f" {file_path} | {added_lines + deleted_lines} {'+' * min(added_lines, 6)}{'-' * min(deleted_lines, 4)}\n"
        f" 1 file changed, {added_lines} insertions(+), {deleted_lines} deletions(-)\n"
    )
    return {
        "tool": "bash",
        "argv": ["git", "diff", "--stat", "-p"],
        "cwd": ws,
        "workspace": ws,
        "exit_code": 0,
        "status": "completed",
        "output": body,
        "content": f"Command: git diff --stat -p\nExit code: 0\n{body}",
    }


def build_git_log_payload(
    *,
    commits: Sequence[tuple[str, str]] | None = None,
    workspace: str | None = None,
) -> dict[str, Any]:
    """Build an opaque-box git log tool payload."""
    ws = workspace or "/tmp/mnemosyne"
    entries = list(
        commits
        or [
            ("403dd9d0", "Fix retrieval grounding gate"),
            ("19ab4c21", "Update test fixtures"),
        ]
    )
    lines = [f"{sha} {msg}" for sha, msg in entries]
    body = "\n".join(lines) + "\n"
    return {
        "tool": "bash",
        "argv": ["git", "log", "--oneline", "-n", str(len(entries))],
        "cwd": ws,
        "workspace": ws,
        "exit_code": 0,
        "status": "completed",
        "output": body,
        "content": f"Command: git log --oneline -n {len(entries)}\nExit code: 0\n{body}",
    }


def build_git_show_payload(
    *,
    commit_sha: str = "403dd9d01234567890abcdef1234567890abcdef",
    file_path: str = "src/mnemosyne/engine.py",
    workspace: str | None = None,
) -> dict[str, Any]:
    """Build an opaque-box git show tool payload."""
    ws = workspace or "/tmp/mnemosyne"
    body = (
        f"commit {commit_sha}\n"
        "Author: Dev <dev@example.com>\n"
        "Date:   Sat Nov 21 10:00:00 2026 -0800\n\n"
        "    Refactor engine helper\n\n"
        f"diff --git a/{file_path} b/{file_path}\n"
        "index 1111111..2222222 100644\n"
        f"--- a/{file_path}\n"
        f"+++ b/{file_path}\n"
        "@@ -1,2 +1,3 @@\n"
        "+# updated comment\n"
    )
    return {
        "tool": "bash",
        "argv": ["git", "show", commit_sha[:8]],
        "cwd": ws,
        "workspace": ws,
        "exit_code": 0,
        "status": "completed",
        "output": body,
        "content": f"Command: git show {commit_sha[:8]}\nExit code: 0\n{body}",
    }


def build_codex_hook_payload(
    event_name: str,
    *,
    session_id: str | None = None,
    turn_id: str | None = None,
    prompt: str | None = None,
    cwd: str | None = None,
    tool_name: str | None = None,
    tool_input: dict[str, Any] | None = None,
    tool_response: dict[str, Any] | None = None,
    available_tools: Sequence[str] | None = None,
    receipt_id: str | None = None,
    last_assistant_message: str | None = None,
    transcript_path: str | None = None,
) -> dict[str, Any]:
    """Build realistic CodexAdapter.handle() hook payloads."""
    sid = session_id or f"sess_{uuid.uuid4().hex[:12]}"
    payload: dict[str, Any] = {
        "hook_event_name": event_name,
        "session_id": sid,
    }
    if turn_id is not None:
        payload["turn_id"] = turn_id
    if cwd is not None:
        payload["cwd"] = cwd
    if transcript_path is not None:
        payload["transcript_path"] = transcript_path

    if event_name == "UserPromptSubmit":
        payload["prompt"] = prompt or "Summarize recent project decisions."
        if available_tools is not None:
            payload["available_tools"] = list(available_tools)
    elif event_name == "PostToolUse":
        payload["tool_name"] = tool_name or "bash"
        payload["tool_input"] = dict(tool_input or {"command": "pytest -q"})
        payload["tool_response"] = dict(
            tool_response or {"exit_code": 0, "stdout": "1 passed"}
        )
    elif event_name in {"Stop", "SessionEnd"}:
        if last_assistant_message is not None:
            payload["last_assistant_message"] = last_assistant_message
    elif event_name == "HostCapabilities":
        if receipt_id is not None:
            payload["receipt_id"] = receipt_id
        payload["available_tools"] = list(
            available_tools or ["search", "prepare_context"]
        )
    return payload


def build_host_config_dir(
    tmp_path: Path,
    *,
    mode: str = "local",
    agent_id: str = "codex",
    model: str | None = None,
    dims: int | None = None,
    tenant_id: str = "personal",
) -> dict[str, Path]:
    """Seed an isolated MNEMOSYNE_HOST_ROOT / STATE directory for install/runtime/recall tests."""
    import importlib.util

    root = Path(tmp_path) / "mnemosyne_root"
    state = Path(tmp_path) / "mnemosyne_state"
    codex_dir = root / "codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)

    dummy_key_file = codex_dir / "openrouter-api-key"
    dummy_key_file.write_text("sk-e2e-isolated-dummy-key\n", encoding="utf-8")

    reader_json = codex_dir / "reader.json"
    reader_json.write_text(
        json.dumps(
            {
                "provider": "openrouter",
                "model": "anthropic/claude-haiku-4.5",
                "api_key_env": "OPENROUTER_API_KEY",
                "api_key_file": str(dummy_key_file),
                "agent_id": agent_id,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    session_secret = codex_dir / "session-secret"
    session_secret.write_text(uuid.uuid4().hex * 2 + "\n", encoding="utf-8")

    object_keys = codex_dir / "object-keys.json"
    object_keys.write_text("{}\n", encoding="utf-8")

    emb_service_path = (
        Path(__file__).resolve().parents[2]
        / "integrations/codex/embedding_service.py"
    )
    spec = importlib.util.spec_from_file_location(
        "_e2e_embedding_service", emb_service_path
    )
    if spec is None or spec.loader is None:  # pragma: no cover
        raise RuntimeError(f"Failed to load {emb_service_path}")
    emb_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(emb_mod)

    rendered = emb_mod.render_retrieval_config(
        mode=mode,
        model=model,
        dims=dims,
        root=root,
        state=state,
        tenant_id=tenant_id,
    )
    retrieval_cfg = codex_dir / "retrieval_config.py"
    retrieval_cfg.write_text(rendered, encoding="utf-8")

    return {
        "root": root,
        "state": state,
        "codex_dir": codex_dir,
        "reader_json": reader_json,
        "retrieval_config": retrieval_cfg,
        "session_secret": session_secret,
        "object_keys": object_keys,
    }


def build_longmemeval_dataset(
    tmp_path: Path,
    items: Sequence[dict[str, Any]] | None = None,
) -> tuple[Path, Path]:
    """Write paired longmemeval_s_cleaned.json and longmemeval_oracle.json files."""
    out_dir = Path(tmp_path) / "longmemeval_data"
    out_dir.mkdir(parents=True, exist_ok=True)
    default_items = [
        {
            "question_id": "e2e_lme_001",
            "question_type": "temporal-reasoning",
            "question": "Which coffee roaster did I switch to two weeks ago?",
            "question_date": "2026/05/15 (Fri) 10:00",
            "answer": "Blue Bottle Coffee",
            "answer_session_ids": ["sess_coffee_2"],
            "haystack_session_ids": ["sess_coffee_1", "sess_coffee_2"],
            "haystack_dates": [
                "2026/04/01 (Wed) 09:00",
                "2026/05/01 (Fri) 09:30",
            ],
            "haystack_sessions": [
                [
                    {
                        "role": "user",
                        "content": "I currently buy beans from Stumptown.",
                        "has_answer": False,
                    },
                    {
                        "role": "assistant",
                        "content": "Got it, Stumptown beans.",
                        "has_answer": False,
                    },
                ],
                [
                    {
                        "role": "user",
                        "content": "Today I switched to Blue Bottle Coffee for morning espresso.",
                        "has_answer": True,
                    },
                    {
                        "role": "assistant",
                        "content": "Noted your switch to Blue Bottle Coffee.",
                        "has_answer": False,
                    },
                ],
            ],
        },
        {
            "question_id": "e2e_lme_002_abs",
            "question_type": "single-session-user",
            "question": "What is my favorite bicycle brand?",
            "question_date": "2026/05/15 (Fri) 10:05",
            "answer": "I don't have enough information to answer that.",
            "answer_session_ids": [],
            "haystack_session_ids": ["sess_coffee_1"],
            "haystack_dates": ["2026/04/01 (Wed) 09:00"],
            "haystack_sessions": [
                [
                    {
                        "role": "user",
                        "content": "I walked past a bike shop on my way to get coffee.",
                        "has_answer": False,
                    },
                ]
            ],
        },
    ]
    rows = list(items) if items is not None else default_items
    cleaned_path = out_dir / "longmemeval_s_cleaned.json"
    oracle_path = out_dir / "longmemeval_oracle.json"
    serialized = json.dumps(rows, indent=2) + "\n"
    cleaned_path.write_text(serialized, encoding="utf-8")
    oracle_path.write_text(serialized, encoding="utf-8")
    return cleaned_path, oracle_path


def build_sample_repo(
    tmp_path: Path,
    files: Mapping[str, str] | None = None,
    *,
    init_git: bool = True,
    repo_name: str = "sample_repo",
) -> Path:
    """Create a real temporary workspace (and optional git repo with an initial commit)."""
    repo_dir = Path(tmp_path) / repo_name
    repo_dir.mkdir(parents=True, exist_ok=True)
    seed_files = dict(
        files
        or {
            "README.md": "# Sample Repo\nArchitecture decision: use deterministic tests.\n",
            "src/app.py": '"""Sample app."""\n\nVERSION = "1.0.0"\n',
        }
    )
    for rel_path, content in seed_files.items():
        target = repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    if init_git:
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "E2E Test",
            "GIT_AUTHOR_EMAIL": "e2e@example.local",
            "GIT_COMMITTER_NAME": "E2E Test",
            "GIT_COMMITTER_EMAIL": "e2e@example.local",
        }
        subprocess.run(
            ["git", "init", "-q"],
            cwd=repo_dir,
            env=git_env,
            check=True,
        )
        subprocess.run(
            ["git", "add", "."],
            cwd=repo_dir,
            env=git_env,
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-q",
                "-m",
                "Initial commit",
            ],
            cwd=repo_dir,
            env=git_env,
            check=True,
        )
    return repo_dir


def make_evidence(
    tenant_id: str,
    content: str,
    *,
    user_id: str = "user-1",
    actor: str = "user",
    source_type: str = "chat",
    trust_tier: int = 0,
    sensitivity: int = 0,
    session_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    created_at: datetime | None = None,
) -> Evidence:
    """Convenience opaque-box Evidence builder."""
    return Evidence(
        tenant_id=tenant_id,
        user_id=user_id,
        actor=actor,
        source_type=source_type,
        content=content,
        trust_tier=trust_tier,
        sensitivity=sensitivity,
        session_id=session_id,
        metadata=dict(metadata or {}),
        created_at=created_at or datetime.now(UTC),
    )

"""Rank and combine authorized memory across the local, SQLite and PostgreSQL engines.

The engines provide storage and channel operations through RetrievalPipelineOps.
This module owns time and workspace scoping, fusion, ranking, token budgets,
confidence, abstention and explanations.
"""

from __future__ import annotations

import atexit
import json
import math
import os
import re
import threading
from collections import Counter, OrderedDict, deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from typing import Any, Protocol

from mnemosyne._callables import accepts_keywords
from mnemosyne._measurements import as_float
from mnemosyne.cid_lists import copy_field
from mnemosyne._temporal_anchors import anchor_reference_time, normalize_temporal_anchors, normalize_temporal_intervals
from mnemosyne.algorithms import fit_budget, hit_identity, interleave_hits, normalized_mmr_context
from mnemosyne.assertion_semantics import assertion_is_additive
from mnemosyne.calibration import (
    CalibrationSet,
    abstain_at_threshold,
    apply_neural_margin,
    neural_rerank_margin_signal,
    resolve_neural_rerank_logit,
    valid_conformal_threshold,
)
from mnemosyne.context_composer import _history_request, _words, is_conversational_request
from mnemosyne.access_policy import effective_max_sensitivity
from mnemosyne.local_paths import normalize_workspace, same_workspace
from mnemosyne.models import (
    OPERATIONAL_SOURCE_TYPES, PERSONAL_SOURCE_TYPES, TURN_SOURCE_TYPES,
    Hit, RetrievalResult, is_passage, optional_dt, parse_dt, record_dict,
    snapshot_value, utc_now, visible_tie_break,
)
from mnemosyne.knowledge_pages import page_visible_to
from mnemosyne.policy import OperatingPolicy
from mnemosyne.premise_verifier import PremiseConsistencyVerifier
from mnemosyne.retrieval import (
    _CHANGED_INITIALS,
    _citation_page,
    classify_scoped_evidence,
    projection_sources_readable,
    _dialogue_rows,
    _evidence_sources_readable,
    _item_field,
    GLOBAL_SENSEMAKING_CHANNEL,
    GLOBAL_SENSEMAKING_MODE,
    HashingEmbeddingProvider,
    LocalSimilarityReranker,
    QUERY_SUPPORT_STOPWORDS,
    QUERY_SUPPORT_THRESHOLD,
    PROSPECTIVE_MEMORY_CHANNEL,
    RetrievalAdapters,
    WORKING_MEMORY_CHANNEL,
    WORKSPACE_SCOPE_FILTER_KEY,
    _extract_user_grounding_text,
    _native_evidence_reader,
    _PRODUCT_FIELDS,
    _asked_attribute,
    _asked_speaker,
    _USER_SPEECH,
    _REFERENCED_EXCHANGE,
    DENSE_BACKGROUND_KEYS,
    activation_explain,
    answer_grounding_floor_report,
    dense_floor,
    apply_activation_scores,
    apply_workspace_retrieval_advisory,
    filter_derived_adapter_hits,
    gist_support_report,
    global_sensemaking_projection,
    is_hashing_embedding_provider,
    is_neural_rerank_metadata,
    normalise_query_term,
    TimeWindow,
    query_mode_from_filter,
    query_support,
    query_time_window,
    window_support_query,
    prospective_memory_hits,
    readable_working_items,
    require_supported_query_mode,
    resolve_query_timezone,
    schema_fast_path_rerank,
    semantic_entropy,
    spread_temporal_buckets,
    strip_workspace_broadcast_filter,
    workspace_broadcast_from_context,
    working_memory_route_hits,
)
from mnemosyne.security import TrustTier
from mnemosyne.text import BUDGET_MARKER, approx_tokens, facet_tokens, lexical_score, tokenize

# An operator override takes precedence over the capability tier.
# Serial and parallel retrieval must feed fusion in the same channel order.
_PARALLEL_CHANNELS_ENV = "MNEMOSYNE_PARALLEL_CHANNELS"
_PARALLEL_CHANNELS_TRUTHY = {"1", "true", "yes", "on"}
_PARALLEL_CHANNELS_DEFAULT_CACHE: tuple[str | None, bool] | None = None

#: Default-OFF LRU for whole retrieval results. Entries are written only after
#: budget fitting, policy redaction, retrieved-text sanitization, and access
#: marking; callers get defensive copies. The cache key includes an engine
#: mutation token so write-on-read access marks and ordinary writes invalidate
#: stale result entries instead of replaying obsolete lifecycle scores.
_RESULT_CACHE_SIZE_ENV = "MNEMOSYNE_RETRIEVAL_RESULT_CACHE_SIZE"
_RESULT_CACHE: OrderedDict[tuple[Any, ...], RetrievalResult] = OrderedDict()
_RESULT_CACHE_LOCK = threading.Lock()
_RESULT_CACHE_EPOCH = 0
_RESULT_CACHE_EXPLAIN_KEY = "retrieval_result_cache"

_CHANNEL_EXECUTOR: ThreadPoolExecutor | None = None
_CHANNEL_EXECUTOR_LOCK = threading.Lock()
_IN_CHANNEL_EXECUTOR = threading.local()

_INTENT_TEMPORAL_RE = re.compile(
    r"\b(?:when|yesterday|today|tonight|last\s+(?:night|week|month|year)|this\s+(?:week|month|year)|"
    r"\d+\s+(?:days?|weeks?|months?|years?)\s+ago|before|after|since|earliest|latest|recently|"
    r"most\s+recent|chronological|timeline)\b",
    re.IGNORECASE,
)
_INTENT_MULTIHOP_RE = re.compile(
    r"(?:\b[A-Z]\w*(?:'s|’s)\b|\b(?:reports?\s+to|assigned\s+to|led\s+by|managed\s+by|"
    r"depends?\s+on|connected\s+to|linked\s+to|works?\s+(?:for|with)|belongs?\s+to)\b)",
)
_INTENT_PREFERENCE_RE = re.compile(
    r"\b(?:prefer|prefers|preferred|preference|preferences|favorite|favourite|dislike|"
    r"always\s+use|never\s+use|usually|habit|habits|avoid|instead\s+of|workflow\s+style)\b",
    re.IGNORECASE,
)


def _get_channel_executor() -> ThreadPoolExecutor:
    """Return a shared module-level pool so retrieve() avoids per-call thread churn."""
    global _CHANNEL_EXECUTOR
    if _CHANNEL_EXECUTOR is None:
        with _CHANNEL_EXECUTOR_LOCK:
            if _CHANNEL_EXECUTOR is None:
                pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="mnemosyne-ch")
                atexit.register(pool.shutdown, wait=False)
                _CHANNEL_EXECUTOR = pool
    return _CHANNEL_EXECUTOR


def _read_channels(parallel: bool, *channels: Callable[[], Any] | None) -> list[Any]:
    """Keep each route in its fusion slot without scheduling disabled channels."""
    if not parallel:
        return [read() if read else None for read in channels]

    def run(read):
        _IN_CHANNEL_EXECUTOR.active = True
        try:
            return read()
        finally:
            _IN_CHANNEL_EXECUTOR.active = False

    pool = _get_channel_executor()
    futures = [pool.submit(run, read) if read else None for read in channels]
    return [future.result() if future else None for future in futures]


def _query_intent_route_weights(
    query: str, *, has_window: bool
) -> dict[str, float] | None:
    """Query-intent-conditioned RRF priors within immutable [0.05, 0.65] bounds.

    Returns ``None`` for generic factual queries so flat RRF (and legacy
    characterization goldens) stay unchanged.
    """
    if has_window or _INTENT_TEMPORAL_RE.search(query):
        return {
            "vector": 0.40,
            "lexical": 0.35,
            "graph": 0.15,
            "working": 0.35,
            "prospective": 0.20,
        }
    if _INTENT_MULTIHOP_RE.search(query):
        return {
            "vector": 0.35,
            "lexical": 0.25,
            "graph": 0.45,
            "working": 0.25,
            "prospective": 0.15,
        }
    if _INTENT_PREFERENCE_RE.search(query):
        return {
            "vector": 0.45,
            "lexical": 0.35,
            "graph": 0.15,
            "working": 0.30,
            "prospective": 0.20,
        }
    return None


def _parallel_channels_default_enabled() -> bool:
    """Default the overlap lane from the resolved capability tier.

    The capability probe may import optional acceleration libraries, so cache the
    resolved posture per explicit tier override. Hardware facts are stable for a
    process, while an operator-set ``MNEMOSYNE_PARALLEL_CHANNELS`` bypasses this
    helper entirely.
    """
    global _PARALLEL_CHANNELS_DEFAULT_CACHE
    override = os.environ.get("MNEMOSYNE_CAPABILITY_TIER")
    if _PARALLEL_CHANNELS_DEFAULT_CACHE is not None and _PARALLEL_CHANNELS_DEFAULT_CACHE[0] == override:
        return _PARALLEL_CHANNELS_DEFAULT_CACHE[1]

    from mnemosyne import capability

    tier, _ = capability.resolve_tier()
    enabled = tier != "floor"
    _PARALLEL_CHANNELS_DEFAULT_CACHE = (override, enabled)
    return enabled


def parallel_channels_enabled() -> bool:
    raw = os.environ.get(_PARALLEL_CHANNELS_ENV)
    if raw is not None:
        return raw.strip().lower() in _PARALLEL_CHANNELS_TRUTHY
    return _parallel_channels_default_enabled()


def _parallel_for_retrieval(ops) -> bool:
    if getattr(_IN_CHANNEL_EXECUTOR, "active", False):
        return False
    # The built-in CPU routes share a local scan. Their native kernels already
    # parallelize large batches. Keep overlap for remote and custom readers.
    if (_PARALLEL_CHANNELS_ENV not in os.environ and _is_default_local_adapters(ops.adapters)
            and ops.adapters.lexical_backend in {"local-bm25-lite", "sqlite-fts5"}):
        return False
    return parallel_channels_enabled()


def retrieval_result_cache_size() -> int:
    raw = os.environ.get(_RESULT_CACHE_SIZE_ENV, "0").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def _cache_fingerprint(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return repr(value)


def _clone_hit(hit: Hit) -> Hit:
    return hit.with_metadata(copy_field(hit.metadata, {}))


def _clone_result(result: RetrievalResult) -> RetrievalResult:
    return RetrievalResult(
        result.query, [_clone_hit(hit) for hit in result.hits], result.confidence, result.abstained,
        result.uncertainty_note, result.token_budget, result.used_tokens, copy_field(result.explain, {}),
    )


def _engine_result_cache_token(
    ops: RetrievalPipelineOps,
    *,
    tenant_id: str,
    branch: str,
    effective_filter: dict[str, Any],
) -> Any | None:
    token_fn = getattr(ops, "_retrieval_result_cache_token", None)
    if callable(token_fn):
        return token_fn(tenant_id, branch, effective_filter)
    token_fn = getattr(ops, "_retrieval_cache_token", None)
    if callable(token_fn):
        return token_fn(tenant_id, branch, effective_filter)
    store_version = getattr(ops, "_store_version", None)
    if store_version is not None:
        return ("local", id(ops), store_version)
    return None


def _adapter_cache_key(ops: RetrievalPipelineOps) -> tuple[Any, ...]:
    return (
        ops.adapters.embedding.name,
        ops.adapters.embedding.dims,
        ops.adapters.reranker.name if ops.adapters.reranker is not None else None,
        ops.adapters.lexical_backend,
        ops.adapters.graph_backend,
    )


def _result_cache_key(
    ops: RetrievalPipelineOps,
    *,
    query: str,
    tenant_id: str,
    branch: str,
    deep: bool,
    effective_filter: dict[str, Any],
    workspace_broadcast: dict[str, Any],
    k: int,
    graph_k: int,
    policy: OperatingPolicy,
    workspace_scope: str | None = None,
) -> tuple[Any, ...] | None:
    if retrieval_result_cache_size() <= 0 or deep or workspace_broadcast.get("applied"):
        return None
    implicit_clock = not any(
        parse_dt(effective_filter.get(name)) for name in ("as_of", "evaluated_at", "working_evaluated_at")
    )
    if implicit_clock and (
        _working_route_requested(effective_filter)
        or isinstance(effective_filter.get("prospective_owner"), Mapping)
        or query_time_window(query, utc_now(), query_timezone=effective_filter.get("query_timezone")) is not None
    ):
        # A session read that names no instant is evaluated at the clock, and
        # a reminder can become due or a working item expire without anything
        # in the store changing. Cached, the answer would keep serving the item
        # after it expired. Relative calendar windows likewise change at midnight
        # without a store mutation. A read that names its instant carries it in
        # the filter, so in the key, and is cached as before.
        return None
    token = _engine_result_cache_token(
        ops,
        tenant_id=tenant_id,
        branch=branch,
        effective_filter=effective_filter,
    )
    if token is None:
        return None
    return (
        "retrieval-result-v1",
        _cache_fingerprint(token),
        query,
        tenant_id,
        branch,
        deep,
        k,
        graph_k,
        _cache_fingerprint(effective_filter),
        _cache_fingerprint(policy.to_dict()),
        _adapter_cache_key(ops),
        workspace_scope,
    )


def _result_cache_get(key: tuple[Any, ...]) -> RetrievalResult | None:
    with _RESULT_CACHE_LOCK:
        cached = _RESULT_CACHE.get(key)
        if cached is None:
            return None
        _RESULT_CACHE.move_to_end(key)
        return _clone_result(cached)


def purge_retrieval_results(tenant_id: str) -> None:
    """Drop retained text, including the query. A pre-commit read cannot republish it."""
    global _RESULT_CACHE_EPOCH
    with _RESULT_CACHE_LOCK:
        _RESULT_CACHE_EPOCH += 1
        for key in list(_RESULT_CACHE):
            if key[3] == tenant_id:
                del _RESULT_CACHE[key]


def _result_cache_put(key: tuple[Any, ...], result: RetrievalResult, epoch: int) -> bool:
    size = retrieval_result_cache_size()
    with _RESULT_CACHE_LOCK:
        if not size or epoch != _RESULT_CACHE_EPOCH:
            return False
        _RESULT_CACHE[key] = _clone_result(result)
        _RESULT_CACHE.move_to_end(key)
        while len(_RESULT_CACHE) > size:
            _RESULT_CACHE.popitem(last=False)
        return True


def _result_cache_explain(*, hit: bool, stored: bool) -> dict[str, Any]:
    return {
        "backend": "process_lru",
        "enabled": True,
        "hit": hit,
        "stored": stored,
    }


def _fast_graph_hits(hits: list[Hit], *, deep: bool) -> list[Hit]:
    if deep:
        return hits
    return [
        hit
        for hit in hits
        if not (
            hit.kind == "relation"
            and str((hit.metadata if isinstance(hit.metadata, dict) else {}).get("predicate") or "").lower()
            == "summary-derived-gist"
        )
    ]


def _working_route_requested(effective_filter: dict[str, Any]) -> bool:
    return any(
        key in effective_filter
        for key in (
            "session_id",
            "working_session_id",
            "evaluated_at",
            "working_evaluated_at",
        )
    )


def _working_session_id(effective_filter: dict[str, Any]) -> str | None:
    raw = effective_filter.get("working_session_id", effective_filter.get("session_id"))
    if not isinstance(raw, str) or not raw.strip():
        return None
    return raw.strip()


def _requested_max_trust_tier(effective_filter: Mapping[str, Any], policy: OperatingPolicy) -> int:
    """The least-trusted tier this search still admits, as a durable channel reads it.

    ``max_trust_tier`` is the ceiling the caller asked for and ``min_trust_tier``
    is its legacy alias, honoured only when no ``max_trust_tier`` was given; the
    policy ceiling stands when the caller named neither. The working route reads
    the request exactly as the durable channels read it, so a session item can
    never enter the one ranked list at a trust quality a durable hit was dropped
    for - and cannot colour confidence or duplicate fusion from there.
    """

    for key in ("max_trust_tier", "min_trust_tier"):
        if effective_filter.get(key) is not None:
            try:
                return int(effective_filter[key])
            except (TypeError, ValueError):
                break
    default_max_trust = (
        int(TrustTier.UNTRUSTED_EXTERNAL)
        if bool(effective_filter.get("include_quarantined", False))
        else int(policy.max_trust_tier)
    )
    return default_max_trust


def _working_memory_route(
    ops: RetrievalPipelineOps,
    *,
    query: str,
    tenant_id: str,
    branch: str,
    k: int,
    effective_filter: dict[str, Any],
    policy: OperatingPolicy,
    evaluated_at: datetime,
) -> tuple[list[Hit], dict[str, Any]]:
    """Load the optional fourth route without widening the existing stores."""

    requested = _working_route_requested(effective_filter)
    session_id = _working_session_id(effective_filter)
    report: dict[str, Any] = {
        "version": "working-memory-route.v1",
        "requested": requested,
        "session_id_present": session_id is not None,
        "evaluated_at": None,
        "status": "not_requested",
        "reason": "no_working_selector",
        "candidate_count": 0,
        "selected_count": 0,
        "data_only": True,
        "promotion_gate_required": True,
        "used_for_ranking": False,
    }
    if not requested or session_id is None:
        report["reason"] = "missing_session_selector"
        return [], report
    report["evaluated_at"] = evaluated_at.isoformat()

    try:
        list_working = getattr(ops, "list_working", None)
        if not callable(list_working):
            report.update({"status": "unavailable", "reason": "working_store_not_exposed"})
            return [], report
        items = _scope_working_items(
            list(list_working(tenant_id, session_id, as_of=evaluated_at) or []), effective_filter
        )
        items = readable_working_items(
            ops, items, tenant_id=tenant_id,
            filt=effective_filter, policy=policy,
        )
        embedder = getattr(getattr(ops, "adapters", None), "embedding", None)
        if embedder is None:
            embedder = getattr(ops, "embedder", None)
        scoped = working_memory_route_hits(
            items,
            query=query,
            tenant_id=tenant_id,
            session_id=session_id,
            evaluated_at=evaluated_at,
            branch=branch,
            limit=k,
            access_context=effective_filter,
            policy_max_sensitivity=policy.max_sensitivity,
            max_trust_tier=_requested_max_trust_tier(effective_filter, policy),
            embedder=embedder,
        )
        _stamp_working_kind(scoped, items)
    except Exception as exc:  # optional route failures must not suppress durable retrieval
        report.update(
            {
                "status": "unavailable",
                "reason": "working_store_error",
                "error_type": type(exc).__name__,
            }
        )
        return [], report
    report.update(
        {
            "status": "applied",
            "reason": "session_scoped_active_items",
            "candidate_count": len(scoped),
            "selected_count": len(scoped),
            "used_for_ranking": bool(scoped),
        }
    )
    return scoped, report


#: Reserved retrieval-filter key: the caller's own token budget for the hits.
TOKEN_BUDGET_FILTER_KEY = "token_budget"

#: Per-hit diagnostics a lean answer leaves out (:func:`lean_retrieval_payload`).
LEAN_HIT_DIAGNOSTIC_KEYS = frozenset((
    "standing",
    "standing_observability",
    "reality_monitoring",
    "retrieved_text",
    "activation",
    "privacy",
    "lifecycle",
    # Ranking and storage internals: the hit's own trust_tier and sensitivity
    # already carry its least-trusted source.
    "reranker",
    "rerank_is_neural",
    "rerank_score",
    "dense_score",
    "dense_bg_p95",
    "dense_bg_median",
    "dense_bg_rows",
    "stored_embedding_used",
    "stored_media_embedding",
    "embedding_partition",
    "standing_rank_multiplier",
    "created_at_source",
    "multi_granularity",
    "content_pointer",
    "modality",
    "access_count",
    "last_accessed",
    "graph_lifted_from_relation",
    "source_evidence_security",
))

_LEADING_STAMP_RE = re.compile(
    r"^\s*(?:\[\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\]\s*)+"
)
# ``User: `` before a line of conversation: one word, then a colon.
_LEADING_SPEAKER_RE = re.compile(r"^\s*[^\W\d_][\w-]{0,31}\s*:\s+")

#: The working-memory kind a client uses to mirror a line of conversation.
CONVERSATION_TURN_KIND = "conversation_turn"
#: Where a working hit says which kind of working item it is.
WORKING_KIND_METADATA_KEY = "working_kind"
#: High-priority working memory kinds reserved for live active session constraints.
PRIORITY_WORKING_KINDS = frozenset({"active_goal", "active_constraint", "current_plan"})
PRIORITY_WORKING_SUB_BUDGET_FRACTION = 0.20


def _is_priority_working(hit: Hit) -> bool:
    if hit.kind == "intention":
        return True  # a due reminder needs no topical cue either
    if hit.kind != "working" and hit.metadata.get("memory_type") != "working":
        return False
    kind = hit.metadata.get(WORKING_KIND_METADATA_KEY) or hit.metadata.get("working_kind") or hit.metadata.get("kind")
    if not kind:
        wm_meta = hit.metadata.get("working_memory")
        if isinstance(wm_meta, Mapping):
            kind = wm_meta.get("kind") or wm_meta.get("working_kind")
    return str(kind or "").strip() in PRIORITY_WORKING_KINDS


def requested_token_budget(effective_filter: Mapping[str, Any], policy: OperatingPolicy) -> int:
    """The budget the hits are fitted to: the caller's own, never above the policy's.

    A request above ``policy.token_budget`` is clamped to it rather than
    refused; anything that is not a positive integer is refused.
    """

    raw = effective_filter.get(TOKEN_BUDGET_FILTER_KEY)
    if raw is None:
        return policy.token_budget
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise ValueError("token_budget must be a positive integer")
    return min(policy.token_budget, raw)


def _scope_working_items(items: list[Any], effective_filter: Mapping[str, Any]) -> list[Any]:
    """Narrow a session's working items to the authenticated subject, when one is named.

    ``working_user_id`` / ``working_agent_id`` are set by a caller that has
    verified a session identity; without them the route stays session-scoped,
    exactly as before.
    """

    scoped = items
    for key, field_name in (("working_user_id", "user_id"), ("working_agent_id", "agent_id")):
        wanted = effective_filter.get(key)
        if isinstance(wanted, str) and wanted.strip():
            subject = wanted.strip()
            scoped = [item for item in scoped if str(_item_field(item, field_name) or "") == subject]
    return scoped


def _stamp_working_kind(hits: list[Hit], items: list[Any]) -> None:
    """Say on each working hit which kind of working item it is."""

    kinds: dict[str, str] = {}
    for item in items:
        item_id = _item_field(item, "item_id") or _item_field(item, "id")
        kind = _item_field(item, "kind")
        if isinstance(item_id, str) and isinstance(kind, str) and kind.strip():
            kinds[item_id.strip()] = kind.strip()
    for hit in hits:
        kind = kinds.get(hit.id)
        if kind:
            hit.metadata[WORKING_KIND_METADATA_KEY] = kind


def _line_readings(text: str, *, spoken: bool) -> set[str]:
    """What a stored line says, in each form it may have been written in.

    The moment a line was said is not part of its words, so a leading
    ``[timestamp]`` is set aside. A line of conversation (``spoken``) is also
    read without its leading ``Speaker:`` label, because either copy of a turn
    may or may not carry one. Nothing else is set aside: ``[unconfirmed] ...``
    and, outside a conversation, ``Rumour: ...`` say something the bare line
    does not.
    """

    body = _LEADING_STAMP_RE.sub("", text or "", count=1).strip()
    readings = {body.casefold()}
    if spoken:
        readings.add(_LEADING_SPEAKER_RE.sub("", body, count=1).strip().casefold())
    readings.discard("")
    return readings


def _same_words(first: str, second: str, *, spoken: bool = False) -> bool:
    """True when two stored lines are the same text.

    A fragment is a different memory: ``4411`` is not the line
    ``the old gate code is 4411``.
    """

    return not _line_readings(first, spoken=spoken).isdisjoint(_line_readings(second, spoken=spoken))


_SCHEDULE_QUERY = re.compile(
    r"\bhow (?:many (?:days|times) (?:a|per|each) week|often) do I "
    r"(?:attend|take|go to|practice|train|visit)\s+(.+?)[?.!]*$", re.I,
)
_SALES_QUERY = re.compile(
    r"\bhow much (?:have|did) I (?:make|made|earn|earned|receive|received) "
    r"(?:from|by) selling (.+?)[?.!]*$", re.I,
)
_WEEKLY_SCHEDULE = re.compile(
    r"\b(?:mon|tues|wednes|thurs|fri|satur|sun)days?\b|\b(?:once|twice|\d+ times) "
    r"(?:a|per|each) week\b", re.I,
)
_SALE_QUANTITY = re.compile(
    r"[$£€]\s*\d|\b(?:\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten)\b", re.I,
)


def _rank_quantified_self_reports(query: str, hits: list[Hit]) -> None:
    """Prefer first-person schedule or sales measurements among already admitted sources."""
    schedule = _SCHEDULE_QUERY.search(query)
    sales = None if schedule else _SALES_QUERY.search(query)
    match = schedule or sales
    if match is None or len(hits) < 2:
        return
    topic = re.split(r"\b(?:this|last|in the|during|since|over the)\b", match[1], maxsplit=1, flags=re.I)[0]
    nouns = {normalise_query_term(t) for t in tokenize(topic) if len(t) > 2} - QUERY_SUPPORT_STOPWORDS
    if not nouns:
        return

    def measured(hit: Hit) -> bool:
        if hit.kind != "evidence" or (hit.metadata or {}).get("actor") == "assistant":
            return False
        text = _extract_user_grounding_text(hit.text, require_user=True)
        for sentence in re.split(r"(?<=[.!?;])\s+|\n", text):
            if (sentence.endswith("?") or not re.search(r"\b(?:I|my|we|our)\b", sentence, re.I)
                    or re.search(r"\b(?:if|unless|might|would|never|not|hope|plan|want|considering|thinking)\b", sentence, re.I)):
                continue
            if not nouns.intersection(normalise_query_term(t) for t in tokenize(sentence)):
                continue
            if schedule and _WEEKLY_SCHEDULE.search(sentence):
                return True
            if sales and _SALE_QUANTITY.search(sentence) and re.search(
                r"\b(?:sell|selling|sold|charged|earned|received)\b", sentence, re.I
            ):
                return True
        return False

    # Preserve the admitted set, relevance order within each group, and all
    # positions outside the five-source grounding window.
    hits[:5] = sorted(hits[:5], key=measured, reverse=True)


# Enumeration questions ("how many", "list every") need coverage beyond the top-k prose hits.
_ENUMERATION_CUE_RE = re.compile(
    r"\b(?:how\s+many|how\s+much\s+total|how\s+often|all\s+the|every\s+time|list\s+(?:all|every|each))\b",
    re.I,
)


def _enumeration_rows(coverage: _FacetCoverage, shown: list[Hit], candidates: list[Hit], floor: float,
                      budget_tokens: int, cap: int = 48) -> dict[str, Any] | None:
    """Compact cited rows for further candidates that match the question; ranking is untouched."""
    shown_keys = {(hit.kind, hit.id) for hit in shown}
    rows: list[dict[str, Any]] = []
    matched = 0
    for hit in candidates:
        if (hit.kind, hit.id) in shown_keys or float(hit.score or 0.0) < floor:
            continue
        if not coverage.mentions_query(hit.text):
            continue
        shown_keys.add((hit.kind, hit.id))
        matched += 1
        if len(rows) >= cap:
            continue
        snippet = " ".join(hit.text.split())[:160]
        cost = approx_tokens(snippet)
        if cost > budget_tokens:
            continue
        budget_tokens -= cost
        interval = _event_time_interval(hit)
        rows.append({
            "id": hit.id, "kind": hit.kind, "branch": hit.branch,
            "created_at": hit.metadata.get("created_at") or hit.metadata.get("_candidate_created_at"),
            "event_start": interval[0].isoformat() if interval else None,
            "event_end": interval[1].isoformat() if interval else None,
            "snippet": snippet, "source_cids": list(hit.provenance or [hit.id]),
        })
    if not matched:
        return None
    return {"rows": rows, "matched": matched, "shown": len(rows), "truncated": len(rows) < matched}


def _event_time_interval(hit: Hit) -> tuple[datetime, datetime] | None:
    """Only authorized event metadata can establish an occurrence; creation time is not a substitute."""
    start_value = hit.metadata.get("event_start") or hit.metadata.get("occurred_start")
    end_value = hit.metadata.get("event_end") or hit.metadata.get("occurred_end")
    if start_value is None:
        return None
    try:
        start = parse_dt(start_value)
        end = parse_dt(end_value) if end_value is not None else start
    except (ValueError, TypeError, OverflowError):
        return None
    if start is None or end is None or end < start:
        return None
    return start, end


# A relational question for the entity bridge: a possessive of any case ("my
# sister's manager", "Ilromisa's manager") or a linking phrase. "What's", "it's",
# "let's" and the like are contractions of is/us, not possessives.
_BRIDGE_CUE_RE = re.compile(r"\b(\w+)['’]s\s+\w|\b(?:of the|assigned to|reports to|led by)\b", re.IGNORECASE)
_BRIDGE_CONTRACTION_HEADS = frozenset({
    "what", "who", "where", "when", "how", "why", "that", "there", "here", "it", "he", "she",
    "let", "everyone", "someone", "something", "nothing",
})


def _relational_bridge_cue(query: str) -> bool:
    return any(
        match.group(1) is None or match.group(1).casefold() not in _BRIDGE_CONTRACTION_HEADS
        for match in _BRIDGE_CUE_RE.finditer(query)
    )


# Bridge entities also include lowercase identifiers (redis-cache, db-02, src/app.py, getUser),
# which are the usual entity names in coding and ops memory.
_BRIDGE_IDENTIFIER = r"|\b[a-z0-9]+(?:[-_./][a-z0-9]+)+\b|\b[a-z]+[A-Z]\w*\b"
_BRIDGE_LEAD_NOISE = frozenset(
    "yesterday today tomorrow btw fyi ok okay remember update note so also please hey hi".split()
)


def _bridge_entities(text: str, identifiers: bool = True):
    # consolidation imports the engines, which import this module.
    from mnemosyne.consolidation import _SALIENT_ENTITY, _entity_span

    for match in re.finditer(_SALIENT_ENTITY.pattern + (_BRIDGE_IDENTIFIER if identifiers else ""), text):
        words = _entity_span(match.group()).split()
        while len(words) > 1 and words[0].casefold() in _BRIDGE_LEAD_NOISE:
            words.pop(0)
        entity = " ".join(words)
        # Dates, numbers, versions and dotted abbreviations (e.g, i.e) are not entities; short names (Bob, AWS) are.
        if (len(entity) < 4 and not entity[:1].isupper()) or re.fullmatch(r"v?[\d./:-]+", entity):
            continue
        yield entity


def _question_focus_queries(query: str) -> list[str]:
    """The questions inside a multi-sentence prompt, without lead-ins like "quick question:"."""
    from mnemosyne.context_composer import _split_request_sentences

    sentences = _split_request_sentences(query)
    if len(sentences) < 2:
        return []
    questions = []
    for sentence in sentences:
        if sentence.rstrip().endswith("?"):
            # A lead-in colon is followed by a space; "at 9:30?" and "https://" are not lead-ins.
            sentence = re.sub(r"^[^:?]{1,40}:\s+", "", sentence)
            sentence = re.sub(r"^(?:and|also|but|so)\s+", "", sentence, flags=re.I)
            # "It failed again. Why?" has no topic of its own to rank on or to abstain the prompt for.
            if query_support(sentence, [])["query_terms"]:
                questions.append(sentence)
    return questions[:3]


def _recap_question(query: str, questions: list[str]) -> str | None:
    """A definite reference to a prior discussion needs the topic in the preceding sentence."""
    if len(questions) == 1 and re.search(r"\b(?:the|its?|that|this|those|them|these|there)\b", questions[0], re.I):
        lead, sep, _ = query.rpartition(questions[0])
        if sep and (_asked_speaker(lead) or re.search(r"\b(?:we discussed|you mentioned|you recommended)\b", lead, re.I)):
            return questions[0]
    return None


def _ground_recap(query: str, question: str, hits: list[Hit], report: dict) -> None:
    """The named topic and the requested attribute must have a common witness."""
    anchors = report.get("anchor_grounding")
    if not anchors or not anchors.get("satisfied"):
        return
    for hit in hits[:5]:
        if (query_support(question, [hit])["score"] >= QUERY_SUPPORT_THRESHOLD
                and query_support(query, [hit])["anchor_grounding"]["satisfied"]):
            report["recap_source"] = hit.id
            report["score"] = max(report["score"], QUERY_SUPPORT_THRESHOLD)
            return
    anchors["satisfied"] = False
    anchors["missing_arguments"].append("followup_topic")
    report["score"] = min(report["score"], 0.35)


_SEQUENCE_ORDER_RE = re.compile(
    r"\b(order of (?:the|all)|from earliest to latest|from latest to earliest|earliest to latest|latest to earliest|earliest first|latest first|which .{1,25} first|which .{1,25} second)\b",
    re.IGNORECASE,
)
# "My first job", "the last book I read", "where did I work most recently": an order with no span.
_ORDER_CUE_RE = re.compile(
    r"\b(?:(?:my|the|our|your|his|her|their)\s+(?:very\s+)?(?P<early>first|earliest|original|oldest)\b"
    r"(?!\s+(?:name|step|thing)s?\b)"
    r"|(?:my|the|our|your|his|her|their)\s+(?:latest|newest|most\s+recent|last)\b(?!\s+(?:name|resort|step|thing)s?\b)"
    r"|most\s+recently|last\s+time|(?:did|have|has|had|was|were)\s+(?:i|we|you|he|she|they)\s+last)\b",
    re.IGNORECASE,
)


def _verbatim_excerpt(query: str, candidates: Sequence[Hit]) -> bool:
    """A time cue inside a copied passage describes the passage, not a sort request."""
    from mnemosyne.context_composer import _single_request_only, _split_request_sentences

    if "?" in query or not any(h.kind == "evidence" and query in h.text for h in candidates):
        return False
    sentences = _split_request_sentences(query)
    return len(sentences) > 1 and not any(map(_single_request_only, sentences))


def _best_round_span(hit: Hit) -> tuple[int, int] | None:
    """Find the ranker's best round in the unmodified source, ignoring speaker labels."""
    receipt = hit.metadata.get("multi_granularity")
    if not isinstance(receipt, Mapping) or (as_float(receipt.get("max_round_score")) or 0) <= 0:
        return None
    text = receipt.get("best_round_text")
    if not isinstance(text, str):
        return None
    first, end = None, 0
    for line in text.splitlines():
        words = re.sub(r"^\s*(?:User|Assistant):", "", line).split()
        if words:
            pattern = r"(?<!\S)" + r"\s+".join(map(re.escape, words)) + r"(?!\S)"
            match = re.compile(pattern).search(hit.text, end)
            if not match:
                return None
            if first is None:
                first = match.start()
            end = match.end()
    return (first, end) if first is not None else None


#: Score multiplier for hits captured in the asking workspace (boost only, never a penalty).
WORKSPACE_AFFINITY_FACTOR = 1.15


def _boost_same_workspace(
    ops: RetrievalPipelineOps, hits: list[Hit], workspace: str, *, tenant_id: str, branch: str, width: int
) -> tuple[list[Hit], dict[str, Any]]:
    """Lift the top ``width`` hits captured in ``workspace`` (or a parent or subdirectory of it).

    Evidence reads its own metadata, a derived hit its sources' (any match counts). Erased or
    missing rows have no workspace. Boosted hits move up past lower scores; nothing moves down.
    """
    head = hits[:width]
    sources = {
        # shortcut: a derived hit is judged by its first 8 sources, so a get_evidence fallback stays
        # bounded per query; read them all once every engine has evidence_metadata_many.
        (hit.kind, hit.id): [hit.id] if hit.kind == "evidence"
        else [cid for cid in hit.provenance if isinstance(cid, str)][:8]
        for hit in head
    }
    cids = list(dict.fromkeys(cid for cited in sources.values() for cid in cited))
    meta_many = getattr(ops, "evidence_metadata_many", None)
    if callable(meta_many):
        metas = meta_many(tenant_id, cids, branch) if cids else {}
    else:
        metas = {}
        for cid in cids:
            row = ops.get_evidence(tenant_id, cid, branch)
            if row is not None and not getattr(row, "erased", False):
                metas[cid] = row.metadata

    def captured_here(cid: str) -> bool:
        meta = metas.get(cid)
        if not isinstance(meta, Mapping):
            return False
        tool = meta.get("tool_observation")
        where = meta.get("workspace") or (tool.get("cwd") if isinstance(tool, Mapping) else None)
        return same_workspace(normalize_workspace(where), workspace)

    boosted = {
        (hit.kind, hit.id) for hit in head
        if math.isfinite(hit.score) and hit.score > 0 and any(map(captured_here, sources[(hit.kind, hit.id)]))
    }
    report = {"applied": bool(boosted), "factor": WORKSPACE_AFFINITY_FACTOR,
              "boosted_ids": [hit.id for hit in head if (hit.kind, hit.id) in boosted]}
    if not boosted:
        return hits, report
    up = [replace(hit, score=hit.score * WORKSPACE_AFFINITY_FACTOR) for hit in head if (hit.kind, hit.id) in boosted]
    rest = [hit for hit in head if (hit.kind, hit.id) not in boosted]
    merged: list[Hit] = []
    while up and rest:  # both keep their own order; a lifted hit passes only lower scores
        merged.append(up.pop(0) if up[0].score > rest[0].score else rest.pop(0))
    return merged + up + rest + hits[width:], report


def _score_cliff(hits: list[Hit], ratio: float | None, skip: str | None) -> tuple[list[Hit], dict[str, Any]]:
    """Where a relative score cutoff falls in ``hits`` (always reported); it trims only when ``ratio`` is set.

    Priority working memory, due reminders and required hits are never cut, and the best hit stays.
    """
    report: dict[str, Any] = {"applied": False, "ratio": ratio}
    scores = [float(hit.score) for hit in hits]
    if skip is None and not all(math.isfinite(score) and score > 0 for score in scores):
        skip = "non_positive_or_non_finite_score"  # signed reranker logits have no ratio
    if skip is not None or len(hits) < 2:
        report["skipped"] = skip or "fewer_than_two_hits"
        return hits, report
    drops = [scores[i + 1] / scores[i] for i in range(len(scores) - 1)]
    at = min(range(len(drops)), key=drops.__getitem__)
    report.update({"cliff_after_rank": at + 1, "cliff_ratio": round(drops[at], 6)})
    protected = [_is_priority_working(hit) or bool(hit.metadata.get("required")) for hit in hits]
    top = max((score for score, keep in zip(scores, protected) if not keep), default=0.0)
    kept = [hit for hit, score, keep in zip(hits, scores, protected) if keep or score >= (ratio or 0.0) * top]
    report["would_keep"] = len(kept)
    if ratio is None or len(kept) == len(hits):
        return hits, report
    report["applied"] = True
    return kept, report


def _trim_hit_window(hit: Hit, query: str = "", max_tokens: int = 600) -> Hit:
    """Select one contiguous source excerpt. Score and serve exactly the same characters."""
    text = hit.text
    if approx_tokens(text) <= max_tokens:
        return hit
    from mnemosyne.passages import window_spans

    # Leave space for both markers. At very small budgets spend it on the evidence instead.
    marker = BUDGET_MARKER if max_tokens >= 32 else ""
    room = max(1, 4 * max_tokens - (80 if marker else 0))
    spans = window_spans(text, max(1, (room - 2) // 3)) or [(0, min(room, len(text)))]
    terms = set(tokenize(query)) - QUERY_SUPPORT_STOPWORDS
    wanted = set(map(normalise_query_term, terms))
    overlap = [0]
    matches = []
    frequency: Counter[str] = Counter()
    anchor = _best_round_span(hit)
    anchored = []
    for i, (start, end) in enumerate(spans):
        tokens = tokenize(text[start:end]) if terms else ()
        overlap.append(overlap[-1] + sum(t in terms for t in tokens))
        found = wanted.intersection(map(normalise_query_term, tokens))
        matches.append(found or ())
        if found:
            frequency.update(found)
        if anchor and start < anchor[1] and end > anchor[0]:
            anchored.append(i)
    # Distinct query terms count once, weighted by their rarity in this document.
    weights = {t: math.log((len(spans) - df + .5) / (df + .5) + 1.) for t, df in frequency.items()}
    segment = hit.metadata.get("dense_segment")
    if isinstance(segment, dict):
        a, b = segment.get("char_start"), segment.get("char_end")
        if type(a) is not int or type(b) is not int or not 0 <= a < b <= len(text):
            segment = None
    else:
        segment = None

    # Both window edges advance monotonically, even for very large budgets.
    covered: Counter[str] = Counter()
    relevant: deque[int] = deque()
    hi = 0
    best = ()
    for lo, (start, _) in enumerate(spans):
        while hi < len(spans) and spans[hi][1] - start <= room:
            if matches[hi]:
                covered.update(matches[hi])
                relevant.append(hi)
            hi += 1
        end = spans[hi - 1][1]
        contains = bool(anchored and lo <= anchored[0] and hi > anchored[-1])
        # When two excerpts cover the same terms, keep their surrounding context.
        before = spans[relevant[0]][0] - start if relevant else 0
        after = end - spans[relevant[-1]][1] if relevant else 0
        score = (
            contains or bool(anchored and lo >= anchored[0] and hi - 1 <= anchored[-1]),
            sum(weights[t] for t, count in covered.items() if count),
            bool(segment and start < b and end > a),
            min(anchored[0] - lo, hi - 1 - anchored[-1]) if contains else 0,
            overlap[hi] - overlap[lo],
            min(before, after), after > 0,
        )
        if score > best:
            best, left, right = score, start, end
        if matches[lo]:
            relevant.popleft()
            covered.subtract(matches[lo])
    # Do not truncate a short conclusion when it fits in the marker's space.
    marker_size = len(marker) + 2 if marker else 0
    available = left + 4 * max_tokens - (marker_size if left else 0)
    if len(text) <= available:
        right = len(text)
    elif right < len(text) and text[right] in " \t" and text[right - 1] not in ".!?。！？":
        # Finish a sentence cut by a long identifier instead of dropping its last word.
        end_mark = re.compile(r"[.!?。！？](?![.\d])").search(text, right, available - marker_size)
        if end_mark:
            right = end_mark.end()
    prefix = marker + "\n\n" if marker and left > spans[0][0] else ""
    suffix = "\n\n" + marker if marker and right < spans[-1][1] else ""
    window = {"char_start": left, "char_end": right, "trimmed": True}
    return replace(hit, text=prefix + text[left:right] + suffix, metadata={**hit.metadata, "text_window": window})


def _fit_budget(hits: Sequence[Hit], budget: int, min_distinct_hits: int = 5, query: str = "") -> list[Hit]:
    """Fit hits into token budget, dynamically trimming oversized sessions to top-scoring passage
    windows (~600 tokens) so at least min(len(hits), min_distinct_hits) distinct hits fit."""
    return _fit_budget_packed(None, list(hits), budget, query, min_distinct_hits)[0]


def _fit_budget_packed(
    ops: RetrievalPipelineOps | None,
    hits: list[Hit],
    budget: int,
    query: str = "",
    min_distinct_hits: int = 5,
    cap_oversized: bool = False,
) -> tuple[list[Hit], int]:
    originals = hits
    if cap_oversized:
        # One long item must not spend most of the budget: keep its best window. The cap scales
        # with the budget, so a large-budget caller sees whole items as before.
        cap = max(600, budget // 4)
        hits = [_trim_hit_window(hit, query, max_tokens=cap) for hit in hits]
    fit = ops._fit_budget if ops is not None else fit_budget
    kept, used = fit(hits, budget)
    target = min(len(hits), min_distinct_hits)
    if len(kept) >= target:
        return kept, used
    cap = max(200, min(600, budget // target))
    # A second pass must start from the original source, not the first pass's markers.
    return fit([_trim_hit_window(hit, query, max_tokens=cap) for hit in originals], budget)


#: Token cap for the partner turn attached to a conversation-turn hit.
PAIRED_TURN_MAX_TOKENS = 200


def _attach_paired_turns(
    ops: RetrievalPipelineOps,
    hits: list[Hit],
    *,
    tenant_id: str,
    branch: str,
    filt: Mapping[str, Any],
    policy: OperatingPolicy,
    budget: int,
    used: int,
    query: str = "",
    rows=None,
) -> int:
    """Attach a turn hit's linked question or reply as data; it never ranks or supports.

    The partner passes the same read gate as a cited source (trust ceiling,
    sensitivity, access policy, erasure, quarantine) and counts against the budget.
    """
    turns = [h for h in hits if h.kind == "evidence" and h.metadata.get("source_type") == "learning_turn"]
    if not turns or used >= budget:
        return used
    present = {hit.id for hit in hits if hit.kind == "evidence"}
    if rows is None:
        rows = _dialogue_rows(ops, tenant_id, branch, (h.id for h in turns))

    def turn_scope(row):
        if (getattr(row, "source_type", None) == "learning_turn" and getattr(row, "user_id", None)
                and getattr(row, "actor", None) in ("user", "assistant") and isinstance(getattr(row, "metadata", None), dict)):
            return row.user_id, getattr(row, "session_id", None), row.metadata.get("workspace")
        return None

    links = []
    for hit in turns:
        row = rows.get(hit.id)
        if (scope := turn_scope(row)) is None:
            continue
        # A reused turn can have a one-way link. Never infer the direction
        # or the speaker from a different, merely readable conversation.
        key = "reply_cid" if row.actor == "user" else "reply_to_cid"
        cid = row.metadata.get(key)
        if isinstance(cid, str) and cid and cid not in present:
            links.append((cid, hit, row, scope))
    partners = _dialogue_rows(ops, tenant_id, branch, (link[0] for link in links))
    for partner_cid, hit, row, scope in links:
        partner = partners.get(partner_cid)
        if turn_scope(partner) != scope or partner.actor == row.actor:
            continue
        if not _evidence_sources_readable(
            ops, [(hit.id, row, False), (partner_cid, partner, False)],
            tenant_id=tenant_id, branch=branch, filt=filt, policy=policy,
        ):
            continue
        trust_tier = int(getattr(partner, "trust_tier", 0) or 0)
        text = _trim_hit_window(
            Hit(id=partner_cid, kind="evidence", tenant_id=tenant_id, branch=branch,
                text=str(getattr(partner, "content", None) or ""), score=0.0, channel="paired_turn",
                trust_tier=trust_tier),
            query,
            max_tokens=PAIRED_TURN_MAX_TOKENS,
        ).text
        cost = approx_tokens(text)
        if not text or used + cost > budget:
            continue
        used += cost
        hit.metadata = {
            **hit.metadata,
            "paired_turn": {
                "cid": partner_cid,
                "actor": partner.actor,
                "reality_class": partner.metadata.get("reality_class"),
                "trust_tier": trust_tier,
                "text": text,
            },
        }
    return used


def _extract_query_facets(query: str) -> list[set[str]]:
    """Extract distinct non-overlapping noun-phrase facet term sets for conjunction / aggregation queries."""
    if not re.search(r"\b(and|or|both|as well as|between)\b", query, re.I):
        return []

    # 1. Explicit quoted alternatives (e.g. "Which X did I join first, 'A B' or 'C D'?")
    quoted = [
        m.group(1) or m.group(2)
        for m in re.finditer(r"'([^']{2,60})'|\"([^\"]{2,60})\"", query)
    ]
    if len(quoted) >= 2:
        q_facets: list[set[str]] = []
        for q_phrase in quoted:
            q_terms = {
                normalise_query_term(t)
                for t in tokenize(q_phrase)
                if len(t) > 2 and t not in QUERY_SUPPORT_STOPWORDS
            }
            if q_terms and q_terms not in q_facets:
                q_facets.append(q_terms)
        if len(q_facets) >= 2:
            return q_facets

    # In a comparison with named alternatives, the opening question describes
    # their shared predicate. Diversifying on it can promote an unrelated source
    # which mentions the predicate but neither alternative.
    prompt, comma, alternatives = query.partition(",")
    if (
        comma and re.match(r"\s*(?:who|what|which)\b", prompt, re.I)
        and re.search(r"\b(?:first|last|earlier|later|earliest|latest)\b", prompt, re.I)
        and re.search(r"\bor\b", alternatives, re.I)
    ):
        query = alternatives
    cleaned = re.sub(
        r"^(?:(?:what|which)\s+(?:[a-z]+\s+){0,3}?(?:is|are|was|were|did|do|does)\s+(?:i\s+[a-z]+\s+(?:first|last|most\s+recently)[,\s]*|(?:the\s+)?)|(?:tell\s+me\s+about\s+(?:the\s+)?)|(?:how\s+(?:many|much)\s+(?:total\s+)?))",
        "",
        query,
        flags=re.I,
    ).strip()
    cleaned = re.sub(
        r"^(?:(?:average|total|sum|count|median|mean|hobbies|hobby|interests|names|ages|details)\s+(?:age|cost|money|amount|score|time|number|price)?\s*(?:of|for|spent\s+on)?\s*)",
        "",
        cleaned,
        flags=re.I,
    ).strip()

    chunks = re.split(r"\s*(?:,|;|\band\b|\bor\b|\bboth\b|\bas well as\b|\bbetween\b)\s*", cleaned, flags=re.I)
    facets: list[set[str]] = []
    for chunk in chunks:
        terms = {
            normalise_query_term(t)
            for t in tokenize(chunk)
            if len(t) > 2 and t not in QUERY_SUPPORT_STOPWORDS
        }
        # If the chunk has no other substantive terms but refers to user, mark as user_self
        if not terms and re.search(r"\b(me|my|myself|i)\b", chunk, re.I):
            terms.add("user_self")
        if terms and terms not in facets:
            facets.append(terms)

    return facets if len(facets) >= 2 else []


def _norm_stem(w: str) -> str:
    w = w.lower().strip()
    if len(w) >= 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) >= 4 and w.endswith("es"):
        return w[:-2]
    if len(w) >= 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


class _FacetCoverage:
    """Share matches across expansion, diversification and calendar spread for this query only."""

    def __init__(self, facets, *, count_query=""):
        self.stem = lru_cache(maxsize=4096)(lambda t: _norm_stem(normalise_query_term(t)))
        self.count_terms = {self.stem(t) for t in tokenize(count_query)
                            if len(t) > 2 and t not in QUERY_SUPPORT_STOPWORDS} if count_query else set()
        self.counted: set[str] = set()
        self.terms = [None if f == {"user_self"} else {_norm_stem(t) for t in f} for f in facets]
        # The remaining morphology rules change only suffixes.
        initials = {t[:1] for t in self.count_terms.union(*(f for f in self.terms if f))}
        initials.update(word[:1] for word, stem in _CHANGED_INITIALS.items() if stem in initials)
        self.initials = "".join(initials).encode("ascii", "ignore")
        self.matches: dict[str, tuple[set[int], set[int]]] = {}

    def mentions_query(self, text: str) -> bool:
        if text in self.matches:
            return text in self.counted
        return any(self.stem(t) in self.count_terms for t in facet_tokens(text, self.initials))

    def match(self, text: str) -> tuple[set[int], set[int]]:
        if (cached := self.matches.get(text)) is not None:
            return cached
        stems = set(map(self.stem, facet_tokens(text, self.initials)))
        if self.count_terms and not stems.isdisjoint(self.count_terms):
            self.counted.add(text)
        partial, full = set(), set()
        for i, terms in enumerate(self.terms):
            if terms is None:
                if re.search(r"\b(i|my|me|myself)\b", text, re.I):
                    partial.add(i)
                    full.add(i)
            elif not terms.isdisjoint(stems):
                partial.add(i)
                if terms <= stems:
                    full.add(i)
        self.matches[text] = partial, full
        return partial, full

    def diversify(self, hits: list[Hit], k: int) -> list[Hit]:
        if not self.terms or len(hits) < 2 or k <= 0:
            return hits
        pool = hits.copy()
        missing = set(range(len(self.terms)))
        selected = []
        strict = None
        while missing and pool and len(selected) < k:
            for i, hit in enumerate(pool[:40]):
                partial, full = self.match(hit.text)
                if not (covered := partial & missing):
                    continue
                # Only a partial match can be displaced by a complete
                # phrase elsewhere, including beyond this selection window.
                if not covered <= full:
                    if strict is None:
                        strict = set().union(*(self.match(h.text)[1] for h in hits))
                    covered -= strict - full
                    if not covered:
                        continue
                missing -= covered
                break
            else:
                i = 0
            selected.append(pool.pop(i))
        return selected + pool


def _diversify_facets(query: str, hits: list[Hit], k: int) -> list[Hit]:
    return _FacetCoverage(_extract_query_facets(query)).diversify(hits, k)


def _spread_sessions(hits: list[Hit], coverage: _FacetCoverage | None, k: int):
    """Pin the leading match for each facet (otherwise the best pair), then alternate dates."""
    count = max(k, 8)
    report = {"applied": True}
    if coverage:
        # First matching facet wins. The last bucket holds unmatched candidates.
        groups = [[] for _ in coverage.terms]
        groups.append([])
        for h in hits:
            groups[min(coverage.match(h.text)[0], default=-1)].append(h)
        pinned = [group.pop(0) for group in groups[:-1] if group]
        count = max(2, math.ceil(count / len(coverage.terms)))
        report["per_facet"] = True
    else:
        pinned, groups = hits[:2], [hits[2:]]
    seen = {hit_identity(h) for h in pinned}
    tails = (spread_temporal_buckets([h for h in group if hit_identity(h) not in seen], count,
                                     min_score_ratio=0.55) for group in groups if group)
    spread = interleave_hits(tails, len(hits))
    report["spread_count"] = len(spread)
    seen.update(map(hit_identity, spread))
    return pinned + spread + [h for h in hits if hit_identity(h) not in seen], report


def _source_time(hit: Hit) -> datetime | None:
    metadata = hit.metadata
    return (optional_dt(metadata.get("mentioned_at")) or optional_dt(metadata.get("_candidate_created_at"))
            or optional_dt(metadata.get("created_at")))


def _resolve_candidate_times(
    ops: RetrievalPipelineOps,
    hits: Sequence[Hit],
    tenant_id: str,
    branch: str,
) -> dict[str, datetime]:
    """Reuse ``mentioned_at`` / ``_candidate_created_at`` / ``created_at`` before querying SQLite.

    A backfilled source is dated by when it was said (``mentioned_at``), not when it was imported.
    """
    times: dict[str, datetime] = {}
    missing_ev: list[str] = []
    missing_prov: dict[str, list[str]] = {}
    for hit in hits:
        dt = _source_time(hit)
        if dt is None and hit.kind == "working":
            wm = hit.metadata.get("working_memory")
            if isinstance(wm, Mapping):
                dt = optional_dt(wm.get("created_at"))
        if dt is not None:
            times[hit.id] = dt
        elif hit.kind == "evidence":
            missing_ev.append(hit.id)
        else:
            cids = [str(cid) for cid in hit.provenance if cid]
            if cids:
                missing_prov[hit.id] = cids
    wanted = list(dict.fromkeys(missing_ev + [cid for cids in missing_prov.values() for cid in cids]))
    if wanted:
        lookup_many = getattr(ops, "evidence_created_at_many", None)
        if callable(lookup_many):
            try:
                fetched = lookup_many(tenant_id, wanted, branch) or {}
            except Exception:
                fetched = {}
            fetched_utc = {
                str(cid): dt
                for cid, val in fetched.items()
                if (dt := optional_dt(val)) is not None
            }
            for cid in missing_ev:
                if cid in fetched_utc:
                    times[cid] = fetched_utc[cid]
            for hit_id, cids in missing_prov.items():
                for cid in cids:
                    if cid in fetched_utc:
                        times[hit_id] = fetched_utc[cid]
                        break
    return times


def _hit_temporal_anchor_dates(hit: Hit) -> list[date]:
    anchors = normalize_temporal_anchors(hit.metadata.get("temporal_anchors"))
    out: list[date] = []
    for iso in anchors:
        try:
            out.append(date.fromisoformat(iso))
        except ValueError:
            continue
    return out


def _hit_typed_interval_overlapping(
    hit: Hit, w_start: datetime, w_end: datetime, tz: tzinfo, *, use_local_tz: bool
) -> tuple[datetime, datetime] | None:
    """First write-time period ("last month") overlapping the window, as local-day bounds.

    A period coarser than the window does not place the hit in it: "last month" says
    nothing about "on September 1". The hour of slack absorbs a DST change.
    """
    for item in normalize_temporal_intervals(hit.metadata.get("temporal_intervals")):
        try:
            start = _anchor_date_utc_interval(date.fromisoformat(item["start"]), tz, use_local_tz=use_local_tz)[0]
            end = _anchor_date_utc_interval(date.fromisoformat(item["end"]), tz, use_local_tz=use_local_tz)[1]
        except (OverflowError, ValueError):
            continue  # "this year" written in 9999 ends at date.max: one row must not fail the query
        if start < w_end and end > w_start and end - start <= w_end - w_start + timedelta(hours=1):
            return start, end
    return None


def _anchor_date_utc_interval(
    anchor_date: date, window_tz: tzinfo | None, *, use_local_tz: bool = False
) -> tuple[datetime, datetime]:
    next_day = anchor_date + timedelta(days=1)
    if use_local_tz:
        day_start = datetime(anchor_date.year, anchor_date.month, anchor_date.day, 0, 0).astimezone()
        day_end = datetime(next_day.year, next_day.month, next_day.day, 0, 0).astimezone()
    else:
        tz = window_tz or timezone.utc
        day_start = datetime(anchor_date.year, anchor_date.month, anchor_date.day, 0, 0, tzinfo=tz)
        day_end = datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=tz)
    return day_start.astimezone(timezone.utc), day_end.astimezone(timezone.utc)


def _hit_window_bounds(
    hit: Hit,
    window: TimeWindow,
    times: Mapping[str, datetime],
    *,
    bare_happen: bool,
) -> tuple[datetime, datetime] | None:
    if window.axis != "source":
        interval = _event_time_interval(hit)
        if interval is None:
            anchor_dates = _hit_temporal_anchor_dates(hit)
            w_start = window.start.astimezone(timezone.utc)
            w_end = window.end.astimezone(timezone.utc)
            tz = window.start.tzinfo or timezone.utc
            use_local_tz = (
                type(tz) is timezone
                and (
                    tz is not timezone.utc
                    or window.start.utcoffset() != window.end.utcoffset()
                )
            )
            if anchor_dates:
                first_interval: tuple[datetime, datetime] | None = None
                for d in anchor_dates:
                    cand = _anchor_date_utc_interval(d, tz, use_local_tz=use_local_tz)
                    if first_interval is None:
                        first_interval = cand
                    if cand[0] < w_end and cand[1] > w_start:
                        interval = cand
                        break
                if interval is None:
                    interval = _hit_typed_interval_overlapping(hit, w_start, w_end, tz, use_local_tz=use_local_tz)
                if interval is None:
                    # A date in one turn does not date an entire conversation.
                    # Keep the recorded time available for topical recall when
                    # none of the turn-level anchors intersects the window.
                    recorded = times.get(hit.id)
                    multiple_speakers = (
                        hit.kind == "evidence" and not bare_happen and recorded is not None
                        and re.search(r"^user:\s", hit.text, re.I | re.M)
                        and re.search(r"^assistant:\s", hit.text, re.I | re.M)
                    )
                    interval = (recorded, recorded) if multiple_speakers else first_interval
            else:
                interval = _hit_typed_interval_overlapping(hit, w_start, w_end, tz, use_local_tz=use_local_tz)
        if interval is None:
            source_created = times.get(hit.id) if not bare_happen else None
            if source_created is not None:
                interval = (source_created, source_created)
            else:
                return None
        moment, until = interval
    else:
        moment = times.get(hit.id)
        if moment is None:
            return None
        until = moment
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc), until.astimezone(timezone.utc)


def _recorded_secondary_bounds(
    hit: Hit, window: TimeWindow, times: Mapping[str, datetime], start: datetime, end: datetime, bare_happen: bool,
) -> tuple[datetime, datetime] | None:
    """A record naming another date ("booked flights for March 3") still reports an act done when recorded."""
    recorded = times.get(hit.id)
    anchors = _hit_temporal_anchor_dates(hit)
    if (
        window.axis == "source" or bare_happen or hit.kind != "evidence" or recorded is None
        or _event_time_interval(hit) is not None or not anchors
    ):
        return None
    recorded = (recorded if recorded.tzinfo else recorded.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    # A record that names its own day ("renewed on 2026-09-30") is dated by that anchor in the asked zone.
    if any(abs((anchor - recorded.date()).days) <= 1 for anchor in anchors):
        return None
    return (recorded, recorded) if start <= recorded < end else None


def _filter_aux_hits_for_window(
    ops: RetrievalPipelineOps,
    hits: Sequence[Hit],
    window: TimeWindow,
    *,
    tenant_id: str,
    branch: str,
    bare_happen: bool,
    allow_fallback: bool,
) -> list[Hit]:
    """Scope auxiliary TEMPR channel hits to ``window`` and stamp ``temporal_match``."""
    if not hits:
        return []
    start, end = window.start.astimezone(timezone.utc), window.end.astimezone(timezone.utc)
    times = _resolve_candidate_times(ops, hits, tenant_id, branch)
    scoped: list[Hit] = []
    for hit in hits:
        bounds = _hit_window_bounds(hit, window, times, bare_happen=bare_happen)
        if bounds is None:
            if not allow_fallback or bare_happen:
                continue
            proximity = 0.5
            scoped.append(
                replace(
                    hit,
                    metadata={
                        **hit.metadata,
                        "temporal_fallback": True,
                        "temporal_proximity": proximity,
                        "temporal_match": {
                            "axis": window.axis,
                            "start": start.isoformat(),
                            "end": end.isoformat(),
                        },
                    },
                )
            )
            continue
        moment, until = bounds
        matches = start <= moment < end if moment == until else moment < end and until > start
        recorded_bounds = None if matches else _recorded_secondary_bounds(hit, window, times, start, end, bare_happen)
        if recorded_bounds is not None:
            (moment, until), matches = recorded_bounds, True
        if matches:
            meta: dict[str, Any] = {
                **hit.metadata,
                "temporal_match": {
                    "axis": window.axis,
                    "start": moment.isoformat(),
                    "end": until.isoformat(),
                    **({"basis": "recorded"} if recorded_bounds is not None else {}),
                },
            }
            if allow_fallback:
                meta["temporal_fallback"] = False
                meta["temporal_proximity"] = 1.0
            scoped.append(replace(hit, metadata=meta))
        elif allow_fallback:
            dist_sec = (start - moment).total_seconds() if moment < start else max(0.0, (moment - end).total_seconds())
            proximity = 1.0 / (1.0 + dist_sec / (7.0 * 86400.0))
            scoped.append(
                replace(
                    hit,
                    metadata={
                        **hit.metadata,
                        "temporal_fallback": True,
                        "temporal_proximity": proximity,
                        "temporal_match": {
                            "axis": window.axis,
                            "start": moment.isoformat(),
                            "end": until.isoformat(),
                        },
                    },
                )
            )
    return scoped


_DATED_SETTING = re.compile(
    r"(?:as of|effective(?: from)?|since) (\d{4}-\d\d-\d\d)[,:]?\s+(?:the )?"
    r"([\w '/-]{1,100}?)\s+(?:(?:is|was|has been) )?(?:set|changed|updated|switched) to [^.!?;\n]+[.]?",
    re.IGNORECASE,
)
_POLICY_REQUIREMENT = r"(?:the )?([\w '/-]{1,100}?)\s+(?:now )?requires?\s+[^.!?;\n]+?"
_EFFECTIVE_POLICY = re.compile(
    r"(?:(?:new|updated|revised|current) )?policy (?:effective(?: from)?|as of|starting) "
    r"(\d{4}-\d\d-\d\d)[,:]?\s+" + _POLICY_REQUIREMENT + r"[.]?", re.I,
)
_EARLIER_POLICY = re.compile(
    r"(?:previous|earlier|old|former) policy:\s+" + _POLICY_REQUIREMENT
    + r"\s+\((?:noted|dated|effective) (\d{4}-\d\d-\d\d)\)[.]?", re.I,
)


def _dated_setting(
    ops: RetrievalPipelineOps, owner: str, query: str, hits: Sequence[Hit], instant: datetime,
) -> tuple[list[Hit], list[Hit]]:
    """Resolve explicit effective dates in one owner's readable settings, independent of import order."""
    question = " " + " ".join(tokenize(query)) + " "
    versions: dict[date, Hit] = {}
    historical = set()
    subject = None
    for hit in hits:
        if (hit.kind != "evidence" or hit.metadata.get("actor") != "user"
                or hit.metadata.get("superseded_by") or hit.metadata.get("contested")):
            continue
        text = hit.text.strip()
        earlier = False
        if match := _DATED_SETTING.fullmatch(text):
            stamp, label = match.groups()
        elif " policy " in question and (match := _EFFECTIVE_POLICY.fullmatch(text)):
            stamp, label = match.groups()
        elif " policy " in question and (match := _EARLIER_POLICY.fullmatch(text)):
            label, stamp = match.groups()
            earlier = True
        else:
            continue
        if not earlier and hit.trust_tier > 1:
            continue
        topic = " ".join(tokenize(label))
        key = ("setting" if match.re is _DATED_SETTING else "policy", topic)
        if not topic or f" {topic} " not in question:
            continue
        try:
            day = date.fromisoformat(stamp)
        except ValueError:
            continue
        # A public note from someone else is readable, but cannot revise this owner's setting.
        row = ops.get_evidence(hit.tenant_id, hit.id, hit.branch)
        if row is None or row.user_id != owner or row.retired_at is not None:
            continue
        if (subject is not None and subject != key) or day in versions:
            return [], []  # Multiple subjects or a same-day conflict need the normal grounding checks.
        subject = key
        versions[day] = hit
        if earlier:
            historical.add(day)
    # An archived note can corroborate an older version. It cannot establish a
    # current rule, fill a missing effective date or override a trusted update.
    active = max((day for day in versions if day <= instant.date() and day not in historical), default=None)
    if active is None or any(day >= active for day in historical):
        return [], []
    if any(v.trust_tier < versions[active].trust_tier for v in versions.values()):
        return [], []
    holding, siblings = [], []
    end = None
    for day in sorted(versions, reverse=True):
        hit = versions[day]
        start = datetime.combine(day, datetime.min.time(), tzinfo=instant.tzinfo).isoformat()
        stamped = replace(hit, metadata={
            **hit.metadata, "temporal_fallback": day != active,
            "temporal_match": {"axis": "state", "basis": "effective", "start": start, "end": end},
        })
        (holding if day == active else siblings).append(stamped)
        end = start
    return holding, siblings


def _readable_history(ops, rows, filt):
    """A readable source alone does not authorize its inferred dates or corrections."""
    if not rows:
        return []
    tenant, branch = filt["tenant_id"], filt["branch"]
    scope = dict(tenant_id=tenant, branch=branch, filt=filt, policy=ops.policy)
    allowed = [
        row for row in rows
        if page_visible_to(row.user_id, filt.get("user_id"))
        and classify_scoped_evidence(row, **scope, allow_redacted=False)[0]
    ]
    page = _citation_page(ops, tenant, branch, (row.source_evidence_cids for row in allowed))
    return [row for row in allowed if projection_sources_readable(page, row.source_evidence_cids, **scope)]


def _state_in_force_hits(
    ops: RetrievalPipelineOps,
    window: TimeWindow,
    ranked: list[Hit],
    filt: dict[str, Any],
    k: int,
) -> tuple[list[Hit], list[Hit]]:
    """Top topical memories whose stated fact held during ``window`` by assertion validity,
    and the same-fact statements that held at another time (returned after, never dropped).

    Only non-additive predicates qualify: a state ("I live in Boston") persists, an event
    ("I adopted a cat") does not.
    """
    lookup = getattr(ops, "assertions_citing", None)
    if lookup is None or not ranked:
        return [], []
    # Even a one-result request must compare the current value with earlier versions.
    top = ranked[:max(k, ops.policy.rerank_width)]
    top_ids = {hit.id for hit in top if hit.kind == "evidence"}
    if not top_ids:
        return [], []
    start, end = window.start.astimezone(timezone.utc), window.end.astimezone(timezone.utc)
    in_force: dict[str, Any] = {}
    other: dict[str, Any] = {}
    rows = lookup(filt["tenant_id"], sorted(top_ids), filt["branch"])
    for item in _readable_history(ops, rows, filt):
        if assertion_is_additive(item.predicate, item.subject, getattr(item, "calibration", None)):
            continue
        valid_from, valid_to = optional_dt(item.valid_from), optional_dt(item.valid_to)
        if valid_from is None:
            continue
        holds = valid_from < end and (valid_to is None or valid_to > start)
        for cid in item.source_evidence_cids:
            if holds and cid in top_ids:
                in_force.setdefault(cid, item)
            elif not holds:
                other.setdefault(cid, item)
    if not in_force:
        return [], []

    def key(item):
        return item.user_id, str(item.subject).casefold(), str(item.predicate).casefold()

    # A present value may support its past counterpart, never a different fact.
    floors = dict.fromkeys(map(key, in_force.values()), 0.0)

    def stamp(hit: Hit, item: Any, fallback: bool, score: float) -> Hit:
        valid_to = optional_dt(item.valid_to)
        return replace(hit, score=score, metadata={
            **hit.metadata,
            "temporal_fallback": fallback,
            "temporal_match": {
                "axis": "state",
                "start": optional_dt(item.valid_from).isoformat(),
                "end": valid_to.isoformat() if valid_to is not None else None,
            },
        })

    siblings = []
    for hit in ranked:
        item = other.get(hit.id)
        if item is not None and hit.id not in in_force and (fact := key(item)) in floors:
            score = float(hit.score or 0.0) * 0.65
            floors[fact] = max(floors[fact], score)
            siblings.append(stamp(hit, item, True, score))
    holding = [
        stamp(hit, item, False, max(float(hit.score or 0.0) * 1.35, floors[key(item)]))
        for hit in top if (item := in_force.get(hit.id)) is not None
    ]
    return holding, siblings


_RESUME_INTENT_RE = re.compile(
    r"\b(?:where (?:did|were) we (?:leave|left) off"
    r"|what (?:was i|were we) (?:working on|doing)"
    r"|(?:our|the) (?:last|previous) (?:session|conversation|chat)"
    r"|(?:pick(?: it| things)? up|continue|carry on|resume)(?: from)? where we (?:left off|stopped)"
    r"|last time we (?:talked|spoke|worked))\b",
    re.IGNORECASE,
)
_RESUME_FRAMING_WORDS = frozenset(
    "let lets us so ok okay now again then pick up continue carry on resume task work working worked doing "
    "stopped leave left off last previous session conversation chat time before talked spoke".split()
)


def _resume_framing_only(text: str) -> bool:
    words = [re.split("['’]", w)[0] for w in re.findall(r"[a-z'’]+", text.lower())]
    return not any(w and w not in _FUNCTION_WORDS and w not in _RESUME_FRAMING_WORDS for w in words)


def _last_session_window(
    ops: RetrievalPipelineOps, query: str, effective_filter: dict[str, Any], *, tenant_id: str, branch: str,
) -> TimeWindow | None:
    """'Where did we leave off?': the span of the newest session the caller may read.

    Only for topic-free resume questions; candidates carry the caller's authorization,
    workspace and erasure scoping because they are the time-window route's own.
    """
    if not _resume_framing_only(query):
        return None
    include_operational = bool(effective_filter.get("include_operational"))
    candidates = ops.passage_candidates(
        effective_filter if include_operational else {**effective_filter, "_exclude_operational_evidence": True})
    if not include_operational:
        candidates = _relevant_memory_hits(candidates, False)
    times = _resolve_candidate_times(ops, candidates, tenant_id, branch)
    timed = sorted(((times[hit.id], hit.id) for hit in candidates if hit.kind == "evidence" and hit.id in times),
                   reverse=True)
    current = _working_session_id(effective_filter)
    group: list[datetime] = []
    group_session, only_prompt = None, True
    for moment, cid in timed:
        if len(group) >= 200:  # the newest turns answer it; a long session must not cost a read per turn
            break
        source = ops.get_evidence(tenant_id, cid, branch=branch)
        session = getattr(source, "session_id", None)
        # shortcut: turns without a session id are grouped by a fixed 2h gap; make it policy if hosts need it.
        if group and (session != group_session or session is None and group[-1] - moment > timedelta(hours=2)):
            # After compaction the caller's own session is the answer; with only this prompt it is not.
            if not (group_session is not None and group_session == current and only_prompt):
                break
            group, only_prompt = [], True
        if not group:
            group_session = session
        group.append(moment)
        only_prompt = only_prompt and getattr(source, "content", "").strip() == query.strip()
    if not group or (group_session is not None and group_session == current and only_prompt):
        return None
    return TimeWindow(start=group[-1], end=group[0] + timedelta(microseconds=1), label="last session", rest="")


def _bare_happen(question: str) -> bool:
    return bool(re.search(r"\bhappen(?:ed|s)?\b", question, re.I)) and not re.search(
        r"\bhappen(?:ed|s)?\s+(?:to|with)\b", question, re.I
    )


def _time_window_route(
    ops: RetrievalPipelineOps,
    window: TimeWindow,
    effective_filter: dict[str, Any],
    *,
    tenant_id: str,
    branch: str,
    passage_graph: Any,
    k: int = 5,
) -> tuple[list[Hit], dict[str, Any]]:
    """Authorized passages matching the requested source/event interval and remaining topic.

    Speech questions use ledger timestamps. Event questions require known occurrence
    intervals; missing/invalid dates stay unknown. Nonzero intervals are half-open,
    while a start without an end (or an equal end) is a point event.
    """
    from mnemosyne.passages import rank_passages

    include_operational = bool(effective_filter.get("include_operational"))
    candidate_filter = (
        effective_filter
        if include_operational
        else {**effective_filter, "_exclude_operational_evidence": True}
    )
    candidates = ops.passage_candidates(candidate_filter)
    if not include_operational:
        candidates = _relevant_memory_hits(candidates, False)
    question = window.rest or "what happened"
    date_only = not query_support(window_support_query(window), [])["query_terms"]
    speaker = _asked_speaker(question)
    explain: dict[str, Any] = {
        "label": window.label, "start": window.start.isoformat(), "end": window.end.isoformat(),
        "axis": window.axis, "date_only": date_only,
    }
    times = _resolve_candidate_times(ops, candidates, tenant_id, branch)
    start, end = window.start.astimezone(timezone.utc), window.end.astimezone(timezone.utc)
    unknown = 0
    bare_happen = _bare_happen(question)

    # Prefilter hard-window candidates BEFORE building/scoring BM25 so dated queries
    # only score the full corpus if soft temporal fallback is genuinely needed.
    in_window_candidates: list[Hit] = []
    in_window_bounds: dict[str, tuple[datetime, datetime]] = {}
    recorded_only: set[str] = set()
    for hit in candidates:
        bounds = _hit_window_bounds(hit, window, times, bare_happen=bare_happen)
        if bounds is None:
            if window.axis != "source":
                unknown += 1
            continue
        moment, until = bounds
        matches = start <= moment < end if moment == until else moment < end and until > start
        if matches:
            in_window_candidates.append(hit)
            in_window_bounds[hit.id] = (moment, until)
        elif (recorded_bounds := _recorded_secondary_bounds(hit, window, times, start, end, bare_happen)):
            in_window_candidates.append(hit)
            in_window_bounds[hit.id] = recorded_bounds
            recorded_only.add(hit.id)

    def _rank_subset(subset: list[Hit]) -> list[Hit]:
        if not subset:
            return []
        ranked_sub: list[Hit] | None = None
        if passage_graph is not None:
            try:
                ranked_sub, _graph_explain = passage_graph.rank(
                    question, subset, ops.adapters.embedding, len(subset)
                )
            except (ValueError, OSError) as exc:
                explain["fallback"] = f"bm25 ({type(exc).__name__})"
        if ranked_sub is None:
            ranked_sub = rank_passages(ops, question, subset, len(subset))
        seen_sub = {h.id for h in ranked_sub}
        rest = sorted((h for h in subset if h.id not in seen_sub), key=visible_tie_break)
        return [*ranked_sub, *rest]

    ranked_inside_hits = in_window_candidates if date_only else _rank_subset(in_window_candidates)
    inside: list[tuple[datetime, Hit]] = []
    for hit in ranked_inside_hits:
        moment, until = in_window_bounds[hit.id]
        hit = replace(hit, metadata={**hit.metadata, "temporal_match": {
            "axis": window.axis, "start": moment.isoformat(), "end": until.isoformat(),
            **({"basis": "recorded"} if hit.id in recorded_only else {}),
        }})
        if date_only and (speaker is None or hit.metadata.get("actor") == speaker):
            # A known authorized time match is the retrieval signal for a date-only
            # question. Topic questions still need their own lexical/semantic support.
            hit = replace(hit, score=1.0, channel=hit.channel + "+time-window")
        inside.append((moment, hit))
    if date_only:
        # A memory's own event date outranks a record that only happened to be written in the span.
        inside.sort(key=lambda item: (item[1].id in recorded_only, item[0], visible_tie_break(item[1])))

    earliest = re.search(r"\b(first|earliest)\b", question)
    if earliest or re.search(r"\b(last|latest|most recent|recently)\b", question):
        if date_only:
            inside.sort(key=lambda item: item[0], reverse=not earliest)
        else:
            inside.sort(key=lambda item: item[1].score, reverse=True)
            inside[:5] = sorted(inside[:5], key=lambda item: item[0], reverse=not earliest)
        explain["order"] = "earliest_first" if earliest else "latest_first"
    allow_soft_fallback = (window.axis != "source") or (effective_filter.get("query_mode") == "passages")
    # "since three days ago" is an open range, not a point to rank by proximity.
    is_relative_ago = "ago" in window.label.lower() and window.label.split(" ", 1)[0] not in {
        "since", "ever", "starting", "after", "before", "until", "till", "prior", "up",
    }
    # An unrelated passage made in the span must not hide a memory whose subject carries the date.
    answered = query_support(
        window_support_query(window), [hit for _m, hit in inside[:k]]
    )["score"] >= QUERY_SUPPORT_THRESHOLD
    ranked_all: list[Hit] | None = None
    state_siblings: list[Hit] = []
    if (
        window.axis != "source" and not date_only and not bare_happen and not is_relative_ago
        and (window.axis == "state" or not answered)
    ):
        # A state asserted before the span and still valid during it answers the span;
        # "as of <date>" asks for exactly that state, ahead of anything else said that day.
        ranked_all = _rank_subset(candidates)
        holding, state_siblings = _state_in_force_hits(ops, window, ranked_all, effective_filter, k)
        if not holding and window.axis == "state" and effective_filter.get("user_id"):
            holding, state_siblings = _dated_setting(
                ops, effective_filter["user_id"], question, ranked_all, window.start,
            )
        # A same-fact statement from another time ("I live in Boston") shows the question asks
        # about this fact even when the value in force is worded apart ("I moved to Seattle").
        if holding and query_support(
            window_support_query(window), [*holding, *state_siblings]
        )["score"] >= QUERY_SUPPORT_THRESHOLD:
            # Import time can put stale or future versions inside the requested day.
            state_ids = {hit.id for hit in (*holding, *state_siblings)}
            inside = [
                *((optional_dt(hit.metadata["temporal_match"]["start"]), hit) for hit in holding),
                *((m, hit) for m, hit in inside if hit.id not in state_ids),
            ]
            answered = True
            explain["state_in_force"] = len(holding)
            if window.axis == "state":
                # "As of <date>" asks for the value in force then: keep it first after fusion.
                explain["order"] = "state_in_force"
        else:
            state_siblings = []
    if not date_only and not bare_happen and (is_relative_ago or not answered):
        # Soft Temporal Fallback / Relative-Ago Proximity Ranking: when 0 hits match the hard window,
        # or when a conversational "X days/weeks ago" query includes a topic, score all non-operational
        # candidates by lexical/semantic relevance weighted by temporal proximity (giving exact-window
        # matches a 1.35x multiplier while retaining strong topical matches from adjacent days).
        if not inside or not is_relative_ago:
            explain["fallback"] = "soft_temporal_proximity"
            # Beyond the old empty-span fallback, a hit from another day must name the span to count.
            if not is_relative_ago and (inside or not allow_soft_fallback):
                explain["span_unanswered"] = True
        else:
            explain["relative_backfill"] = True
        ranked = ranked_all if ranked_all is not None else _rank_subset(candidates)
        inside_ids = {hit.id for _m, hit in inside}
        hits: list[Hit] = []
        for hit in ranked:
            if window.axis != "source":
                bounds = _hit_window_bounds(hit, window, times, bare_happen=bare_happen)
                cand_time = bounds[0] if bounds is not None else None
            else:
                cand_time = times.get(hit.id)
            if cand_time is None and (window.axis == "source" or not bare_happen):
                cand_time = _source_time(hit)
            if cand_time is not None:
                if cand_time.tzinfo is None:
                    cand_time = cand_time.replace(tzinfo=timezone.utc)
                cand_time = cand_time.astimezone(timezone.utc)
                if cand_time < start:
                    dist_sec = (start - cand_time).total_seconds()
                elif cand_time > end:
                    dist_sec = (cand_time - end).total_seconds()
                else:
                    dist_sec = 0.0
                proximity = 1.0 / (1.0 + dist_sec / (7.0 * 86400.0))
            else:
                proximity = 0.5

            base_score = float(hit.score or 0.0)
            if hit.id in inside_ids:
                boosted_score = max(base_score * 1.35, 0.01)
            else:
                boosted_score = base_score * (0.65 + 0.35 * proximity)
            fb_hit = replace(hit, score=boosted_score, metadata={
                **hit.metadata,
                "temporal_fallback": hit.id not in inside_ids,
                "temporal_proximity": proximity,
                "temporal_match": {
                    "axis": window.axis,
                    "start": (cand_time or start).isoformat(),
                    "end": (cand_time or end).isoformat(),
                },
            })
            hits.append(fb_hit)
        hits.sort(key=lambda hit: hit.score, reverse=True)
    else:
        hits = [hit for _moment, hit in inside]
        returned_ids = {hit.id for hit in hits}
        hits += [hit for hit in state_siblings if hit.id not in returned_ids]
    if speaker is not None:
        said = [hit for hit in hits if hit.metadata.get("actor") == speaker]
        hits = said + [hit for hit in hits if hit.metadata.get("actor") != speaker]
        explain["speaker"] = speaker
    if window.axis != "source":
        explain["unknown_event_time"] = unknown
    explain["passages"] = len(hits)
    return hits, explain


def _cap_fact_hits(hits: list[Hit], *, slots: int) -> list[Hit]:
    """At most ``slots`` extracted facts (assertions, relations) among the hits, in order:
    the memories they came from carry the answer, and are ranked themselves."""
    kept: list[Hit] = []
    facts = 0
    for hit in hits:
        if hit.kind in {"assertion", "relation"}:
            if facts >= slots:
                continue
            facts += 1
        kept.append(hit)
    return kept


def deduplicate_observation_preferred(
    hits: Sequence[Hit],
    *,
    fact_budget_tokens: int = 2048,
    source_expansion_budget_tokens: int = 1024,
    query: str = "",
) -> tuple[list[Hit], dict[str, Any]]:
    """Observation-preferred deduplication with an independent source expansion token budget.

    When corroborated Observations or KnowledgePages cover a raw source Evidence CID,
    retains the synthesized Observation/KnowledgePage in the primary fact budget and
    allocates redundant raw source chunks to the independent ``source_expansion_budget_tokens``.
    Oversized uncovered evidence hits are trimmed to their highest-scoring query window
    rather than dropped or allowed to exhaust the entire budget on one transcript.
    """
    primary_hits: list[Hit] = []
    covered_source_cids: set[str] = set()
    deferred_sources: list[Hit] = []

    for h in hits:
        is_obs_or_page = (
            h.kind in {"observation", "knowledge_page"}
            or h.metadata.get("memory_type") in {"observation", "knowledge_page"}
            or h.metadata.get("source_type") in {"observation", "knowledge_page"}
        )
        if is_obs_or_page:
            for cid in h.provenance:
                covered_source_cids.add(str(cid))
            for cid in h.metadata.get("source_evidence_cids", ()):
                covered_source_cids.add(str(cid))

    effective_fact_budget = max(1, fact_budget_tokens)
    fact_tokens_used = 0
    for h in hits:
        if h.kind == "evidence" and h.id in covered_source_cids:
            deferred_sources.append(h)
            continue
        candidate = h
        t_cost = approx_tokens(candidate.text)
        remaining = effective_fact_budget - fact_tokens_used
        if t_cost > remaining and candidate.kind == "evidence":
            trim_limit = remaining if primary_hits else effective_fact_budget
            if trim_limit >= 120:
                candidate = _trim_hit_window(candidate, query=query, max_tokens=trim_limit)
                t_cost = approx_tokens(candidate.text)
        if fact_tokens_used + t_cost <= effective_fact_budget or not primary_hits:
            primary_hits.append(candidate)
            fact_tokens_used += t_cost

    expanded_sources: list[Hit] = []
    expansion_tokens_used = 0
    if source_expansion_budget_tokens > 0:
        for src_hit in deferred_sources:
            candidate = src_hit
            t_cost = approx_tokens(candidate.text)
            remaining_exp = source_expansion_budget_tokens - expansion_tokens_used
            if t_cost > remaining_exp and remaining_exp >= 120 and candidate.kind == "evidence":
                candidate = _trim_hit_window(candidate, query=query, max_tokens=remaining_exp)
                t_cost = approx_tokens(candidate.text)
            if expansion_tokens_used + t_cost <= source_expansion_budget_tokens:
                expanded_sources.append(candidate)
                expansion_tokens_used += t_cost

    combined = primary_hits + expanded_sources
    # Superseded values stay available ("what did I use before") but never lead.
    combined = ([h for h in combined if not h.metadata.get("superseded_by")]
                + [h for h in combined if h.metadata.get("superseded_by")])
    report = {
        "applied": True,
        "primary_count": len(primary_hits),
        "covered_source_count": len(deferred_sources),
        "expanded_source_count": len(expanded_sources),
        "fact_tokens_used": fact_tokens_used,
        "fact_budget_tokens": fact_budget_tokens,
        "expansion_tokens_used": expansion_tokens_used,
        "source_expansion_budget_tokens": source_expansion_budget_tokens,
    }
    return combined, report


def drop_session_digests_with_sources(hits: Sequence[Hit]) -> list[Hit]:
    """Prefer a session's own turns over its digest: drop a digest when a turn it cites is a hit.

    The digest only repeats those words and is gist-tier, so beside its source it adds nothing.
    It stays when none of its turns was retrieved; global_sensemaking serves it unfiltered.
    """
    hit_ids = {hit.id for hit in hits}
    kept: list[Hit] = []
    for hit in hits:
        summary = hit.metadata.get("summary")
        if (
            isinstance(summary, dict)
            and summary.get("kind") == "session_digest"
            and hit_ids.intersection(str(cid) for cid in summary.get("source_evidence_cids") or ())
        ):
            continue
        kept.append(hit)
    return kept


def _distinct_learning_turns(
    hits: list[Hit], source_scope: Callable[[list[Hit]], list[tuple[Any, ...]]],
) -> list[Hit]:
    """Keep one readable representative of identical captured conversation text.

    Capturing the same request in different chats creates distinct source CIDs.
    Those records retain their custody and history, but repeating their text in
    a relevance result adds no information. Never merge scores or provenance:
    repetition is not corroboration. Other evidence and temporal routes retain
    their individual occurrences.
    """
    groups = {}
    for i, hit in enumerate(hits):
        meta = hit.metadata
        if hit.kind == "evidence" and meta.get("source_type") == "learning_turn":
            key = (
                hit.tenant_id, hit.branch, meta.get("actor"), hit.text, hit.trust_tier,
                hit.sensitivity, meta.get("reality_class"), json.dumps(meta.get("privacy"), sort_keys=True),
            )
            groups.setdefault(key, []).append(i)
    collisions = {}
    for key, indices in groups.items():
        if len(indices) > 1:
            collisions.setdefault(key[:2], []).extend((key, i) for i in indices)
    dropped = set()
    for page in collisions.values():
        scopes = source_scope([hits[i] for _, i in page])
        seen = set()
        for (key, i), scope in zip(page, scopes, strict=True):
            if (key, scope) in seen:
                dropped.add(i)
            seen.add((key, scope))
    return [hit for i, hit in enumerate(hits) if i not in dropped] if dropped else hits


def _diverse_learning_search(
    search: Callable[[str, int, dict[str, Any]], list[Hit]],
    query: str,
    k: int,
    filt: dict[str, Any],
    source_scope: Callable[[list[Hit]], list[tuple[Any, ...]]],
    include_operational: bool = False,
    request_cache=None,
    attributed=None,
) -> list[Hit]:
    """Refill slots consumed by other speakers or repeated turns, with bounded backend work.

    Ordinary searches still perform exactly one backend call. Widen only when
    repeated or misattributed turns have crowded a full candidate page. All reads use
    the same authorization filter; no raw corpus or private text is consulted.
    """
    if not include_operational:
        # Push the same relevance exclusion below ranking where supported.
        # Tool transcripts remain available for source custody and explicit
        # history; ordinary recall must not tokenize them only to discard them.
        filt = {**filt, "_exclude_operational_evidence": True}
    if request_cache is None and filt.get("_exclude_request_echoes"):
        request_cache = {}
    width = k
    while True:
        hits = search(query, width, filt)
        distinct = _distinct_learning_turns(
            _relevant_memory_hits(attributed(hits) if attributed else hits, include_operational, request_cache),
            source_scope)
        if len(distinct) >= k or len(hits) < width or width >= 4096:
            return distinct[:k]
        if len(distinct) == len(hits):
            return distinct[:k]
        width = min(4096, width * 2)


def _request_echo(hit, cache):
    # A refill or another channel can return the same text. Reuse only this
    # retrieval's classification, including the role bit for pre-tagged rows.
    key = hit.text, hit.metadata.get("memory_role") == "conversational_request"
    if key not in cache:
        cache[key] = is_conversational_request(hit.text, hit.metadata)
    return cache[key]


def _relevant_memory_hits(hits: list[Hit], include_operational: bool, request_cache=None) -> list[Hit]:
    """Keep audit traces in the ledger and explicit history, outside ordinary recall.

    This is relevance selection, not source authorization: learned artifacts can
    still prove their provenance against the retained original tool output.
    """
    if request_cache is not None:
        # Context composition discards past request echoes after top-k; dropping
        # them here lets the refill loop give their slots to answering memory.
        hits = [hit for hit in hits if not (
            hit.kind == "evidence" and not hit.metadata.get("required")
            and _request_echo(hit, request_cache)
        )]
    if include_operational:
        return hits
    return [hit for hit in hits if not (
        hit.kind == "evidence" and hit.metadata.get("source_type") in OPERATIONAL_SOURCE_TYPES
    ) and not (
        # Text-based so untagged legacy rows are covered; the row stays in the ledger.
        hit.kind == "evidence" and hit.metadata.get("source_type") == "learning_turn"
        and is_low_information_turn(hit.text)
    )]


_PERSONAL_VOICE = re.compile(r"\b(?:I|me|mine|my|myself|our|ours|we|us|your|you|yours)\b", re.I)


# Function words only: content words (drink, travel, use...) must stay in the channel query.
_FUNCTION_WORDS = frozenset(
    "a am an and are as at be been being by did do does for from had has have how i in into is it its me my of on or our "
    "that the these this those to was we were what when where which who whom whose why with you your".split()
)
# Interjections and acknowledgements only; never a noun or adjective that can be a one-word answer.
_PHATIC_WORDS = frozenset(
    "hi hello hey yo thanks thank thx ty ok okay k yes yeah yep yup no nope nah sure cool great nice perfect "
    "awesome lol haha hmm alright bye goodbye welcome please got noted".split()
)


def is_low_information_turn(text: str) -> bool:
    """A short turn with no token beyond function words and phatic interjections."""
    return len(text) <= 80 and not set(tokenize(text)) - _FUNCTION_WORDS - _PHATIC_WORDS


def _content_words(query: str) -> str:
    # The local channels score term overlap without IDF: function words would outvote the one
    # rare word. A real embedding model or cross-encoder still gets the full question.
    # "What's" / "Where's" count as their function word.
    return " ".join(
        w for w in query.split()
        if w.strip("?!.,;:\"'()").lower().replace("’", "'").partition("'")[0] not in _FUNCTION_WORDS
    ) or query


def _is_default_local_adapters(adapters: RetrievalAdapters) -> bool:
    return (
        type(adapters.embedding) is HashingEmbeddingProvider
        and type(adapters.reranker) is LocalSimilarityReranker
        and type(adapters.reranker.embedding_provider) is HashingEmbeddingProvider
        and adapters.reranker == LocalSimilarityReranker(embedding_provider=adapters.embedding)
        and (adapters.lexical_backend, adapters.graph_backend) in {
            ("local-bm25-lite", "local-ppr"),
            ("sqlite-fts5", "sqlite-cached-ppr"),
            ("postgres-fts", "postgres-recursive-ppr"),
        }
        and adapters.lexical_retriever is None
        and adapters.graph_retriever is None
    )


def _source_only_local_routes(adapters: RetrievalAdapters, routes: list[list[Hit]]) -> bool:
    """Whether ordinary search over the native channels has only raw sources to rank.

    Hash vectors and the local reranker repeat term overlap without corpus IDF.
    They must not erase BM25's rare-term signal in source-only search. Every
    embedder and reranker gets the BM25 passage route; custom retrievers and
    mixed-memory rankings keep their existing path.
    """

    dense, lexical, graph, prospective, working = routes
    hashing = is_hashing_embedding_provider(adapters.embedding)
    return (
        adapters.lexical_retriever is None
        and adapters.graph_retriever is None
        and (adapters.lexical_backend, adapters.graph_backend) in {
            ("local-bm25-lite", "local-ppr"),
            ("sqlite-fts5", "sqlite-cached-ppr"),
            ("postgres-fts", "postgres-recursive-ppr"),
        }
        and not (graph or prospective or working)
        and bool(dense or lexical)
        and all(
            is_passage(hit) and hit.metadata.get("source_type") and hit.id in hit.provenance
            and hit.metadata.get("modality", "text") == "text"
            and not hit.metadata.get("stored_media_embedding")
            # A stored vector is a model's index under a semantic embedder, not a custom ranking.
            and not (hashing and hit.metadata.get("stored_embedding_used"))
            and "confidence" not in hit.metadata
            for route in (dense, lexical) for hit in route
        )
    )


def _collapse_identical_projections(hits: list[Hit]) -> list[Hit]:
    """One sentence projected as both an assertion and a relation is one hit.

    Same words from the same sources keep the highest-ranked copy, which names the
    ids it absorbed. Scores do not add: repetition is not corroboration.
    """
    survivors: list[Hit] = []
    first: dict[tuple[str, frozenset[str]], int] = {}
    cloned: set[int] = set()
    for hit in hits:
        if hit.kind in {"assertion", "relation"}:
            key = (" ".join(hit.text.split()).casefold(), frozenset(hit.provenance))
            index = first.get(key)
            if index is not None:
                if index not in cloned:
                    # Never write into a hit another caller may still hold.
                    survivors[index] = _clone_hit(survivors[index])
                    cloned.add(index)
                survivors[index].metadata.setdefault("collapsed_ids", []).append(hit.id)
                continue
            first[key] = len(survivors)
        survivors.append(hit)
    return survivors


def _rerank_seating_bridges(
    reranker: Any,
    query: str,
    fused: list[Hit],
    *,
    k: int,
    bridge_after: dict[tuple[str, str], list[Hit]],
) -> list[Hit]:
    """Rerank, then seat each entity-bridge hit directly after the hit that seeded it.

    A hop-2 memory shares almost no words with the question, so the reranker
    alone would evict it. Everything the reranker's top ``2k`` kept stays;
    scores are the reranker's own descending sequence, by position, so MMR
    and activation keep this order.
    """

    width = max(k * 2, k)
    if not bridge_after:
        return reranker.rerank(query, fused, k=width)
    scored = reranker.rerank(query, fused, k=len(fused))
    by_key = {(hit.kind, hit.id): hit for hit in scored}
    order: list[Hit] = []
    placed: set[tuple[str, str]] = set()

    def seat(hit: Hit, follower: bool) -> None:
        key = (hit.kind, hit.id)
        if key in placed:
            return
        placed.add(key)
        order.append(replace(hit, metadata={**hit.metadata, "rerank_order": "after_bridge_seed"}) if follower else hit)
        for item in bridge_after.get(key, ()):
            if (item.kind, item.id) in by_key:
                seat(by_key[(item.kind, item.id)], True)

    # A bridge hit the reranker already ranks above its seed keeps its place.
    for hit in scored[:width]:
        seat(hit, False)
    return [replace(hit, score=hit_score) for hit, hit_score in zip(order, (item.score for item in scored))]


def _collapse_restated_facts(hits: list[Hit]) -> tuple[list[Hit], int]:
    """One fact, one hit.

    A captured fact is written as an assertion plus relations on the same pair
    ("user has_family X", "user has_sister X"), all citing the same sources.
    Relations on one pair with identical sources, trust and sensitivity fold
    into one hit: into an active assertion that restates one of them and cites
    at least those sources, else into the highest-ranked relation. The
    survivor keeps its id, score and provenance, names what it absorbed in
    ``restated_relations`` and appends any predicate its text lacks. Redacted
    hits never merge (their placeholders look alike).
    """

    def plain(hit: Hit) -> bool:
        privacy = hit.metadata.get("privacy")
        return not (isinstance(privacy, Mapping) and privacy.get("redacted_record"))

    groups: dict[tuple[Any, ...], list[int]] = {}
    for index, hit in enumerate(hits):
        if hit.kind == "relation" and hit.provenance and plain(hit):
            key = (
                hit.branch, str(hit.metadata.get("source", "")).casefold(),
                str(hit.metadata.get("target", "")).casefold(), frozenset(hit.provenance),
                hit.trust_tier, hit.sensitivity,
            )
            groups.setdefault(key, []).append(index)
    survivors: dict[int, list[int]] = {}
    for (branch, _, _, provenance, trust, sensitivity), members in groups.items():
        texts = {hits[index].text.casefold() for index in members}
        twin = next((
            index for index, hit in enumerate(hits)
            if hit.kind == "assertion" and plain(hit) and hit.metadata.get("status") == "active"
            and hit.text.casefold() in texts and provenance <= set(hit.provenance)
            and (hit.branch, hit.trust_tier, hit.sensitivity) == (branch, trust, sensitivity)
        ), None)
        if twin is not None:
            survivors.setdefault(twin, []).extend(members)
        elif len(members) > 1:
            survivors[members[0]] = members[1:]
    if not survivors:
        return hits, 0
    dropped = {index for members in survivors.values() for index in members}
    result: list[Hit] = []
    for index, hit in enumerate(hits):
        if index in dropped:
            continue
        absorbed = [hits[member] for member in survivors.get(index, ())]
        if absorbed:
            hit = _clone_hit(hit)
            hit.channel = "+".join(sorted({
                *hit.channel.split("+"), *(part for item in absorbed for part in item.channel.split("+"))
            } - {""}))
            hit.metadata["restated_relations"] = [
                {"id": item.id, "predicate": item.metadata.get("predicate")} for item in absorbed
            ]
            extra = [
                str(item.metadata.get("predicate")) for item in absorbed
                if item.text.casefold() != hit.text.casefold() and item.metadata.get("predicate")
            ]
            if extra:
                hit.text = f"{hit.text} (also: {', '.join(dict.fromkeys(extra))})"
        result.append(hit)
    return result, len(dropped)


def _collapse_session_duplicates(hits: list[Hit]) -> tuple[list[Hit], int]:
    """One turn, one hit.

    A line of conversation is stored twice: verbatim in the ledger, and as a
    working item that cites that record. When both are candidates they are the
    same words, so the working copy is folded into the durable record. The
    record keeps its id (the evidence cid), its trust and its grounding, is
    scored as ONE candidate found by one more channel (the fused scores add,
    as reciprocal-rank fusion adds them), and names the working items it
    absorbed. A working item that cites a record but says something else - a
    note, a conclusion - is a different memory and stays its own hit. Only a
    ``conversation_turn`` item is read without its ``Speaker:`` label; an item
    of any other kind has to say what the record says, as written.
    """

    records = {hit.id: index for index, hit in enumerate(hits) if hit.kind == "evidence"}
    if not records:
        return hits, 0
    absorbed: dict[int, int] = {}
    for index, hit in enumerate(hits):
        if hit.kind != "working":
            continue
        spoken = hit.metadata.get(WORKING_KIND_METADATA_KEY) == CONVERSATION_TURN_KIND
        for cid in hit.provenance:
            target = records.get(cid)
            if target is not None and _same_words(hit.text, hits[target].text, spoken=spoken):
                absorbed[index] = target
                break
    if not absorbed:
        return hits, 0
    survivors = list(hits)
    for index, target in absorbed.items():
        working = hits[index]
        record = survivors[target]
        if record is hits[target]:
            # Never write into a hit another caller may still hold.
            record = _clone_hit(record)
            survivors[target] = record
        record.score = record.score + working.score
        record.channel = "+".join(sorted({*record.channel.split("+"), *working.channel.split("+")} - {""}))
        item_ids = record.metadata.setdefault("working_item_ids", [])
        if working.id not in item_ids:
            item_ids.append(working.id)
        session = working.metadata.get("session_id")
        if session:
            record.metadata["working_session_id"] = session
    kept = [survivors[index] for index in range(len(hits)) if index not in absorbed]
    kept.sort(key=lambda hit: -hit.score)
    return kept, len(absorbed)


def _iso_utc(value: Any) -> str | None:
    moment = optional_dt(value)
    return moment.isoformat() if moment is not None else None


def _dating_candidates(hits: list[Hit], branch: str) -> dict[str, list[str]]:
    """The cids whose time each branch may be asked for, in hit order.

    An evidence hit is dated by its own id; a derived hit by the first evidence
    it cites. A hit that already carries ``created_at`` needs no lookup.
    """

    wanted: dict[str, list[str]] = {}

    def want(record_branch: str, cid: str) -> None:
        if cid:
            wanted.setdefault(record_branch, []).append(cid)

    for hit in hits:
        if hit.kind == "working" or _iso_utc(hit.metadata.get("created_at")) is not None:
            continue
        record_branch = hit.branch or branch
        if hit.kind == "evidence":
            want(record_branch, hit.id)
        else:
            for cid in hit.provenance:
                want(record_branch, cid)
    return wanted


def _cited_evidence_times(
    ops: RetrievalPipelineOps,
    hits: list[Hit],
    *,
    tenant_id: str,
    branch: str,
) -> dict[tuple[str, str], str]:
    """Times for every cid this result may be dated from, in as few reads as possible."""

    wanted = _dating_candidates(hits, branch)
    if not wanted:
        return {}
    lookup_many = getattr(ops, "evidence_created_at_many", None)
    lookup_one = getattr(ops, "evidence_created_at", None)
    known: dict[tuple[str, str], str] = {}
    for record_branch, cids in wanted.items():
        unique = list(dict.fromkeys(cids))
        found: Mapping[str, Any] = {}
        if callable(lookup_many):
            try:
                found = lookup_many(tenant_id, unique, record_branch) or {}
            except Exception:  # an unreadable store only costs the dates
                found = {}
        elif callable(lookup_one):
            resolved: dict[str, Any] = {}
            for cid in unique:
                try:
                    resolved[cid] = lookup_one(tenant_id, cid, record_branch)
                except Exception:  # a missing or unreadable record only costs the date
                    continue
            found = resolved
        for cid, value in found.items():
            created = _iso_utc(value)
            if created is not None:
                known[(str(cid), record_branch)] = created
    return known


def _stamp_hit_origin(
    ops: RetrievalPipelineOps,
    hits: list[Hit],
    *,
    tenant_id: str,
    branch: str,
) -> None:
    """Say, in a stable place, which plane a hit is from and when it was made.

    ``memory_type`` is ``working`` for a working item and otherwise mirrors the
    hit's kind. ``created_at`` (ISO 8601, UTC) is the record's own time for
    evidence and working items; a derived hit (assertion, relation,
    preference) that carries no time of its own takes the time of the first
    evidence it cites, and says so in ``created_at_source``. A hit that cannot
    be dated carries ``created_at: None`` and ``created_at_source: "unknown"``.
    A working hit also lists the ``evidence_ids`` it cites.

    The time comes from ``evidence_created_at``, not ``get_evidence``. Grounded
    answering fingerprints ``access_policy`` across successive ``get_evidence``
    results and fails closed when they drift; a dating read on that same
    method would spend the pre-drift observation before the fingerprint.

    Every cid the result names is asked for at once, per branch, through
    ``evidence_created_at_many`` where the store has it: dating a hit must not
    cost a connection each.
    """

    known = _cited_evidence_times(ops, hits, tenant_id=tenant_id, branch=branch)

    def cited_evidence_time(cid: str, record_branch: str) -> str | None:
        return known.get((cid, record_branch))

    for hit in hits:
        metadata = hit.metadata
        metadata["memory_type"] = hit.kind
        record_branch = hit.branch or branch
        source = "record"
        if hit.kind == "working":
            metadata["evidence_ids"] = list(hit.provenance)
            working = metadata.get("working_memory")
            created = _iso_utc(working.get("created_at")) if isinstance(working, Mapping) else None
        elif hit.kind == "evidence":
            created = _iso_utc(metadata.get("created_at")) or cited_evidence_time(hit.id, record_branch)
        else:
            created = _iso_utc(metadata.get("created_at"))
            if created is None:
                for cid in hit.provenance:
                    created = cited_evidence_time(cid, record_branch)
                    if created is not None:
                        source = "source_evidence"
                        break
        # Every hit carries both fields. A hit whose origin has no time this
        # store can vouch for - one a command adapter returned without a valid
        # timestamp, naming no record held here - says so instead of leaving
        # the fields out or passing an unreadable value on as a date.
        metadata["created_at"] = created
        metadata["created_at_source"] = source if created is not None else "unknown"
        metadata.pop("_candidate_created_at", None)


def lean_retrieval_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """A retrieval answer without the ``explain`` block and the per-hit diagnostics.

    The ranking, the budget and the abstention verdict are the full answer's:
    this only leaves out what a caller that reads five lines does not need.
    ``abstained``, ``confidence``, ``uncertainty_note``, ``used_tokens`` and
    every hit's id, kind, text, score, channel, trust tier, provenance and
    origin metadata stay.
    """

    lean = {key: value for key, value in payload.items() if key != "explain"}
    enumeration = (payload.get("explain") or {}).get("enumeration")
    if enumeration:
        lean["enumeration"] = snapshot_value(enumeration)
    hits: list[Any] = []
    for hit in payload.get("hits") or []:
        if type(hit) is Hit:
            # Leave diagnostics in place until we know which metadata to copy.
            hit = record_dict(hit, metadata=hit.metadata)
        elif isinstance(hit, Hit):
            hit = hit.to_dict()
        if not isinstance(hit, Mapping):
            hits.append(hit)
            continue
        # tenant_id and branch only echo the request.
        trimmed = {key: value for key, value in hit.items() if key not in {"tenant_id", "branch"}}
        if isinstance(trimmed.get("score"), float):
            trimmed["score"] = round(trimmed["score"], 3)
        metadata = hit.get("metadata")
        if isinstance(metadata, Mapping):
            trimmed["metadata"] = {
                key: snapshot_value(value)
                for key, value in metadata.items()
                if key not in LEAN_HIT_DIAGNOSTIC_KEYS
                and not (key == "source_evidence_cids" and value == hit.get("provenance"))
            }
        hits.append(trimmed)
    lean["hits"] = hits
    return lean


# Word-bounded, so 'snowflake' and 'unknown' are not 'now' and 'concurrent' is not 'current'.
_CURRENCY_QUESTION_RE = re.compile(r"\b(?:current|currently|latest|now|these days|still)\b", re.IGNORECASE)
_READER_PRINCIPAL_KEYS = ("user_id", "subject", "principal", "source_identity")
OWNER_SCOPE_READ_NOTE = (
    "Owner-scoped memories are hidden from reads without user_id; pass user_id to read a person's own memories."
)


def _supporting_time(hit: Hit) -> datetime | None:
    """When a hit's memory holds: its event time, else its valid time, else when it was recorded."""

    interval = _event_time_interval(hit)
    if interval is not None:
        return interval[1]
    return optional_dt(hit.metadata.get("valid_from")) or optional_dt(hit.metadata.get("created_at"))


def currency_staleness_note(
    query: str, hits: Sequence[Hit], *, instant: datetime, stale_after_days: int
) -> str | None:
    """A dated caution when a question about the present rests only on old memories.

    Advisory only: ranking, hits, confidence and abstention are the caller's,
    untouched. ``stale_after_days`` of 0 turns it off.
    """

    if stale_after_days <= 0 or not _CURRENCY_QUESTION_RE.search(query):
        return None
    times = [moment for moment in map(_supporting_time, hits) if moment is not None]
    if not times or instant - max(times) <= timedelta(days=stale_after_days):
        return None
    return f"Newest supporting memory is dated {max(times).date().isoformat()}; verify before treating it as current."


def owner_scope_read_note(filt: Mapping[str, Any] | None) -> str | None:
    """Tell a reader with no principal that owner-scoped memories cannot reach it.

    Keyed on the request alone, never on what was filtered, so it reveals
    neither whether such memories exist nor how many there are.
    """

    context = filt or {}
    return None if any(context.get(key) for key in _READER_PRINCIPAL_KEYS) else OWNER_SCOPE_READ_NOTE


def read_instant(filt: Mapping[str, Any] | None) -> datetime:
    """The instant a read is evaluated at: its ``as_of``, ``evaluated_at`` or working time, else now."""

    context = filt or {}
    return (
        parse_dt(context.get("as_of"))
        or parse_dt(context.get("evaluated_at"))
        or parse_dt(context.get("working_evaluated_at"))
        or utc_now()
    )


class RetrievalPipelineOps(Protocol):
    """Exactly the per-engine calls the shipped retrieve() bodies make.

    Both shipped engines already satisfy this Protocol structurally; a new
    engine implements these members and calls :func:`run_retrieval_pipeline`.
    """

    # -- per-engine attributes ------------------------------------------------
    policy: OperatingPolicy
    adapters: RetrievalAdapters
    #: explain["channels"] key names for (dense, lexical, graph) counts.
    retrieval_explain_channel_keys: tuple[str, str, str]

    # -- channel searches -----------------------------------------------------
    def vector_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]: ...

    def lexical_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]: ...

    def passage_candidates(self, filt: dict[str, Any]) -> list[Hit]:
        """Every source passage ``filt`` may read; read-only, clone before changing one."""
        ...

    def graph_ppr(
        self,
        seeds: list[str],
        k: int,
        as_of: Any = None,
        tenant_id: str | None = None,
        branch: str | None = None,
        use_cache: bool = False,
        filt: dict[str, Any] | None = None,
    ) -> list[Hit]: ...

    # -- volatile memory-plane routes ----------------------------------------
    def list_intentions(self, tenant_id: str) -> list[Any]: ...

    def get_evidence(self, tenant_id: str, cid: str, branch: str = "main") -> Any: ...

    def evidence_created_at(self, tenant_id: str, cid: str, branch: str = "main") -> Any:
        """Timestamp of one evidence row, never an access-policy snapshot."""
        ...

    def evidence_created_at_many(
        self, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> Mapping[str, Any]:
        """Timestamps of several evidence rows in one read.

        Dating a result asks for every cid it names at once, so a store that
        pays per connection answers with one query instead of one each.
        """
        ...

    def assertions_citing(
        self, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> Sequence[Any]:
        """Active, contested and superseded assertions citing any of these evidence rows.

        May also include successors on their ``superseded_by`` chains.
        """
        ...

    def list_working(self, tenant_id: str, session_id: str, *, as_of: Any) -> list[Any]: ...

    # -- fusion / ordering / budget helpers ------------------------------------
    def _rrf(self, ranked_lists: list[list[Hit]], k: int) -> list[Hit]: ...

    def _mmr(
        self,
        query: str,
        hits: list[Hit],
        k: int,
        *,
        filt: dict[str, Any] | None = None,
    ) -> list[Hit]: ...

    def _apply_standing_scores(self, hits: list[Hit]) -> list[Hit]: ...

    def _u_curve_order(self, hits: list[Hit]) -> list[Hit]: ...

    def _merge_schema_fast_path_reports(
        self, first: dict[str, Any], second: dict[str, Any]
    ) -> dict[str, Any]: ...

    def _fit_budget(self, hits: list[Hit], budget: int) -> tuple[list[Hit], int]: ...

    def _mark_retrieved_text_as_data(self, hits: list[Hit]) -> list[Hit]: ...

    # -- store access / telemetry ----------------------------------------------
    def _record_retrieval_access(self, hits: list[Hit]) -> dict[str, int]: ...

    def _calibration_for(self, tenant_id: str, memory_type: str) -> CalibrationSet | None: ...

    # -- confidence / calibration / reality monitoring --------------------------
    def _confidence(self, query: str, hits: list[Hit], *, support_score: float | None = None) -> float: ...

    def _prediction_set_size(self, hits: list[Hit], threshold: float) -> int: ...

    def _reality_monitoring_report(self, hits: list[Hit]) -> dict[str, Any]: ...

    def _calibration_explain(
        self, calibration: CalibrationSet | None, threshold: float
    ) -> dict[str, Any]: ...


def _retrieval_decision(
    ops: RetrievalPipelineOps, tenant_id: str, hits: list[Hit], policy: OperatingPolicy,
    confidence: float, support_report: dict[str, Any], *, insufficient_support: bool,
    nonfinite_rerank: bool = False, global_projection: bool = False, coverage_reason: str | None = None,
) -> tuple[float, str | None, str | None, dict[str, Any]]:
    """Apply shared grounding gates to the hits weighed before any display-only cut."""
    calibration = ops._calibration_for(tenant_id, "fact")
    cutoff = valid_conformal_threshold(calibration) if calibration else policy.abstention_threshold
    threshold = 1.0 if cutoff is None else cutoff
    size = ops._prediction_set_size(hits, threshold)
    gist = gist_support_report(hits)
    reality = ops._reality_monitoring_report(hits)
    standing = reality["standing"]
    ungrounded = bool(standing["abstention_gate"]["active"])
    if ungrounded != bool(reality["ungrounded_only"]):
        raise AssertionError("Standing P1 mirror diverged from reality-monitoring abstention gate")
    floor = answer_grounding_floor_report(hits, policy, standing_rows=standing["hits"])
    reason = note = None
    if nonfinite_rerank:
        reason = "nonfinite_rerank"
        note = "Reranker returned a non-finite score; abstaining fail-closed."
        confidence = 0.0
    elif not global_projection and gist["applied"]:
        # RAPTOR summaries are the intended evidence for global sensemaking.
        reason = "gist_only"
        note = "Only gist-tier memory support was retrieved; inspect source evidence before answering."
    elif ungrounded:
        reason = "ungrounded_reality_only"
        note = (
            "Retrieved support has low groundedness or insufficient independent "
            "external support; abstaining until grounded evidence is available."
        )
    elif floor["active"]:
        reason = "answer_grounding_floor"
        note = (
            "Retrieved support is dominated by low-grounded self-generated content; "
            "flagging as hypothesis and abstaining until grounded support is available."
        )
    elif insufficient_support:
        reason = "insufficient_query_support"
        note = "Retrieved evidence did not cover enough query terms; abstaining until stronger support is available."
    if reason:
        confidence = min(confidence, threshold * 0.95)
    elif (abstain_at_threshold(confidence, cutoff, size) if calibration else confidence < threshold or size == 0):
        reason = "calibrated_uncertainty"
        note = "Evidence is too thin, low-trust, or conflicting for a confident answer."
    reason = coverage_reason or reason
    return confidence, reason, note, {
        "gist_support": gist,
        "reality_monitoring": reality,
        "standing": standing,
        "answer_grounding_floor": floor,
        "semantic_entropy": semantic_entropy([hit.text for hit in hits]),
        "calibration": ops._calibration_explain(calibration, threshold),
        "confidence": {
            "score": confidence,
            "answer_score": confidence,
            "decision_score": 1.0 - confidence if reason is not None else confidence,
            "prediction_set_size": size,
            "threshold": threshold,
            "source": "conformal" if calibration else "evidence_quality",
            "query_support": support_report,
        },
        "adapters": {
            "embedding": ops.adapters.embedding.name,
            "embedding_dims": ops.adapters.embedding.dims,
            "reranker": ops.adapters.reranker.name if ops.adapters.reranker is not None else None,
            "lexical_backend": ops.adapters.lexical_backend,
            "graph_backend": ops.adapters.graph_backend,
        },
        "rails": policy.immutable_rails,
    }


def _run_global_sensemaking(
    ops: RetrievalPipelineOps,
    *,
    query: str,
    tenant_id: str,
    branch: str,
    deep: bool,
    effective_filter: dict[str, Any],
    policy: OperatingPolicy,
    record_access: bool,
    token_budget: int,
) -> RetrievalResult:
    """Project readable RAPTOR nodes through the shared retrieve seam."""

    hits, report = global_sensemaking_projection(
        ops,
        query=query,
        tenant_id=tenant_id,
        branch=branch,
        filt=effective_filter,
        policy=policy,
        deep=deep,
    )
    node_budget = int(report["budget"]["node_budget"])
    candidate_costs: dict[str, int] = {}
    token_fitted: list[Hit] = []
    for hit in hits:
        individually_fitted, cost = ops._fit_budget([hit], token_budget)
        if individually_fitted:
            token_fitted.append(hit)
            candidate_costs[hit.id] = cost
    root_groups: dict[str, list[Hit]] = {}
    for hit in token_fitted:
        root = str(hit.metadata.get("theme_root_cid") or hit.id)
        root_groups.setdefault(root, []).append(hit)
    budgeted: list[Hit] = []
    used = 0
    for members in root_groups.values():
        representative = min(
            members, key=lambda hit: (candidate_costs[hit.id], -hit.score, hit.id)
        )
        fitted, cost = ops._fit_budget([representative], token_budget - used)
        if not fitted:
            continue
        budgeted.append(representative)
        used += cost
        if len(budgeted) >= node_budget:
            break
    # Coverage is reserved with compact representatives first. Spend the
    # remaining shared budget upgrading each occupied theme slot by relevance.
    for index, representative in enumerate(list(budgeted)):
        root = str(representative.metadata.get("theme_root_cid") or representative.id)
        available = token_budget - used + candidate_costs[representative.id]
        for candidate in sorted(
            root_groups[root],
            key=lambda hit: (-hit.score, candidate_costs[hit.id], hit.id),
        ):
            if candidate_costs[candidate.id] <= available:
                budgeted[index] = candidate
                used += candidate_costs[candidate.id] - candidate_costs[representative.id]
                break
    if len(budgeted) < node_budget:
        selected_ids = {hit.id for hit in budgeted}
        for hit in token_fitted:
            if hit.id in selected_ids:
                continue
            fitted, cost = ops._fit_budget([hit], token_budget - used)
            if not fitted:
                continue
            budgeted.append(hit)
            selected_ids.add(hit.id)
            used += cost
            if len(budgeted) >= node_budget:
                break
    token_fitted_ids = {hit.id for hit in token_fitted}
    kept_ids = {hit.id for hit in budgeted}
    for hit in hits:
        if hit.id not in token_fitted_ids:
            report["exclusions"].append({"cid": hit.id, "reason": "token_budget"})
        elif hit.id not in kept_ids:
            report["exclusions"].append({"cid": hit.id, "reason": "node_budget"})
    report["exclusions"] = sorted(
        report["exclusions"],
        key=lambda item: (str(item.get("reason") or ""), str(item.get("cid") or ""), int(item.get("count") or 0)),
    )
    report["reduce_count"] = len(budgeted)
    report["budget"]["used_nodes"] = len(budgeted)
    report["budget"]["used_tokens"] = used
    kept_roots = {
        str(hit.metadata.get("theme_root_cid") or hit.id)
        for hit in budgeted
        if hit.metadata.get("theme_root_cid") or hit.id
    }
    mapped_roots = {str(root) for root in report.get("theme_root_cids") or [] if root}
    if mapped_roots and kept_roots != mapped_roots:
        report["incomplete_theme_coverage"] = True
    coverage_reason: str | None = None
    coverage_note: str | None = None
    if report["map_count"] == 0:
        coverage_reason = "insufficient_readable_coverage"
        coverage_note = "Readable RAPTOR coverage is insufficient for global sensemaking."
    elif report["reduce_count"] == 0:
        coverage_reason = "budget_exhausted"
        coverage_note = "Global sensemaking exceeded the token or node budget before a projection could be emitted."
    elif report.get("incomplete_theme_coverage"):
        coverage_reason = "incomplete_theme_coverage"
        coverage_note = "Global sensemaking omitted at least one RAPTOR theme root under the node budget."
    budgeted = ops._mark_retrieved_text_as_data(budgeted)
    _stamp_hit_origin(ops, budgeted, tenant_id=tenant_id, branch=branch)
    read_marks = (
        {"assertions": 0, "evidence": 0}
        if not record_access
        else ops._record_retrieval_access(budgeted)
    )
    support_report = query_support(query, budgeted)
    insufficient_support = support_report["score"] < QUERY_SUPPORT_THRESHOLD
    confidence = ops._confidence(query, budgeted, support_score=support_report["score"]) if budgeted else 0.0
    confidence, abstention_reason, gate_note, decision = _retrieval_decision(
        ops, tenant_id, budgeted, policy, confidence, support_report,
        insufficient_support=insufficient_support, global_projection=True, coverage_reason=coverage_reason,
    )
    report["abstention_reason"] = abstention_reason
    explain = {
        "query_mode": GLOBAL_SENSEMAKING_MODE,
        "global_sensemaking": report,
        "channels": {GLOBAL_SENSEMAKING_CHANNEL: len(budgeted)},
        "source_cids": list(report["source_cids"]),
        "raptor_levels": list(report["raptor_levels"]),
        "map_count": report["map_count"],
        "reduce_count": report["reduce_count"],
        "exclusions": list(report["exclusions"]),
        "budget": dict(report["budget"]),
        "abstention_reason": abstention_reason,
        **decision,
        "read_marks": read_marks,
    }
    return RetrievalResult(
        query=query,
        hits=budgeted,
        confidence=confidence,
        abstained=abstention_reason is not None,
        uncertainty_note=coverage_note or gate_note,
        token_budget=token_budget,
        used_tokens=used,
        explain=explain,
    )


def _lift_current_over_superseded(
    ops: RetrievalPipelineOps, ordered: list[Hit], filt: dict[str, Any], limit: int | None
) -> list[Hit]:
    """Rank current statements directly above superseded ones and surface active conflicts.

    * Evidence hits: a source counts as superseded when no live assertion still cites it
      and the ``superseded_by`` chain of one that did ends at a live assertion.
    * Assertion hits: a superseded assertion hit lifts its live ``superseded_by`` successor
      directly above it (through authorized read gates).
    * Contested assertions: marks ``contested=True`` and cross-links / pairs authorized
      conflicting sibling assertions sharing ``(subject, predicate)`` with distinct objects.
    """
    if not ordered:
        return ordered
    tenant_id, branch = filt["tenant_id"], filt["branch"]
    lookup = getattr(ops, "assertions_citing", None)
    get_proj = getattr(ops, "_get_projection_for_adapter", None)
    wanted_evidence = {hit.id for hit in ordered if hit.kind == "evidence"}
    assertion_hits = [hit for hit in ordered if hit.kind == "assertion"]
    observation_hits = [hit for hit in ordered if hit.kind == "observation"]
    observation_cids = {str(cid) for hit in observation_hits for cid in hit.provenance}
    live = {"active", "contested"}

    ids = wanted_evidence | observation_cids
    rows = lookup(tenant_id, sorted(ids), branch) if lookup is not None and ids else ()
    if not assertion_hits and all(row.status == "active" for row in rows):
        return ordered
    citing_all = _readable_history(ops, rows, filt)
    citing = [item for item in citing_all if wanted_evidence.intersection(item.source_evidence_cids)]
    by_id: dict[str, Any] = {item.id: item for item in citing_all}

    def _resolve_assertion(aid: str) -> Any | None:
        if aid not in by_id and callable(get_proj):
            item = get_proj(tenant_id, branch, "assertion", aid)
            by_id[aid] = item if item and _readable_history(ops, [item], filt) else None
        return by_id.get(aid)

    def _walk_to_live_successor(old: Any) -> Any | None:
        item, seen = old, {old.id}
        while (
            item is not None
            and item.status == "superseded"
            and item.superseded_by
            and item.superseded_by not in seen
        ):
            seen.add(item.superseded_by)
            item = _resolve_assertion(item.superseded_by)
        return item if (item is not None and item.status in live) else None

    # 1. Evidence supersession mapping
    current = {cid for item in citing if item.status in live for cid in item.source_evidence_cids}
    stale_evidence: dict[str, list[str]] = {}
    for old in citing:
        if old.status != "superseded":
            continue
        item = _walk_to_live_successor(old)
        if item is None:
            continue
        for cid in wanted_evidence.intersection(old.source_evidence_cids).difference(current):
            successors = stale_evidence.setdefault(cid, [])
            successors.extend(c for c in item.source_evidence_cids if c not in successors)

    # 2. Assertion supersession mapping & contested-assertion conflict pairing
    stale_assertions: dict[str, str] = {}
    contested_assertion_ids: set[str] = set()
    contested_evidence_ids: set[str] = {
        cid
        for item in citing
        if item.status == "contested"
        for cid in item.source_evidence_cids
        if cid in wanted_evidence
    }
    key_to_assertions: dict[tuple[str, str], list[Any]] = {}
    for item in citing:
        if item.status in live:
            sp_key = (str(item.subject).strip().casefold(), str(item.predicate).strip().casefold())
            key_to_assertions.setdefault(sp_key, []).append(item)

    for hit in assertion_hits:
        status = hit.metadata.get("status")
        if status == "contested":
            contested_assertion_ids.add(hit.id)
        proj = _resolve_assertion(hit.id)
        if proj is not None:
            if proj.status == "superseded":
                succ = _walk_to_live_successor(proj)
                if succ is not None:
                    stale_assertions[hit.id] = succ.id
            elif proj.status in live:
                if proj.status == "contested":
                    contested_assertion_ids.add(hit.id)
                sp_key = (str(proj.subject).strip().casefold(), str(proj.predicate).strip().casefold())
                bucket = key_to_assertions.setdefault(sp_key, [])
                if not any(a.id == proj.id for a in bucket):
                    bucket.append(proj)

    # For contested assertions, inspect conflicting siblings sharing (subject, predicate)
    # with a distinct object so both sides are cross-linked and paired adjacently.
    conflicting_pairs: dict[str, list[str]] = {}
    if contested_assertion_ids:
        for group in key_to_assertions.values():
            if len(group) < 2:
                continue
            for item in group:
                if item.id not in contested_assertion_ids and item.status != "contested":
                    continue
                obj_norm = str(item.object).strip().casefold()
                siblings = [
                    other.id
                    for other in group
                    if other.id != item.id
                    and str(other.object).strip().casefold() != obj_norm
                ]
                if siblings:
                    conflicting_pairs[item.id] = sorted(set(siblings))
                    for sib_id in siblings:
                        existing = conflicting_pairs.setdefault(sib_id, [])
                        if item.id not in existing:
                            existing.append(item.id)

    # 3. Observation staleness at claim level: the assertions citing its sources whose
    # object it states are all superseded, and one of them has a live successor.
    stale_observations: dict[str, list[str]] = {}
    for hit in observation_hits:
        provenance = {str(cid) for cid in hit.provenance}
        text_terms = set(re.findall(r"\w+", hit.text.casefold()))
        about = [
            item for item in citing_all
            if provenance.intersection(item.source_evidence_cids)
            and (object_terms := set(re.findall(r"\w+", str(item.object).casefold())))
            and object_terms <= text_terms
        ]
        if not about or any(item.status in live for item in about):
            continue
        succ = next((found for item in about if (found := _walk_to_live_successor(item)) is not None), None)
        if succ is not None:
            stale_observations[hit.id] = [c for c in succ.source_evidence_cids if c not in provenance]

    if (not stale_evidence and not stale_assertions and not contested_assertion_ids
            and not contested_evidence_ids and not any(stale_observations.values())):
        return ordered

    ranked_evidence = {hit.id: hit for hit in ordered if hit.kind == "evidence"}
    ranked_assertions = {hit.id: hit for hit in ordered if hit.kind == "assertion"}
    above_ev: set[str] = set()
    moved_ev: set[str] = set()
    above_as: set[str] = set()
    moved_as: set[str] = set()
    lifted: list[Hit] = []
    for hit in ordered:
        if hit.kind == "evidence" and hit.id in moved_ev:
            continue
        if hit.kind == "assertion" and hit.id in moved_as:
            continue
        if hit.kind == "evidence" and hit.id in stale_evidence:
            for cid in stale_evidence[hit.id]:
                if cid in above_ev:
                    continue
                # A successor the ranking did not return is read by id through the authorised reader.
                found = [ranked_evidence[cid]] if cid in ranked_evidence else filter_derived_adapter_hits(ops, [replace(hit, id=cid)], filt)
                for successor in found:
                    above_ev.add(cid)
                    moved_ev.add(cid)
                    lifted.append(replace(
                        successor, score=hit.score, metadata={**successor.metadata, "supersedes": hit.id}
                    ))
            # Name only successors the caller was shown: an unreadable one stays unnamed.
            shown = [cid for cid in stale_evidence[hit.id] if cid in above_ev]
            if shown:
                hit = replace(hit, metadata={**hit.metadata, "superseded_by": shown})
        elif hit.kind == "assertion" and hit.id in stale_assertions:
            succ_id = stale_assertions[hit.id]
            if succ_id not in above_as:
                found = (
                    [ranked_assertions[succ_id]]
                    if succ_id in ranked_assertions
                    else filter_derived_adapter_hits(ops, [replace(hit, id=succ_id)], filt)
                )
                for successor in found:
                    above_as.add(succ_id)
                    moved_as.add(succ_id)
                    lifted.append(replace(
                        successor, score=hit.score, metadata={**successor.metadata, "supersedes": hit.id}
                    ))
            if succ_id in above_as:
                hit = replace(hit, metadata={**hit.metadata, "superseded_by": [succ_id]})
        elif hit.kind == "observation" and stale_observations.get(hit.id):
            for cid in stale_observations[hit.id]:
                if cid in above_ev:
                    continue
                found = ([ranked_evidence[cid]] if cid in ranked_evidence else filter_derived_adapter_hits(
                    ops, [replace(hit, id=cid, kind="evidence", provenance=[cid], metadata={})], filt))
                for successor in found:
                    above_ev.add(cid)
                    moved_ev.add(cid)
                    lifted.append(replace(
                        successor, score=hit.score, metadata={**successor.metadata, "supersedes": hit.id}
                    ))
            shown = [cid for cid in stale_observations[hit.id] if cid in above_ev]
            if shown:
                hit = replace(hit, metadata={**hit.metadata, "superseded_by": shown})

        if hit.kind == "evidence" and hit.id in contested_evidence_ids:
            hit = replace(hit, metadata={**hit.metadata, "contested": True})
        elif hit.kind == "assertion" and (hit.id in contested_assertion_ids or hit.id in conflicting_pairs):
            patch: dict[str, Any] = {}
            if hit.id in contested_assertion_ids:
                patch["contested"] = True
            visible_conflicts = [
                cid for cid in conflicting_pairs.get(hit.id, [])
                if cid in ranked_assertions
            ]
            if visible_conflicts:
                patch["contested"] = True
                patch["conflicting_assertion_ids"] = visible_conflicts
            if patch:
                hit = replace(hit, metadata={**hit.metadata, **patch})

        if hit.kind == "evidence":
            above_ev.add(hit.id)
        elif hit.kind == "assertion":
            above_as.add(hit.id)
        lifted.append(hit)

        # Pair authorized conflicting sibling assertions immediately after a contested hit
        if hit.kind == "assertion" and hit.id in contested_assertion_ids:
            for sib_id in conflicting_pairs.get(hit.id, []):
                if sib_id in ranked_assertions and sib_id not in above_as and sib_id not in moved_as:
                    sib = ranked_assertions[sib_id]
                    sib_conflicts = [
                        cid for cid in conflicting_pairs.get(sib_id, [])
                        if cid in ranked_assertions
                    ]
                    sib = replace(
                        sib,
                        metadata={
                            **sib.metadata,
                            "contested": True,
                            "conflicting_assertion_ids": sib_conflicts,
                        },
                    )
                    above_as.add(sib_id)
                    moved_as.add(sib_id)
                    lifted.append(sib)
    return lifted if limit is None else lifted[: max(limit, len(ordered))]


_STATE_CHANGE_CUE = re.compile(
    r"\b(?:now|instead|no longer|anymore|switched|changed|moved|cancell?ed|replaced"
    r"|(?:went|has gone) (?:up|down) to(?= [$£€]?\d)"
    r"|(?:raised|lowered|increased|decreased|cut|bumped)\b[^.;]{0,40}?\bto)\b",
    re.IGNORECASE,
)
_ADDITIVE_CUE = re.compile(r"\b(?:also|too|as well|another|second|additional)\b", re.IGNORECASE)
_HISTORY_INTENT = re.compile(r"\b(?:before|previous(?:ly)?|used to|originally|formerly|earlier)\b", re.IGNORECASE)


def _order_restated_statements(
    ops: RetrievalPipelineOps, ordered: list[Hit], filt: dict[str, Any], query: str, direct=None, lookup=None,
) -> list[Hit]:
    """Serve a plain-language restatement above the statement it replaces.

    Extractor-independent fallback for user evidence with no assertion chain
    (and assertions projected from exactly one such statement): when two of the
    owner's statements are both in the top score band and share
    a query term, and the later one carries a state-change cue, the later one is
    placed directly above the earlier one and the pair is tagged
    (``earlier_statement_of`` / ``later_statement_of``). Only reorders the
    returned set; never drops a hit or changes an assertion.
    """
    if len(ordered) < 2 or _HISTORY_INTENT.search(query):
        return ordered
    from mnemosyne._personal_lookup import (
        denial, ongoing, qualified, schedule_statement, statements, vehicle_change,
    )

    direct = direct or {}
    if direct:
        if len(direct) < 2 or not lookup.single:
            return ordered
        terms = {"@personal"}
    else:
        terms = {normalise_query_term(t) for t in tokenize(query)} - QUERY_SUPPORT_STOPWORDS
        if not terms:
            return ordered
    band = []
    cutoff = 0 if direct else 0.55 * max(float(h.score or 0) for h in ordered)
    for hit in ordered:
        if hit.kind == "evidence" and hit.metadata.get("actor") == "user":
            cid = hit.id
        elif hit.kind == "assertion" and len(hit.provenance) == 1 and hit.metadata.get("status", "active") == "active":
            cid = hit.provenance[0]
        else:
            continue
        # A projection of a verified statement needs the same label at any score.
        if cid in direct or (0 < cutoff <= float(hit.score or 0)
                             and not hit.metadata.get("supersedes") and not hit.metadata.get("superseded_by")):
            band.append((hit, cid))

    def changed(cid, text):
        transition = cid in direct and (
            re.match(r"(?:after|following|since|these days)\b", text, re.I) or vehicle_change(text)
            or ongoing(text) or denial(text)
        )
        return (transition or _STATE_CHANGE_CUE.search(text)) and not _ADDITIVE_CUE.search(text)

    if not any(_STATE_CHANGE_CUE.search(h.text) or (cid in direct and changed(cid, h.text)) for h, cid in band):
        return ordered
    schedule = schedule_statement(query) if not direct and any(":" in h.text for h, _ in band) else None
    sources = direct or _dialogue_rows(ops, filt["tenant_id"], filt["branch"], (cid for _, cid in band))
    cands = []
    for h, cid in band:
        row = sources.get(cid)
        if row is None or getattr(row, "created_at", None) is None or row.actor != "user":
            continue
        if direct:
            # A keyword in a note about a different person or property cannot
            # supersede a verified statement about the requested relationship.
            if qualified(row.content):
                continue
            shared = terms
            updates = terms if changed(cid, row.content) else ()
        else:
            # An update must come from the same speaker, subject and turn as the matching words.
            shared, updates = set(), set()
            for line, subject in statements(row.content):
                matches = {(subject, t) for t in terms.intersection(map(normalise_query_term, tokenize(line)))}
                shared.update(matches)
                if matches and changed(cid, line):
                    updates.update(matches)
        if shared:
            cands.append((h, row, shared, anchor_reference_time(row.created_at, row.metadata), updates))
    earlier_of: dict[str, list[str]] = {}
    later_of: dict[str, list[str]] = {}
    # A newer exception is relevant, but it does not cancel the usual time.
    scopes = {h.id: (m[1] or "").casefold() for h, row, *_ in cands
              if (m := schedule.fullmatch(row.content.strip()))} if schedule else {}
    promote = {} if schedule else later_of
    for later, lrow, _, later_at, updates in cands:
        if not updates or later.metadata.get("superseded_by"):
            continue
        negative = direct and denial(lrow.content)
        for earlier, erow, eterms, earlier_at, _ in cands:
            # A less-trusted (higher tier) statement never demotes a more-trusted one.
            if (earlier.id != later.id
                    and earlier_at < later_at
                    and erow.user_id == lrow.user_id and not eterms.isdisjoint(updates)
                    and (not negative or lookup.retracts(erow.content, lrow.content))
                    and int(getattr(lrow, "trust_tier", 0) or 0) <= int(getattr(erow, "trust_tier", 0) or 0)):
                if schedule:
                    if later.id not in scopes:
                        continue
                    promote.setdefault(later.id, []).append(earlier.id)
                    if scopes.get(earlier.id) != scopes[later.id]:
                        continue
                earlier_of.setdefault(earlier.id, []).append(later.id)
                later_of.setdefault(later.id, []).append(earlier.id)
    if not promote:
        return ordered
    result = [
        replace(h, metadata={**h.metadata,
                             **({"earlier_statement_of": earlier_of[h.id]} if h.id in earlier_of else {}),
                             **({"later_statement_of": later_of[h.id]} if h.id in later_of else {})})
        if h.id in earlier_of or h.id in later_of else h
        for h in ordered
    ]
    for later_id, earlier_ids in promote.items():
        pos = {h.id: i for i, h in enumerate(result)}
        first = min(pos[e] for e in earlier_ids)
        if pos[later_id] > first:
            moved = result.pop(pos[later_id])
            result.insert(first, replace(moved, score=max(float(moved.score or 0.0), float(result[first].score or 0.0))))
    return result


def run_retrieval_pipeline(
    ops: RetrievalPipelineOps,
    *,
    query: str,
    tenant_id: str,
    branch: str,
    deep: bool,
    filt: dict[str, Any] | None,
    policy: OperatingPolicy,
    record_access: bool = True,
) -> RetrievalResult:
    """Run eligible search routes and return one authorized, budgeted result."""

    overrides = (filt or {}).get("_learning_policy_overrides")
    if overrides is not None:
        if not isinstance(overrides, dict) or set(overrides) - {"top_k", "abstention_threshold"}:
            raise ValueError("unsupported learned policy field")
        if "top_k" in overrides and (type(overrides["top_k"]) is not int or not 1 <= overrides["top_k"] <= 64):
            raise ValueError("learned top_k is outside its invariant bounds")
        if "abstention_threshold" in overrides:
            threshold = overrides["abstention_threshold"]
            if type(threshold) not in (int, float) or not policy.abstention_threshold <= threshold <= .95:
                raise ValueError("learned policy cannot weaken abstention")
        policy = replace(policy, **overrides)
    workspace_broadcast = workspace_broadcast_from_context(filt)
    workspace_scope = normalize_workspace((filt or {}).get(WORKSPACE_SCOPE_FILTER_KEY))
    effective_filter = strip_workspace_broadcast_filter(filt)
    effective_filter.update({"tenant_id": tenant_id, "branch": branch, "_retrieval_deep": deep})
    historical_time = effective_filter.get("as_of")
    if historical_time is not None:
        if not isinstance(historical_time, (str, datetime)):
            raise ValueError("as_of must be a datetime or ISO 8601 timestamp")
        try:
            historical_time = parse_dt(historical_time)
        except (ValueError, OverflowError) as exc:
            raise ValueError("as_of must be a valid ISO 8601 timestamp") from exc
        # Graph providers consume datetimes. Normalize once so JSON callers and
        # Python callers use the same historical instant in every search route.
        effective_filter["as_of"] = (
            historical_time.astimezone(timezone.utc) if historical_time.tzinfo
            else historical_time.replace(tzinfo=timezone.utc)
        )
    query_mode = require_supported_query_mode(query_mode_from_filter(effective_filter))
    query_zone = resolve_query_timezone(effective_filter.get("query_timezone"))
    passage_mode = query_mode == "passages"
    retrieval_instant = read_instant(effective_filter)
    prospective_requested = isinstance(effective_filter.get("prospective_owner"), Mapping)
    working_requested = _working_route_requested(effective_filter)
    k = policy.deep_top_k if deep else policy.top_k
    graph_k = max(k, policy.rerank_width)
    token_budget = requested_token_budget(effective_filter, policy)

    include_quarantined = bool(effective_filter.get("include_quarantined", False))
    include_operational = bool(effective_filter.get("include_operational", False))
    max_trust = _requested_max_trust_tier(effective_filter, policy)
    max_sensitivity = effective_max_sensitivity(effective_filter, policy.max_sensitivity)
    # A question inside a task prompt is ranked on its own, so the task's words cannot outvote it;
    # the whole prompt runs too (last in the merge) for questions that lean on an earlier sentence.
    focus_questions = (
        []
        if "_focus_query" in effective_filter or query_mode in {"passages", GLOBAL_SENSEMAKING_MODE}
        else _question_focus_queries(query)
    )
    recap = _recap_question(query, focus_questions)
    if focus_questions and not recap:
        runs = [
            run_retrieval_pipeline(
                ops, query=sub_query, tenant_id=tenant_id, branch=branch, deep=deep,
                filt={**(filt or {}), "_focus_query": focus}, policy=policy, record_access=False,
            )
            for sub_query, focus in [*((q, "question") for q in focus_questions), (query, "whole")]
        ]
        # Keep support for a real answer ahead of an unanswered question or
        # the task wrapper, even if the result limit allows just one source.
        best = max(runs[:-1], key=lambda run: (not run.abstained, run.confidence))
        groups = sorted(runs[:-1], key=lambda run: run.abstained) + runs[-1:]
        limit = max(len(run.hits) for run in runs)
        merged = interleave_hits((run.hits for run in groups), limit)
        merged, used = ops._fit_budget(merged, token_budget)
        if not best.abstained and not any(h is best.hits[0] for h in merged):
            merged, used = best.hits, best.used_tokens
        return replace(
            best, query=query, hits=merged, used_tokens=used,
            explain={
                **best.explain,
                "question_focus": {"questions": focus_questions, "whole_query_included": True},
                "read_marks": (
                    ops._record_retrieval_access(merged) if record_access else {"assertions": 0, "evidence": 0}
                ),
            },
        )

    def result_key():
        return _result_cache_key(
            ops, query=query, tenant_id=tenant_id, branch=branch, deep=deep,
            effective_filter=effective_filter, workspace_broadcast=workspace_broadcast,
            k=k, graph_k=graph_k, policy=policy, workspace_scope=workspace_scope,
        )

    cache_epoch = _RESULT_CACHE_EPOCH
    cache_key = None if query_mode == GLOBAL_SENSEMAKING_MODE else result_key()
    if cache_key is not None:
        cached = _result_cache_get(cache_key)
        if cached is not None:
            cached.explain["read_marks"] = (
                {"assertions": 0, "evidence": 0}
                if not record_access
                else ops._record_retrieval_access(cached.hits)
            )
            cached.explain[_RESULT_CACHE_EXPLAIN_KEY] = _result_cache_explain(hit=True, stored=False)
            return cached
    if query_mode == GLOBAL_SENSEMAKING_MODE:
        return _run_global_sensemaking(
            ops,
            query=query,
            tenant_id=tenant_id,
            branch=branch,
            deep=deep,
            effective_filter=effective_filter,
            policy=policy,
            record_access=record_access,
            token_budget=token_budget,
        )
    passage_graph_explain: dict[str, Any] | None = None
    passage_graph = getattr(ops.adapters, "passage_graph", None)
    # With a passage graph configured, ordinary search ranks source passages with it too;
    # the hashing "dense" channel and its reranker are lexical noise next to it.
    semantic = passage_graph is not None and not passage_mode
    graph_ranked: list[Hit] | None = None
    graph_fallback: str | None = None
    width = max(100, policy.rerank_width, k * 4)
    # "What did I ask you yesterday?": a question that names a time span is answered from the
    # authorized passages made inside it. Ordinary default search can use the
    # local lexical passage route without a graph/provider. Explicit deep/as_of
    # reads name no time window (deep still takes the source-only BM25 route and
    # its entity bridge below); existing passage/graph routes continue to support
    # their time-window questions.
    window = (
        query_time_window(query, retrieval_instant, query_timezone=effective_filter.get("query_timezone"))
        if (passage_graph is not None or passage_mode or (query_mode is None and not deep))
        and not effective_filter.get("as_of")
        else None
    )
    resume_intent = _RESUME_INTENT_RE.search(query)
    if resume_intent and not deep and not effective_filter.get("as_of"):
        if window is None:
            window = _last_session_window(ops, query, effective_filter, tenant_id=tenant_id, branch=branch)
        elif _resume_framing_only(window.rest):
            # "Continue where we stopped yesterday": the turns made in the span answer it.
            window = replace(window, rest="", cased_rest=None, axis="source")
    window_explain: dict[str, Any] | None = None
    window_hits: list[Hit] = []
    seq_order_match = _SEQUENCE_ORDER_RE.search(query)
    diversify_learning = (
        window is None and not deep and not passage_mode and passage_graph is None
        and not effective_filter.get("as_of") and not seq_order_match
    )
    request_cache = {} if effective_filter.get("_exclude_request_echoes") else None
    source_scopes = {}

    # Collision checks and first-person attribution share the same private
    # source rows. Never put owner identifiers on a returned hit.
    def turn_rows(tenant, branch, cids):
        cache = source_scopes.setdefault((tenant, branch), {})
        missing = list(dict.fromkeys(cid for cid in cids if cid not in cache))
        if missing:
            bulk = getattr(ops, "evidence_turn_scopes", None)
            if callable(bulk):
                rows = bulk(tenant, missing, branch)
            else:
                rows = {}
                single = getattr(ops, "evidence_turn_scope", None)
                for cid in missing:
                    if callable(single):
                        rows[cid] = single(tenant, cid, branch)
                    elif (ev := ops.get_evidence(tenant, cid, branch=branch)) is not None:
                        rows[cid] = (ev.user_id, ev.actor, ev.content_pointer, ev.source_type, ev.modality)
            cache.update((cid, rows.get(cid)) for cid in missing)
        return cache

    def source_scope(group, keep_changes=True):
        rows = turn_rows(group[0].tenant_id, group[0].branch, (h.id for h in group))
        return [
            ("owner", *row[:3]) if h.metadata.get("modality", "text") == "text"
            and (row := rows[h.id]) and row[0] and row[3:] == ("learning_turn", "text")
            and not (keep_changes and lookup and lookup.single and row[0] == effective_filter["user_id"]
                     and len(h.text) <= 256 and lookup.match(h.text))
            else ("item", h.id) for h in group
        ]

    speaker = _asked_speaker(query, grounding=True)
    exchange = _REFERENCED_EXCHANGE.search(query)
    account = effective_filter.get("user_id")
    property_request = _asked_attribute(query.strip().lower()) if account else None
    if property_request and property_request["attr"] not in _PRODUCT_FIELDS:
        property_request = None
    if speaker != "user" and not exchange and not (property_request and property_request["rest"].startswith("our ")):
        account = property_request = None
    own_words = exchange or property_request or (account and _USER_SPEECH.search(query))

    def attributed(hits):
        if not account or not hits:
            return hits
        # A public turn may describe the author's own life. The native
        # projection already knows its speaker. Resolve indirect citations in bulk.
        cited = {cid for h in hits if h.kind != "evidence" for cid in h.provenance}
        foreign = set()
        if cited:
            rows = turn_rows(tenant_id, branch, cited)
            foreign = {cid for cid in cited if (row := rows.get(cid)) and row[0] and row[0] != account
                       and row[3] in PERSONAL_SOURCE_TYPES}
        return [
            h for h in hits if not (
                h.metadata.get("shared_turn") and (own_words or _PERSONAL_VOICE.search(h.text))
            ) and (not foreign or foreign.isdisjoint(h.provenance))
        ]

    content_query = _content_words(query)
    from mnemosyne._personal_lookup import event_answers, named_property, role_evidence, personal_lookup, rank_role

    personal = (
        effective_filter.get("user_id") and window is None and query_mode is None
        and ops.adapters.lexical_retriever is None and not passage_graph and not effective_filter.get("as_of")
    )
    lookup = personal_lookup(query) if personal else None
    probe = getattr(ops, "_owner_candidates", None) if lookup else None
    lexical_query = f"{content_query} {lookup.terms}" if lookup and not probe else content_query
    hash_query = content_query if type(ops.adapters.embedding) is HashingEmbeddingProvider else query
    rerank_query = (
        content_query
        if type(getattr(ops.adapters.reranker, "embedding_provider", None)) is HashingEmbeddingProvider else query
    )

    def search_relevance(search, count, filt, channel_query):
        # Retry with the original wording for synonyms. Direct iteration
        # avoids retaining the engine through a recursive closure.
        for text in (channel_query, query):
            if diversify_learning:
                hits = _diverse_learning_search(search, text, count, filt, source_scope,
                                                include_operational, request_cache, attributed if account else None)
            else:
                hits = search(text, count, filt if include_operational
                              else {**filt, "_exclude_operational_evidence": True})
            if hits or text == query:
                return hits

    if window is not None:
        window_hits, window_explain = _time_window_route(
            ops, window, effective_filter, tenant_id=tenant_id, branch=branch, passage_graph=passage_graph, k=k
        )
        if resume_intent and window_explain["date_only"]:
            window_hits.sort(key=lambda hit: hit.metadata["temporal_match"]["start"], reverse=True)
            window_explain["order"] = "latest_first"
    elif passage_graph is not None:
        try:
            # HippoRAG 2: fact-seeded Personalized PageRank over the passages this caller
            # may read. A model that is down or slow falls back to BM25, never to an error.
            graph_ranked, passage_graph_explain = passage_graph.rank(
                query, ops.passage_candidates(effective_filter), ops.adapters.embedding, width
            )
        except (ValueError, OSError) as exc:
            graph_fallback = f"{type(exc).__name__}: {str(exc)[:160]}"
            passage_graph_explain = {"applied": False, "fallback": "bm25", "reason": graph_fallback}
            if getattr(passage_graph, "embeddings_only", False):
                # Without its one model an embeddings-only index has nothing to add: search as
                # if none were configured, so the scores stay on the scale callers know.
                semantic = False
                passage_graph_explain["fallback"] = "default"
    semantic_sources = not is_hashing_embedding_provider(ops.adapters.embedding)
    window_dense_aux: list[Hit] = []
    mixed_temporal_fusion = False
    if window is not None:
        dense = ops._mark_retrieved_text_as_data(window_hits)
        win_q = window.rest or "what happened"
        soft = (window_explain or {}).get("fallback") == "soft_temporal_proximity" or bool(
            (window_explain or {}).get("relative_backfill")
        )

    if window is not None and (passage_mode or (window_explain or {}).get("date_only") or _bare_happen(win_q)):
        lexical, graph, prospective, working, working_explain = [], [], [], [], {}
    elif passage_mode:
        if graph_ranked is not None:
            # A passage graph has the final ranking in passage mode.
            lexical, dense = [], ops._mark_retrieved_text_as_data(graph_ranked)
        else:
            lexical = ops.lexical_search(query, width, effective_filter)
            dense = (
                ops.vector_search(query, width, effective_filter)
                if semantic_sources else []
            )
            lexical = [hit for hit in lexical if is_passage(hit)]
            dense = [hit for hit in dense if is_passage(hit)]
        graph, prospective, working, working_explain = [], [], [], {}
    else:
        count = policy.rerank_width
        graph_query = _content_words(win_q) if window is not None else content_query
        if window is not None:
            win_filt = (effective_filter if include_operational
                        else {**effective_filter, "_exclude_operational_evidence": True})

        def scoped(hits, *, filter_operational=False):
            if window is None:
                return hits
            if filter_operational and not include_operational:
                hits = _relevant_memory_hits(hits, False)
            return _filter_aux_hits_for_window(
                ops, hits, window, tenant_id=tenant_id, branch=branch, bare_happen=False, allow_fallback=soft,
            )

        def read_dense():
            if window is not None:
                try:
                    raw = ops.vector_search(win_q, count, win_filt)
                except (ValueError, OSError, TimeoutError):
                    return []
                return scoped(raw, filter_operational=True)
            if semantic:
                if graph_ranked is not None:
                    return ops._mark_retrieved_text_as_data(graph_ranked)
                return ops.lexical_search(query, width, {**effective_filter, "query_mode": "passages"})
            return search_relevance(ops.vector_search, count, effective_filter, hash_query)

        def read_lexical():
            if window is not None:
                return scoped(ops.lexical_search(graph_query, count, win_filt), filter_operational=True)
            if semantic:
                # The passage graph already supplies passages. Keep facts and summaries.
                return [h for h in ops.lexical_search(query, count, effective_filter) if not is_passage(h)]
            return search_relevance(ops.lexical_search, count, effective_filter, lexical_query)

        def read_graph():
            hits = ops.graph_ppr(
                tokenize(graph_query), graph_k, as_of=effective_filter.get("as_of"),
                tenant_id=tenant_id, branch=branch, use_cache=not deep, filt=effective_filter,
            )
            return scoped(_fast_graph_hits(hits, deep=deep))

        def read_prospective():
            return prospective_memory_hits(ops, query, count, effective_filter, as_of=retrieval_instant, window=window)

        def read_working():
            hits, report = _working_memory_route(
                ops, query=query, tenant_id=tenant_id, branch=branch, k=count,
                effective_filter=effective_filter, policy=policy, evaluated_at=retrieval_instant,
            )
            return scoped(hits), report

        # A semantic passage graph has already run. For a window, the
        # primary ranking is time-scoped and a real vector scan is auxiliary.
        use_dense = window is None or semantic_sources
        overlap = (window is not None or not semantic) and _parallel_for_retrieval(ops)
        vectors, lexical, graph, reminders, work = _read_channels(
            overlap, read_dense if use_dense else None, read_lexical, read_graph,
            read_prospective if prospective_requested else None, read_working if working_requested else None,
        )
        if window is not None:
            window_dense_aux = vectors or []
        else:
            dense = vectors
        prospective = reminders or []
        working, working_explain = work or ([], {})
    dense_cosines: dict[tuple[str, str], float] = (
        {
            (hit.kind, hit.id): float(hit.score)
            for hit in (window_dense_aux if window is not None else dense)
            if (
                (
                    "stored_embedding_used" in hit.metadata
                    or "stored_embedding" in hit.metadata
                    or str(hit.channel).startswith("dense")
                )
                and not hit.metadata.get("dense_source_cids")
                and math.isfinite(float(hit.score))
            )
        }
        if semantic_sources
        and (passage_graph is None or window is not None)
        else {}
    )
    # The engine's dense scan measured this query against a fixed sample of stored rows.
    dense_bg: dict[str, Any] = next((
        {key: hit.metadata[key] for key in DENSE_BACKGROUND_KEYS}
        for hit in (window_dense_aux if window is not None else dense)
        if all(key in hit.metadata for key in DENSE_BACKGROUND_KEYS)
    ), {}) if dense_cosines else {}

    def _stamp_dense_scores(hits_seq: list[Hit]) -> list[Hit]:
        if not dense_cosines or not hits_seq:
            return hits_seq
        out: list[Hit] = []
        changed = False
        for hit in hits_seq:
            cos_val = dense_cosines.get((hit.kind, hit.id))
            if cos_val is not None:
                existing = hit.metadata.get("dense_score")
                if (
                    isinstance(existing, (int, float))
                    and not isinstance(existing, bool)
                    and math.isfinite(float(existing))
                ):
                    target = max(cos_val, float(existing))
                else:
                    target = cos_val
                if isinstance(existing, bool) or existing != target or any(
                    hit.metadata.get(key) != value for key, value in dense_bg.items()
                ):
                    out.append(replace(hit, metadata={**hit.metadata, **dense_bg, "dense_score": target}))
                    changed = True
                    continue
            out.append(hit)
        return out if changed else hits_seq

    if dense_cosines:
        if window is None:
            dense = _stamp_dense_scores(dense)
        else:
            window_dense_aux = _stamp_dense_scores(window_dense_aux)
    ranked_routes = [dense, lexical, graph, prospective, working]
    source_ranked: list[Hit] | None = None
    semantic_fusion = False
    bridge_report: dict[str, Any] | None = None
    empty_local_passage_probe = False
    if not any(ranked_routes) and _is_default_local_adapters(ops.adapters):
        from mnemosyne.passages import TAXONOMIC_EXPANSIONS, _stem_passage_token

        empty_local_passage_probe = bool(
            re.search(r"\b(?:how\s+many|how\s+much)\b", query, re.I)
            or any(
                term in TAXONOMIC_EXPANSIONS or _stem_passage_token(term) in TAXONOMIC_EXPANSIONS
                for term in tokenize(query)
            )
        )
    if (
        window is None and query_mode is None and not effective_filter.get("as_of")
        and passage_graph is None
        and (_source_only_local_routes(ops.adapters, ranked_routes) or empty_local_passage_probe)
    ):
        # Reauthorize the complete source corpus, not only the first channel's top
        # hits. The passage route builds BM25 solely from readable, redacted text.
        sources = search_relevance(ops.lexical_search, width, {**effective_filter, "query_mode": "passages"},
                                   f"{query} {lookup.terms}" if lookup and not probe else query)
        sources = [
            hit for hit in sources
            if hit.trust_tier <= max_trust
            and hit.sensitivity <= max_sensitivity
            and (include_quarantined or not hit.metadata.get("quarantine_reason"))
        ]
        # Expand at most two entities from already authorized, redacted sources.
        # Process flags and source labels never change retrieval semantics.
        explicit_bridge = effective_filter.get("multi_hop") is True
        relational_query = _relational_bridge_cue(query)
        is_phrase_or_agg = bool(re.search(
            r"\b(total|average|how many|how much|sum of|cost of|price of|different|all the|order of|what time|on the day before)\b", query, re.I
        ))
        if not explicit_bridge and is_phrase_or_agg:
            relational_query = False
        salient = {t for t in tokenize(query) if t not in QUERY_SUPPORT_STOPWORDS and len(t) > 2}
        uncovered = bool(sources and salient - set(tokenize(sources[0].text)))
        if sources and k > 1 and not semantic_sources and (explicit_bridge or (relational_query and uncovered)):
            from mnemosyne.algorithms import interleave_fusion

            query_tokens = set(tokenize(query))
            bridges: dict[str, tuple[str, Hit]] = {}
            seed_candidates = sources[:2] if explicit_bridge else sources[:1]
            for source in seed_candidates:
                for entity in _bridge_entities(source.text):
                    entity_tokens = set(tokenize(entity)) - QUERY_SUPPORT_STOPWORDS
                    if entity_tokens and not entity_tokens.issubset(query_tokens):
                        bridges.setdefault(entity.casefold(), (entity, source))
                    if len(bridges) >= 2:
                        break
                if len(bridges) >= 2:
                    break
            bridge_lists: list[list[Hit]] = []
            bridge_seeds: list[Hit] = []
            direct_rank = {s.id: i for i, s in enumerate(sources)}

            def hub_bounded(hits: list[Hit], uncovered: set[str]) -> list[Hit]:
                # A hub entity (more rows than the caller sees) keeps its rows that carry a
                # still-uncovered question term, and at least its best two rows: the rest only push
                # direct matches out. Smaller lists, e.g. a hop-2 entity's own facts, stay whole.
                if len(hits) <= k:
                    return hits
                # Ties by direct BM25 rank: it stems, raw token overlap does not.
                hits = sorted(hits, key=lambda h: (
                    -len(uncovered & set(tokenize(h.text))), direct_rank.get(h.id, len(direct_rank))
                ))
                return [h for i, h in enumerate(hits) if i < 2 or uncovered & set(tokenize(h.text))]

            for entity, seed in list(bridges.values()):
                terms = set(tokenize(entity))
                uncovered_for_seed = salient - set(tokenize(seed.text))
                hits = ops.lexical_search(entity, width, {**effective_filter, "query_mode": "passages"})
                hits = [
                    hit for hit in hits
                    if hit.tenant_id == tenant_id and hit.branch == branch
                    and hit.id != seed.id and terms.issubset(set(tokenize(hit.text)))
                    and hit.trust_tier <= max_trust and hit.sensitivity <= max_sensitivity
                    and (include_quarantined or not hit.metadata.get("quarantine_reason"))
                ]
                if uncovered_for_seed and len(hits) > 1:
                    hits.sort(
                        key=lambda h: -len(uncovered_for_seed & set(tokenize(h.text)))
                    )
                hits = hub_bounded(hits, uncovered_for_seed)
                if hits:
                    bridge_lists.append(hits)
                    bridge_seeds.append(seed)
            if len(bridges) < 2 and bridge_lists and bridge_lists[0]:
                hop2_seed = bridge_lists[0][0]
                for entity in _bridge_entities(hop2_seed.text):
                    entity_tokens = set(tokenize(entity)) - QUERY_SUPPORT_STOPWORDS
                    if (
                        entity_tokens
                        and not entity_tokens.issubset(query_tokens)
                        and entity.casefold() not in bridges
                    ):
                        bridges[entity.casefold()] = (entity, hop2_seed)
                        terms = set(tokenize(entity))
                        hits = ops.lexical_search(entity, width, {**effective_filter, "query_mode": "passages"})
                        hits = [
                            hit for hit in hits
                            if hit.tenant_id == tenant_id and hit.branch == branch
                            and hit.id != hop2_seed.id and terms.issubset(set(tokenize(hit.text)))
                            and hit.trust_tier <= max_trust and hit.sensitivity <= max_sensitivity
                            and (include_quarantined or not hit.metadata.get("quarantine_reason"))
                        ]
                        hits = hub_bounded(
                            hits,
                            salient - set(tokenize(bridge_seeds[0].text)) - set(tokenize(hop2_seed.text)),
                        )
                        if hits:
                            bridge_lists.append(hits)
                            bridge_seeds.append(hop2_seed)
                        break
            bridge_report = {"applied": bool(bridge_lists), "entity_count": len(bridges),
                             "candidate_count": sum(len(hits) for hits in bridge_lists)}
            if bridge_lists:
                bridged = interleave_fusion([bridge_seeds, *bridge_lists], k=width)
                seen_bridged = {h.id for h in bridged}
                q_proper = {
                    w.lower()
                    for idx_w, w in enumerate(re.findall(r"[A-Za-z0-9]+", query))
                    if w and w[0].isupper() and (idx_w > 0 or w.lower() not in QUERY_SUPPORT_STOPWORDS)
                }
                rest_sources = [s for s in sources if s.id not in seen_bridged]
                if q_proper:
                    rest_sources.sort(
                        key=lambda h: 0 if (q_proper & set(tokenize(h.text))) else 1
                    )
                sources = [
                    replace(h, score=1.0 / idx, channel=h.channel)
                    for idx, h in enumerate(bridged + rest_sources, start=1)
                ][:width]
        # Explicit confidence switches the legacy conformal set to per-example
        # probabilities. Do not feed unbounded BM25 siblings into that path,
        # including sources found beyond the original channels' cutoff.
        if empty_local_passage_probe and not sources:
            pass
        elif not semantic_sources and (
            (bridge_report and bridge_report["applied"]) or not any("confidence" in hit.metadata for hit in sources)
        ):
            source_ranked = sources
            for hit in source_ranked:
                hit.metadata.setdefault("score_scale", "bm25")
        else:
            # Retain newly discovered sources in the lexical route. Fusion and
            # reranking convert their ranks before the confidence gate runs.
            # A semantic embedder's cosine order is fused with BM25 instead of replaced by it.
            semantic_fusion = semantic_sources
            wide_ids = {(hit.kind, hit.id) for hit in sources}
            ranked_routes[1] = sources + [
                hit for hit in lexical if (hit.kind, hit.id) not in wide_ids
            ]
    # An embeddings-only index scores every passage by cosine, one scale for every question:
    # its order is final and its scores are kept; what only the other channels found follows.
    cosine_ranked = (
        semantic and graph_ranked is not None and (passage_graph_explain or {}).get("score_scale") == "cosine"
    )
    def fuse(ranked_lists, k):
        weights = effective_filter.get("_learning_route_weights")
        explicit_weights = weights is not None
        if weights is None and accepts_keywords(ops._rrf, "channel_weights"):
            weights = _query_intent_route_weights(query, has_window=window is not None)
        if weights is None:
            return ops._rrf(ranked_lists, k=k)
        if explicit_weights and (
            not isinstance(weights, dict) or any(not .05 <= value <= .65 for value in weights.values())
        ):
            raise ValueError("learning route weights must be within immutable bounds")
        return ops._rrf(ranked_lists, k=k, channel_weights=weights)

    if source_ranked is not None:
        fused = source_ranked
    elif passage_mode and graph_ranked is not None:
        fused = dense
    elif window is not None:
        has_window_aux = bool(window_dense_aux or lexical or graph or prospective or working)
        if (
            not has_window_aux
            or bool((window_explain or {}).get("date_only"))
            or bool((window_explain or {}).get("order"))
        ):
            fused = dense
        else:
            window_meta = {
                (hit.kind, hit.id): {
                    key: hit.metadata[key]
                    for key in ("temporal_match", "temporal_fallback", "temporal_proximity")
                    if key in hit.metadata
                }
                for hit in dense
            }
            window_routes = [
                route
                for route in (dense, window_dense_aux, lexical, graph, prospective, working)
                if route
            ]
            fused_win = fuse(window_routes, k=max(k * 2, policy.rerank_width))
            fused = [
                replace(hit, metadata={**hit.metadata, **window_meta[(hit.kind, hit.id)]})
                if (hit.kind, hit.id) in window_meta
                else hit
                for hit in fused_win
            ]
            temporal_classes = {bool(h.metadata.get("temporal_fallback")) for h in fused
                                if "temporal_proximity" in h.metadata}
            mixed_temporal_fusion = temporal_classes == {True, False}
    elif cosine_ranked:
        found = {(hit.kind, hit.id) for hit in dense}
        fused = dense + [
            hit for hit in fuse([lexical, graph, prospective, working], k=max(k * 2, policy.rerank_width))
            if (hit.kind, hit.id) not in found
        ]
    else:
        fused = (
            fuse(ranked_routes, k=max(k * 2, policy.rerank_width, 100 if passage_mode else 0))
            if not passage_mode or dense else lexical
        )
    roles, direct = None, {}
    if personal and (lookup or len(query) < 120):
        scoped = {**effective_filter, "_exclude_operational_evidence": True}
        if not lookup:
            roles = role_evidence(ops, fused, scoped, query)
    if probe or roles:
        candidates = roles or probe(lookup, max(8, k), scoped)
        if probe:
            direct = lookup.verified(candidates, ops, scoped)
        seen_ids = {h.id for h in fused if h.kind == "evidence"}
        extra = [replace(h, channel="lexical", score=0.0) for h in candidates
                 if (roles or h.id in direct) and h.id not in seen_ids
                 and h.trust_tier <= max_trust and h.sensitivity <= max_sensitivity
                 and (include_quarantined or not h.metadata.get("quarantine_reason"))]
        if extra:
            fused = [*fused, *ops._mark_retrieved_text_as_data(extra)]
    if dense_cosines:
        fused = _stamp_dense_scores(fused)
    collapsed_turns = 0
    if diversify_learning:
        fused = _distinct_learning_turns(
            _relevant_memory_hits(fused, include_operational, request_cache),
            source_scope)
    elif not include_operational:
        # Deep, windowed, as_of, passage and sequence-order reads skip turn diversity, not this relevance exclusion.
        fused = _relevant_memory_hits(fused, False)
    if working:
        fused, collapsed_turns = _collapse_session_duplicates(fused)
    fused, restated_facts = _collapse_restated_facts(fused)
    if restated_facts:
        ops._mark_retrieved_text_as_data([hit for hit in fused if "restated_relations" in hit.metadata])
    bridge_after: dict[tuple[str, str], list[Hit]] = {}
    # Bounded 2-hop entity bridge for provider-backed / mixed-memory retrieval
    # (previously gated exclusively behind _source_only_local_routes).
    if (
        source_ranked is None
        and window is None
        and query_mode is None
        and not effective_filter.get("as_of")
        and passage_graph is None
        and k > 1
        and fused
    ):
        explicit_bridge_p = effective_filter.get("multi_hop") is True
        relational_query_p = _relational_bridge_cue(query)
        is_phrase_or_agg_p = bool(re.search(
            r"\b(total|average|how many|how much|sum of|cost of|price of|different|all the|order of|what time|on the day before)\b",
            query,
            re.I,
        ))
        if not explicit_bridge_p and is_phrase_or_agg_p:
            relational_query_p = False
        salient_p = {t for t in tokenize(query) if t not in QUERY_SUPPORT_STOPWORDS and len(t) > 2}
        uncovered_p = bool(salient_p - set(tokenize(fused[0].text)))
        if explicit_bridge_p or (relational_query_p and uncovered_p):
            query_tokens_p = set(tokenize(query))
            bridges_p: dict[str, tuple[str, Hit]] = {}
            bridge_filt = (
                effective_filter
                if include_operational
                else {**effective_filter, "_exclude_operational_evidence": True}
            )

            def admissible(hit: Hit) -> bool:
                return (
                    hit.tenant_id == tenant_id
                    and hit.branch == branch
                    and hit.trust_tier <= max_trust
                    and hit.sensitivity <= max_sensitivity
                    and (include_quarantined or not hit.metadata.get("quarantine_reason"))
                )

            def collect_bridges(seeds: list[Hit]) -> None:
                for seed in seeds:
                    # A fact's text renders its predicate (has_family), which names no entity.
                    for entity in _bridge_entities(seed.text, seed.kind not in {"assertion", "relation"}):
                        entity_tokens = set(tokenize(entity)) - QUERY_SUPPORT_STOPWORDS
                        if entity_tokens and not entity_tokens.issubset(query_tokens_p):
                            bridges_p.setdefault(entity.casefold(), (entity, seed))
                        if len(bridges_p) >= 2:
                            return

            collect_bridges(fused[:2])
            if not bridges_p:
                # Facts restating the query's own entity can fill the top two: then
                # seed from the passages that match the question instead.
                collect_bridges([
                    hit for hit in _relevant_memory_hits(
                        ops.lexical_search(query, max(k, 8), {**bridge_filt, "query_mode": "passages"}),
                        include_operational,
                    )
                    if admissible(hit)
                ][:2])
            fused_keys = {(h.kind, h.id) for h in fused}
            bridge_added: list[Hit] = []
            for entity, seed in bridges_p.values():
                terms = set(tokenize(entity))
                uncovered_for_seed = salient_p - set(tokenize(seed.text))
                cand_hits: list[Hit] = list(
                    ops.lexical_search(entity, max(k, 8), {**bridge_filt, "query_mode": "passages"})
                )
                if semantic_sources:
                    try:
                        cand_hits.extend(ops.vector_search(entity, max(k, 8), bridge_filt))
                    except (ValueError, OSError, TimeoutError):
                        pass
                if not include_operational:
                    cand_hits = _relevant_memory_hits(cand_hits, False)
                already_seated = {(h.kind, h.id) for h in bridge_after.get((seed.kind, seed.id), ())}
                filtered_bridge = [
                    hit for hit in cand_hits
                    if admissible(hit)
                    and hit.id != seed.id
                    and (hit.kind, hit.id) not in already_seated
                    and (semantic_sources or terms.issubset(tokenize(hit.text)))
                ]
                if uncovered_for_seed and len(filtered_bridge) > 1:
                    filtered_bridge.sort(
                        key=lambda h: (-len(uncovered_for_seed & set(tokenize(h.text))), -float(h.score or 0.0))
                    )
                picked = filtered_bridge[: max(2, k // 2)]
                if picked and (seed.kind, seed.id) not in fused_keys:
                    # A passage seed the fused list lacks rides in after the top hit.
                    fused_keys.add((seed.kind, seed.id))
                    bridge_added.append(seed)
                    bridge_after.setdefault((fused[0].kind, fused[0].id), []).append(seed)
                for bh in picked:
                    # One already fused is seated after its seed too, or the reranker evicts it.
                    bridge_after.setdefault((seed.kind, seed.id), []).append(bh)
                    if (bh.kind, bh.id) not in fused_keys:
                        fused_keys.add((bh.kind, bh.id))
                        bridge_added.append(bh)
            if bridges_p:
                seated = sum(len(hits) for hits in bridge_after.values())
                bridge_report = {
                    "applied": bool(seated),
                    "entity_count": len(bridges_p),
                    "candidate_count": seated,
                }
                if bridge_added:
                    fused = fused + bridge_added
    if cosine_ranked and window is None and k > 1 and fused and effective_filter.get("multi_hop") is True:
        # Opt-in only: the embeddings-only cosine order stays final. The lexical entity bridge
        # (no extra embedding call) seats a few hits right after their seed, labelled
        # entity_bridge; one found only by the bridge scores 0.0, as it has no cosine.
        query_tokens_e = set(tokenize(query))
        bridges_e: dict[str, tuple[str, Hit]] = {}
        for seed in fused[:2]:
            for entity in _bridge_entities(seed.text):
                entity_tokens = set(tokenize(entity)) - QUERY_SUPPORT_STOPWORDS
                if entity_tokens and not entity_tokens.issubset(query_tokens_e):
                    bridges_e.setdefault(entity.casefold(), (entity, seed))
        bridge_filt_e = effective_filter if include_operational else {**effective_filter, "_exclude_operational_evidence": True}
        taken = {(h.kind, h.id) for h in fused[:2]}
        in_fused = {(h.kind, h.id): h for h in fused}
        for entity, seed in list(bridges_e.values())[:2]:
            terms = set(tokenize(entity))
            found = _relevant_memory_hits(
                ops.lexical_search(entity, max(k, 8), {**bridge_filt_e, "query_mode": "passages"}), include_operational
            )
            for bh in [
                hit for hit in found
                if hit.tenant_id == tenant_id and hit.branch == branch
                and hit.trust_tier <= max_trust and hit.sensitivity <= max_sensitivity
                and (include_quarantined or not hit.metadata.get("quarantine_reason"))
                and (hit.kind, hit.id) not in taken and terms.issubset(set(tokenize(hit.text)))
            ][: max(1, k // 4)]:
                if sum(map(len, bridge_after.values())) >= max(1, k // 2):
                    break
                taken.add((bh.kind, bh.id))
                # One the cosine ranking already holds keeps its cosine; it only moves up.
                known = in_fused.get((bh.kind, bh.id))
                bridge_after.setdefault((seed.kind, seed.id), []).append(replace(
                    known or bh, score=known.score if known else 0.0, channel="entity_bridge",
                    metadata={**(known or bh).metadata, "bridged_from": seed.id},
                ))
        seated_e = [bh for hits in bridge_after.values() for bh in hits]
        if bridges_e:
            bridge_report = {"applied": bool(seated_e), "entity_count": len(bridges_e), "candidate_count": len(seated_e)}
        if seated_e:
            seated_keys = {(bh.kind, bh.id) for bh in seated_e}
            fused = [
                item
                for hit in fused if (hit.kind, hit.id) not in seated_keys
                for item in (hit, *bridge_after.get((hit.kind, hit.id), ()))
            ]
    # Passage and graph-ranked search keep their relevance order: the local hashing
    # reranker and MMR would re-sort it by surface tokens.
    relevance_order = (
        passage_mode or semantic or window is not None or source_ranked is not None or semantic_fusion
    )
    chronological_order: str | None = None
    if window_explain and window_explain.get("order"):
        chronological_order = window_explain.get("order")
    elif seq_order_match:
        if re.search(r"\b(last|latest|latest to earliest|latest first)\b", query, re.I) and not re.search(r"\bearliest to latest\b", query, re.I):
            chronological_order = "latest_first"
        else:
            chronological_order = "earliest_first"
    elif window is None and (order_cue := _ORDER_CUE_RE.search(query)) and not _verbatim_excerpt(query, fused[:k]):
        chronological_order = "earliest_first" if order_cue.group("early") else "latest_first"
    elif resume_intent:
        # "Where did we leave off on the billing bug?": the newest of the relevant turns first.
        chronological_order = "latest_first"
    chronological_window = bool(chronological_order)
    rerank_input = (
        fused[: max(k * 2, policy.rerank_width)]
        if window is not None and len(fused) > max(k * 2, policy.rerank_width)
        else fused
    )
    reranked = fused
    if lookup and not probe:
        direct = lookup.verified(rerank_input, ops, effective_filter)
    anchors = [h.id for h in roles] if roles else lookup.ranked(direct)[:2] if direct else []
    previous_value = bool(lookup and lookup.history == "previous")
    if lookup and lookup.before:
        anchors = lookup.stated_history(rerank_input, ops, effective_filter, direct, anchors)
    property_pair = []
    answers, withdrawn = {}, {}
    if personal and not (roles or chronological_window or cosine_ranked or working or prospective):
        if property_request and not (anchors or previous_value):
            anchors = property_pair = named_property(ops, rerank_input, effective_filter, property_request)
        elif not lookup:
            answers, withdrawn = event_answers(ops, rerank_input, effective_filter, query)
    paired = previous_value or bool(property_pair)
    boundary = None
    rerank_skipped: str | None = None
    if not (
        chronological_window
        or ops.adapters.reranker is None
        or (relevance_order and ops.adapters.reranker.name == "local-similarity")
    ):
        try:
            reranked = _rerank_seating_bridges(
                ops.adapters.reranker, rerank_query, rerank_input,
                k=len(rerank_input) if anchors or answers else k, bridge_after=bridge_after,
            )
        except PermissionError:
            raise
        except (ValueError, OSError) as exc:
            # An optional refinement stage: a stalled or refused reranker keeps the
            # fused order instead of failing the read. The type only, never the message.
            rerank_skipped = type(exc).__name__
    reranked_neural_signal = neural_rerank_margin_signal(reranked)
    # Bounded iterative facet & residual coverage expansion when multi-facet / aggregation queries
    # miss an explicit facet or distinct session in the initial single-shot ranking.
    # Task clauses of a whole prompt whose questions ran on their own are not facets to cover.
    whole_prompt_run = recap is not None or effective_filter.get("_focus_query") == "whole"
    query_facets = [] if whole_prompt_run else _extract_query_facets(query)
    counting = window is None and not semantic and not passage_mode and _ENUMERATION_CUE_RE.search(query)
    coverage = _FacetCoverage(query_facets, count_query=query if counting else "") if query_facets else None
    if coverage and reranked:
        existing_ids = {(h.kind, h.id) for h in reranked}
        raw_query_tokens = [tok for tok in tokenize(query) if len(tok) > 2]
        facet_base_filt = (
            effective_filter
            if include_operational
            else {**effective_filter, "_exclude_operational_evidence": True}
        )
        use_dense_facet = (
            semantic_sources
            and not passage_mode
            and window is None
        )
        for i, f_terms in enumerate(query_facets):
            if f_terms == {"user_self"}:
                continue
            if not any(i in coverage.match(h.text)[1] for h in reranked[:max(k, 10)]):
                raw_facet_tokens = [
                    tok for tok in raw_query_tokens
                    if normalise_query_term(tok) in f_terms
                ]
                facet_q = " ".join(dict.fromkeys(raw_facet_tokens)) or " ".join(sorted(f_terms))
                extra_f: list[Hit] = list(
                    ops.lexical_search(facet_q, max(k, 8), {**facet_base_filt, "query_mode": "passages"})
                )
                if use_dense_facet:
                    try:
                        extra_f.extend(ops.vector_search(facet_q, max(k, 8), facet_base_filt))
                    except (ValueError, OSError, TimeoutError):
                        pass
                if not include_operational:
                    extra_f = _relevant_memory_hits(extra_f, False)
                for eh in extra_f:
                    if (
                        eh.tenant_id == tenant_id
                        and eh.branch == branch
                        and (eh.kind, eh.id) not in existing_ids
                        and eh.trust_tier <= max_trust
                        and eh.sensitivity <= max_sensitivity
                        and (include_quarantined or not eh.metadata.get("quarantine_reason"))
                    ):
                        reranked.append(eh)
                        existing_ids.add((eh.kind, eh.id))
                        break
    if coverage:
        reranked = coverage.diversify(reranked, k=max(k, 5))
    # Spread multi-session aggregation & broad temporal sequence candidates across calendar buckets
    # while pinning the top-2 relevance hits (or top-1 per covered facet) so precision is preserved.
    temporal_spread_explain: dict[str, Any] | None = None
    wants_temporal_spread = bool(
        window is None
        and len(reranked) > 5
        and re.search(
            r"\b(?:how\s+many|how\s+much\s+total|all\s+the|every\s+time|most\s+recently|in\s+the\s+past|over\s+the\s+past)\b",
            query,
            re.I,
        )
    )
    if wants_temporal_spread:
        times_for_spread = _resolve_candidate_times(ops, reranked, tenant_id, branch)
        enriched_for_spread = [
            replace(h, metadata={**h.metadata, "_candidate_created_at": times_for_spread[h.id].isoformat()})
            if h.id in times_for_spread and "_candidate_created_at" not in h.metadata and "created_at" not in h.metadata
            else h
            for h in reranked
        ]
        reranked, temporal_spread_explain = _spread_sessions(enriched_for_spread, coverage, k)
    if chronological_window:
        # "First/last said" is an ordering constraint on source timestamps,
        # not a relevance hint that a learned or schema reranker may replace.
        schema_fast_path = {"applied": False, "reason": "explicit_temporal_order", "boosted_hit_ids": []}
    elif window is not None:
        schema_fast_path = {"applied": False, "reason": "time_window_route", "boosted_hit_ids": []}
        # Fusion replaces relevance scores with ranks, and a cross-encoder can
        # replace those again. Restore the temporal preference on either path.
        adjusted_win: list[Hit] = []
        for hit in reranked:
            if (mixed_temporal_fusion or hit.metadata.get("reranker")) and "temporal_proximity" in hit.metadata:
                prox = float(hit.metadata.get("temporal_proximity", 0.5))
                if hit.metadata.get("temporal_fallback"):
                    adj_score = float(hit.score or 0.0) * (0.65 + 0.35 * prox)
                else:
                    adj_score = float(hit.score or 0.0) * 1.35
                    if hit.metadata.get("reranker"):
                        adj_score = max(adj_score, 0.01)
                adjusted_win.append(replace(hit, score=adj_score))
            else:
                adjusted_win.append(hit)
        reranked = adjusted_win
        # Prefer an in-window source over a newer fallback at equal relevance.
        asked_speaker = (window_explain or {}).get("speaker")
        def speaker_priority(hit: Hit) -> int:
            actor = hit.metadata.get("actor")
            return int(actor != asked_speaker) if asked_speaker else int(actor == "tool")

        fallback_start_ts = window.start.astimezone(timezone.utc).timestamp()

        def _window_start_ts(hit: Hit) -> float:
            tm = hit.metadata.get("temporal_match")
            if isinstance(tm, Mapping) and tm.get("start"):
                parsed = optional_dt(tm["start"])
                if parsed is not None:
                    return parsed.timestamp()
            return fallback_start_ts

        reranked.sort(key=lambda hit: (
            speaker_priority(hit), -hit.score, bool(hit.metadata.get("temporal_fallback")),
            -_window_start_ts(hit),
        ))
    else:
        reranked, schema_fast_path = schema_fast_path_rerank(query, reranked, policy)
    reranked = drop_session_digests_with_sources(attributed(reranked))
    workspace_affinity: dict[str, Any] | None = None
    # Not on an embeddings-only index: its cosine order and score scale are final.
    if workspace_scope and window is None and not chronological_window and not cosine_ranked:
        reranked, workspace_affinity = _boost_same_workspace(
            ops, reranked, workspace_scope, tenant_id=tenant_id, branch=branch, width=max(k * 2, policy.rerank_width)
        )
    if semantic:
        diversified = _cap_fact_hits(reranked, slots=max(1, k // 4))[:k]
    elif window is not None or passage_mode or source_ranked is not None or semantic_fusion:
        diversified = reranked[:k]
    else:
        is_provider_backed = (
            semantic_sources
            or (
                ops.adapters.reranker is not None
                and ops.adapters.reranker.name != "local-similarity"
            )
        )
        with normalized_mmr_context(is_provider_backed):
            if accepts_keywords(ops._mmr, "filt"):
                diversified = ops._mmr(hash_query, reranked, k=max(k, 1), filt=effective_filter)
            else:
                diversified = ops._mmr(hash_query, reranked, k=max(k, 1))
        if coverage and len(reranked) > len(diversified):
            div_ids = {(h.kind, h.id) for h in diversified}
            diversified = coverage.diversify(
                diversified + [h for h in reranked if (h.kind, h.id) not in div_ids],
                k=max(k, 1),
            )[:k]
    # Keep a direct statement in contention even when a general-purpose
    # reranker or diversity penalty favors the literal, outdated wording.
    if answers and diversified and diversified[0].kind == "evidence" and diversified[0].id in answers:
        anchors = [answers[diversified[0].id]]
    if anchors and not chronological_window and not working and not prospective:
        by_id = {h.id: h for h in reranked if h.kind == "evidence" and h.id in anchors}
        present = {h.id for h in diversified}
        # Resolve the two people and their respective locations together,
        # even if only one row will fit. Keep MMR at the requested width.
        pinned = anchors if roles or paired else anchors[:k]
        for cid in pinned:
            if cid in by_id and cid not in present:
                if (roles or paired) and len(diversified) < len(pinned):
                    diversified.append(by_id[cid])
                    continue
                for i in range(len(diversified) - 1, -1, -1):
                    hit = diversified[i]
                    if hit.id not in pinned and not hit.metadata.get("required"):
                        diversified[i] = by_id[cid]
                        break
    pre_activation_neural_signal = neural_rerank_margin_signal(diversified)
    activated = (
        diversified if relevance_order else ops._apply_standing_scores(
            apply_activation_scores(diversified, policy, now=retrieval_instant)
        )
    )
    # Retrieval exposes a relevance ranking. U-curve layout is a presentation
    # decision for a reader prompt and must not move rank 2 to the last slot.
    ordered = activated
    if chronological_window or window is not None:
        schema_fast_path_final = dict(schema_fast_path)
    else:
        ordered, schema_fast_path_final = schema_fast_path_rerank(query, ordered, policy)
    schema_fast_path = ops._merge_schema_fast_path_reports(schema_fast_path, schema_fast_path_final)
    ordered, workspace_retrieval_advisory = apply_workspace_retrieval_advisory(
        ordered,
        filt,
        tenant_id=tenant_id,
        branch=branch,
        policy=policy,
    )
    if window_explain and window_explain.get("order"):
        temporal_positions = {(hit.kind, hit.id): index for index, hit in enumerate(window_hits)}
        ordered.sort(key=lambda hit: temporal_positions.get((hit.kind, hit.id), 999))
        if workspace_retrieval_advisory.get("status") == "applied":
            workspace_retrieval_advisory["used_for_ranking"] = False
            workspace_retrieval_advisory["ranking_preserved"] = "explicit_temporal_order"
    elif chronological_order:
        # Only reorder genuinely relevant candidates; if explicit facets were extracted, keep at least
        # enough depth to cover all facet matches without pulling low-score distractors ahead of hits.
        top_rel_score = max((float(h.score or 0.0) for h in ordered), default=0.0)
        high_rel_prefix = 0
        for h in ordered[:8]:
            if top_rel_score > 0.0 and float(h.score or 0.0) >= top_rel_score * 0.55:
                high_rel_prefix += 1
            else:
                break
        top_k_count = max(5, high_rel_prefix) if query_facets else min(5, max(2, high_rel_prefix)) if top_rel_score > 0 else 5
        top_slice = ordered[:top_k_count]
        # Assertions and working items have their own ids. Date those by the evidence they cite.
        times = _resolve_candidate_times(ops, top_slice, tenant_id, branch)
        undated = datetime.min.replace(tzinfo=timezone.utc)

        def _get_hit_time(hit: Hit) -> datetime:
            if window is None or window.axis != "source":
                if interval := _event_time_interval(hit):
                    return interval[0]
                if anchors := _hit_temporal_anchor_dates(hit):
                    return datetime.combine(anchors[0], datetime.min.time(), tzinfo=timezone.utc)
            return times.get(hit.id, undated)

        # Stable sorting keeps the more relevant hit first at equal times.
        ordered[:top_k_count] = sorted(top_slice, key=_get_hit_time, reverse=chronological_order == "latest_first")
        if workspace_retrieval_advisory.get("status") == "applied":
            workspace_retrieval_advisory["used_for_ranking"] = False
            workspace_retrieval_advisory["ranking_preserved"] = "explicit_temporal_order"
    # Questions about a past time or an explicit first/last order want the old statement.
    if window is None and not chronological_order and historical_time is None:
        # An unrelated supersession can add a row. Rank a complete role pair
        # before cutting back to the requested width.
        # One historical source can have several live successors. Keep it
        # until the requested point in time has been restored below.
        ordered = _lift_current_over_superseded(ops, ordered, effective_filter, None if anchors else k)
        if lookup:
            direct.update(lookup.verified((h for h in ordered if h.id not in direct), ops, effective_filter))
        if roles:
            ordered = rank_role(ordered, roles, k, query)
        elif paired:
            pair = {h.id: h for h in ordered if h.kind == "evidence" and h.id in anchors
                    and not h.metadata.get("contested")}
            if pair and len(pair) == len(anchors):
                # The current value often has the entire lexical score. Use
                # that rank for the answer it led us to, keeping both scores.
                scores = sorted((h.score for h in pair.values()), reverse=True)
                selected = [replace(pair[cid], score=score) for cid, score in zip(anchors, scores, strict=True)]
                boundary = selected[-1]
                ordered = selected + [h for h in ordered if h.id not in pair]
        elif lookup and lookup.history and anchors:
            # Current-state lifting still supplies supersession and conflict
            # labels. Restore the requested historical source before truncation.
            ordered.sort(key=lambda h: h.id != anchors[0])
        else:
            ordered = _order_restated_statements(ops, ordered, effective_filter, query, direct, lookup)
            if withdrawn:
                ordered = [replace(h, metadata={**h.metadata, "earlier_statement_of": [withdrawn[h.id]]})
                           if h.kind == "evidence" and h.id in withdrawn else h for h in ordered]
            preferred = direct
            if answers and ordered and ordered[0].kind == "evidence" and (answer := answers.get(ordered[0].id)):
                preferred = (answer,)
            if preferred:
                def priority(h):
                    if (h.kind == "evidence" and h.id in preferred and not h.metadata.get("contested")
                            and not h.metadata.get("superseded_by") and not h.metadata.get("earlier_statement_of")):
                        # Several answers can coexist. Only a single-valued
                        # relationship gives one statement priority over its peers.
                        return int(bool(lookup and lookup.single and anchors) and h.id != anchors[0])
                    return 2

                ordered.sort(key=priority)
        # A return to an earlier value can use exactly the same words.
        # Keep the occurrence selected by the timeline, not the first lexical match.
        if diversify_learning and lookup and lookup.single and direct:
            ordered = _distinct_learning_turns(ordered, lambda group: source_scope(group, False))
        # Context needs both citations. Search still returns at most k hits.
        include_pair = property_pair and boundary and effective_filter.get("_include_property_source")
        ordered = ordered[:max(2, k) if include_pair else k]
        if effective_filter.get("user_id") and _CURRENCY_QUESTION_RE.search(query) and not _HISTORY_INTENT.search(query):
            holding, siblings = _dated_setting(
                ops, effective_filter["user_id"], query, ordered, retrieval_instant.astimezone(query_zone),
            )
            if holding and siblings and holding[0].trust_tier <= ordered[0].trust_tier:
                # A later import need not be a later effective date. Keep history and unrelated hits.
                current = holding[0]
                older = {h.id: h for h in siblings}
                ordered = [
                    replace(current, score=max(current.score, ordered[0].score)),
                    *(older.get(h.id, h) if h.kind == "evidence" else h
                      for h in ordered if (h.kind, h.id) != (current.kind, current.id)),
                ]
    ordered = attributed(ordered)
    priority_sub_budget = 0
    priority_tokens_used = 0
    priority_items_retained = 0
    if working_requested and working or prospective:
        priority_in_working = [
            # Due reminders, oldest first; the cap bounds flooding (agent-surface:2 must keep required rows).
            *sorted((hit for hit in prospective if hit.kind == "intention"),
                    key=lambda hit: str(hit.metadata.get("due_at", "")))[:3],
            *[hit for hit in working if _is_priority_working(hit)],
        ]
        if priority_in_working:
            ordered = [*priority_in_working, *[hit for hit in ordered if not _is_priority_working(hit)]]
    observation_dedup_report: dict[str, Any] | None = None
    has_synthesized_layer = any(
        h.kind in {"observation", "knowledge_page"}
        or h.metadata.get("memory_type") in {"observation", "knowledge_page"}
        for h in ordered
    )
    ordered = _collapse_identical_projections(ordered)
    # Support is judged on full hit text, so trimming for the budget cannot flip abstention.
    pretrim_text = {(h.kind, h.id): h.text for h in ordered}
    if (working_requested or prospective) and any(_is_priority_working(hit) for hit in ordered):
        priority_candidates = [hit for hit in ordered if _is_priority_working(hit)]
        general_candidates = [hit for hit in ordered if not _is_priority_working(hit)]
        reserved_sub_budget = max(1, int(PRIORITY_WORKING_SUB_BUDGET_FRACTION * token_budget))
        first_priority_cost = approx_tokens(priority_candidates[0].text)
        if first_priority_cost <= token_budget and reserved_sub_budget < first_priority_cost <= max(1, int(0.50 * token_budget)):
            reserved_sub_budget = first_priority_cost
        priority_sub_budget = reserved_sub_budget
        kept_priority, used_priority = ops._fit_budget(priority_candidates, reserved_sub_budget)
        remaining_budget = max(0, token_budget - used_priority)
        kept_general, used_general = _fit_budget_packed(
            ops, general_candidates, remaining_budget, query=query,
            cap_oversized=TOKEN_BUDGET_FILTER_KEY in effective_filter,
        )
        leftover_budget = max(0, remaining_budget - used_general)
        if leftover_budget > 0:
            kept_priority_set = {id(h) for h in kept_priority}
            unfitted_priority = [h for h in priority_candidates if id(h) not in kept_priority_set]
            if unfitted_priority:
                extra_priority, used_extra = _fit_budget_packed(ops, unfitted_priority, leftover_budget, query=query)
                kept_priority.extend(extra_priority)
                used_priority += used_extra
        priority_tokens_used = used_priority
        kept_all_ids = {id(h) for h in kept_priority} | {id(h) for h in kept_general}
        budgeted = [hit for hit in ordered if id(hit) in kept_all_ids]
        used = sum(approx_tokens(hit.text) for hit in budgeted)
        priority_items_retained = len(kept_priority)
    elif has_synthesized_layer or effective_filter.get("observation_preferred_dedup"):
        exp_budget = int(effective_filter.get("source_expansion_budget_tokens", max(0, token_budget // 3)))
        fact_budget = max(1, token_budget - exp_budget)
        deduped_hits, observation_dedup_report = deduplicate_observation_preferred(
            ordered,
            fact_budget_tokens=fact_budget,
            source_expansion_budget_tokens=exp_budget,
            query=query,
        )
        budgeted, used = _fit_budget_packed(
            ops, deduped_hits, token_budget, query=query,
            cap_oversized=TOKEN_BUDGET_FILTER_KEY in effective_filter,
        )
    else:
        budgeted, used = _fit_budget_packed(
            ops, ordered, token_budget, query=query,
            cap_oversized=TOKEN_BUDGET_FILTER_KEY in effective_filter,
        )
    # Shadow here; the cut itself waits for the abstention decision below, made on every hit.
    cliff_kept, score_cliff = _score_cliff(
        budgeted, policy.relative_score_cutoff,
        "linked_property" if property_pair else "deep" if deep else "passage_mode" if passage_mode else "time_window" if window is not None
        else "chronological_order" if chronological_order else "facet_expansion" if query_facets
        else "temporal_bucket_spread" if temporal_spread_explain else None,
    )
    cliff_keys = {(hit.kind, hit.id) for hit in cliff_kept}
    enumeration = None
    if counting and diversified:
        enumeration = _enumeration_rows(
            coverage or _FacetCoverage([], count_query=query), budgeted, reranked,
            0.55 * float(diversified[-1].score or 0.0), max(0, token_budget - used),
        )
    if (query.lower().startswith("how ") and _is_default_local_adapters(ops.adapters)
            and not chronological_order and not (window_explain or {}).get("order")
            and workspace_retrieval_advisory.get("status") != "applied"):
        _rank_quantified_self_reports(window_support_query(window) if window else query, budgeted)
    dialogue = None
    if exchange and len(budgeted) > 1 and _native_evidence_reader(ops):
        dialogue = _dialogue_rows(ops, tenant_id, branch, (h.id for h in budgeted if h.kind == "evidence"))
    used = _attach_paired_turns(
        ops, budgeted, tenant_id=tenant_id, branch=branch, filt=effective_filter, rows=dialogue,
        policy=policy, budget=token_budget, used=used, query=query,
    )
    budgeted = ops._mark_retrieved_text_as_data(budgeted)
    _stamp_hit_origin(ops, budgeted, tenant_id=tenant_id, branch=branch)
    if working_requested:
        working_explain["selected_count"] = sum(
            1 for hit in budgeted if hit.metadata.get("memory_type") == "working"
        )
        working_explain["collapsed_count"] = collapsed_turns
        if priority_sub_budget > 0:
            working_explain["priority_token_sub_budget"] = priority_sub_budget
            working_explain["priority_tokens_used"] = priority_tokens_used
            working_explain["priority_items_retained"] = priority_items_retained
    read_marks = (
        {"assertions": 0, "evidence": 0}
        if not record_access
        else ops._record_retrieval_access(
            [hit for hit in budgeted if (hit.kind, hit.id) in cliff_keys] if score_cliff["applied"] else budgeted
        )
    )
    # A graph-ranked answer is supported by the facts that linked it to the question as well
    # as by its own words, and a time-span question by the span itself.
    graph_explain = passage_graph_explain or {}
    linked_facts = [
        " ".join(fact)
        for fact in [*graph_explain.get("linked_facts", []), *(graph_explain.get("second_hop") or {}).get("linked_facts", [])]
    ]
    use_stripped_window_query = (
        window is not None and (window_explain or {}).get("fallback") != "soft_temporal_proximity"
    )
    support_hits = [
        h if (original := pretrim_text.get((h.kind, h.id), h.text)) == h.text else replace(h, text=original)
        for h in budgeted
    ]
    support_truncated = any(s is not h for s, h in zip(support_hits, budgeted))
    # Private conversation keys only belong on the temporary grounding copies.
    if dialogue:
        for i, hit in enumerate(support_hits):
            row = dialogue.get(hit.id)
            privacy = hit.metadata.get("privacy")
            if (hit.kind == "evidence" and row and row.session_id and not row.erased and not row.retired_at
                    and (privacy is None or isinstance(privacy, Mapping)
                         and not (privacy.get("redacted") or privacy.get("redacted_record")))):
                support_hits[i] = hit.with_metadata({
                    **hit.metadata, "user_id": row.user_id, "session_id": row.session_id,
                    "workspace": (row.metadata or {}).get("workspace"),
                })
    # A stored copy of this question can be returned but cannot support its own answer.
    excluded_support = set()
    if not _history_request(query.lower()):
        query_words = None
        for h in support_hits:
            # An instruction in a skill or document is content, not a copy of the ask.
            if (h.kind != "evidence" or (h.metadata.get("memory_role") != "conversational_request"
                    and h.metadata.get("source_type") not in TURN_SOURCE_TYPES)
                    or not is_conversational_request(h.text, h.metadata)):
                continue
            if query_words is None:
                query_words = _words(query)
            words = _words(h.text)
            if words and len(words & query_words) / len(words | query_words) >= 0.75:
                excluded_support.add((h.kind, h.id))
    echo_count = len(excluded_support)
    nonanswers = None
    if lookup:
        unsupported, nonanswers = lookup.nonanswers(support_hits, query, direct, ops, effective_filter, anchors)
        excluded_support.update((h.kind, h.id) for h in support_hits if h.id in unsupported)
    answer_hits = budgeted
    if withdrawn:
        excluded_support.update(("evidence", cid) for cid in withdrawn)
    if excluded_support:
        support_hits = [h for h in support_hits if (h.kind, h.id) not in excluded_support]
        answer_hits = [h for h in budgeted if (h.kind, h.id) not in excluded_support]
    # A two-source answer needs its supporting statement even at a limit of one.
    pair_answered = bool(boundary and support_hits and support_hits[0].id == anchors[0])
    if pair_answered:
        if property_pair:
            # Ground this answer only against its two verified statements.
            support_hits, linked_facts = support_hits[:1], [boundary.text]
        elif not any(h.id == boundary.id for h in support_hits):
            support_hits.insert(1, boundary)
    support_report = query_support(
        window_support_query(window) if use_stripped_window_query else query, support_hits, linked_facts
    )
    if (window_explain or {}).get("span_unanswered"):
        # Said on another day: returned, but asserted only when no in-window hit
        # actually answers the query AND the fallback memory itself names the span.
        fallback_only_hits = [hit for hit in support_hits if hit.metadata.get("temporal_fallback")]
        in_window_hits = [hit for hit in support_hits if not hit.metadata.get("temporal_fallback")]
        in_window_answered = bool(in_window_hits) and (
            query_support(window_support_query(window), in_window_hits, linked_facts)["score"]
            >= QUERY_SUPPORT_THRESHOLD
        )
        if not in_window_answered:
            if fallback_only_hits or support_report["score"] >= QUERY_SUPPORT_THRESHOLD:
                support_report = min(
                    support_report,
                    query_support(window.label, fallback_only_hits),
                    key=lambda report: report["score"],
                )
    if recap and window is None:
        _ground_recap(query, recap, support_hits, support_report)
    support_report["evaluated_on"] = "untrimmed_hit_text"
    support_report["truncated"] = support_truncated
    if nonanswers:
        support_report["nonanswer_ids"] = sorted(nonanswers)
    support_score = support_report["score"]
    neural_signal = neural_rerank_margin_signal(budgeted)
    nonfinite_rerank = bool(
        neural_signal["has_nonfinite"]
        or reranked_neural_signal["has_nonfinite"]
        or pre_activation_neural_signal["has_nonfinite"]
    )
    span_unanswered = bool((window_explain or {}).get("span_unanswered"))
    has_temporal_fallback_hits = any(
        hit.metadata.get("temporal_fallback") for hit in budgeted
    )
    if cosine_ranked:
        # Found by meaning: a best cosine at or above the index's floor supports the answer
        # whenever no explicit proper-noun, number, compound-noun, or focal anchor is missing.
        top_score = float(graph_explain.get("top_score") or 0.0)
        floor = float(getattr(passage_graph, "support_floor", 1.0))
        anchor_ok = bool(support_report.get("anchor_grounding", {}).get("satisfied", True))
        semantic_supported = (top_score >= floor) and anchor_ok and not nonfinite_rerank
        support_report["semantic"] = {
            "top_score": top_score,
            "floor": floor,
            "supported": semantic_supported,
            "anchor_ok": anchor_ok,
        }
        if semantic_supported:
            support_score = max(support_score, min(1.0, max(top_score, QUERY_SUPPORT_THRESHOLD)))
    elif budgeted and (not span_unanswered or not has_temporal_fallback_hits) and not nonfinite_rerank:
        # Live dense / cross-encoder semantic support rescue for paraphrase queries when
        # no passage_graph cosine index is configured and anchor grounding holds (or only
        # syntactic date_entity_co_support NLI ambiguity occurred with strong logit >= 3.0).
        anchor_grounding = support_report.get("anchor_grounding") or {}
        anchor_ok = bool(anchor_grounding.get("satisfied", True)) and not span_unanswered
        syntactic_nli_only = (
            not anchor_grounding.get("satisfied", True)
            and not (span_unanswered and has_temporal_fallback_hits)
            and not anchor_grounding.get("missing_proper")
            and not anchor_grounding.get("missing_compounds")
            and (
                not anchor_grounding.get("missing_focal")
                or bool(support_report.get("syntactic_nli_focal_isomorphic", False))
            )
            and not anchor_grounding.get("missing_locatives")
            and not anchor_grounding.get("missing_conjunctions")
            and (
                anchor_grounding.get("missing_arguments") == ["date_entity_co_support"]
                or (
                    not anchor_grounding.get("missing_arguments")
                    and bool(support_report.get("syntactic_nli_focal_isomorphic", False))
                )
            )
            and bool(support_report.get("date_specs_matched", True))
            and bool(support_report.get("syntactic_nli_eligible", False))
        )
        if (anchor_ok or syntactic_nli_only) and support_score < QUERY_SUPPORT_THRESHOLD:
            sem_source: str | None = None
            sem_top = 0.0
            sem_floor = 0.0
            # 1. Cross-encoder logit / probability rescue (calibrated margin)
            ce_logits: list[float] = []
            ce_sims: list[float] = []
            for h in answer_hits:
                val_ce = resolve_neural_rerank_logit(h.metadata, hit_score=h.score)
                if val_ce is not None:
                    ce_logits.append(val_ce)
            if ce_logits:
                top_logit = max(ce_logits[:3])
                tail_logit = ce_logits[4] if len(ce_logits) >= 5 else (min(ce_logits) if len(ce_logits) >= 2 else 0.0)
                if anchor_ok and (
                    top_logit >= 3.0 or (top_logit >= 2.0 and (len(ce_logits) < 5 or top_logit - tail_logit >= 1.5))
                ):
                    sem_source = "cross_encoder_logit"
                    sem_top = top_logit
                    sem_floor = 2.0
                elif syntactic_nli_only and top_logit >= 3.0:
                    pv_rows = [
                        {
                            "cid": h.id,
                            "actor": (h.metadata or {}).get("actor") or "user",
                            "content": h.text,
                            "created_at": (h.metadata or {}).get("created_at"),
                        }
                        for h in answer_hits[:5]
                    ]
                    if PremiseConsistencyVerifier().verify(query, evidence_rows=pv_rows).is_consistent:
                        sem_source = "cross_encoder_logit"
                        sem_top = top_logit
                        sem_floor = 3.0
            elif anchor_ok:
                for h in answer_hits[:3]:
                    if not is_neural_rerank_metadata(h.metadata):
                        continue
                    if str((h.metadata or {}).get("rerank_score_kind") or "similarity").strip().lower() == "logit":
                        continue
                    sim_ce = h.metadata.get("rerank_score")
                    if isinstance(sim_ce, (int, float)) and not isinstance(sim_ce, bool):
                        val_sim = float(sim_ce)
                        if math.isfinite(val_sim):
                            ce_sims.append(val_sim)
                if ce_sims and max(ce_sims) >= 0.85:
                    sem_source = "cross_encoder_similarity"
                    sem_top = max(ce_sims)
                    sem_floor = 0.85
            # 2. Non-hashing dense cosine rescue (with background margin when >= 3 hits)
            if (
                anchor_ok
                and sem_source is None
                and not ce_logits
                and not ce_sims
                and not any(is_neural_rerank_metadata(h.metadata) for h in answer_hits)
            ):
                merged_cosines: dict[tuple[str, str], float] = dict(dense_cosines)
                for h in answer_hits:
                    key_h = (h.kind, h.id)
                    if key_h in merged_cosines:
                        continue
                    ds = (h.metadata or {}).get("dense_score")
                    if isinstance(ds, (int, float)) and not isinstance(ds, bool):
                        ds_val = float(ds)
                        if math.isfinite(ds_val):
                            merged_cosines[key_h] = ds_val
                if merged_cosines:
                    top_dense_scores = [
                        merged_cosines[(h.kind, h.id)]
                        for h in answer_hits[:3]
                        if (h.kind, h.id) in merged_cosines
                    ]
                    if top_dense_scores:
                        best_cos = max(top_dense_scores)
                        all_cos = sorted(merged_cosines.values())
                        med_cos = all_cos[len(all_cos) // 2]
                        cos_floor = dense_floor(dense_bg, 0.65)
                        if best_cos >= cos_floor and (len(all_cos) < 3 or best_cos - med_cos >= 0.10):
                            sem_source = "dense_cosine"
                            sem_top = best_cos
                            sem_floor = cos_floor
            if sem_source is not None:
                support_report["semantic"] = {
                    "source": sem_source,
                    "top_score": sem_top,
                    "floor": sem_floor,
                    "supported": True,
                    "anchor_ok": anchor_ok,
                }
                support_score = max(support_score, QUERY_SUPPORT_THRESHOLD)
    if (lookup and support_score < QUERY_SUPPORT_THRESHOLD and not nonfinite_rerank
            and _is_default_local_adapters(ops.adapters)
            and (not previous_value or pair_answered) and not support_truncated and support_hits
            and support_report.get("anchor_grounding", {}).get("satisfied")
            and support_report.get("date_specs_matched")):
        first = support_hits[0]
        if (first.kind == "evidence" and first.id in direct and first.text == direct[first.id].content
                and not first.metadata.get("contested")
                and (lookup.history or not (first.metadata.get("superseded_by") or first.metadata.get("earlier_statement_of")))
                and lookup.named_answer(query, first.text, boundary.text if pair_answered and len(anchors) == 2 else "")):
            # A direct statement may have been added after lexical search or
            # scored against the literal question. Score only a zero-overlap
            # local packet against the verified relation's own vocabulary.
            if answer_hits[0] is budgeted[0] and not any(h.score for h in answer_hits):
                score = lexical_score(lookup.terms, first.text)
                budgeted[0] = answer_hits[0] = replace(budgeted[0], score=score)
            support_report["direct_statement"] = {"relation": lookup.relation, "source": first.id}
            support_score = QUERY_SUPPORT_THRESHOLD
    insufficient_support = support_score < QUERY_SUPPORT_THRESHOLD
    if paired:
        support_report["property_sources" if property_pair else "history_sources"] = anchors if pair_answered else []
        insufficient_support |= not pair_answered
    # The workspace boost orders hits; confidence is judged on their own scores, best first.
    boosted_ids = set((workspace_affinity or {}).get("boosted_ids", ()))
    confidence = ops._confidence(
        query,
        sorted(
            (replace(h, score=h.score / WORKSPACE_AFFINITY_FACTOR) if h.id in boosted_ids else h for h in answer_hits),
            key=lambda h: -h.score,
        ) if boosted_ids else answer_hits,
        support_score=support_score,
    )
    # Removing an echo can bring a different neural score into the five-hit margin.
    answer_signal = neural_rerank_margin_signal(answer_hits) if excluded_support else neural_signal
    isotonic = None
    if answer_signal["has_neural"] and hasattr(ops, "_isotonic_for"):
        isotonic = ops._isotonic_for(tenant_id, "fact")
    confidence, neural_cal_info = apply_neural_margin(answer_signal, confidence, isotonic)
    confidence, reason, note, decision = _retrieval_decision(
        ops, tenant_id, budgeted, policy, confidence, support_report,
        insufficient_support=insufficient_support, nonfinite_rerank=nonfinite_rerank or answer_signal["has_nonfinite"],
    )
    abstained = reason is not None
    if score_cliff["applied"] and abstained:
        score_cliff.update(applied=False, skipped="abstained")  # an abstention shows every hit it weighed
    elif score_cliff["applied"]:
        used -= sum(
            approx_tokens(hit.text) + approx_tokens(str((hit.metadata.get("paired_turn") or {}).get("text") or ""))
            for hit in budgeted if (hit.kind, hit.id) not in cliff_keys
        )
        budgeted = [hit for hit in budgeted if (hit.kind, hit.id) in cliff_keys]
    dense_key, lexical_key, graph_key = ops.retrieval_explain_channel_keys
    channels = {
        dense_key: len(dense),
        lexical_key: len(lexical),
        graph_key: len(graph),
    }
    if prospective_requested:
        channels[PROSPECTIVE_MEMORY_CHANNEL] = len(prospective)
    if working_requested:
        channels[WORKING_MEMORY_CHANNEL] = len(working)
    confidence_explain = decision["confidence"]
    confidence_explain["query_echo_excluded"] = echo_count
    if neural_signal["has_neural"]:
        confidence_explain["neural_margin"] = neural_cal_info
    explain = {
        "channels": channels,
        "rrf_k": policy.rrf_k,
        "mmr_lambda": policy.mmr_lambda,
        "activation": activation_explain(budgeted, policy),
        **decision,
        "schema_fast_path": schema_fast_path,
        "workspace_broadcast": workspace_broadcast,
        "workspace_retrieval_advisory": workspace_retrieval_advisory,
        "read_marks": read_marks,
    }
    if prospective_requested or working_requested:
        explain["routes"] = [
            {"channel": dense_key, "count": len(dense), "requested": True},
            {"channel": lexical_key, "count": len(lexical), "requested": True},
            {"channel": graph_key, "count": len(graph), "requested": True},
            {
                "channel": PROSPECTIVE_MEMORY_CHANNEL,
                "count": len(prospective),
                "requested": prospective_requested,
            },
            {
                "channel": WORKING_MEMORY_CHANNEL,
                "count": len(working),
                "requested": working_requested,
            },
        ]
    if working_requested:
        explain["working_memory"] = working_explain
    if passage_mode:
        explain["query_mode"] = "passages"
    if source_ranked is not None:
        explain["source_only_local_fallback"] = {
            "applied": True,
            "ranker": "bridge_interleave" if bridge_report and bridge_report["applied"] else "scoped_bm25",
            "score_scale": "reciprocal_rank" if bridge_report and bridge_report["applied"] else "bm25",
            "candidate_width": width, "candidate_count": len(source_ranked),
        }
    elif semantic_fusion:
        explain["source_only_local_fallback"] = {
            "applied": True, "ranker": "rrf_dense_bm25", "score_scale": "reciprocal_rank",
            "candidate_width": width, "candidate_count": len(ranked_routes[1]),
        }
    if bridge_report is not None:
        explain["bridge_expansion"] = bridge_report
    if rerank_skipped is not None:
        explain["rerank"] = {"skipped": rerank_skipped}
    if restated_facts:
        explain["fact_restatements_collapsed"] = restated_facts
    if relevance_order:
        explain["activation"] = {"applied": False, "reason": "passage_relevance_order"}
        explain["candidate_width"] = width
    if passage_graph_explain is not None:
        explain["passage_graph"] = passage_graph_explain
    if window_explain is not None:
        explain["time_window"] = window_explain
    if temporal_spread_explain is not None:
        explain["temporal_bucket_spread"] = temporal_spread_explain
    if observation_dedup_report is not None:
        explain["observation_dedup"] = observation_dedup_report
    explain["score_cliff"] = score_cliff
    if direct or roles:
        explain["owner_statements"] = [h.id for h in budgeted if h.kind == "evidence" and h.id in (direct or anchors)]
    if workspace_affinity is not None:
        explain["workspace_affinity"] = workspace_affinity
    if enumeration is not None:
        explain["enumeration"] = enumeration
    result = RetrievalResult(
        query=query,
        hits=budgeted,
        confidence=confidence,
        abstained=abstained,
        uncertainty_note=note,
        token_budget=token_budget,
        used_tokens=used,
        explain=explain,
    )
    if cache_key is not None:
        stored = (rerank_skipped is None and result_key() == cache_key
                  and _result_cache_put(cache_key, result, cache_epoch))
        result.explain[_RESULT_CACHE_EXPLAIN_KEY] = _result_cache_explain(hit=False, stored=stored)
    return result

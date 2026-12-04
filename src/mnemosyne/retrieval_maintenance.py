"""Repair missing source and projection vectors outside the interactive retrieval deadline."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import math
import secrets
from typing import Any
from urllib.error import HTTPError, URLError

from mnemosyne.access_policy import (
    VECTOR_PARTITION_PUBLIC, may_embed_item, may_read_item, vector_partition_for_item,
)
from mnemosyne.assertion_semantics import assertion_object_key, assertion_predicate_key
from mnemosyne.models import OPERATIONAL_SOURCE_TYPES, Assertion, parse_dt
from mnemosyne.passages import segment_spans
from mnemosyne.retrieval import (
    HashingEmbeddingProvider, embedding_space_id, embeddings_writable, evidence_current_for_context,
    is_hashing_embedding_provider, pinned_embedding_space, projection_sources_readable, stored_vector_stale,
)


def _retry(source):
    value = source.metadata.get("retrieval_index_retry")
    if not isinstance(value, dict):
        return 0, None
    count = value.get("attempts", 0)
    count = max(0, min(count, 100)) if type(count) is int else 0
    try:
        after = datetime.fromisoformat(value["after"])
        after = after.astimezone(UTC) if after.tzinfo else after.replace(tzinfo=UTC)
    except (KeyError, TypeError, ValueError, OverflowError):
        after = None
    return count, after


def _provider_unavailable(error):
    # HTTP adapters wrap status failures in ValueError subclasses as well as
    # urllib errors; preserve the status distinction without parsing messages.
    if getattr(error, "unavailable", False) is True:
        return True
    code = getattr(error, "code", None)
    if isinstance(error, HTTPError) or type(code) is int:
        return code in {401, 403, 404, 408, 429} or code >= 500
    return isinstance(error, (TimeoutError, ConnectionError, URLError))


def _record_evidence_retry(engine, tenant_id, source, clock, error) -> None:
    attempts = _retry(source)[0] + 1
    engine.update_evidence_metadata(
        tenant_id,
        source.cid,
        {
            "retrieval_index_retry": {
                "attempts": attempts,
                "after": (clock + timedelta(seconds=min(86400, 60 * 2 ** min(attempts, 10)))).isoformat(),
                "error": type(error).__name__,
            }
        },
        branch=source.branch, actor="retrieval-maintenance",
        source="configured-embedding-provider",
    )


def _embed_text_for_partition(provider: Any, text: str, partition: str, *, force_sensitive: bool = False) -> list[float] | None:
    if not force_sensitive and partition == VECTOR_PARTITION_PUBLIC:
        embed = getattr(provider, "embed", None)
        return list(embed(text)) if callable(embed) else None
    if type(provider) is HashingEmbeddingProvider:
        from mnemosyne.text import _hashing_embedding_pure
        return list(_hashing_embedding_pure(text, provider.dims))
    embed_sensitive = getattr(provider, "embed_sensitive", None)
    return list(embed_sensitive(text)) if callable(embed_sensitive) else None


def embed_missing(provider: Any, items: list[tuple[str, str]]) -> list[list[float] | None]:
    """On-read vectors for rows without a stored one, as ``(text, partition)`` pairs, in order.

    Public texts go to the provider in one batched call; other partitions take the
    same cache-bypassing path as maintenance (``embed_sensitive``, or uncached
    hashing) and stay unembedded (None) when the provider has none, so private
    text never enters a shared embedding cache. ``none`` partitions are never embedded.
    """
    vectors: list[list[float] | None] = [None] * len(items)
    public = [i for i, (_, partition) in enumerate(items) if partition == VECTOR_PARTITION_PUBLIC]
    if public:
        from mnemosyne.consolidation import embed_texts_batched  # consolidation imports the engines

        for i, vec in zip(public, embed_texts_batched(provider, [items[i][0] for i in public]), strict=True):
            vectors[i] = list(vec)
    for i, (text, partition) in enumerate(items):
        if partition not in (VECTOR_PARTITION_PUBLIC, "none"):
            vectors[i] = _embed_text_for_partition(provider, text, partition)
    return vectors


def _embedding_input_chars(provider: Any) -> int | None:
    # Neural encoders truncate at ~512 tokens (~2000 chars); hashing reads the whole text.
    if is_hashing_embedding_provider(provider):  # unwraps host/cache wrappers around hashing
        return None
    return getattr(provider, "max_input_chars", 2000)


# shortcut: very long rows (documents up to 2M chars) get evenly spaced, non-overlapping
# windows past this count instead of full coverage; their segment vectors cover all the text.
_MAX_EMBEDDING_WINDOWS = 32


def _embedding_windows(text: str, max_chars: int | None) -> list[str]:
    """Query-independent fixed-width windows with ~15% overlap; the last one reaches the end."""
    if not max_chars or len(text) <= max_chars:
        return [text]
    # Widen the step so a row never costs more than _MAX_EMBEDDING_WINDOWS provider inputs.
    step = max(1, max_chars * 85 // 100, -(-(len(text) - max_chars) // (_MAX_EMBEDDING_WINDOWS - 1)))
    return [text[start:start + max_chars] for start in range(0, len(text) - max_chars + step, step)]


def _pool_windows(vectors: list[list[float]]) -> list[float]:
    """L2-normalised mean of window vectors; a single vector is returned unchanged."""
    if len(vectors) == 1:
        return list(vectors[0])
    total = [math.fsum(column) for column in zip(*vectors, strict=True)]
    norm = math.sqrt(math.fsum(value * value for value in total))
    if norm == 0.0:
        raise ValueError("window embeddings sum to a zero vector")
    return [value / norm for value in total]


def _embed_evidence_segments(engine, provider, tenant_id, branch, filt, sources, max_chars, clock, report) -> bool:
    """Store per-segment vectors for long embedded rows; True when the provider is down."""
    setter = getattr(engine, "set_evidence_segment_vectors", None)
    if not callable(setter):
        return False
    for source in sources:
        spans = segment_spans(source.content)
        if not spans:
            continue
        partition = vector_partition_for_item(sensitivity=source.sensitivity, access_policy=source.access_policy)
        embed = provider.embed if partition == VECTOR_PARTITION_PUBLIC else getattr(provider, "embed_sensitive", None)
        if embed is None:
            continue
        try:
            windows = [_embedding_windows(source.content[start:end], max_chars) for start, end in spans]
            embed_many = getattr(provider, "embed_many", None)
            texts = [window for parts in windows for window in parts]
            flat = (
                list(embed_many(texts)) if partition == VECTOR_PARTITION_PUBLIC and callable(embed_many)
                else [embed(text) for text in texts]
            )
            if len(flat) != len(texts):
                raise ValueError("embed_many returned mismatched vector count")
            vectors, at = [], 0
            for parts in windows:
                vectors.append(_pool_windows([list(v) for v in flat[at:at + len(parts)]]))
                at += len(parts)
        except Exception as error:
            report["errors"].append({"cid": source.cid, "error": type(error).__name__})
            if _provider_unavailable(error):
                return True
            _record_evidence_retry(engine, tenant_id, source, clock, error)
            continue
        # Recheck after provider I/O, as for the row's own vector.
        current = engine.get_evidence(tenant_id, source.cid, branch)
        if current is None or current.content != source.content or not evidence_current_for_context(
            current, filt,
        ) or not projection_sources_readable(
            engine, [source.cid], tenant_id=tenant_id, branch=branch, filt=filt, policy=engine.policy,
        ):
            continue
        if setter(
            tenant_id, source.cid, [(start, end, vector) for (start, end), vector in zip(spans, vectors)],
            branch=branch, actor="retrieval-maintenance", source="configured-embedding-provider",
        ):
            report["segments_indexed"] += 1
    return False


def _evidence_candidates(engine, tenant_id: str, user_id: str, targets: dict[str, list[dict[str, Any]]] | None, branch: str) -> list[str]:
    if targets is not None:
        return [
            row["cid"]
            for row in targets.get("evidence", [])
            if row.get("cid")
            and ("user_id" not in row or row.get("user_id") == user_id)
            and row.get("branch", branch) == branch
        ]
    evidence_map = getattr(engine, "evidence", None)
    if isinstance(evidence_map, dict):
        return [
            item.cid
            for item in evidence_map.values()
            if getattr(item, "tenant_id", None) == tenant_id
            and getattr(item, "user_id", None) == user_id
            and getattr(item, "branch", "main") == branch
            and not getattr(item, "embedding", None)
        ]
    return [
        row["cid"]
        for row in engine.export_tenant(tenant_id).get("evidence", [])
        if row.get("user_id") == user_id and row.get("branch", "main") == branch and row.get("cid")
    ]


def _target_text(kind: str, row: dict[str, Any]) -> str:
    text = str(row.get("text") or "").strip()
    if text:
        return text
    if kind == "assertions":
        return f"{row.get('subject', '')} {row.get('predicate', '')} {row.get('object', '')}".strip()
    if kind == "observations":
        return str(row.get("content") or row.get("statement") or "").strip()
    if kind == "preferences":
        return str(row.get("statement") or "").strip()
    if kind == "knowledge_pages":
        return f"{row.get('title', '')}\n{row.get('content_markdown', '')}".strip()
    return ""


def _resolve_target_owner_and_sources(
    engine: Any,
    tenant_id: str,
    kind: str,
    item_id: str,
    row: dict[str, Any],
    branch: str,
) -> tuple[str | None, list[str]]:
    owner = row.get("user_id") if "user_id" in row else None
    source_cids = row.get("source_evidence_cids") if "source_evidence_cids" in row else None
    if owner is not None and source_cids is not None:
        return owner, [cid for cid in (source_cids or []) if isinstance(cid, str) and cid]
    if kind == "assertions" and hasattr(engine, "assertions") and hasattr(engine, "_branch_key"):
        obj = engine.assertions.get(engine._branch_key(tenant_id, branch, item_id))
        if obj is not None:
            owner = owner if owner is not None else getattr(obj, "user_id", None)
            source_cids = source_cids if source_cids is not None else getattr(obj, "source_evidence_cids", [])
    elif kind == "observations" and isinstance(getattr(engine, "observations", None), dict):
        obj = engine.observations.get((tenant_id, item_id, branch))
        if isinstance(obj, dict):
            owner = owner if owner is not None else obj.get("user_id")
            source_cids = source_cids if source_cids is not None else obj.get("source_evidence_cids", [])
    elif kind == "preferences" and isinstance(getattr(engine, "preferences", None), dict):
        obj = engine.preferences.get(item_id)
        if obj is not None:
            owner = owner if owner is not None else getattr(obj, "user_id", None)
            source_cids = source_cids if source_cids is not None else getattr(obj, "source_evidence_cids", [])
    elif kind == "knowledge_pages" and callable(getattr(engine, "knowledge_page_get", None)):
        obj = engine.knowledge_page_get(tenant_id, item_id, branch, validate_custody=False)
        if obj is not None:
            owner = owner if owner is not None else getattr(obj, "user_id", None)
            source_cids = source_cids if source_cids is not None else getattr(obj, "source_evidence_cids", [])
    return owner, [cid for cid in (source_cids or []) if isinstance(cid, str) and cid]


def _embed_structured_targets(
    engine: Any,
    provider: Any,
    tenant_id: str,
    user_id: str,
    filt: dict[str, Any],
    *,
    kind: str,
    rows: list[dict[str, Any]],
    setter_name: str,
    pass_branch: bool,
    limit: int,
    report: dict[str, Any],
    force_sensitive: bool = False,
) -> bool:
    """Embed bounded active structured targets (assertions/observations/preferences/knowledge_pages).

    Returns ``True`` if the provider became globally unavailable so remaining
    target kinds abort early this tick.
    """
    setter = getattr(engine, setter_name, None)
    if not callable(setter) or not rows:
        return False

    branch = filt["branch"]
    eligible: list[tuple[str, str, list[str], str]] = []
    for row in rows:
        if len(eligible) >= limit:
            break
        if pass_branch and row.get("branch", branch) != branch:
            continue
        item_id = row.get("id") or row.get("observation_id") or row.get("page_id")
        text = _target_text(kind, row)
        if not item_id or not text:
            continue
        owner, source_cids = _resolve_target_owner_and_sources(engine, tenant_id, kind, item_id, row, branch)
        if owner != user_id:
            continue
        sensitivity = int(row.get("sensitivity", 0) or 0)
        access_policy = row.get("access_policy") if isinstance(row.get("access_policy"), dict) else {}
        status = str(row.get("status") or "active")
        if not may_embed_item(sensitivity=sensitivity, access_policy=access_policy, erased=False):
            continue
        decision = may_read_item(
            item_tenant_id=tenant_id,
            sensitivity=sensitivity,
            access_policy=access_policy,
            context=filt,
            policy_max_sensitivity=engine.policy.max_sensitivity,
            status=status,
            erased=False,
        )
        if not decision.allowed or decision.redacted:
            continue
        if source_cids and not projection_sources_readable(
            engine, source_cids, tenant_id=tenant_id, branch=branch, filt=filt, policy=engine.policy,
        ):
            continue
        partition = vector_partition_for_item(sensitivity=sensitivity, access_policy=access_policy)
        eligible.append((item_id, text, source_cids, partition))

    if not eligible:
        return False

    counter_key = f"{kind}_indexed"
    public_items = [item for item in eligible if not force_sensitive and item[3] == VECTOR_PARTITION_PUBLIC]
    private_items = [item for item in eligible if force_sensitive or item[3] != VECTOR_PARTITION_PUBLIC]

    def persist_vector(item_id: str, source_cids: list[str], vector: list[float]) -> None:
        if source_cids and not projection_sources_readable(
            engine, source_cids, tenant_id=tenant_id, branch=branch, filt=filt, policy=engine.policy,
        ):
            return
        wrote = (
            setter(tenant_id, item_id, vector, branch=branch, only_if_missing=True,
                   space=embedding_space_id(provider))
            if pass_branch
            else setter(tenant_id, item_id, vector, only_if_missing=True, space=embedding_space_id(provider))
        )
        if wrote is not False:
            report[counter_key] += 1

    embed_many = getattr(provider, "embed_many", None)
    if len(public_items) > 1 and callable(embed_many):
        try:
            vectors = list(embed_many([text for _, text, _, _ in public_items]))
            if len(vectors) != len(public_items):
                raise ValueError("embed_many returned mismatched vector count")
            for (item_id, _, source_cids, _), vector in zip(public_items, vectors):
                persist_vector(item_id, source_cids, list(vector))
            public_items = []
        except Exception as error:
            if _provider_unavailable(error):
                report["errors"].append({"kind": kind, "id": public_items[0][0], "error": type(error).__name__})
                return True
            # Fall back to per-item embedding so one bad record does not starve the rest.

    for item_id, text, source_cids, partition in [*public_items, *private_items]:
        try:
            vector = _embed_text_for_partition(provider, text, partition, force_sensitive=force_sensitive)
            if vector is None:
                continue
            persist_vector(item_id, source_cids, vector)
        except Exception as error:
            report["errors"].append({"kind": kind, "id": item_id, "error": type(error).__name__})
            if _provider_unavailable(error):
                return True
    return False


def _deduplicate_active_assertions(
    engine: Any,
    tenant_id: str,
    user_id: str,
    *,
    branch: str = "main",
    clock: datetime,
    max_retire: int = 32,
) -> int:
    """Supersede exact-duplicate active assertions for a user, keeping the newest copy."""
    batch_fn = getattr(engine, "knowledge_source_batch", None)
    upsert_fn = getattr(engine, "upsert_assertion", None)
    if not callable(batch_fn) or not callable(upsert_fn):
        return 0

    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    after = ""
    while True:
        chunk = batch_fn(tenant_id, branch, collection="assertions", after=after, limit=4096)
        for row in chunk:
            if (
                row.get("user_id") != user_id
                or row.get("status") != "active"
                or row.get("superseded_by")
                or row.get("valid_to")
                or row.get("expired_at")
            ):
                continue
            # Same value identity as the write path, so the sweep and upsert agree.
            key = (
                row.get("subject", ""),
                assertion_predicate_key(str(row.get("predicate", ""))),
                assertion_object_key(row.get("object", "")),
                json.dumps(row.get("scope") or {}, sort_keys=True),
                int(row.get("trust_tier", 0) or 0),
                int(row.get("sensitivity", 0) or 0),
                json.dumps(row.get("access_policy") or {}, sort_keys=True),
            )
            groups.setdefault(key, []).append(row)
        if len(chunk) < 4096:
            break
        after = chunk[-1]["id"]

    retired_count = 0
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    for rows in groups.values():
        if len(rows) <= 1 or retired_count >= max_retire:
            continue
        rows.sort(
            key=lambda r: (parse_dt(r.get("valid_from")) or epoch, str(r.get("transaction_time") or ""), r["id"]),
            reverse=True,
        )
        keeper = rows[0]
        keeper_from = parse_dt(keeper.get("valid_from")) or clock
        retired_sources: list[str] = []
        for dup in rows[1:]:
            if retired_count >= max_retire:
                break
            dup_from = parse_dt(dup.get("valid_from")) or clock
            valid_to = max(keeper_from, dup_from + timedelta(microseconds=1))
            retired = {
                **dup,
                "status": "superseded",
                "valid_to": valid_to.isoformat(),
                "superseded_by": keeper["id"],
            }
            try:
                upsert_fn(Assertion.from_dict(retired), branch=branch)
                retired_count += 1
                retired_sources.extend(dup.get("source_evidence_cids") or [])
            except Exception:
                continue
        # Repetition is corroboration: the keeper inherits the retired copies' sources
        # through the ordinary reinforce path (source union, reality monitoring, audit).
        keeper_sources = list(keeper.get("source_evidence_cids") or [])
        if set(retired_sources) - set(keeper_sources):
            try:
                upsert_fn(Assertion.from_dict({**keeper, "source_evidence_cids": sorted(
                    set(keeper_sources) | set(retired_sources))}), branch=branch)
            except Exception:
                pass
    return retired_count


def maintain_retrieval_index(engine, tenant_id, user_id, *, limit=16, branch="main"):
    """Index a bounded batch with the configured model and fresh source custody.

    Vectors are stamped with the provider's space; vectors from another space
    (and, for a model in an unpinned store, unstamped ones) are re-embedded, never
    mixed with a fallback model. Private sources bypass shared provider caches.
    Failures remain retryable next tick.
    """
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    filt = {"tenant_id": tenant_id, "user_id": user_id, "principal": user_id, "branch": branch,
            "role": "reader", "max_trust_tier": engine.policy.max_trust_tier}
    report: dict[str, Any] = {
        "indexed": 0,
        "pending": 0,
        "deferred": 0,
        "errors": [],
        "assertions_indexed": 0,
        "observations_indexed": 0,
        "preferences_indexed": 0,
        "knowledge_pages_indexed": 0,
        "deduplicated_assertions": 0,
        "segments_indexed": 0,
    }
    backfill_anchors = getattr(engine, "backfill_temporal_anchors", None)
    if callable(backfill_anchors):
        # Rows a still-running older release wrote get today's temporal anchors.
        try:
            backfill_anchors(tenant_id)
        except Exception as exc:
            report["errors"].append({"error": type(exc).__name__, "stage": "temporal_anchors"})
    clock = datetime.now(UTC)
    if not embeddings_writable(engine, engine.adapters.embedding):
        # The store was re-embedded into another space; this provider's vectors would mix with it.
        report["errors"].append({"error": "VectorSpaceMismatch"})
        return report

    space = embedding_space_id(engine.adapters.embedding)
    # Unstamped vectors predate stamps: a real model re-embeds them once, unless the store's
    # pin already vouches for their space; hashing vectors are reproducible as they are.
    restamp = not is_hashing_embedding_provider(engine.adapters.embedding) and pinned_embedding_space(engine) is None

    def indexed(source) -> bool:
        return bool(source.embedding) and not stored_vector_stale(
            source.metadata.get("embedding_space"), space, restamp)

    list_targets = getattr(engine, "list_unembedded_targets", None)
    targets = (
        # A random start each tick: rows the worker always skips cannot pin the window.
        list_targets(tenant_id, branch=branch, limit=max(limit * 4, 128), start=secrets.token_hex(4),
                     space=space, restamp_unstamped=restamp)
        if callable(list_targets)
        else None
    )

    pending, segment_pending = [], []
    segment_cids = set(_evidence_candidates(
        engine, tenant_id, user_id, {"evidence": (targets or {}).get("evidence_segments", [])}, branch,
    ))
    for cid in [*_evidence_candidates(engine, tenant_id, user_id, targets, branch), *segment_cids]:
        source = engine.get_evidence(tenant_id, cid, branch)
        if source is None or source.user_id != user_id or source.modality != "text" or not source.content:
            continue
        if indexed(source) and cid not in segment_cids:
            continue
        if source.source_type in OPERATIONAL_SOURCE_TYPES or source.metadata.get("quarantine_reason"):
            continue
        if not evidence_current_for_context(source, filt) or not may_embed_item(
            sensitivity=source.sensitivity, access_policy=source.access_policy, erased=source.erased,
        ):
            continue
        decision = may_read_item(item_tenant_id=tenant_id, sensitivity=source.sensitivity,
            access_policy=source.access_policy, context=filt,
            policy_max_sensitivity=engine.policy.max_sensitivity, erased=source.erased)
        if not decision.allowed or decision.redacted or not projection_sources_readable(
            engine, [source.cid], tenant_id=tenant_id, branch=branch, filt=filt, policy=engine.policy,
        ):
            continue
        attempts, after = _retry(source)
        if cid in segment_cids:
            # Embedded already (engines need not return the vector); listed for the
            # per-segment vectors of its long text.
            if after is None or after <= clock:
                segment_pending.append(source)
            continue
        report["pending"] += 1
        if after is not None and after > clock:
            report["deferred"] += 1
            continue
        pending.append(source)

    # Never let a batch of permanently invalid newest records monopolize
    # every tick. Unattempted records get a turn before retried failures.
    pending.sort(key=lambda source: (_retry(source)[0], -source.created_at.timestamp(), source.cid))
    provider = engine.adapters.embedding
    max_chars = _embedding_input_chars(provider)
    provider_down = False

    def persist_evidence(source, vector: list[float]) -> None:
        # Recheck after provider I/O; erased/expired sources never reappear.
        current = engine.get_evidence(tenant_id, source.cid, branch)
        # A vector another writer stored during provider I/O is never replaced.
        if current is None or indexed(current) or current.embedding != source.embedding or not evidence_current_for_context(current, filt) or not projection_sources_readable(
            engine, [source.cid], tenant_id=tenant_id, branch=branch, filt=filt, policy=engine.policy,
        ):
            return
        if engine.set_evidence_embedding(
            tenant_id, source.cid, vector, branch=branch,
            actor="retrieval-maintenance", source="configured-embedding-provider", only_if_missing=True,
            space=space,
        ):
            report["indexed"] += 1
            segment_pending.append(source)

    batch = pending[:limit]
    public_batch = [
        source for source in batch
        if vector_partition_for_item(sensitivity=source.sensitivity, access_policy=source.access_policy) == VECTOR_PARTITION_PUBLIC
    ]
    private_batch = [
        source for source in batch
        if vector_partition_for_item(sensitivity=source.sensitivity, access_policy=source.access_policy) != VECTOR_PARTITION_PUBLIC
    ]

    embed_many = getattr(provider, "embed_many", None)
    if len(public_batch) > 1 and callable(embed_many):
        try:
            windows = [_embedding_windows(source.content, max_chars) for source in public_batch]
            vectors = list(embed_many([window for parts in windows for window in parts]))
            if len(vectors) != sum(len(parts) for parts in windows):
                raise ValueError("embed_many returned mismatched vector count")
            start = 0
            for source, parts in zip(public_batch, windows):
                persist_evidence(source, _pool_windows([list(v) for v in vectors[start:start + len(parts)]]))
                start += len(parts)
            public_batch = []
        except Exception as error:
            if _provider_unavailable(error):
                first_source = public_batch[0]
                # An outage is no strike against the row: no per-record backoff.
                report["errors"].append({"cid": first_source.cid, "error": type(error).__name__})
                provider_down = True
                public_batch = []
            # Otherwise fall back to per-item embedding to isolate a single bad input.

    if not provider_down:
        for source in [*public_batch, *private_batch]:
            try:
                partition = vector_partition_for_item(sensitivity=source.sensitivity, access_policy=source.access_policy)
                embed = provider.embed if partition == VECTOR_PARTITION_PUBLIC else getattr(provider, "embed_sensitive", None)
                if embed is None:
                    continue
                vector = _pool_windows([list(embed(window)) for window in _embedding_windows(source.content, max_chars)])
                persist_evidence(source, vector)
            except Exception as error:
                report["errors"].append({"cid": source.cid, "error": type(error).__name__})
                if _provider_unavailable(error):
                    provider_down = True
                    break  # A provider outage is global (and no strike against the row); malformed input is not.
                _record_evidence_retry(engine, tenant_id, source, clock, error)

    report["pending"] -= report["indexed"]
    if not provider_down:
        provider_down = _embed_evidence_segments(
            engine, provider, tenant_id, branch, filt, segment_pending[:limit], max_chars, clock, report,
        )

    if not provider_down and targets is not None:
        for kind, setter_name, pass_branch, force_sensitive in (
            ("assertions", "set_assertion_embedding", True, False),
            ("observations", "set_observation_embedding", True, False),
            ("preferences", "set_preference_embedding", False, False),
            ("knowledge_pages", "set_knowledge_page_embedding", True, True),
        ):
            if _embed_structured_targets(
                engine, provider, tenant_id, user_id, filt,
                kind=kind,
                rows=targets.get(kind, []) if pass_branch or branch == "main" else [],
                setter_name=setter_name,
                pass_branch=pass_branch,
                limit=limit,
                report=report,
                force_sensitive=force_sensitive,
            ):
                break

    if branch == "main":
        report["deduplicated_assertions"] = _deduplicate_active_assertions(
            engine, tenant_id, user_id, branch=branch, clock=clock,
        )
    return report

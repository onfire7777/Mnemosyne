"""Shared retrieval post-processing, reality-monitoring, state-transition, and mixin helpers."""

from __future__ import annotations

import copy
import json
import logging
import math
from collections.abc import Callable, Collection, Iterable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any, Literal

from mnemosyne.access_policy import (
    filter_export_for_context,
    may_embed_item,
    may_read_item,
    may_use_stored_embedding,
    merge_access_policies,
    validate_access_policy,
)
from mnemosyne.algorithms import fit_budget, rrf_fuse, u_curve_order
from mnemosyne.assertion_semantics import (
    assertion_predicate_key,
    assertion_replacement_id,
    assertions_conflict,
    assertions_same_value,
)
from mnemosyne.canary_overlay import _relation_group_keys
from mnemosyne.calibration import (
    CalibrationSet,
    IsotonicCalibrator,
    calibrate_neural_margin_confidence,
    calibrate_retrieval_decision_confidence,
    conformal_prediction_set_size_for_hits,
    fuse_calibrated_confidence_from_hit,
)
from mnemosyne.cid_lists import CidList, intern_cids
from mnemosyne.consciousness import RealityMonitor
from mnemosyne.ids import new_id
from mnemosyne.models import (
    Assertion,
    Evidence,
    Hit,
    Preference,
    Relation,
    RetrievalResult,
    dt_to_json,
    parse_dt,
    utc_now,
)
from mnemosyne.pipeline import (
    currency_staleness_note,
    owner_scope_read_note,
    read_instant,
    run_retrieval_pipeline,
)
from mnemosyne.retrieval import (
    GLOBAL_SENSEMAKING_MODE,
    MEMORY_CHANNELS,
    QUERY_SUPPORT_THRESHOLD,
    HashingEmbeddingProvider,
    _bounded_float,
    derived_evidence_readable,
    embedding_space_id,
    is_retired_summary_metadata,
    marginal_gain_cutoff,
    query_mode_from_filter,
    query_support,
    workspace_broadcast_from_context,
)
from mnemosyne.security import (
    TrustTier,
    assemble_system_prompt as assemble_guarded_system_prompt,
    is_write_tainted,
    more_trusted,
    revision_rank,
    sanitize_retrieved_text,
    trust_weight,
)
from mnemosyne.standing import standing, standing_abstention_report, standing_observability_record

logger = logging.getLogger(__name__)

def _to_utc_opt(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _shared_or_copy(values: Any) -> list[Any]:
    return values if type(values) is CidList else list(values)


_NORMALIZED_SOURCES: dict[int, tuple[CidList, list[str]]] = {}
_NORMALIZED_SOURCES_SIZE = 8192


def _normalized_sources(values: CidList) -> list[str]:
    entry = _NORMALIZED_SOURCES.get(id(values))
    if entry is not None and entry[0] is values:
        return entry[1]
    normalized = intern_cids([str(cid) for cid in values if str(cid)])
    _NORMALIZED_SOURCES[id(values)] = (values, normalized)
    while len(_NORMALIZED_SOURCES) > _NORMALIZED_SOURCES_SIZE:
        del _NORMALIZED_SOURCES[next(iter(_NORMALIZED_SOURCES))]
    return normalized


@dataclass(slots=True)
class RoutePlan:
    """Result of the cheap fast-vs-deep retrieval router (§22.1 / §30.4)."""

    mode: Literal["fast", "deep"]
    reason: str
    signals: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "reason": self.reason, "signals": dict(self.signals)}


_DEEP_ROUTE_MARKERS: tuple[str, ...] = (
    "why",
    "histor",
    "reconstruct",
    "trace",
    "timeline",
    "as of",
    "as-of",
    "originally",
    "evolve",
    "evolution",
    "decision",
    "how did",
    "what changed",
    "root cause",
    "over time",
    "across sessions",
    "back then",
)


def route(query: str, ctx: dict[str, Any] | None = None) -> RoutePlan:
    """Cheap fast-vs-deep retrieval router (§22.1 plan step / §30.4 fast path)."""
    ctx = ctx or {}
    workspace_broadcast = workspace_broadcast_from_context(ctx)
    override = ctx.get("mode")
    if override in ("fast", "deep"):
        return RoutePlan(
            override,
            f"explicit mode override -> {override}",
            {"override": override, "workspace_broadcast": workspace_broadcast},
        )

    normalized = query.lower().strip()
    tokens = normalized.split()
    matched_markers = [marker for marker in _DEEP_ROUTE_MARKERS if marker in normalized]
    long_query = len(tokens) >= 12
    exhaustive = ctx.get("required_accuracy") == "exhaustive"
    as_of_requested = bool(ctx.get("as_of"))
    signals: dict[str, Any] = {
        "deep_markers": matched_markers,
        "token_count": len(tokens),
        "long_query": long_query,
        "required_accuracy": ctx.get("required_accuracy"),
        "as_of": as_of_requested,
        "workspace_broadcast": workspace_broadcast,
    }

    if matched_markers:
        return RoutePlan(
            "deep", f"deep markers fired: {', '.join(matched_markers)}", signals
        )
    if exhaustive:
        return RoutePlan("deep", "caller requested exhaustive accuracy", signals)
    if as_of_requested:
        return RoutePlan("deep", "historical as-of reconstruction requested", signals)
    if long_query:
        return RoutePlan(
            "deep", "long multi-clause query suggests decomposition", signals
        )
    return RoutePlan("fast", "current-truth fast path; no deep signals", signals)


# import_message_ids: chat-export import keys an idempotent re-capture notes on the existing row.
_NON_CUSTODY_METADATA_KEYS = frozenset({"retrieval_index_retry", "lifecycle", "import_message_ids"})


def metadata_patch_affects_custody(patch: Mapping[str, Any]) -> bool:
    # Unknown keys scrub, so a new revoking key can never leave plaintext pages behind.
    return not patch or not set(map(str, patch)) <= _NON_CUSTODY_METADATA_KEYS


def metadata_field_values(metadatas: Iterable[Mapping[str, Any]], fields: Sequence[str]) -> set[str]:
    """Values of the given metadata fields, list items flattened, for ``evidence_metadata_values``."""
    found: set[str] = set()
    for metadata in metadatas:
        for name in fields:
            value = metadata.get(name)
            found.update(str(item) for item in (value if isinstance(value, list) else [value]) if item is not None)
    return found


def graph_ppr_seed_hash(seed_set: set[str]) -> str:
    payload = json.dumps(
        sorted(seed_set), sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    # v2: graph hits fold restated relations; payloads cached before that never match.
    return sha256(b"graph_ppr:v2:" + payload).hexdigest()


def restated_relation_fold_key(hit: Hit, access_policy: Any) -> tuple[Any, ...] | None:
    """Restatements of one triple fold into one graph hit, never across security or redaction."""
    meta = hit.metadata
    if isinstance((meta.get("privacy") or {}).get("redacted_record"), dict):
        return None
    return (
        hit.branch,
        str(meta["source"]).casefold(),
        str(meta["predicate"]).casefold(),
        str(meta["target"]).casefold(),
        json.dumps(access_policy or {}, sort_keys=True, default=str),
        hit.trust_tier,
        hit.sensitivity,
        meta.get("reality_class"),
        meta.get("source_evidence_status"),
    )


def fold_restated_relation_hit(kept: Hit, other: Hit) -> Hit:
    """One hit per restated triple: the newest copy speaks and cites every copy's sources."""
    rep, rest = (kept, other)
    if (str(other.metadata.get("created_at") or ""), other.id) > (
        str(kept.metadata.get("created_at") or ""), kept.id
    ):
        rep, rest = (other, kept)
    cids = list(dict.fromkeys([*rep.provenance, *rest.provenance]))
    security = list(rep.metadata.get("source_evidence_security") or [])
    secured = {entry.get("cid") for entry in security if isinstance(entry, dict)}
    security += [
        entry for entry in rest.metadata.get("source_evidence_security") or []
        if not (isinstance(entry, dict) and entry.get("cid") in secured)
    ]
    restated = [
        rid for rid in (kept.id, *kept.metadata.get("restated_relation_ids", ()), other.id)
        if rid != rep.id
    ]
    return replace(
        rep,
        score=max(float(kept.score), float(other.score)),
        provenance=cids,
        metadata={
            **rep.metadata,
            "source_evidence_cids": list(cids),
            "source_evidence_security": security,
            "restated_relation_ids": restated,
        },
    )


def graph_ppr_as_of_key(
    as_of: datetime | None,
    moment: datetime,
    *,
    none_key: str = "live",
    fixed_width: bool = True,
) -> str:
    if as_of is None:
        return none_key
    return dt_to_json(moment) if fixed_width else moment.isoformat()


def apply_retrieval_access_marks(
    hits: Sequence[Hit],
    assertions_by_key: MutableMapping[tuple[str, str, str], Assertion],
    evidence_by_key: MutableMapping[tuple[str, str, str], Evidence],
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """Mutate assertion and evidence access metadata for retrieved hits."""
    touched_assertions = 0
    touched_evidence = 0
    stamp = utc_now() if now is None else now
    evidence_cids: set[tuple[str, str, str]] = set()
    for hit in hits:
        if hit.kind == "working":
            continue
        if hit.kind == "evidence" and hit.id:
            evidence_cids.add((hit.tenant_id, hit.branch, hit.id))
        for cid in hit.provenance:
            if cid:
                evidence_cids.add((hit.tenant_id, hit.branch, str(cid)))
        if hit.kind == "assertion":
            assertion = assertions_by_key.get((hit.tenant_id, hit.branch, hit.id))
            if assertion is None:
                continue
            assertion.last_accessed = stamp
            assertion.access_count += 1
            touched_assertions += 1
            for cid in assertion.source_evidence_cids:
                if cid:
                    evidence_cids.add((assertion.tenant_id, assertion.branch, str(cid)))
    for tenant_id, branch, cid in sorted(evidence_cids):
        ev = evidence_by_key.get((tenant_id, branch, cid))
        if ev is None or ev.erased:
            continue
        metadata = dict(ev.metadata)
        lifecycle = metadata.get("lifecycle")
        lifecycle = dict(lifecycle) if isinstance(lifecycle, dict) else {}
        try:
            access_count = int(lifecycle.get("access_count", 0))
        except (TypeError, ValueError):
            access_count = 0
        access_count += 1
        lifecycle["access_count"] = access_count
        lifecycle["last_accessed"] = stamp.isoformat()
        metadata["lifecycle"] = lifecycle
        ev.metadata = metadata
        touched_evidence += 1
    return {"assertions": touched_assertions, "evidence": touched_evidence}


def assertion_epistemic_metadata(scope: object, calibration: object) -> dict[str, Any]:
    """Hit metadata naming how an assertion is known (observed_tool, reported_belief, ...)."""
    scope = scope if isinstance(scope, Mapping) else {}
    calibration = calibration if isinstance(calibration, Mapping) else {}
    qualifiers = calibration.get("qualifiers")
    value = (scope.get("epistemic_class") or calibration.get("epistemic_class")
             or (qualifiers.get("epistemic_class") if isinstance(qualifiers, Mapping) else None))
    return {"epistemic_class": value} if value else {}


def writer_metadata(metadata: Mapping[str, Any] | None) -> dict[str, str]:
    """The recorded writing client's label, so search hits name who wrote them."""
    writer = (metadata or {}).get("agent_id")
    return {"agent_id": writer} if isinstance(writer, str) and writer.strip() else {}


def normalise_reality_class(value: object) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip().lower().replace("-", "_")
    aliases = {
        "grounded": "grounded",
        "evidence_grounded": "grounded",
        "external": "externally_suggested",
        "external_grounded": "grounded",
        "observed": "grounded",
        "user_grounded": "grounded",
        "self_generated": "self_generated",
        "self": "self_generated",
        "generated": "self_generated",
        "assistant_generated": "self_generated",
        "simulation": "simulated",
        "simulated": "simulated",
        "externally_suggested": "externally_suggested",
        "suggested": "externally_suggested",
        "untrusted_suggestion": "externally_suggested",
    }
    return aliases.get(normalized)


def classify_evidence_reality(ev: Evidence) -> str:
    explicit = normalise_reality_class(ev.metadata.get("reality_class"))
    source_type = ev.source_type.lower()
    actor = ev.actor.lower()
    if any(
        marker in source_type
        for marker in ("simulation", "synthetic", "generated", "hypothesis")
    ):
        base_class = "simulated"
    elif any(
        marker in source_type
        for marker in ("summary", "trace", "analysis", "consolidation")
    ):
        base_class = "self_generated"
    elif actor == "assistant":
        base_class = "self_generated"
    elif actor in {"system", "tool"} and any(
        marker in source_type
        for marker in ("scratchpad", "workspace", "thought", "reflection")
    ):
        base_class = "self_generated"
    elif actor == "external" or ev.trust_tier >= int(TrustTier.LOW):
        base_class = "externally_suggested"
    else:
        base_class = "grounded"
    if explicit == "grounded" and base_class != "grounded":
        return "unknown"
    return explicit or base_class


#: Media-extraction lineage a derived-text hit carries, so the agent can fetch the original.
MEDIA_LINEAGE_KEYS = ("source_evidence_cid", "source_modality", "media_type")


def evidence_hit_text(content: str | None, content_pointer: str | None, modality: str, metadata: Mapping[str, Any]) -> str:
    """Hit text for an evidence row; a textless media row names its type, never its storage URI."""
    if content:
        return content
    if modality == "text":
        return content_pointer or f"{modality} evidence"
    resource = metadata.get("resource") if isinstance(metadata.get("resource"), Mapping) else {}
    media_type = metadata.get("media_type") or (resource.get("metadata") or {}).get("media_type") or "media"
    return f"[{modality} {media_type} with no extracted text]"


def is_textless_media_without_vector(content: str | None, modality: str, metadata: Mapping[str, Any]) -> bool:
    """A media row with no text and no media vector: only a placeholder could match, so it is no candidate."""
    return not content and modality != "text" and not isinstance(metadata.get("media_embedding"), dict)


def has_self_generated_ancestor(metadata: Mapping[str, Any]) -> bool:
    keys = (
        "self_generated_ancestor_cids",
        "self_generated_ancestors",
        "derived_from_self_cids",
        "source_self_cids",
    )
    for key in keys:
        value = metadata.get(key)
        if isinstance(value, list | tuple | set) and any(str(item) for item in value):
            return True
        if isinstance(value, str) and value.strip():
            return True
    provenance = metadata.get("provenance")
    if isinstance(provenance, dict):
        return bool(
            provenance.get("self_generated")
            or provenance.get("self_generated_ancestor")
        )
    return False


def independent_source_key_from_evidence(ev: Evidence) -> str:
    identity = ev.source_identity or ev.content_pointer or ev.cid or ev.content
    return f"{ev.source_type}:{identity}"


def independent_corroboration_report_from_evidence(
    rows: Sequence[Evidence], *, missing_cids: Sequence[str] = ()
) -> dict[str, Any]:
    roots: set[str] = set()
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    self_generated_count = 0
    trust_sum = 0.0
    for ev in rows:
        cid = ev.cid or ""
        metadata = ev.metadata if isinstance(ev.metadata, dict) else {}
        reason = None
        if ev.erased:
            reason = "erased"
        elif ev.retired_at is not None:
            reason = "retired"
        elif metadata.get("quarantine_reason"):
            reason = "quarantined"
        elif is_retired_summary_metadata(metadata):
            reason = "retired"
        elif is_write_tainted(ev.capability_tags):
            reason = "sanitized_data_only"
        reality_class = classify_evidence_reality(ev)
        if reason is None and reality_class != "grounded":
            reason = f"not_grounded:{reality_class}"
            if reality_class in {"self_generated", "simulated"}:
                self_generated_count += 1
        if reason is None and has_self_generated_ancestor(metadata):
            reason = "shares_self_generated_ancestor"
        root = independent_source_key_from_evidence(ev)
        if reason is None and root in roots:
            reason = "duplicate_source_root"
        if reason is not None:
            rejected.append(
                {"cid": cid, "reason": reason, "reality_class": reality_class}
            )
            continue
        roots.add(root)
        weight = trust_weight(int(ev.trust_tier))
        trust_sum += weight
        accepted.append(
            {
                "cid": cid,
                "root": root,
                "trust_tier": int(ev.trust_tier),
                "weight": round(weight, 6),
            }
        )
    for cid in missing_cids:
        rejected.append({"cid": cid, "reason": "missing"})
    return {
        "independent_corroboration_count": len(accepted),
        "independent_corroboration_weight": round(min(trust_sum, 5.0) / 5.0, 6),
        "self_generated_corroboration_count": self_generated_count,
        "rejected_corroboration_count": len(rejected),
        "accepted_corroborators": accepted,
        "rejected_corroborators": rejected,
    }


def stored_embedding_from_record(
    *,
    item_tenant_id: str,
    sensitivity: int,
    access_policy: Any,
    status: str,
    erased: bool,
    embedding: Sequence[float] | None,
    embedding_partition: Any = None,
    media_embedding: bool = False,
    embedding_space: Any = None,
    filt: dict[str, Any] | None,
    policy_max_sensitivity: int,
    embedder: Any,
) -> list[float] | None:
    if not embedding:
        return None
    decision = may_read_item(
        item_tenant_id=item_tenant_id,
        sensitivity=int(sensitivity),
        access_policy=access_policy,
        context=filt,
        policy_max_sensitivity=policy_max_sensitivity,
        status=status,
        erased=erased,
    )
    if not may_use_stored_embedding(
        decision=decision,
        sensitivity=int(sensitivity),
        access_policy=access_policy,
        embedding_partition=embedding_partition,
    ):
        return None
    if (
        type(embedder) is HashingEmbeddingProvider
        and len(embedding) != embedder.dims
        and not media_embedding
    ):
        return None
    if embedding_space and embedding_space != embedding_space_id(embedder):
        return None  # another model's vector space
    return list(embedding)


def evidence_segments_storable(ev: Any, segments: Sequence[tuple[int, int, Sequence[float]]]) -> bool:
    """Segment vectors belong to a live text row that holds its own vector: spans of its text,
    each at that vector's width, so they share its model, partition and erasure."""
    return bool(
        ev is not None
        and not ev.erased
        and ev.embedding
        and ev.modality == "text"
        and may_embed_item(sensitivity=int(ev.sensitivity), access_policy=ev.access_policy, erased=ev.erased)
        and segments
        and all(
            0 <= start < end <= len(ev.content or "") and len(vector) == len(ev.embedding)
            for start, end, vector in segments
        )
    )


def dense_segment_metadata(index: int, start: int, end: int, score: float) -> dict[str, Any]:
    """Where in a hit's text its best segment vector sits (``_trim_hit_window`` centres on it)."""
    return {"index": int(index), "char_start": int(start), "char_end": int(end), "score": float(score)}


def add_preference_transition(
    preference: Preference, existing_preferences: Iterable[Preference]
) -> tuple[Preference, dict[str, Any]]:
    access_policy = validate_access_policy(
        preference.access_policy,
        tenant_id=preference.tenant_id,
        location="preference.access_policy",
    )
    pref = copy.deepcopy(preference)
    pref.access_policy = access_policy
    for item in existing_preferences:
        if (
            item.id != pref.id
            and item.status == pref.status == "active"
            and item.tenant_id == pref.tenant_id
            and item.user_id == pref.user_id
            and item.category == pref.category
            and item.scope == pref.scope
            and item.statement == pref.statement
            and item.exceptions == pref.exceptions
            and item.access_policy == pref.access_policy
            and set(item.source_evidence_cids) == set(pref.source_evidence_cids)
        ):
            pref.id = item.id
            pref.valid_from = item.valid_from
            pref.explicit = pref.explicit or item.explicit
            break
    audit_diff = {
        "category": pref.category,
        "explicit": pref.explicit,
        "source_evidence_cids": pref.source_evidence_cids,
        "access_policy": pref.access_policy,
    }
    return pref, audit_diff


def register_entity_transition(
    tenant_id: str,
    canonical: str,
    existing: dict[str, Any] | None,
    *,
    alias: str | None = None,
    entity_type: str = "unknown",
    summary: str | None = None,
    source_evidence_cids: list[str] | None = None,
    access_policy: dict[str, Any] | None = None,
    union_sources: Callable[[Any, Any], list[Any]] | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    canonical = canonical.strip() or "unknown-entity"
    incoming_access_policy = copy.deepcopy(
        validate_access_policy(
            access_policy if access_policy is not None else {"tenant": tenant_id},
            tenant_id=tenant_id,
            location="entity.access_policy",
        )
    )
    source_cids = (
        source_evidence_cids
        if type(source_evidence_cids) is CidList
        else list(source_evidence_cids or [])
    )
    aliases = {canonical}
    if alias and alias.strip():
        aliases.add(alias.strip())
    if existing is None:
        effective_access_policy = incoming_access_policy
        row: dict[str, Any] = {
            "id": new_id(),
            "tenant_id": tenant_id,
            "canonical": canonical,
            "type": entity_type,
            "summary": copy.deepcopy(summary),
            "salience": 0.5,
            "aliases": [],
            "source_evidence_cids": [],
            "access_policy": effective_access_policy,
            "updated_at": utc_now().isoformat(),
        }
    else:
        row = existing
        current_access_policy = validate_access_policy(
            row.get("access_policy") or {"tenant": tenant_id},
            tenant_id=tenant_id,
            location="entity.access_policy",
        )
        effective_access_policy = (
            merge_access_policies(
                [current_access_policy, incoming_access_policy],
                tenant_id=tenant_id,
            )
            if access_policy is not None
            else current_access_policy
        )
    row["type"] = row.get("type") or entity_type
    if summary:
        row["summary"] = copy.deepcopy(summary)
    row["access_policy"] = effective_access_policy
    row["aliases"] = sorted(set(row.get("aliases", [])) | aliases)
    if union_sources is not None:
        row["source_evidence_cids"] = union_sources(
            row.get("source_evidence_cids", []), source_cids
        )
    else:
        row["source_evidence_cids"] = intern_cids(
            sorted(set(row.get("source_evidence_cids", [])) | set(source_cids))
        )
    row["updated_at"] = utc_now().isoformat()
    audit_diff = {"aliases": list(row["aliases"])}
    return canonical, row, audit_diff


def reinstate_after_erasure(retracted_ids: Collection[str], assertions: Sequence[Assertion]) -> list[Assertion]:
    """Superseded predecessors to reopen because the update that replaced them was erased.

    Only a row closed exactly when its erased successor began (an ordinary supersede)
    qualifies, so a trust-rejected row (no ``valid_to``) or one with its own stated end
    stays closed. One row per slot, the newest, and none where a conflicting value is
    still current.
    """
    by_id = {item.id: item for item in assertions}

    def slot(item: Assertion) -> tuple[Any, ...]:
        return (item.user_id, item.subject, assertion_predicate_key(item.predicate)[0],
                json.dumps(item.scope, sort_keys=True))

    newest: dict[tuple[Any, ...], Assertion] = {}
    for item in assertions:
        successor = by_id.get(item.superseded_by or "")
        if (item.status != "superseded" or item.id in retracted_ids or successor is None
                or successor.id not in retracted_ids or item.valid_to is None
                or _to_utc_opt(item.valid_to) != _to_utc_opt(successor.valid_from)):
            continue
        key = slot(item)
        if key not in newest or item.valid_from > newest[key].valid_from:
            newest[key] = item
    current = [item for item in assertions if item.status in {"active", "contested"}]
    return [item for key, item in newest.items()
            if not any(slot(peer) == key and assertions_conflict(peer, item) for peer in current)]


def relation_closed_with(item: Assertion, closed_at: datetime | None, relation: Relation) -> bool:
    """Was ``relation`` closed when ``item`` was superseded at ``closed_at``?"""
    return (
        relation.valid_to is not None
        and _to_utc_opt(relation.valid_to) == _to_utc_opt(closed_at)
        and (relation.source.strip().lower(), relation.predicate.strip().lower())
        in _relation_group_keys(item.subject, item.predicate)
        and relation.target.strip().lower() == item.object.strip().lower()
        and (item.user_id is None or bool(set(item.source_evidence_cids) & set(relation.source_evidence_cids)))
    )


def assertion_closure(item: Assertion) -> dict[str, Any] | None:
    """What closes ``item`` (a closed status, its ends, its successor) in a JSON-stable form; None when open."""
    closure = {
        "status": item.status if item.status not in {"candidate", "active", "contested"} else None,
        **{name: moment.isoformat() if (moment := _to_utc_opt(getattr(item, name))) else None
           for name in ("valid_to", "expired_at")},
        "superseded_by": item.superseded_by or None,
    }
    return closure if any(closure.values()) else None


def merge_carries_reopen(incoming: Assertion, stored: Assertion | None) -> bool:
    """Whether a merged branch copy reopens ``stored`` on the target (all three merges ask this).

    Only when the branch explicitly reopened (``reopened_closure``) the very closure ``stored`` still
    holds. A closure the target made after the branch forked or reopened differs from it, so a stale
    copy keeps that closure (``hold_assertion_closure``). A target that already took this reopen (it
    carries the same marker) and closed again, even with an identical closure (a supersession's end
    and successor are deterministic), is past it: the stale copy never reopens it twice.
    """
    marker = (incoming.calibration or {}).get("reopened_closure")
    return (bool(marker) and stored is not None and assertion_closure(incoming) is None
            and assertion_closure(stored) == _marker_closure(marker)
            and (stored.calibration or {}).get("reopened_closure") != marker)


def _marker_closure(marker: Any) -> Any:
    """The closure a ``reopened_closure`` marker records, without when it was reopened."""
    return {key: value for key, value in marker.items() if key != "reopened_at"} if isinstance(marker, dict) else marker


def keep_target_reopen(incoming: Assertion, stored: Assertion | None, forked_at: Any) -> None:
    """Keep a reopen the target made after the branch forked against the branch's stale copy (all merges).

    The copy still holds the very closure the target reopened (``reopened_closure``, stamped
    ``reopened_at``) after ``forked_at``, and never saw that reopen, so it takes the target's open
    state instead of closing the row again. A closure the branch made itself differs from the
    reopened one, or follows the branch's own copy of the reopen, and still merges.
    """
    marker = None if stored is None else (stored.calibration or {}).get("reopened_closure")
    if stored is None or not isinstance(marker, dict) or not isinstance(marker.get("reopened_at"), str):
        return
    reopened_at, fork = parse_dt(marker["reopened_at"]), parse_dt(forked_at)
    if (assertion_closure(stored) is not None or fork is None or reopened_at is None or reopened_at <= fork
            or (incoming.calibration or {}).get("reopened_closure") == marker
            or assertion_closure(incoming) != _marker_closure(marker)):
        return
    for name in ("status", "superseded_by", "valid_to", "expired_at"):
        setattr(incoming, name, copy.deepcopy(getattr(stored, name)))


def hold_assertion_closure(incoming: Assertion, stored: Assertion | None, *, reopen: bool = False) -> None:
    """Keep a stored row's end when ``incoming`` re-upserts its id (all three engines call this first).

    An upsert may set or tighten ``valid_to`` / ``expired_at`` and close a row further, but a stale copy
    never clears an end or revives a closed status: only ``reopen=True`` (the explicit un-supersede path) does.
    A reopen records the closure it cleared (``reopened_closure``) so a merge can carry it (``merge_carries_reopen``).
    A row erasure scrubbed is final: no copy, reopening or not, brings back its text, sources or status.
    """
    if stored is None:
        return
    if (stored.calibration or {}).get("dependency_erased"):
        for name in ("subject", "predicate", "object", "scope", "calibration", "source_evidence_cids",
                     "status", "valid_to", "expired_at", "superseded_by"):
            setattr(incoming, name, copy.deepcopy(getattr(stored, name)))
        return
    # The last reopen stays recorded however the row is rewritten, so a stale copy cannot replay it.
    if (kept_marker := (stored.calibration or {}).get("reopened_closure")) and not (
            incoming.calibration or {}).get("reopened_closure"):
        incoming.calibration = {**(incoming.calibration or {}), "reopened_closure": kept_marker}
    if reopen:
        cleared = assertion_closure(stored)
        if cleared is not None and assertion_closure(incoming) is None:
            # A merge carries the branch's own marker (and its time); a fresh reopen is stamped now.
            carried = (incoming.calibration or {}).get("reopened_closure")
            marker = carried if (carried != kept_marker and _marker_closure(carried) == cleared) else {
                **cleared, "reopened_at": utc_now().isoformat()}
            incoming.calibration = {**(incoming.calibration or {}), "reopened_closure": marker}
        return
    for name in ("valid_to", "expired_at"):
        kept, new = _to_utc_opt(getattr(stored, name)), _to_utc_opt(getattr(incoming, name))
        if kept is not None and (new is None or new > kept):
            setattr(incoming, name, getattr(stored, name))
    start, end = _to_utc_opt(incoming.valid_from), _to_utc_opt(incoming.valid_to)
    if start is not None and end is not None and start >= end and end == _to_utc_opt(stored.valid_to):
        incoming.valid_from = stored.valid_from  # a held end closes the stored interval: never invert it
    if stored.status not in {"candidate", "active", "contested"} and incoming.status in {"candidate", "active", "contested"}:
        incoming.status, incoming.superseded_by = stored.status, stored.superseded_by


def _rebalance_contested(items: list[Assertion]) -> None:
    total = sum(max(item.confidence, 0.01) for item in items)
    for item in items:
        item.calibration["hypothesis_prob"] = max(item.confidence, 0.01) / total


def upsert_assertion_transition(
    incoming: Assertion,
    branch: str,
    *,
    holders: Sequence[Assertion],
    sync_relations: Callable[[str, str, str, datetime | None, Sequence[str] | None], None],
    apply_reality_monitoring: Callable[[Assertion], None],
    apply_schema_fast_path: Callable[[Assertion, str], None],
    now: datetime | None = None,
    audit: bool = True,
    row_snapshot: Callable[[Assertion], dict[str, Any]] | None = None,
    union_sources: Callable[[Any, Any], list[Any]] | None = None,
) -> tuple[str, Assertion | None, list[tuple[str, str, dict[str, Any], int | None]]]:
    """Execute assertion conflict/reinforce/insert state transitions.

    Returns ``(result_id, inserted_assertion_or_none, emitted_audits)`` where
    each emitted audit is ``(op, target_id, diff, trust_tier)``.
    Existing ``holders`` are mutated in place (contest/supersede/reinforce).
    """
    incoming.transaction_time = utc_now() if now is None else now
    requested_status = incoming.status
    incoming.status = "active" if incoming.status == "candidate" else incoming.status
    apply_reality_monitoring(incoming)
    apply_schema_fast_path(incoming, requested_status)
    peers = (
        list(holders) if incoming.status in {"active", "contested"} else []
    )
    replacement_id = assertion_replacement_id(
        incoming.calibration,
        {item.id for item in peers},
        replayed_calibration=next(
            (item.calibration for item in peers if item.id == incoming.id), None
        ),
    )
    same = [item for item in peers if assertions_same_value(item, incoming)]
    conflicts = [
        item
        for item in peers
        if not assertions_same_value(item, incoming)
        and (replacement_id is not None or not same)
        and (
            item.id == replacement_id
            if replacement_id is not None
            else assertions_conflict(item, incoming)
        )
    ]
    successor_id = (
        max(same, key=lambda item: item.confidence).id if same else incoming.id
    )
    emitted_audits: list[tuple[str, str, dict[str, Any], int | None]] = []
    if conflicts:
        current = min(
            conflicts,
            key=lambda item: (revision_rank(item.trust_tier), -item.valid_from.timestamp()),
        )
        inc_vf = _to_utc_opt(incoming.valid_from) or datetime.min.replace(tzinfo=UTC)
        cur_vf = _to_utc_opt(current.valid_from) or datetime.min.replace(tzinfo=UTC)
        if revision_rank(incoming.trust_tier) < revision_rank(current.trust_tier):
            incoming.version = current.version + 1
            incoming.justification_id = new_id()
            op = "upsert_assertion.trust_supersede"
        elif revision_rank(incoming.trust_tier) > revision_rank(current.trust_tier):
            incoming.status = "superseded"
            incoming.superseded_by = current.id
            op = "upsert_assertion.trust_rejected"
        elif inc_vf > cur_vf:
            incoming.version = current.version + 1
            incoming.justification_id = new_id()
            op = "upsert_assertion.supersede"
        elif inc_vf == cur_vf:
            current.status = "contested"
            incoming.status = "contested"
            incoming.justification_id = current.justification_id or new_id()
            _rebalance_contested([current, incoming])
            op = "upsert_assertion.contest"
        else:
            incoming.status = "superseded"
            incoming.valid_to = current.valid_from
            op = "upsert_assertion.historical_superseded"
        if op in {"upsert_assertion.supersede", "upsert_assertion.trust_supersede"}:
            for loser in conflicts:
                loser.valid_to = (
                    incoming.valid_from
                    if inc_vf > (_to_utc_opt(loser.valid_from) or cur_vf)
                    else loser.valid_from + timedelta(microseconds=1)
                )
                loser.status = "superseded"
                loser.superseded_by = successor_id
                sync_relations(
                    loser.subject,
                    loser.predicate,
                    loser.object,
                    loser.valid_to,
                    loser.source_evidence_cids if loser.user_id is not None else None,
                )
        elif op == "upsert_assertion.historical_superseded":
            sync_relations(
                incoming.subject,
                incoming.predicate,
                incoming.object,
                incoming.valid_to,
                incoming.source_evidence_cids if incoming.user_id is not None else None,
            )
        if audit:
            emitted_audits.append(
                (
                    op,
                    incoming.id,
                    {
                        "conflict_with": current.id,
                        "source_evidence_cids": incoming.source_evidence_cids,
                    },
                    incoming.trust_tier,
                )
            )

    if (
        requested_status == "superseded"
        and incoming.valid_to is not None
        and not any(
            item.id != incoming.id and assertions_same_value(item, incoming)
            for item in holders
        )
    ):
        sync_relations(
            incoming.subject,
            incoming.predicate,
            incoming.object,
            incoming.valid_to,
            incoming.source_evidence_cids if incoming.user_id is not None else None,
        )

    if same and (replacement_id is None or incoming.status != "superseded"):
        winner = max(same, key=lambda item: item.confidence)
        before = (
            row_snapshot(winner)
            if (audit and row_snapshot is not None)
            else (copy.deepcopy(winner.to_dict()) if audit else None)
        )
        winner.access_policy = merge_access_policies(
            [winner.access_policy, incoming.access_policy],
            tenant_id=winner.tenant_id,
        )
        winner.confidence = max(winner.confidence, incoming.confidence)
        confirms = bool(set(incoming.source_evidence_cids) - set(winner.source_evidence_cids))
        # A newer, equally trusted restatement keeps the user's latest spelling.
        if (winner.object != incoming.object and incoming.trust_tier <= winner.trust_tier
                and (_to_utc_opt(incoming.valid_from) or datetime.min.replace(tzinfo=UTC))
                >= (_to_utc_opt(winner.valid_from) or datetime.min.replace(tzinfo=UTC))):
            winner.object = incoming.object
        if union_sources is not None:
            winner.source_evidence_cids = union_sources(
                winner.source_evidence_cids, incoming.source_evidence_cids
            )
        else:
            winner.source_evidence_cids = intern_cids(
                sorted(
                    set(winner.source_evidence_cids)
                    | set(incoming.source_evidence_cids)
                )
            )
        winner.trust_tier = more_trusted(winner.trust_tier, incoming.trust_tier)
        winner.last_accessed = utc_now() if now is None else now
        apply_reality_monitoring(winner)
        fast_path = winner.calibration.get("schema_fast_path")
        if (winner.status == "contested" and isinstance(fast_path, dict)
                and fast_path.get("reason") == "uncorroborated_but_congruent"):
            # Re-run the gate over the merged sources; it re-contests if support is still thin.
            winner.status = "active"
            apply_schema_fast_path(winner, "active")
        inc_vf = _to_utc_opt(incoming.valid_from) or datetime.min.replace(tzinfo=UTC)
        if confirms:
            last = _to_utc_opt(parse_dt(winner.calibration.get("last_confirmed_at")))
            winner.calibration = {**winner.calibration,
                                  "last_confirmed_at": max(inc_vf, last or inc_vf).isoformat()}
        rivals = [item for item in peers if item.status == "contested" and item is not winner
                  and not assertions_same_value(item, winner) and assertions_conflict(item, winner)]
        # A later, independently sourced mention of one side settles a contest it is trusted to settle.
        if (rivals and confirms and incoming.status != "contested"
                and revision_rank(incoming.trust_tier) <= min(revision_rank(item.trust_tier) for item in rivals)
                and all(inc_vf > (_to_utc_opt(item.valid_from) or inc_vf) for item in rivals)):
            winner.status = "active"
            winner.calibration = {key: value for key, value in winner.calibration.items() if key != "hypothesis_prob"}
            for rival in rivals:
                rival.status, rival.superseded_by, rival.valid_to = "superseded", winner.id, incoming.valid_from
                sync_relations(
                    rival.subject,
                    rival.predicate,
                    rival.object,
                    rival.valid_to,
                    rival.source_evidence_cids if rival.user_id is not None else None,
                )
            if audit:
                emitted_audits.append((
                    "upsert_assertion.contest_resolved",
                    winner.id,
                    {"resolved_by": incoming.id, "superseded": [item.id for item in rivals],
                     "source_evidence_cids": incoming.source_evidence_cids},
                    incoming.trust_tier,
                ))
        if audit:
            after = (
                row_snapshot(winner)
                if row_snapshot is not None
                else copy.deepcopy(winner.to_dict())
            )
            emitted_audits.append(
                (
                    "upsert_assertion.noop_or_reinforce",
                    winner.id,
                    {
                        "before": before,
                        "after": after,
                        "source_evidence_cids": winner.source_evidence_cids,
                    },
                    winner.trust_tier,
                )
            )
        return winner.id, None, emitted_audits

    if audit:
        emitted_audits.append(
            (
                "upsert_assertion",
                incoming.id,
                {
                    "statement": incoming.statement(),
                    "status": incoming.status,
                    "source_evidence_cids": incoming.source_evidence_cids,
                },
                incoming.trust_tier,
            )
        )
    return incoming.id, incoming, emitted_audits


class _EngineCommonMixin:
    """Shared retrieval, calibration, reality-monitoring, and convenience methods."""

    _rrf_annotate_channel_scores: bool = False

    def _purge_erased_embedding_cache(self: Any) -> None:
        purge = getattr(self.adapters.embedding, "purge_cache", None)
        if purge is not None:
            try:
                purge()
            except Exception:  # Cache cleanup cannot undo durable erasure.
                logger.warning(
                    "embedding cache purge failed after source erasure", exc_info=True
                )

    def __enter__(self: Any) -> Any:
        return self

    def __exit__(self: Any, *_exc_info: object) -> None:
        self.close()

    def retrieve(
        self: Any,
        query: str,
        tenant_id: str,
        branch: str = "main",
        deep: bool = False,
        filt: dict[str, Any] | None = None,
        *,
        record_access: bool = True,
    ) -> RetrievalResult:
        result = run_retrieval_pipeline(
            self,
            query=query,
            tenant_id=tenant_id,
            branch=branch,
            deep=deep,
            filt=filt,
            policy=self.policy,
            record_access=record_access,
        )
        channels = result.explain.setdefault("channels", {})
        for name in MEMORY_CHANNELS:
            count = sum(
                1
                for hit in result.hits
                if hit.channel == name or name in str(hit.channel).split("+")
            )
            if count:
                channels[name] = count
        if (
            query_mode_from_filter(filt) != GLOBAL_SENSEMAKING_MODE
            and isinstance(filt, dict)
            and filt.get("assembly") == "marginal_gain"
        ):
            selected, used = marginal_gain_cutoff(
                result.hits,
                token_budget=int(self.policy.token_budget),
            )
            result.hits = selected
            result.used_tokens = used
            result.explain["assembly"] = {
                "mode": "marginal_gain",
                "selected": len(selected),
                "used_tokens": used,
            }
        if result.uncertainty_note is None:
            result.uncertainty_note = currency_staleness_note(
                query,
                result.hits,
                instant=read_instant(filt),
                stale_after_days=self.policy.currency_stale_after_days,
            )
        access_note = owner_scope_read_note(filt)
        if access_note:
            result.explain["access_note"] = access_note
        return result

    def retrieve_with_route(
        self: Any,
        query: str,
        tenant_id: str,
        branch: str = "main",
        filt: dict[str, Any] | None = None,
        *,
        ctx: dict[str, Any] | None = None,
        record_access: bool = True,
    ) -> RetrievalResult:
        """Route then retrieve — replaces a hardcoded ``deep`` bool (§30.4 / #29)."""
        route_ctx: dict[str, Any] = {}
        if isinstance(filt, dict):
            route_ctx.update(filt)
        if isinstance(ctx, dict):
            route_ctx.update(ctx)
        plan = route(query, route_ctx)
        result = self.retrieve(
            query=query,
            tenant_id=tenant_id,
            branch=branch,
            deep=(plan.mode == "deep"),
            filt=filt,
            record_access=record_access,
        )
        result.explain["route"] = plan.to_dict()
        return result

    def deep_search(
        self: Any,
        query: str,
        tenant_id: str,
        branch: str = "main",
        filt: dict[str, Any] | None = None,
    ) -> RetrievalResult:
        return self.retrieve(
            query=query, tenant_id=tenant_id, branch=branch, deep=True, filt=filt
        )

    def explain(self: Any, query: str, tenant_id: str, branch: str = "main") -> dict[str, Any]:
        return self.retrieve(query=query, tenant_id=tenant_id, branch=branch, deep=True).to_dict()

    def correct(
        self: Any,
        tenant_id: str,
        user_id: str,
        subject: str,
        predicate: str,
        object_value: str,
        correction_text: str,
        branch: str = "main",
        confidence: float = 0.95,
    ) -> str:
        cid = self.append_evidence(
            Evidence(
                tenant_id=tenant_id,
                user_id=user_id,
                actor="user",
                source_type="correction",
                content=correction_text,
                trust_tier=0,
                access_policy={"tenant": tenant_id},
            ),
            branch=branch,
        )
        return self.upsert_assertion(
            Assertion(
                tenant_id=tenant_id,
                user_id=user_id,
                subject=subject,
                predicate=predicate,
                object=object_value,
                confidence=confidence,
                source_evidence_cids=[cid],
                status="active",
                trust_tier=0,
                access_policy={"tenant": tenant_id},
            ),
            branch=branch,
        )

    def export_tenant_filtered(
        self: Any, tenant_id: str, access_context: dict[str, Any], ids: set[str] | None = None
    ) -> dict[str, Any]:
        return filter_export_for_context(
            self.export_tenant(tenant_id)
            if ids is None
            else self.export_tenant(tenant_id, ids),
            {**dict(access_context or {}), "tenant_id": tenant_id},
            policy_max_sensitivity=self.policy.max_sensitivity,
            evidence_gate=lambda row: derived_evidence_readable(
                self,
                row,
                tenant_id=tenant_id,
                branch=str(row.get("branch") or "main"),
                filt={**dict(access_context or {}), "tenant_id": tenant_id},
                policy=self.policy,
            ),
        )

    def to_json(self: Any) -> str:
        return json.dumps(self.export_all(), indent=2, sort_keys=True)

    def assemble_system_prompt(
        self: Any, *, tenant_id: str, hits: Any, sink: str = "system_prompt"
    ) -> str:
        """§31 RAIL-6 serve-time sink guard: ``untrusted_to_system_prompt`` forbidden."""
        return assemble_guarded_system_prompt(
            hits or [], sink=str(sink).strip().lower()
        )

    def _rrf(
        self: Any,
        ranked_lists: list[list[Hit]],
        k: int,
        *,
        channel_weights: Mapping[str, float] | None = None,
    ) -> list[Hit]:
        return rrf_fuse(
            ranked_lists,
            k,
            rrf_k=self.policy.rrf_k,
            annotate_channel_scores=getattr(self, "_rrf_annotate_channel_scores", True),
            channel_weights=channel_weights,
        )

    def set_isotonic_calibrator(
        self,
        tenant_id: str,
        calibrator: IsotonicCalibrator,
        *,
        memory_type: str = "fact",
    ) -> None:
        if not isinstance(calibrator, IsotonicCalibrator):
            raise TypeError("calibrator must be an IsotonicCalibrator")
        store = getattr(self, "_isotonic_calibrators", None)
        if store is None:
            store = {}
            setattr(self, "_isotonic_calibrators", store)
        store[(str(tenant_id), str(memory_type or "fact"))] = calibrator

    def _isotonic_for(
        self, tenant_id: str, memory_type: str = "fact"
    ) -> IsotonicCalibrator | None:
        store = getattr(self, "_isotonic_calibrators", None)
        if not isinstance(store, Mapping):
            return None
        return store.get((str(tenant_id), str(memory_type or "fact")))

    @staticmethod
    def _calibration_explain(
        calibration: CalibrationSet | None, threshold: float
    ) -> dict[str, Any]:
        if calibration is None:
            return {
                "source": "policy",
                "memory_type": "fact",
                "threshold": threshold,
                "nonconformity": "per_example",
            }
        return {
            "source": "conformal",
            "memory_type": calibration.memory_type,
            "threshold": threshold,
            "target_coverage": calibration.target_coverage,
            "scores": len(calibration.scores),
            "nonconformity": "per_example",
        }

    @staticmethod
    def _mark_retrieved_text_as_data(hits: list[Hit]) -> list[Hit]:
        for hit in hits:
            hit.metadata = {
                **hit.metadata,
                "retrieved_text": sanitize_retrieved_text(hit.text, hit.trust_tier),
            }
        return hits

    @staticmethod
    def _dedup_expanded_hits(hits: list[Hit]) -> list[Hit]:
        """Avoid duplicate (kind, id) when a derived item already has a stored embedding."""
        best: dict[tuple[str, str], Hit] = {}
        order: list[tuple[str, str]] = []
        for hit in hits:
            key = (hit.kind, hit.id)
            prev = best.get(key)
            if prev is None:
                best[key] = hit
                order.append(key)
            elif (
                bool(hit.metadata.get("stored_embedding_used"))
                and not bool(prev.metadata.get("stored_embedding_used"))
            ) or (
                bool(hit.metadata.get("stored_embedding_used"))
                == bool(prev.metadata.get("stored_embedding_used"))
                and hit.score > prev.score
            ):
                best[key] = hit
        return [best[key] for key in order]

    @staticmethod
    def _u_curve_order(hits: list[Hit]) -> list[Hit]:
        return u_curve_order(hits)

    @staticmethod
    def _fit_budget(hits: list[Hit], budget: int) -> tuple[list[Hit], int]:
        return fit_budget(hits, budget)

    @staticmethod
    def _confidence(
        query: str, hits: list[Hit], *, support_score: float | None = None
    ) -> float:
        if not hits:
            return 0.0
        scores = [
            max(hit.score, 0.0) if math.isfinite(hit.score) else 0.0 for hit in hits
        ]
        max_score = max(scores, default=0.0)
        weighted = 0.0
        total = 0.0
        ranked_scores = sorted(scores, reverse=True)
        for rank, (hit, score) in enumerate(zip(hits, scores, strict=True), start=1):
            relevance = score / max(max_score, 0.01)
            trust = trust_weight(hit.trust_tier)
            explicit = hit.metadata.get("confidence")
            channel_count = len(
                {
                    part
                    for part in hit.channel.split("+")
                    if part and part != "candidate"
                }
            )
            channel_support = min(channel_count / 3.0, 1.0)
            provenance_support = min(len(hit.provenance) / 3.0, 1.0)
            quality = (
                0.03
                + 0.25 * relevance
                + 0.35 * trust
                + 0.10 * channel_support
                + 0.27 * provenance_support
            )
            if explicit is not None:
                quality = 0.55 * _bounded_float(explicit, default=0.0) + 0.45 * quality
            quality *= 0.55 + 0.45 * trust
            rank_weight = (relevance + 0.01 / max(max_score, 0.01)) / rank
            weighted += max(0.0, min(1.0, quality)) * rank_weight
            total += rank_weight
        confidence = weighted / max(total, 0.01)
        if len(ranked_scores) > 1:
            margin = (ranked_scores[0] - ranked_scores[1]) / max(ranked_scores[0], 0.01)
            confidence *= 0.90 + 0.10 * max(0.0, min(1.0, margin))
        support = min(len(hits) / 3.0, 1.0)
        confidence *= 0.85 + 0.15 * support
        evidence_quality = max(0.0, min(1.0, confidence))
        if support_score is not None and not math.isfinite(support_score):
            return 0.0
        query_support_score = (
            support_score
            if support_score is not None
            else query_support(query, hits)["score"]
        )
        query_support_score = _bounded_float(query_support_score, default=0.0)
        top_raw = ranked_scores[0] if ranked_scores else 0.0
        top_strength = (
            min(1.0, math.log1p(max(0.0, top_raw)) / math.log1p(12.0))
            if top_raw > 1.0
            else max(0.25, min(1.0, top_raw))
        )
        if (
            len(hits) in (2, 3)
            and all(h.trust_tier == 0 for h in hits)
            and any(
                h.metadata.get("score_scale") in ("bm25", "reciprocal_rank")
                or "bm25" in h.channel
                for h in hits
            )
        ):
            base_conf = calibrate_retrieval_decision_confidence(
                evidence_quality,
                query_support_score,
                support_threshold=QUERY_SUPPORT_THRESHOLD,
                top_score_strength=top_strength,
            )
        elif len(hits) < 4:
            if query_support_score < QUERY_SUPPORT_THRESHOLD:
                base_conf = min(
                    evidence_quality,
                    0.05 * (query_support_score / QUERY_SUPPORT_THRESHOLD),
                )
            else:
                base_conf = evidence_quality
        else:
            base_conf = calibrate_retrieval_decision_confidence(
                evidence_quality,
                query_support_score,
                support_threshold=QUERY_SUPPORT_THRESHOLD,
                top_score_strength=top_strength,
            )
        return calibrate_neural_margin_confidence(hits, base_confidence=base_conf)[0]

    @staticmethod
    def _prediction_set_size(hits: list[Hit], threshold: float) -> int:
        """Per-example conformal set size (I8 / §7 #12) — not packet-relative."""
        return conformal_prediction_set_size_for_hits(hits, threshold=threshold)

    @staticmethod
    def _merge_schema_fast_path_reports(
        first: dict[str, Any], second: dict[str, Any]
    ) -> dict[str, Any]:
        boosted = sorted(
            set(first.get("boosted_hit_ids") or [])
            | set(second.get("boosted_hit_ids") or [])
        )
        reasons: dict[str, Any] = {}
        if isinstance(first.get("reasons"), dict):
            reasons.update(first["reasons"])
        if isinstance(second.get("reasons"), dict):
            reasons.update(second["reasons"])
        return {
            "applied": bool(first.get("applied")) or bool(second.get("applied")),
            "boost": second.get("boost", first.get("boost")),
            "boosted_hit_ids": boosted,
            "reasons": reasons,
            "passes": [first, second],
        }

    @staticmethod
    def _normalise_reality_class(value: object) -> str | None:
        return normalise_reality_class(value)

    @classmethod
    def _projection_reality_monitoring_from_calibration(
        cls, calibration: dict[str, Any]
    ) -> dict[str, Any]:
        monitoring = (
            calibration.get("reality_monitoring")
            if isinstance(calibration, dict)
            else None
        )
        if isinstance(monitoring, dict):
            normalized = (
                cls._normalise_reality_class(monitoring.get("reality_class"))
                or "unknown"
            )
            return {**monitoring, "reality_class": normalized}
        normalized = cls._normalise_reality_class(
            monitoring
        ) or cls._normalise_reality_class(
            calibration.get("reality_class") if isinstance(calibration, dict) else None
        )
        return {
            "source": "legacy_or_unclassified_projection",
            "applied": False,
            "reality_class": normalized or "unknown",
        }

    @classmethod
    def _classify_evidence_reality(cls, ev: Evidence) -> str:
        return classify_evidence_reality(ev)

    @staticmethod
    def _has_self_generated_ancestor(metadata: dict[str, Any]) -> bool:
        return has_self_generated_ancestor(metadata)

    @staticmethod
    def _aggregate_reality_classes(classes: list[str]) -> str:
        normalized = [item for item in classes if item]
        if not normalized:
            return "unknown"
        if all(item == "grounded" for item in normalized):
            return "grounded"
        if "self_generated" in normalized:
            return "self_generated"
        if "simulated" in normalized:
            return "simulated"
        if "externally_suggested" in normalized:
            return "externally_suggested"
        return "unknown"

    @staticmethod
    def _shadow_reality_monitor_tag(
        monitor: RealityMonitor, hit: Hit
    ) -> dict[str, Any]:
        metadata = hit.metadata if isinstance(hit.metadata, dict) else {}
        tag = monitor.tag(
            source_type=str(metadata.get("source_type") or hit.kind),
            actor=str(metadata.get("actor") or ""),
            trust_tier=int(hit.trust_tier),
            metadata={"reality_class": metadata.get("reality_class")},
            provenance_count=len(hit.provenance),
        )
        explicit_class = (
            str(metadata.get("reality_class") or "").strip().lower().replace("-", "_")
        )
        source_type = str(metadata.get("source_type") or hit.kind).strip().lower()
        preserve_simulated = explicit_class in {"simulated", "simulation"} and (
            hit.kind == "assertion"
            or any(
                marker in source_type
                for marker in ("simulation", "synthetic", "generated", "hypothesis")
            )
        )
        reality_class = "simulated" if preserve_simulated else tag.reality_class
        return {
            "reality_class": reality_class,
            "confidence": tag.confidence,
            "calibrated": tag.calibrated,
            "signals": tag.signals,
        }

    @staticmethod
    def _hit_source_evidence_cids(hit: Hit) -> list[str]:
        raw = hit.metadata.get("source_evidence_cids")
        if isinstance(raw, list | tuple):
            if type(raw) is CidList:
                return _normalized_sources(raw)
            return [str(cid) for cid in raw if str(cid)]
        if isinstance(raw, str) and raw:
            return [raw]
        if type(hit.provenance) is CidList:
            return _normalized_sources(hit.provenance)
        return [str(cid) for cid in hit.provenance if str(cid)]

    @staticmethod
    def _independent_source_key_from_evidence(ev: Evidence) -> str:
        return independent_source_key_from_evidence(ev)

    def _independent_corroboration_report_from_evidence(
        self: Any, rows: Sequence[Evidence], *, missing_cids: Sequence[str] = ()
    ) -> dict[str, Any]:
        return independent_corroboration_report_from_evidence(
            rows, missing_cids=missing_cids
        )

    def _standing_signals_for_hit(
        self: Any, hit: Hit, reality_class: str
    ) -> dict[str, Any]:
        activation = (
            hit.metadata.get("activation") if isinstance(hit.metadata, dict) else {}
        )
        lifecycle = (
            hit.metadata.get("lifecycle") if isinstance(hit.metadata, dict) else {}
        )
        lifecycle = lifecycle if isinstance(lifecycle, dict) else {}
        earned_autonomy = (
            hit.metadata.get("earned_autonomy")
            if isinstance(hit.metadata, dict)
            else {}
        )
        earned_autonomy = earned_autonomy if isinstance(earned_autonomy, dict) else {}
        source_cids = self._hit_source_evidence_cids(hit)
        if hit.kind == "evidence" and hit.id:
            source_cids = sorted(set(source_cids + [hit.id]))
        corroboration = self._corroboration_for_hit_sources(
            tenant_id=hit.tenant_id,
            branch=hit.branch,
            source_evidence_cids=source_cids,
        )
        meta = dict(hit.metadata) if isinstance(hit.metadata, dict) else {}
        meta["independent_corroboration"] = corroboration
        return {
            "reality_class": reality_class,
            "trust_tier": hit.trust_tier,
            "calibrated_confidence": fuse_calibrated_confidence_from_hit(
                metadata=meta,
                reality_class=reality_class,
                trust_tier=int(hit.trust_tier) if hit.trust_tier is not None else 5,
            ),
            "corroboration_count": len(source_cids),
            "independent_corroboration_count": corroboration[
                "independent_corroboration_count"
            ],
            "independent_corroboration_weight": corroboration[
                "independent_corroboration_weight"
            ],
            "self_generated_corroboration_count": corroboration[
                "self_generated_corroboration_count"
            ],
            "rejected_corroboration_count": corroboration[
                "rejected_corroboration_count"
            ],
            "contradiction_pressure": 1.0
            if hit.metadata.get("status") == "contested"
            else 0.0,
            "groundedness_decay": lifecycle.get(
                "decay", lifecycle.get("groundedness_decay", 0.0)
            ),
            "activation": activation.get("score")
            if isinstance(activation, dict)
            else 0.0,
            # Forgetter rows carry a predicted utility; legacy ones only a pass-inflated salience.
            "lifecycle_salience": lifecycle.get("utility", 0.0)
            if lifecycle.get("updated_by") == "consolidation.forgetter"
            else lifecycle.get("salience", 0.0),
            "birth_groundedness": earned_autonomy.get(
                "birth_groundedness",
                hit.metadata.get("birth_groundedness")
                if isinstance(hit.metadata, dict)
                else None,
            ),
        }

    def _apply_standing_scores(self: Any, hits: list[Hit]) -> list[Hit]:
        weighted: list[Hit] = []
        for hit in hits:
            reality_class = (
                self._normalise_reality_class(hit.metadata.get("reality_class"))
                or "unknown"
            )
            score = standing(self._standing_signals_for_hit(hit, reality_class))
            multiplier = 0.75 + 0.20 * score.groundedness + 0.05 * score.salience
            source_cids = self._hit_source_evidence_cids(hit)
            if hit.kind == "evidence" and hit.id:
                source_cids = sorted(set(source_cids + [hit.id]))
            metadata = {
                **hit.metadata,
                "standing": score.to_dict(),
                "standing_rank_multiplier": round(multiplier, 6),
                "standing_observability": standing_observability_record(
                    target_id=hit.id,
                    kind=hit.kind,
                    tenant_id=hit.tenant_id,
                    branch=hit.branch,
                    source_evidence_cids=source_cids,
                    score=score,
                    surface="retrieval.rank",
                ),
            }
            weighted.append(
                Hit(
                    id=hit.id,
                    kind=hit.kind,
                    tenant_id=hit.tenant_id,
                    branch=hit.branch,
                    text=hit.text,
                    score=max(hit.score, 0.0) * multiplier,
                    channel=hit.channel,
                    provenance=_shared_or_copy(hit.provenance),
                    trust_tier=hit.trust_tier,
                    sensitivity=hit.sensitivity,
                    metadata=metadata,
                )
            )
        return sorted(weighted, key=lambda item: item.score, reverse=True)

    def _reality_monitoring_report(self: Any, hits: list[Hit]) -> dict[str, Any]:
        risky = {"self_generated", "simulated", "externally_suggested"}
        ungrounded = risky | {"unknown"}
        counts: dict[str, int] = {}
        grounded_cids: set[str] = set()
        risky_hit_ids: list[str] = []
        shadow_tags: dict[str, dict[str, Any]] = {}
        standing_rows: list[dict[str, Any]] = []
        monitor = RealityMonitor()
        for index, hit in enumerate(hits):
            raw = hit.metadata.get("reality_class")
            reality_class = self._normalise_reality_class(raw) or "unknown"
            counts[reality_class] = counts.get(reality_class, 0) + 1
            tag = self._shadow_reality_monitor_tag(monitor, hit)
            shadow_tags[hit.id or f"{hit.kind}:{index}"] = tag
            if reality_class == "grounded":
                grounded_cids.update(str(cid) for cid in hit.provenance if cid)
                if hit.kind == "evidence" and hit.id:
                    grounded_cids.add(hit.id)
            elif reality_class in ungrounded:
                risky_hit_ids.append(hit.id)
            score = standing(self._standing_signals_for_hit(hit, reality_class))
            standing_rows.append(
                {
                    "hit_id": hit.id or f"{hit.kind}:{index}",
                    "kind": hit.kind,
                    "authority": score.authority,
                    "groundedness": score.groundedness,
                    "salience": score.salience,
                    "standing_fn_version": score.standing_fn_version,
                    "reality_class": reality_class,
                    "explain": score.explain,
                }
            )
        hit_count = len(hits)
        grounded = counts.get("grounded", 0)
        ungrounded_only = (
            hit_count > 0
            and grounded == 0
            and any(counts.get(item, 0) for item in ungrounded)
        )
        standing_report = standing_abstention_report(standing_rows)
        standing_report["p1_mirror"] = {
            "boolean_ungrounded_only": ungrounded_only,
            "standing_ungrounded_only": standing_report["abstention_gate"]["active"],
            "zero_divergence": standing_report["abstention_gate"]["active"]
            is ungrounded_only,
        }
        standing_report["legacy_reality_monitoring"] = {
            "ungrounded_only": ungrounded_only,
            "explain_only": True,
        }
        return {
            "applied": True,
            "classes": counts,
            "grounded_hit_count": grounded,
            "grounded_source_count": len(grounded_cids),
            "risky_hit_ids": risky_hit_ids,
            "ungrounded_only": ungrounded_only,
            "shadow_only": False,
            "critical_path": True,
            "abstention_gate": {
                "critical_path": True,
                "shadow_only": False,
                "trigger": "ungrounded_only",
                "active": ungrounded_only,
            },
            "shadow_source": "RealityMonitor",
            "shadow_tags_shadow_only": True,
            "shadow_tags_critical_path": False,
            "shadow_tags": shadow_tags,
            "standing": standing_report,
        }

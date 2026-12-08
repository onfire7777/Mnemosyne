"""Local Mnemosyne engine implementation."""

from __future__ import annotations

import copy
import heapq
import json
import os
import secrets
import threading
import weakref
from collections import OrderedDict, defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping
from functools import lru_cache
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import fields as dataclass_fields
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, Sequence, runtime_checkable

from mnemosyne import text as text_kernels
from mnemosyne.assertion_semantics import (
    assertion_predicate_key,
)
from mnemosyne.access_policy import (
    VECTOR_PARTITION_PUBLIC,
    apply_relation_redactions,
    apply_statement_redactions,
    apply_text_redactions,
    effective_max_sensitivity,
    evidence_expiry_deadline,
    may_embed_item,
    may_read_item,
    may_use_stored_embedding,
    merge_access_policies,
    validate_access_policy,
    vector_partition_for_item,
)
from mnemosyne.algorithms import (
    mmr_select,
    ppr_power_iteration,
)
from mnemosyne.calibration import (
    CalibrationSet,
    IsotonicCalibrator,
    copy_confidence_metadata,
)
from mnemosyne._temporal_anchors import (
    anchor_reference_time,
    extract_write_time_temporal_anchors,
    extract_write_time_temporal_intervals,
    lexical_index_text_for_hit,
    normalize_temporal_anchors,
    normalize_temporal_intervals,
    valid_source_timezone,
)
from mnemosyne.branch_index import BranchIndexedStore, indexed
from mnemosyne.canary_overlay import CanaryOverlayMixin, _relation_group_keys
from mnemosyne.cid_lists import (
    CidList,
    SharedMap,
    bump_evidence_epoch,
    evidence_caching_safe,
    evidence_epoch,
    intern_cids,
    shared_map,
)
from mnemosyne.ids import content_cid, evidence_cid, evidence_unscoped_cid, new_id
from mnemosyne.document_storage import (
    DocumentConflict,
    document_key,
    document_records_equivalent,
    prepare_document_save,
    scrub_document_record,
    validate_document_record,
    validate_document_sources,
)
from mnemosyne.journal import CIDJournal, journal_filename
from mnemosyne.mental_model_storage import (
    MentalModelConflict,
    expected_version as validate_model_version,
    invalidate_record as invalidate_model_record,
    record_affected as record_affected_model,
    json_copy as copy_model_json,
    model_key,
    prepare_save as prepare_model_save,
    cited_cids as cited_model_cids,
    scrub_erased as scrub_erased_model,
    validate_record as validate_model_record,
)
from mnemosyne.models import (
    Assertion,
    Contradiction,
    Evidence,
    Hit,
    Justification,
    MergeReport,
    OPERATIONAL_SOURCE_TYPES,
    Preference,
    Relation,
    RetrievalResult,
    dt_to_json,
    iso_utc,
    parse_dt,
    utc_now,
    is_passage,
)
from mnemosyne.observations import (
    Observation,
    reconcile_observation,
)
from mnemosyne.knowledge_pages import (
    CustodyNotFoundError,
    KnowledgePage,
    KnowledgePageConflict,
    page_visible_to,
    validate_knowledge_page_path,
    verify_knowledge_page_acyclic_custody,
)
from mnemosyne.passages import SEGMENT_MIN_CHARS
from mnemosyne.policy import OperatingPolicy
from mnemosyne.privacy import ErasureMode
from mnemosyne.retrieval_maintenance import _embed_text_for_partition, embed_missing
from mnemosyne.retrieval import (
    DENSE_BACKGROUND_ROWS,
    embedding_space_id,
    is_hashing_embedding_provider,
    stored_vector_in_space,
    stored_vector_stale,
    dense_background,
    _spans_calendar_period,
    derived_evidence_readable,
    evidence_current_for_context,
    projection_sources_readable,
    filter_derived_adapter_hits,
    is_derived_evidence,
    read_evidence_for_context,
    HashingEmbeddingProvider,
    LocalSimilarityReranker,
    RetrievalAdapters,
    embed_query,
    is_raptor_summary_item,
    is_retired_summary_metadata,
    scored_channel_for_hit,
    validate_adapter_hit_scope,
)
from mnemosyne.security import (
    TrustTier,
    is_write_tainted,
    trust_weight,
)
from mnemosyne.erasure_ids import (
    build_erasure_placeholder_map,
    erasure_deletion_record_id,
    erasure_tombstone_hash,
    redact_erased_cids,
)
from mnemosyne.standing import (
    standing_erasure_cascade_report,
)
from mnemosyne.text import SparseCosine, cosine, tokenize
from mnemosyne.standing import self_generation_budget_report, source_backed_summary
from mnemosyne._engine_common import (
    hold_assertion_closure,
    keep_target_reopen,
    merge_carries_reopen,
    metadata_field_values,
    metadata_patch_affects_custody,
    MEDIA_LINEAGE_KEYS,
    RoutePlan as RoutePlan,
    _EngineCommonMixin,
    _shared_or_copy,
    _to_utc_opt,
    add_preference_transition,
    fold_restated_relation_hit,
    restated_relation_fold_key,
    apply_retrieval_access_marks,
    assertion_epistemic_metadata,
    dense_segment_metadata,
    evidence_hit_text,
    evidence_segments_storable,
    is_textless_media_without_vector,
    register_entity_transition,
    reinstate_after_erasure,
    relation_closed_with,
    route as route,
    upsert_assertion_transition,
    writer_metadata,
)
from mnemosyne._engine_custody import (
    _EngineCustodyMixin,
    check_embedding_policy as check_embedding_policy,
    derived_evidence_forget_plan,
    drop_lost_custody_observations,
    erase_manual_knowledge_pages,
    erase_observation_for_sources,
    erased_metadata,
    filter_knowledge_pages,
    format_unembedded_target,
    merge_relation_overlap_component as _merge_relation_overlap_component_impl,
    merge_relation_state as _merge_relation_state_impl,
    metadata_source_cids,
    normalise_privacy_tags as _normalise_privacy_tags,
    normalize_knowledge_page_arg,
    normalize_observation_arg,
    observation_lost_custody,
    observation_cited_cids,
    prepare_observation_for_upsert,
    prepare_privacy_backfill_plan,
    retier_audit_diff,
    validate_retier,
    privacy_backfill_access_policy as _privacy_backfill_access_policy,  # noqa: F401
    privacy_backfill_controls as _privacy_backfill_controls,  # noqa: F401
    privacy_backfill_metadata as _privacy_backfill_metadata,  # noqa: F401
    resolve_knowledge_page_lookup,
    retract_observation_for_custody,
    sources_allow_embedding as sources_allow_embedding,
    trim_metadata_source_cids,
)
from mnemosyne._engine_prospective import (
    _CONDITION_OPERATORS as _CONDITION_OPERATORS,
    _MAX_RECURRENCE_INTERVAL_SECONDS as _MAX_RECURRENCE_INTERVAL_SECONDS,
    _RECURRENCE_HISTORY_LIMIT as _RECURRENCE_HISTORY_LIMIT,
    _TRIGGER_TYPES as _TRIGGER_TYPES,
    Intention as Intention,
    ProspectiveOperatingPoint as ProspectiveOperatingPoint,
    TriggerEvaluationContext as TriggerEvaluationContext,
    _advance_intention_after_fire as _advance_intention_after_fire,
    _authorize_intention_update as _authorize_intention_update,
    _bounded_reschedule_history as _bounded_reschedule_history,
    _cancelled_intention as _cancelled_intention,
    _compare_condition as _compare_condition,
    _evaluate_trigger as _evaluate_trigger,
    _intention_request_receipt as _intention_request_receipt,
    _is_replayed_evaluation as _is_replayed_evaluation,
    _json_deep_contains as _json_deep_contains,
    _normalize_recurrence_policy as _normalize_recurrence_policy,
    _normalize_recurrence_state as _normalize_recurrence_state,
    _parse_aware_iso as _parse_aware_iso,
    _signal_cursor_key as _signal_cursor_key,
    _updated_intention as _updated_intention,
    build_cancel_audit_diff,
    build_update_audit_diff,
    canonicalize_intention as canonicalize_intention,
    evaluate_due_intentions_core,
    intention_audit_context,
    intention_audit_diff as intention_audit_diff,
    intention_fire_receipt_id as intention_fire_receipt_id,
    intention_revision as intention_revision,
    prepare_intention_cancel,
    prepare_intention_update,
    validate_intention_dependencies,
    validate_intention_evaluation_inputs,
    validate_intention_idempotency_key as validate_intention_idempotency_key,
    validate_intention_provenance_claim,
    validate_intention_retry,
)
from mnemosyne._engine_working_memory import (
    _WORKING_MEMORY_KINDS as _WORKING_MEMORY_KINDS,
    PINNED_WORKING_KINDS as PINNED_WORKING_KINDS,
    WorkingMemoryItem as WorkingMemoryItem,
    normalize_working_json as _normalize_json_value,  # noqa: F401
    select_working_items as select_working_items,
    working_audit_diff,
    working_event_id,
    working_snapshot,
)


def _candidate_time_metadata(
    created_at: Any,
    metadata: Mapping[str, Any],
    *,
    redacted: bool = False,
    text: str | None = None,
    actor: str = "user",
    source_type: str = "",
    precomputed_anchors: Sequence[str] | None = None,
    precomputed_intervals: Sequence[Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """Expose canonical dates, never arbitrary text stored under date keys.

    Event dates are source-provided content. A redacted read cannot safely
    assume they do not repeat the withheld value, even under a different key.
    The ledger's creation timestamp remains available for time-window routing.
    """

    def canonical(value: Any) -> str | None:
        if not isinstance(value, (str, datetime)):
            return None
        try:
            parsed = parse_dt(value)
            return iso_utc(parsed) if parsed is not None else None
        except (TypeError, ValueError, OverflowError):
            return None

    result: dict[str, Any] = {}
    created = canonical(created_at)
    if created is not None:
        result["_candidate_created_at"] = created
    # A caller-supplied original time is source content, so a redacted read keeps the recorded time.
    said_at = created_at if redacted else anchor_reference_time(created_at, metadata)
    if said_at is not created_at and (mentioned := canonical(said_at)) is not None:
        result["mentioned_at"] = mentioned
    source_tz = metadata.get("source_timezone")
    if valid_source_timezone(source_tz) is None:
        source_tz = None
    if source_type not in OPERATIONAL_SOURCE_TYPES:
        if redacted:
            anchors = (
                extract_write_time_temporal_anchors(
                    text, created_at=created_at, actor=actor, tz=source_tz
                )
                if text
                else []
            )
        elif precomputed_anchors is not None:
            anchors = normalize_temporal_anchors(precomputed_anchors)
        elif text:
            anchors = extract_write_time_temporal_anchors(
                text, created_at=said_at, actor=actor, tz=source_tz
            )
        else:
            anchors = []
        if precomputed_intervals is not None and not redacted:
            intervals = normalize_temporal_intervals(precomputed_intervals)
        else:
            intervals = (
                extract_write_time_temporal_intervals(
                    text, created_at=created_at if redacted else said_at, actor=actor, tz=source_tz
                )
                if text
                else []
            )
        if intervals:
            result["temporal_intervals"] = intervals
        if anchors:
            result["temporal_anchors"] = anchors
            if source_tz is not None:
                # Lets read-time anchor re-extraction use the writer's calendar day.
                result["_candidate_source_timezone"] = source_tz
    if not redacted:
        dates: dict[str, str] = {}
        local_dates: dict[str, datetime] = {}
        for name, alias in (
            ("event_start", "occurred_start"),
            ("event_end", "occurred_end"),
        ):
            supplied = (metadata.get(name), metadata.get(alias))
            for raw in supplied:
                value = canonical(raw)
                if value is not None:
                    dates[name] = value
                    local_dates[name] = (
                        raw
                        if isinstance(raw, datetime)
                        else datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    )
                    break
            else:
                # A malformed explicit end must not turn an interval into a
                # valid point. None remains an ordinary absent endpoint.
                if any(raw is not None for raw in supplied):
                    return result
        result.update(dates)
        start, end = local_dates.get("event_start"), local_dates.get("event_end")
        if (
            start is not None
            and end is not None
            and _spans_calendar_period(
                start.replace(tzinfo=None), end.replace(tzinfo=None)
            )
        ):
            # Preserve civil calendar precision before UTC normalization, including
            # months crossing DST. Never copy this marker from user metadata.
            result["_candidate_event_calendar"] = True
    return result


def _int_or_default(value: Any, *, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# Full relation-hit security (large) is needed only for relations that become hits.
_RELATION_SECURITY_MEMO_SIZE = 512
# Verdicts are two ints: one per distinct shared source list, bounded generously.
_RELATION_VERDICT_MEMO_SIZE = 1 << 17
_SECURITY_ROW_MEMO_SIZE = 1 << 18


class _RowSecurity:
    """What relation security reads from one evidence row (see _security_row_facts)."""

    __slots__ = (
        "readable",
        "expires",
        "trust_tier",
        "sensitivity",
        "reality_class",
        "security_entry",
        "root",
        "weight",
        "counts_self_generated",
        "rejected",
        "duplicate",
        "accepted",
    )

    def __init__(self) -> None:
        self.readable = False
        self.expires = False
        self.trust_tier = 0
        self.sensitivity = 0
        self.reality_class = ""
        self.security_entry: dict[str, Any] | None = None
        self.root = ""
        self.weight = 0.0
        self.counts_self_generated = False
        self.rejected: dict[str, Any] | None = None
        self.duplicate: dict[str, Any] | None = None
        self.accepted: dict[str, Any] | None = None


_ROW_MISSING = _RowSecurity()  # a CID that resolves to no row: never readable
# Retrieval-filter keys the access predicate never reads (verified against access_policy.py):
# they must not split the relation-security memo, or no canary could reuse another's result.
_SECURITY_CONTEXT_IGNORED = frozenset({"branch", "_retrieval_deep"})
# Filter keys that steer ranking, budgeting or the working-memory route but are never
# read by the candidate projection: they must not split the candidate/packed/quantized memos.
_CANDIDATE_CONTEXT_IGNORED = frozenset(
    {
        "evaluated_at",
        "working_evaluated_at",
        "token_budget",
        "query_timezone",
        "assembly",
        "_retrieval_deep",
        "working_session_id",
        "working_user_id",
        "working_agent_id",
        "_learning_policy_overrides",
    }
)


def _candidate_context_key(filt: Mapping[str, Any]) -> str:
    return repr(sorted((k, v) for k, v in filt.items() if k not in _CANDIDATE_CONTEXT_IGNORED))


def _no_json(value: Any) -> Any:
    raise TypeError(f"not JSON: {type(value).__name__}")


def _access_context_key(context: Mapping[str, Any] | None) -> str | None:
    """A stable key for the access context, or None when it cannot be keyed exactly."""
    if not context:
        return ""
    try:
        return json.dumps(
            {
                str(key): value
                for key, value in context.items()
                if key not in _SECURITY_CONTEXT_IGNORED
            },
            sort_keys=True,
            default=_no_json,
        )
    except (TypeError, ValueError):
        return None


def _policy_expires(access_policy: Any, metadata: Any = None) -> bool:
    """Whether a source's readability can depend on an explicit expiry."""
    return evidence_expiry_deadline(access_policy, metadata) is not None


@lru_cache(maxsize=1 << 18)
def _node_tokens(node_lower: str) -> frozenset[str]:
    """``set(tokenize(node_lower))`` as a cached frozenset (tokenize is pure)."""
    return frozenset(tokenize(node_lower))


# Memos keyed by a set of CIDs hold large keys and results: keep few (a batch shares one set).
_SET_MEMO_SIZE = 64
# id(shared list) -> (the list, its CID set); equal sets are one interned frozenset.
_SOURCE_SETS: dict[int, tuple[CidList, frozenset[str]]] = {}
_SOURCE_SETS_SIZE = 1 << 16
_INTERNED_SETS: dict[frozenset[str], frozenset[str]] = {}
_INTERNED_SETS_SIZE = 256


def _source_set(values: Any) -> frozenset[str]:
    """``frozenset(str(c) for c in values if c)`` - cached per shared list, equal sets shared."""
    shared = type(values) is CidList
    if shared:
        entry = _SOURCE_SETS.get(id(values))
        if entry is not None and entry[0] is values:
            return entry[1]
    result = frozenset(str(item) for item in values if item)
    found = _INTERNED_SETS.get(result)
    if found is None:
        _INTERNED_SETS[result] = result
        while len(_INTERNED_SETS) > _INTERNED_SETS_SIZE:
            del _INTERNED_SETS[next(iter(_INTERNED_SETS))]
    else:
        result = found
    if shared:
        _SOURCE_SETS[id(values)] = (values, result)
        while len(_SOURCE_SETS) > _SOURCE_SETS_SIZE:
            del _SOURCE_SETS[next(iter(_SOURCE_SETS))]
    return result


# id(shared list) -> (the list, frozenset of its raw members)
_MEMBER_SETS: dict[int, tuple[CidList, frozenset[Any]]] = {}
_MEMBER_SETS_SIZE = 1 << 14
# member set -> the shared sorted list of those members
_SORTED_MEMBERS: dict[frozenset[Any], list[Any]] = {}
_SORTED_MEMBERS_SIZE = 256
# (id(left), id(right)) -> (left, right, their sorted union) for shared lists
_SOURCE_UNIONS: dict[tuple[int, int], tuple[CidList, CidList, list[Any]]] = {}
_SOURCE_UNIONS_SIZE = 1 << 14


def _member_set(values: Any) -> frozenset[Any]:
    """``frozenset(values)``, computed once per shared list."""
    if type(values) is not CidList:
        return frozenset(values)
    entry = _MEMBER_SETS.get(id(values))
    if entry is not None and entry[0] is values:
        return entry[1]
    result = frozenset(values)
    # Lists of the same members (a batch's per-document orderings) share one set object.
    found = _INTERNED_SETS.get(result)
    if found is None:
        _INTERNED_SETS[result] = result
        while len(_INTERNED_SETS) > _INTERNED_SETS_SIZE:
            del _INTERNED_SETS[next(iter(_INTERNED_SETS))]
    else:
        result = found
    _MEMBER_SETS[id(values)] = (values, result)
    while len(_MEMBER_SETS) > _MEMBER_SETS_SIZE:
        del _MEMBER_SETS[next(iter(_MEMBER_SETS))]
    return result


def _union_sorted_sources(left: Any, right: Any) -> list[Any]:
    """``intern_cids(sorted(set(left + right)))`` - the merged source list of two rows.

    The result depends only on the members of both lists, so it is computed once per member
    set (and looked up once per pair of shared lists): merging the same sources again - every
    fact of a batch carries the whole batch's CIDs - costs no sort.
    """
    pair = type(left) is CidList and type(right) is CidList
    if pair:
        entry = _SOURCE_UNIONS.get((id(left), id(right)))
        if entry is not None and entry[0] is left and entry[1] is right:
            return entry[2]
    try:
        members = _member_set(left) | _member_set(right)
    except TypeError:
        # Unhashable members: the plain expression raises exactly as it always did.
        return intern_cids(sorted(set(list(left) + list(right))))
    result = _SORTED_MEMBERS.get(members)
    if result is None:
        # sorted() of the same members: no two set members compare equal, so the order is the
        # one sorted(set(left + right)) gives.
        result = intern_cids(sorted(members))
        _SORTED_MEMBERS[members] = result
        while len(_SORTED_MEMBERS) > _SORTED_MEMBERS_SIZE:
            del _SORTED_MEMBERS[next(iter(_SORTED_MEMBERS))]
    if pair:
        _SOURCE_UNIONS[(id(left), id(right))] = (left, right, result)
        while len(_SOURCE_UNIONS) > _SOURCE_UNIONS_SIZE:
            del _SOURCE_UNIONS[next(iter(_SOURCE_UNIONS))]
    return result


def _row_snapshot(item: Any, times: tuple[str, ...]) -> dict[str, Any]:
    """``item.to_dict()`` with the same content, keeping shared lists and maps shared.

    ``to_dict`` is ``dataclasses.asdict`` - a deep copy that also copies a row's shared source
    list and per-source map into private ones. A deep copy of the plain row returns those
    read-only shared objects themselves, so audit snapshots of thousands of rows that cite the
    same thousands of sources hold (and store) one list.
    """
    return copy.deepcopy(_store_row(item, times))


# ---------------------------------------------------------------- compact store encoding

_SHARED_VALUES_KEY = "shared_values"
#: Bump when a persisted row field, policy field or top-level store key is added,
#: renamed or removed; a store with a higher format is refused, never partly read.
#: 2: OperatingPolicy gained learning_ratified_proposals, host_injection_byte_budget,
#: workspace_mismatch_factor, relative_score_cutoff, currency_stale_after_days and
#: learning_retention_days. Older stores read with their defaults.
STORE_FORMAT_VERSION = 2
_SHARED_CIDS_REF = "$mnemosyne:shared_cids"
_SHARED_MAP_REF = "$mnemosyne:shared_map"
#: Wrapper for a user value that would otherwise read back as a reference (see encode).
_SHARED_ESCAPE = "$mnemosyne:literal"
_SHARED_MARKERS = frozenset({_SHARED_CIDS_REF, _SHARED_MAP_REF, _SHARED_ESCAPE})
# Only shared values at least this large are written by reference; smaller ones stay inline.
_SHARED_VALUE_MIN = 16
_EVIDENCE_TIMES = ("created_at", "retired_at")
_ASSERTION_TIMES = (
    "valid_from",
    "valid_to",
    "transaction_time",
    "expired_at",
    "last_accessed",
)
_RELATION_TIMES = ("valid_from", "valid_to")
_FIELD_NAMES: dict[type, tuple[str, ...]] = {}


def _store_row(item: Any, times: tuple[str, ...]) -> dict[str, Any]:
    """``item.to_dict()`` for Evidence/Assertion/Relation without the deep copy.

    Their ``to_dict`` is ``dataclasses.asdict`` (a deep copy) with these timestamps
    rendered; nothing here mutates the row, so the same values serialise identically.
    """
    cls = type(item)
    names = _FIELD_NAMES.get(cls)
    if names is None:
        names = _FIELD_NAMES[cls] = tuple(field.name for field in dataclass_fields(cls))
    row = {name: getattr(item, name) for name in names}
    if isinstance(item, Evidence) and item.document_segment_id is None:
        row.pop("document_segment_id")
    for name in times:
        row[name] = dt_to_json(row[name])
    if isinstance(item, Evidence) and item.retired_at is None:
        row.pop("retired_at")
    return row


class _SharedValueEncoder:
    """Rebuilds store sections, writing each large shared list or map only once.

    A batch gives thousands of facts, relations and audit rows the same source list (and
    the same per-source reality map); written inline the store grows with rows x sources.
    Each ``CidList``/``SharedMap`` of at least ``_SHARED_VALUE_MIN`` entries is replaced by a
    one-key reference into the ``shared_values`` table; everything else is rebuilt as plain
    dicts and lists, which serialise exactly as before.
    """

    def __init__(self) -> None:
        self.lists: list[Any] = []
        self.maps: list[dict[str, Any]] = []
        self._refs: dict[int, dict[str, int]] = {}
        self._held: list[Any] = []  # keeps ids stable while encoding
        # member set -> [(table index, list)] of lists written in full
        self._bases: dict[frozenset[Any], list[tuple[int, Any]]] = {}

    def encode(self, value: Any) -> Any:
        kind = type(value)
        if kind is CidList and len(value) >= _SHARED_VALUE_MIN:
            return self._ref_cids(value)
        if kind is SharedMap and len(value) >= _SHARED_VALUE_MIN:
            return self._ref(value, self.maps, _SHARED_MAP_REF, dict)
        if isinstance(value, dict):
            encoded = {key: self.encode(item) for key, item in value.items()}
            if len(encoded) == 1 and next(iter(encoded)) in _SHARED_MARKERS:
                # Metadata and access policies are user-controlled, so a row may legitimately
                # hold a one-key dict named exactly like a reference. Wrapped here, it decodes
                # back to itself instead of being read as a reference into the shared table.
                return {_SHARED_ESCAPE: encoded}
            return encoded
        if isinstance(value, (list, tuple)):
            return [self.encode(item) for item in value]
        return value

    def _ref(
        self, value: Any, table: list[Any], marker: str, plain: type
    ) -> dict[str, int]:
        ref = self._refs.get(id(value))
        if ref is None:
            ref = {marker: len(table)}
            table.append(plain(value))
            self._refs[id(value)] = ref
            self._held.append(value)
        return dict(ref)

    def _ref_cids(self, value: CidList) -> dict[str, int]:
        """A shared CID list's table entry: in full, or as a front over a same-member list.

        Consolidation gives each document's facts the batch's CIDs with that document's own
        CIDs moved to the front, so a batch of N documents holds N lists of the same N CIDs.
        Each is written once, and every one but the first as ``{"base": i, "front": [...]}``:
        exactly ``front + [cid for cid in table[i] if cid not in front]``.
        """
        ref = self._refs.get(id(value))
        if ref is not None:
            return dict(ref)
        index = len(self.lists)
        try:
            members: frozenset[Any] | None = _member_set(value)
        except TypeError:
            members = None
        entry: Any = None
        if members is not None:
            for base_index, base in self._bases.get(members, ()):
                front = _front_over(value, base)
                if front is not None:
                    entry = {_SHARED_DELTA_BASE: base_index, _SHARED_DELTA_FRONT: front}
                    break
        if entry is None and members is not None:
            # No list written so far is the shared order: the first lists met may each have a
            # different CID in front. Rebuild the common order from one of them and this list,
            # write it once, and read both as fronts over it (only if that reproduces this list).
            for _, base in list(self._bases.get(members, ())):
                order = _common_order(value, base)
                front = _front_over(value, order) if order is not None else None
                if front is not None:
                    order_index = len(self.lists)
                    self.lists.append(list(order))
                    self._bases[members].insert(0, (order_index, order))
                    index = len(self.lists)
                    entry = {
                        _SHARED_DELTA_BASE: order_index,
                        _SHARED_DELTA_FRONT: front,
                    }
                    break
        if entry is None:
            entry = list(value)
            if members is not None:
                bases = self._bases.setdefault(members, [])
                if len(bases) < _SHARED_DELTA_BASES:
                    bases.append((index, value))
        self.lists.append(entry)
        ref = {_SHARED_CIDS_REF: index}
        self._refs[id(value)] = ref
        self._held.append(value)
        return dict(ref)


_SHARED_DELTA_BASE = "base"
_SHARED_DELTA_FRONT = "front"
# A list is written as a front over a base only for a front this short ...
_SHARED_DELTA_FRONT_MAX = 8
# ... and is compared with at most this many same-member lists written in full.
_SHARED_DELTA_BASES = 4


def _front_over(values: list[Any], base: list[Any]) -> list[Any] | None:
    """The shortest ``front`` with ``values == front + [x for x in base if x not in front]``."""
    count = len(values)
    for size in range(min(_SHARED_DELTA_FRONT_MAX, count) + 1):
        front = values[:size]
        front_members = set(front)
        position = size
        matched = True
        for item in base:
            if item in front_members:
                continue
            if position >= count or not (
                values[position] is item or values[position] == item
            ):
                matched = False
                break
            position += 1
        if matched and position == count:
            return list(front)
    return None


def _common_order(values: list[Any], base: list[Any]) -> list[Any] | None:
    """The order ``values`` and ``base`` share once each one's first CID is put back.

    For ``values = [a, *W without a]`` and ``base = [b, *W without b]`` this is ``W`` with
    ``a`` re-inserted before the CID that follows it in ``base``. Only a candidate: the caller
    keeps it only when ``values`` is exactly a front over it.
    """
    if len(values) < 2 or len(base) < 2 or values[0] == base[0]:
        return None
    moved, rest, tail = values[0], values[1:], base[1:]
    try:
        position = tail.index(moved)
    except ValueError:
        return None
    if position + 1 >= len(tail):
        return [*rest, moved]
    try:
        at = rest.index(tail[position + 1])
    except ValueError:
        return None
    return [*rest[:at], moved, *rest[at:]]


def _expand_shared_cids(entries: list[Any]) -> list[Any]:
    """The ``cid_lists`` table back as shared lists (a front entry follows its base)."""
    lists: list[Any] = []
    for entry in entries:
        if isinstance(entry, dict):
            front = list(entry[_SHARED_DELTA_FRONT])
            front_members = set(front)
            base = lists[entry[_SHARED_DELTA_BASE]]
            lists.append(
                intern_cids(
                    front + [item for item in base if item not in front_members]
                )
            )
        else:
            lists.append(intern_cids(entry))
    return lists


def _decode_shared_values(data: Any, shared: dict[str, Any]) -> Any:
    """Resolve the references ``_SharedValueEncoder`` wrote back into shared objects."""
    lists = _expand_shared_cids(shared.get("cid_lists") or [])
    maps = [shared_map(values) for values in shared.get("maps") or []]

    def decode(value: Any) -> Any:
        if isinstance(value, dict):
            if len(value) == 1:
                if _SHARED_ESCAPE in value:
                    # A user value that merely looks like a reference: unwrap it unchanged.
                    inner = value[_SHARED_ESCAPE]
                    return (
                        {key: decode(item) for key, item in inner.items()}
                        if isinstance(inner, dict)
                        else decode(inner)
                    )
                index = value.get(_SHARED_CIDS_REF)
                if type(index) is int and 0 <= index < len(lists):
                    return lists[index]
                index = value.get(_SHARED_MAP_REF)
                if type(index) is int and 0 <= index < len(maps):
                    return maps[index]
                # Anything else named like a reference is data: a store written before this
                # encoding, or a hand-edited one, must still open.
            return {key: decode(item) for key, item in value.items()}
        if isinstance(value, list):
            return [decode(item) for item in value]
        return value

    return decode(data)


def reality_monitoring_report(source_classes: dict[str, str]) -> dict[str, Any]:
    """Projection reality monitoring of a fact from the reality class of each source cid."""
    classes: dict[str, int] = {}
    for reality_class in source_classes.values():
        classes[reality_class] = classes.get(reality_class, 0) + 1
    risky = {"self_generated", "simulated", "externally_suggested"}
    grounded_count = classes.get("grounded", 0)
    risky_count = sum(classes.get(item, 0) for item in risky)
    if not source_classes:
        reality_class = "unknown"
    elif grounded_count:
        reality_class = "grounded"
    elif classes.get("simulated", 0):
        reality_class = "simulated"
    elif classes.get("self_generated", 0):
        reality_class = "self_generated"
    elif classes.get("externally_suggested", 0):
        reality_class = "externally_suggested"
    else:
        reality_class = "unknown"
    return {
        "source": "g1_projection_reality_monitoring",
        "applied": True,
        "reality_class": reality_class,
        "classes": classes,
        "source_classes": source_classes,
        "source_count": len(source_classes),
        "grounded_source_count": grounded_count,
        "risky_source_count": risky_count,
        "missing_source_count": classes.get("unknown", 0),
        "mixed": bool(grounded_count and risky_count),
    }


def trimmed_calibration(
    calibration: dict[str, Any], sources: list[str], live: dict[str, str]
) -> dict[str, Any]:
    """Calibration of a belief that lost some sources to forget, keeping only what its
    remaining ``sources`` still support: spans re-anchor onto the live source containing
    their quote or are dropped, a quote or time wording no live source contains is
    removed, and reality monitoring and rejected corroborators drop the lost cids.

    ``live`` maps each remaining, readable source cid to its current content.
    """
    def anchor(quote: Any) -> dict[str, Any] | None:
        for cid, content in live.items():
            start = content.find(quote) if isinstance(quote, str) and quote else -1
            if start >= 0:
                return {"cid": cid, "start": start, "end": start + len(quote), "quote": quote}
        return None

    result = copy.deepcopy(calibration)
    # Span lists also nest (e.g. entailment_review.support_spans), so walk every mapping.
    nodes = [result]
    while nodes:
        node = nodes.pop()
        for key, value in node.items():
            if isinstance(value, dict):
                nodes.append(value)
            elif isinstance(value, list) and key.endswith("_spans"):
                spans = [
                    span if isinstance(span, dict) and span.get("cid") in live
                    else anchor(span.get("quote") if isinstance(span, dict) else None)
                    for span in value
                ]
                node[key] = [span for i, span in enumerate(spans) if span is not None and span not in spans[:i]]
    if "source_quote" in result and anchor(result["source_quote"]) is None:
        del result["source_quote"]
    event_time = result.get("event_time")
    if isinstance(event_time, dict) and event_time.get("wording") and anchor(event_time["wording"]) is None:
        result["event_time"] = {**event_time, "wording": ""}
    monitoring = result.get("reality_monitoring")
    if isinstance(monitoring, dict) and isinstance(monitoring.get("source_classes"), dict):
        report = reality_monitoring_report(
            {cid: kind for cid, kind in monitoring["source_classes"].items() if cid in sources}
        )
        result["reality_monitoring"] = {**monitoring, **report}
        if "reality_class" in result:
            result["reality_class"] = report["reality_class"]
    fast_path = result.get("schema_fast_path")
    if isinstance(fast_path, dict) and isinstance(fast_path.get("rejected_corroborators"), list):
        rejected = [
            item for item in fast_path["rejected_corroborators"]
            if not isinstance(item, dict) or item.get("cid") in sources
        ]
        result["schema_fast_path"] = {
            **fast_path, "rejected_corroborators": rejected, "rejected_corroboration_count": len(rejected)
        }
    return result


def strip_erased_citations(incoming: Assertion, erased: Collection[str], live: Mapping[str, str]) -> None:
    """Drop what ``incoming`` takes from erased evidence, as forget would have (all three upserts call this).

    A stale copy written before an erasure must not bring back an erased cid or the quote, spans and
    time wording read from it. ``erased`` holds the cited cids tombstoned on the target branch and
    ``live`` the content of the cited sources still readable there. With no live source left, or a
    conjunctive dependency on an erased one, the row becomes the dependency-erased tombstone forget leaves.
    """
    if not set(erased).intersection(incoming.source_evidence_cids):
        return
    surviving = [cid for cid in incoming.source_evidence_cids if cid not in erased]
    calibration = incoming.calibration or {}
    if surviving and not (calibration.get("source_dependency_mode") == "all" or calibration.get("coreference")):
        incoming.source_evidence_cids = surviving
        incoming.calibration = trimmed_calibration(calibration, surviving, dict(live))
        return
    incoming.status, incoming.expired_at = "retracted", incoming.expired_at or utc_now()
    incoming.source_evidence_cids = []
    incoming.subject = incoming.object = "[erased]"
    incoming.predicate = "erased"
    incoming.scope = {}
    incoming.calibration = {"dependency_erased": True}


def relation_is_erased(relation: Relation) -> bool:
    """Whether ``relation`` is the tombstone forget leaves of an edge with no live source."""
    return (relation.predicate == "erased" and relation.source == relation.target == "[erased]"
            and not relation.source_evidence_cids)


def strip_erased_relation_sources(incoming: Relation, erased: Collection[str], stored: Relation | None = None) -> bool:
    """Drop the cids ``incoming`` cites from evidence tombstoned on the target branch, as forget would have.

    Every relation write (``stored``: the row it replaces) and every merge (no ``stored``) calls this on all
    three engines. With no live source left, or when ``stored`` is already forget's tombstone (an erasure is
    final), ``incoming`` becomes that tombstone; returns whether it did.
    """
    final = stored is not None and relation_is_erased(stored)
    if not final:
        if not set(erased).intersection(incoming.source_evidence_cids):
            return False
        surviving = [cid for cid in incoming.source_evidence_cids if cid not in erased]
        if surviving:
            incoming.source_evidence_cids = surviving
            return False
    incoming.valid_to = stored.valid_to if final and stored is not None else utc_now()
    incoming.source_evidence_cids = []
    incoming.source = incoming.target = "[erased]"
    incoming.predicate = "erased"
    return True


def strip_erased_preference_sources(incoming: Preference, erased: Collection[str]) -> None:
    """Drop the cids ``incoming`` cites from evidence tombstoned on main, as forget would have (all three
    ``add_preference``). With no live source left it becomes the retracted ``[erased]`` blank forget leaves."""
    if not set(erased).intersection(incoming.source_evidence_cids):
        return
    if surviving := [cid for cid in incoming.source_evidence_cids if cid not in erased]:
        incoming.source_evidence_cids = surviving
        return
    incoming.status, incoming.valid_to, incoming.source_evidence_cids = "retracted", utc_now(), []
    incoming.statement, incoming.scope, incoming.exceptions = "[erased]", {}, {}


def live_entity_sources(cids: list[str] | None, erased: Collection[str]) -> list[str] | None:
    """The cids an entity write may store: those not tombstoned on main (all three ``register_entity``).

    ``cids`` (``[]`` for none) when none is erased; ``None`` when every one is: forget removed the entity, so nothing is written.
    """
    if not erased:
        return cids or []
    return [cid for cid in cids or [] if cid not in erased] or None


def _share_sources(item: Any) -> Any:
    """Give a row about to be stored the shared read-only form of its source list.

    Same CIDs in the same order, as one object shared by every row with that list (see
    mnemosyne.cid_lists), so copies are free and per-list work is done once.
    """
    cids = getattr(item, "source_evidence_cids", None)
    if isinstance(cids, list) and type(cids) is not CidList:
        item.source_evidence_cids = intern_cids(cids)
    return item


def _merge_relation_state(target: Relation, incoming: Relation) -> None:
    _merge_relation_state_impl(target, incoming, union_sources=_union_sorted_sources)


def _merge_relation_overlap_component(
    incoming: Relation,
    peers: list[Relation],
) -> tuple[Relation | None, list[Relation]]:
    return _merge_relation_overlap_component_impl(
        incoming, peers, union_sources=_union_sorted_sources
    )


def entity_bearing_assertion(predicate: str, status: str, calibration: Mapping[str, Any]) -> bool:
    """A live or superseded direct-user row that names an entity: the only rows
    ``build_entity_context`` can use. The SQL engines express the same test."""
    return (status in {"active", "superseded"}
            and calibration.get("epistemic_class") == "direct_user"
            and (predicate == "entity_alias" or bool(calibration.get("entity_mentions"))))


def _check_knowledge_source_scan(collection: str, limit: int, entity_bearing: bool, citing: str | None) -> None:
    if (collection not in {"assertions", "evidence", "relations", "preferences"} or not 1 <= limit <= 4096
            or (collection != "assertions" and (entity_bearing or citing is not None))):
        raise ValueError("invalid knowledge source scan")


@runtime_checkable
class MemoryEngine(Protocol):
    """Promoted runtime engine contract shared by every backend.

    Both :class:`LocalMemoryEngine` and the Postgres adapter are substitutable
    behind this protocol, so the CLI/MCP runtime can bind either implementation
    by type. Marked ``@runtime_checkable`` so callers can assert substitutability
    at runtime (``isinstance(engine, MemoryEngine)``) in addition to static
    type-checking. Method bodies raise :class:`NotImplementedError` because the
    class is a structural contract, never instantiated directly.
    """

    def append_evidence(self, ev: Evidence, branch: str = "main", *, fresh_capture: bool = False) -> str:
        """Store ``ev``; a replay of erased words returns the tombstone's cid and stores nothing.

        ``fresh_capture`` (only the capture tool and CLI set it, for a user's own new statement) skips the
        fence a tombstone puts on other cids of the same words; a tombstone at ``ev``'s own cid still blocks it.
        """
        raise NotImplementedError

    def backfill_evidence_privacy(
        self,
        tenant_id: str,
        cid: str,
        pii_tags: list[str],
        branch: str = "main",
        *,
        pii_sensitivity: int = 3,
        actor: str = "privacy_backfill",
        source: str = "privacy_backfill",
        owner_principal: str | None = None,
    ) -> bool:
        raise NotImplementedError

    def retier_evidence_trust(
        self,
        tenant_id: str,
        cid: str,
        trust_tier: int,
        branch: str = "main",
        *,
        expected_trust_tier: int,
        actor: str,
        source: str,
        reason: str,
    ) -> bool:
        raise NotImplementedError

    def upsert_assertion(self, assertion: Assertion, branch: str = "main", *, reopen: bool = False) -> str:
        raise NotImplementedError

    def add_relation(self, relation: Relation, branch: str = "main") -> str:
        raise NotImplementedError

    def add_preference(self, preference: Preference) -> str:
        raise NotImplementedError

    def record_audit_event(
        self,
        tenant_id: str | None,
        actor: str,
        op: str,
        target_id: str | None,
        diff: dict[str, Any],
        *,
        source: str | None = None,
        trust_tier: int | None = None,
        capability_tags: list[str] | None = None,
    ) -> None:
        raise NotImplementedError

    def vector_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]:
        raise NotImplementedError

    def lexical_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]:
        raise NotImplementedError

    def graph_ppr(
        self,
        seeds: list[str],
        k: int,
        as_of: datetime | None = None,
        tenant_id: str | None = None,
        branch: str | None = None,
        use_cache: bool = False,
        filt: dict[str, Any] | None = None,
    ) -> list[Hit]:
        raise NotImplementedError

    def as_of(
        self,
        subject: str,
        predicate: str,
        t: datetime,
        tenant_id: str | None = None,
        branch: str = "main",
    ) -> list[Assertion]:
        raise NotImplementedError

    def retrieve(
        self,
        query: str,
        tenant_id: str,
        branch: str = "main",
        deep: bool = False,
        filt: dict[str, Any] | None = None,
        *,
        record_access: bool = True,
    ) -> RetrievalResult:
        raise NotImplementedError

    def set_calibration(self, calibration: CalibrationSet) -> None:
        raise NotImplementedError

    def register_entity(
        self,
        tenant_id: str,
        canonical: str,
        *,
        alias: str | None = None,
        entity_type: str = "unknown",
        summary: str | None = None,
        source_evidence_cids: list[str] | None = None,
        access_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def deep_search(
        self,
        query: str,
        tenant_id: str,
        branch: str = "main",
        filt: dict[str, Any] | None = None,
    ) -> RetrievalResult:
        raise NotImplementedError

    def put_working(
        self,
        item: WorkingMemoryItem,
        *,
        max_working_items_per_session: int | None = None,
    ) -> str:
        raise NotImplementedError

    def replace_working(
        self,
        item: WorkingMemoryItem,
        *,
        supersedes_item_id: str | None = None,
        singleton_kind: bool = False,
        max_working_items_per_session: int | None = None,
    ) -> str:
        raise NotImplementedError

    def touch_working(
        self,
        tenant_id: str,
        session_id: str,
        item_id: str,
        *,
        accessed_at: datetime | None = None,
        touched_at: datetime | None = None,
        salience: float | None = None,
        salience_delta: float | None = None,
        extend_ttl_seconds: float = 0.0,
    ) -> WorkingMemoryItem | None:
        raise NotImplementedError

    def get_working(
        self,
        tenant_id: str,
        session_id: str,
        item_id: str,
        *,
        as_of: datetime,
    ) -> WorkingMemoryItem | None:
        raise NotImplementedError

    def list_working(
        self,
        tenant_id: str,
        session_id: str,
        *,
        as_of: datetime,
    ) -> list[WorkingMemoryItem]:
        raise NotImplementedError

    def expire_working(
        self,
        tenant_id: str,
        *,
        expired_at: datetime,
        session_id: str | None = None,
        user_id: str | None = None,
        agent_id: str | None = None,
        task_id: str | None = None,
        branch: str | None = None,
    ) -> list[WorkingMemoryItem]:
        raise NotImplementedError

    def explain(
        self, query: str, tenant_id: str, branch: str = "main"
    ) -> dict[str, Any]:
        raise NotImplementedError

    def correct(
        self,
        tenant_id: str,
        user_id: str,
        subject: str,
        predicate: str,
        object_value: str,
        correction_text: str,
        branch: str = "main",
        confidence: float = 0.95,
    ) -> str:
        raise NotImplementedError

    def forget(
        self,
        tenant_id: str,
        cid: str,
        branch: str = "main",
        requested_by: str = "user",
        erasure_mode: ErasureMode | str = ErasureMode.TOMBSTONE_RECOMPUTE,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def evidence_is_erased(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> bool:
        """Engine-neutral tombstone probe.

        Returns True iff a row for ``cid`` still exists for (tenant, branch) AND
        it is erased/tombstoned. Distinct from :meth:`get_evidence`, which masks
        erased rows (returns ``None``): the adversarial poison corpus needs to
        confirm the erased row is *retained-but-hidden* (the replay blocklist)
        without reaching into any engine's private storage. Local retains the row
        in-memory, Postgres/SQLite retain it as ``erased = true`` in the evidence
        table; a hard-deleted (legal) row is gone and returns False.
        """
        raise NotImplementedError

    def has_live_pointer_reference(self, content_pointer: str) -> bool:
        """True iff any live (non-erased) evidence row in ANY tenant or branch
        still points at ``content_pointer``. Deliberately unscoped: object bytes
        are keyed by plaintext sha256 alone, so identical payloads share one
        object. Internal shred guard only; never returned to callers."""
        raise NotImplementedError

    def export_tenant(self, tenant_id: str, ids: set[str] | None = None) -> dict[str, Any]:
        raise NotImplementedError

    def get_mental_model_record(
        self, tenant_id: str, model_id: str, branch: str = "main"
    ) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_mental_model_records(
        self, tenant_id: str, branch: str = "main"
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def save_mental_model_record(
        self,
        tenant_id: str,
        model_id: str,
        record: dict[str, Any],
        *,
        branch: str = "main",
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def delete_mental_model_record(
        self,
        tenant_id: str,
        model_id: str,
        *,
        branch: str = "main",
        expected_version: int,
    ) -> bool:
        raise NotImplementedError

    def export_tenant_filtered(
        self, tenant_id: str, access_context: dict[str, Any], ids: set[str] | None = None
    ) -> dict[str, Any]:
        raise NotImplementedError

    def branch(
        self,
        name: str,
        frm: str = "main",
        kind: str = "scratch",
        tenant_id: str | None = None,
    ) -> None:
        raise NotImplementedError

    def merge(
        self, frm: str, into: str = "main", tenant_id: str | None = None
    ) -> MergeReport:
        raise NotImplementedError

    def discard(self, branch: str, tenant_id: str | None = None) -> None:
        raise NotImplementedError

    def schedule_intention(
        self, intention: Intention, *, idempotent: bool = False
    ) -> str:
        raise NotImplementedError

    def cancel_intention(
        self,
        tenant_id: str,
        intention_id: str,
        *,
        cancelled_by: str,
        session_id: str,
        expected_revision: str | None = None,
        idempotency_key: str | None = None,
    ) -> None:
        raise NotImplementedError

    def update_intention(
        self,
        tenant_id: str,
        intention_id: str,
        *,
        user_id: str,
        agent_id: str,
        session_id: str,
        due_at: datetime | None = None,
        action: dict[str, Any] | None = None,
        recurrence_policy: dict[str, Any] | None = None,
        expected_revision: str | None = None,
        idempotency_key: str | None = None,
    ) -> Intention:
        raise NotImplementedError

    def evaluate_due_intentions(
        self,
        tenant_id: str,
        *,
        evaluated_at: datetime,
        trigger_context: TriggerEvaluationContext,
        operating_point: ProspectiveOperatingPoint,
    ) -> list[Intention]:
        raise NotImplementedError

    def list_intentions(self, tenant_id: str) -> list[Intention]:
        raise NotImplementedError

    # --- Observations ---
    def observation_upsert(
        self,
        observation_or_tenant: Any,
        observation: Any = None,
        branch: str = "main",
    ) -> str:
        raise NotImplementedError

    def observation_get(
        self,
        tenant_id: str,
        observation_id: str,
        branch: str = "main",
        *,
        validate_custody: bool = True,
    ) -> Any | None:
        raise NotImplementedError

    def observation_list(
        self,
        tenant_id: str,
        branch: str = "main",
        *,
        subject: str | None = None,
        topic: str | None = None,
        user_id: str | None = None,
        status: str = "active",
        limit: int = 100,
    ) -> list[Any]:
        raise NotImplementedError

    def observation_reconcile(
        self, tenant_id: str, branch: str = "main", *, observation: Any
    ) -> tuple[Any, bool]:
        raise NotImplementedError

    def observation_retract(
        self,
        tenant_id: str,
        observation_id: str,
        branch: str = "main",
        *,
        reason: str = "user_retraction",
        actor: str = "system",
    ) -> bool:
        raise NotImplementedError

    def get_observation_record(
        self, tenant_id: str, observation_id: str, branch: str = "main"
    ) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_observation_records(
        self,
        tenant_id: str,
        branch: str = "main",
        *,
        subject: str | None = None,
        topic: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def save_observation_record(
        self,
        tenant_id: str,
        observation_id: str,
        record: dict[str, Any],
        *,
        branch: str = "main",
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    # --- Knowledge Pages ---
    def knowledge_page_create(
        self,
        page_or_tenant: Any,
        page: Any = None,
        branch: str = "main",
    ) -> str:
        raise NotImplementedError

    def knowledge_page_update(
        self,
        page_or_tenant: Any,
        page: Any = None,
        branch: str = "main",
        *,
        expected_version: int | None = None,
    ) -> Any:
        raise NotImplementedError

    def knowledge_page_get(
        self,
        tenant_id: str,
        page_id_or_path_or_branch: str | None = None,
        branch: str = "main",
        *,
        page_id: str | None = None,
        path: str | None = None,
        validate_custody: bool = True,
        user_id: str | None = None,
    ) -> Any | None:
        raise NotImplementedError

    def knowledge_page_list(
        self,
        tenant_id: str,
        branch: str = "main",
        *,
        path_prefix: str | None = None,
        folder: str | None = None,
        tags: list[str] | None = None,
        status: str = "active",
        limit: int = 100,
        user_id: str | None = None,
    ) -> list[Any]:
        raise NotImplementedError

    def knowledge_page_render_markdown(
        self,
        tenant_id: str,
        page_id_or_path_or_branch: str | None = None,
        branch: str = "main",
        *,
        page_id: str | None = None,
        path: str | None = None,
        include_frontmatter: bool = True,
        include_citations_ledger: bool = True,
        user_id: str | None = None,
    ) -> str:
        raise NotImplementedError

    def knowledge_page_archive(
        self,
        tenant_id: str,
        page_id_or_path_or_branch: str | None = None,
        branch: str = "main",
        *,
        page_id: str | None = None,
        path: str | None = None,
        reason: str = "archived",
        actor: str = "system",
        user_id: str | None = None,
    ) -> bool:
        raise NotImplementedError

    def knowledge_page_refresh(
        self,
        tenant_id: str,
        page_id_or_path_or_branch: str | None = None,
        branch: str = "main",
        *,
        page_id: str | None = None,
        path: str | None = None,
        user_id: str | None = None,
    ) -> Any:
        raise NotImplementedError

    def get_knowledge_page_record(
        self, tenant_id: str, page_id_or_path: str, branch: str = "main"
    ) -> dict[str, Any] | None:
        raise NotImplementedError

    def list_knowledge_page_records(
        self,
        tenant_id: str,
        branch: str = "main",
        *,
        path_prefix: str | None = None,
        tags: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def save_knowledge_page_record(
        self,
        tenant_id: str,
        page_id: str,
        record: dict[str, Any],
        *,
        branch: str = "main",
        expected_revision: int | None = None,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    # --- Additional shared contract methods ---
    def close(self) -> None:
        raise NotImplementedError

    def stored_embedding_dims(self) -> int | None:
        raise NotImplementedError

    def main_evidence(self, tenant_id: str) -> list[Evidence]:
        raise NotImplementedError

    def evidence_metadata_values(
        self, tenant_id: str, user_id: str, fields: Sequence[str], branch: str = "main"
    ) -> set[str]:
        """Values of metadata ``fields`` (list items flattened) over a user's unerased rows, retired included."""
        raise NotImplementedError

    def retrieve_with_route(
        self,
        query: str,
        tenant_id: str,
        branch: str = "main",
        filt: dict[str, Any] | None = None,
        *,
        ctx: dict[str, Any] | None = None,
        record_access: bool = True,
    ) -> RetrievalResult:
        raise NotImplementedError

    def assemble_system_prompt(
        self, *, tenant_id: str, hits: Any, sink: str = "system_prompt"
    ) -> str:
        raise NotImplementedError

    def add_contradiction(self, contradiction: Contradiction) -> str:
        raise NotImplementedError

    def add_justification(self, justification: Justification) -> str:
        raise NotImplementedError

    def assertions_citing(
        self, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> list[Assertion]:
        raise NotImplementedError

    def evidence_created_at(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> datetime | None:
        raise NotImplementedError

    def evidence_created_at_many(
        self, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> dict[str, datetime]:
        raise NotImplementedError

    def export_all(self) -> dict[str, Any]:
        raise NotImplementedError

    def get_document_record(
        self, tenant_id: str, owner_id: str, document_id: str, branch: str = "main"
    ) -> dict[str, Any] | None:
        raise NotImplementedError

    def get_evidence(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> Evidence | None:
        raise NotImplementedError

    def get_evidence_for_read(
        self,
        tenant_id: str,
        cid: str,
        branch: str = "main",
        *,
        access_context: Mapping[str, Any] | None = None,
    ) -> Evidence | None:
        raise NotImplementedError

    def knowledge_source_batch(
        self,
        tenant_id: str,
        branch: str = "main",
        *,
        collection: str = "assertions",
        after: str = "",
        limit: int = 256,
        ids: list[str] | None = None,
        user_id: str | None = None,
        entity_bearing: bool = False,
        citing: str | None = None,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_branches(self, tenant_id: str) -> list[str]:
        raise NotImplementedError

    def list_document_records(
        self, tenant_id: str, branch: str = "main"
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def list_raptor_summaries(
        self, tenant_id: str, branch: str = "main"
    ) -> list[Evidence]:
        raise NotImplementedError

    def list_unembedded_targets(
        self, tenant_id: str, branch: str = "main", *, limit: int = 128, start: str = "",
        space: str | None = None, restamp_unstamped: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        raise NotImplementedError

    def mental_model_guard(self, tenant_id: str) -> AbstractContextManager[Any]:
        raise NotImplementedError

    def mental_model_source_changes(
        self, tenant_id: str, branch: str, after: int
    ) -> list[tuple[str, str, str]]:
        raise NotImplementedError

    def mental_model_source_revision(self, tenant_id: str) -> int | None:
        raise NotImplementedError

    def mental_model_source_rows(
        self, tenant_id: str, changes: list[tuple[str, str, str]]
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def passage_candidates(self, filt: dict[str, Any]) -> list[Hit]:
        raise NotImplementedError

    def save_document_record(
        self,
        tenant_id: str,
        owner_id: str,
        document_id: str,
        record: dict[str, Any],
        branch: str = "main",
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def set_assertion_embedding(
        self,
        tenant_id: str,
        assertion_id: str,
        embedding: list[float] | None,
        branch: str = "main",
        *,
        actor: str = "consolidation",
        source: str = "embedder",
        only_if_missing: bool = False,
        space: str | None = None,
    ) -> bool:
        raise NotImplementedError

    def set_evidence_embedding(
        self,
        tenant_id: str,
        cid: str,
        embedding: list[float],
        branch: str = "main",
        *,
        actor: str = "consolidation",
        source: str = "embedder",
        only_if_missing: bool = False,
        space: str | None = None,
    ) -> bool:
        raise NotImplementedError

    def set_knowledge_page_embedding(
        self,
        tenant_id: str,
        page_id: str,
        embedding: list[float] | None,
        branch: str = "main",
        *,
        actor: str = "consolidation",
        source: str = "embedder",
        only_if_missing: bool = False,
        space: str | None = None,
    ) -> bool:
        raise NotImplementedError

    def set_observation_embedding(
        self,
        tenant_id: str,
        observation_id: str,
        embedding: list[float] | None,
        branch: str = "main",
        *,
        actor: str = "consolidation",
        source: str = "embedder",
        only_if_missing: bool = False,
        space: str | None = None,
    ) -> bool:
        raise NotImplementedError

    def set_preference_embedding(
        self,
        tenant_id: str,
        pref_id: str,
        embedding: list[float] | None,
        *,
        actor: str = "consolidation",
        source: str = "embedder",
        only_if_missing: bool = False,
        space: str | None = None,
    ) -> bool:
        raise NotImplementedError

    def source_transaction(
        self, tenant_id: str, branch: str = "main"
    ) -> AbstractContextManager[Any]:
        raise NotImplementedError

    def to_json(self) -> str:
        raise NotImplementedError

    def update_evidence_metadata(
        self,
        tenant_id: str,
        cid: str,
        metadata_patch: dict[str, Any],
        branch: str = "main",
        *,
        actor: str = "consolidation",
        source: str = "metadata_update",
    ) -> bool:
        raise NotImplementedError

    def retire_evidence(
        self, tenant_id: str, cid: str, branch: str = "main", *, actor: str = "agent"
    ) -> bool:
        raise NotImplementedError


#: Kill-switch for the candidate-scan memo (default ON — byte-parity-proven in
#: tests/test_engine_perf_lanes.py; registered in CONFIG-DRIFT-CHECKS.md).
_CANDIDATE_MEMO_ENV = "MNEMOSYNE_CANDIDATE_MEMO"
_CANDIDATE_MEMO_SIZE = 4


def _candidate_memo_enabled() -> bool:
    return os.environ.get(_CANDIDATE_MEMO_ENV, "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _copy_jsonish(value: Any) -> Any:
    """Deep-copy the JSON-shaped (dict/list/scalar) metadata trees Hit carries.

    Equivalent to copy.deepcopy for _candidate_hits output — its metadata is
    built exclusively from dicts, lists, and immutable scalars — without
    deepcopy's per-object dispatch overhead.
    """
    if type(value) is CidList or type(value) is SharedMap:
        return value  # shared and read-only: deepcopy returns it too
    if isinstance(value, dict):
        return {key: _copy_jsonish(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_jsonish(item) for item in value]
    return value


class _CandidateTemplates(list):
    """Candidates of a thin canary, projected from its parent's cached projections.

    The templates carry the parent's branch until a channel keeps one: ``finish`` relabels the
    kept clone with the canary's name and gives an inherited assertion its current access
    stamps (a deferred merge replay re-stamps ``last_accessed``; see canary_overlay).
    """

    def __init__(self, *, branch_override: str, engine: Any, tenant_id: str) -> None:
        super().__init__()
        self.branch_override = branch_override
        self.engine = engine
        self.tenant_id = tenant_id
        self.inherited: set[int] = set()

    def finish(self, hit: Hit, template: Hit) -> Hit:
        hit.branch = self.branch_override
        if id(template) in self.inherited:
            self.engine._overlay_patch_access(hit, self.tenant_id)
        return hit


def _clone_candidate_hit(hit: Hit) -> Hit:
    """Independent, equal clone of a cached candidate Hit.

    Channels mutate score/channel and write into metadata (e.g.
    ``stored_embedding_used``), so every _candidate_hits caller gets its own
    Hit and its own metadata tree — the cached entry stays pristine.
    """
    return Hit(
        id=hit.id,
        kind=hit.kind,
        tenant_id=hit.tenant_id,
        branch=hit.branch,
        text=hit.text,
        score=hit.score,
        channel=hit.channel,
        provenance=_shared_or_copy(hit.provenance),
        trust_tier=hit.trust_tier,
        sensitivity=hit.sensitivity,
        metadata=_copy_jsonish(hit.metadata),
    )


def _file_stamp(file: Path | int) -> tuple[int, int, int] | None:
    """Identity of a file's current contents (a path or an open descriptor), None when absent."""
    # shortcut: inode+mtime+size, not a content hash; hash the bytes if a same-tick same-size rewrite is ever seen
    try:
        stat = os.stat(file)
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


class LocalMemoryEngine(_EngineCommonMixin, _EngineCustodyMixin, CanaryOverlayMixin):
    """A deterministic local engine that implements the blueprint contract.

    It is intentionally dependency-light so the regression suite can run
    anywhere. Production storage is represented by sql/schema.sql; this local
    engine preserves the same invariants and API surface for development,
    counterfactual replay, and single-user operation.
    """

    _disk_stamp: tuple[int, int, int] | None = None  # of the store file this engine last loaded or wrote
    _access_marks_dirty = False  # read-path access marks not yet written to the store file
    _writer_owners_lock = threading.Lock()
    _writer_owners: weakref.WeakValueDictionary[str, LocalMemoryEngine] = (
        weakref.WeakValueDictionary()
    )

    # The three item maps are BranchIndexedStore dicts (mnemosyne.branch_index): the same
    # keys, values and iteration order as a plain dict, plus ordered per-branch, per-tenant
    # and peer views so hot paths stop walking every item of every branch. Any mapping
    # assigned to them is wrapped, so every existing writer keeps working unchanged.
    #
    # Thin canaries (mnemosyne.canary_overlay) keep gate canaries as overlays and defer merge
    # replays that only re-stamp facts. Used outside an overlay-aware operation, these three
    # attributes first SETTLE: deferred replays are applied and live overlays become the full
    # physical branches legacy builds. Code unaware of overlays therefore sees the legacy state.
    @property
    def evidence(self) -> BranchIndexedStore:
        if (self._overlays or self._overlay_flush_needed) and not self._overlay_depth:
            self._overlay_settle(reset=False)
        return self._evidence_items

    @evidence.setter
    def evidence(self, value: Any) -> None:
        self._evidence_items = indexed(value, "evidence")
        bump_evidence_epoch()  # a whole new set of rows: per-list caches are stale

    @property
    def assertions(self) -> BranchIndexedStore:
        if (
            self._overlays or self._overlay_flush_needed or self._overlay_states
        ) and not self._overlay_depth:
            self._overlay_settle(reset=True)
        return self._assertion_items

    @assertions.setter
    def assertions(self, value: Any) -> None:
        self._assertion_items = indexed(value, "assertion")

    @property
    def relations(self) -> BranchIndexedStore:
        if (
            self._overlays or self._overlay_flush_needed or self._overlay_states
        ) and not self._overlay_depth:
            self._overlay_settle(reset=True)
        return self._relation_items

    @relations.setter
    def relations(self, value: Any) -> None:
        self._relation_items = indexed(value, "relation")

    def __init__(
        self,
        store_path: str | os.PathLike[str] | None = None,
        policy: OperatingPolicy | None = None,
        adapters: RetrievalAdapters | None = None,
        journal_dir: str | os.PathLike[str] | None = None,
        read_only: bool = False,
    ):
        self.store_path = Path(store_path).expanduser() if store_path else None
        self._writer_path_key: str | None = None
        self._journal_dir = Path(journal_dir).expanduser() if journal_dir else None
        self._read_only = read_only
        self._persistence_defer_depth = 0
        self._persistence_deferred_dirty = False
        self._persistence_aborted = False
        self._source_transaction_state: dict[str, Any] | None = None
        self._learning_data: dict[str, Any] = {}
        self._mental_model_guard_depth = 0
        self.policy = policy or OperatingPolicy()
        if adapters is None:
            embedding = HashingEmbeddingProvider()
            adapters = RetrievalAdapters(
                embedding=embedding,
                reranker=LocalSimilarityReranker(embedding_provider=embedding),
            )
        self.adapters = adapters
        self._lock = threading.RLock()
        self._overlay_init()
        # (shared source list, scope...) -> (list, evidence epoch, relation-hit security)
        self._relation_security_memo: dict[tuple[Any, ...], tuple[Any, int, Any]] = {}
        # (shared source list, scope...) -> (list, evidence epoch, (trust_tier, sensitivity) | None)
        self._relation_verdict_memo: dict[tuple[Any, ...], tuple[Any, int, Any]] = {}
        # (id(evidence row), scope...) -> (row, evidence epoch, _RowSecurity)
        self._security_row_memo: dict[tuple[Any, ...], tuple[Any, int, Any]] = {}
        # (shared source list, tenant, branch read) -> (list, evidence epoch, corroboration report)
        self._corroboration_memo: dict[tuple[Any, ...], tuple[Any, int, Any]] = {}
        # (shared source list, tenant, branch read) -> (list, evidence epoch, reality monitoring)
        self._projection_memo: dict[tuple[Any, ...], tuple[Any, int, Any]] = {}
        self.branches: dict[str, dict[str, Any]] = {
            "main": {
                "from": None,
                "kind": "protected",
                "created_at": utc_now().isoformat(),
            }
        }
        self.evidence: dict[str, Evidence] = {}
        self.assertions: dict[str, Assertion] = {}
        self.relations: dict[str, Relation] = {}
        self.preferences: dict[str, Preference] = {}
        self.justifications: dict[str, Justification] = {}
        self.contradictions: dict[str, Contradiction] = {}
        self.calibrations: dict[tuple[str, str], CalibrationSet] = {}
        self._isotonic_calibrators: dict[tuple[str, str], IsotonicCalibrator] = {}
        self.entities: dict[tuple[str, str], dict[str, Any]] = {}
        self.intentions: dict[tuple[str, str], Intention] = {}
        self.mental_models: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.document_records: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self.working_memory: dict[tuple[str, str, str], WorkingMemoryItem] = {}
        self.observations: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.knowledge_pages: dict[tuple[str, str, str], dict[str, Any]] = {}
        # Stored dense embeddings for non-evidence records (assertions, observations,
        # preferences, knowledge_pages), keyed by (kind, tenant_id, branch, item_id).
        # Preferences are tenant-scoped and use branch="*".
        self._item_embeddings: dict[tuple[str, str, str, str], list[float]] = {}
        # The vector space each item embedding was written in (embedding_space_id); absent: unstamped.
        self._item_embedding_spaces: dict[tuple[str, str, str, str], str] = {}
        # Derived per-segment vectors of long embedded evidence, keyed by (tenant_id, branch,
        # cid): [(index, char_start, char_end, vector)]. Not persisted; maintenance rebuilds them.
        self._segment_vectors: dict[tuple[str, str, str], list[tuple[int, int, int, list[float]]]] = {}
        self._graph_ppr_auth_memo: OrderedDict[
            tuple[Any, ...], tuple[Any, ...]
        ] = OrderedDict()
        self._quantized_index_memo: OrderedDict[
            tuple[Any, ...], tuple[Any, ...]
        ] = OrderedDict()
        self.audit_log: list[dict[str, Any]] = []
        self.deletion_log: list[dict[str, Any]] = []
        self.merge_log: list[dict[str, Any]] = []
        # Candidate-scan memo (see _candidate_hits): _store_version is bumped
        # by every _persist() call — the single write choke point all mutators
        # (including belief.py's direct-dict writers) already reach, even when
        # store_path is unset — so any committed write invalidates the memo.
        self._store_version = 0
        self._source_change_revision = 0
        self._source_change_events: list[tuple[int, str, str, str, str]] = []
        # BM25 doc stats keyed by index text (a pure function of it): no global
        # LRU cliff. Erasure drops it; other writes bound its stale keys.
        self._bm25_stats_cache: dict[str, tuple[dict[str, int], int]] = {}
        self._bm25_stats_stale = 0
        self._source_change_epoch = evidence_epoch()
        self._retrieval_result_cache_nonce = secrets.token_hex(16)
        # Entries carry the earliest future source or access-policy expiry:
        # the scan is time-dependent, so a cached result is only
        # valid until that first allow→deny flip (None = no pending flip).
        self._candidate_memo: OrderedDict[
            tuple[Any, ...], tuple[datetime | None, list[Hit]]
        ] = OrderedDict()
        self._candidate_memo_lock = threading.Lock()
        self._candidate_memo_inflight: dict[
            tuple[Any, ...], tuple[threading.Event, int]
        ] = {}
        # The filter behind each memo key, so SqliteEngine can project only new rows.
        self._candidate_memo_filts: dict[tuple[Any, ...], dict[str, Any]] = {}
        self._claim_store_writer()
        try:
            if self.store_path and self.store_path.exists():
                self._load()
        except BaseException:
            self.close()
            raise

    def _claim_store_writer(self) -> None:
        if self.store_path and not self._read_only:
            writer_path_key = str(self.store_path.resolve(strict=False))
            with self._writer_owners_lock:
                owner = self._writer_owners.get(writer_path_key)
                if owner is not None and owner is not self:
                    raise RuntimeError(
                        f"local memory store already has a writer: {writer_path_key}"
                    )
                self._writer_owners[writer_path_key] = self
                self._writer_path_key = writer_path_key

    @staticmethod
    def store_lock(store_path: str | os.PathLike[str]) -> AbstractContextManager[None]:
        """The cross-process lock every reader-modifier-writer of this JSON store holds."""
        from mnemosyne._file_lock import process_shared_file_lock

        path = Path(store_path).expanduser()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        return process_shared_file_lock(path.with_suffix(path.suffix + ".lock"))

    @contextmanager
    def store_operation(self) -> Iterator[None]:
        """Run one read-modify-write of the store: lock it across processes and start from what is on disk."""
        if not self.store_path:
            yield
            return
        with self.store_lock(self.store_path):
            with self._lock:
                if _file_stamp(self.store_path) != self._disk_stamp:
                    self._reload()
            yield

    def _reload(self) -> None:
        """Adopt the store another process saved; memos and overlays describe the old contents."""
        self._overlay_init()
        self._load()
        self._bump_store_version()
        self._passage_bm25_index = None

    def attach_store(self, store_path: str | os.PathLike[str]) -> None:
        """Give an ephemeral engine a new durable home without copying its state."""
        path = Path(store_path).expanduser().resolve(strict=False)
        with self._lock:
            if self._read_only or self._source_transaction_state is not None or self._persistence_defer_depth:
                raise RuntimeError("cannot attach a store during a transaction or to a read-only engine")
            if self.store_path is not None:
                if self.store_path.resolve(strict=False) == path:
                    return
                raise ValueError("engine already owns a different store")
            if path.exists():
                raise FileExistsError("cannot overwrite an existing native checkpoint")
            self.store_path = path
            try:
                self._claim_store_writer()
                self._persist()
            except BaseException:
                self.close()
                self.store_path = None
                raise

    @classmethod
    def shared_writer(cls, store_path: str | os.PathLike[str]) -> "LocalMemoryEngine":
        """Open a native checkpoint, reusing its sole in-process writer if alive."""
        key = str(Path(store_path).expanduser().resolve(strict=False))
        with cls._writer_owners_lock:
            owner = cls._writer_owners.get(key)
        if owner is not None:
            return owner
        try:
            return cls(store_path=key)
        except RuntimeError:
            # Another opener may have claimed it after the first lookup.
            with cls._writer_owners_lock:
                owner = cls._writer_owners.get(key)
            if owner is not None:
                return owner
            raise

    def close(self) -> None:
        """Release this engine's writable store-path ownership."""

        writer_path_key = getattr(self, "_writer_path_key", None)
        if writer_path_key is None:
            return
        if self._access_marks_dirty and self.store_path and not self._read_only:
            try:
                self._persist_source_change(False)
            except Exception:
                pass  # telemetry only; close (and __del__) must not raise
        with self._writer_owners_lock:
            if self._writer_owners.get(writer_path_key) is self:
                del self._writer_owners[writer_path_key]
        self._writer_path_key = None

    def __del__(self) -> None:
        self.close()

    def main_evidence(self, tenant_id: str) -> list[Evidence]:
        with self._lock:
            return [
                copy.deepcopy(ev)
                for ev in self.evidence.in_branch(tenant_id, "main").values()
                if ev.tenant_id == tenant_id
                and ev.branch == "main"
                and not ev.erased
                and ev.retired_at is None
            ]

    def evidence_metadata_values(
        self, tenant_id: str, user_id: str, fields: Sequence[str], branch: str = "main"
    ) -> set[str]:
        """Values of metadata ``fields`` (list items flattened) over a user's unerased rows, retired included."""
        with self._source_operation(tenant_id, branch):
            return metadata_field_values(
                (ev.metadata for ev in self.evidence.in_branch(tenant_id, branch).values()
                 if ev.tenant_id == tenant_id and ev.branch == branch and ev.user_id == user_id
                 and not ev.erased and any(name in ev.metadata for name in fields)),
                fields,
            )

    def _retrieval_result_cache_token(
        self, tenant_id: str, branch: str, effective_filter: dict[str, Any]
    ) -> tuple[Any, ...] | None:
        return (
            "local",
            self._retrieval_result_cache_nonce,
            tenant_id,
            branch,
            self._store_version,
            effective_filter.get("_retrieval_deep", False),
            self._retrieval_policy_deadline_token(tenant_id, branch),
        )

    def _record_source_change(self, change: tuple[str, str, str, str] | bool) -> None:
        self._source_change_revision += 1
        # shortcut: every change counts as one stale BM25 text, so the dict is rebuilt
        # once per max(1024, size/8) writes; count real text removals if that shows up.
        self._bm25_stats_stale += 1
        if self._bm25_stats_stale > max(1024, len(self._bm25_stats_cache) // 8):
            self._bm25_stats_cache, self._bm25_stats_stale = {}, 0
        if change is True:
            # Unknown/bulk writes and erasures invalidate every cached raw row.
            # Discard identifiers from old events on this reset as well.
            self._source_change_events = [(self._source_change_revision, "*", "*", "*", "*")]
        else:
            self._source_change_events.append((self._source_change_revision, *change))
            if len(self._source_change_events) > 4096:
                self._source_change_events = [(self._source_change_revision, "*", "*", "*", "*")]
        self._source_change_epoch = evidence_epoch()

    def mental_model_source_revision(self, tenant_id: str) -> int:
        with self._lock:
            if self._source_change_epoch != evidence_epoch():
                self._record_source_change(True)
            return self._source_change_revision

    def list_branches(self, tenant_id: str) -> list[str]:
        with self._lock:
            return sorted(self.branches)

    def mental_model_source_changes(self, tenant_id: str, branch: str, after: int) -> list[tuple[str, str, str]]:
        with self._lock:
            return list(dict.fromkeys(
                (collection, row_branch, item_id)
                for revision, tenant, collection, row_branch, item_id in self._source_change_events
                if revision > after and tenant in {tenant_id, "*"} and row_branch in {branch, "*"}
            ))

    def mental_model_source_rows(self, tenant_id: str, changes: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
        result = []
        with self._lock:
            for collection, branch, cid in changes:
                if collection != "evidence":
                    raise ValueError("unknown incremental native source collection")
                source = self.get_evidence(tenant_id, cid, branch)
                result.append({"key": (collection, branch, cid),
                               "record": source.to_dict() if source else None})
        return result

    def _retrieval_policy_deadline_token(
        self, tenant_id: str, branch: str
    ) -> str | None:
        """Invalidate result caches when a source ACL expires without a write.

        Reuse the earliest deadline until a mutation, scope change, or expiry;
        repeated cache hits do not rescan the evidence collection.
        """
        now = utc_now()
        key = (tenant_id, branch, self._store_version)
        memo = getattr(self, "_result_policy_deadline", None)
        if memo is not None and memo[0] == key and (memo[1] is None or now < memo[1]):
            deadline = memo[1]
        else:
            deadline = self._candidate_memo_deadline(tenant_id, branch, now)
            self._result_policy_deadline = (key, deadline)
        return deadline.isoformat() if deadline is not None else None

    @staticmethod
    def _evidence_key(tenant_id: str, branch: str, cid: str) -> str:
        return f"{tenant_id}:{branch}:{cid}"

    @staticmethod
    def _branch_key(tenant_id: str, branch: str, item_id: str) -> str:
        return f"{tenant_id}:{branch}:{item_id}"

    @staticmethod
    def _working_key(
        tenant_id: str, session_id: str, item_id: str
    ) -> tuple[str, str, str]:
        return tenant_id, session_id, item_id

    def _audit(
        self,
        tenant_id: str | None,
        actor: str,
        op: str,
        target_id: str | None,
        diff: dict[str, Any],
        *,
        source: str | None = None,
        trust_tier: int | None = None,
        capability_tags: list[str] | None = None,
        event_id: str | None = None,
        occurred_at: datetime | None = None,
    ) -> None:
        event_time = occurred_at or utc_now()
        if event_time.tzinfo is None:
            raise ValueError("audit event time must be timezone-aware")
        normalized_tags = sorted(set(capability_tags or []))
        audit_diff = dict(diff)
        audit_diff.setdefault("source", source or actor)
        if trust_tier is not None:
            audit_diff.setdefault("trust_tier", trust_tier)
        if normalized_tags:
            audit_diff.setdefault("capability_tags", normalized_tags)
        if event_id is not None and any(
            row.get("id") == event_id for row in self.audit_log
        ):
            return
        self.audit_log.append(
            {
                "id": event_id or new_id(),
                "tenant_id": tenant_id,
                "actor": actor,
                "op": op,
                "target_id": target_id,
                "source": source or actor,
                "trust_tier": trust_tier,
                "capability_tags": normalized_tags,
                "diff": audit_diff,
                "at": event_time.astimezone(UTC).isoformat(),
            }
        )

    def record_audit_event(
        self,
        tenant_id: str | None,
        actor: str,
        op: str,
        target_id: str | None,
        diff: dict[str, Any],
        *,
        source: str | None = None,
        trust_tier: int | None = None,
        capability_tags: list[str] | None = None,
    ) -> None:
        self._audit(
            tenant_id,
            actor,
            op,
            target_id,
            diff,
            source=source,
            trust_tier=trust_tier,
            capability_tags=capability_tags,
        )
        self._persist()

    def _intention_provenance(self, intention: Intention) -> list[Evidence]:
        evidence: list[Evidence] = []
        for cid in intention.evidence_ids:
            matches = [
                item
                for item in self.evidence.in_branch(
                    intention.tenant_id, "main"
                ).values()
                if (
                    item.cid == cid
                    and item.tenant_id == intention.tenant_id
                    and item.branch == "main"
                    and not item.erased
                    and item.retired_at is None
                )
            ]
            if not matches:
                raise ValueError(
                    f"evidence {cid!r} is missing or outside the intention tenant"
                )
            source = matches[0]
            validate_intention_provenance_claim(
                intention,
                evidence_id=cid,
                user_id=source.user_id,
                erased=source.erased,
                trust_tier=source.trust_tier,
                capability_tags=source.capability_tags,
                max_trust_tier=self.policy.max_trust_tier,
            )
            evidence.append(source)
        return evidence

    @contextmanager
    def _prospective_transaction(self):
        """Roll back prospective state and audit if persistence does not commit."""

        intentions_before = copy.deepcopy(self.intentions)
        audit_before = copy.deepcopy(self.audit_log)
        store_version_before = self._store_version
        try:
            yield
        except BaseException:
            self.intentions = intentions_before
            self.audit_log = audit_before
            self._store_version = store_version_before
            raise

    def schedule_intention(
        self, intention: Intention, *, idempotent: bool = False
    ) -> str:
        """Store an intention after tenant, provenance, trust, and taint checks."""

        with self._lock:
            intention = canonicalize_intention(intention, require_scheduled=True)
            key = (intention.tenant_id, intention.intention_id)
            if idempotent:
                creation_diffs = [
                    row["diff"]
                    for row in self.audit_log
                    if row.get("tenant_id") == intention.tenant_id
                    and row.get("target_id") == intention.intention_id
                    and row.get("op") == "schedule_intention"
                ]
                if key in self.intentions:
                    self._intention_provenance(intention)
                    validate_intention_retry(intention, creation_diffs)
                    return intention.intention_id
                if creation_diffs:
                    raise ValueError("cannot retry a removed intention")
            receipt_id = intention_fire_receipt_id(
                intention.tenant_id, intention.intention_id
            )
            if any(
                row.get("op") == "fire_intention" and row.get("id") == receipt_id
                for row in self.audit_log
            ):
                raise ValueError(
                    f"intention {intention.intention_id!r} already has a durable firing receipt"
                )
            provenance = self._intention_provenance(intention)
            key = (intention.tenant_id, intention.intention_id)
            if key in self.intentions:
                raise ValueError(f"intention {intention.intention_id!r} already exists")
            validate_intention_dependencies(intention, self.intentions)
            stored = copy.deepcopy(intention)
            trust_tier, capability_tags = intention_audit_context(provenance)
            with self._prospective_transaction():
                self.intentions[key] = stored
                self._audit(
                    stored.tenant_id,
                    stored.agent_id,
                    "schedule_intention",
                    stored.intention_id,
                    intention_audit_diff(stored, status=stored.status),
                    source="prospective_memory",
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                )
                self._persist()
            return stored.intention_id

    def cancel_intention(
        self,
        tenant_id: str,
        intention_id: str,
        *,
        cancelled_by: str,
        session_id: str,
        expected_revision: str | None = None,
        idempotency_key: str | None = None,
    ) -> None:
        with self._lock:
            key = (tenant_id, intention_id)
            current = self.intentions.get(key)
            if current is None:
                raise KeyError(intention_id)
            previous_diffs = (
                [
                    row["diff"]
                    for row in self.audit_log
                    if row.get("tenant_id") == tenant_id
                    and row.get("target_id") == intention_id
                    and row.get("op") == "cancel_intention"
                ]
                if idempotency_key is not None
                else []
            )
            intention, receipt, replay = prepare_intention_cancel(
                current,
                cancelled_by=cancelled_by,
                session_id=session_id,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                previous_diffs=previous_diffs,
            )
            if replay:
                self._intention_provenance(current)
                return
            if intention == current and receipt is None:
                return
            was_scheduled = current.status == "scheduled"
            provenance = self._intention_provenance(intention)
            trust_tier, capability_tags = intention_audit_context(provenance)
            with self._prospective_transaction():
                self.intentions[key] = intention
                if was_scheduled or receipt is not None:
                    self._audit(
                        tenant_id,
                        cancelled_by,
                        "cancel_intention",
                        intention_id,
                        build_cancel_audit_diff(intention, receipt),
                        source="prospective_memory",
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                    )
                self._persist()

    def update_intention(
        self,
        tenant_id: str,
        intention_id: str,
        *,
        user_id: str,
        agent_id: str,
        session_id: str,
        due_at: datetime | None = None,
        action: dict[str, Any] | None = None,
        recurrence_policy: dict[str, Any] | None = None,
        expected_revision: str | None = None,
        idempotency_key: str | None = None,
    ) -> Intention:
        with self._lock:
            key = (tenant_id, intention_id)
            current = self.intentions.get(key)
            if current is None:
                raise KeyError(intention_id)
            previous_diffs = (
                [
                    row["diff"]
                    for row in self.audit_log
                    if row.get("tenant_id") == tenant_id
                    and row.get("target_id") == intention_id
                    and row.get("op") == "update_intention"
                ]
                if idempotency_key is not None
                else []
            )
            updated, receipt, replay = prepare_intention_update(
                current,
                user_id=user_id,
                agent_id=agent_id,
                session_id=session_id,
                due_at=due_at,
                action=action,
                recurrence_policy=recurrence_policy,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                previous_diffs=previous_diffs,
            )
            provenance = self._intention_provenance(updated)
            if replay or (updated == current and receipt is None):
                return copy.deepcopy(current)
            trust_tier, capability_tags = intention_audit_context(provenance)
            with self._prospective_transaction():
                self.intentions[key] = updated
                self._audit(
                    tenant_id,
                    user_id,
                    "update_intention",
                    intention_id,
                    build_update_audit_diff(updated, receipt),
                    source="prospective_memory",
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                )
                self._persist()
            return copy.deepcopy(updated)

    def evaluate_due_intentions(
        self,
        tenant_id: str,
        *,
        evaluated_at: datetime,
        trigger_context: TriggerEvaluationContext,
        operating_point: ProspectiveOperatingPoint,
    ) -> list[Intention]:
        """Fire due intentions once, ordered deterministically by due time and id."""

        evaluated_utc = validate_intention_evaluation_inputs(
            tenant_id,
            evaluated_at=evaluated_at,
            trigger_context=trigger_context,
            operating_point=operating_point,
        )
        with self._lock:
            tenant_items = [
                item
                for key, item in self.intentions.items()
                if key[0] == tenant_id
            ]
            frozen_intentions = copy.deepcopy(self.intentions)
            with self._prospective_transaction():
                def _apply_fire(
                    _fired_occurrence: Intention,
                    stored: Intention,
                    _occurrence: int,
                    fire_diff: dict[str, Any],
                    event_id: str,
                    trust_tier: int,
                    capability_tags: list[str],
                ) -> bool:
                    self.intentions[(tenant_id, stored.intention_id)] = stored
                    self._audit(
                        tenant_id,
                        stored.agent_id,
                        "fire_intention",
                        stored.intention_id,
                        fire_diff,
                        source="prospective_memory",
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                        event_id=event_id,
                        occurred_at=evaluated_utc,
                    )
                    return True

                fired = evaluate_due_intentions_core(
                    tenant_id,
                    evaluated_at_utc=evaluated_utc,
                    trigger_context=trigger_context,
                    operating_point=operating_point,
                    candidates=tenant_items,
                    tenant_intentions=frozen_intentions,
                    has_retired_sources=lambda item: self._has_retired_sources(
                        item.tenant_id, item.evidence_ids
                    ),
                    load_provenance=self._intention_provenance,
                    apply_fire=_apply_fire,
                )
                if fired:
                    self._persist()
            return fired

    def list_intentions(self, tenant_id: str) -> list[Intention]:
        with self._lock:
            return [
                copy.deepcopy(item)
                for (item_tenant, _), item in sorted(self.intentions.items())
                if item_tenant == tenant_id
                and not self._has_retired_sources(tenant_id, item.evidence_ids)
            ]

    def _has_retired_sources(
        self, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> bool:
        return any(
            row is not None and row.retired_at is not None
            for cid in cids
            for row in [self._evidence_row(tenant_id, branch, cid)]
        )

    @staticmethod
    def _working_clock(value: datetime, name: str) -> datetime:
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise ValueError(f"{name} must be timezone-aware")
        return value.astimezone(UTC)

    def _working_provenance(
        self, item: WorkingMemoryItem
    ) -> tuple[int, list[str], int, dict[str, Any]]:
        """Validate backing evidence and derive the effective security envelope.

        Working memory is a transient view over evidence, but it still has to
        carry the evidence ownership and security rails with it.  The most
        restrictive trust, capability, sensitivity, and access-policy values
        therefore win across the item and every originating evidence row.
        """

        access_policy = validate_access_policy(
            item.access_policy,
            tenant_id=item.tenant_id,
            location="working_memory.access_policy",
        )
        trust_tiers: list[int] = [item.trust_tier]
        capability_tags = {tag.strip().lower() for tag in item.capability_tags}
        sensitivities = [int(item.sensitivity)]
        source_policies: list[dict[str, Any]] = [access_policy]
        for cid in item.evidence_ids:
            evidence = self.evidence.get(
                self._evidence_key(item.tenant_id, "main", cid)
            )
            if evidence is None:
                raise ValueError(
                    f"evidence {cid!r} is missing or outside the working tenant"
                )
            if evidence.erased:
                raise ValueError(f"evidence {cid!r} is erased")
            if evidence.retired_at is not None:
                raise ValueError(f"evidence {cid!r} is retired")
            if evidence.user_id != item.user_id:
                raise ValueError("working item user must match originating evidence")
            if evidence.session_id != item.session_id:
                raise ValueError("working item session must match originating evidence")
            if type(evidence.trust_tier) is not int:
                raise ValueError("originating evidence trust tier is invalid")
            trust_tier = evidence.trust_tier
            if (
                not int(TrustTier.DIRECT_USER)
                <= trust_tier
                <= int(TrustTier.UNTRUSTED_EXTERNAL)
            ):
                raise ValueError("originating evidence trust tier is out of range")
            if trust_tier > int(self.policy.max_trust_tier):
                raise PermissionError(
                    "originating evidence exceeds the working write trust ceiling"
                )
            trust_tiers.append(trust_tier)
            if type(evidence.capability_tags) is not list or any(
                type(tag) is not str or not tag.strip()
                for tag in evidence.capability_tags
            ):
                raise ValueError("originating evidence capability tags are invalid")
            capability_tags.update(
                tag.strip().lower() for tag in evidence.capability_tags
            )
            if type(evidence.sensitivity) is not int or isinstance(
                evidence.sensitivity, bool
            ):
                raise ValueError("originating evidence sensitivity is invalid")
            if evidence.sensitivity < 0:
                raise ValueError("originating evidence sensitivity is negative")
            sensitivities.append(evidence.sensitivity)
            source_policies.append(
                validate_access_policy(
                    evidence.access_policy,
                    tenant_id=item.tenant_id,
                    location="evidence.access_policy",
                )
            )
        effective_policy = merge_access_policies(
            source_policies,
            tenant_id=item.tenant_id,
        )
        return (
            max(trust_tiers),
            sorted(capability_tags),
            max(sensitivities),
            effective_policy,
        )

    @staticmethod
    def _working_snapshot(item: WorkingMemoryItem) -> dict[str, Any]:
        return working_snapshot(item)

    @classmethod
    def _working_audit_diff(
        cls,
        item: WorkingMemoryItem,
        *,
        status: str,
        sweep: datetime | None = None,
    ) -> dict[str, Any]:
        return working_audit_diff(
            item,
            status=status,
            sweep=sweep,
            digest_key="working_item_digest",
            redact_evidence_ids=False,
            include_item_metadata=True,
        )

    @staticmethod
    def _working_event_id(item: WorkingMemoryItem, op: str) -> str:
        return working_event_id(item, op)

    def _working_detached(self, item: WorkingMemoryItem) -> WorkingMemoryItem:
        trust_tier, capability_tags, sensitivity, access_policy = (
            self._working_provenance(item)
        )
        detached = copy.deepcopy(item)
        detached.trust_tier = trust_tier
        detached.capability_tags = capability_tags
        detached.sensitivity = sensitivity
        detached.access_policy = access_policy
        return detached

    def _evict_working_session_capacity(
        self,
        tenant_id: str,
        session_id: str,
        incoming_created_at: datetime,
        capacity: int | None,
        actor: str,
    ) -> list[WorkingMemoryItem]:
        if capacity is None or capacity <= 0:
            return []
        active = [
            item
            for (item_tenant, item_session, _), item in self.working_memory.items()
            if item_tenant == tenant_id
            and item_session == session_id
            and item.status == "active"
        ]
        if len(active) + 1 <= capacity:
            return []
        deficit = (len(active) + 1) - capacity
        candidates = [item for item in active if item.kind not in PINNED_WORKING_KINDS]
        candidates.sort(key=lambda x: (x.salience, x.created_at.timestamp(), x.item_id))
        to_evict = candidates[:deficit]
        evicted = []
        for evict_item in to_evict:
            trust_tier, capability_tags, sensitivity, access_policy = (
                self._working_provenance(evict_item)
            )
            evict_item.status = "expired"
            evict_item.expired_at = incoming_created_at
            evict_item.metadata = dict(evict_item.metadata or {})
            evict_item.metadata["evicted"] = True
            evict_item.metadata["eviction_reason"] = "capacity"
            diff = self._working_audit_diff(
                evict_item, status="expired", sweep=incoming_created_at
            )
            diff["reason"] = "capacity_eviction"
            self._audit(
                evict_item.tenant_id,
                actor,
                "expire_working",
                evict_item.item_id,
                diff,
                source="working_memory",
                trust_tier=trust_tier,
                capability_tags=capability_tags,
                event_id=content_cid(
                    "working_memory_audit",
                    {
                        "tenant_id": evict_item.tenant_id,
                        "session_id": evict_item.session_id,
                        "item_id": evict_item.item_id,
                        "op": "expire_working",
                        "reason": "capacity_eviction",
                    },
                ),
                occurred_at=incoming_created_at,
            )
            evicted.append(evict_item)
        return evicted

    def put_working(
        self,
        item: WorkingMemoryItem,
        *,
        max_working_items_per_session: int | None = None,
    ) -> str:
        """Store one working item under its tenant/session/item composite key."""

        if not isinstance(item, WorkingMemoryItem):
            raise TypeError("item must be a WorkingMemoryItem")
        if item.status != "active":
            raise ValueError("put_working accepts only active working items")
        with self._lock:
            key = self._working_key(item.tenant_id, item.session_id, item.item_id)
            if key in self.working_memory:
                raise ValueError(f"working item {item.item_id!r} already exists")
            before = (
                copy.deepcopy(self.working_memory),
                copy.deepcopy(self.audit_log),
                self._store_version,
            )
            stored = copy.deepcopy(item)
            try:
                effective_capacity = (
                    max_working_items_per_session
                    if max_working_items_per_session is not None
                    else getattr(self.policy, "max_working_items_per_session", None)
                )
                self._evict_working_session_capacity(
                    stored.tenant_id,
                    stored.session_id,
                    stored.created_at,
                    effective_capacity,
                    actor=stored.agent_id,
                )

                trust_tier, capability_tags, sensitivity, access_policy = (
                    self._working_provenance(stored)
                )
                stored.trust_tier = trust_tier
                stored.capability_tags = capability_tags
                stored.sensitivity = sensitivity
                stored.access_policy = access_policy
                self.working_memory[key] = stored
                self._audit(
                    stored.tenant_id,
                    stored.agent_id,
                    "put_working",
                    stored.item_id,
                    self._working_audit_diff(stored, status=stored.status),
                    source="working_memory",
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                    event_id=self._working_event_id(stored, "put_working"),
                    occurred_at=stored.created_at,
                )
                self._persist()
            except BaseException:
                self.working_memory, self.audit_log, self._store_version = before
                raise
            # Expose the canonical derived envelope to the caller while the
            # stored record remains detached from all caller-owned containers.
            item.trust_tier = stored.trust_tier
            item.capability_tags = list(stored.capability_tags)
            item.sensitivity = stored.sensitivity
            item.access_policy = copy.deepcopy(stored.access_policy)
            return stored.item_id

    def replace_working(
        self,
        item: WorkingMemoryItem,
        *,
        supersedes_item_id: str | None = None,
        singleton_kind: bool = False,
        max_working_items_per_session: int | None = None,
    ) -> str:
        """Atomically supersede an existing active item and store the replacement."""
        if not isinstance(item, WorkingMemoryItem):
            raise TypeError("item must be a WorkingMemoryItem")
        if item.status != "active":
            raise ValueError("replace_working accepts only active working items")
        if supersedes_item_id is not None and supersedes_item_id == item.item_id:
            raise ValueError("item cannot supersede itself")

        with self._lock:
            key = self._working_key(item.tenant_id, item.session_id, item.item_id)
            if key in self.working_memory:
                raise ValueError(f"working item {item.item_id!r} already exists")

            # Locate item(s) to supersede
            items_to_supersede: list[WorkingMemoryItem] = []
            if supersedes_item_id is not None:
                old_key = self._working_key(
                    item.tenant_id, item.session_id, supersedes_item_id
                )
                old_item = self.working_memory.get(old_key)
                if old_item is None or old_item.status != "active":
                    raise KeyError(
                        f"working item to supersede {supersedes_item_id!r} not found in session"
                    )
                items_to_supersede.append(old_item)
            elif singleton_kind or item.kind in {"active_goal", "current_plan"}:
                for (it_tenant, it_session, _), it in self.working_memory.items():
                    if (
                        it_tenant == item.tenant_id
                        and it_session == item.session_id
                        and it.status == "active"
                        and it.kind == item.kind
                    ):
                        items_to_supersede.append(it)
            else:
                raise ValueError(
                    "supersedes_item_id is required when singleton_kind is not enabled"
                )

            before = (
                copy.deepcopy(self.working_memory),
                copy.deepcopy(self.audit_log),
                self._store_version,
            )
            stored = copy.deepcopy(item)
            try:
                # 1. Supersede old item(s)
                superseded_ids = []
                for old_item in items_to_supersede:
                    old_tt, old_ct, old_sens, old_ap = self._working_provenance(
                        old_item
                    )
                    old_item.status = "expired"
                    old_item.expired_at = stored.created_at
                    old_item.superseded_by = stored.item_id
                    old_item.metadata = dict(old_item.metadata or {})
                    old_item.metadata["superseded_by"] = stored.item_id
                    superseded_ids.append(old_item.item_id)

                    old_diff = self._working_audit_diff(
                        old_item, status="expired", sweep=stored.created_at
                    )
                    old_diff["superseded_by"] = stored.item_id
                    self._audit(
                        old_item.tenant_id,
                        stored.agent_id,
                        "expire_working",
                        old_item.item_id,
                        old_diff,
                        source="working_memory",
                        trust_tier=old_tt,
                        capability_tags=old_ct,
                        event_id=content_cid(
                            "working_memory_audit",
                            {
                                "tenant_id": old_item.tenant_id,
                                "session_id": old_item.session_id,
                                "item_id": old_item.item_id,
                                "op": "replace_working_supersede",
                            },
                        ),
                        occurred_at=stored.created_at,
                    )

                if superseded_ids:
                    stored.metadata = dict(stored.metadata or {})
                    stored.metadata["supersedes"] = list(superseded_ids)

                # 2. Apply kind-aware eviction
                effective_capacity = (
                    max_working_items_per_session
                    if max_working_items_per_session is not None
                    else getattr(self.policy, "max_working_items_per_session", None)
                )
                self._evict_working_session_capacity(
                    stored.tenant_id,
                    stored.session_id,
                    stored.created_at,
                    effective_capacity,
                    actor=stored.agent_id,
                )

                # 3. Derive provenance and insert new active item
                trust_tier, capability_tags, sensitivity, access_policy = (
                    self._working_provenance(stored)
                )
                stored.trust_tier = trust_tier
                stored.capability_tags = capability_tags
                stored.sensitivity = sensitivity
                stored.access_policy = access_policy
                self.working_memory[key] = stored

                put_diff = self._working_audit_diff(stored, status=stored.status)
                if superseded_ids:
                    put_diff["supersedes"] = list(superseded_ids)
                self._audit(
                    stored.tenant_id,
                    stored.agent_id,
                    "put_working",
                    stored.item_id,
                    put_diff,
                    source="working_memory",
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                    event_id=self._working_event_id(stored, "put_working"),
                    occurred_at=stored.created_at,
                )
                self._persist()
            except BaseException:
                self.working_memory, self.audit_log, self._store_version = before
                raise

            item.trust_tier = stored.trust_tier
            item.capability_tags = list(stored.capability_tags)
            item.sensitivity = stored.sensitivity
            item.access_policy = copy.deepcopy(stored.access_policy)
            if superseded_ids:
                item.metadata = dict(item.metadata or {})
                item.metadata["supersedes"] = list(superseded_ids)
            return stored.item_id

    def touch_working(
        self,
        tenant_id: str,
        session_id: str,
        item_id: str,
        *,
        accessed_at: datetime | None = None,
        touched_at: datetime | None = None,
        salience: float | None = None,
        salience_delta: float | None = None,
        extend_ttl_seconds: float = 0.0,
    ) -> WorkingMemoryItem | None:
        """Rehearse an active working item, incrementing access_count and updating last_accessed_at."""
        clock_arg = accessed_at if accessed_at is not None else touched_at
        clock = (
            self._working_clock(clock_arg, "accessed_at")
            if clock_arg is not None
            else utc_now()
        )

        with self._lock:
            key = self._working_key(tenant_id, session_id, item_id)
            item = self.working_memory.get(key)
            if (
                item is None
                or item.status != "active"
                or clock < item.created_at
                or clock > item.created_at + timedelta(hours=24)
                or self._has_retired_sources(tenant_id, item.evidence_ids)
            ):
                return None

            before = (
                copy.deepcopy(self.working_memory),
                copy.deepcopy(self.audit_log),
                self._store_version,
            )
            try:
                item.access_count += 1
                item.last_accessed_at = clock

                if salience is not None:
                    item.salience = min(1.0, max(0.0, float(salience)))
                elif salience_delta is not None:
                    item.salience = min(
                        1.0, max(0.0, float(item.salience) + float(salience_delta))
                    )

                hard_ceiling = item.created_at + timedelta(hours=24)
                if extend_ttl_seconds is not None and float(extend_ttl_seconds) > 0.0:
                    proposed = clock + timedelta(seconds=float(extend_ttl_seconds))
                    item.expires_at = min(hard_ceiling, max(item.expires_at, proposed))

                trust_tier, capability_tags, sensitivity, access_policy = (
                    self._working_provenance(item)
                )
                diff = {
                    "tenant_id": tenant_id,
                    "session_id": session_id,
                    "item_id": item_id,
                    "access_count": item.access_count,
                    "last_accessed_at": item.last_accessed_at.isoformat(),
                    "salience": item.salience,
                    "expires_at": item.expires_at.isoformat(),
                    "status": "active",
                }
                self._audit(
                    tenant_id,
                    item.agent_id,
                    "touch_working",
                    item.item_id,
                    diff,
                    source="working_memory",
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                    event_id=content_cid(
                        "working_memory_audit",
                        {
                            "tenant_id": tenant_id,
                            "session_id": session_id,
                            "item_id": item_id,
                            "op": "touch_working",
                            "access_count": item.access_count,
                        },
                    ),
                    occurred_at=clock,
                )
                self._persist()
            except BaseException:
                self.working_memory, self.audit_log, self._store_version = before
                raise

            return self._working_detached(item)

    def get_working(
        self,
        tenant_id: str,
        session_id: str,
        item_id: str,
        *,
        as_of: datetime,
    ) -> WorkingMemoryItem | None:
        clock = self._working_clock(as_of, "as_of")
        with self._lock:
            item = self.working_memory.get(
                self._working_key(tenant_id, session_id, item_id)
            )
            if (
                item is None
                or item.status != "active"
                or clock < item.created_at
                or clock >= item.expires_at
                or self._has_retired_sources(tenant_id, item.evidence_ids)
            ):
                return None
            return self._working_detached(item)

    def list_working(
        self,
        tenant_id: str,
        session_id: str,
        *,
        as_of: datetime,
    ) -> list[WorkingMemoryItem]:
        clock = self._working_clock(as_of, "as_of")
        with self._lock:
            items = [
                item
                for (item_tenant, item_session, _), item in self.working_memory.items()
                if item_tenant == tenant_id
                and item_session == session_id
                and item.status == "active"
                and item.created_at <= clock
                and clock < item.expires_at
                and not self._has_retired_sources(tenant_id, item.evidence_ids)
            ]
            return [
                self._working_detached(item)
                for item in sorted(
                    items,
                    key=lambda value: (-value.created_at.timestamp(), value.item_id),
                )
            ]

    def expire_working(
        self,
        tenant_id: str,
        *,
        expired_at: datetime,
        session_id: str | None = None,
        user_id: str | None = None,
        agent_id: str | None = None,
        task_id: str | None = None,
        branch: str | None = None,
    ) -> list[WorkingMemoryItem]:
        sweep = self._working_clock(expired_at, "expired_at")
        with self._lock:
            due = sorted(
                (
                    item
                    for (
                        item_tenant,
                        item_session,
                        _,
                    ), item in self.working_memory.items()
                    if item_tenant == tenant_id
                    and (session_id is None or item_session == session_id)
                    and (user_id is None or item.user_id == user_id)
                    and (agent_id is None or item.agent_id == agent_id)
                    and (task_id is None or item.task_id == task_id)
                    and (branch is None or item.metadata.get("branch") == branch)
                    and item.status == "active"
                    and item.expires_at <= sweep
                ),
                key=lambda value: (value.expires_at, value.session_id, value.item_id),
            )
            if not due:
                return []
            provenance = [self._working_provenance(item) for item in due]
            before = (
                copy.deepcopy(self.working_memory),
                copy.deepcopy(self.audit_log),
                self._store_version,
            )
            expired: list[WorkingMemoryItem] = []
            try:
                for item, (
                    trust_tier,
                    capability_tags,
                    sensitivity,
                    access_policy,
                ) in zip(due, provenance, strict=True):
                    item.capability_tags = capability_tags
                    item.sensitivity = sensitivity
                    item.access_policy = access_policy
                    item.status = "expired"
                    item.expired_at = sweep
                    self._audit(
                        item.tenant_id,
                        item.agent_id,
                        "expire_working",
                        item.item_id,
                        self._working_audit_diff(item, status=item.status, sweep=sweep),
                        source="working_memory",
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                        event_id=self._working_event_id(item, "expire_working"),
                        occurred_at=sweep,
                    )
                    expired.append(copy.deepcopy(item))
                self._persist()
            except BaseException:
                self.working_memory, self.audit_log, self._store_version = before
                raise
            return expired

    def _bump_store_version(self) -> None:
        """The memo-invalidating half of ``_persist``, for writes that are not persisted."""
        self._store_version += 1
        self._record_source_change(True)

    def _persist_source_change(self, change: tuple[str, str, str, str] | bool) -> None:
        previous = getattr(self, "_source_change_hint", True)
        self._source_change_hint = change
        try:
            self._persist()
        finally:
            self._source_change_hint = previous

    def _persist(self) -> None:
        state = self._source_transaction_state
        if state is not None and not state["operation_depth"]:
            state["failed"] = True
            raise RuntimeError(
                "only source operations are allowed in source_transaction"
            )
        # Every mutator funnels through here; bump BEFORE the store_path early
        # return so in-memory engines invalidate the candidate memo too.
        self._store_version += 1
        source_change = getattr(self, "_source_change_hint", True)
        if source_change:
            self._record_source_change(source_change)
        self._passage_bm25_index = None
        if self._persistence_aborted:
            raise RuntimeError("deferred persistence transaction was aborted")
        if self._read_only:
            return
        if self._persistence_defer_depth:
            self._persistence_deferred_dirty = True
            return
        if not self.store_path:
            return
        writer_path_key = self._writer_path_key
        with self._writer_owners_lock:
            if (
                writer_path_key is None
                or self._writer_owners.get(writer_path_key) is not self
            ):
                raise RuntimeError(
                    "local memory engine does not own its writable store"
                )
        if self.store_path.is_symlink():
            raise ValueError("local memory store must be a real file")
        parent = self.store_path.parent
        parent_created = not parent.exists()
        parent.mkdir(parents=True, exist_ok=True)
        if parent_created:
            parent.chmod(0o700)
        encoder = _SharedValueEncoder()
        data = {
            "format_version": STORE_FORMAT_VERSION,
            "policy": self.policy.to_dict(),
            "learning_state": getattr(self, "_learning_data", {}),
            "branches": self.branches,
            # Same JSON as each row's to_dict(), without deep-copying shared source lists.
            "evidence": encoder.encode(
                [_store_row(item, _EVIDENCE_TIMES) for item in self.evidence.values()]
            ),
            "assertions": encoder.encode(
                [
                    _store_row(item, _ASSERTION_TIMES)
                    for item in self.assertions.values()
                ]
            ),
            "relations": encoder.encode(
                [_store_row(item, _RELATION_TIMES) for item in self.relations.values()]
            ),
            "preferences": [item.to_dict() for item in self.preferences.values()],
            "justifications": [item.to_dict() for item in self.justifications.values()],
            "contradictions": [item.to_dict() for item in self.contradictions.values()],
            "calibrations": [item.to_dict() for item in self.calibrations.values()],
            # An entity named by every fact of a batch cites the batch's whole shared list.
            "entities": encoder.encode(list(self.entities.values())),
            "intentions": [item.to_dict() for item in self.intentions.values()],
            "working_memory": [item.to_dict() for item in self.working_memory.values()],
            "audit_log": encoder.encode(self.audit_log),
            "deletion_log": encoder.encode(self.deletion_log),
            "merge_log": encoder.encode(self.merge_log),
        }
        if self.mental_models:
            # Preserve the legacy store bytes when this optional feature is unused.
            data["mental_models"] = list(self.mental_models.values())
        if self.document_records:
            data["documents"] = list(self.document_records.values())
        if self.observations:
            data["observations"] = list(self.observations.values())
        if self.knowledge_pages:
            data["knowledge_pages"] = list(self.knowledge_pages.values())
        isotonic_store = getattr(self, "_isotonic_calibrators", None)
        if isotonic_store:
            data["isotonic_calibrators"] = [
                {
                    "tenant_id": tenant_id,
                    "memory_type": memory_type,
                    **calibrator.to_dict(),
                }
                for (tenant_id, memory_type), calibrator in sorted(isotonic_store.items())
            ]
        if encoder.lists or encoder.maps:
            # Large shared source lists and per-source maps are written once (see
            # _SharedValueEncoder); a store without any keeps the exact former layout.
            data[_SHARED_VALUES_KEY] = {
                "cid_lists": encoder.lists,
                "maps": encoder.maps,
            }
        tmp = self.store_path.with_suffix(self.store_path.suffix + ".tmp")
        payload = json.dumps(data, indent=2, sort_keys=True)
        with self.store_lock(self.store_path), self._lock:
            # Writing over a file another process saved after this engine loaded it would erase its writes.
            if _file_stamp(self.store_path) != self._disk_stamp:
                raise RuntimeError(
                    "local memory store was changed by another process; write inside store_operation()"
                )
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
            try:
                tmp.chmod(0o600)
                tmp.replace(self.store_path)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
            self._disk_stamp = _file_stamp(self.store_path)
            self._access_marks_dirty = False

    @contextmanager
    def defer_persistence(self):
        """Flush many in-process mutations once, or discard the deferred flush."""
        if self._source_transaction_state is not None:
            self._source_transaction_state["failed"] = True
            raise RuntimeError(
                "defer_persistence cannot nest inside source_transaction"
            )
        self._persistence_defer_depth += 1
        try:
            yield
        except BaseException:
            self._persistence_aborted = True
            self._persistence_defer_depth -= 1
            if self._persistence_defer_depth == 0:
                self._persistence_deferred_dirty = False
            raise
        else:
            self._persistence_defer_depth -= 1
            if self._persistence_defer_depth == 0 and self._persistence_aborted:
                raise RuntimeError("deferred persistence transaction was aborted")
            if self._persistence_defer_depth == 0 and self._persistence_deferred_dirty:
                self._persistence_deferred_dirty = False
                self._persist()

    def _load(self) -> None:
        try:
            with self.store_path.open(encoding="utf-8") as handle:
                disk_stamp = _file_stamp(handle.fileno())  # of the bytes read, even if replaced since
                data = json.loads(handle.read())
        except FileNotFoundError:
            disk_stamp, data = None, {}  # deleted by another process: start empty, never write it back
        found = data.pop("format_version", 0) if isinstance(data, dict) else 0
        if type(found) is not int or found > STORE_FORMAT_VERSION:
            # Older code could drop or misread newer erasure, trust or history fields.
            raise RuntimeError(
                f"local memory store {self.store_path} was written by a newer Mnemosyne "
                f"(format {found!r} > {STORE_FORMAT_VERSION}); upgrade or restore a backup"
            )
        shared = data.pop(_SHARED_VALUES_KEY, None) if isinstance(data, dict) else None
        # Advisory records are plain JSON, never shared-value encoded. Keep
        # arbitrary scope/answer keys out of the core ledger's marker decoder.
        mental_models = data.pop("mental_models", [])
        documents = data.pop("documents", [])
        observations = data.pop("observations", [])
        knowledge_pages = data.pop("knowledge_pages", [])
        isotonic_calibrators = data.pop("isotonic_calibrators", [])
        # Always decoded, even with no shared table: a store with no large shared value can
        # still carry an escaped user dict that merely looks like a reference (see encode).
        data = _decode_shared_values(data, shared if isinstance(shared, dict) else {})
        self.policy = OperatingPolicy.from_dict(data.get("policy"))
        self._learning_data = data.get("learning_state", {})
        branches = data.get("branches")
        if isinstance(branches, list):
            loaded_branches: dict[str, dict[str, Any]] = {}
            for row in branches:
                if not isinstance(row, dict) or not row.get("name"):
                    continue
                name = str(row["name"])
                meta = loaded_branches.setdefault(
                    name,
                    {
                        "from": row.get("from_branch"),
                        "kind": row.get("kind") or "scratch",
                        "created_at": row.get("created_at") or utc_now().isoformat(),
                        "tenants": [],
                    },
                )
                tenant_id = row.get("tenant_id")
                if tenant_id is not None:
                    meta["tenants"] = sorted(
                        set(meta.get("tenants") or []) | {tenant_id}
                    )
            self.branches = loaded_branches or self.branches
        else:
            self.branches = branches or self.branches
        self.evidence = {
            self._evidence_key(ev.tenant_id, ev.branch, ev.cid or ""): ev
            for ev in (Evidence.from_dict(item) for item in data.get("evidence", []))
        }
        # Another process may have erased a row or cleared its vector: its segments go too.
        self._segment_vectors = {
            key: rows
            for key, rows in self._segment_vectors.items()
            if evidence_segments_storable(
                self.evidence.get(self._evidence_key(*key)),
                [(start, end, vector) for _, start, end, vector in rows],
            )
        }
        self.assertions = {
            self._branch_key(item.tenant_id, item.branch, item.id): _share_sources(item)
            for item in (Assertion.from_dict(row) for row in data.get("assertions", []))
        }
        self.relations = {
            self._branch_key(item.tenant_id, item.branch, item.id): _share_sources(item)
            for item in (Relation.from_dict(row) for row in data.get("relations", []))
        }
        self.preferences = {
            item.id: item
            for item in (
                Preference.from_dict(row) for row in data.get("preferences", [])
            )
        }
        self.justifications = {
            item.id: item
            for item in (
                Justification.from_dict(row) for row in data.get("justifications", [])
            )
        }
        self.contradictions = {
            item.id: item
            for item in (
                Contradiction.from_dict(row) for row in data.get("contradictions", [])
            )
        }
        self.calibrations = {
            (item.tenant_id, item.memory_type): item
            for item in (CalibrationSet(**row) for row in data.get("calibrations", []))
        }
        self._isotonic_calibrators = {}
        for row in isotonic_calibrators:
            if isinstance(row, Mapping) and row.get("tenant_id"):
                mt = str(row.get("memory_type") or "fact")
                self._isotonic_calibrators[(str(row["tenant_id"]), mt)] = (
                    IsotonicCalibrator.from_dict(row)
                )
        self.entities = {
            (str(row["tenant_id"]), str(row["canonical"])): dict(row)
            for row in data.get("entities", [])
            if row.get("tenant_id") and row.get("canonical")
        }
        self.intentions = {
            (item.tenant_id, item.intention_id): item
            for item in (Intention.from_dict(row) for row in data.get("intentions", []))
        }
        self.mental_models = {}
        for row in mental_models:
            item = validate_model_record(
                row["tenant_id"], row["model_id"], row, row["branch"]
            )
            validate_model_version(item.get("version"))
            self.mental_models[
                model_key(item["tenant_id"], item["model_id"], item["branch"])
            ] = item
        self.document_records = {}
        for row in documents:
            item = validate_document_record(row)
            key = document_key(
                item["tenant_id"], item["owner_id"], item["document_id"], item["branch"]
            )
            if key in self.document_records:
                raise ValueError("duplicate document record")
            self.document_records[key] = item
        self.working_memory = {
            self._working_key(item.tenant_id, item.session_id, item.item_id): item
            for item in (
                WorkingMemoryItem.from_dict(row)
                for row in data.get("working_memory", [])
            )
        }
        self.observations = {
            (
                str(row["tenant_id"]),
                str(row["observation_id"]),
                str(row.get("branch", "main")),
            ): dict(row)
            for row in observations
            if isinstance(row, dict) and "tenant_id" in row and "observation_id" in row
        }
        self.knowledge_pages = {
            (
                str(row["tenant_id"]),
                str(row["page_id"]),
                str(row.get("branch", "main")),
            ): dict(row)
            for row in knowledge_pages
            if isinstance(row, dict) and "tenant_id" in row and "page_id" in row
        }
        self.audit_log = list(data.get("audit_log", []))
        self.deletion_log = list(data.get("deletion_log", []))
        self.merge_log = list(data.get("merge_log", []))
        self._disk_stamp = disk_stamp  # last: a load that failed part-way must not be written back

    @contextmanager
    def source_transaction(self, tenant_id: str, branch: str = "main"):
        """Atomically group source append/read/metadata/forget operations.

        This deliberately excludes ingestion queues, providers and other engine
        mutators. A caught nested failure still aborts the whole group. The ledger
        commits once; journal writes follow that commit and remain recoverable
        from the authoritative ledger if the journal itself fails.
        """
        with self._lock:
            current = self._source_transaction_state
            if current is not None:
                try:
                    if (tenant_id, branch) != current["scope"]:
                        raise ValueError("source_transaction scope mismatch")
                    if current["failed"]:
                        raise RuntimeError(
                            "source_transaction was aborted by a nested failure"
                        )
                    yield
                except BaseException:
                    current["failed"] = True
                    raise
                return
            if not isinstance(tenant_id, str) or not tenant_id.strip():
                raise ValueError("tenant_id must be a nonempty string")
            self._require_branch(branch)
            if self._read_only:
                raise RuntimeError("source_transaction requires a writable engine")
            if self._persistence_defer_depth or self._persistence_aborted:
                raise RuntimeError(
                    "source_transaction cannot nest with defer_persistence"
                )
            if self._mental_model_guard_depth:
                raise RuntimeError(
                    "source_transaction cannot nest with mental_model_guard"
                )
            self._overlay_settle(reset=True)
            names = (
                "evidence",
                "assertions",
                "relations",
                "preferences",
                "entities",
                "intentions",
                "mental_models",
                "document_records",
                "working_memory",
                "observations",
                "knowledge_pages",
                "audit_log",
                "deletion_log",
                "merge_log",
                "branches",
                "justifications",
                "contradictions",
                "calibrations",
                "_isotonic_calibrators",
                "_store_version",
                "_learning_data",
                "policy",
                "overlay_stats",
            )
            before = copy.deepcopy({name: getattr(self, name) for name in names})
            persistence = (
                self._persistence_defer_depth,
                self._persistence_deferred_dirty,
                self._persistence_aborted,
            )
            state: dict[str, Any] = {
                "scope": (tenant_id, branch),
                "failed": False,
                "operation_depth": 0,
                "journal": [],
            }
            self._source_transaction_state = state
            self._persistence_defer_depth = 1
            try:
                yield
                if state["failed"]:
                    raise RuntimeError(
                        "source_transaction was aborted by a nested failure"
                    )
                dirty = self._persistence_deferred_dirty
                self._source_transaction_state = None
                (
                    self._persistence_defer_depth,
                    self._persistence_deferred_dirty,
                    self._persistence_aborted,
                ) = persistence
                if dirty:
                    self._persist()
            except BaseException:
                self._overlay_init()
                for name, value in before.items():
                    setattr(self, name, value)
                (
                    self._persistence_defer_depth,
                    self._persistence_deferred_dirty,
                    self._persistence_aborted,
                ) = persistence
                self._passage_bm25_index = None
                self._candidate_memo.clear()
                self._candidate_memo_filts.clear()
                self._relation_security_memo.clear()
                self._relation_verdict_memo.clear()
                self._security_row_memo.clear()
                self._corroboration_memo.clear()
                self._projection_memo.clear()
                self._retrieval_result_cache_nonce = secrets.token_hex(16)
                raise
            finally:
                self._source_transaction_state = None
            callback_error: BaseException | None = None
            for action in state.get("after_commit", []):
                try:
                    action()
                except BaseException as error:
                    if callback_error is None:
                        callback_error = error
            journal_error: Exception | None = None
            for action, record in state["journal"]:
                try:
                    self._write_source_journal(action, record)
                except Exception as error:
                    # A failed append must not skip a later privacy erasure.
                    if journal_error is None:
                        journal_error = error
            if callback_error is not None:
                raise callback_error
            if journal_error is not None:
                raise journal_error

    @contextmanager
    def _source_operation(self, tenant_id: str, branch: str):
        with self._lock:
            state = self._source_transaction_state
            if state is None:
                yield
                return
            try:
                if state["scope"] != (tenant_id, branch):
                    raise ValueError("source_transaction scope mismatch")
                if state["failed"]:
                    raise RuntimeError(
                        "source_transaction was aborted by a nested failure"
                    )
                state["operation_depth"] += 1
                try:
                    yield
                finally:
                    state["operation_depth"] -= 1
            except BaseException:
                state["failed"] = True
                raise

    def _append_source_journal(self, record: dict[str, Any]) -> None:
        self._write_source_journal("append", record)

    def _after_source_commit(self, action: Any) -> None:
        state = self._source_transaction_state
        if state is None:
            action()
        else:
            state.setdefault("after_commit", []).append(action)

    def get_document_record(
        self,
        tenant_id: str,
        owner_id: str,
        document_id: str,
        branch: str = "main",
    ) -> dict[str, Any] | None:
        with self._source_operation(tenant_id, branch):
            key = document_key(tenant_id, owner_id, document_id, branch)
            return copy.deepcopy(self.document_records.get(key))

    def list_document_records(
        self, tenant_id: str, branch: str = "main"
    ) -> list[dict[str, Any]]:
        with self._source_operation(tenant_id, branch):
            model_key(tenant_id, "documents", branch)
            return [
                copy.deepcopy(row)
                for key, row in sorted(self.document_records.items())
                if key[:2] == (tenant_id, branch)
            ]

    def save_document_record(
        self,
        tenant_id: str,
        owner_id: str,
        document_id: str,
        record: dict[str, Any],
        branch: str = "main",
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        with self._source_operation(tenant_id, branch):
            if self._source_transaction_state is None:
                raise RuntimeError("document publication requires source_transaction")
            key = document_key(tenant_id, owner_id, document_id, branch)
            current = self.document_records.get(key)
            saved = prepare_document_save(
                tenant_id,
                owner_id,
                document_id,
                record,
                branch,
                current,
                expected_revision,
            )
            removed = validate_document_sources(
                self, saved, current, self.list_document_records(tenant_id, branch)
            )
            for cid in removed:
                self.evidence[
                    self._evidence_key(tenant_id, branch, cid)
                ].retired_at = parse_dt(saved["updated_at"])
            self._scrub_automatic_knowledge(tenant_id, branch, set(removed))
            self.document_records[key] = saved
            for model_id, model in list(self.mental_models.items()):
                if model_id[:2] == (tenant_id, branch) and record_affected_model(model, set(removed)):
                    self.mental_models[model_id] = invalidate_model_record(model)
            self._audit(
                tenant_id,
                owner_id,
                "save_document_record",
                document_id,
                {
                    "branch": branch,
                    "revision": saved["revision"],
                    "retired": len(removed),
                },
                source="document",
            )
            self._persist()
            return copy.deepcopy(saved)

    def _write_source_journal(self, action: str, record: dict[str, Any]) -> None:
        if self._journal_dir is None:
            return
        state = self._source_transaction_state
        if state is not None:
            if action != "append":
                # Never write plaintext for a source created and erased in the
                # same transaction, even temporarily in the post-commit journal.
                state["journal"][:] = [
                    (op, item)
                    for op, item in state["journal"]
                    if not (op == "append" and item["cid"] == record["cid"])
                ]
            state["journal"].append((action, record))
        else:
            journal = CIDJournal(
                self._journal_dir / journal_filename(record["tenant_id"])
            )
            if action == "append":
                journal.append(record)
            elif action == "purge":
                journal.purge(record["cid"], tenant_id=record["tenant_id"])
            else:
                journal.tombstone(
                    record["cid"], salted_hash=record["salted_hash"],
                    erased_at=record["erased_at"], tenant_id=record["tenant_id"],
                )

    @contextmanager
    def mental_model_guard(self, tenant_id: str):
        """Hold the local source/model lock for final snapshot and publication.

        This guard excludes writes through this engine instance; it is not a
        transaction or an inter-process lock. Do not run providers under it.
        """
        with self._lock:
            if self._source_transaction_state is not None:
                self._source_transaction_state["failed"] = True
                raise RuntimeError(
                    "mental_model_guard cannot nest with source_transaction"
                )
            model_key(tenant_id, "guard", "main")
            self._mental_model_guard_depth += 1
            try:
                yield
            finally:
                self._mental_model_guard_depth -= 1

    def get_mental_model_record(
        self, tenant_id: str, model_id: str, branch: str = "main"
    ) -> dict[str, Any] | None:
        key = model_key(tenant_id, model_id, branch)
        with self._lock:
            row = self.mental_models.get(key)
            return copy_model_json(row) if row is not None else None

    def list_mental_model_records(
        self, tenant_id: str, branch: str = "main"
    ) -> list[dict[str, Any]]:
        model_key(tenant_id, "list", branch)
        with self._lock:
            return [
                copy_model_json(row)
                for key, row in sorted(self.mental_models.items())
                if key[:2] == (tenant_id, branch)
            ]

    def save_mental_model_record(
        self,
        tenant_id: str,
        model_id: str,
        record: dict[str, Any],
        *,
        branch: str = "main",
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        key = model_key(tenant_id, model_id, branch)
        with self._lock:
            if self._read_only:
                raise PermissionError("mental model storage is read-only")
            self._require_branch(branch)
            current = self.mental_models.get(key)
            saved = prepare_model_save(
                tenant_id, model_id, record, branch, current, expected_version
            )
            saved = scrub_erased_model(saved, self._erased_on(tenant_id, branch, cited_model_cids(saved)))
            before_version = self._store_version
            self.mental_models[key] = saved
            try:
                self._persist_source_change(False)
            except BaseException:
                if current is None:
                    self.mental_models.pop(key, None)
                else:
                    self.mental_models[key] = current
                self._store_version = before_version
                raise
            return copy_model_json(saved)

    def delete_mental_model_record(
        self,
        tenant_id: str,
        model_id: str,
        *,
        branch: str = "main",
        expected_version: int,
    ) -> bool:
        key = model_key(tenant_id, model_id, branch)
        validate_model_version(expected_version)
        with self._lock:
            if self._read_only:
                raise PermissionError("mental model storage is read-only")
            current = self.mental_models.get(key)
            if current is None:
                return False
            if current["version"] != expected_version:
                raise MentalModelConflict("mental model version conflict")
            before_version = self._store_version
            del self.mental_models[key]
            try:
                self._persist_source_change(False)
            except BaseException:
                self.mental_models[key] = current
                self._store_version = before_version
                raise
            return True

    # ---------------------------------------------------------------------------
    # Observations & Living Knowledge Pages (Milestone 2)
    # ---------------------------------------------------------------------------

    def observation_upsert(
        self,
        observation_or_tenant: Observation | dict[str, Any] | str,
        observation: Observation | dict[str, Any] | None = None,
        branch: str = "main",
    ) -> str:
        tenant_id, obs, branch = normalize_observation_arg(
            observation_or_tenant, observation, branch
        )
        with self._lock:
            if self._read_only:
                raise PermissionError("observation storage is read-only")
            self._require_branch(branch)
            prepare_observation_for_upsert(
                obs, lambda cid: self.get_evidence(tenant_id, cid, branch=branch),
                self._erased_on(tenant_id, branch, observation_cited_cids(obs)),
            )
            key = (tenant_id, obs.observation_id, branch)
            previous = self.observations.get(key)
            # A vector of the old text (or of a less restricted row) must not survive the edit.
            if previous is not None and (
                previous.get("content") != obs.content
                or int(obs.sensitivity) > int(previous.get("sensitivity", 0) or 0)
                or obs.access_policy != previous.get("access_policy")
            ):
                self._item_embeddings.pop(("observation", tenant_id, branch, obs.observation_id), None)
            self.observations[key] = obs.to_dict()
            self.audit_log.append(
                {
                    "op": "observation_upsert",
                    "tenant_id": tenant_id,
                    "branch": branch,
                    "observation_id": obs.observation_id,
                    "subject": obs.subject,
                    "topic": obs.topic,
                    "standing": obs.standing,
                    "at": dt_to_json(utc_now()),
                }
            )
            self._persist()
            return obs.observation_id

    def observation_get(
        self,
        tenant_id: str,
        observation_id: str,
        branch: str = "main",
        *,
        validate_custody: bool = True,
    ) -> Observation | None:
        key = (tenant_id, observation_id, branch)
        with self._lock:
            row = self.observations.get(key)
            if row is None:
                return None
            obs = Observation.from_dict(row)
            if (
                validate_custody
                and obs.status == "active"
                and observation_lost_custody(
                    obs, lambda cid: self.get_evidence(tenant_id, cid, branch=branch)
                )
            ):
                diff = retract_observation_for_custody(obs)
                self.observations[key] = obs.to_dict()
                self.audit_log.append(
                    {
                        "op": "observation_retract",
                        "tenant_id": tenant_id,
                        "branch": branch,
                        "observation_id": observation_id,
                        **diff,
                        "at": dt_to_json(utc_now()),
                    }
                )
                self._persist()
            return obs

    def observation_list(
        self,
        tenant_id: str,
        branch: str = "main",
        *,
        subject: str | None = None,
        topic: str | None = None,
        user_id: str | None = None,
        status: str = "active",
        limit: int = 100,
    ) -> list[Observation]:
        with self._lock:
            items: list[Observation] = []
            for (t, _, b), row in self.observations.items():
                if t != tenant_id or b != branch:
                    continue
                if subject is not None and row.get("subject") != subject:
                    continue
                if topic is not None and row.get("topic") != topic:
                    continue
                if user_id is not None and row.get("user_id") != user_id:
                    continue
                if status != "all" and row.get("status") != status:
                    continue
                items.append(Observation.from_dict(row))
            items.sort(key=lambda item: item.created_at, reverse=True)
            return drop_lost_custody_observations(self, tenant_id, branch, items[:limit], status)

    def observation_watermark(self, tenant_id: str, branch: str = "main") -> tuple[Any, ...]:
        """Moves whenever an observation changes: every mutator persists, bumping the version."""
        with self._lock:
            return (id(self), self._store_version)

    def observation_reconcile(
        self,
        tenant_id: str,
        branch: str = "main",
        *,
        observation: Observation | dict[str, Any],
    ) -> tuple[Observation, bool]:
        obs = (
            Observation.from_dict(observation)
            if isinstance(observation, dict)
            else observation
        )
        with self._lock:
            if self._read_only:
                raise PermissionError("observation storage is read-only")
            self._require_branch(branch)
            existing_row = None
            for (t, _, b), row in self.observations.items():
                if (
                    t == tenant_id
                    and b == branch
                    and row.get("subject") == obs.subject
                    and row.get("topic") == obs.topic
                    and row.get("user_id") == obs.user_id
                    and row.get("status") == "active"
                ):
                    existing_row = row
                    break

            if existing_row is not None:
                existing_obs = Observation.from_dict(existing_row)
                reconciled, is_contradiction = reconcile_observation(
                    existing_obs, obs,
                    evidence_getter=lambda cid: self.get_evidence(tenant_id, cid, branch=branch),
                )
                if is_contradiction:
                    existing_obs.status = "superseded"
                    existing_obs.superseded_by = reconciled.observation_id
                    existing_obs.updated_at = utc_now()
                    self.observation_upsert(existing_obs, branch=branch)
                    self.observation_upsert(reconciled, branch=branch)
                else:
                    self.observation_upsert(reconciled, branch=branch)
                self.audit_log.append(
                    {
                        "op": "observation_reconcile",
                        "tenant_id": tenant_id,
                        "branch": branch,
                        "observation_id": reconciled.observation_id,
                        "is_contradiction": is_contradiction,
                        "at": dt_to_json(utc_now()),
                    }
                )
                self._persist()
                return reconciled, is_contradiction
            else:
                self.observation_upsert(obs, branch=branch)
                return obs, False

    def observation_retract(
        self,
        tenant_id: str,
        observation_id: str,
        branch: str = "main",
        *,
        reason: str = "user_retraction",
        actor: str = "system",
    ) -> bool:
        key = (tenant_id, observation_id, branch)
        with self._lock:
            if self._read_only:
                raise PermissionError("observation storage is read-only")
            row = self.observations.get(key)
            if row is None:
                return False
            obs = Observation.from_dict(row)
            obs.status = "retracted"
            obs.updated_at = utc_now()
            self.observations[key] = obs.to_dict()
            self._item_embeddings.pop(("observation", tenant_id, branch, observation_id), None)
            self.audit_log.append(
                {
                    "op": "observation_retract",
                    "tenant_id": tenant_id,
                    "branch": branch,
                    "observation_id": observation_id,
                    "reason": reason,
                    "actor": actor,
                    "at": dt_to_json(utc_now()),
                }
            )
            self._persist()
            return True

    def _scrub_automatic_knowledge(self, tenant_id: str, branch: str, affected_cids: set[str] | None = None) -> None:
        from mnemosyne.knowledge_pages import scrub_automatic_pages
        records = [r for (t, _, b), r in self.knowledge_pages.items() if t == tenant_id and b == branch]
        for row in scrub_automatic_pages(records, affected_cids):
            self.knowledge_pages[(tenant_id, row["page_id"], branch)] = row
            self._item_embeddings.pop(("knowledge_page", tenant_id, branch, row["page_id"]), None)

    def knowledge_source_batch(self, tenant_id: str, branch: str = "main", *,
                               collection: str = "assertions", after: str = "",
                               limit: int = 256, ids: list[str] | None = None,
                               user_id: str | None = None, entity_bearing: bool = False,
                               citing: str | None = None) -> list[dict[str, Any]]:
        """Bounded ordered source rows for automatic knowledge maintenance (preferences are tenant-wide).

        ``user_id``, ``entity_bearing`` (see :func:`entity_bearing_assertion`) and
        ``citing`` (any status) narrow assertion scans without changing row shape."""
        _check_knowledge_source_scan(collection, limit, entity_bearing, citing)
        with self._lock:
            rows = ([p for p in self.preferences.values() if p.tenant_id == tenant_id] if collection == "preferences"
                    else getattr(self, collection).in_branch(tenant_id, branch).values())
            key = "cid" if collection == "evidence" else "id"
            selected = [r for r in rows if (getattr(r, key) or "") > after
                        and (ids is None or getattr(r, key) in ids)
                        and (user_id is None or r.user_id == user_id)
                        and (citing is None or citing in r.source_evidence_cids)
                        and (not entity_bearing or entity_bearing_assertion(
                            r.predicate, r.status, r.calibration))]
            return [r.to_dict() for r in sorted(selected, key=lambda r: getattr(r, key))[:limit]]

    def knowledge_page_create(
        self,
        page_or_tenant: KnowledgePage | dict[str, Any] | str,
        page: KnowledgePage | dict[str, Any] | None = None,
        branch: str = "main",
    ) -> str:
        tenant_id, kp, branch = normalize_knowledge_page_arg(
            page_or_tenant, page, branch
        )

        with self._lock:
            if self._read_only:
                raise PermissionError("knowledge page storage is read-only")
            self._require_branch(branch)
            norm_path = validate_knowledge_page_path(kp.path)
            for (t, _, b), existing in self.knowledge_pages.items():
                if (
                    t == tenant_id
                    and b == branch
                    and existing.get("path") == norm_path
                    and existing.get("user_id", "") == kp.user_id
                    and existing.get("status") not in ("retired", "archived")
                ):
                    raise KnowledgePageConflict(
                        f"KnowledgePage path {kp.path!r} already exists on branch {branch!r}"
                    )
            key = (tenant_id, kp.page_id, branch)
            if key in self.knowledge_pages:
                raise KnowledgePageConflict(
                    f"KnowledgePage already exists with page_id {kp.page_id!r}"
                )
            verify_knowledge_page_acyclic_custody(
                kp,
                get_observation=lambda oid: self.observation_get(
                    tenant_id, oid, branch=branch, validate_custody=False
                ),
                get_evidence=lambda cid: self.get_evidence(
                    tenant_id, cid, branch=branch
                ),
            )
            kp_dict = kp.to_dict()
            self.knowledge_pages[key] = kp_dict
            maint_emb = (kp_dict.get("maintenance") or {}).get("embedding")
            # A caller-supplied vector carries no space stamp.
            self._item_embedding_spaces.pop(("knowledge_page", tenant_id, branch, kp.page_id), None)
            if isinstance(maint_emb, list) and maint_emb:
                self._item_embeddings[("knowledge_page", tenant_id, branch, kp.page_id)] = [
                    float(v) for v in maint_emb
                ]
            else:
                self._item_embeddings.pop(("knowledge_page", tenant_id, branch, kp.page_id), None)
            self.audit_log.append(
                {
                    "op": "knowledge_page_create",
                    "tenant_id": tenant_id,
                    "branch": branch,
                    "page_id": kp.page_id,
                    "path": kp.path,
                    "at": dt_to_json(utc_now()),
                }
            )
            self._persist()
            return kp.page_id

    def knowledge_page_update(
        self,
        page_or_tenant: KnowledgePage | dict[str, Any] | str,
        page: KnowledgePage | dict[str, Any] | None = None,
        branch: str = "main",
        *,
        expected_version: int | None = None,
    ) -> KnowledgePage:
        tenant_id, kp, branch = normalize_knowledge_page_arg(
            page_or_tenant, page, branch
        )

        with self._lock:
            if self._read_only:
                raise PermissionError("knowledge page storage is read-only")
            self._require_branch(branch)
            norm_path = validate_knowledge_page_path(kp.path)
            key = (tenant_id, kp.page_id, branch)
            current = self.knowledge_pages.get(key)
            if current is None:
                raise CustodyNotFoundError(f"KnowledgePage {kp.page_id} not found")
            if (
                expected_version is not None
                and current.get("version", 1) != expected_version
            ):
                raise KnowledgePageConflict(
                    f"KnowledgePage revision conflict: expected {expected_version}, found {current.get('version')}"
                )
            for (t, pid, b), existing in self.knowledge_pages.items():
                if (
                    t == tenant_id
                    and b == branch
                    and pid != kp.page_id
                    and existing.get("path") == norm_path
                    and existing.get("user_id", "") == kp.user_id
                    and existing.get("status") not in ("retired", "archived")
                ):
                    raise KnowledgePageConflict(
                        f"KnowledgePage path {kp.path!r} already exists on branch {branch!r}"
                    )
            verify_knowledge_page_acyclic_custody(
                kp,
                get_observation=lambda oid: self.observation_get(
                    tenant_id, oid, branch=branch, validate_custody=False
                ),
                get_evidence=lambda cid: self.get_evidence(
                    tenant_id, cid, branch=branch
                ),
            )
            kp.version = current.get("version", 1) + 1
            kp.updated_at = utc_now()
            current_maint = current.get("maintenance") or {}
            if (
                (kp.title, kp.content_markdown) != (current.get("title"), current.get("content_markdown"))
                and "embedding" in kp.maintenance
                and kp.maintenance.get("embedding") == current_maint.get("embedding")
            ):
                # The vector only round-tripped through the loaded page: it embeds the old text.
                kp.maintenance = {k: v for k, v in kp.maintenance.items() if k != "embedding"}
                if kp.maintenance.get("schema") == "mnemosyne.automatic-knowledge/v1":
                    kp.maintenance["embedding"] = []
            kp_dict = kp.to_dict()
            self.knowledge_pages[key] = kp_dict
            maint_emb = (kp_dict.get("maintenance") or {}).get("embedding")
            # A caller-supplied vector carries no space stamp.
            self._item_embedding_spaces.pop(("knowledge_page", tenant_id, branch, kp.page_id), None)
            if isinstance(maint_emb, list) and maint_emb:
                self._item_embeddings[("knowledge_page", tenant_id, branch, kp.page_id)] = [
                    float(v) for v in maint_emb
                ]
            else:
                self._item_embeddings.pop(("knowledge_page", tenant_id, branch, kp.page_id), None)
            self.audit_log.append(
                {
                    "op": "knowledge_page_update",
                    "tenant_id": tenant_id,
                    "branch": branch,
                    "page_id": kp.page_id,
                    "version": kp.version,
                    "at": dt_to_json(utc_now()),
                }
            )
            self._persist()
            return kp

    def knowledge_page_get(
        self,
        tenant_id: str,
        page_id_or_path_or_branch: str | None = None,
        branch: str = "main",
        *,
        page_id: str | None = None,
        path: str | None = None,
        validate_custody: bool = True,
        user_id: str | None = None,
    ) -> KnowledgePage | None:
        actual_branch, actual_page_id, actual_path = resolve_knowledge_page_lookup(
            page_id_or_path_or_branch, branch=branch, page_id=page_id, path=path
        )

        with self._lock:
            row = None
            if actual_page_id is not None:
                row = self.knowledge_pages.get(
                    (tenant_id, actual_page_id, actual_branch)
                )
                # Another owner's page reads as missing; an unowned page is tenant-shared.
                if row is not None and user_id is not None and row.get("user_id", "") not in (user_id, ""):
                    row = None
            elif actual_path is not None:
                norm = validate_knowledge_page_path(actual_path)
                for (t, _, b), r in self.knowledge_pages.items():
                    if (
                        t == tenant_id
                        and b == actual_branch
                        and r.get("path") == norm
                        and r.get("status") not in ("retired", "archived")
                        and (user_id is None or r.get("user_id", "") in (user_id, ""))
                    ):
                        row = r
                        # With an owner: their own page first, else the tenant-shared one.
                        if user_id is None or r.get("user_id", "") == user_id:
                            break
            if row is None:
                return None
            kp = KnowledgePage.from_dict(row)
            if validate_custody and kp.maintenance.get("schema") == "mnemosyne.automatic-knowledge/v1":
                from mnemosyne.knowledge_maintenance import automatic_page_current
                from mnemosyne.knowledge_pages import scrub_automatic_pages
                if not automatic_page_current(self, kp):
                    return KnowledgePage.from_dict(scrub_automatic_pages([kp.to_dict()])[0])
            if validate_custody:
                try:
                    verify_knowledge_page_acyclic_custody(
                        kp,
                        get_observation=lambda oid: self.observation_get(
                            tenant_id, oid, branch=actual_branch, validate_custody=False
                        ),
                        get_evidence=lambda cid: self.get_evidence(
                            tenant_id, cid, branch=actual_branch
                        ),
                    )
                except Exception:
                    kp.status = "stale"
                    kp.updated_at = utc_now()
                    self.knowledge_pages[(tenant_id, kp.page_id, actual_branch)] = (
                        kp.to_dict()
                    )
                    self._persist()
            return kp

    def knowledge_page_list(
        self,
        tenant_id: str,
        branch: str = "main",
        *,
        path_prefix: str | None = None,
        folder: str | None = None,
        tags: list[str] | None = None,
        status: str = "active",
        limit: int = 100,
        user_id: str | None = None,
    ) -> list[KnowledgePage]:
        with self._lock:
            items: list[KnowledgePage] = []
            for (t, _, b), row in self.knowledge_pages.items():
                if t != tenant_id or b != branch:
                    continue
                if status != "all" and row.get("status") != status:
                    continue
                if user_id is not None and row.get("user_id", "") not in (user_id, ""):
                    continue
                items.append(KnowledgePage.from_dict(row))
            items.sort(key=lambda p: p.path)
            return filter_knowledge_pages(
                items,
                engine=self,
                path_prefix=path_prefix,
                folder=folder,
                tags=tags,
                status=status,
            )[:limit]

    def knowledge_page_archive(
        self,
        tenant_id: str,
        page_id_or_path_or_branch: str | None = None,
        branch: str = "main",
        *,
        page_id: str | None = None,
        path: str | None = None,
        reason: str = "archived",
        actor: str = "system",
        user_id: str | None = None,
    ) -> bool:
        kp = self.knowledge_page_get(
            tenant_id,
            page_id_or_path_or_branch,
            branch=branch,
            page_id=page_id,
            path=path,
            validate_custody=False,
            user_id=user_id,
        )
        if kp is None:
            return False
        key = (tenant_id, kp.page_id, branch)
        with self._lock:
            if self._read_only:
                raise PermissionError("knowledge page storage is read-only")
            row = self.knowledge_pages.get(key)
            if row is None:
                return False
            archived_kp = KnowledgePage.from_dict(row)
            archived_kp.status = "archived"
            archived_kp.version = archived_kp.version + 1
            archived_kp.updated_at = utc_now()
            if isinstance(archived_kp.maintenance, dict) and "embedding" in archived_kp.maintenance:
                archived_kp.maintenance = {
                    **archived_kp.maintenance,
                    "embedding": [],
                } if archived_kp.maintenance.get("schema") == "mnemosyne.automatic-knowledge/v1" else {
                    k: v for k, v in archived_kp.maintenance.items() if k != "embedding"
                }
            self.knowledge_pages[key] = archived_kp.to_dict()
            self._item_embeddings.pop(("knowledge_page", tenant_id, branch, archived_kp.page_id), None)
            self.audit_log.append(
                {
                    "op": "knowledge_page_archive",
                    "tenant_id": tenant_id,
                    "branch": branch,
                    "page_id": archived_kp.page_id,
                    "version": archived_kp.version,
                    "reason": reason,
                    "actor": actor,
                    "at": dt_to_json(utc_now()),
                }
            )
            self._persist()
            return True

    @contextmanager
    def _evidence_mutation_guard(self, key: str):
        """Roll back one append or metadata assignment if its immediate write fails.

        Call under ``_lock``. These operations replace a row or its metadata,
        never mutate the previous metadata in place. The evidence epoch remains
        monotonic so readers invalidate source-derived caches after a rollback.
        This is not an outer ``defer_persistence`` transaction, and post-commit
        journal failures must stay outside the guard.
        """
        previous = self.evidence.get(key)
        previous_metadata = previous.metadata if previous is not None else None
        # Scrubbing replaces records rather than mutating them. Retain references
        # for rollback without copying every topic's prose on each source append.
        previous_pages = self.knowledge_pages.copy()
        audit_length = len(self.audit_log)
        store_version = self._store_version
        try:
            yield
        except BaseException:
            self.knowledge_pages = previous_pages
            if previous is None:
                self.evidence.pop(key, None)
            else:
                previous.metadata = previous_metadata
                self.evidence[key] = previous
            del self.audit_log[audit_length:]
            self._store_version = store_version
            raise

    def append_evidence(self, ev: Evidence, branch: str = "main", *, fresh_capture: bool = False) -> str:
        with self._source_operation(ev.tenant_id, branch):
            return self._append_source_evidence(ev, branch, fresh_capture)

    def _append_source_evidence(self, ev: Evidence, branch: str = "main", fresh_capture: bool = False) -> str:
        if ev.retired_at is not None:
            raise ValueError("append_evidence cannot set retired_at")
        access_policy = validate_access_policy(ev.access_policy, tenant_id=ev.tenant_id, location="evidence.access_policy")
        with self._lock, ExitStack() as journal_scope:
            journal_append = None
            if self._journal_dir is not None:
                journal = CIDJournal(self._journal_dir / journal_filename(ev.tenant_id))
                if self._source_transaction_state is None:
                    # Hold tenant admission from here through the ledger write and its journal
                    # line, so an aliasing tenant id is refused before either is stored.
                    journal_append = journal_scope.enter_context(journal.owned_append(ev.tenant_id))
                else:
                    # shortcut: inside a source_transaction the line is published at commit, where
                    # CIDJournal.append checks ownership again; the lock is not held across a batch.
                    journal.validate_owner(ev.tenant_id)
            self._require_branch(branch)
            cid = evidence_cid(
                ev.content,
                tenant_id=ev.tenant_id,
                user_id=ev.user_id,
                source_type=ev.source_type,
                content_pointer=ev.content_pointer,
                modality=ev.modality,
                sensitivity=int(ev.sensitivity),
                document_segment_id=ev.document_segment_id,
            )
            # A tombstone written before NUL normalisation addresses the raw NUL bytes.
            replay_contents = {ev.content, ev.content.replace("\ufffd", "\x00")}
            unscoped_cids = {
                evidence_unscoped_cid(
                    content,
                    tenant_id=ev.tenant_id,
                    source_type=ev.source_type,
                    content_pointer=ev.content_pointer,
                    modality=ev.modality,
                )
                for content in replay_contents
            }
            # A fresh user statement (see MemoryEngine.append_evidence) is fenced only by a tombstone at its own cid.
            for existing in () if fresh_capture else self.evidence.in_branch(ev.tenant_id, branch).values():
                if (
                    existing.tenant_id == ev.tenant_id
                    and existing.branch == branch
                    and existing.erased
                    and existing.source_type == ev.source_type
                    and existing.content_pointer == ev.content_pointer
                    and existing.modality == ev.modality
                    and existing.cid
                    and (
                        # An unsegmented tombstone fences every unsegmented replay and its owner's own
                        # segments; another owner's segment is that owner's independent custody.
                        (
                            existing.document_segment_id is None
                            and (ev.document_segment_id is None or existing.user_id in (ev.user_id, ""))
                        )
                        or (
                            existing.document_segment_id == ev.document_segment_id
                            and existing.user_id == ev.user_id
                        )
                    )
                ):
                    replay_cids = {
                        evidence_cid(
                            content,
                            tenant_id=ev.tenant_id,
                            user_id=existing.user_id,
                            source_type=ev.source_type,
                            content_pointer=ev.content_pointer,
                            modality=ev.modality,
                            sensitivity=int(existing.sensitivity),
                            document_segment_id=existing.document_segment_id,
                        )
                        for content in replay_contents
                    }
                    if existing.cid in replay_cids or existing.cid in unscoped_cids:
                        cid = existing.cid
                        break
            key = self._evidence_key(ev.tenant_id, branch, cid)
            with self._evidence_mutation_guard(key):
                existing = self.evidence.get(key)
                reality_class = self._classify_evidence_reality(ev)
                if existing:
                    op = (
                        "append_evidence.blocked_erased_replay"
                        if existing.erased
                        else "append_evidence.noop_dedup"
                    )
                    self._audit(
                        ev.tenant_id,
                        ev.actor,
                        op,
                        cid,
                        {
                            "branch": branch,
                            "source_type": ev.source_type,
                            "source_identity": ev.source_identity,
                        },
                        source=ev.source_type,
                        trust_tier=ev.trust_tier,
                        capability_tags=ev.capability_tags,
                    )
                    self._persist_source_change((ev.tenant_id, "evidence", branch, cid))
                    return cid
                budget_report: dict[str, Any] | None = None
                if reality_class in {
                    "self_generated",
                    "simulated",
                } and not source_backed_summary(
                    ev,
                    lambda cid: self.get_evidence(ev.tenant_id, cid, branch),
                    self._classify_evidence_reality,
                    branch=branch,
                ):
                    current_events, current_bytes = self._self_generation_budget_usage(
                        tenant_id=ev.tenant_id,
                        branch=branch,
                    )
                    budget_report = self_generation_budget_report(
                        current_events=current_events,
                        incoming_events=1,
                        current_bytes=current_bytes,
                        incoming_bytes=len(ev.content),
                        max_events=self.policy.self_generation_budget_max_events,
                        window_ticks=self.policy.self_generation_budget_window_ticks,
                    )
                    if not budget_report["allowed"]:
                        self._audit(
                            ev.tenant_id,
                            ev.actor,
                            "append_evidence.self_generation_budget_deferred",
                            cid,
                            {
                                "branch": branch,
                                "source_type": ev.source_type,
                                "source_identity": ev.source_identity,
                                "reality_class": reality_class,
                                "self_generation_budget": budget_report,
                                "stored": False,
                                "reversible_pointer_preserved": bool(
                                    ev.content_pointer
                                ),
                            },
                            source=ev.source_type,
                            trust_tier=ev.trust_tier,
                            capability_tags=ev.capability_tags,
                        )
                        self._persist_source_change((ev.tenant_id, "evidence", branch, cid))
                        return cid
                stored = copy.deepcopy(ev)
                stored.cid = cid
                stored.branch = branch
                stored.access_policy = access_policy
                if stored.embedding and not may_embed_item(
                    sensitivity=int(stored.sensitivity),
                    access_policy=stored.access_policy,
                ):
                    stored.embedding = None
                stored.metadata = dict(stored.metadata)
                stored.metadata.setdefault("reality_class", reality_class)
                stored.metadata["embedding_partition"] = vector_partition_for_item(
                    sensitivity=int(stored.sensitivity),
                    access_policy=stored.access_policy,
                )
                if budget_report is not None:
                    stored.metadata["self_generation_budget"] = budget_report
                    stored.metadata["self_generation_lifecycle"] = {
                        "status": "budgeted_low_groundedness",
                        "demotable": True,
                        "gc_after_idle_ticks": self.policy.self_generation_gc_after_idle_ticks,
                        "pointer_preserved": bool(stored.content_pointer or stored.cid),
                        "critical_path_allowed": False,
                    }
                self.evidence[key] = stored
                if (
                    stored.source_type not in OPERATIONAL_SOURCE_TYPES
                    and not stored.erased
                    and stored.content
                ):
                    self._temporal_anchors_cache()[key] = (
                        extract_write_time_temporal_anchors(
                            stored.content,
                            created_at=anchor_reference_time(stored.created_at, stored.metadata),
                            actor=stored.actor,
                            tz=stored.metadata.get("source_timezone"),
                        )
                    )
                    self._temporal_intervals_cache()[key] = (
                        extract_write_time_temporal_intervals(
                            stored.content,
                            created_at=anchor_reference_time(stored.created_at, stored.metadata),
                            actor=stored.actor,
                            tz=stored.metadata.get("source_timezone"),
                        )
                    )
                else:
                    self._temporal_anchors_cache()[key] = []
                    self._temporal_intervals_cache()[key] = []
                self._audit(
                    ev.tenant_id,
                    ev.actor,
                    "append_evidence",
                    cid,
                    {
                        "source_type": ev.source_type,
                        "source_identity": ev.source_identity,
                        "branch": branch,
                    },
                    source=ev.source_type,
                    trust_tier=ev.trust_tier,
                    capability_tags=ev.capability_tags,
                )
                self._persist_source_change((ev.tenant_id, "evidence", branch, cid))
            if self._journal_dir is not None:
                (journal_append or self._append_source_journal)(
                    {
                        "cid": stored.cid,
                        "tenant_id": stored.tenant_id,
                        "kind": "evidence",
                        "content": stored.content,
                        "created_at": stored.created_at.isoformat(),
                    }
                )
            return cid

    def _self_generation_budget_usage(
        self, *, tenant_id: str, branch: str
    ) -> tuple[int, int]:
        events = 0
        byte_count = 0
        ticks = 0
        for key, item in reversed(self.evidence.items()):
            key_tenant, key_branch, _ = key.split(":", 2)
            if key_tenant != tenant_id or key_branch != branch or item.erased:
                continue
            if self._classify_evidence_reality(item) not in {
                "self_generated",
                "simulated",
            }:
                # A window tick is one non-self-generated row; older rows are outside the window.
                ticks += 1
                if ticks >= self.policy.self_generation_budget_window_ticks:
                    break
                continue
            if source_backed_summary(
                item,
                lambda cid: self.get_evidence(tenant_id, cid, branch),
                self._classify_evidence_reality,
            ):
                continue
            events += 1
            byte_count += len(item.content or "")
        return events, byte_count

    def _temporal_anchors_cache(self) -> dict[str, list[str]]:
        cache = getattr(self, "_evidence_temporal_anchors", None)
        if cache is None:
            cache = {}
            self._evidence_temporal_anchors = cache
        return cache

    def _temporal_intervals_cache(self) -> dict[str, list[dict[str, str]]]:
        cache = getattr(self, "_evidence_temporal_intervals", None)
        if cache is None:
            cache = {}
            self._evidence_temporal_intervals = cache
        return cache

    def get_evidence(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> Evidence | None:
        with self._source_operation(tenant_id, branch):
            # A deep copy, so reading the row directly is safe; a thin canary's row is its
            # parent's, and the copy a full branch would hand out carries the canary's name.
            ev = self._evidence_row(tenant_id, branch, cid)
            if ev and not ev.erased:
                clone = copy.deepcopy(ev)
                clone.branch = branch
                return clone
            return None

    _get_evidence_orig = get_evidence

    def evidence_metadata_many(
        self, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> dict[str, dict[str, Any]]:
        """Metadata of live evidence rows by cid, like SqliteEngine.evidence_metadata_many."""
        found: dict[str, dict[str, Any]] = {}
        with self._source_operation(tenant_id, branch):
            for cid in dict.fromkeys(cids):
                ev = self._evidence_row(tenant_id, branch, cid) if cid else None
                if ev is not None and not ev.erased:
                    found[cid] = copy.deepcopy(ev.metadata)
        return found

    def _get_evidence_readonly(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> Evidence | None:
        """Read-only view of an evidence row for internal custody checks (no deep copy)."""
        with self._source_operation(tenant_id, branch):
            ev = self._evidence_row(tenant_id, branch, cid)
            if ev and not ev.erased:
                if ev.branch == branch:
                    return ev
                clone = copy.copy(ev)
                clone.branch = branch
                return clone
            return None

    def get_evidence_for_read(
        self,
        tenant_id: str,
        cid: str,
        branch: str = "main",
        *,
        access_context: Mapping[str, Any] | None = None,
    ) -> Evidence | None:
        with self._lock:
            return read_evidence_for_context(
                self, tenant_id, cid, branch, access_context=access_context
            )

    def evidence_created_at(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> datetime | None:
        """The row's own time, without the access-policy snapshot ``get_evidence`` returns.

        Retrieval dates hits from this read. Grounded answering fingerprints
        ``access_policy`` across ``get_evidence`` calls, so a timestamp lookup
        must not be one of those observations.
        """

        with self._lock:
            ev = self._evidence_row(tenant_id, branch, cid)
            if ev and not ev.erased:
                return ev.created_at
            return None

    def evidence_created_at_many(
        self, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> dict[str, datetime]:
        """Times of several rows in one read (see ``evidence_created_at``).

        A cid with no live row is absent from the mapping, never ``None``.
        """

        found: dict[str, datetime] = {}
        with self._lock:
            for cid in dict.fromkeys(cids):
                ev = self._evidence_row(tenant_id, branch, cid)
                if ev and not ev.erased and ev.created_at is not None:
                    found[cid] = ev.created_at
        return found

    def assertions_citing(
        self, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> list[Assertion]:
        """Live and superseded assertions that cite any of ``cids``, plus the successors on their
        ``superseded_by`` chains, as detached copies."""

        wanted = set(cids)
        # shortcut: scans the branch's assertions on every search; index cid -> assertion if that shows up in latency
        # Read through a canary overlay instead of settling it: settling turns every gate canary into a full branch.
        with self._lock, self._overlay_context():
            rows: dict[str, Assertion] = {}
            overlay = (self._overlays or {}).get(branch)
            if overlay is not None and overlay.tenant_id == tenant_id:
                rows = {item.id: item for item in self._assertion_items.in_branch(tenant_id, overlay.parent).values()}
            rows.update({item.id: item for item in self._assertion_items.in_branch(tenant_id, branch).values()})
            found = {
                item.id: item
                for item in rows.values()
                if item.status in {"active", "contested", "superseded"}
                and not wanted.isdisjoint(item.source_evidence_cids)
            }
            chain = [item.superseded_by for item in found.values() if item.status == "superseded" and item.superseded_by]
            while chain:
                successor = rows.get(chain.pop())
                if successor is not None and successor.id not in found:
                    found[successor.id] = successor
                    if successor.status == "superseded" and successor.superseded_by:
                        chain.append(successor.superseded_by)
            # Timestamps and scalar fields are immutable. Detach the mutable
            # fields without recursively copying every datetime on the read path.
            return [replace(item, scope=copy.deepcopy(item.scope),
                            calibration=copy.deepcopy(item.calibration),
                            access_policy=copy.deepcopy(item.access_policy),
                            source_evidence_cids=list(item.source_evidence_cids))
                    for item in found.values()]

    def list_raptor_summaries(
        self, tenant_id: str, branch: str = "main"
    ) -> list[Evidence]:
        """Return unerased RAPTOR summary rows in the caller's tenant/branch."""

        with self._lock:
            rows = [
                copy.deepcopy(ev)
                for ev in self.evidence.in_branch(tenant_id, branch).values()
                if ev.tenant_id == tenant_id
                and ev.branch == branch
                and not ev.erased
                and ev.retired_at is None
                and is_raptor_summary_item(ev)
            ]
        return sorted(rows, key=lambda item: item.cid or "")

    def evidence_is_erased(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> bool:
        """Engine-neutral tombstone probe (see ``MemoryEngine.evidence_is_erased``).

        The erased row is retained in-memory as the replay blocklist; a legal
        hard-delete removes it entirely and returns False.
        """
        with self._lock:
            ev = self.evidence.get(self._evidence_key(tenant_id, branch, cid))
            return bool(ev and ev.erased)

    def has_live_pointer_reference(self, content_pointer: str) -> bool:
        with self._lock:
            return any(
                ev.content_pointer == content_pointer and not ev.erased
                for ev in self.evidence.values()
            )

    def set_evidence_embedding(
        self,
        tenant_id: str,
        cid: str,
        embedding: list[float],
        branch: str = "main",
        *,
        actor: str = "consolidation",
        source: str = "embedder",
        only_if_missing: bool = False,
        space: str | None = None,
    ) -> bool:
        with self._source_operation(tenant_id, branch):
            ev = self.evidence.get(self._evidence_key(tenant_id, branch, cid))
            if ev is None or ev.erased or (only_if_missing and ev.embedding and (
                space is None or ev.metadata.get("embedding_space") == space
            )):
                return False
            if not may_embed_item(
                sensitivity=int(ev.sensitivity),
                access_policy=ev.access_policy,
                erased=ev.erased,
            ):
                self._audit(
                    tenant_id,
                    actor,
                    "set_evidence_embedding.blocked_policy",
                    cid,
                    {
                        "branch": branch,
                        "source_type": ev.source_type,
                        "reason": "embedding_not_allowed",
                    },
                    source=source,
                    trust_tier=ev.trust_tier,
                    capability_tags=ev.capability_tags,
                )
                self._persist_source_change((tenant_id, "evidence", branch, cid))
                return False
            if ev.embedding != list(embedding):
                # A new vector may be another model's: its segments go, as the SQL triggers do.
                self._segment_vectors.pop((tenant_id, branch, cid), None)
            ev.embedding = list(embedding)
            ev.metadata = dict(ev.metadata)
            ev.metadata["embedding_partition"] = vector_partition_for_item(
                sensitivity=int(ev.sensitivity),
                access_policy=ev.access_policy,
            )
            if space:
                ev.metadata["embedding_space"] = space
            else:
                ev.metadata.pop("embedding_space", None)
            self._audit(
                tenant_id,
                actor,
                "set_evidence_embedding",
                cid,
                {
                    "branch": branch,
                    "embedding_dims": len(embedding),
                    "source_type": ev.source_type,
                },
                source=source,
                trust_tier=ev.trust_tier,
                capability_tags=ev.capability_tags,
            )
            self._persist_source_change((tenant_id, "evidence", branch, cid))
            return True

    def _item_vector_current(
        self, emb_key: tuple[str, str, str, str], space: str | None, restamp_unstamped: bool
    ) -> bool:
        return bool(self._item_embeddings.get(emb_key)) and not stored_vector_stale(
            self._item_embedding_spaces.get(emb_key), space, restamp_unstamped)

    def _item_vector_in_space(self, hit: Hit, embedder: Any) -> bool:
        key = (hit.kind, hit.tenant_id, "*" if hit.kind == "preference" else hit.branch, hit.id)
        return stored_vector_in_space(
            getattr(self, "_item_embedding_spaces", {}).get(key), embedding_space_id(embedder))

    def _stamp_item_space(self, emb_key: tuple[str, str, str, str], space: str | None) -> None:
        if space:
            self._item_embedding_spaces[emb_key] = space
        else:
            self._item_embedding_spaces.pop(emb_key, None)

    def set_evidence_segment_vectors(
        self,
        tenant_id: str,
        cid: str,
        segments: Sequence[tuple[int, int, list[float]]],
        branch: str = "main",
        *,
        actor: str = "consolidation",
        source: str = "embedder",
    ) -> bool:
        """Replace an embedded row's per-segment vectors: ``(char_start, char_end, vector)``."""
        with self._source_operation(tenant_id, branch):
            ev = self.evidence.get(self._evidence_key(tenant_id, branch, cid))
            if not evidence_segments_storable(ev, segments):
                return False
            self._segment_vectors[(tenant_id, branch, cid)] = [
                (index, int(start), int(end), [float(v) for v in vector])
                for index, (start, end, vector) in enumerate(segments)
            ]
            self._audit(
                tenant_id,
                actor,
                "set_evidence_segment_vectors",
                cid,
                {"branch": branch, "segments": len(segments), "embedding_dims": len(ev.embedding)},
                source=source,
                trust_tier=ev.trust_tier,
                capability_tags=ev.capability_tags,
            )
            self._persist_source_change((tenant_id, "evidence", branch, cid))
            return True

    def _sources_allow_embedding(
        self, tenant_id: str, branch: str, source_cids: list[str]
    ) -> bool:
        return sources_allow_embedding(
            source_cids,
            lambda cid: self.evidence.get(self._evidence_key(tenant_id, branch, cid)),
        )

    def set_assertion_embedding(
        self,
        tenant_id: str,
        assertion_id: str,
        embedding: list[float] | None,
        branch: str = "main",
        *,
        actor: str = "consolidation",
        source: str = "embedder",
        only_if_missing: bool = False,
        space: str | None = None,
    ) -> bool:
        with self._lock:
            if self._read_only:
                raise PermissionError("assertion embedding storage is read-only")
            assertion = self.assertions.get(
                self._branch_key(tenant_id, branch, assertion_id)
            )
            if (
                assertion is None
                or assertion.tenant_id != tenant_id
                or assertion.branch != branch
            ):
                return False
            emb_key = ("assertion", tenant_id, branch, assertion_id)
            if embedding is None:
                self._item_embeddings.pop(emb_key, None)
                self._item_embedding_spaces.pop(emb_key, None)
                self._persist_source_change((tenant_id, "assertions", branch, assertion_id))
                return True
            if assertion.status not in {"active", "contested"}:
                return False
            if only_if_missing and self._item_embeddings.get(emb_key) and (
                space is None or self._item_embedding_spaces.get(emb_key) == space
            ):
                return False
            if not may_embed_item(
                sensitivity=int(assertion.sensitivity),
                access_policy=assertion.access_policy,
                status=assertion.status,
            ) or not self._sources_allow_embedding(
                tenant_id, branch, list(assertion.source_evidence_cids)
            ):
                self._audit(
                    tenant_id,
                    actor,
                    "set_assertion_embedding.blocked_policy",
                    assertion_id,
                    {"branch": branch, "reason": "embedding_not_allowed"},
                    source=source,
                    trust_tier=assertion.trust_tier,
                )
                return False
            self._item_embeddings[emb_key] = [float(v) for v in embedding]
            self._stamp_item_space(emb_key, space)
            self._persist_source_change((tenant_id, "assertions", branch, assertion_id))
            return True

    def set_observation_embedding(
        self,
        tenant_id: str,
        observation_id: str,
        embedding: list[float] | None,
        branch: str = "main",
        *,
        actor: str = "consolidation",
        source: str = "embedder",
        only_if_missing: bool = False,
        space: str | None = None,
    ) -> bool:
        with self._lock:
            if self._read_only:
                raise PermissionError("observation embedding storage is read-only")
            row = self.observations.get((tenant_id, observation_id, branch))
            if row is None:
                return False
            emb_key = ("observation", tenant_id, branch, observation_id)
            if embedding is None:
                self._item_embeddings.pop(emb_key, None)
                self._item_embedding_spaces.pop(emb_key, None)
                self._persist_source_change((tenant_id, "observations", branch, observation_id))
                return True
            status = str(row.get("status", "active"))
            if status != "active":
                return False
            if only_if_missing and self._item_embeddings.get(emb_key) and (
                space is None or self._item_embedding_spaces.get(emb_key) == space
            ):
                return False
            sensitivity = int(row.get("sensitivity", 0) or 0)
            access_policy = row.get("access_policy")
            if not may_embed_item(
                sensitivity=sensitivity,
                access_policy=access_policy,
                status=status,
            ) or not self._sources_allow_embedding(
                tenant_id, branch, list(row.get("source_evidence_cids") or [])
            ):
                self._audit(
                    tenant_id,
                    actor,
                    "set_observation_embedding.blocked_policy",
                    observation_id,
                    {"branch": branch, "reason": "embedding_not_allowed"},
                    source=source,
                )
                return False
            self._item_embeddings[emb_key] = [float(v) for v in embedding]
            self._stamp_item_space(emb_key, space)
            self._persist_source_change((tenant_id, "observations", branch, observation_id))
            return True

    def set_preference_embedding(
        self,
        tenant_id: str,
        pref_id: str,
        embedding: list[float] | None,
        *,
        actor: str = "consolidation",
        source: str = "embedder",
        only_if_missing: bool = False,
        space: str | None = None,
    ) -> bool:
        with self._lock:
            if self._read_only:
                raise PermissionError("preference embedding storage is read-only")
            pref = self.preferences.get(pref_id)
            if pref is None or pref.tenant_id != tenant_id:
                return False
            emb_key = ("preference", tenant_id, "*", pref_id)
            if embedding is None:
                self._item_embeddings.pop(emb_key, None)
                self._item_embedding_spaces.pop(emb_key, None)
                self._persist_source_change((tenant_id, "preferences", "*", pref_id))
                return True
            if pref.status != "active":
                return False
            if only_if_missing and self._item_embeddings.get(emb_key) and (
                space is None or self._item_embedding_spaces.get(emb_key) == space
            ):
                return False
            if not may_embed_item(
                sensitivity=0,
                access_policy=pref.access_policy,
                status=pref.status,
            ):
                self._audit(
                    tenant_id,
                    actor,
                    "set_preference_embedding.blocked_policy",
                    pref_id,
                    {"reason": "embedding_not_allowed"},
                    source=source,
                )
                return False
            self._item_embeddings[emb_key] = [float(v) for v in embedding]
            self._stamp_item_space(emb_key, space)
            self._persist_source_change((tenant_id, "preferences", "*", pref_id))
            return True

    def set_knowledge_page_embedding(
        self,
        tenant_id: str,
        page_id: str,
        embedding: list[float] | None,
        branch: str = "main",
        *,
        actor: str = "consolidation",
        source: str = "embedder",
        only_if_missing: bool = False,
        space: str | None = None,
    ) -> bool:
        with self._lock:
            if self._read_only:
                raise PermissionError("knowledge page embedding storage is read-only")
            key = (tenant_id, page_id, branch)
            row = self.knowledge_pages.get(key)
            if row is None:
                return False
            emb_key = ("knowledge_page", tenant_id, branch, page_id)
            maint = dict(row.get("maintenance") or {})
            if embedding is None:
                self._item_embeddings.pop(emb_key, None)
                self._item_embedding_spaces.pop(emb_key, None)
                if "embedding" in maint:
                    if maint.get("schema") == "mnemosyne.automatic-knowledge/v1":
                        maint["embedding"] = []
                    else:
                        maint.pop("embedding", None)
                    updated_row = dict(row)
                    updated_row["maintenance"] = maint
                    self.knowledge_pages[key] = updated_row
                self._persist_source_change((tenant_id, "knowledge_pages", branch, page_id))
                return True
            status = str(row.get("status", "active"))
            if status in {"archived", "retired"}:
                return False
            existing = self._item_embeddings.get(emb_key) or (
                maint.get("embedding") if isinstance(maint.get("embedding"), list) else None
            )
            if only_if_missing and existing and (
                space is None or self._item_embedding_spaces.get(emb_key) == space
            ):
                return False
            sensitivity = int(row.get("sensitivity", 0) or 0)
            access_policy = row.get("access_policy")
            if not may_embed_item(
                sensitivity=sensitivity,
                access_policy=access_policy,
                status=status,
            ) or not self._sources_allow_embedding(
                tenant_id, branch, list(row.get("source_evidence_cids") or [])
            ):
                self._audit(
                    tenant_id,
                    actor,
                    "set_knowledge_page_embedding.blocked_policy",
                    page_id,
                    {"branch": branch, "reason": "embedding_not_allowed"},
                    source=source,
                )
                return False
            vec = [float(v) for v in embedding]
            self._item_embeddings[emb_key] = vec
            self._stamp_item_space(emb_key, space)
            maint["embedding"] = list(vec)
            updated_row = dict(row)
            updated_row["maintenance"] = maint
            self.knowledge_pages[key] = updated_row
            self._persist_source_change((tenant_id, "knowledge_pages", branch, page_id))
            return True

    def list_unembedded_targets(
        self,
        tenant_id: str,
        branch: str = "main",
        *,
        limit: int = 128,
        start: str = "",
        space: str | None = None,
        restamp_unstamped: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        # Same rotation as the SQL engines: keys >= start first, then wrap around.
        cap = max(0, int(limit))
        with self._lock:
            ev_targets: list[dict[str, Any]] = []
            for ev in sorted(
                self.evidence.in_branch(tenant_id, branch).values(),
                key=lambda item: ((item.cid or "") < start, item.cid or ""),
            ):
                if len(ev_targets) >= cap:
                    break
                if (
                    ev.tenant_id != tenant_id
                    or ev.branch != branch
                    or ev.erased
                    or ev.retired_at is not None
                    or (ev.embedding and (ev.metadata.get("media_embedding") or not stored_vector_stale(
                        ev.metadata.get("embedding_space"), space, restamp_unstamped)))
                    or ev.source_type in OPERATIONAL_SOURCE_TYPES
                    or is_retired_summary_metadata(ev.metadata)
                    or not may_embed_item(
                        sensitivity=int(ev.sensitivity),
                        access_policy=ev.access_policy,
                        erased=ev.erased,
                    )
                ):
                    continue
                ev_targets.append(
                    format_unembedded_target(
                        "evidence",
                        {
                            "cid": ev.cid,
                            "user_id": ev.user_id,
                            "content": ev.content,
                            "source_type": ev.source_type,
                            "sensitivity": ev.sensitivity,
                            "access_policy": ev.access_policy,
                        },
                    )
                )

            seg_targets: list[dict[str, Any]] = []
            for ev in sorted(
                self.evidence.in_branch(tenant_id, branch).values(),
                key=lambda item: ((item.cid or "") < start, item.cid or ""),
            ):
                if len(seg_targets) >= cap:
                    break
                if (
                    ev.tenant_id != tenant_id
                    or ev.branch != branch
                    or ev.erased
                    or ev.retired_at is not None
                    or not ev.embedding
                    or ev.modality != "text"
                    or ev.source_type in OPERATIONAL_SOURCE_TYPES
                    or is_retired_summary_metadata(ev.metadata)
                    or len(ev.content or "") < SEGMENT_MIN_CHARS
                    or (tenant_id, branch, ev.cid) in self._segment_vectors
                    or not may_embed_item(
                        sensitivity=int(ev.sensitivity),
                        access_policy=ev.access_policy,
                        erased=ev.erased,
                    )
                ):
                    continue
                seg_targets.append(
                    format_unembedded_target(
                        "evidence",
                        {"cid": ev.cid, "user_id": ev.user_id, "source_type": ev.source_type},
                    )
                )

            as_targets: list[dict[str, Any]] = []
            for assertion in sorted(
                self.assertions.in_branch(tenant_id, branch).values(),
                key=lambda item: (item.id < start, item.id),
            ):
                if len(as_targets) >= cap:
                    break
                if (
                    assertion.tenant_id != tenant_id
                    or assertion.branch != branch
                    or assertion.status not in {"active", "contested"}
                    or self._item_vector_current(
                        ("assertion", tenant_id, branch, assertion.id), space, restamp_unstamped
                    )
                    or not may_embed_item(
                        sensitivity=int(assertion.sensitivity),
                        access_policy=assertion.access_policy,
                        status=assertion.status,
                    )
                ):
                    continue
                as_targets.append(
                    format_unembedded_target(
                        "assertion",
                        {
                            "id": assertion.id,
                            "user_id": assertion.user_id,
                            "subject": assertion.subject,
                            "predicate": assertion.predicate,
                            "object": assertion.object,
                            "source_evidence_cids": assertion.source_evidence_cids,
                            "sensitivity": assertion.sensitivity,
                            "access_policy": assertion.access_policy,
                        },
                    )
                )

            obs_targets: list[dict[str, Any]] = []
            for (t, oid, b), row in sorted(self.observations.items(), key=lambda kv: (kv[0][1] < start, kv[0])):
                if len(obs_targets) >= cap:
                    break
                if t != tenant_id or b != branch:
                    continue
                status = str(row.get("status", "active"))
                if (
                    status != "active"
                    or self._item_vector_current(("observation", tenant_id, branch, oid), space, restamp_unstamped)
                    or not may_embed_item(
                        sensitivity=int(row.get("sensitivity", 0) or 0),
                        access_policy=row.get("access_policy"),
                        status=status,
                    )
                ):
                    continue
                obs_targets.append(
                    format_unembedded_target("observation", {**row, "observation_id": oid, "status": status})
                )

            pref_targets: list[dict[str, Any]] = []
            for pref in sorted(self.preferences.values(), key=lambda item: (item.id < start, item.id)):
                if len(pref_targets) >= cap:
                    break
                if (
                    pref.tenant_id != tenant_id
                    or pref.status != "active"
                    or self._item_vector_current(("preference", tenant_id, "*", pref.id), space, restamp_unstamped)
                    or not may_embed_item(
                        sensitivity=0,
                        access_policy=pref.access_policy,
                        status=pref.status,
                    )
                ):
                    continue
                pref_targets.append(
                    format_unembedded_target(
                        "preference",
                        {
                            "id": pref.id,
                            "user_id": pref.user_id,
                            "category": pref.category,
                            "statement": pref.statement,
                            "source_evidence_cids": pref.source_evidence_cids,
                            "access_policy": pref.access_policy,
                        },
                    )
                )

            kp_targets: list[dict[str, Any]] = []
            for (t, pid, b), row in sorted(self.knowledge_pages.items(), key=lambda kv: (kv[0][1] < start, kv[0])):
                if len(kp_targets) >= cap:
                    break
                if t != tenant_id or b != branch:
                    continue
                status = str(row.get("status", "active"))
                maint = row.get("maintenance") or {}
                maint_emb = maint.get("embedding") if isinstance(maint, dict) else None
                if (
                    status != "active"
                    or self._item_vector_current(("knowledge_page", tenant_id, branch, pid), space, restamp_unstamped)
                    or (isinstance(maint_emb, list) and bool(maint_emb) and not stored_vector_stale(
                        self._item_embedding_spaces.get(("knowledge_page", tenant_id, branch, pid)),
                        space, restamp_unstamped))
                    or not may_embed_item(
                        sensitivity=int(row.get("sensitivity", 0) or 0),
                        access_policy=row.get("access_policy"),
                        status=status,
                    )
                ):
                    continue
                kp_targets.append(
                    format_unembedded_target("knowledge_page", {**row, "page_id": pid, "status": status})
                )

            return {
                "evidence": ev_targets,
                "evidence_segments": seg_targets,
                "assertions": as_targets,
                "observations": obs_targets,
                "preferences": pref_targets,
                "knowledge_pages": kp_targets,
            }

    def update_evidence_metadata(
        self,
        tenant_id: str,
        cid: str,
        metadata_patch: dict[str, Any],
        branch: str = "main",
        *,
        actor: str = "consolidation",
        source: str = "metadata_update",
    ) -> bool:
        with self._source_operation(tenant_id, branch):
            return self._update_source_metadata(
                tenant_id,
                cid,
                metadata_patch,
                branch,
                actor=actor,
                source=source,
            )

    def _update_source_metadata(
        self,
        tenant_id: str,
        cid: str,
        metadata_patch: dict[str, Any],
        branch: str = "main",
        *,
        actor: str = "consolidation",
        source: str = "metadata_update",
    ) -> bool:
        if "access_policy" in metadata_patch:
            raise ValueError(
                "metadata_patch.access_policy cannot shadow evidence.access_policy"
            )
        with self._lock:
            key = self._evidence_key(tenant_id, branch, cid)
            ev = self.evidence.get(key)
            if ev is None or ev.erased:
                return False
            patch = copy.deepcopy(metadata_patch)
            with self._evidence_mutation_guard(key):
                before_keys = sorted(ev.metadata.keys())
                ev.metadata = {**ev.metadata, **patch}
                self._audit(
                    tenant_id,
                    actor,
                    "update_evidence_metadata",
                    cid,
                    {
                        "branch": branch,
                        "patch": copy.deepcopy(patch),
                        "before_keys": before_keys,
                        "after_keys": sorted(ev.metadata.keys()),
                        "source_type": ev.source_type,
                    },
                    source=source,
                    trust_tier=ev.trust_tier,
                    capability_tags=ev.capability_tags,
                )
                if metadata_patch_affects_custody(metadata_patch):
                    self._scrub_automatic_knowledge(tenant_id, branch, {cid})
                self._persist_source_change((tenant_id, "evidence", branch, cid))
            return True

    def retire_evidence(
        self, tenant_id: str, cid: str, branch: str = "main", *, actor: str = "agent"
    ) -> bool:
        """Close a live source's transaction time; its text stays readable as history."""
        with self._source_operation(tenant_id, branch):
            key = self._evidence_key(tenant_id, branch, cid)
            ev = self.evidence.get(key)
            if ev is None or ev.erased or ev.retired_at is not None:
                return False
            with self._evidence_mutation_guard(key):
                ev.retired_at = utc_now()
                try:
                    self._scrub_automatic_knowledge(tenant_id, branch, {cid})
                    for model_id, model in list(self.mental_models.items()):
                        if model_id[:2] == (tenant_id, branch):
                            self.mental_models[model_id] = invalidate_model_record(model)
                    self._audit(tenant_id, actor, "retire_evidence", cid, {"branch": branch},
                                source="evidence_revision", trust_tier=ev.trust_tier,
                                capability_tags=ev.capability_tags)
                    self._persist_source_change((tenant_id, "evidence", branch, cid))
                except BaseException:
                    ev.retired_at = None
                    raise
            return True

    def backfill_evidence_privacy(
        self,
        tenant_id: str,
        cid: str,
        pii_tags: list[str],
        branch: str = "main",
        *,
        pii_sensitivity: int = 3,
        actor: str = "privacy_backfill",
        source: str = "privacy_backfill",
        owner_principal: str | None = None,
    ) -> bool:
        tags = _normalise_privacy_tags(pii_tags)
        if tags and int(pii_sensitivity) < 3:
            raise ValueError("pii_sensitivity must be at least 3 for detected PII")
        with self._lock:
            ev = self.evidence.get(self._evidence_key(tenant_id, branch, cid))
            if ev is None or ev.erased:
                return False
            plan = prepare_privacy_backfill_plan(
                tenant_id=tenant_id,
                branch=branch,
                tags=tags,
                pii_sensitivity=pii_sensitivity,
                current_sensitivity=ev.sensitivity,
                current_access_policy=ev.access_policy,
                current_metadata=ev.metadata,
                source_type=ev.source_type,
                owner_principal=owner_principal,
            )
            ev.sensitivity = plan.target_sensitivity
            ev.access_policy = plan.access_policy
            ev.metadata = plan.metadata
            if plan.clear_embedding:
                ev.embedding = None
                self._segment_vectors.pop((tenant_id, branch, cid), None)
            self._audit(
                tenant_id,
                actor,
                "backfill_evidence_privacy",
                cid,
                plan.audit_diff,
                source=source,
                trust_tier=ev.trust_tier,
                capability_tags=ev.capability_tags,
            )
            self._scrub_automatic_knowledge(tenant_id, branch, {cid})
            self._persist_source_change((tenant_id, "evidence", branch, cid))
            from mnemosyne.mental_model_sources import purge_source_snapshot_caches
            self._after_source_commit(lambda: purge_source_snapshot_caches(self, tenant_id))
            return True

    def retier_evidence_trust(
        self,
        tenant_id: str,
        cid: str,
        trust_tier: int,
        branch: str = "main",
        *,
        expected_trust_tier: int,
        actor: str,
        source: str,
        reason: str,
    ) -> bool:
        """Move one live row from ``expected_trust_tier`` to ``trust_tier``, audited; False if it moved meanwhile."""
        target = validate_retier(trust_tier, expected_trust_tier)
        with self._lock:
            ev = self.evidence.get(self._evidence_key(tenant_id, branch, cid))
            if (ev is None or ev.erased or ev.retired_at is not None
                    or int(ev.trust_tier) != int(expected_trust_tier)):
                return False
            ev.trust_tier = target
            self._audit(tenant_id, actor, "retier_evidence_trust", cid,
                        retier_audit_diff(branch, expected_trust_tier, target, reason),
                        source=source, trust_tier=target, capability_tags=ev.capability_tags)
            self._scrub_automatic_knowledge(tenant_id, branch, {cid})
            self._persist_source_change((tenant_id, "evidence", branch, cid))
            from mnemosyne.mental_model_sources import purge_source_snapshot_caches
            self._after_source_commit(lambda: purge_source_snapshot_caches(self, tenant_id))
            return True

    def upsert_assertion(self, assertion: Assertion, branch: str = "main", *, reopen: bool = False) -> str:
        """``reopen=True`` is the explicit un-supersede path: only it clears a stored row's end."""
        if self._overlays and branch in self._overlays:
            return self._overlay_upsert_assertion(assertion, branch, reopen=reopen)
        return self._upsert_assertion_core(assertion, branch, reopen=reopen)

    def _sync_relation_supersession(
        self,
        tenant_id: str,
        branch: str,
        subject: str,
        predicate: str,
        obj: str,
        valid_to: datetime | None,
        *,
        source_evidence_cids: Sequence[str] | None = None,
    ) -> None:
        """Synchronize relation supersession when an assertion is superseded.

        Locates active relations matching (source, predicate, target) and sets
        valid_to so that superseded entities do not leak graph diffusion mass in graph_ppr.
        """
        if not hasattr(self, "relations") or valid_to is None:
            return
        try:
            rel_items = list(self.relations.in_branch(tenant_id, branch).values())
        except (AttributeError, TypeError):
            rel_items = list(self.relations.values())

        obj_low = obj.strip().lower()
        relation_groups = _relation_group_keys(subject, predicate)

        for rel in rel_items:
            if getattr(rel, "tenant_id", None) != tenant_id:
                continue
            if getattr(rel, "branch", None) != branch:
                continue
            if source_evidence_cids is not None and not set(source_evidence_cids).intersection(rel.source_evidence_cids):
                continue
            if (getattr(rel, "source", "").strip().lower(),
                    getattr(rel, "predicate", "").strip().lower()) not in relation_groups:
                continue
            if getattr(rel, "target", "").strip().lower() != obj_low:
                continue
            rel_vt = _to_utc_opt(rel.valid_to)
            tgt_vt = _to_utc_opt(valid_to)
            # A relation that begins when the fact has already ended belongs
            # to a later statement of the same triple, not to this fact.
            rel_vf = _to_utc_opt(rel.valid_from)
            if rel_vf is not None and tgt_vt is not None and rel_vf >= tgt_vt:
                continue
            if rel.valid_to is None or (
                rel_vt is not None and tgt_vt is not None and rel_vt > tgt_vt
            ):
                rel.valid_to = valid_to

    def _upsert_assertion_core(
        self,
        assertion: Assertion,
        branch: str = "main",
        *,
        now: datetime | None = None,
        audit: bool = True,
        persist: bool = True,
        reopen: bool = False,
    ) -> str:
        """The body of ``upsert_assertion``."""
        access_policy = validate_access_policy(
            assertion.access_policy,
            tenant_id=assertion.tenant_id,
            location="assertion.access_policy",
        )
        with self._lock:
            self._require_branch(branch)
            incoming = _share_sources(copy.deepcopy(assertion))
            incoming.access_policy = access_policy
            incoming.branch = branch
            hold_assertion_closure(incoming, self.assertions.get(
                self._branch_key(incoming.tenant_id, branch, incoming.id)), reopen=reopen)
            cited = {cid: self._evidence_row(incoming.tenant_id, branch, cid) for cid in incoming.source_evidence_cids}
            strip_erased_citations(incoming, {cid for cid, ev in cited.items() if ev is not None and ev.erased},
                                   {cid: ev.content for cid, ev in cited.items() if ev is not None and not ev.erased})
            _share_sources(incoming)
            holders = [
                item
                for item in self.assertions.peers(
                    incoming.tenant_id,
                    branch,
                    incoming.subject,
                    assertion_predicate_key(incoming.predicate)[0],
                ).values()
                if item.user_id == incoming.user_id
                and item.scope == incoming.scope
                and item.status in {"active", "contested"}
            ]
            result_id, inserted, emitted_audits = upsert_assertion_transition(
                incoming,
                branch,
                holders=holders,
                sync_relations=lambda subj, pred, obj, vt, src_cids: self._sync_relation_supersession(
                    tenant_id=incoming.tenant_id,
                    branch=branch,
                    subject=subj,
                    predicate=pred,
                    obj=obj,
                    valid_to=vt,
                    source_evidence_cids=src_cids,
                ),
                apply_reality_monitoring=self._apply_projection_reality_monitoring,
                apply_schema_fast_path=lambda a, req: self._apply_schema_fast_path_projection_status(
                    a, requested_status=req
                ),
                now=now,
                audit=audit,
                row_snapshot=lambda a: _row_snapshot(a, _ASSERTION_TIMES),
                union_sources=_union_sorted_sources,
            )
            if inserted is not None:
                key = self._branch_key(inserted.tenant_id, branch, inserted.id)
                previous = self.assertions.get(key)
                if previous is not None and (previous.subject, previous.predicate, previous.object) != (
                    inserted.subject, inserted.predicate, inserted.object
                ):
                    self._item_embeddings.pop(("assertion", inserted.tenant_id, branch, inserted.id), None)
                self.assertions[key] = inserted
            for op, target_id, diff, trust_tier in emitted_audits:
                self._audit(
                    incoming.tenant_id,
                    "engine",
                    op,
                    target_id,
                    diff,
                    source="assertion",
                    trust_tier=trust_tier,
                )
            self._persist() if persist else self._bump_store_version()
            return result_id

    def _rebalance_contested(self, items: list[Assertion]) -> None:
        total = sum(max(item.confidence, 0.01) for item in items)
        for item in items:
            item.calibration["hypothesis_prob"] = max(item.confidence, 0.01) / total

    def _apply_schema_fast_path_projection_status(
        self,
        incoming: Assertion,
        *,
        requested_status: str,
    ) -> None:
        if not bool(getattr(self.policy, "schema_fast_path_enabled", True)):
            return
        if requested_status not in {"candidate", "active"}:
            return
        calibration = dict(incoming.calibration)
        schema_fast_path = calibration.get("schema_fast_path")
        schema_fast_path = (
            dict(schema_fast_path) if isinstance(schema_fast_path, dict) else {}
        )
        scope = incoming.scope if isinstance(incoming.scope, dict) else {}
        congruent = bool(
            calibration.get("schema_congruent")
            or schema_fast_path.get("schema_congruent")
            or scope.get("schema_congruent")
            or scope.get("schema_fast_path")
        )
        if not congruent:
            return
        minimum = max(
            1, int(getattr(self.policy, "schema_fast_path_min_corroboration", 2))
        )
        corroboration_report = self._independent_corroboration_report(
            tenant_id=incoming.tenant_id,
            branch=incoming.branch,
            source_evidence_cids=incoming.source_evidence_cids,
        )
        corroboration = int(corroboration_report["independent_corroboration_count"])
        schema_fast_path.update(
            {
                "schema_congruent": True,
                "corroboration_count": corroboration,
                "raw_source_count": len(
                    {cid for cid in incoming.source_evidence_cids if cid}
                ),
                "independent_corroboration_weight": corroboration_report[
                    "independent_corroboration_weight"
                ],
                "rejected_corroboration_count": corroboration_report[
                    "rejected_corroboration_count"
                ],
                "rejected_corroborators": corroboration_report[
                    "rejected_corroborators"
                ],
                "min_corroboration": minimum,
            }
        )
        if corroboration < minimum:
            incoming.status = "contested"
            schema_fast_path["reason"] = "uncorroborated_but_congruent"
        else:
            schema_fast_path["reason"] = "corroborated_schema_fast_path"
        calibration["schema_fast_path"] = schema_fast_path
        incoming.calibration = calibration

    def _apply_projection_reality_monitoring(self, assertion: Assertion) -> None:
        calibration = dict(assertion.calibration)
        monitoring = self._projection_reality_monitoring_for_sources(
            tenant_id=assertion.tenant_id,
            branch=assertion.branch,
            source_evidence_cids=assertion.source_evidence_cids,
        )
        calibration["reality_monitoring"] = monitoring
        calibration["reality_class"] = monitoring["reality_class"]
        assertion.calibration = calibration

    def _projection_reality_monitoring_for_sources(
        self,
        *,
        tenant_id: str,
        branch: str,
        source_evidence_cids: list[str],
    ) -> dict[str, Any]:
        """Reality monitoring of a fact from the evidence rows its CIDs resolve to.

        Depends only on the set of CIDs, the tenant and those rows, so for a shared source list
        it is computed once per evidence epoch. Each caller gets its own top-level dict and
        ``classes``; the large per-CID ``source_classes`` map is shared read-only.
        """
        if not evidence_caching_safe():
            return self._projection_reality_monitoring_compute(
                tenant_id=tenant_id,
                branch=branch,
                source_evidence_cids=source_evidence_cids,
            )
        # Reads only the SET of CIDs: every ordering of the same sources shares one result.
        key = (
            _source_set(source_evidence_cids),
            tenant_id,
            self._evidence_resolution_branch(tenant_id, branch),
        )
        epoch = evidence_epoch()
        entry = self._projection_memo.get(key)
        if entry is not None and entry[1] == epoch:
            cached = entry[2]
        else:
            cached = self._projection_reality_monitoring_compute(
                tenant_id=tenant_id,
                branch=branch,
                source_evidence_cids=source_evidence_cids,
            )
            cached["source_classes"] = shared_map(cached["source_classes"])
            if evidence_epoch() == epoch:
                memo = self._projection_memo
                memo.pop(key, None)
                memo[key] = (None, epoch, cached)
                while len(memo) > _SET_MEMO_SIZE:
                    del memo[next(iter(memo))]
        return {**cached, "classes": dict(cached["classes"])}

    def _projection_reality_monitoring_compute(
        self,
        *,
        tenant_id: str,
        branch: str,
        source_evidence_cids: list[str],
    ) -> dict[str, Any]:
        source_classes: dict[str, str] = {}
        for cid in sorted({str(item) for item in source_evidence_cids if item}):
            ev = self._evidence_row(tenant_id, branch, cid)
            source_classes[cid] = (
                self._classify_evidence_reality(ev)
                if ev is not None and not ev.erased
                else "unknown"
            )
        return reality_monitoring_report(source_classes)

    def add_relation(self, relation: Relation, branch: str = "main") -> str:
        if self._overlays and branch in self._overlays:
            # Writes only the new relation; an overlay needs no copies for that.
            with self._lock, self._overlay_context():
                return self._add_relation_core(relation, branch)
        return self._add_relation_core(relation, branch)

    def _erased_on(self, tenant_id: str, branch: str, cids: Iterable[str]) -> set[str]:
        """The cids in ``cids`` whose evidence on ``branch`` is a tombstone."""
        return {cid for cid in cids if (ev := self._evidence_row(tenant_id, branch, cid)) is not None and ev.erased}

    def _add_relation_core(self, relation: Relation, branch: str = "main") -> str:
        access_policy = validate_access_policy(
            relation.access_policy,
            tenant_id=relation.tenant_id,
            location="relation.access_policy",
        )
        with self._lock:
            self._require_branch(branch)
            item = _share_sources(copy.deepcopy(relation))
            item.access_policy = access_policy
            item.branch = branch
            key = self._branch_key(item.tenant_id, branch, item.id)
            existing = self.relations.get(key)
            strip_erased_relation_sources(item, self._erased_on(item.tenant_id, branch, item.source_evidence_cids),
                                          existing)
            _share_sources(item)
            if (
                existing is not None
                and existing.tenant_id == item.tenant_id
                and existing.branch == item.branch
                and existing.source == item.source
                and existing.predicate == item.predicate
                and existing.target == item.target
                and float(existing.confidence) == float(item.confidence)
                and dt_to_json(existing.valid_from) == dt_to_json(item.valid_from)
                and dt_to_json(existing.valid_to) == dt_to_json(item.valid_to)
                and list(existing.source_evidence_cids) == list(item.source_evidence_cids)
                and (existing.access_policy or {}) == (item.access_policy or {})
            ):
                return item.id
            self.relations[key] = item
            self._audit(
                item.tenant_id,
                "engine",
                "add_relation",
                item.id,
                {
                    "relation_source": item.source,
                    "target": item.target,
                    "source_evidence_cids": item.source_evidence_cids,
                },
                source="relation",
            )
            self._persist()
            return item.id

    def add_justification(self, justification: Justification) -> str:
        with self._lock:
            item = copy.deepcopy(justification)
            self.justifications[item.id] = item
            self._audit(
                item.tenant_id,
                "engine",
                "add_justification",
                item.id,
                {
                    "assertion_id": item.assertion_id,
                    "evidence_cids": item.evidence_cids,
                    "dependencies": item.dependency_ids,
                },
                source="justification",
            )
            self._persist()
            return item.id

    def add_contradiction(self, contradiction: Contradiction) -> str:
        with self._lock:
            item = copy.deepcopy(contradiction)
            existing = [
                row
                for row in self.contradictions.values()
                if row.tenant_id == item.tenant_id
                and {row.a, row.b} == {item.a, item.b}
                and row.status == "open"
            ]
            if existing:
                return existing[0].id
            self.contradictions[item.id] = item
            self._audit(
                item.tenant_id,
                "engine",
                "add_contradiction",
                item.id,
                {"a": item.a, "b": item.b},
                source="contradiction",
            )
            self._persist()
            return item.id

    def add_preference(self, preference: Preference) -> str:
        with self._lock:
            if erased := self._erased_on(preference.tenant_id, "main", preference.source_evidence_cids):
                preference = copy.deepcopy(preference)  # the caller's object is left alone
                strip_erased_preference_sources(preference, erased)
            pref, audit_diff = add_preference_transition(
                preference, self.preferences.values()
            )
            previous = self.preferences.get(pref.id)
            if previous is not None and previous.statement != pref.statement:
                self._item_embeddings.pop(("preference", pref.tenant_id, "*", pref.id), None)
            self.preferences[pref.id] = pref
            self._audit(
                pref.tenant_id,
                "engine",
                "add_preference",
                pref.id,
                audit_diff,
                source="preference",
                trust_tier=0 if pref.explicit else None,
            )
            self._persist()
            return pref.id

    def vector_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]:
        query_vec = embed_query(self.adapters.embedding, query)
        hits: list[Hit] = []
        # Local hashing embeddings have an exact sparse path that scores the memoized
        # candidates THEMSELVES and clones only the hits it keeps. It is preferred even when
        # the native kernel is available: the kernel needs every candidate cloned up front to
        # hold its per-hit embedding metadata, and those clones cost more than the scan saves
        # (measured 288 ms vs 62 ms per gate retrieve on a 300-document 2Wiki store). Both
        # score identically - each is byte-parity-proven against the per-hit cosine loop.
        hashing_provider = type(self.adapters.embedding) is HashingEmbeddingProvider
        # (passage id, cosine) of every scored row: the query's background (semantic embedders only).
        background: list[tuple[str, float]] = []
        # Wrapped or subclassed hashing providers have no model background either (PostgreSQL's rule).
        semantic_bg = not is_hashing_embedding_provider(self.adapters.embedding)
        use_quantized = bool(
            not hashing_provider
            and (
                filt.get("quantized_prefilter")
                or getattr(self.policy, "quantized_prefilter", False)
            )
        )
        if use_quantized:
            from mnemosyne.quantized_vectors import QuantizedVectorIndex

            q_dims = len(query_vec)
            q_memo = getattr(self, "_quantized_index_memo", None)
            item_embs = getattr(self, "_item_embeddings", None)
            q_memo_key = (
                getattr(self, "_store_version", 0),
                len(self.evidence),
                len(self.assertions),
                len(self.preferences),
                len(item_embs) if item_embs is not None else 0,
                q_dims,
                id(self.adapters.embedding),
                _candidate_context_key(filt),
            )
            now_q = utc_now()
            cached_q = q_memo.get(q_memo_key) if q_memo is not None else None
            if cached_q is not None:
                q_deadline, q_index, q_templates, q_stored_flags = cached_q
                if q_deadline is not None and now_q >= q_deadline:
                    q_memo.pop(q_memo_key, None)
                    cached_q = None
                else:
                    q_memo.move_to_end(q_memo_key)
            if cached_q is None:
                templates = self._candidate_templates(filt)
                finish = getattr(templates, "finish", None)
                row_templates: dict[str, tuple[Hit, Any, bool]] = {}
                row_keys: list[str] = []
                row_vecs: list[list[float]] = []
                non_null_count = 0
                probes = [
                    finish(_clone_candidate_hit(template), template)
                    if finish is not None
                    else _clone_candidate_hit(template)
                    for template in templates
                ]
                for idx, (template, probe, vec) in enumerate(
                    zip(templates, probes, self._embeddings_for_hits(probes, filt))
                ):
                    if vec is not None:
                        non_null_count += 1
                        if len(vec) == q_dims:
                            rkey = str(idx)
                            row_keys.append(rkey)
                            row_vecs.append(vec)
                            row_templates[rkey] = (
                                template,
                                finish,
                                bool(probe.metadata.get("stored_embedding_used")),
                            )
                if len(row_keys) >= 64 and len(row_keys) == non_null_count:
                    q_index = QuantizedVectorIndex.from_vectors(row_keys, row_vecs)
                    q_deadline = self._candidate_memo_deadline(
                        filt.get("tenant_id"), filt.get("branch", "main"), now_q
                    )
                    # The exact background rows: the smallest passage ids, as every engine samples them.
                    bg_rows = heapq.nsmallest(DENSE_BACKGROUND_ROWS, (
                        (row_templates[rkey][0].id, vec) for rkey, vec in zip(row_keys, row_vecs)
                        if row_templates[rkey][0].kind == "evidence"
                    ), key=lambda pair: pair[0])
                    cached_q = (q_deadline, q_index, row_templates, bg_rows)
                    if q_memo is not None:
                        q_memo[q_memo_key] = cached_q
                        q_memo.move_to_end(q_memo_key)
                        while len(q_memo) > 8:
                            q_memo.popitem(last=False)
            if cached_q is not None:
                _, q_index, row_templates, bg_rows = cached_q
                bg = dense_background((cid, cosine(query_vec, vec)) for cid, vec in bg_rows) if semantic_bg else {}
                q_mode = (
                    str(filt["quantized_mode"])
                    if filt.get("quantized_mode")
                    in {"exact", "int8_rescore", "binary_int8_rescore"}
                    else "auto"
                )
                for row_key, score in q_index.search(
                    query_vec, k=k, mode=q_mode, min_score=0.0  # type: ignore[arg-type]
                ):
                    template, finish, stored_raw = row_templates[row_key]
                    hit = _clone_candidate_hit(template)
                    if finish is not None:
                        hit = finish(hit, template)
                    hit.metadata["stored_embedding_used"] = stored_raw
                    hit.score = score
                    base = (
                        "dense_media"
                        if stored_raw and hit.metadata.get("stored_media_embedding")
                        else "dense_hash"
                    )
                    hit.channel = scored_channel_for_hit(kind=hit.kind, base_channel=base)
                    hit.metadata["quantized_prefilter"] = q_mode
                    hit.metadata.update(bg)
                    hits.append(hit)
                hits = self._merge_dense_segments(query_vec, hits, filt, self._segment_vectors)
                return self._mark_retrieved_text_as_data(
                    sorted(hits, key=lambda item: item.score, reverse=True)[:k]
                )
        if text_kernels.NATIVE is not None and not hashing_provider:
            # Batched fast path: embedding acquisition stays per-hit in Python
            # (same security-gated _embedding_for_hit call, same metadata side
            # effects, once per hit, in candidate order), then ONE dense_scan
            # FFI crossing scores every row. The kernel is byte-parity-proven
            # against the per-hit cosine loop (tests/test_native_parity.py);
            # None vectors pass through as None, keeping results index-aligned.
            # NOTE: dense_scan_packed (flat LE-f64 bytes) was measured here and
            # NOT adopted — packing list vectors with array.array('d') per call
            # costs more than the list FFI path end-to-end (see the seam-choice
            # comment in tests/benchmarks/test_retrieval_baselines.py).
            candidates = self._candidate_hits(filt)
            vectors = self._embeddings_for_hits(candidates, filt)
            scores = text_kernels.NATIVE.dense_scan(query_vec, vectors)
            background.extend(
                (hit.id, score) for hit, hit_vec, score in zip(candidates, vectors, scores, strict=True)
                if hit_vec is not None and hit.kind == "evidence"
            )
            for hit, hit_vec, score in zip(candidates, vectors, scores, strict=True):
                if hit_vec is None:
                    continue
                if score > 0:
                    hit.score = score
                    stored_raw = bool(hit.metadata.get("stored_embedding_used"))
                    base = (
                        "dense_media"
                        if stored_raw and hit.metadata.get("stored_media_embedding")
                        else "dense_hash"
                    )
                    hit.channel = scored_channel_for_hit(
                        kind=hit.kind, base_channel=base
                    )
                    hits.append(hit)
        else:
            # Local hashing embeddings: score each candidate against only the query's non-zero
            # dimensions instead of copying and multiplying all 256 - the identical sum
            # (SparseCosine). Stored and provider embeddings keep the full cosine.
            sparse = SparseCosine(query_vec) if hashing_provider else None
            dims = int(self.adapters.embedding.dims) if sparse is not None else 0
            if sparse is not None:
                # Scored on the memoized candidates themselves; only the hits kept are cloned,
                # and they get exactly the fields _embedding_for_hit would have written.
                templates = self._candidate_templates(filt)
                finish = getattr(templates, "finish", None)
                for template in templates:
                    stored_vec = self._stored_embedding_value(template, filt)
                    if stored_vec is not None:
                        score = cosine(query_vec, stored_vec)
                    else:
                        partition = str(
                            template.metadata.get("embedding_partition")
                            or VECTOR_PARTITION_PUBLIC
                        )
                        if partition == "none" or not self.adapters.embed_missing_on_read:
                            continue
                        score = sparse.hashing(template.text, dims)
                    if score > 0:
                        hit = _clone_candidate_hit(template)
                        if finish is not None:
                            hit = finish(hit, template)
                        hit.metadata["stored_embedding_used"] = stored_vec is not None
                        hit.score = score
                        stored_raw = bool(hit.metadata.get("stored_embedding_used"))
                        base = (
                            "dense_media"
                            if stored_raw and hit.metadata.get("stored_media_embedding")
                            else "dense_hash"
                        )
                        hit.channel = scored_channel_for_hit(
                            kind=hit.kind, base_channel=base
                        )
                        hits.append(hit)
                hits = self._merge_dense_segments(
                    query_vec, hits, filt, self._segment_vectors, templates
                )
                if not self.adapters.embed_missing_on_read:
                    from .dense_projection import expand_source_vectors
                    hits = self._dedup_expanded_hits(
                        expand_source_vectors(self, query, hits, self._candidate_hits(filt), k, filt)
                    )
                return self._mark_retrieved_text_as_data(
                    sorted(hits, key=lambda item: item.score, reverse=True)[:k]
                )
            candidates = self._candidate_hits(filt)
            for hit, hit_vec in zip(candidates, self._embeddings_for_hits(candidates, filt)):
                if hit_vec is None:
                    continue
                score = cosine(query_vec, hit_vec)
                if hit.kind == "evidence":
                    background.append((hit.id, score))
                if score > 0:
                    hit.score = score
                    stored_raw = bool(hit.metadata.get("stored_embedding_used"))
                    base = (
                        "dense_media"
                        if stored_raw and hit.metadata.get("stored_media_embedding")
                        else "dense_hash"
                    )
                    hit.channel = scored_channel_for_hit(
                        kind=hit.kind, base_channel=base
                    )
                    hits.append(hit)
        hits = self._merge_dense_segments(query_vec, hits, filt, self._segment_vectors)
        if not self.adapters.embed_missing_on_read:
            from .dense_projection import expand_source_vectors
            hits = self._dedup_expanded_hits(
                expand_source_vectors(self, query, hits, self._candidate_hits(filt), k, filt)
            )
        kept = sorted(hits, key=lambda item: item.score, reverse=True)[:k]
        bg = dense_background(background) if semantic_bg else {}
        for hit in kept:
            hit.metadata.update(bg)
        return self._mark_retrieved_text_as_data(kept)

    def _merge_dense_segments(
        self,
        query_vec: list[float],
        hits: list[Hit],
        filt: dict[str, Any],
        segments: Mapping[tuple[str, str, str], list[tuple[int, int, int, list[float]]]],
        templates: Sequence[Hit] | None = None,
    ) -> list[Hit]:
        """Score each long evidence row as max(its own vector, its best segment vector).

        The row stays the hit (segments are never cited or returned on their own), and
        ``metadata["dense_segment"]`` says where its best segment sits.
        """
        if not segments or not self.adapters.reuse_stored_embeddings:
            return hits
        templates = self._candidate_templates(filt) if templates is None else templates
        finish = getattr(templates, "finish", None)
        scored: list[tuple[Hit, tuple[int, int, int, list[float]]]] = []
        for template in templates:
            rows = (
                segments.get((template.tenant_id, template.branch, template.id))
                if template.kind == "evidence"
                else None
            )
            if rows and self._segment_vectors_usable(template, filt):
                scored.extend((template, row) for row in rows if len(row[3]) == len(query_vec))
        if not scored:
            return hits
        vectors = [row[3] for _, row in scored]
        scores = (
            text_kernels.NATIVE.dense_scan(query_vec, vectors)
            if text_kernels.NATIVE is not None
            else [cosine(query_vec, vector) for vector in vectors]
        )
        best: dict[tuple[str, str, str], tuple[float, Hit, tuple[int, int, int, list[float]]]] = {}
        for (template, row), score in zip(scored, scores, strict=True):
            key = (template.tenant_id, template.branch, template.id)
            if score > 0 and score > best.get(key, (0.0,))[0]:
                best[key] = (score, template, row)
        kept = {(hit.tenant_id, hit.branch, hit.id): hit for hit in hits if hit.kind == "evidence"}
        merged = list(hits)
        for key, (score, template, (index, start, end, _)) in best.items():
            hit = kept.get(key)
            if hit is None:
                hit = _clone_candidate_hit(template)
                if finish is not None:
                    hit = finish(hit, template)
                hit.metadata["stored_embedding_used"] = True
                hit.score = 0.0
                hit.channel = scored_channel_for_hit(kind=hit.kind, base_channel="dense_hash")
                merged.append(hit)
            hit.score = max(hit.score, score)
            hit.metadata["dense_segment"] = dense_segment_metadata(index, start, end, score)
        return merged

    def _segment_vectors_usable(self, hit: Hit, filt: dict[str, Any]) -> bool:
        """Segment vectors rank only where the row's own stored vector may, and never for a
        caller who reads the row redacted (a segment would point at the hidden text)."""
        ev = self._evidence_row(hit.tenant_id, hit.branch, hit.id)
        if not (ev and ev.embedding and evidence_current_for_context(ev, filt)):
            return False
        decision = may_read_item(
            item_tenant_id=ev.tenant_id,
            sensitivity=int(ev.sensitivity),
            access_policy=ev.access_policy,
            context=filt,
            policy_max_sensitivity=self.policy.max_sensitivity,
            status="active",
            erased=ev.erased,
        )
        return not decision.redacted and may_use_stored_embedding(
            decision=decision,
            sensitivity=int(ev.sensitivity),
            access_policy=ev.access_policy,
            embedding_partition=ev.metadata.get("embedding_partition"),
        )

    def passage_candidates(self, filt: dict[str, Any]) -> list[Hit]:
        """Every source passage ``filt`` may read, as memoized read-only rows - clone to change."""

        scoped = {**filt, "query_mode": "passages"}
        templates = self._candidate_templates(scoped)
        candidates = (
            self._candidate_hits(scoped) if hasattr(templates, "finish") else templates
        )
        return [hit for hit in candidates if is_passage(hit)]

    def _get_projection_for_adapter(
        self,
        tenant_id: str,
        branch: str,
        kind: str,
        item_id: str,
    ) -> Assertion | Preference | None:
        with self._lock:
            if kind == "assertion":
                key = self._branch_key(tenant_id, branch, item_id)
                overlay = (self._overlays or {}).get(branch)
                if overlay is not None and overlay.tenant_id == tenant_id:
                    row = self._assertion_items.get(key)
                    if row is None:
                        row = self._overlay_parent_row(
                            self._assertion_items, tenant_id, branch, item_id, evidence=False
                        )
                        return replace(copy.deepcopy(row), branch=branch) if row is not None else None
                else:
                    row = self.assertions.get(key)
            elif kind == "preference":
                row = self.preferences.get(item_id)
            else:
                return None
            return (
                copy.deepcopy(row)
                if row is not None and row.tenant_id == tenant_id
                else None
            )

    def lexical_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]:
        tenant_id = str(filt.get("tenant_id") or "")
        branch = str(filt.get("branch") or "main")
        if (
            filt.get("query_mode") == "passages"
            and self.adapters.lexical_retriever is None
        ):
            from mnemosyne.passages import rank_passages

            return self._mark_retrieved_text_as_data(
                [
                    _clone_candidate_hit(hit)
                    for hit in rank_passages(
                        self, query, self.passage_candidates(filt), k
                    )
                ]
            )
        if self.adapters.lexical_retriever is not None:
            hits = self.adapters.lexical_retriever.search(
                query,
                tenant_id=tenant_id,
                branch=branch,
                k=k,
                filt=filt,
            )
            hits = validate_adapter_hit_scope(
                hits,
                tenant_id=tenant_id,
                branch=branch,
                k=k,
                adapter_name="lexical",
            )
            hits = filter_derived_adapter_hits(self, hits, filt)
            return self._mark_retrieved_text_as_data(hits)
        hits: list[Hit] = []
        templates = self._candidate_templates(filt)
        finish = getattr(templates, "finish", None)
        scores = text_kernels.bm25_lexical_scan(
            query, [lexical_index_text_for_hit(template) for template in templates],
            stats_cache=self._bm25_stats_cache,
        )
        for template, score in zip(templates, scores, strict=True):
            if score > 0:
                hit = _clone_candidate_hit(template)
                if finish is not None:
                    hit = finish(hit, template)
                hit.score = score
                hit.channel = scored_channel_for_hit(
                    kind=hit.kind, base_channel="lexical"
                )
                hits.append(hit)
        return self._mark_retrieved_text_as_data(
            sorted(hits, key=lambda item: item.score, reverse=True)[:k]
        )

    def graph_ppr(
        self,
        seeds: list[str],
        k: int,
        as_of: datetime | None = None,
        tenant_id: str | None = None,
        branch: str | None = None,
        use_cache: bool = False,
        filt: dict[str, Any] | None = None,
    ) -> list[Hit]:
        seed_set = {seed.lower() for seed in seeds}
        if not seed_set:
            return []
        moment = as_of or utc_now()
        moment = moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)
        graph_filter = dict(filt or {})
        if tenant_id is not None:
            graph_filter.setdefault("tenant_id", tenant_id)
        if branch is not None:
            graph_filter.setdefault("branch", branch)
        include_quarantined = bool(graph_filter.get("include_quarantined", False))
        default_max_trust = (
            int(TrustTier.UNTRUSTED_EXTERNAL)
            if include_quarantined
            else self.policy.max_trust_tier
        )
        max_trust = int(
            graph_filter.get(
                "max_trust_tier", graph_filter.get("min_trust_tier", default_max_trust)
            )
        )
        max_sensitivity = effective_max_sensitivity(
            graph_filter, self.policy.max_sensitivity
        )
        if self.adapters.graph_retriever is not None and tenant_id:
            hits = self.adapters.graph_retriever.search(
                seeds,
                tenant_id=tenant_id,
                branch=branch or "main",
                k=k,
                as_of=moment,
                filt=graph_filter,
            )
            hits = validate_adapter_hit_scope(
                hits,
                tenant_id=tenant_id,
                branch=branch or "main",
                k=k,
                adapter_name="graph",
            )
            hits = self._filter_graph_adapter_hits(
                hits,
                branch=branch or "main",
                include_quarantined=include_quarantined,
                max_trust=max_trust,
                max_sensitivity=max_sensitivity,
                access_context=graph_filter,
            )
            return self._mark_retrieved_text_as_data(hits)

        seed_matches: dict[str, bool] = {}

        def matches_seed(node: str) -> bool:
            # Pure in ``node``: answered once per node and call instead of once per PPR
            # iteration; node token sets are cached across calls (tokenize is pure).
            found = seed_matches.get(node)
            if found is None:
                node_lower = node.lower()
                found = node_lower in seed_set or not _node_tokens(
                    node_lower
                ).isdisjoint(seed_set)
                seed_matches[node] = found
            return found

        security_context_key = _access_context_key(graph_filter)
        graph_memo = (
            None
            if getattr(self, "_overlays", None)
            else getattr(self, "_graph_ppr_auth_memo", None)
        )
        graph_memo_key = None if graph_memo is None else (
            getattr(self, "_store_version", 0),
            evidence_epoch(),
            len(self.relations),
            len(self.evidence),
            tenant_id,
            branch,
            include_quarantined,
            max_trust,
            max_sensitivity,
            int(self.policy.max_sensitivity),
            security_context_key,
        )
        cached_graph = graph_memo.get(graph_memo_key) if graph_memo is not None else None
        if cached_graph is not None:
            valid_since, valid_until, cached_adj, cached_pairs = cached_graph
            if (valid_since is None or moment >= valid_since) and (
                valid_until is None or moment < valid_until
            ):
                graph_memo.move_to_end(graph_memo_key)
                adjacency: dict[str, set[str]] = defaultdict(
                    set, {node: set(neighbors) for node, neighbors in cached_adj.items()}
                )
                relation_by_pair: dict[
                    tuple[str, str], list[tuple[Relation, Any, Any, str]]
                ] = cached_pairs
            else:
                graph_memo.pop(graph_memo_key, None)
                cached_graph = None

        if cached_graph is None:
            adjacency = defaultdict(set)
            relation_by_pair = defaultdict(list)
            valid_since: datetime | None = None
            valid_until: datetime | None = None
            # (relation, its branch): a thin canary lists its parent's relations as its own.
            for rel, rel_branch in self._graph_relation_rows(tenant_id, branch):
                if tenant_id is not None and rel.tenant_id != tenant_id:
                    continue
                if branch is not None and rel_branch != branch:
                    continue
                rel_start = (
                    rel.valid_from.astimezone(UTC)
                    if rel.valid_from.tzinfo
                    else rel.valid_from.replace(tzinfo=UTC)
                )
                rel_end = (
                    rel.valid_to.astimezone(UTC)
                    if rel.valid_to and rel.valid_to.tzinfo
                    else (rel.valid_to.replace(tzinfo=UTC) if rel.valid_to else None)
                )
                if rel_start <= moment:
                    if valid_since is None or rel_start > valid_since:
                        valid_since = rel_start
                elif valid_until is None or rel_start < valid_until:
                    valid_until = rel_start
                if rel_end is not None:
                    if rel_end <= moment:
                        if valid_since is None or rel_end > valid_since:
                            valid_since = rel_end
                    elif valid_until is None or rel_end < valid_until:
                        valid_until = rel_end
                if not (rel_start <= moment and (rel_end is None or moment < rel_end)):
                    continue
                rel_deadline = evidence_expiry_deadline(rel.access_policy, None)
                if rel_deadline is not None:
                    if rel_deadline <= moment:
                        if valid_since is None or rel_deadline > valid_since:
                            valid_since = rel_deadline
                    elif valid_until is None or rel_deadline < valid_until:
                        valid_until = rel_deadline
                for cid in rel.source_evidence_cids:
                    ev_row = self._evidence_row(rel.tenant_id, rel_branch, cid)
                    if ev_row is not None:
                        ev_deadline = evidence_expiry_deadline(
                            ev_row.access_policy, ev_row.metadata
                        )
                        if ev_deadline is not None:
                            if ev_deadline <= moment:
                                if valid_since is None or ev_deadline > valid_since:
                                    valid_since = ev_deadline
                            elif valid_until is None or ev_deadline < valid_until:
                                valid_until = ev_deadline
                # (trust_tier, sensitivity) or None: all the graph needs. The full security dict -
                # the same function of the same rows - is built only for relations that become hits.
                verdict = self._relation_security_verdict(
                    rel,
                    branch=rel_branch,
                    include_quarantined=include_quarantined,
                    max_trust=max_trust,
                    max_sensitivity=max_sensitivity,
                    access_context=graph_filter,
                    context_key=security_context_key,
                )
                if verdict is None:
                    continue
                relation_decision = may_read_item(
                    item_tenant_id=rel.tenant_id,
                    sensitivity=int(verdict[1]),
                    access_policy=rel.access_policy,
                    context=graph_filter,
                    policy_max_sensitivity=self.policy.max_sensitivity,
                    status="active",
                )
                if not relation_decision.allowed:
                    continue
                src_l = rel.source.lower()
                tgt_l = rel.target.lower()
                adjacency[src_l].add(tgt_l)
                adjacency[tgt_l].add(src_l)
                entry = (rel, verdict, relation_decision, rel_branch)
                relation_by_pair[(src_l, tgt_l)].append(entry)
                if src_l != tgt_l:
                    relation_by_pair[(tgt_l, src_l)].append(entry)
            if graph_memo is not None:
                frozen_adj = {node: frozenset(neighbors) for node, neighbors in adjacency.items()}
                frozen_pairs = dict(relation_by_pair)
                graph_memo[graph_memo_key] = (
                    valid_since,
                    valid_until,
                    frozen_adj,
                    frozen_pairs,
                )
                graph_memo.move_to_end(graph_memo_key)
                while len(graph_memo) > 16:
                    graph_memo.popitem(last=False)

        def hit_security(rel: Relation, rel_branch: str) -> dict[str, Any]:
            security = self._relation_hit_security(
                rel,
                branch=rel_branch,
                include_quarantined=include_quarantined,
                max_trust=max_trust,
                max_sensitivity=max_sensitivity,
                access_context=graph_filter,
                context_key=security_context_key,
            )
            assert security is not None  # same rows and ceilings as its verdict
            return security

        hits: list[Hit] = []
        folded: dict[Any, int] = {}
        folded_triples: set[tuple[str, ...]] = set()

        def emit(hit: Hit, access_policy: Any) -> None:
            # A restated triple takes one slot; its copies' ids and sources ride along.
            # Once k slots are full, later copies still fold so the result does not depend on k.
            key = restated_relation_fold_key(hit, access_policy) or hit.id
            if key in folded:
                hits[folded[key]] = fold_restated_relation_hit(hits[folded[key]], hit)
            elif len(hits) < k:
                folded[key] = len(hits)
                hits.append(hit)
                folded_triples.add(
                    (hit.branch, *(str(hit.metadata[f]).casefold() for f in ("source", "predicate", "target")))
                )

        def cannot_fold(rel: Relation, rel_branch: str) -> bool:
            # Cheap pre-check once full: only a copy of an emitted triple can still change hits.
            return len(hits) >= k and (
                rel_branch, rel.source.casefold(), rel.predicate.casefold(), rel.target.casefold()
            ) not in folded_triples

        seen_relation_ids: set[str] = set()
        emitted_relations: list[tuple[Relation, str, float]] = []
        unique_relations: dict[str, tuple[Relation, Any, Any, str]] = {}
        for rows in relation_by_pair.values():
            for row in rows:
                unique_relations.setdefault(row[0].id, row)
        for rel, _verdict, relation_decision, rel_branch in unique_relations.values():
            if not (matches_seed(rel.source) and matches_seed(rel.target)):
                continue
            if cannot_fold(rel, rel_branch):
                continue
            security = hit_security(rel, rel_branch)
            text, privacy_metadata = apply_relation_redactions(
                source=rel.source,
                predicate=rel.predicate,
                target=rel.target,
                access_policy=rel.access_policy,
                decision=relation_decision,
            )
            relation_fields = privacy_metadata.get("redacted_record")
            if not isinstance(relation_fields, dict):
                relation_fields = {
                    "source": rel.source,
                    "predicate": rel.predicate,
                    "target": rel.target,
                }
            seen_relation_ids.add(rel.id)
            rel_score = float(rel.confidence)
            emitted_relations.append((rel, rel_branch, rel_score))
            emit(
                Hit(
                    id=rel.id,
                    kind="relation",
                    tenant_id=rel.tenant_id,
                    branch=rel_branch,
                    text=text,
                    score=rel_score,
                    channel="graph_ppr",
                    provenance=rel.source_evidence_cids,
                    trust_tier=security["trust_tier"],
                    sensitivity=security["sensitivity"],
                    metadata={
                        "source": relation_fields["source"],
                        "predicate": relation_fields["predicate"],
                        "target": relation_fields["target"],
                        "confidence": rel.confidence,
                        "created_at": iso_utc(rel.valid_from),
                        "source_evidence_cids": _shared_or_copy(
                            rel.source_evidence_cids
                        ),
                        "reality_class": security["reality_class"],
                        "source_evidence_status": security["source_evidence_status"],
                        "source_evidence_security": security[
                            "source_evidence_security"
                        ],
                        "direct_seed_relation": True,
                        "privacy": privacy_metadata,
                    },
                ),
                rel.access_policy,
            )
        if len(hits) >= k:
            return self._mark_retrieved_text_as_data(hits)
        for seed in seed_set:
            adjacency.setdefault(seed, set())
        # Every edge was added in both directions and every seed is a key: the graph is closed.
        ranks = ppr_power_iteration(adjacency, matches_seed, closed=True)
        # node -> relation rows, built once (was an O(V*E) per-node linear scan):
        # the node's edges to a seed (the fact asked about), else its oldest edge.
        relation_by_node: dict[
            str, list[tuple[Relation, Any, Any, str]]
        ] = {}
        for (pair_node, other), rows in relation_by_pair.items():
            if matches_seed(other):
                relation_by_node.setdefault(pair_node, []).extend(rows)
        for pair, rows in relation_by_pair.items():
            for pair_node in pair:
                if pair_node not in relation_by_node:
                    relation_by_node[pair_node] = list(rows)
        for node, score in sorted(
            ranks.items(), key=lambda item: item[1], reverse=True
        ):
            if matches_seed(node) or score <= 0:
                continue
            for relation_row in relation_by_node.get(node, ()):
                rel, _verdict, relation_decision, rel_branch = relation_row
                if rel.id in seen_relation_ids or cannot_fold(rel, rel_branch):
                    continue
                security = hit_security(rel, rel_branch)
                text, privacy_metadata = apply_relation_redactions(
                    source=rel.source,
                    predicate=rel.predicate,
                    target=rel.target,
                    access_policy=rel.access_policy,
                    decision=relation_decision,
                )
                relation_fields = privacy_metadata.get("redacted_record")
                if not isinstance(relation_fields, dict):
                    relation_fields = {
                        "source": rel.source,
                        "predicate": rel.predicate,
                        "target": rel.target,
                    }
                seen_relation_ids.add(rel.id)
                emitted_relations.append((rel, rel_branch, float(score)))
                emit(
                    Hit(
                        id=rel.id,
                        kind="relation",
                        tenant_id=rel.tenant_id,
                        branch=rel_branch,
                        text=text,
                        score=score,
                        channel="graph_ppr",
                        provenance=rel.source_evidence_cids,
                        trust_tier=security["trust_tier"],
                        sensitivity=security["sensitivity"],
                        metadata={
                            "source": relation_fields["source"],
                            "predicate": relation_fields["predicate"],
                            "target": relation_fields["target"],
                            "confidence": rel.confidence,
                            "created_at": iso_utc(rel.valid_from),
                            "source_evidence_cids": _shared_or_copy(
                                rel.source_evidence_cids
                            ),
                            "reality_class": security["reality_class"],
                            "source_evidence_status": security[
                                "source_evidence_status"
                            ],
                            "source_evidence_security": security[
                                "source_evidence_security"
                            ],
                            "privacy": privacy_metadata,
                        },
                    ),
                    rel.access_policy,
                )
            if len(hits) >= k:
                break
        # Live-only supporting-evidence lifting: when remaining slots < k exist, lift
        # readable citing evidence from emitted relations so multi-hop graph hits carry
        # full evidence context into RRF/reranking (skipped when as_of is pinned to avoid
        # leaking post-change evidence into historical queries).
        if as_of is None and len(hits) < k and emitted_relations:
            seen_evidence_cids: set[str] = set()
            include_operational = bool(graph_filter.get("include_operational", False))
            for rel, rel_branch, rel_score in emitted_relations:
                for cid in rel.source_evidence_cids:
                    if not cid or cid in seen_evidence_cids:
                        continue
                    ev = self._evidence_row(rel.tenant_id, rel_branch, cid)
                    if (
                        ev is None
                        or ev.erased
                        or ev.tenant_id != rel.tenant_id
                        or ev.branch != rel_branch
                    ):
                        continue
                    if not include_operational and ev.source_type in OPERATIONAL_SOURCE_TYPES:
                        continue
                    if not evidence_current_for_context(ev, graph_filter):
                        continue
                    if ev.trust_tier > max_trust or ev.sensitivity > max_sensitivity:
                        continue
                    if not include_quarantined and ev.metadata.get("quarantine_reason"):
                        continue
                    if is_retired_summary_metadata(ev.metadata):
                        continue
                    ev_decision = may_read_item(
                        item_tenant_id=ev.tenant_id,
                        sensitivity=int(ev.sensitivity),
                        access_policy=ev.access_policy,
                        context=graph_filter,
                        policy_max_sensitivity=self.policy.max_sensitivity,
                        status="active",
                        erased=ev.erased,
                    )
                    if not ev_decision.allowed:
                        continue
                    if not derived_evidence_readable(
                        self,
                        ev,
                        tenant_id=rel.tenant_id,
                        branch=rel_branch,
                        filt=graph_filter,
                        policy=self.policy,
                    ):
                        continue
                    ev_text, ev_privacy = apply_text_redactions(
                        evidence_hit_text(ev.content, ev.content_pointer, ev.modality, ev.metadata),
                        ev.access_policy,
                        ev_decision,
                    )
                    ev_meta: dict[str, Any] = {
                        "actor": ev.actor,
                        "source_type": ev.source_type,
                        "modality": ev.modality,
                        "content_pointer": ev.content_pointer,
                        "reality_class": self._classify_evidence_reality(ev),
                        "graph_lifted_from_relation": rel.id,
                        "privacy": ev_privacy,
                        **writer_metadata(ev.metadata),
                        **_candidate_time_metadata(
                            ev.created_at,
                            ev.metadata,
                            redacted=ev_decision.redacted,
                            text=ev_text,
                            actor=ev.actor,
                            source_type=ev.source_type,
                            precomputed_anchors=None
                            if ev_decision.redacted
                            else self._temporal_anchors_cache().get(
                                self._evidence_key(ev.tenant_id, ev.branch, ev.cid or "")
                            ),
                            precomputed_intervals=None
                            if ev_decision.redacted
                            else self._temporal_intervals_cache().get(
                                self._evidence_key(ev.tenant_id, ev.branch, ev.cid or "")
                            ),
                        ),
                    }
                    seen_evidence_cids.add(cid)
                    hits.append(
                        Hit(
                            id=ev.cid or cid,
                            kind="evidence",
                            tenant_id=ev.tenant_id,
                            branch=ev.branch,
                            text=ev_text,
                            score=float(rel_score) * 0.90,
                            channel="graph_ppr",
                            provenance=[ev.cid] if ev.cid else [cid],
                            trust_tier=ev.trust_tier,
                            sensitivity=ev.sensitivity,
                            metadata=ev_meta,
                        )
                    )
                    if len(hits) >= k:
                        break
                if len(hits) >= k:
                    break
        return self._mark_retrieved_text_as_data(hits)

    #: explain["channels"] key names consumed by the shared pipeline.
    retrieval_explain_channel_keys: tuple[str, str, str] = (
        "dense_hash",
        "lexical",
        "graph_ppr",
    )

    def set_calibration(self, calibration: CalibrationSet) -> None:
        with self._lock:
            self.calibrations[(calibration.tenant_id, calibration.memory_type)] = (
                copy.deepcopy(calibration)
            )
            self._audit(
                calibration.tenant_id,
                "engine",
                "set_calibration",
                calibration.memory_type,
                {
                    "scores": len(calibration.scores),
                    "target_coverage": calibration.target_coverage,
                },
            )
            self._persist()

    def register_entity(
        self,
        tenant_id: str,
        canonical: str,
        *,
        alias: str | None = None,
        entity_type: str = "unknown",
        summary: str | None = None,
        source_evidence_cids: list[str] | None = None,
        access_policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        norm_canonical = canonical.strip() or "unknown-entity"
        with self._lock:
            erased = self._erased_on(tenant_id, "main", source_evidence_cids or [])
            if (source_evidence_cids := live_entity_sources(source_evidence_cids, erased)) is None:
                return {}  # every source is erased: forget removed what this stale write would bring back
            key = (tenant_id, norm_canonical)
            existing = self.entities.get(key)
            norm_canonical, row, audit_diff = register_entity_transition(
                tenant_id,
                norm_canonical,
                existing,
                alias=alias,
                entity_type=entity_type,
                summary=summary,
                source_evidence_cids=source_evidence_cids,
                access_policy=access_policy,
                union_sources=_union_sorted_sources,
            )
            self.entities[key] = row
            self._audit(
                tenant_id,
                "engine",
                "register_entity",
                norm_canonical,
                audit_diff,
            )
            self._persist()
            return copy.deepcopy(row)

    def _calibration_for(
        self, tenant_id: str, memory_type: str
    ) -> CalibrationSet | None:
        return self.calibrations.get((tenant_id, memory_type))

    def set_isotonic_calibrator(
        self,
        tenant_id: str,
        calibrator: IsotonicCalibrator,
        *,
        memory_type: str = "fact",
    ) -> None:
        if not isinstance(calibrator, IsotonicCalibrator):
            raise TypeError("calibrator must be an IsotonicCalibrator")
        key = (str(tenant_id), str(memory_type or "fact"))
        with self._lock:
            store = getattr(self, "_isotonic_calibrators", None)
            if store is None:
                store = {}
                self._isotonic_calibrators = store
            store[key] = copy.deepcopy(calibrator)
            self._audit(
                key[0],
                "engine",
                "set_isotonic_calibrator",
                key[1],
                {"knots": len(calibrator.knots_x)},
            )
            self._persist()

    def _isotonic_for(
        self, tenant_id: str, memory_type: str = "fact"
    ) -> IsotonicCalibrator | None:
        with self._lock:
            store = getattr(self, "_isotonic_calibrators", None)
            if not isinstance(store, Mapping):
                return None
            cal = store.get((str(tenant_id), str(memory_type or "fact")))
            return copy.deepcopy(cal) if cal is not None else None

    def _record_retrieval_access(self, hits: list[Hit]) -> dict[str, int]:
        if self._overlays and any(hit.branch in self._overlays for hit in hits):
            return self._overlay_record_access(hits)
        if self._read_only:
            return {"assertions": 0, "evidence": 0}
        with self._lock:
            assertions_map: dict[tuple[str, str, str], Assertion] = {}
            evidence_map: dict[tuple[str, str, str], Evidence] = {}
            wanted_ev: set[tuple[str, str, str]] = set()
            for hit in hits:
                if hit.kind == "working":
                    continue
                if hit.kind == "evidence" and hit.id:
                    wanted_ev.add((hit.tenant_id, hit.branch, hit.id))
                for cid in hit.provenance:
                    if cid:
                        wanted_ev.add((hit.tenant_id, hit.branch, str(cid)))
                if hit.kind == "assertion" and hit.id:
                    assertion = self.assertions.get(
                        self._branch_key(hit.tenant_id, hit.branch, hit.id)
                    )
                    if assertion is not None:
                        assertions_map[
                            (assertion.tenant_id, assertion.branch, assertion.id)
                        ] = assertion
                        for cid in assertion.source_evidence_cids:
                            if cid:
                                wanted_ev.add(
                                    (assertion.tenant_id, assertion.branch, str(cid))
                                )
            for tenant_id, branch, cid in wanted_ev:
                ev = self._evidence_row(tenant_id, branch, cid)
                if ev is not None:
                    evidence_map[(tenant_id, branch, cid)] = ev
            result = apply_retrieval_access_marks(
                hits, assertions_map, evidence_map
            )
            if result["assertions"] or result["evidence"]:
                # Access marks are lifecycle telemetry, not source content: keep them
                # in memory and let the next real write (or close) persist them.
                self._store_version = getattr(self, "_store_version", 0) + 1
                self._access_marks_dirty = True
            return result

    def _filter_graph_adapter_hits(
        self,
        hits: list[Hit],
        *,
        branch: str,
        include_quarantined: bool,
        max_trust: int,
        max_sensitivity: int,
        access_context: dict[str, Any] | None,
    ) -> list[Hit]:
        filtered: list[Hit] = []
        for hit in hits:
            if hit.kind != "relation":
                continue
            source_cids = self._hit_source_evidence_cids(hit)
            relation = Relation(
                tenant_id=hit.tenant_id,
                source=str(hit.metadata.get("source") or hit.text),
                predicate=str(hit.metadata.get("predicate") or "related_to"),
                target=str(hit.metadata.get("target") or hit.text),
                branch=hit.branch,
                source_evidence_cids=source_cids,
            )
            security = self._relation_hit_security(
                relation,
                branch=hit.branch or branch,
                include_quarantined=include_quarantined,
                max_trust=max_trust,
                max_sensitivity=max_sensitivity,
                access_context=access_context,
            )
            if security is None:
                continue
            hit.trust_tier = int(security["trust_tier"])
            hit.sensitivity = int(security["sensitivity"])
            hit.provenance = list(source_cids)
            hit.metadata = {
                **hit.metadata,
                "source_evidence_cids": list(source_cids),
                "source_evidence_status": security["source_evidence_status"],
                "source_evidence_security": security["source_evidence_security"],
                "independent_corroboration": security["independent_corroboration"],
                "reality_class": security["reality_class"],
            }
            filtered.append(hit)
        return filtered

    def _relation_hit_security(
        self,
        relation: Relation,
        *,
        branch: str,
        include_quarantined: bool,
        max_trust: int,
        max_sensitivity: int,
        access_context: dict[str, Any] | None = None,
        context_key: str | None = None,
    ) -> dict[str, Any] | None:
        """Security of a relation hit, derived from the evidence rows it cites.

        A pure function of the relation's tenant and ordered source list, the rows those CIDs
        resolve to, the trust/sensitivity ceilings and the access context. For a shared source
        list (mnemosyne.cid_lists) it is computed once and reused while no evidence row has
        changed (evidence epoch). Rows with an expiring access policy depend on the wall clock
        and are never cached.
        """
        return self._relation_security_memoised(
            relation,
            branch=branch,
            include_quarantined=include_quarantined,
            max_trust=max_trust,
            max_sensitivity=max_sensitivity,
            access_context=access_context,
            context_key=context_key,
            full=True,
        )

    def _relation_security_verdict(
        self,
        relation: Relation,
        *,
        branch: str,
        include_quarantined: bool,
        max_trust: int,
        max_sensitivity: int,
        access_context: dict[str, Any] | None = None,
        context_key: str | None = None,
    ) -> tuple[int, int] | None:
        """``(trust_tier, sensitivity)`` of ``_relation_hit_security``, or None exactly when it is."""
        return self._relation_security_memoised(
            relation,
            branch=branch,
            include_quarantined=include_quarantined,
            max_trust=max_trust,
            max_sensitivity=max_sensitivity,
            access_context=access_context,
            context_key=context_key,
            full=False,
        )

    def _relation_security_memoised(
        self,
        relation: Relation,
        *,
        branch: str,
        include_quarantined: bool,
        max_trust: int,
        max_sensitivity: int,
        access_context: dict[str, Any] | None,
        context_key: str | None,
        full: bool,
    ) -> Any:
        if context_key is None:
            context_key = _access_context_key(access_context)
        source = relation.source_evidence_cids
        if (
            type(source) is not CidList
            or context_key is None
            or not evidence_caching_safe()
        ):
            return self._relation_security_from_facts(
                relation,
                branch=branch,
                include_quarantined=include_quarantined,
                max_trust=max_trust,
                max_sensitivity=max_sensitivity,
                access_context=access_context,
                context_key=context_key,
                full=full,
            )[0]
        memo_key = (
            id(source),
            relation.tenant_id,
            self._evidence_resolution_branch(relation.tenant_id, branch),
            bool(include_quarantined),
            int(max_trust),
            int(max_sensitivity),
            int(self.policy.max_sensitivity),
            context_key,
        )
        memo, limit = (
            (self._relation_security_memo, _RELATION_SECURITY_MEMO_SIZE)
            if full
            else (self._relation_verdict_memo, _RELATION_VERDICT_MEMO_SIZE)
        )
        epoch = evidence_epoch()
        entry = memo.get(memo_key)
        if entry is not None and entry[0] is source and entry[1] == epoch:
            return entry[2]
        result, cacheable = self._relation_security_from_facts(
            relation,
            branch=branch,
            include_quarantined=include_quarantined,
            max_trust=max_trust,
            max_sensitivity=max_sensitivity,
            access_context=access_context,
            context_key=context_key,
            full=full,
        )
        if cacheable and evidence_epoch() == epoch:
            memo.pop(memo_key, None)
            memo[memo_key] = (source, epoch, result)
            while len(memo) > limit:
                del memo[next(iter(memo))]
        return result

    def _relation_security_from_facts(
        self,
        relation: Relation,
        *,
        branch: str,
        include_quarantined: bool,
        max_trust: int,
        max_sensitivity: int,
        access_context: dict[str, Any] | None,
        context_key: str | None,
        full: bool,
    ) -> tuple[Any, bool]:
        """``_relation_hit_security_compute`` from per-row facts: (result, cacheable).

        Same rows visited in the same order, the same first-failure exits, the same
        maxima, and the corroboration report assembled exactly as
        ``_independent_corroboration_report_from_evidence`` builds it (same entries, same
        order, same float accumulation). With ``full=False`` the result is only
        ``(trust_tier, sensitivity)``. Not cacheable when any inspected row's access expires.
        """
        source_cids = [cid for cid in relation.source_evidence_cids if cid]
        if not source_cids:
            return None, True
        cacheable = True
        facts_list: list[_RowSecurity] = []
        for cid in source_cids:
            ev = self._evidence_row(relation.tenant_id, branch, cid)
            facts = self._security_row_facts(
                ev,
                tenant_id=relation.tenant_id,
                include_quarantined=include_quarantined,
                access_context=access_context,
                context_key=context_key,
            )
            if facts.expires:
                cacheable = False
            if not facts.readable:
                return None, cacheable
            facts_list.append(facts)
        trust_tier = max(facts.trust_tier for facts in facts_list)
        sensitivity = max(facts.sensitivity for facts in facts_list)
        if trust_tier > max_trust or sensitivity > max_sensitivity:
            return None, cacheable
        if not full:
            return (trust_tier, sensitivity), cacheable
        roots: set[str] = set()
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        self_generated_count = 0
        trust_sum = 0.0
        for facts in facts_list:
            if facts.counts_self_generated:
                self_generated_count += 1
            if facts.rejected is not None:
                rejected.append(facts.rejected)
                continue
            if facts.root in roots:
                rejected.append(facts.duplicate)
                continue
            roots.add(facts.root)
            trust_sum += facts.weight
            accepted.append(facts.accepted)
        corroboration = {
            "independent_corroboration_count": len(accepted),
            "independent_corroboration_weight": round(min(trust_sum, 5.0) / 5.0, 6),
            "self_generated_corroboration_count": self_generated_count,
            "rejected_corroboration_count": len(rejected),
            "accepted_corroborators": accepted,
            "rejected_corroborators": rejected,
        }
        return {
            "trust_tier": trust_tier,
            "sensitivity": sensitivity,
            "reality_class": self._aggregate_reality_classes(
                [facts.reality_class for facts in facts_list]
            ),
            "source_evidence_status": "source_evidence_visible",
            "independent_corroboration": corroboration,
            "source_evidence_security": [facts.security_entry for facts in facts_list],
        }, cacheable

    def _security_row_facts(
        self,
        ev: Evidence | None,
        *,
        tenant_id: str,
        include_quarantined: bool,
        access_context: dict[str, Any] | None,
        context_key: str | None,
    ) -> _RowSecurity:
        """Everything relation security reads from one evidence row, once per row and epoch."""
        if ev is None:
            return _ROW_MISSING
        caching = context_key is not None and evidence_caching_safe()
        key = (
            id(ev),
            tenant_id,
            bool(include_quarantined),
            context_key,
            int(self.policy.max_sensitivity),
        )
        epoch = evidence_epoch()
        if caching:
            entry = self._security_row_memo.get(key)
            if entry is not None and entry[0] is ev and entry[1] == epoch:
                return entry[2]
        facts = self._security_row_facts_compute(
            ev,
            tenant_id=tenant_id,
            include_quarantined=include_quarantined,
            access_context=access_context,
        )
        if caching and not facts.expires and evidence_epoch() == epoch:
            memo = self._security_row_memo
            memo.pop(key, None)
            memo[key] = (ev, epoch, facts)
            while len(memo) > _SECURITY_ROW_MEMO_SIZE:
                del memo[next(iter(memo))]
        return facts

    def _security_row_facts_compute(
        self,
        ev: Evidence,
        *,
        tenant_id: str,
        include_quarantined: bool,
        access_context: dict[str, Any] | None,
    ) -> _RowSecurity:
        facts = _RowSecurity()
        # Ancestor policies may expire independently. Do not memoize derived
        # security facts beyond this operation without their entire closure.
        facts.expires = _policy_expires(ev.access_policy, ev.metadata) or is_derived_evidence(ev)
        if not derived_evidence_readable(
            self,
            ev,
            tenant_id=tenant_id,
            branch=ev.branch,
            filt={
                **dict(access_context or {}),
                "tenant_id": tenant_id,
                "include_quarantined": include_quarantined,
            },
            policy=self.policy,
        ):
            return facts
        if (
            ev.erased
            or (not include_quarantined and ev.metadata.get("quarantine_reason"))
            or is_retired_summary_metadata(ev.metadata)
        ):
            return facts
        decision = may_read_item(
            item_tenant_id=ev.tenant_id,
            sensitivity=int(ev.sensitivity),
            access_policy=ev.access_policy,
            context={**dict(access_context or {}), "tenant_id": tenant_id},
            policy_max_sensitivity=self.policy.max_sensitivity,
            status="active",
            erased=ev.erased,
        )
        if not decision.allowed:
            return facts
        facts.readable = True
        facts.trust_tier = int(ev.trust_tier)
        facts.sensitivity = int(ev.sensitivity)
        reality_class = self._classify_evidence_reality(ev)
        facts.reality_class = reality_class
        facts.security_entry = {
            "cid": ev.cid,
            "trust_tier": facts.trust_tier,
            "sensitivity": facts.sensitivity,
            "reality_class": reality_class,
            "access_policy_enforced": True,
        }
        # As _independent_corroboration_report_from_evidence classifies one row.
        cid = ev.cid or ""
        metadata = ev.metadata if isinstance(ev.metadata, dict) else {}
        reason = None
        if ev.erased:
            reason = "erased"
        elif metadata.get("quarantine_reason"):
            reason = "quarantined"
        elif is_retired_summary_metadata(metadata):
            reason = "retired"
        elif is_write_tainted(ev.capability_tags):
            reason = "sanitized_data_only"
        if reason is None and reality_class != "grounded":
            reason = f"not_grounded:{reality_class}"
            facts.counts_self_generated = reality_class in {
                "self_generated",
                "simulated",
            }
        if reason is None and self._has_self_generated_ancestor(metadata):
            reason = "shares_self_generated_ancestor"
        root = self._independent_source_key(ev)
        facts.root = root
        facts.rejected = (
            None
            if reason is None
            else {"cid": cid, "reason": reason, "reality_class": reality_class}
        )
        facts.duplicate = {
            "cid": cid,
            "reason": "duplicate_source_root",
            "reality_class": reality_class,
        }
        weight = trust_weight(facts.trust_tier)
        facts.weight = weight
        facts.accepted = {
            "cid": cid,
            "root": root,
            "trust_tier": facts.trust_tier,
            "weight": round(weight, 6),
        }
        return facts

    def _evidence_resolution_branch(self, tenant_id: str, branch: str) -> str:
        """The branch whose rows ``_evidence_row(tenant_id, branch, cid)`` reads.

        An overlay canary that holds no evidence of its own reads its parent's rows exactly.
        """
        overlay = (self._overlays or {}).get(branch)
        if (
            overlay is not None
            and overlay.tenant_id == tenant_id
            and not self._evidence_items.in_branch(tenant_id, branch)
        ):
            return overlay.parent
        return branch

    def _relation_hit_security_compute(
        self,
        relation: Relation,
        *,
        branch: str,
        include_quarantined: bool,
        max_trust: int,
        max_sensitivity: int,
        access_context: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """(security, cacheable): cacheable is False when an inspected row's access expires."""
        source_cids = [cid for cid in relation.source_evidence_cids if cid]
        if not source_cids:
            return None, True

        source_rows: list[Evidence] = []
        for cid in source_cids:
            ev = self._evidence_row(relation.tenant_id, branch, cid)
            if ev is None or ev.erased:
                return None, True
            if not include_quarantined and ev.metadata.get("quarantine_reason"):
                return None, True
            if is_retired_summary_metadata(ev.metadata):
                return None, True
            if not derived_evidence_readable(
                self,
                ev,
                tenant_id=relation.tenant_id,
                branch=branch,
                filt={
                    **dict(access_context or {}),
                    "tenant_id": relation.tenant_id,
                    "include_quarantined": include_quarantined,
                },
                policy=self.policy,
            ):
                return None, False
            decision = may_read_item(
                item_tenant_id=ev.tenant_id,
                sensitivity=int(ev.sensitivity),
                access_policy=ev.access_policy,
                context={**dict(access_context or {}), "tenant_id": relation.tenant_id},
                policy_max_sensitivity=self.policy.max_sensitivity,
                status="active",
                erased=ev.erased,
            )
            if _policy_expires(ev.access_policy, ev.metadata):
                cacheable = False
                if not decision.allowed:
                    return None, cacheable
            elif not decision.allowed:
                return None, all(
                    not _policy_expires(row.access_policy, row.metadata) for row in source_rows
                )
            source_rows.append(ev)
        cacheable = all(
            not _policy_expires(row.access_policy, row.metadata) and not is_derived_evidence(row)
            for row in source_rows
        )

        trust_tier = max(int(ev.trust_tier) for ev in source_rows)
        sensitivity = max(int(ev.sensitivity) for ev in source_rows)
        if trust_tier > max_trust or sensitivity > max_sensitivity:
            return None, cacheable

        reality_classes = [self._classify_evidence_reality(ev) for ev in source_rows]
        corroboration = self._independent_corroboration_report_from_evidence(
            source_rows
        )
        return {
            "trust_tier": trust_tier,
            "sensitivity": sensitivity,
            "reality_class": self._aggregate_reality_classes(reality_classes),
            "source_evidence_status": "source_evidence_visible",
            "independent_corroboration": corroboration,
            "source_evidence_security": [
                {
                    "cid": ev.cid,
                    "trust_tier": int(ev.trust_tier),
                    "sensitivity": int(ev.sensitivity),
                    "reality_class": self._classify_evidence_reality(ev),
                    "access_policy_enforced": True,
                }
                for ev in source_rows
            ],
        }, cacheable

    def _corroboration_for_hit_sources(
        self,
        *,
        tenant_id: str,
        branch: str,
        source_evidence_cids: list[str],
    ) -> dict[str, Any]:
        return self._independent_corroboration_report(
            tenant_id=tenant_id,
            branch=branch,
            source_evidence_cids=source_evidence_cids,
        )

    def _independent_corroboration_report(
        self,
        *,
        tenant_id: str,
        branch: str,
        source_evidence_cids: list[str],
    ) -> dict[str, Any]:
        """Independent-corroboration report over the evidence rows the CIDs resolve to."""
        if not evidence_caching_safe():
            return self._independent_corroboration_report_compute(
                tenant_id=tenant_id,
                branch=branch,
                source_evidence_cids=source_evidence_cids,
            )
        key = (
            _source_set(source_evidence_cids),
            tenant_id,
            self._evidence_resolution_branch(tenant_id, branch),
        )
        epoch = evidence_epoch()
        entry = self._corroboration_memo.get(key)
        if entry is not None and entry[1] == epoch:
            report = entry[2]
        else:
            report = self._independent_corroboration_report_compute(
                tenant_id=tenant_id,
                branch=branch,
                source_evidence_cids=source_evidence_cids,
            )
            if evidence_epoch() == epoch:
                memo = self._corroboration_memo
                memo.pop(key, None)
                memo[key] = (None, epoch, report)
                while len(memo) > _SET_MEMO_SIZE:
                    del memo[next(iter(memo))]
        return {
            **report,
            "accepted_corroborators": list(report["accepted_corroborators"]),
            "rejected_corroborators": list(report["rejected_corroborators"]),
        }

    def _independent_corroboration_report_compute(
        self,
        *,
        tenant_id: str,
        branch: str,
        source_evidence_cids: list[str],
    ) -> dict[str, Any]:
        rows: list[Evidence] = []
        missing: list[str] = []
        for cid in sorted({str(item) for item in source_evidence_cids if item}):
            ev = self._evidence_row(tenant_id, branch, cid)
            if ev is None:
                missing.append(cid)
            else:
                rows.append(ev)
        return self._independent_corroboration_report_from_evidence(
            rows, missing_cids=missing
        )

    @classmethod
    def _independent_source_key(cls, ev: Evidence) -> str:
        return cls._independent_source_key_from_evidence(ev)

    def as_of(
        self,
        subject: str,
        predicate: str,
        t: datetime,
        tenant_id: str | None = None,
        branch: str = "main",
    ) -> list[Assertion]:
        moment = t.astimezone(UTC) if t.tzinfo else t.replace(tzinfo=UTC)
        matches = []
        for item in self.assertions.select(tenant_id or None, branch).values():
            if tenant_id and item.tenant_id != tenant_id:
                continue
            if item.branch != branch:
                continue
            if (
                item.subject == subject
                and item.predicate == predicate
                and self._valid_at(item.valid_from, item.valid_to, moment)
            ):
                if item.status in {"active", "superseded", "contested"}:
                    matches.append(copy.deepcopy(item))
        return sorted(
            matches,
            key=lambda item: (
                item.valid_from.astimezone(UTC)
                if item.valid_from.tzinfo
                else item.valid_from.replace(tzinfo=UTC),
                str(item.id),
            ),
        )

    def forget(
        self,
        tenant_id: str,
        cid: str,
        branch: str = "main",
        requested_by: str = "user",
        erasure_mode: ErasureMode | str = ErasureMode.TOMBSTONE_RECOMPUTE,
    ) -> dict[str, Any]:
        with self.source_transaction(tenant_id, branch):
            result = self._forget_scoped(tenant_id, cid, branch, requested_by, erasure_mode)
            if result.get("erased"):
                self._after_source_commit(self._purge_erased_embedding_cache)
                from mnemosyne.mental_model_sources import purge_source_snapshot_caches
                self._after_source_commit(lambda: purge_source_snapshot_caches(self, tenant_id))
            return result

    def _forget_scoped(
        self,
        tenant_id: str,
        cid: str,
        branch: str = "main",
        requested_by: str = "user",
        erasure_mode: ErasureMode | str = ErasureMode.TOMBSTONE_RECOMPUTE,
    ) -> dict[str, Any]:
        with self._source_operation(tenant_id, branch):
            before = (
                copy.deepcopy(self.evidence),
                copy.deepcopy(self.assertions),
                copy.deepcopy(self.relations),
                copy.deepcopy(self.preferences),
                copy.deepcopy(self.entities),
                copy.deepcopy(self.intentions),
                copy.deepcopy(self.mental_models),
                copy.deepcopy(self.knowledge_pages),
                copy.deepcopy(self.document_records),
                copy.deepcopy(self.working_memory),
                copy.deepcopy(self.audit_log),
                copy.deepcopy(self.deletion_log),
                copy.deepcopy(self.merge_log),
                self._store_version,
            )
            try:
                result = self._forget_impl(
                    tenant_id,
                    cid,
                    branch=branch,
                    requested_by=requested_by,
                    erasure_mode=erasure_mode,
                )
                if result.get("erased") and branch == "main":
                    from mnemosyne.experience.runtime import LearningRuntime
                    LearningRuntime(self).erase(tenant_id, cid)
            except BaseException:
                (
                    self.evidence,
                    self.assertions,
                    self.relations,
                    self.preferences,
                    self.entities,
                    self.intentions,
                    self.mental_models,
                    self.knowledge_pages,
                    self.document_records,
                    self.working_memory,
                    self.audit_log,
                    self.deletion_log,
                    self.merge_log,
                    self._store_version,
                ) = before
                raise
            if result.get("erased") and self._journal_dir is not None:
                action = (
                    "purge"
                    if ErasureMode(erasure_mode) is ErasureMode.HARD_DELETE_LEGAL
                    else "tombstone"
                )
                erased_at = utc_now().isoformat()
                journal_error: Exception | None = None
                for affected_cid in [
                    cid,
                    *result["propagated"]["erased_derived_evidence"],
                ]:
                    # The journal is per tenant, not per branch. Its plaintext
                    # remains legitimate while a different branch has this CID.
                    if any(
                        row.tenant_id == tenant_id
                        and row.cid == affected_cid
                        and not row.erased
                        for row in self.evidence.values()
                    ):
                        continue
                    original = before[0].get(
                        self._evidence_key(tenant_id, branch, affected_cid)
                    )
                    try:
                        self._write_source_journal(
                            action,
                            {
                                "tenant_id": tenant_id,
                                "cid": affected_cid,
                                "salted_hash": erasure_tombstone_hash(
                                    original.content if original else "",
                                    tenant_id,
                                    original.user_id if original else "",
                                ),
                                "erased_at": erased_at,
                            },
                        )
                    except Exception as error:
                        if journal_error is None:
                            journal_error = error
                if journal_error is not None:
                    raise journal_error
            return result

    @staticmethod
    def _redact_working_digests(value: Any, placeholder_map: dict[str, str]) -> Any:
        redacted = redact_erased_cids(value, placeholder_map)
        placeholders = set(placeholder_map.values())

        def scrub(node: Any) -> Any:
            if isinstance(node, dict):
                result = {key: scrub(item) for key, item in node.items()}
                evidence_ids = result.get("evidence_ids")
                diff = result.get("diff")
                diff_evidence_ids = (
                    diff.get("evidence_ids") if isinstance(diff, dict) else None
                )
                affected = (
                    isinstance(evidence_ids, list)
                    and placeholders.intersection(evidence_ids)
                ) or (
                    isinstance(diff_evidence_ids, list)
                    and placeholders.intersection(diff_evidence_ids)
                )
                if affected:
                    result.pop("working_digest", None)
                    result.pop("working_item_digest", None)
                    if "id" in result:
                        result["id"] = new_id()
                return result
            if isinstance(node, list):
                return [scrub(item) for item in node]
            return node

        return scrub(redacted)

    def _forget_impl(
        self,
        tenant_id: str,
        cid: str,
        branch: str = "main",
        requested_by: str = "user",
        erasure_mode: ErasureMode | str = ErasureMode.TOMBSTONE_RECOMPUTE,
    ) -> dict[str, Any]:
        mode = ErasureMode(erasure_mode)
        with self._lock:
            key = self._evidence_key(tenant_id, branch, cid)
            ev = self.evidence.get(key)
            if not ev:
                return {
                    "erased": False,
                    "reason": "evidence_not_found",
                    "cid": cid,
                    "erasure_mode": mode.value,
                }
            legal_blind = (
                mode is ErasureMode.HARD_DELETE_LEGAL and requested_by == "legal"
            )
            if legal_blind:
                derived_cids = self._derived_evidence_cids_forget(
                    tenant_id, branch, cid
                )
                retained_derived: dict[str, dict[str, Any]] = {}
            else:
                derived_cids, retained_derived = self._derived_evidence_forget_plan(
                    tenant_id, branch, cid
                )
            affected_cids = {cid, *derived_cids}
            cascade_metadata: dict[str, dict[str, Any]] = {}
            for affected_cid in affected_cids | set(retained_derived):
                affected = self.evidence.get(
                    self._evidence_key(tenant_id, branch, affected_cid)
                )
                if affected:
                    cascade_metadata[affected_cid] = {
                        **dict(affected.metadata),
                        "source_type": affected.source_type,
                    }
            if mode is ErasureMode.HARD_DELETE_LEGAL and requested_by != "legal":
                # §31 RAIL-2 / FR-8 (min_corroboration_for_delete): an operator-initiated
                # hard delete must not strand a projection. Refuse when removing this source
                # (and its derived footprint) would leave an active assertion with no
                # surviving support and fewer than `min_corroboration_for_delete` distinct
                # independent sources. A legal right-to-be-forgotten erasure
                # (requested_by="legal") is corroboration-blind and shreds regardless.
                minimum = self.policy.min_corroboration_for_delete
                blocking = [
                    assertion.id
                    for assertion in self.assertions.in_branch(
                        tenant_id, branch
                    ).values()
                    if assertion.tenant_id == tenant_id
                    and assertion.branch == branch
                    and assertion.status == "active"
                    and affected_cids & set(assertion.source_evidence_cids)
                    and not (set(assertion.source_evidence_cids) - affected_cids)
                    and len(set(assertion.source_evidence_cids)) < minimum
                ]
                if blocking:
                    return {
                        "erased": False,
                        "reason": "min_corroboration_for_delete",
                        "cid": cid,
                        "erasure_mode": mode.value,
                        "min_corroboration_for_delete": minimum,
                        "blocking_assertions": blocking,
                    }
            self._bm25_stats_cache = {}  # erased text must not linger as a cache key
            if mode is ErasureMode.HARD_DELETE_LEGAL:
                self.evidence.pop(key, None)
                self._temporal_anchors_cache().pop(key, None)
                self._temporal_intervals_cache().pop(key, None)
                for derived_cid in derived_cids:
                    dkey = self._evidence_key(tenant_id, branch, derived_cid)
                    self.evidence.pop(dkey, None)
                    self._temporal_anchors_cache().pop(dkey, None)
                    self._temporal_intervals_cache().pop(dkey, None)
            else:
                ev.content = ""
                ev.erased = True
                ev.embedding = None
                ev.metadata = erased_metadata(ev.metadata)
                self._temporal_anchors_cache().pop(key, None)
                self._temporal_intervals_cache().pop(key, None)
                for derived_cid in derived_cids:
                    dkey = self._evidence_key(tenant_id, branch, derived_cid)
                    derived = self.evidence.get(dkey)
                    if derived:
                        derived.content = ""
                        derived.erased = True
                        derived.embedding = None
                        derived.metadata = erased_metadata(derived.metadata)
                        self._temporal_anchors_cache().pop(dkey, None)
                        self._temporal_intervals_cache().pop(dkey, None)
            for erased_cid in (cid, *derived_cids):
                self._segment_vectors.pop((tenant_id, branch, erased_cid), None)
            for retained_cid, metadata in retained_derived.items():
                retained = self.evidence.get(
                    self._evidence_key(tenant_id, branch, retained_cid)
                )
                if retained:
                    retained.metadata = metadata
            for document_id, document in list(self.document_records.items()):
                if document_id[:2] == (tenant_id, branch):
                    scrubbed = scrub_document_record(document, affected_cids)
                    if scrubbed is not None:
                        self.document_records[document_id] = scrubbed
            for model_key_value, model in list(self.mental_models.items()):
                if model_key_value[:2] == (tenant_id, branch) and record_affected_model(model, affected_cids):
                    self.mental_models[model_key_value] = invalidate_model_record(model)
            self._scrub_automatic_knowledge(tenant_id, branch, affected_cids)
            retracted_observations: list[str] = []
            for obs_key, obs_row in list(self.observations.items()):
                if obs_key[0] != tenant_id or obs_key[2] != branch:
                    continue
                obs = Observation.from_dict(obs_row)
                if erase_observation_for_sources(obs, affected_cids):
                    self.observations[obs_key] = obs.to_dict()
                    self._item_embeddings.pop(("observation", tenant_id, branch, obs_key[1]), None)
                    retracted_observations.append(obs_key[1])
            erased_knowledge_pages: list[str] = []
            for page in erase_manual_knowledge_pages(
                [r for (t, _, b), r in self.knowledge_pages.items() if t == tenant_id and b == branch],
                affected_cids, set(retracted_observations),
            ):
                self.knowledge_pages[(tenant_id, page["page_id"], branch)] = page
                self._item_embeddings.pop(("knowledge_page", tenant_id, branch, page["page_id"]), None)
                erased_knowledge_pages.append(page["page_id"])
            retained_cascade_metadata = {
                retained_cid: {
                    **dict(metadata),
                    "source_type": cascade_metadata.get(retained_cid, {}).get(
                        "source_type", ""
                    ),
                }
                for retained_cid, metadata in retained_derived.items()
            }
            working_removals: list[tuple[tuple[str, str, str], dict[str, str]]] = []
            working_trims: list[tuple[tuple[str, str, str], list[str]]] = []
            for working_key, item in sorted(self.working_memory.items()):
                if item.tenant_id != tenant_id:
                    continue
                surviving = [
                    cid for cid in item.evidence_ids if cid not in affected_cids
                ]
                if len(surviving) == len(item.evidence_ids):
                    continue
                descriptor = {
                    "tenant_id": item.tenant_id,
                    "session_id": item.session_id,
                    "item_id": item.item_id,
                }
                if surviving:
                    working_trims.append((working_key, surviving))
                else:
                    working_removals.append((working_key, descriptor))
            propagated: dict[str, Any] = {
                "retracted_assertions": [],
                "trimmed_assertions": [],
                "retracted_preferences": [],
                "trimmed_preferences": [],
                "expired_relations": [],
                "trimmed_relations": [],
                "removed_entities": [],
                "trimmed_entities": [],
                "removed_intentions": [],
                "erased_derived_evidence": derived_cids,
                "retained_derived_evidence": sorted(retained_derived),
                "trimmed_derived_evidence": sorted(retained_derived),
                "removed_working_items": [
                    descriptor for _, descriptor in working_removals
                ],
                "trimmed_working_items": [
                    {
                        "tenant_id": self.working_memory[key].tenant_id,
                        "session_id": self.working_memory[key].session_id,
                        "item_id": self.working_memory[key].item_id,
                    }
                    for key, _ in working_trims
                ],
                "retracted_observations": retracted_observations,
                "erased_knowledge_pages": erased_knowledge_pages,
            }
            for intention_key, intention in list(self.intentions.items()):
                if intention.tenant_id != tenant_id:
                    continue
                if not affected_cids.intersection(intention.evidence_ids):
                    continue
                self.intentions.pop(intention_key, None)
                propagated["removed_intentions"].append(intention.intention_id)
            propagated["standing_cascade"] = standing_erasure_cascade_report(
                source_cid=cid,
                erasure_mode=mode.value,
                affected_cids=affected_cids | set(retained_derived),
                erased_derived_cids=derived_cids,
                retained_metadata_by_cid=retained_cascade_metadata,
                metadata_by_cid=cascade_metadata,
            )
            dependent_relations = set()
            for key, assertion in list(self.assertions.in_branch(tenant_id, branch).items()):
                if assertion.tenant_id != tenant_id or assertion.branch != branch:
                    continue
                if not affected_cids.intersection(assertion.source_evidence_cids):
                    continue
                conjunctive = assertion.calibration.get("source_dependency_mode") == "all" or bool(assertion.calibration.get("coreference"))
                if conjunctive:
                    dependent_relations.add((assertion.subject, assertion.predicate, assertion.object,
                                             frozenset(assertion.source_evidence_cids)))
                surviving_sources = [
                    item
                    for item in assertion.source_evidence_cids
                    if item not in affected_cids
                ]
                if not surviving_sources or conjunctive:
                    assertion.status = "retracted"
                    assertion.expired_at = utc_now()
                    assertion.source_evidence_cids = []
                    # A belief with no source left must not keep the erased text (object, quote).
                    assertion.subject = assertion.object = "[erased]"
                    assertion.predicate = "erased"
                    assertion.scope = {}
                    assertion.calibration = {"dependency_erased": True}
                    self.assertions[key] = assertion  # re-index under the scrubbed subject/predicate
                    self._item_embeddings.pop(("assertion", tenant_id, branch, assertion.id), None)
                    propagated["retracted_assertions"].append(assertion.id)
                else:
                    assertion.source_evidence_cids = surviving_sources
                    live = {
                        cid: ev.content
                        for cid in surviving_sources
                        if (ev := self._evidence_row(tenant_id, branch, cid)) is not None
                        and not ev.erased
                    }
                    assertion.calibration = trimmed_calibration(assertion.calibration, surviving_sources, live)
                    propagated["trimmed_assertions"].append(assertion.id)
            for preference in self.preferences.values():
                if preference.tenant_id != tenant_id:
                    continue
                if not affected_cids.intersection(preference.source_evidence_cids):
                    continue
                surviving_sources = [
                    item
                    for item in preference.source_evidence_cids
                    if item not in affected_cids
                ]
                if not surviving_sources:
                    preference.status = "retracted"
                    preference.valid_to = utc_now()
                    preference.source_evidence_cids = []
                    preference.statement = "[erased]"
                    preference.scope = {}
                    preference.exceptions = {}
                    self._item_embeddings.pop(("preference", tenant_id, "*", preference.id), None)
                    propagated["retracted_preferences"].append(preference.id)
                else:
                    preference.source_evidence_cids = surviving_sources
                    propagated["trimmed_preferences"].append(preference.id)
            for key, relation in list(self.relations.in_branch(tenant_id, branch).items()):
                if relation.tenant_id != tenant_id or relation.branch != branch:
                    continue
                if not affected_cids.intersection(relation.source_evidence_cids):
                    continue
                conjunctive = (relation.source, relation.predicate, relation.target,
                               frozenset(relation.source_evidence_cids)) in dependent_relations
                surviving_sources = [
                    item
                    for item in relation.source_evidence_cids
                    if item not in affected_cids
                ]
                if not surviving_sources or conjunctive:
                    relation.valid_to = utc_now()
                    relation.source_evidence_cids = []
                    relation.source = relation.target = "[erased]"
                    relation.predicate = "erased"
                    self.relations[key] = relation  # re-index under the scrubbed source/target
                    propagated["expired_relations"].append(relation.id)
                else:
                    relation.source_evidence_cids = surviving_sources
                    propagated["trimmed_relations"].append(relation.id)
            propagated["reinstated_assertions"] = []
            branch_assertions = [item for item in self.assertions.in_branch(tenant_id, branch).values()
                                 if item.tenant_id == tenant_id and item.branch == branch]
            for assertion in reinstate_after_erasure(set(propagated["retracted_assertions"]), branch_assertions):
                closed_at = assertion.valid_to
                assertion.status, assertion.valid_to, assertion.superseded_by = "active", None, None
                for relation in self.relations.in_branch(tenant_id, branch).values():
                    if relation.tenant_id == tenant_id and relation_closed_with(assertion, closed_at, relation):
                        relation.valid_to = None
                propagated["reinstated_assertions"].append(assertion.id)
                self._audit(tenant_id, "engine", "upsert_assertion.reinstated_after_erasure", assertion.id,
                            {"source_evidence_cids": list(assertion.source_evidence_cids)},
                            source="assertion", trust_tier=assertion.trust_tier)
            for key, entity in list(self.entities.items()):
                if entity.get("tenant_id") != tenant_id:
                    continue
                current_sources = list(entity.get("source_evidence_cids") or [])
                if not current_sources or not affected_cids.intersection(
                    current_sources
                ):
                    continue
                surviving_sources = [
                    item for item in current_sources if item not in affected_cids
                ]
                if surviving_sources:
                    entity["source_evidence_cids"] = surviving_sources
                    entity["updated_at"] = utc_now().isoformat()
                    propagated["trimmed_entities"].append(entity["canonical"])
                else:
                    self.entities.pop(key, None)
                    propagated["removed_entities"].append(entity["canonical"])
            for working_key, surviving in working_trims:
                working = self.working_memory.get(working_key)
                if working is None:
                    continue
                working.evidence_ids = surviving
                trust_tier, capability_tags, sensitivity, access_policy = (
                    self._working_provenance(working)
                )
                working.trust_tier = trust_tier
                working.capability_tags = capability_tags
                working.sensitivity = sensitivity
                working.access_policy = access_policy
            for working_key, _ in working_removals:
                self.working_memory.pop(working_key, None)
            from mnemosyne.erasure_ids import (
                audit_custody_names, redact_source_audit_payload, rekey_audit_custody,
            )
            audit_targets = {identifier for name in (
                "retracted_assertions", "trimmed_assertions", "expired_relations", "trimmed_relations",
                "retracted_preferences", "trimmed_preferences",
                "retracted_observations", "erased_knowledge_pages",
            ) for identifier in propagated[name]}
            # Rows whose working-memory custody names an erased source. Erasing
            # the payload below removes that list, so note them first: a legal
            # hard delete still has to re-key them.
            custody_rows = [
                index for index, record in enumerate(self.audit_log)
                if record.get("tenant_id") == tenant_id and audit_custody_names(record, affected_cids)
            ]
            # Replace, never mutate: exports hand out these record dicts, so an
            # in-place edit would rewrite snapshots taken before this erasure
            # (and survive a source_transaction rollback inside them).
            for index, record in enumerate(self.audit_log):
                # Observation audits carry the subject and topic slugs at the top level.
                if (record.get("tenant_id") == tenant_id and record.get("branch", branch) == branch
                        and record.get("observation_id") in retracted_observations
                        and str(record.get("op", "")).startswith("observation_")):
                    record = {key: value for key, value in record.items() if key not in {"subject", "topic"}}
                    self.audit_log[index] = record
                # An erasure's own record is its custody report (ids, never
                # source text). A forget that spans several branches must not
                # wipe the report it wrote for the previous one.
                if record.get("tenant_id") == tenant_id and record.get("op") != "forget":
                    self.audit_log[index] = {**record, "diff": redact_source_audit_payload(
                        record.get("diff", {}), affected_cids,
                        target_affected=record.get("target_id") in audit_targets, branch=branch,
                    )}
            # Spec §7 privacy invariant 13: a hard delete is unrecoverable, so NO
            # retained record may carry the erased cid — not the deletion_log
            # evidence_cid, not the provenance arrays / standing-cascade refs inside
            # `propagated`, and not the audit row's target_id (all are retained). A
            # plaintext cid (a salted sha256 of the content) would let sha256(guess)
            # confirm the erasure. Build one per-erasure placeholder map (erased
            # source + erased-derived cids) and redact every retained copy; the map
            # is stable within the record (so it stays internally analyzable) yet
            # each token is a discarded-salt HMAC that sha256(guess) can't reproduce.
            # The dict RETURNED to the caller keeps the real cids — only the
            # persisted copies are redacted. tombstone_recompute keeps the real cids
            # (the tombstone row still lives in the ledger as the replay blocklist).
            if mode is ErasureMode.HARD_DELETE_LEGAL:
                placeholder_map = build_erasure_placeholder_map(
                    {cid, *derived_cids}, tenant_id
                )
                stored_propagated = redact_erased_cids(propagated, placeholder_map)
                # A legal hard delete must redact the erased provenance from
                # every retained custody record, including audits emitted
                # before this erasure was requested.
                self.audit_log[:] = [
                    self._redact_working_digests(record, placeholder_map)
                    for record in self.audit_log
                ]
                for index in custody_rows:
                    self.audit_log[index] = rekey_audit_custody(self.audit_log[index], new_id())
                self.deletion_log[:] = [
                    self._redact_working_digests(record, placeholder_map)
                    for record in self.deletion_log
                ]
                self.merge_log[:] = [
                    self._redact_working_digests(record, placeholder_map)
                    for record in self.merge_log
                ]
                deletion_record_cid = erasure_deletion_record_id(
                    cid, tenant_id, ev.user_id
                )
                audit_target_id = placeholder_map[cid]
            else:
                stored_propagated = propagated
                deletion_record_cid = cid
                audit_target_id = cid
            entry = {
                "id": new_id(),
                "tenant_id": tenant_id,
                "evidence_cid": deletion_record_cid,
                "requested_by": requested_by,
                "erasure_mode": mode.value,
                "propagated": stored_propagated,
                "at": utc_now().isoformat(),
            }
            self.deletion_log.append(entry)
            self._audit(
                tenant_id,
                requested_by,
                "forget",
                audit_target_id,
                {
                    **stored_propagated,
                    "erasure_mode": mode.value,
                    "source_type": ev.source_type,
                },
                source=ev.source_type,
                trust_tier=ev.trust_tier,
                capability_tags=ev.capability_tags,
            )
            self._persist()
            return {
                "erased": True,
                "cid": cid,
                "erasure_mode": mode.value,
                "propagated": propagated,
            }

    def export_tenant(self, tenant_id: str, ids: set[str] | None = None) -> dict[str, Any]:
        if ids is not None:
            # Keyed read for get/supersede: the named rows plus the evidence they cite.
            rows = {
                name: [
                    item.to_dict()
                    for item in source
                    if item.tenant_id == tenant_id and item.id in ids
                ]
                for name, source in (
                    ("assertions", self.assertions.of_tenant(tenant_id).values()),
                    ("relations", self.relations.of_tenant(tenant_id).values()),
                    ("preferences", self.preferences.values()),
                )
            }
            wanted = set(ids).union(
                *(row.get("source_evidence_cids") or [] for group in rows.values() for row in group)
            )
            return {
                "tenant_id": tenant_id,
                "evidence": [
                    item.to_dict()
                    for item in self.evidence.of_tenant(tenant_id).values()
                    if item.tenant_id == tenant_id and not item.erased and item.cid in wanted
                ],
                **rows,
            }
        # Branches with a merge audit row for this tenant (or "*"), built once: the merge_log
        # selection below used to rescan the whole audit log for every merge row.
        merge_targets: set[Any] = set()
        merge_targets_exact = True
        for audit in self.audit_log:
            if audit.get("op") == "merge" and audit.get("tenant_id") in {
                tenant_id,
                "*",
            }:
                try:
                    merge_targets.add(audit.get("target_id"))
                except TypeError:
                    merge_targets_exact = False

        def merged_here(item: dict[str, Any]) -> bool:
            source = item.get("from_branch")
            if merge_targets_exact:
                try:
                    return source in merge_targets
                except TypeError:
                    pass
            return any(
                audit.get("op") == "merge"
                and audit.get("target_id") == source
                and audit.get("tenant_id") in {tenant_id, "*"}
                for audit in self.audit_log
            )

        return {
            "tenant_id": tenant_id,
            "evidence": [
                item.to_dict()
                for item in self.evidence.of_tenant(tenant_id).values()
                if item.tenant_id == tenant_id and not item.erased
            ],
            "assertions": [
                item.to_dict()
                for item in self.assertions.of_tenant(tenant_id).values()
                if item.tenant_id == tenant_id
            ],
            "relations": [
                item.to_dict()
                for item in self.relations.of_tenant(tenant_id).values()
                if item.tenant_id == tenant_id
            ],
            "preferences": [
                item.to_dict()
                for item in self.preferences.values()
                if item.tenant_id == tenant_id
            ],
            "calibrations": [
                item.to_dict()
                for item in self.calibrations.values()
                if item.tenant_id == tenant_id
            ],
            "entities": [
                copy.deepcopy(item)
                for item in self.entities.values()
                if item.get("tenant_id") == tenant_id
            ],
            "mental_models": [
                copy_model_json(item)
                for item in self.mental_models.values()
                if item["tenant_id"] == tenant_id
            ],
            "documents": [
                copy.deepcopy(item)
                for item in self.document_records.values()
                if item["tenant_id"] == tenant_id
            ],
            "justifications": [
                item.to_dict()
                for item in self.justifications.values()
                if item.tenant_id == tenant_id
            ],
            "contradictions": [
                item.to_dict()
                for item in self.contradictions.values()
                if item.tenant_id == tenant_id
            ],
            "working_memory": [
                item.to_dict()
                for item in self.working_memory.values()
                if item.tenant_id == tenant_id
            ],
            "observations": [
                copy.deepcopy(item)
                for item in self.observations.values()
                if item.get("tenant_id") == tenant_id
            ],
            "knowledge_pages": [
                copy.deepcopy(item)
                for item in self.knowledge_pages.values()
                if item.get("tenant_id") == tenant_id
            ],
            "audit_log": [
                item for item in self.audit_log if item.get("tenant_id") == tenant_id
            ],
            "deletion_log": [
                item for item in self.deletion_log if item.get("tenant_id") == tenant_id
            ],
            "merge_log": [item for item in self.merge_log if merged_here(item)],
        }

    def branch(
        self,
        name: str,
        frm: str = "main",
        kind: str = "scratch",
        tenant_id: str | None = None,
    ) -> None:
        with self._lock:
            return self._branch_with_documents(name, frm, kind, tenant_id)

    def _branch_with_documents(
        self, name: str, frm: str, kind: str, tenant_id: str | None
    ) -> None:
        with self._lock:
            if name in self.branches and (
                tenant_id is None or tenant_id in self.branches[name].get("tenants", [])
            ):
                return
            document_copies = self._document_branch_copies(frm, name, tenant_id)
        if not document_copies and self._overlay_create(name, frm, kind, tenant_id):
            return
        with self._lock:
            if name in self.branches and tenant_id is None:
                return
            self._require_branch(frm)
            branch_meta = self.branches.setdefault(
                name,
                {
                    "from": frm,
                    "kind": kind,
                    "created_at": utc_now().isoformat(),
                    "tenants": [],
                },
            )
            branch_tenants = set(branch_meta.get("tenants") or [])
            if tenant_id is not None and tenant_id in branch_tenants:
                return
            for ev in list(self.evidence.branch_view(tenant_id, frm).values()):
                if ev.branch == frm and (
                    tenant_id is None or ev.tenant_id == tenant_id
                ):
                    cloned = copy.deepcopy(ev)
                    cloned.branch = name
                    if cloned.cid:
                        self.evidence[
                            self._evidence_key(cloned.tenant_id, name, cloned.cid)
                        ] = cloned
            for assertion in list(self.assertions.branch_view(tenant_id, frm).values()):
                if assertion.branch == frm and (
                    tenant_id is None or assertion.tenant_id == tenant_id
                ):
                    cloned = copy.deepcopy(assertion)
                    cloned.branch = name
                    self.assertions[
                        self._branch_key(cloned.tenant_id, name, cloned.id)
                    ] = cloned
                    self._copy_assertion_embedding(cloned.tenant_id, frm, name, cloned.id)
            for rel in list(self.relations.branch_view(tenant_id, frm).values()):
                if rel.branch == frm and (
                    tenant_id is None or rel.tenant_id == tenant_id
                ):
                    cloned = copy.deepcopy(rel)
                    cloned.branch = name
                    self.relations[
                        self._branch_key(cloned.tenant_id, name, cloned.id)
                    ] = cloned
            self.document_records.update(document_copies)
            if tenant_id is not None:
                branch_meta["tenants"] = sorted(branch_tenants | {tenant_id})
            self._audit(
                tenant_id or "*", "engine", "branch", name, {"from": frm, "kind": kind}
            )
            self._persist()

    def _document_branch_copies(
        self,
        frm: str,
        into: str,
        tenant_id: str | None,
    ) -> dict[tuple[str, str, str, str], dict[str, Any]]:
        copies = {}
        for key, row in self.document_records.items():
            if key[1] != frm or (tenant_id is not None and key[0] != tenant_id):
                continue
            clone = copy.deepcopy(row)
            clone["branch"] = into
            target_key = document_key(
                clone["tenant_id"], clone["owner_id"], clone["document_id"], into
            )
            current = self.document_records.get(target_key)
            if current is not None and not document_records_equivalent(current, clone):
                raise DocumentConflict("divergent document branches cannot be merged")
            copies[target_key] = clone
        return copies

    def merge(
        self, frm: str, into: str = "main", tenant_id: str | None = None
    ) -> MergeReport:
        with self._lock:
            return self._merge_with_documents(frm, into, tenant_id)

    def _merge_with_documents(
        self, frm: str, into: str, tenant_id: str | None
    ) -> MergeReport:
        with self._lock:
            document_copies = self._document_branch_copies(frm, into, tenant_id)
            if document_copies:
                # Materialize overlays only after the no-write preflight. The
                # generic overlay merge knows nothing about document records.
                self._overlay_settle(reset=True)
        overlay = self._overlays.get(frm) if self._overlays else None
        if (
            overlay is not None
            and into == overlay.parent
            and tenant_id in {None, overlay.tenant_id}
        ):
            return self._merge_overlay(frm, into, tenant_id)
        with self._lock:
            self._require_branch(frm)
            self._require_branch(into)
            report = MergeReport(frm, into, 0, 0, 0, 0, [])
            for ev in [
                item
                for item in self.evidence.branch_view(tenant_id, frm).values()
                if item.branch == frm
                and not item.erased
                and (tenant_id is None or item.tenant_id == tenant_id)
            ]:
                if not ev.cid:
                    continue
                target_key = self._evidence_key(ev.tenant_id, into, ev.cid)
                if target_key not in self.evidence:
                    cloned = copy.deepcopy(ev)
                    cloned.branch = into
                    self.evidence[target_key] = cloned
                    report.evidence_added += 1
            source_assertions = [
                item
                for item in self.assertions.branch_view(tenant_id, frm).values()
                if item.branch == frm
                and (tenant_id is None or item.tenant_id == tenant_id)
            ]
            # Phase 1: replay each source assertion, recording its real
            # destination id (identity when preserved, the existing peer's id
            # under semantic absorption). One complete entry per source.
            assertion_id_map: dict[str, str] = {}
            for assertion in source_assertions:
                before_count = len(self.assertions)
                cloned = copy.deepcopy(assertion)
                cloned.branch = into
                stored = self.assertions.get(self._branch_key(assertion.tenant_id, into, assertion.id))
                keep_target_reopen(cloned, stored, self.branches.get(frm, {}).get("created_at"))
                actual_id = self.upsert_assertion(cloned, branch=into, reopen=merge_carries_reopen(cloned, stored))
                assertion_id_map[assertion.id] = actual_id
                if len(self.assertions) > before_count:
                    report.assertions_added += 1
                else:
                    report.assertions_merged += 1
            # Phase 2: repoint any superseded_by chain that still references a
            # source id onto its actual destination id. Runs after the whole map
            # is known so remapping is correct regardless of iteration order.
            for assertion in source_assertions:
                dest = self.assertions.get(
                    self._branch_key(
                        assertion.tenant_id, into, assertion_id_map[assertion.id]
                    )
                )
                if dest is not None and dest.superseded_by in assertion_id_map:
                    dest.superseded_by = assertion_id_map[dest.superseded_by]
            report.assertion_id_map = assertion_id_map
            for rel in [
                item
                for item in self.relations.branch_view(tenant_id, frm).values()
                if item.branch == frm
                and (tenant_id is None or item.tenant_id == tenant_id)
            ]:
                if erased := self._erased_on(rel.tenant_id, into, rel.source_evidence_cids):
                    rel = copy.deepcopy(rel)
                    if strip_erased_relation_sources(rel, erased):
                        continue  # every source it cites is erased on ``into``: nothing of it lands
                peers = [
                    item
                    for item in self.relations.peers(
                        rel.tenant_id, into, rel.source, rel.predicate, rel.target
                    ).values()
                    if item.tenant_id == rel.tenant_id
                    and item.branch == into
                    and item.source == rel.source
                    and item.predicate == rel.predicate
                    and item.target == rel.target
                ]
                winner, redundant = _merge_relation_overlap_component(rel, peers)
                if winner is not None:
                    for peer in redundant:
                        self.relations.pop(
                            self._branch_key(peer.tenant_id, into, peer.id),
                            None,
                        )
                    continue
                cloned = copy.deepcopy(rel)
                cloned.branch = into
                target_key = self._branch_key(cloned.tenant_id, into, cloned.id)
                if target_key in self.relations:
                    cloned.id = new_id()
                    target_key = self._branch_key(cloned.tenant_id, into, cloned.id)
                self.relations[target_key] = cloned
                report.relations_added += 1
            self.document_records.update(document_copies)
            self.merge_log.append(report.to_dict())
            self._audit(tenant_id or "*", "engine", "merge", frm, report.to_dict())
            self._persist()
            return report

    def _copy_assertion_embedding(self, tenant_id: str, parent: str, branch: str, item_id: str) -> None:
        vector = self._item_embeddings.get(("assertion", tenant_id, parent, item_id))
        if vector:
            self._item_embeddings[("assertion", tenant_id, branch, item_id)] = list(vector)
            self._stamp_item_space(("assertion", tenant_id, branch, item_id),
                                   self._item_embedding_spaces.get(("assertion", tenant_id, parent, item_id)))

    def _discard_branch_embeddings(self, branch: str, tenant_id: str | None) -> None:
        for key in list(self._item_embeddings):
            if key[2] == branch and (tenant_id is None or key[1] == tenant_id):
                del self._item_embeddings[key]

    def _discard_branch_derived(self, branch: str, tenant_id: str | None) -> None:
        # Observation and knowledge-page keys are (tenant_id, id, branch).
        for name in ("observations", "knowledge_pages"):
            setattr(self, name, {
                key: row
                for key, row in getattr(self, name).items()
                if key[2] != branch or (tenant_id is not None and key[0] != tenant_id)
            })

    def discard(self, branch: str, tenant_id: str | None = None) -> None:
        if branch == "main":
            raise ValueError("main branch cannot be discarded")
        if self._overlays and branch in self._overlays:
            with self._lock:
                self._discard_overlay(branch, tenant_id)
                self._discard_branch_embeddings(branch, tenant_id)
                self.mental_models = {
                    key: row
                    for key, row in self.mental_models.items()
                    if key[1] != branch
                    or (tenant_id is not None and key[0] != tenant_id)
                }
                self.document_records = {
                    key: row
                    for key, row in self.document_records.items()
                    if key[1] != branch
                    or (tenant_id is not None and key[0] != tenant_id)
                }
                self._discard_branch_derived(branch, tenant_id)
                self._persist()
            return None
        with self._lock:
            self._require_branch(branch)
            self._discard_branch_embeddings(branch, tenant_id)
            discarded_assertion_ids = {
                item.id
                for item in self.assertions.branch_view(tenant_id, branch).values()
                if item.branch == branch
                and (tenant_id is None or item.tenant_id == tenant_id)
            }
            self.mental_models = {
                key: row
                for key, row in self.mental_models.items()
                if key[1] != branch or (tenant_id is not None and key[0] != tenant_id)
            }
            self.document_records = {
                key: row
                for key, row in self.document_records.items()
                if key[1] != branch or (tenant_id is not None and key[0] != tenant_id)
            }
            self._discard_branch_derived(branch, tenant_id)
            # Removing the branch's keys leaves every other item in its place - the same
            # contents and order as rebuilding the dicts without them.
            for store in (self.evidence, self.assertions, self.relations):
                for key in [
                    key
                    for key, item in store.branch_view(tenant_id, branch).items()
                    if item.branch == branch
                    and (tenant_id is None or item.tenant_id == tenant_id)
                ]:
                    del store[key]
            surviving_assertion_ids = {
                item.id
                for item in (
                    self.assertions.values()
                    if tenant_id is None
                    else self.assertions.of_tenant(tenant_id).values()
                )
                if tenant_id is None or item.tenant_id == tenant_id
            }
            orphaned_assertion_ids = discarded_assertion_ids - surviving_assertion_ids
            if orphaned_assertion_ids:
                self.justifications = {
                    key: item
                    for key, item in self.justifications.items()
                    if (tenant_id is not None and item.tenant_id != tenant_id)
                    or (
                        item.assertion_id not in orphaned_assertion_ids
                        and not (set(item.dependency_ids) & orphaned_assertion_ids)
                    )
                }
                self.contradictions = {
                    key: item
                    for key, item in self.contradictions.items()
                    if (tenant_id is not None and item.tenant_id != tenant_id)
                    or (
                        item.a not in orphaned_assertion_ids
                        and item.b not in orphaned_assertion_ids
                    )
                }
            branch_rows_remain = (
                any(
                    store.in_any_branch(branch)
                    for store in (self.evidence, self.assertions, self.relations)
                )
                or any(key[1] == branch for key in self.mental_models)
                or any(key[1] == branch for key in self.document_records)
            )
            if tenant_id is not None and branch_rows_remain:
                branch_meta = self.branches.get(branch)
                if branch_meta:
                    branch_meta["tenants"] = sorted(
                        set(branch_meta.get("tenants") or []) - {tenant_id}
                    )
            else:
                self.branches.pop(branch, None)
            self._audit(tenant_id or "*", "engine", "discard", branch, {})
            self._persist()

    def _candidate_hits(self, filt: dict[str, Any]) -> list[Hit]:
        """Candidate projection with a small cross-call memo.

        The expensive scan (may_read_item + redactions over every evidence /
        assertion / preference row) is cached keyed on (tenant, branch, store
        version, store sizes, policy ceilings, access-context fingerprint), so
        one retrieve()'s vector and lexical channels share ONE scan. Callers
        always receive independent clones (see _clone_candidate_hit) — byte
        parity with an uncached scan is proven in
        tests/test_engine_perf_lanes.py. Kill-switch:
        MNEMOSYNE_CANDIDATE_MEMO=0.
        """
        templates = self._candidate_templates(filt)
        finish = getattr(templates, "finish", None)
        if finish is not None:
            return [finish(_clone_candidate_hit(hit), hit) for hit in templates]
        return [_clone_candidate_hit(hit) for hit in templates]

    def retrieval_channels_fit_one_batch(self, width: int) -> bool:
        """Local CPU channels need no worker handoff for a single candidate batch."""
        return len(self._evidence_items) + len(self._assertion_items) + len(self._relation_items) <= width

    def _candidate_memo_key(self, filt: dict[str, Any]) -> tuple[Any, ...]:
        obs_store = getattr(self, "observations", None)
        kp_store = getattr(self, "knowledge_pages", None)
        return (
            filt.get("tenant_id"),
            filt.get("branch", "main"),
            self._store_version,
            len(self.evidence),
            len(self.assertions),
            len(self.preferences),
            len(obs_store) if obs_store is not None else 0,
            len(kp_store) if kp_store is not None else 0,
            int(self.policy.max_trust_tier),
            int(self.policy.max_sensitivity),
            # Access-context fingerprint: may_read_item / redactions read
            # arbitrary filt keys, so the whole mapping (minus the ranking-only
            # _CANDIDATE_CONTEXT_IGNORED keys) participates. Distinct
            # reprs of equal contexts only cost a miss, never a wrong hit.
            _candidate_context_key(filt),
        )

    def _candidate_templates(self, filt: dict[str, Any]) -> list[Hit]:
        """``_candidate_hits`` without the per-hit clones - the memoized candidates themselves.

        Read-only: a channel that scores every candidate clones (``_clone_candidate_hit``) only
        the hits it keeps, instead of cloning the whole candidate list on every query. The
        hits it returns are exactly the clones ``_candidate_hits`` would have produced.
        """
        if self._overlays:
            overlay = self._overlays.get(filt.get("branch", "main"))
            if overlay is not None:
                templates = self._overlay_candidate_templates(filt, overlay)
                if templates is not None:
                    return templates
        if not _candidate_memo_enabled():
            return self._candidate_hits_uncached(filt)
        key = self._candidate_memo_key(filt)
        now = utc_now()
        cached: list[Hit] | None = None
        tid = threading.get_ident()
        owner_event: threading.Event | None = None
        while True:
            wait_event: threading.Event | None = None
            with self._candidate_memo_lock:
                entry = self._candidate_memo.get(key)
                if entry is not None:
                    deadline, cached = entry
                    if deadline is not None and now >= deadline:
                        # A source or access-policy expiry in scope has passed:
                        # the scan's read decisions changed with NO write, so
                        # the entry is stale despite the unchanged version key.
                        del self._candidate_memo[key]
                        self._candidate_memo_filts.pop(key, None)
                        cached = None
                    else:
                        self._candidate_memo.move_to_end(key)
                        break
                inflight = self._candidate_memo_inflight.get(key)
                if inflight is not None and inflight[1] != tid:
                    wait_event = inflight[0]
                else:
                    if inflight is None:
                        owner_event = threading.Event()
                        self._candidate_memo_inflight[key] = (owner_event, tid)
                    break
            if wait_event is not None:
                wait_event.wait()
                now = utc_now()
        if cached is None:
            try:
                cached = self._candidate_hits_uncached(filt)
                # Cutoff at the pre-scan `now`: an expiry crossing during the scan
                # lands <= a later lookup's clock, forcing a rescan (never a stale
                # serve). Expiries already past never flip back — no deadline.
                deadline = self._candidate_memo_deadline(
                    filt.get("tenant_id"), filt.get("branch", "main"), now
                )
                with self._candidate_memo_lock:
                    self._candidate_memo[key] = (deadline, cached)
                    self._candidate_memo_filts[key] = dict(filt)
                    self._candidate_memo.move_to_end(key)
                    while len(self._candidate_memo) > _CANDIDATE_MEMO_SIZE:
                        evicted, _ = self._candidate_memo.popitem(last=False)
                        self._candidate_memo_filts.pop(evicted, None)
            finally:
                if owner_event is not None:
                    with self._candidate_memo_lock:
                        if self._candidate_memo_inflight.get(key) == (owner_event, tid):
                            del self._candidate_memo_inflight[key]
                    owner_event.set()
        return cached

    def _candidate_memo_deadline(
        self, tenant_id: Any, branch: Any, now: datetime
    ) -> datetime | None:
        """Earliest future expiry across the rows a candidate scan reads.

        Explicit source and policy expiries cause a monotone allow→deny flip,
        so a memoized scan stays valid exactly until
        the first future deadline in scope. Denied-for-other-reasons rows are
        included conservatively: their deadline costs one extra rescan, never a
        wrong cached hit.
        """
        deadline: datetime | None = None
        records = (
            *(
                ev
                for ev in self.evidence.in_branch(tenant_id, branch).values()
                if ev.tenant_id == tenant_id and ev.branch == branch
            ),
            *(
                a
                for a in self.assertions.in_branch(tenant_id, branch).values()
                if a.tenant_id == tenant_id and a.branch == branch
            ),
            *(
                p
                for p in self.preferences.values()
                if p.tenant_id == tenant_id
            ),
        )
        for record in records:
            candidate = evidence_expiry_deadline(
                record.access_policy, getattr(record, "metadata", None)
            )
            if (
                candidate is not None
                and candidate > now
                and (deadline is None or candidate < deadline)
            ):
                deadline = candidate
        for store in (
            getattr(self, "observations", None),
            getattr(self, "knowledge_pages", None),
        ):
            if not store:
                continue
            for (rec_tenant, _, rec_branch), row in store.items():
                if rec_tenant != tenant_id or rec_branch != branch:
                    continue
                candidate = evidence_expiry_deadline(row.get("access_policy"), None)
                if (
                    candidate is not None
                    and candidate > now
                    and (deadline is None or candidate < deadline)
                ):
                    deadline = candidate
        return deadline

    def _candidate_hits_uncached(
        self,
        filt: dict[str, Any],
        *,
        evidence_items: Any = None,
        assertion_items: Any = None,
        include_preferences: bool = True,
        source_custody: dict[tuple[Any, str, int], tuple[Any, bool]] | None = None,
    ) -> list[Hit]:
        """Project the branch's readable rows into candidate hits.

        ``evidence_items``/``assertion_items`` replace the branch's own rows - a thin canary
        projects single rows through this same code (canary_overlay).
        """
        tenant_id = filt.get("tenant_id")
        branch = filt.get("branch", "main")
        include_quarantined = bool(filt.get("include_quarantined", False))
        default_max_trust = (
            int(TrustTier.UNTRUSTED_EXTERNAL)
            if include_quarantined
            else self.policy.max_trust_tier
        )
        max_trust = int(
            filt.get("max_trust_tier", filt.get("min_trust_tier", default_max_trust))
        )
        max_sensitivity = effective_max_sensitivity(filt, self.policy.max_sensitivity)
        hits: list[Hit] = []
        for ev in (
            self.evidence.in_branch(tenant_id, branch).values()
            if evidence_items is None
            else evidence_items
        ):
            if ev.erased or ev.tenant_id != tenant_id or ev.branch != branch:
                continue
            if (filt.get("_exclude_operational_evidence")
                    and ev.source_type in OPERATIONAL_SOURCE_TYPES):
                # Relevance-only pushdown: retain the source in the ledger and
                # oracle so assertions may still prove their custody against it.
                continue
            if not evidence_current_for_context(ev, filt):
                continue
            if ev.trust_tier > max_trust or ev.sensitivity > max_sensitivity:
                continue
            decision = may_read_item(
                item_tenant_id=ev.tenant_id,
                sensitivity=int(ev.sensitivity),
                access_policy=ev.access_policy,
                context=filt,
                policy_max_sensitivity=self.policy.max_sensitivity,
                status="active",
                erased=ev.erased,
            )
            if not decision.allowed:
                continue
            if not include_quarantined and ev.metadata.get("quarantine_reason"):
                continue
            if is_retired_summary_metadata(ev.metadata):
                continue
            if is_textless_media_without_vector(ev.content, ev.modality, ev.metadata):
                continue
            if not derived_evidence_readable(
                self,
                ev,
                tenant_id=tenant_id,
                branch=branch,
                filt=filt,
                policy=self.policy,
            ):
                continue
            text, privacy_metadata = apply_text_redactions(
                evidence_hit_text(ev.content, ev.content_pointer, ev.modality, ev.metadata),
                ev.access_policy,
                decision,
            )
            ev_key = self._evidence_key(ev.tenant_id, ev.branch, ev.cid or "")
            precomputed_anchors: list[str] | None = None
            precomputed_intervals: list[dict[str, str]] | None = None
            if not decision.redacted and ev.source_type not in OPERATIONAL_SOURCE_TYPES:
                anchors_cache = self._temporal_anchors_cache()
                precomputed_anchors = anchors_cache.get(ev_key)
                if precomputed_anchors is None:
                    precomputed_anchors = (
                        extract_write_time_temporal_anchors(
                            text,
                            created_at=anchor_reference_time(ev.created_at, ev.metadata),
                            actor=ev.actor,
                            tz=ev.metadata.get("source_timezone"),
                        )
                        if text
                        else []
                    )
                    anchors_cache[ev_key] = precomputed_anchors
                intervals_cache = self._temporal_intervals_cache()
                precomputed_intervals = intervals_cache.get(ev_key)
                if precomputed_intervals is None:
                    precomputed_intervals = (
                        extract_write_time_temporal_intervals(
                            text,
                            created_at=anchor_reference_time(ev.created_at, ev.metadata),
                            actor=ev.actor,
                            tz=ev.metadata.get("source_timezone"),
                        )
                        if text
                        else []
                    )
                    intervals_cache[ev_key] = precomputed_intervals
            metadata = {
                "actor": ev.actor,
                "source_type": ev.source_type,
                "modality": ev.modality,
                "content_pointer": ev.content_pointer,
                "reality_class": self._classify_evidence_reality(ev),
                "stored_media_embedding": bool(ev.embedding and ev.modality != "text"),
                "embedding_partition": vector_partition_for_item(
                    sensitivity=int(ev.sensitivity),
                    access_policy=ev.access_policy,
                ),
                "privacy": privacy_metadata,
                **writer_metadata(ev.metadata),
                **_candidate_time_metadata(
                    ev.created_at,
                    ev.metadata,
                    redacted=decision.redacted,
                    text=text,
                    actor=ev.actor,
                    source_type=ev.source_type,
                    precomputed_anchors=precomputed_anchors,
                    precomputed_intervals=precomputed_intervals,
                ),
            }
            if isinstance(ev.metadata.get("media_embedding"), dict):
                metadata["media_embedding"] = dict(ev.metadata["media_embedding"])
            metadata.update({key: ev.metadata[key] for key in MEDIA_LINEAGE_KEYS if key in ev.metadata})
            if isinstance(ev.metadata.get("summary"), dict):
                metadata["summary"] = dict(ev.metadata["summary"])
            if isinstance(ev.metadata.get("lifecycle"), dict):
                metadata["lifecycle"] = dict(ev.metadata["lifecycle"])
            copy_confidence_metadata(ev.metadata, metadata)
            if isinstance(ev.metadata.get("earned_autonomy"), dict):
                metadata["earned_autonomy"] = dict(ev.metadata["earned_autonomy"])
            if "birth_groundedness" in ev.metadata:
                metadata["birth_groundedness"] = ev.metadata["birth_groundedness"]
            if "document_id" in ev.metadata:
                metadata["document_id"] = ev.metadata["document_id"]
            hits.append(
                Hit(
                    id=ev.cid or "",
                    kind="evidence",
                    tenant_id=ev.tenant_id,
                    branch=ev.branch,
                    text=text,
                    score=0.0,
                    channel="candidate",
                    provenance=[ev.cid] if ev.cid else [],
                    trust_tier=ev.trust_tier,
                    sensitivity=ev.sensitivity,
                    metadata=metadata,
                )
            )
        if filt.get("query_mode") == "passages":

            return [hit for hit in hits if is_passage(hit)]
        # Consolidation interns a batch's source list across many projections.
        # Validate each actual list once per scan, retaining it to avoid id reuse.
        # This cache never survives a scan, so ACL expiry and writes still use
        # the candidate memo's existing invalidation and expiry deadlines.
        if source_custody is None:
            source_custody = {}

        def readable_sources(cids: Any) -> bool:
            if type(cids) is CidList:
                key: Any = (tenant_id, branch, id(cids))
                cached = source_custody.get(key)
                if cached is not None and cached[0] is cids:
                    return cached[1]
            elif isinstance(cids, (list, tuple)):
                try:
                    key = (tenant_id, branch, tuple(cids))
                except TypeError:
                    key = (tenant_id, branch, id(cids))
                cached = source_custody.get(key)
                if cached is not None and (cached[0] is cids or cached[0] == cids):
                    return cached[1]
            else:
                key = (tenant_id, branch, id(cids))
                cached = source_custody.get(key)
                if cached is not None and cached[0] is cids:
                    return cached[1]
            allowed = projection_sources_readable(
                self,
                cids,
                tenant_id=tenant_id,
                branch=branch,
                filt=filt,
                policy=self.policy,
            )
            source_custody[key] = (cids, allowed)
            return allowed

        for assertion in (
            self.assertions.in_branch(tenant_id, branch).values()
            if assertion_items is None
            else assertion_items
        ):
            if assertion.tenant_id != tenant_id or assertion.branch != branch:
                continue
            if assertion.status not in {"active", "contested"}:
                continue
            if (
                assertion.trust_tier > max_trust
                or assertion.sensitivity > max_sensitivity
            ):
                continue
            if not readable_sources(assertion.source_evidence_cids):
                continue
            decision = may_read_item(
                item_tenant_id=assertion.tenant_id,
                sensitivity=int(assertion.sensitivity),
                access_policy=assertion.access_policy,
                context=filt,
                policy_max_sensitivity=self.policy.max_sensitivity,
                status=assertion.status,
                erased=False,
            )
            if not decision.allowed:
                continue
            text, privacy_metadata = apply_statement_redactions(
                subject=assertion.subject,
                predicate=assertion.predicate,
                object_value=assertion.object,
                access_policy=assertion.access_policy,
                decision=decision,
            )
            reality_monitoring = self._projection_reality_monitoring_from_calibration(
                assertion.calibration
            )
            hits.append(
                Hit(
                    id=assertion.id,
                    kind="assertion",
                    tenant_id=assertion.tenant_id,
                    branch=assertion.branch,
                    text=text,
                    score=0.0,
                    channel="candidate",
                    provenance=_shared_or_copy(assertion.source_evidence_cids),
                    trust_tier=assertion.trust_tier,
                    sensitivity=assertion.sensitivity,
                    metadata={
                        "status": assertion.status,
                        "confidence": assertion.confidence,
                        # A derived record may cite no evidence at all; its own
                        # time is what dates the hit.
                        "created_at": iso_utc(assertion.transaction_time),
                        "reality_class": reality_monitoring["reality_class"],
                        "reality_monitoring": reality_monitoring,
                        **assertion_epistemic_metadata(assertion.scope, assertion.calibration),
                        "last_accessed": assertion.last_accessed.isoformat()
                        if assertion.last_accessed
                        else None,
                        "access_count": assertion.access_count,
                        "privacy": privacy_metadata,
                    },
                )
            )
        if include_preferences:
            from mnemosyne.consolidation import _allowed_owner_ids

            pref_readers = _allowed_owner_ids(str(filt.get("user_id") or ""))
        for pref in self.preferences.values() if include_preferences else ():
            if pref.tenant_id != tenant_id or pref.status != "active":
                continue
            if pref.user_id and pref.user_id not in pref_readers:
                continue  # a preference is one person's standing directive, not tenant knowledge
            if not readable_sources(pref.source_evidence_cids):
                continue
            decision = may_read_item(
                item_tenant_id=pref.tenant_id,
                sensitivity=0,
                access_policy=pref.access_policy,
                context=filt,
                policy_max_sensitivity=self.policy.max_sensitivity,
                status=pref.status,
                erased=False,
            )
            if not decision.allowed:
                continue
            text, privacy_metadata = apply_text_redactions(
                pref.statement, pref.access_policy, decision
            )
            hits.append(
                Hit(
                    id=pref.id,
                    kind="preference",
                    tenant_id=pref.tenant_id,
                    branch=branch,
                    text=text,
                    score=0.0,
                    channel="candidate",
                    provenance=list(pref.source_evidence_cids),
                    trust_tier=0 if pref.explicit else 3,
                    sensitivity=0,
                    metadata={
                        "category": pref.category,
                        "explicit": pref.explicit,
                        "created_at": iso_utc(pref.valid_from),
                        "privacy": privacy_metadata,
                    },
                )
            )
        if bool(filt.get("include_synthesized", False)):
            obs_store = getattr(self, "observations", None) or {}
            for (obs_tenant, obs_id, obs_branch), obs_row in obs_store.items():
                if obs_tenant != tenant_id or obs_branch != branch:
                    continue
                status = str(obs_row.get("status", "active"))
                if status != "active":
                    continue
                obs_trust = int(obs_row.get("trust_tier", 0) or 0)
                obs_sens = int(obs_row.get("sensitivity", 0) or 0)
                if obs_trust > max_trust or obs_sens > max_sensitivity:
                    continue
                obs_cids = list(obs_row.get("source_evidence_cids") or [])
                if not readable_sources(obs_cids):
                    continue
                obs_policy = obs_row.get("access_policy")
                decision = may_read_item(
                    item_tenant_id=obs_tenant,
                    sensitivity=obs_sens,
                    access_policy=obs_policy,
                    context=filt,
                    policy_max_sensitivity=self.policy.max_sensitivity,
                    status=status,
                    erased=False,
                )
                if not decision.allowed:
                    continue
                raw_text = str(
                    obs_row.get("content")
                    or f"{obs_row.get('subject', '')} {obs_row.get('topic', '')}".strip()
                )
                text, privacy_metadata = apply_text_redactions(
                    raw_text, obs_policy, decision
                )
                hits.append(
                    Hit(
                        id=str(obs_row.get("observation_id") or obs_id),
                        kind="observation",
                        tenant_id=obs_tenant,
                        branch=obs_branch,
                        text=text,
                        score=0.0,
                        channel="candidate",
                        provenance=obs_cids,
                        trust_tier=obs_trust,
                        sensitivity=obs_sens,
                        metadata={
                            "subject": str(obs_row.get("subject") or ""),
                            "topic": str(obs_row.get("topic") or ""),
                            "status": status,
                            "standing": float(obs_row.get("standing", 0.51) or 0.51),
                            "salience": float(obs_row.get("salience", 0.5) or 0.5),
                            "memory_type": "observation",
                            "contradiction_history": list(
                                obs_row.get("contradiction_history") or []
                            ),
                            "created_at": str(obs_row.get("created_at") or ""),
                            "updated_at": str(obs_row.get("updated_at") or ""),
                            "embedding_partition": vector_partition_for_item(
                                sensitivity=obs_sens,
                                access_policy=obs_policy,
                                status=status,
                            ),
                            "privacy": privacy_metadata,
                        },
                    )
                )
            kp_store = getattr(self, "knowledge_pages", None) or {}
            for (kp_tenant, kp_id, kp_branch), kp_row in kp_store.items():
                if kp_tenant != tenant_id or kp_branch != branch:
                    continue
                if not page_visible_to(kp_row.get("user_id"), filt.get("user_id")):
                    continue  # another owner's page, as knowledge_page_get reads it
                status = str(kp_row.get("status", "active"))
                if status != "active":
                    continue
                kp_trust = int(kp_row.get("trust_tier", 0) or 0)
                kp_sens = int(kp_row.get("sensitivity", 0) or 0)
                if kp_trust > max_trust or kp_sens > max_sensitivity:
                    continue
                kp_cids = list(kp_row.get("source_evidence_cids") or [])
                if not readable_sources(kp_cids):
                    continue
                kp_policy = kp_row.get("access_policy")
                decision = may_read_item(
                    item_tenant_id=kp_tenant,
                    sensitivity=kp_sens,
                    access_policy=kp_policy,
                    context=filt,
                    policy_max_sensitivity=self.policy.max_sensitivity,
                    status=status,
                    erased=False,
                )
                if not decision.allowed:
                    continue
                title = str(kp_row.get("title") or "")
                body = str(kp_row.get("content_markdown") or "")
                raw_text = f"{title}\n{body}".strip() if title and body else (title or body)
                text, privacy_metadata = apply_text_redactions(
                    raw_text, kp_policy, decision
                )
                hits.append(
                    Hit(
                        id=str(kp_row.get("page_id") or kp_id),
                        kind="knowledge_page",
                        tenant_id=kp_tenant,
                        branch=kp_branch,
                        text=text,
                        score=0.0,
                        channel="candidate",
                        provenance=kp_cids,
                        trust_tier=kp_trust,
                        sensitivity=kp_sens,
                        metadata={
                            "page_id": str(kp_row.get("page_id") or kp_id),
                            "path": str(kp_row.get("path") or ""),
                            "title": title,
                            "version": int(kp_row.get("version", 1) or 1),
                            "status": status,
                            "memory_type": "knowledge_page",
                            "tags": list(kp_row.get("tags") or []),
                            "created_at": str(kp_row.get("created_at") or ""),
                            "updated_at": str(kp_row.get("updated_at") or ""),
                            "embedding_partition": vector_partition_for_item(
                                sensitivity=kp_sens,
                                access_policy=kp_policy,
                                status=status,
                            ),
                            "privacy": privacy_metadata,
                        },
                    )
                )
        return hits

    def _embedding_for_hit(
        self,
        hit: Hit,
        filt: dict[str, Any] | None = None,
        *,
        allow_fallback: bool = True,
    ) -> list[float] | None:
        stored = self._stored_embedding_for_hit(hit, filt)
        if stored is not None:
            return stored
        if not allow_fallback or not self.adapters.embed_missing_on_read:
            return None
        partition = str(
            hit.metadata.get("embedding_partition") or VECTOR_PARTITION_PUBLIC
        )
        if partition == "none":
            return None
        hit.metadata["stored_embedding_used"] = False
        if partition != VECTOR_PARTITION_PUBLIC:
            # Private text never enters the provider's shared caches (Postgres parity).
            return _embed_text_for_partition(self.adapters.embedding, hit.text, partition)
        return self._embed_text(hit.text)

    def _embeddings_for_hits(
        self, hits: Sequence[Hit], filt: dict[str, Any] | None = None
    ) -> list[list[float] | None]:
        """``_embedding_for_hit`` for each hit, with every on-read miss embedded in one batch."""
        vectors = [self._stored_embedding_for_hit(hit, filt) for hit in hits]
        if not self.adapters.embed_missing_on_read:
            return vectors
        missing: list[tuple[int, str, str]] = []
        for index, (hit, vec) in enumerate(zip(hits, vectors)):
            partition = str(hit.metadata.get("embedding_partition") or VECTOR_PARTITION_PUBLIC)
            if vec is None and partition != "none":
                hit.metadata["stored_embedding_used"] = False
                missing.append((index, hit.text, partition))
        embedded = embed_missing(self.adapters.embedding, [(text, part) for _, text, part in missing])
        for (index, _, _), vec in zip(missing, embedded, strict=True):
            vectors[index] = vec
        return vectors

    def _stored_embedding_for_hit(
        self, hit: Hit, filt: dict[str, Any] | None = None
    ) -> list[float] | None:
        """The evidence row's own stored embedding when policy allows using it, else None."""
        stored = self._stored_embedding_value(hit, filt)
        if stored is not None:
            hit.metadata["stored_embedding_used"] = True
        return stored

    def _stored_embedding_value(
        self, hit: Hit, filt: dict[str, Any] | None = None
    ) -> list[float] | None:
        """``_stored_embedding_for_hit`` without writing ``stored_embedding_used`` into the hit."""
        if not self.adapters.reuse_stored_embeddings:
            return None
        embedder = self.adapters.embedding
        if hit.kind == "evidence":
            ev = self._evidence_row(hit.tenant_id, hit.branch, hit.id)
            if ev and ev.embedding and evidence_current_for_context(ev, filt):
                decision = may_read_item(
                    item_tenant_id=ev.tenant_id,
                    sensitivity=int(ev.sensitivity),
                    access_policy=ev.access_policy,
                    context=filt,
                    policy_max_sensitivity=self.policy.max_sensitivity,
                    status="active",
                    erased=ev.erased,
                )
                if may_use_stored_embedding(
                    decision=decision,
                    sensitivity=int(ev.sensitivity),
                    access_policy=ev.access_policy,
                    embedding_partition=ev.metadata.get("embedding_partition"),
                ):
                    if (
                        type(embedder) is HashingEmbeddingProvider
                        and len(ev.embedding) != embedder.dims
                        and not ev.metadata.get("media_embedding")
                    ):
                        # A text vector hashed at another width cannot be compared; re-hash the text instead.
                        return None
                    if not stored_vector_in_space(ev.metadata.get("embedding_space"), embedding_space_id(embedder)):
                        return None  # another model's vector space: score the text instead
                    return ev.embedding
            return None
        item_embs = getattr(self, "_item_embeddings", None)
        if hit.kind == "assertion":
            vec = (
                item_embs.get(("assertion", hit.tenant_id, hit.branch, hit.id))
                if item_embs
                else None
            )
            if not vec:
                return None
            assertion = self.assertions.get(
                self._branch_key(hit.tenant_id, hit.branch, hit.id)
            )
            if assertion is None or assertion.status not in {"active", "contested"}:
                return None
            decision = may_read_item(
                item_tenant_id=assertion.tenant_id,
                sensitivity=int(assertion.sensitivity),
                access_policy=assertion.access_policy,
                context=filt,
                policy_max_sensitivity=self.policy.max_sensitivity,
                status=assertion.status,
                erased=False,
            )
            if not may_use_stored_embedding(
                decision=decision,
                sensitivity=int(assertion.sensitivity),
                access_policy=assertion.access_policy,
            ):
                return None
            if type(embedder) is HashingEmbeddingProvider and len(vec) != embedder.dims:
                return None
            if not self._item_vector_in_space(hit, embedder):
                return None
            return vec
        if hit.kind == "preference":
            vec = (
                item_embs.get(("preference", hit.tenant_id, "*", hit.id))
                if item_embs
                else None
            )
            if not vec:
                return None
            pref = self.preferences.get(hit.id)
            if pref is None or pref.tenant_id != hit.tenant_id or pref.status != "active":
                return None
            decision = may_read_item(
                item_tenant_id=pref.tenant_id,
                sensitivity=0,
                access_policy=pref.access_policy,
                context=filt,
                policy_max_sensitivity=self.policy.max_sensitivity,
                status=pref.status,
                erased=False,
            )
            if not may_use_stored_embedding(
                decision=decision,
                sensitivity=0,
                access_policy=pref.access_policy,
            ):
                return None
            if type(embedder) is HashingEmbeddingProvider and len(vec) != embedder.dims:
                return None
            if not self._item_vector_in_space(hit, embedder):
                return None
            return vec
        if hit.kind == "observation":
            vec = (
                item_embs.get(("observation", hit.tenant_id, hit.branch, hit.id))
                if item_embs
                else None
            )
            if not vec:
                return None
            obs = (getattr(self, "observations", None) or {}).get(
                (hit.tenant_id, hit.id, hit.branch)
            )
            if obs is None or str(obs.get("status", "active")) != "active":
                return None
            obs_sens = int(obs.get("sensitivity", 0) or 0)
            obs_policy = obs.get("access_policy")
            decision = may_read_item(
                item_tenant_id=hit.tenant_id,
                sensitivity=obs_sens,
                access_policy=obs_policy,
                context=filt,
                policy_max_sensitivity=self.policy.max_sensitivity,
                status="active",
                erased=False,
            )
            if not may_use_stored_embedding(
                decision=decision,
                sensitivity=obs_sens,
                access_policy=obs_policy,
            ):
                return None
            if type(embedder) is HashingEmbeddingProvider and len(vec) != embedder.dims:
                return None
            if not self._item_vector_in_space(hit, embedder):
                return None
            return vec
        if hit.kind == "knowledge_page":
            kp = (getattr(self, "knowledge_pages", None) or {}).get(
                (hit.tenant_id, hit.id, hit.branch)
            )
            if kp is None or str(kp.get("status", "active")) != "active":
                return None
            vec = (
                item_embs.get(("knowledge_page", hit.tenant_id, hit.branch, hit.id))
                if item_embs
                else None
            )
            if not vec:
                maint = kp.get("maintenance")
                if isinstance(maint, dict) and isinstance(maint.get("embedding"), list) and maint["embedding"]:
                    vec = maint["embedding"]
            if not vec:
                return None
            kp_sens = int(kp.get("sensitivity", 0) or 0)
            kp_policy = kp.get("access_policy")
            decision = may_read_item(
                item_tenant_id=hit.tenant_id,
                sensitivity=kp_sens,
                access_policy=kp_policy,
                context=filt,
                policy_max_sensitivity=self.policy.max_sensitivity,
                status="active",
                erased=False,
            )
            if not may_use_stored_embedding(
                decision=decision,
                sensitivity=kp_sens,
                access_policy=kp_policy,
            ):
                return None
            if type(embedder) is HashingEmbeddingProvider and len(vec) != embedder.dims:
                return None
            if not self._item_vector_in_space(hit, embedder):
                return None
            return vec
        return None

    def stored_embedding_dims(self) -> int | None:
        """Most common width of the stored text vectors (media vectors excluded); None when none are stored."""
        from collections import Counter

        widths = Counter(
            len(ev.embedding)
            for ev in self.evidence.values()
            if ev.embedding and not ev.metadata.get("media_embedding")
        )
        return widths.most_common(1)[0][0] if widths else None

    def _embed_text(self, text: str) -> list[float]:
        return self.adapters.embedding.embed(text)

    def _mmr(
        self,
        query: str,
        hits: list[Hit],
        k: int,
        filt: dict[str, Any] | None = None,
    ) -> list[Hit]:
        # Embedding sourcing stays security-gated via _embedding_for_hit
        # (deliberately divergent from PostgresEngine, spec §4.0).
        return mmr_select(
            hits,
            k,
            query_vec=embed_query(self.adapters.embedding, query),
            embed_hit=lambda hit: self._embedding_for_hit(
                hit, filt, allow_fallback=True
            ),
            mmr_lambda=self.policy.mmr_lambda,
            # The built-in hashing embedder is pure and _embedding_for_hit only re-writes the
            # same stored_embedding_used flag, so each hit may be embedded once (exact).
            embed_once=type(self.adapters.embedding) is HashingEmbeddingProvider,
        )

    @staticmethod
    def _metadata_source_cids(metadata: dict[str, Any]) -> set[str]:
        return metadata_source_cids(metadata)

    def _derived_evidence_cids_forget(
        self, tenant_id: str, branch: str, cid: str
    ) -> list[str]:
        candidates = [
            (item.cid, item.metadata)
            for item in self.evidence.in_branch(tenant_id, branch).values()
            if item.tenant_id == tenant_id
            and item.branch == branch
            and not item.erased
            and item.cid
        ]
        erased, _ = derived_evidence_forget_plan(cid, candidates, legal_blind=True)
        return erased

    def _derived_evidence_forget_plan(
        self,
        tenant_id: str,
        branch: str,
        cid: str,
    ) -> tuple[list[str], dict[str, dict[str, Any]]]:
        candidates: list[tuple[str, dict[str, Any]]] = []
        source_types: dict[str, str] = {}
        for item in self.evidence.in_branch(tenant_id, branch).values():
            if (
                item.tenant_id != tenant_id
                or item.branch != branch
                or item.erased
                or not item.cid
            ):
                continue
            candidates.append((item.cid, item.metadata))
            source_types[item.cid] = item.source_type
        return derived_evidence_forget_plan(
            cid, candidates, legal_blind=False, source_types=source_types
        )

    @staticmethod
    def _trim_metadata_source_cids(
        metadata: dict[str, Any],
        affected_cids: set[str],
        *,
        source_type: str = "",
    ) -> dict[str, Any]:
        return trim_metadata_source_cids(
            metadata, affected_cids, source_type=source_type
        )

    @staticmethod
    def _valid_at(
        valid_from: datetime, valid_to: datetime | None, moment: datetime
    ) -> bool:
        start = (
            valid_from.astimezone(UTC)
            if valid_from.tzinfo
            else valid_from.replace(tzinfo=UTC)
        )
        end = valid_to.astimezone(UTC) if valid_to and valid_to.tzinfo else valid_to
        if end and end.tzinfo is None:
            end = end.replace(tzinfo=UTC)
        return start <= moment and (end is None or moment < end)

    def _require_branch(self, branch: str) -> None:
        if branch not in self.branches:
            raise ValueError(f"unknown branch: {branch}")

    def _export_branches(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for name, meta in self.branches.items():
            tenants = {
                item.tenant_id
                for store in (self.evidence, self.assertions, self.relations)
                for item in store.in_any_branch(name).values()
                if item.branch == name
            }
            tenants.update(meta.get("tenants") or [])
            tenants.update(
                row["tenant_id"]
                for row in self.mental_models.values()
                if row["branch"] == name
            )
            tenants.update(
                row["tenant_id"]
                for row in self.document_records.values()
                if row["branch"] == name
            )
            if not tenants:
                tenants = {None}
            for tenant in sorted(tenants, key=lambda item: item or ""):
                rows.append(
                    {
                        "tenant_id": tenant,
                        "name": name,
                        "from_branch": meta.get("from"),
                        "kind": meta.get("kind"),
                        "head": None,
                        "created_at": meta.get("created_at"),
                    }
                )
        return rows

    def export_all(self) -> dict[str, Any]:
        tenant_ids: set[str] = set()
        for collection in (
            self.evidence.values(),
            self.assertions.values(),
            self.relations.values(),
            self.preferences.values(),
            self.justifications.values(),
            self.contradictions.values(),
            self.calibrations.values(),
        ):
            for item in collection:
                tenant_id = getattr(item, "tenant_id", None)
                if tenant_id and tenant_id != "*":
                    tenant_ids.add(tenant_id)
        for item in self.entities.values():
            tenant_id = item.get("tenant_id")
            if tenant_id and tenant_id != "*":
                tenant_ids.add(tenant_id)
        tenant_ids.update(item["tenant_id"] for item in self.mental_models.values())
        tenant_ids.update(item["tenant_id"] for item in self.document_records.values())
        for item in (*self.audit_log, *self.deletion_log, *self.merge_log):
            tenant_id = item.get("tenant_id") if isinstance(item, dict) else None
            if tenant_id and tenant_id != "*":
                tenant_ids.add(tenant_id)
        for meta in self.branches.values():
            for tenant_id in meta.get("tenants") or []:
                if tenant_id and tenant_id != "*":
                    tenant_ids.add(tenant_id)
        tenant_exports = [
            self.export_tenant(tenant_id) for tenant_id in sorted(tenant_ids)
        ]
        return {
            "policy": self.policy.to_dict(),
            "branches": self._export_branches(),
            "evidence": [
                item for exported in tenant_exports for item in exported["evidence"]
            ],
            "assertions": [
                item for exported in tenant_exports for item in exported["assertions"]
            ],
            "relations": [
                item for exported in tenant_exports for item in exported["relations"]
            ],
            "preferences": [
                item for exported in tenant_exports for item in exported["preferences"]
            ],
            "justifications": [
                item
                for exported in tenant_exports
                for item in exported["justifications"]
            ],
            "contradictions": [
                item
                for exported in tenant_exports
                for item in exported["contradictions"]
            ],
            "calibrations": [
                item for exported in tenant_exports for item in exported["calibrations"]
            ],
            "entities": [
                item for exported in tenant_exports for item in exported["entities"]
            ],
            "mental_models": [
                item
                for exported in tenant_exports
                for item in exported["mental_models"]
            ],
            "documents": [
                item for exported in tenant_exports for item in exported["documents"]
            ],
            "audit_log": [
                item for exported in tenant_exports for item in exported["audit_log"]
            ],
            "deletion_log": [
                item for exported in tenant_exports for item in exported["deletion_log"]
            ],
            "merge_log": self.merge_log,
            "tenants": tenant_exports,
            "working_memory": [
                item
                for tenant_export in tenant_exports
                for item in tenant_export["working_memory"]
            ],
            "observations": [
                item
                for tenant_export in tenant_exports
                for item in tenant_export.get("observations", [])
            ],
            "knowledge_pages": [
                item
                for tenant_export in tenant_exports
                for item in tenant_export.get("knowledge_pages", [])
            ],
        }

"""Local Mnemosyne engine implementation."""

from __future__ import annotations

import copy
import heapq
from bisect import bisect_left, bisect_right, insort
from itertools import chain, islice
from operator import attrgetter, itemgetter
import json
import os
import secrets
import threading
import weakref
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from functools import cached_property
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import fields as dataclass_fields
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple, Protocol, Sequence, runtime_checkable

from mnemosyne import text as text_kernels
from mnemosyne.assertion_semantics import (
    assertion_predicate_key,
)
from mnemosyne.access_policy import (
    PRINCIPAL_KEYS,
    allowed_owner_ids,
    apply_statement_redactions,
    apply_text_redactions,
    evidence_expiry_deadline,
    may_read_item,
    validate_access_policy,
    valid_citations,
)
from mnemosyne.calibration import (
    CalibrationSet,
    IsotonicCalibrator,
    copy_confidence_metadata,
)
from mnemosyne._temporal_anchors import (
    anchor_reference_time,
    extract_write_time_dates,
    lexical_index_text_for_hit,
    normalize_temporal_anchors,
    normalize_temporal_intervals,
    valid_source_timezone,
)
from mnemosyne.branch_index import (
    BranchIndexedStore, branch_rows, change_scope, contradiction_group, indexed,
    merge_payload, merge_receipts, preference_group, restore_branch_scopes, scope_of,
)
from mnemosyne.canary_overlay import CanaryOverlayMixin
from mnemosyne.cid_lists import (
    CidList,
    JSON_SCALARS,
    SharedMap,
    bump_evidence_epoch,
    evidence_caching_safe,
    evidence_epoch,
    visibility_epoch,
    intern_cids,
    shared_map,
    shared_or_copy,
)
from mnemosyne.ids import erased_replay_cid, new_id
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
    ASSERTION_TIMES as _ASSERTION_TIMES,
    Assertion,
    Contradiction,
    Evidence,
    Hit,
    Justification,
    MergeReport,
    OPERATIONAL_SOURCE_TYPES,
    PERSONAL_SOURCE_TYPES,
    Preference,
    RELATION_HISTORY,
    Relation,
    RetrievalResult,
    dt_to_json,
    iso_utc,
    parse_dt,
    snapshot_value,
    utc_now,
    is_passage,
)
from mnemosyne.observations import (
    Observation,
)
from mnemosyne.knowledge_pages import (
    KnowledgePage,
    KnowledgePageConflict,
)
from mnemosyne.passages import SEGMENT_MIN_CHARS, text_sha
from mnemosyne.policy import OperatingPolicy
from mnemosyne.privacy import ErasureMode
from mnemosyne.retrieval import (
    DENSE_BACKGROUND_ROWS,
    embedding_space_id,
    is_hashing_embedding_provider,
    stored_vector_stale,
    dense_background,
    _native_evidence_reader,
    _spans_calendar_period,
    derived_evidence_readable,
    projection_sources_readable,
    is_derived_evidence,
    EmbeddingScope,
    source_embedding_partition,
    HashingEmbeddingProvider,
    LocalSimilarityReranker,
    RetrievalAdapters,
    embed_query,
    is_retired_summary_metadata,
    scored_channel_for_hit,
)
from mnemosyne.security import trust_weight as trust_weight
from mnemosyne.erasure_ids import erasure_tombstone_hash
from mnemosyne.text import SparseCosine, cosine
from mnemosyne._file_lock import FileStamp, file_stamp as _file_stamp, process_shared_file_lock, publish_locked_text
from mnemosyne._engine_common import (
    DenseSegment,
    GraphWindow,
    audit_record,
    corroboration_rejection,
    source_vote,
    independent_source_key_from_evidence,
    EvidenceReview,
    search_limits,
    assertion_vector_partition,
    hold_assertion_closure,
    remap_assertion_links,
    replay_assertions,
    metadata_field_values,
    metadata_update,
    MEDIA_LINEAGE_KEYS,
    RoutePlan as RoutePlan,
    _EngineCommonMixin,
    clone_record, RECORD_FIELDS,
    apply_preference_replay, prepare_write, preference_audit, check_preference_owner, preference_vector_current,
    RelationGraph,
    retrieval_access_refs,
    embedding_key,
    stored_embedding_from_record,
    next_access_lifecycle,
    assertion_epistemic_metadata,
    dense_segment_metadata,
    evidence_hit_text,
    is_textless_media_without_vector,
    register_entity_transition,
    reinstate_after_erasure,
    relation_closed_with,
    route as route,
    superseded_relations,
    upsert_assertion_transition,
    writer_metadata,
)
from mnemosyne._engine_custody import (
    EmbeddingTargets,
    _EngineCustodyMixin,
    ProjectionEmbedding,
    _EvidenceVectors,
    projection_record,
    check_embedding_policy as check_embedding_policy,
    ErasureLog,
    prepare_evidence_erasure,
    projection_impact,
    erase_manual_knowledge_pages,
    direct_citations,
    erase_observation_for_sources,
    remaining_snapshots,
    erased_metadata,
    format_unembedded_target as format_unembedded_target,
    merge_relation_overlap_component as _merge_relation_overlap_component_impl,
    metadata_source_cids,
    prepare_page_write,
    synthesized_candidate,
    observation_changes,
    revise_observation,
    privacy_backfill_access_policy as _privacy_backfill_access_policy,  # noqa: F401
    privacy_backfill_controls as _privacy_backfill_controls,  # noqa: F401
    privacy_backfill_metadata as _privacy_backfill_metadata,  # noqa: F401
    sources_allow_embedding as sources_allow_embedding,
    trim_metadata_source_cids as trim_metadata_source_cids,
)
from mnemosyne._engine_prospective import (
    INTENTION_SOURCE_FIELDS,
    IntentionChange,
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
    canonicalize_intention as canonicalize_intention,
    evaluate_due_intentions_core,
    intention_audit_context,
    intention_audit_diff as intention_audit_diff,
    intention_fire_receipt_id as intention_fire_receipt_id,
    intention_revision as intention_revision,
    validate_intention_dependencies,
    validate_intention_evaluation_inputs,
    validate_intention_idempotency_key as validate_intention_idempotency_key,
    intention_provenance,
    validate_intention_retry,
)
from mnemosyne._engine_working_memory import (
    _WORKING_MEMORY_KINDS as _WORKING_MEMORY_KINDS,
    PINNED_WORKING_KINDS as PINNED_WORKING_KINDS,
    WorkingItemExists,
    WorkingMemoryItem as WorkingMemoryItem,
    normalize_working_json as _normalize_json_value,  # noqa: F401
    select_working_items as select_working_items,
    WORKING_SOURCE_FIELDS,
    WorkingReader,
    WorkingSources,
    working_datetime,
    working_receipt,
    working_replacements,
    working_touch,
    working_touch_receipt,
)


def _evidence_dates(ev: Evidence, text: str | None = None) -> tuple[list[str], list[dict[str, str]]]:
    """Authoritative source dates, shared by write-time indexes and legacy rows."""
    if ev.erased or ev.source_type in OPERATIONAL_SOURCE_TYPES:
        return [], []
    return extract_write_time_dates(
        ev.content if text is None else text,
        created_at=anchor_reference_time(ev.created_at, ev.metadata),
        actor=ev.actor,
        tz=ev.metadata.get("source_timezone"),
    )


_HIT_FIELDS = {"cid", "tenant_id", "branch", "actor", "source_type", "sensitivity", "trust_tier", "created_at"}


def _hit_annotations(source: dict[str, Any], privacy: dict[str, Any]) -> dict[str, Any] | None:
    """Annotations can repeat withheld text. A withheld citation cannot identify a hit."""
    if not privacy["redacted"]:
        return source
    if not _HIT_FIELDS.isdisjoint(privacy.get("redact_fields", ())):
        return None
    return {"summary": {"redacted": True}} if source.get("summary") else {}


def _copy_evidence_metadata(source: Mapping[str, Any], target: dict[str, Any]) -> None:
    for key in ("summary", "lifecycle", "earned_autonomy"):
        if isinstance(value := source.get(key), dict):
            target[key] = dict(value)
    copy_confidence_metadata(source, target)
    for key in ("birth_groundedness", "document_id"):
        if key in source:
            target[key] = source[key]


_EVENT_BOUNDARIES = frozenset(("event_start", "event_end", "occurred_start", "occurred_end"))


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
    said_at = created_at if redacted or not metadata else anchor_reference_time(created_at, metadata)
    if said_at is not created_at and (mentioned := canonical(said_at)) is not None:
        result["mentioned_at"] = mentioned
    source_tz = metadata.get("source_timezone")
    if source_tz is not None and valid_source_timezone(source_tz) is None:
        source_tz = None
    if source_type not in OPERATIONAL_SOURCE_TYPES:
        if redacted:
            precomputed_anchors = precomputed_intervals = None
        anchors, intervals = [], []
        if text and (precomputed_anchors is None or precomputed_intervals is None):
            anchors, intervals = extract_write_time_dates(
                text, created_at=said_at, actor=actor, tz=source_tz,
                days=precomputed_anchors is None, periods=precomputed_intervals is None,
            )
        if precomputed_anchors:
            anchors = normalize_temporal_anchors(precomputed_anchors)
        if precomputed_intervals:
            intervals = normalize_temporal_intervals(precomputed_intervals)
        if intervals:
            result["temporal_intervals"] = intervals
        if anchors:
            result["temporal_anchors"] = anchors
            if source_tz is not None:
                # Lets read-time anchor re-extraction use the writer's calendar day.
                result["_candidate_source_timezone"] = source_tz
    if not redacted and not _EVENT_BOUNDARIES.isdisjoint(metadata):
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


class _GraphSources:
    """One graph search can share a summary's custody check across its edges.

    A source can expire between graph construction and hit selection. Track
    deadlines on the entire ancestry and never reuse time-dependent results.
    """

    def __init__(self, engine):
        self.read = engine._get_evidence_readonly
        self.rows = {}
        self.timed = False

    def get_evidence(self, tenant_id, cid, branch):
        row = self.read(tenant_id, cid, branch)
        if row is not None and _policy_expires(row.access_policy, row.metadata):
            self.timed = True
        return row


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


# Branch resolution is already in each graph key. Neither authority check
# depends on the ranking budget, local clock labels or working-memory route.
_SECURITY_CONTEXT_IGNORED = _CANDIDATE_CONTEXT_IGNORED | {"branch"}


def _access_context_key(context: Mapping[str, Any] | None) -> str | None:
    """A stable key for the access context, or None when it cannot be keyed exactly."""
    if not context:
        return ""
    # Principal checks compare strings. JSON can collapse different Python
    # identities (e.g. tuples and lists) or escape two code units as one.
    if any(type(k) is not str for k in context) or any(
        type(context.get(k)) not in (str, int, float, bool, type(None))
        for k in PRINCIPAL_KEYS
    ):
        return None
    try:
        return json.dumps(
            {k: v for k, v in context.items() if k not in _SECURITY_CONTEXT_IGNORED},
            sort_keys=True, ensure_ascii=False,
        )
    except (TypeError, ValueError):
        return None


def _policy_expires(access_policy: Any, metadata: Any = None) -> bool:
    """Whether a source's readability can depend on an explicit expiry."""
    return evidence_expiry_deadline(access_policy, metadata) is not None


# Memos keyed by a set of CIDs hold large keys and results: keep few (a batch shares one set).
_SET_MEMO_SIZE = 64
# Rows in a consolidation batch often differ only in source order. Share
# equal sets without keeping documents or their ids alive after the last row.
_INTERNED_SETS = weakref.WeakValueDictionary()
_SORTED_MEMBERS = weakref.WeakValueDictionary()


def _member_set(values: Any) -> frozenset[Any]:
    if type(values) is not CidList:
        return frozenset(values)
    if values._members is None:
        members = frozenset(values)
        key = hash(members)
        shared = _INTERNED_SETS.get(key)
        if shared != members:
            _INTERNED_SETS[key] = shared = members
        values._members = shared
    return values._members


def _source_set(values: Any) -> frozenset[str]:
    if type(values) is CidList and values._plain_cids():
        return _member_set(values)
    return frozenset(str(cid) for cid in values if cid)


def _union_sorted_sources(left: Any, right: Any) -> list[Any]:
    """Reuse sorted unions while their rows are live. The cache owns neither operand."""
    pair = type(left) is CidList and type(right) is CidList
    if pair:
        if left._unions is None:
            left._unions = {}
        prior = left._unions.get(id(right))
        if prior and prior[0]() is right and (result := prior[1]()) is not None:
            return result

    a, b = _member_set(left), _member_set(right)
    members = a if a is b else a | b
    key = hash(members)
    result = _SORTED_MEMBERS.get(key)
    if result is None or _member_set(result) != members:
        result = intern_cids(sorted(members))
        _SORTED_MEMBERS[key] = result
    if pair:
        if len(left._unions) >= _SET_MEMO_SIZE:
            left._unions.clear()
        left._unions[id(right)] = weakref.ref(right), weakref.ref(result)
    return result


def _row_snapshot(item: Any, times: tuple[str, ...] | None = None) -> dict[str, Any]:
    """``item.to_dict()`` with the same content, keeping shared lists and maps shared.

    ``to_dict`` is ``dataclasses.asdict`` - a deep copy that also copies a row's shared source
    list and per-source map into private ones. A deep copy of the plain row returns those
    read-only shared objects themselves, so audit snapshots of thousands of rows that cite the
    same thousands of sources hold (and store) one list.
    """
    return copy.deepcopy(_store_row(item, times))


# ---------------------------------------------------------------- compact store encoding

_SHARED_VALUES_KEY = "shared_values"
# Only these collections use reference encoding. Every other key belongs to
# plain JSON, even when a user supplies a dictionary that looks like a marker.
_SHARED_SECTIONS = ("evidence", "assertions", "relations", "entities", "audit_log", "deletion_log", "merge_log")
#: Bump when a persisted row field, policy field or top-level store key is added,
#: renamed or removed; a store with a higher format is refused, never partly read.
#: 2: OperatingPolicy gained learning_ratified_proposals, host_injection_byte_budget,
#: workspace_mismatch_factor, relative_score_cutoff, currency_stale_after_days and
#: learning_retention_days. Older stores read with their defaults.
#: 3: Checkpoint model_source_revision, keep each tenant's fork metadata
#: and identify merge owners. Earlier readers cannot enforce those boundaries.
STORE_FORMAT_VERSION = 3
_SHARED_CIDS_REF = "$mnemosyne:shared_cids"
_SHARED_MAP_REF = "$mnemosyne:shared_map"
#: Wrapper for a user value that would otherwise read back as a reference (see encode).
_SHARED_ESCAPE = "$mnemosyne:literal"
_SHARED_MARKERS = frozenset({_SHARED_CIDS_REF, _SHARED_MAP_REF, _SHARED_ESCAPE})
# Only shared values at least this large are written by reference; smaller ones stay inline.
_SHARED_VALUE_MIN = 16
_EVIDENCE_TIMES = ("created_at", "retired_at")
_RELATION_TIMES = ("valid_from", "valid_to")
_SOURCE_FIELDS = {
    "evidence": RECORD_FIELDS[Evidence], "assertions": RECORD_FIELDS[Assertion],
    "relations": RECORD_FIELDS[Relation], "preferences": RECORD_FIELDS[Preference],
}


def _store_row(item: Evidence | Assertion | Relation | Preference,
               times: tuple[str, ...] | None = None) -> dict[str, Any]:
    """Render timestamps as in to_dict, without duplicating already-owned SQL or shared store values."""
    if times is None:
        if isinstance(item, Evidence):
            times = _EVIDENCE_TIMES
        elif isinstance(item, Assertion):
            times = _ASSERTION_TIMES
        else:
            times = _RELATION_TIMES
    names = RECORD_FIELDS.get(type(item))
    if names is None:
        names = tuple(field.name for field in dataclass_fields(item))
    row = {name: getattr(item, name) for name in names}
    if isinstance(item, Relation):
        return item._encode(row)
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
            encoded = {key: item if type(item) in JSON_SCALARS else self.encode(item) for key, item in value.items()}
            if len(encoded) == 1 and next(iter(encoded)) in _SHARED_MARKERS:
                # Metadata and access policies are user-controlled, so a row may legitimately
                # hold a one-key dict named exactly like a reference. Wrapped here, it decodes
                # back to itself instead of being read as a reference into the shared table.
                return {_SHARED_ESCAPE: encoded}
            return encoded
        if isinstance(value, (list, tuple)):
            return [item if type(item) in JSON_SCALARS else self.encode(item) for item in value]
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
    """Restore shared values in freshly parsed JSON. Only encoded sections reach this function."""
    lists = _expand_shared_cids(shared.get("cid_lists") or [])
    maps = [shared_map(values) for values in shared.get("maps") or []]

    def decode(value, literal=False):
        if type(value) is dict:
            if len(value) == 1 and not literal:
                if _SHARED_ESCAPE in value:
                    # The wrapped key is user data. Its children can still be encoded.
                    return decode(value[_SHARED_ESCAPE], literal=True)
                index = value.get(_SHARED_CIDS_REF)
                if type(index) is int and 0 <= index < len(lists):
                    return lists[index]
                index = value.get(_SHARED_MAP_REF)
                if type(index) is int and 0 <= index < len(maps):
                    return maps[index]
                # Old stores and invalid reference indices stay ordinary data.
            items = value.items()
        elif type(value) is list:
            items = enumerate(value)
        else:
            return value
        for key, child in items:
            if type(child) in (dict, list):
                value[key] = decode(child)
        return value

    return decode(data)


def _encode_local_store(data):
    """Encode a newly assembled store without modifying the source records."""
    data["format_version"] = STORE_FORMAT_VERSION
    encoder = _SharedValueEncoder()
    for name in _SHARED_SECTIONS:
        if name in data:
            data[name] = encoder.encode(data[name])
    if encoder.lists or encoder.maps:
        data[_SHARED_VALUES_KEY] = {"cid_lists": encoder.lists, "maps": encoder.maps}
    return data


def _decode_local_store(payload: str, path, error=RuntimeError):
    data = json.loads(payload)
    found = data.pop("format_version", 0)
    if type(found) is not int or found > STORE_FORMAT_VERSION:
        raise error(
            f"local memory store {path} was written by a newer Mnemosyne "
            f"(format {found!r} > {STORE_FORMAT_VERSION}); upgrade or restore a backup"
        )
    shared = data.pop(_SHARED_VALUES_KEY, None)
    # A marker starts with a dollar sign, which JSON can also write as a
    # Unicode escape. Even without a shared table, literals need unwrapping.
    if shared or r"\u0024" in payload or ("$" in payload and (_SHARED_ESCAPE in payload or r"\u" in payload)):
        del payload
        encoded = {key: data[key] for key in _SHARED_SECTIONS if key in data}
        data.update(_decode_shared_values(encoded, shared if isinstance(shared, dict) else {}))
    return data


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


def prepare_relation(relation: Relation, branch: str) -> Relation:
    item = prepare_write(relation, "relation", branch)
    if item.status not in ("active", "superseded", "retracted"):
        raise ValueError("invalid relation status")
    return item


def strip_erased_relation_sources(incoming: Relation, erased: Collection[str], stored: Relation | None = None) -> bool:
    """Drop the cids ``incoming`` cites from evidence tombstoned on the target branch, as forget would have.

    Every relation write (``stored``: the row it replaces) and every merge (no ``stored``) calls this on all
    three engines. With no live source left, or when ``stored`` is already forget's tombstone (an erasure is
    final), ``incoming`` becomes that tombstone; returns whether it did.
    """
    # A legacy writer replaying the public fields must not undo a withdrawal.
    if stored is not None:
        for name, default in RELATION_HISTORY.items():
            if getattr(incoming, name) == default:
                setattr(incoming, name, getattr(stored, name))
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


def _check_knowledge_source_scan(collection: str, limit: int, entity_bearing: bool, citing: str | None,
                                 user_id: str | None, predicate: str | None) -> None:
    if (collection not in _SOURCE_FIELDS or not 1 <= limit <= 4096
            or (collection != "assertions" and (entity_bearing or predicate is not None))
            or (citing is not None and collection not in {"assertions", "relations"})
            or (user_id is not None and collection == "relations")):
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
        *, owner_id: str | None = None,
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
        self, tenant_id: str, branch: str = "main", *, owner_id: str | None = None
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


class _DocumentIds(dict[str, int]):
    """Add a posting on the first occurrence, even midway through a projection."""

    def __init__(self, native, texts, counts):
        self.counts = counts
        if counts or not hasattr(native, "from_ascii"):
            self.index = native()
            return

        bulk = getattr(native, "from_projected", None)

        def documents():
            # Distinct originals can fold to identical ASCII tokens.
            for text in dict.fromkeys(texts):
                projected = text_kernels._ascii_or_unicode(text)
                if not projected.isascii():
                    if bulk is None:  # Older wheels append these rows in __missing__.
                        continue
                    projected = text_kernels._bm25_doc_stats.__wrapped__(projected, folded=True)
                self[text] = len(self)
                yield projected

        self.index = (bulk or native.from_ascii)(documents(), text_kernels._bm25_stem)

    def __missing__(self, text):
        counts, length = self.counts.get(text) or text_kernels._bm25_doc_stats.__wrapped__(text)
        self[text] = row = self.index.append(counts, length)
        return row


class _LexicalStats:
    """Scalar readers own term maps. Native readers share one posting per distinct text."""

    index = None

    def __init__(self):
        self.counts = {}
        self.ids = {}
        self.lock = threading.Lock()

    def __len__(self):
        return len(self.counts) + len(self.ids)

    def project(self, texts, native):
        with self.lock:
            if self.index is None:
                self.ids = _DocumentIds(native, texts, self.counts)
                self.index = self.ids.index
                # Concurrent scalar readers can finish in the old map.
                self.counts = {}
            rows = list(map(self.ids.__getitem__, texts))
            self.ids.counts = self.counts
            return self.index, self.index.project(rows)


class _QuantizedRows(NamedTuple):
    adapters: RetrievalAdapters
    space: str
    index: Any
    stored: bytes
    background: list[tuple[str, Sequence[float]]]

    def search(self, query, templates, k, mode, segments):
        matches = self.index.search(query, k=k, mode=mode)
        if segments:
            # A weaker parent can reach the cutoff via a passage. Keep its
            # original position and storage flag, even outside the first k.
            positions = templates.evidence_positions
            width = len(str(len(templates)))
            extra = {str(positions[cid]).zfill(width) for _, _, cid in segments if cid in positions}
            extra.difference_update(key for key, _ in matches)
            if extra:
                matches.extend(self.index.search(query, len(extra), allowed_ids=extra, mode="exact"))
            matches.sort(key=itemgetter(0))
        for key, score in matches:
            i = int(key)
            yield score, templates[i], bool(self.stored[i])


class _TrialHashes(NamedTuple):
    """Only the evidence precedes the trial's mutable assertions and preferences."""

    evidence: Any
    trial: Any
    offset: int

    def top_k(self, query, k):
        # Stable merge keeps evidence first on a tie, as in a full scan.
        rest = ((i + self.offset, score) for i, score in self.trial.top_k(query, k))
        return islice(heapq.merge(self.evidence.top_k(query, k), rest, key=itemgetter(1), reverse=True), k)


class _ScanRows(list[Hit]):
    """Read-only after projection. Keep indices scoped to this exact sequence of rows."""

    unresolved_sources = False

    quantized: _QuantizedRows | None = None

    def clone(self, template: Hit) -> Hit:
        hit = _clone_candidate_hit(template)
        finish = getattr(self, "finish", None)
        return finish(hit, template) if finish else hit

    def index_vectors(self, adapters, space, dims, stored, vectors) -> _QuantizedRows | None:
        from mnemosyne.quantized_vectors import QuantizedVectorIndex

        positions = [i for i, v in enumerate(vectors) if v is not None]
        if len(positions) < 64 or any(len(vectors[i]) != dims for i in positions):
            return None
        # QuantizedVectorIndex resolves ties by string ID. Encode scan order.
        width = len(str(len(self)))
        index = QuantizedVectorIndex.from_vectors([str(i).zfill(width) for i in positions], [vectors[i] for i in positions])
        background = heapq.nsmallest(DENSE_BACKGROUND_ROWS, (
            (self[i].id, vectors[i]) for i in positions if self[i].kind == "evidence"
        ), key=itemgetter(0))
        projection = _QuantizedRows(adapters, space, index, bytes(map(bool, stored)), background)
        self.quantized = projection
        return projection

    def __init__(self, rows: Iterable[Hit] = ()) -> None:
        super().__init__(rows)
        # A list address may be reused after eviction or expiry. An opaque token
        # stays unique as long as any packed result refers to it, without pinning rows.
        self.index_token = object()
        self._avgdl: float | None = None
        self._bm25_index: Any = None
        self.hashing_index: tuple[int, bool, Any] | None = None

    # Full projections and append patches put all evidence first.
    @cached_property
    def evidence_count(self) -> int:
        return sum(row.kind == "evidence" for row in self)

    @cached_property
    def evidence_positions(self) -> dict[str, int]:
        return {self[i].id: i for i in range(self.evidence_count)}

    @cached_property
    def assertion_positions(self) -> dict[str, int]:
        return {self[i].id: i for i in range(self.evidence_count, len(self)) if self[i].kind == "assertion"}

    @cached_property
    def projection_positions(self) -> list[int]:
        return [i for i in range(self.evidence_count, len(self))
                if self[i].kind in {"assertion", "preference"} and self[i].provenance]

    @cached_property
    def lexical_texts(self) -> list[str]:
        return [lexical_index_text_for_hit(row) for row in self]

    @cached_property
    def _first_person(self):
        from mnemosyne._personal_lookup import candidates

        return [i for i, _ in candidates(self)]

    @cached_property
    def _passage_inputs(self):
        from mnemosyne.passages import _passage_inputs

        return _passage_inputs(self)

    def with_evidence(self, extra: Sequence[Hit], *, reuse_hashes: bool) -> _ScanRows:
        """Splice newly projected evidence ahead of assertions, preserving active readers."""
        combined = _ScanRows(self)
        at = self.evidence_count
        combined[at:at] = extra
        combined.evidence_count = at + len(extra)
        if "evidence_positions" in vars(self):
            combined.evidence_positions = self.evidence_positions.copy()
            combined.evidence_positions.update((hit.id, i) for i, hit in enumerate(extra, at))
        if "_first_person" in vars(self):
            from mnemosyne._personal_lookup import candidates

            combined._first_person = self._first_person + [i for i, _ in candidates(extra, at)]
            if positions := getattr(self, "_owner_rows", None):
                combined._owner_rows = positions.copy()
        if "lexical_texts" in vars(self):
            combined.lexical_texts = self.lexical_texts.copy()
            combined.lexical_texts[at:at] = [lexical_index_text_for_hit(hit) for hit in extra]
        if "_passage_inputs" in vars(self):
            from mnemosyne.passages import _passage_inputs

            combined._passage_inputs = _passage_inputs(extra, self._passage_inputs, at)
        if reuse_hashes and self.hashing_index is not None:
            dims, reuse, index = self.hashing_index
            if hasattr(index, "inserted"):
                delta = text_kernels.hashing_index_rows(extra, dims)
                combined.hashing_index = dims, reuse, index.inserted(at, delta)
        return combined

    def lexical_hits(
        self, query: str, k: int, stats: _LexicalStats,
        narrow: Callable[[], set[str] | None] | None = None,
    ) -> list[Hit]:
        finish = getattr(self, "finish", None)
        native = getattr(text_kernels.NATIVE, "NativeBM25Index", None)
        if native and k >= 0 and (len(self) >= 128 or stats.index is not None):
            if self._bm25_index is None:
                self._bm25_index = stats.project(self.lexical_texts, native)
            index, view = self._bm25_index
            top = index.top_k(view, text_kernels.bm25_query_terms(query), min(k, len(self)))
            return _ranked_template_hits(((s, self[i], None) for i, s in top), None, finish)
        # Only the scalar fallback benefits from a second candidate index.
        allowed = narrow() if narrow is not None else None
        counts = stats.counts
        cache = counts if stats.index is None else {}
        rows = self
        texts = self.lexical_texts
        if allowed is not None:
            # FTS5 narrows ASCII evidence only. Use the complete readable
            # corpus for BM25 length normalization and document frequency.
            if self._avgdl is None:
                self._avgdl = text_kernels.bm25_corpus_avg_doc_len(texts, stats_cache=cache)
            rows, texts = [], []
            for row, text in zip(self, self.lexical_texts, strict=True):
                if row.kind != "evidence" or row.id in allowed or not row.text.isascii():
                    rows.append(row)
                    texts.append(text)
        scores = text_kernels.bm25_lexical_scan(
            query, texts, corpus_size=len(self), avg_doc_len=self._avgdl, stats_cache=cache,
        )
        ranked = ((score, hit, None) for hit, score in zip(rows, scores, strict=True) if score > 0)
        return _ranked_template_hits(ranked, k, finish)


class _CandidateTemplates(_ScanRows):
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
    return hit.with_metadata(snapshot_value(hit.metadata, export=False))


def _best_segments(query_vec, groups):
    """One best positive span per authorized parent, in scan order."""
    native = text_kernels.NATIVE
    packed = getattr(native, "packed_segment_maxima", None)
    if packed and isinstance(groups[0][1][0][3], memoryview):
        # Each SQLite view spans exactly one immutable little-endian f64 buffer.
        scores = packed(query_vec, [[r[3].obj for r in rows] for _, rows in groups])
        return {id(h): (match[1], h, rows[match[0]])
                for (h, rows), match in zip(groups, scores, strict=True) if match is not None}

    dims = len(query_vec)
    spans = [(h, row) for h, rows in groups for row in rows if len(row[3]) == dims]
    vectors = [row[3] for _, row in spans]
    if native is None:
        scores = (cosine(query_vec, v) for v in vectors)
    elif vectors and isinstance(vectors[0], memoryview):
        import struct

        scores = native.dense_scan_packed(
            struct.pack(f"<{dims}d", *query_vec), b"".join(vectors), dims, b"\x01" * len(vectors)
        )
    else:
        scores = native.dense_scan(query_vec, vectors)
    best = {}
    for (hit, row), score in zip(spans, scores, strict=True):
        key = id(hit)
        if score > best.get(key, (0.0,))[0]:
            best[key] = score, hit, row
    return best


def _score_vectors(query, templates, vectors, stored, background):
    """Rank positive rows, retaining even nonpositive evidence for the query's score distribution."""
    native = text_kernels.NATIVE
    scores = (native.dense_scan(query, vectors) if native is not None
              else (cosine(query, v) if v is not None else None for v in vectors))
    for template, score, used in zip(templates, scores, stored, strict=True):
        if score is None:
            continue
        if background is not None and template.kind == "evidence":
            background.append((template.id, score))
        if score > 0:
            yield score, template, used


def _boost_segment_scores(rows, remaining):
    """Existing parents win ties against segment-only rows, both in original order."""
    for score, template, stored in rows:
        if match := remaining.pop(id(template), None):
            score = max(score, match[0])
        yield score, template, stored
    for score, template, _ in remaining.values():
        yield score, template, True


def _ranked_template_hits(
    rows: Iterable[tuple[float, Hit, bool | None]], k: int | None,
    finish: Callable[[Hit, Hit], Hit] | None, *, segments=None, quantized=None,
) -> list[Hit]:
    """Detach just the winners. A missing storage flag denotes a lexical score."""
    if segments:
        # Both lookups refer to the same live templates for this scan.
        segment_only = segments.copy()
        rows = _boost_segment_scores(rows, segment_only)
    if k is not None:
        if k < 0:  # Preserve the local API's negative slice semantics.
            rows = sorted(rows, key=itemgetter(0), reverse=True)[:k]
        else:
            rows = heapq.nlargest(k, rows, key=itemgetter(0))
    hits = []
    for score, template, stored in rows:
        hit = _clone_candidate_hit(template)
        if finish is not None:
            hit = finish(hit, template)
        hit.score = score
        channel = "lexical"
        if stored is not None:
            hit.metadata["stored_embedding_used"] = stored
            channel = "dense_hash"
            if segments and (match := segments.get(id(template))):
                value, _, (index, start, end, _) = match
                hit.metadata["dense_segment"] = dense_segment_metadata(index, start, end, value)
            if not segments or id(template) not in segment_only:
                if stored and hit.metadata.get("stored_media_embedding"):
                    channel = "dense_media"
                if quantized:
                    hit.metadata["quantized_prefilter"] = quantized
        hit.channel = scored_channel_for_hit(kind=hit.kind, base_channel=channel)
        hits.append(hit)
    return hits


def _refresh_access_templates(
    templates: _ScanRows, evidence: dict[str, Evidence], assertions: dict[str, Assertion]
) -> _ScanRows:
    """Copy only changed templates. Other readers may still hold the originals."""
    if not evidence and not assertions:
        return templates
    # Lifecycle stamps change neither row order, indexed text nor vector positions.
    updated = _ScanRows(templates)
    vars(updated).update(vars(templates))
    for cid, item in evidence.items():
        i = updated.evidence_positions.get(cid)
        # Initial projection withholds all lifecycle fields on a redacted hit.
        # A later access must not copy private annotations back from storage.
        if i is not None and templates[i].metadata.get("privacy", {}).get("redacted") is False:
            clone = updated[i] = _clone_candidate_hit(templates[i])
            lifecycle = item.metadata.get("lifecycle")
            if isinstance(lifecycle, dict):
                clone.metadata["lifecycle"] = dict(lifecycle)
            else:
                clone.metadata.pop("lifecycle", None)
    for aid, assertion in assertions.items():
        i = updated.assertion_positions.get(aid)
        if i is not None:
            clone = updated[i] = _clone_candidate_hit(templates[i])
            stamp = assertion.last_accessed
            clone.metadata.update(last_accessed=stamp.isoformat() if stamp else None, access_count=assertion.access_count)
    return updated


def _shallow_record[T](row: T) -> T:
    """Shallow copy before replacing whole fields, bypassing tracked row mutation hooks."""
    cls = type(row)
    names = RECORD_FIELDS.get(cls)
    if names is None:
        return copy.copy(row)
    result = cls.__new__(cls)
    for name in names:
        object.__setattr__(result, name, getattr(row, name))
    return result


def _set_entry(records, key, value):
    if value is None:
        records.pop(key, None)
    else:
        records[key] = value


class _RowEdits:
    """Undo replacements and whole-field changes to rows held by callers."""

    def __init__(self):
        self.changes = []

    def remember(self, records, key, *, mutable=False):
        previous = records[key] if isinstance(records, list) else records.get(key)
        self.changes.append((records, key, _shallow_record(previous) if mutable else previous))

    def __call__(self, records, key, value):
        self.remember(records, key)
        _set_entry(records, key, value)

    def watch(self, row):
        self.changes.append((None, row, _shallow_record(row)))
        return row

    def rollback(self):
        for records, key, previous in reversed(self.changes):
            if records is not None:
                _set_entry(records, key, previous)
            else:
                for field in dataclass_fields(previous):
                    object.__setattr__(key, field.name, getattr(previous, field.name))


class LocalMemoryEngine(_EngineCommonMixin, _EngineCustodyMixin, CanaryOverlayMixin):
    """A deterministic local engine that implements the blueprint contract.

    It is intentionally dependency-light so the regression suite can run
    anywhere. Production storage is represented by sql/schema.sql; this local
    engine preserves the same invariants and API surface for development,
    counterfactual replay, and single-user operation.
    """

    _disk_stamp: FileStamp | None = None  # of the store file this engine last loaded or wrote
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
        self._corroboration_memo: dict[tuple[Any, ...], tuple[int, dict]] = {}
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
        self._projection_order: dict[str, dict[tuple[str, str], list[tuple]]] = {}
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
        self.audit_log: list[dict[str, Any]] = []
        self.deletion_log: list[dict[str, Any]] = []
        self.merge_log: list[dict[str, Any]] = []
        # Every memory write invalidates candidate scans, including in-memory
        # writes. Standalone authorization and read receipts have no source changes.
        self._store_version = 0
        self._append_window = (0, 0)
        self._source_change_revision = 0
        self._source_change_events: list[tuple[int, str, str, str, str]] = []
        # BM25 doc stats keyed by index text (a pure function of it): no global
        # LRU cliff. Erasure drops it; other writes bound its stale keys.
        self._bm25_stats_cache = _LexicalStats()
        self._bm25_stats_stale = 0
        self._source_change_epoch = evidence_epoch()
        self._retrieval_result_cache_nonce = secrets.token_hex(16)
        # Entries carry the earliest future source or access-policy expiry:
        # the scan is time-dependent, so a cached result is only
        # valid until that first allow→deny flip (None = no pending flip).
        self._candidate_memo: OrderedDict[
            tuple[Any, ...], tuple[datetime | None, _ScanRows]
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
        self._discard_search_caches()

    def _discard_search_caches(self) -> None:
        """Forget derived rows on revocation, rollback and checkpoint replacement."""
        self._passage_bm25_index = None
        self._projection_order.clear()
        self._result_policy_deadline = None
        self._graph_ppr_auth_memo.clear()
        with self._candidate_memo_lock:
            self._candidate_memo = OrderedDict()
            self._candidate_memo_filts.clear()
            self._append_window = (0, 0)
        self._overlay_projection.clear()
        self._relation_security_memo.clear()
        self._relation_verdict_memo.clear()
        self._security_row_memo.clear()
        self._corroboration_memo.clear()
        self._projection_memo.clear()
        self._bm25_stats_cache, self._bm25_stats_stale = _LexicalStats(), 0
        self._retrieval_result_cache_nonce = secrets.token_hex(16)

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

    def _review_evidence(self, tenant_id, review: EvidenceReview):
        with self._lock:
            rows = self.evidence.select(tenant_id, review.branch).values()
            fields = review.fields
            for ev in rows:
                if (ev.erased and not review.tombstones) or (review.cid is not None and ev.cid != review.cid):
                    continue
                row = {name: getattr(ev, name) for name in fields}
                if "created_at" in row:
                    row["created_at"] = dt_to_json(ev.created_at)
                yield row

    def main_evidence(self, tenant_id: str) -> list[Evidence]:
        with self._lock:
            return [
                clone_record(ev)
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

    def _read_version(self):
        # Direct edits to the public mappings do not call _persist. Keep this
        # local so loading an unrelated SQL snapshot cannot evict warm results.
        ev, facts, edges = self._evidence_items, self._assertion_items, self._relation_items
        edits = visibility_epoch(), ev.revision, facts.revision, edges.revision, len(edges)
        return self._store_version, edits, len(ev), len(facts)

    def _retrieval_result_cache_token(
        self, tenant_id: str, branch: str, effective_filter: dict[str, Any]
    ) -> tuple[Any, ...] | None:
        return (
            "local",
            self._retrieval_result_cache_nonce,
            tenant_id,
            branch,
            self._read_version(),
            effective_filter.get("_retrieval_deep", False),
            self._retrieval_policy_deadline_token(tenant_id, branch),
        )

    def _record_source_change(self, change: tuple[str, str, str, str] | bool) -> None:
        self._source_change_revision += 1
        # shortcut: every change counts as one stale BM25 text, so the dict is rebuilt
        # once per max(1024, size/8) writes; count real text removals if that shows up.
        self._bm25_stats_stale += 1
        if self._bm25_stats_stale > max(1024, len(self._bm25_stats_cache) // 8):
            self._bm25_stats_cache, self._bm25_stats_stale = _LexicalStats(), 0
        if change is True:
            # Unknown/bulk writes and erasures invalidate every cached raw row.
            # Discard identifiers from old events on this reset as well.
            self._source_change_events = [(self._source_change_revision, "*", "*", "*", "*")]
        else:
            self._source_change_events.append((self._source_change_revision, *change))
            if len(self._source_change_events) > 4096:
                self._source_change_events = [(self._source_change_revision, "*", "*", "*", "*")]
        self._source_change_epoch = evidence_epoch()

    def _mental_model_marker(self, tenant_id: str, branch: str) -> tuple[int, int]:
        return self._store_version, len(self.audit_log)

    def mental_model_source_revision(self, tenant_id: str) -> int:
        with self._lock:
            if self._source_change_epoch != evidence_epoch():
                self._record_source_change(True)
            return self._source_change_revision

    def list_branches(self, tenant_id: str) -> list[str]:
        with self._lock:
            return sorted(name for name in self.branches if self._branch_visible(name, tenant_id))

    def _gate_branches(self, tenant, name):
        with self._lock:
            names = self.branches if name is None else (name,)
            return {key: scope_of(self.branches[key], tenant) for key in names if self._branch_visible(key, tenant)}

    def mental_model_source_changes(self, tenant_id: str, branch: str, after: int) -> list[tuple[str, str, str]]:
        with self._lock:
            events = self._source_change_events
            start = bisect_right(events, after, key=itemgetter(0))
            return list(dict.fromkeys(
                (collection, row_branch, item_id)
                for _, tenant, collection, row_branch, item_id in (events[start:] if start else events)
                if tenant in (tenant_id, "*") and row_branch in (branch, "*")
            ))

    def _retrieval_policy_deadline_token(
        self, tenant_id: str, branch: str
    ) -> str | None:
        """Invalidate result caches when a source ACL expires without a write.

        Reuse the earliest deadline until a mutation, scope change, or expiry;
        repeated cache hits do not rescan the evidence collection.
        """
        now = utc_now()
        key = (tenant_id, branch, self._read_version())
        memo = getattr(self, "_result_policy_deadline", None)
        if memo is not None and memo[0] == key and (memo[1] is None or now < memo[1]):
            deadline = memo[1]
        else:
            deadline = self._candidate_memo_deadline(tenant_id, branch, now)
            self._result_policy_deadline = (key, deadline)
        return deadline.isoformat() if deadline is not None else None

    @staticmethod
    def _branch_key(tenant_id: str, branch: str, item_id: str) -> str:
        # Only the first two components need escaping. The store persists the original
        # fields separately and rebuilds these keys on load.
        tenant_id = tenant_id.replace("%", "%25").replace(":", "%3A")
        branch = branch.replace("%", "%25").replace(":", "%3A")
        return f"{tenant_id}:{branch}:{item_id}"

    @staticmethod
    def _evidence_key(tenant_id: str, branch: str, cid: str) -> str:
        return LocalMemoryEngine._branch_key(tenant_id, branch, cid)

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
        batch_ids: set[str] | None = None,
    ) -> bool:
        record = audit_record(tenant_id, actor, op, target_id, diff, source, trust_tier,
                              capability_tags, event_id, occurred_at or utc_now())
        if event_id is not None:
            if batch_ids is None:
                if any(row.get("id") == event_id for row in self.audit_log):
                    return False
            elif event_id in batch_ids:
                return False
            else:
                batch_ids.add(event_id)
        self.audit_log.append(record)
        return True

    def _receipt_ids(self) -> set[str]:
        """Snapshot content-addressed receipts under the lock for a multi-row write.

        UUIDs on ordinary audit events cannot collide with a SHA-256 receipt.
        Never retain this set across transactions, erasure or a rollback.
        """
        return {key for row in self.audit_log if isinstance(key := row.get("id"), str) and len(key) == 64}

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
        with self._lock, self._memory_write():
            self._audit(
                tenant_id,
                actor,
                op,
                target_id,
                copy.deepcopy(diff),
                source=source,
                trust_tier=trust_tier,
                capability_tags=capability_tags,
            )
            if tenant_id is None and op == "authorize_write" and source == "mcp_tools":
                self._persist(receipt_only=True)
            else:
                self._persist()

    def _main_sources(self, tenant: str, cids: Iterable[str], fields) -> dict[str, dict[str, Any]]:
        sources = {}
        for cid in dict.fromkeys(cids):
            row = self._evidence_row(tenant, "main", cid)
            if row is not None and row.tenant_id == tenant and row.branch == "main" and row.cid == cid:
                sources[cid] = {field: getattr(row, field) for field in fields}
        return sources

    def _intention_provenance(self, intention: Intention) -> list[dict[str, Any]]:
        sources = self._main_sources(intention.tenant_id, intention.evidence_ids, INTENTION_SOURCE_FIELDS)
        return intention_provenance(intention, sources, self.policy.max_trust_tier)

    @contextmanager
    def _memory_write(self, *, batch=False):
        """Undo staged replacements and receipts on failure. The caller holds the store lock.

        A batch joins its individual writes into one undo log and publishes only once.
        Watch an existing row before assigning whole fields. Never mutate nested values.
        """
        if pending := getattr(self, "_batch_stage", None):
            yield pending
            return
        stage = _RowEdits()
        audit_length, merge_length, version = len(self.audit_log), len(self.merge_log), self._store_version
        events, revision = self._source_change_events, self._source_change_revision
        length, epoch = len(events), self._source_change_epoch
        try:
            if batch:
                previous = self._persistence_aborted, self._persistence_deferred_dirty
                self._batch_stage = stage
                try:
                    with self.defer_persistence():
                        yield stage
                finally:
                    del self._batch_stage
            else:
                yield stage
        except BaseException:
            stage.rollback()
            del self.merge_log[merge_length:]
            del self.audit_log[audit_length:]
            del events[length:]
            self._source_change_events, self._source_change_revision = events, revision
            self._source_change_epoch, self._store_version = epoch, version
            if batch:
                self._persistence_aborted, self._persistence_deferred_dirty = previous
            raise

    def schedule_intention(
        self, intention: Intention, *, idempotent: bool = False
    ) -> str:
        """Store an intention after tenant, provenance, trust, and taint checks."""

        with self._lock:
            intention = canonicalize_intention(intention, require_scheduled=True)
            key = (intention.tenant_id, intention.intention_id)
            if idempotent:
                creation_diffs = self._intention_diffs(*key, "schedule_intention")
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
            if key in self.intentions:
                raise ValueError(f"intention {intention.intention_id!r} already exists")
            validate_intention_dependencies(intention, self.intentions)
            trust_tier, capability_tags = intention_audit_context(provenance)
            with self._memory_write() as stage:
                stage(self.intentions, key, intention)
                self._audit(
                    intention.tenant_id,
                    intention.agent_id,
                    "schedule_intention",
                    intention.intention_id,
                    intention_audit_diff(intention, status=intention.status),
                    source="prospective_memory",
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                )
                self._persist()
            return intention.intention_id

    def _intention_diffs(self, tenant_id: str, identifier: str, op: str) -> list[dict[str, Any]]:
        return [
            row["diff"] for row in self.audit_log
            if row.get("op") == op and row.get("target_id") == identifier and row.get("tenant_id") == tenant_id
        ]

    def _change_intention(self, tenant_id: str, intention_id: str, change: IntentionChange) -> Intention:
        with self._lock:
            key = (tenant_id, intention_id)
            current = self.intentions.get(key)
            if current is None:
                raise KeyError(intention_id)
            history = self._intention_diffs(*key, change.audit_op) if change.idempotency_key is not None else []
            updated, diff = change.prepare(current, history)
            provenance = self._intention_provenance(updated)
            if diff is not None:
                trust_tier, tags = intention_audit_context(provenance)
                with self._memory_write() as stage:
                    stage(self.intentions, key, updated)
                    self._audit(
                        tenant_id, change.actor, change.audit_op, intention_id, diff,
                        source="prospective_memory", trust_tier=trust_tier, capability_tags=tags,
                    )
                    self._persist()
            return clone_record(updated)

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
        with self._lock, self._memory_write() as stage:
            batch_ids = None

            def _apply_fire(
                _fired_occurrence: Intention,
                stored: Intention,
                _occurrence: int,
                fire_diff: dict[str, Any],
                event_id: str,
                trust_tier: int,
                capability_tags: list[str],
            ) -> bool:
                nonlocal batch_ids
                if batch_ids is None and len(self.intentions) > 1:
                    batch_ids = self._receipt_ids()
                stage(self.intentions, (tenant_id, stored.intention_id), stored)
                if not self._audit(
                    tenant_id,
                    stored.agent_id,
                    "fire_intention",
                    stored.intention_id,
                    fire_diff,
                    source="prospective_memory",
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                    event_id=event_id,
                    occurred_at=evaluated_utc, batch_ids=batch_ids,
                ):
                    raise RuntimeError("intention firing has a conflicting audit receipt")
                return True

            fired = evaluate_due_intentions_core(
                tenant_id,
                evaluated_at_utc=evaluated_utc,
                trigger_context=trigger_context,
                operating_point=operating_point,
                # The core selects every candidate before applying any fire.
                tenant_intentions=self.intentions,
                load_sources=lambda ids: self._main_sources(tenant_id, ids, INTENTION_SOURCE_FIELDS),
                max_trust_tier=self.policy.max_trust_tier,
                apply_fire=_apply_fire,
            )
            if fired:
                self._persist()
        return fired

    def list_intentions(
        self, tenant_id: str, *, _identifier: str | None = None,
        _user_id: str | None = None, _due_at: datetime | None = None,
    ) -> list[Intention]:
        with self._lock:
            if _identifier is not None:
                item = self.intentions.get((tenant_id, _identifier))
                rows = [item] if item is not None else []
            else:
                rows = (i for (t, _), i in self.intentions.items() if t == tenant_id)
            if _user_id is not None:
                rows = (i for i in rows if i.user_id == _user_id)
            if _due_at is not None:
                rows = (i for i in rows if i.status == "scheduled" and i.due_at <= _due_at)
            return [clone_record(i) for i in sorted(rows, key=lambda i: i.intention_id)
                    if not self._has_retired_sources(tenant_id, i.evidence_ids)]

    def _has_retired_sources(
        self, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> bool:
        return any(
            row is not None and row.retired_at is not None
            for cid in cids
            for row in [self._evidence_row(tenant_id, branch, cid)]
        )

    def _working_sources(self, tenant_id: str, items: Iterable[WorkingMemoryItem]) -> WorkingSources:
        ids = (cid for item in items for cid in item.evidence_ids)
        return WorkingSources(self._main_sources(tenant_id, ids, WORKING_SOURCE_FIELDS),
                              self.policy.max_trust_tier, "local")

    def _write_working(
        self, item: WorkingMemoryItem, effective_capacity: int | None, *,
        replacing: bool, supersedes_item_id: str | None, reader: WorkingReader | None,
    ) -> list[str]:
        tenant, session = item.tenant_id, item.session_id
        key = (tenant, session, item.item_id)
        with self._lock:
            if key in self.working_memory:
                raise WorkingItemExists(f"working item {item.item_id!r} already exists")

            def active():
                return (row for (t, s, _), row in self.working_memory.items()
                        if t == tenant and s == session and row.status == "active")

            replaced = []
            if replacing:
                if supersedes_item_id is not None:
                    old = self.working_memory.get((tenant, session, supersedes_item_id))
                    candidates = [old] if old else []
                else:
                    candidates = active()
                replaced = working_replacements(item, candidates, supersedes_item_id)

            evicted = []
            if effective_capacity is not None and effective_capacity > 0:
                removed = {row.item_id for row in replaced}
                others = [row for row in active() if row.item_id not in removed]
                deficit = len(others) + 1 - effective_capacity
                if deficit > 0:
                    evicted = heapq.nsmallest(
                        deficit, (row for row in others if row.kind not in PINNED_WORKING_KINDS),
                        key=lambda row: (row.salience, row.created_at, row.item_id),
                    )

            # The write journal owns the previous records until persistence succeeds.
            replaced = [_shallow_record(row) for row in replaced]
            evicted = [_shallow_record(row) for row in evicted]
            sources = self._working_sources(tenant, (item, *replaced, *evicted))
            superseded = sources.prepare(item, replaced, evicted, supersedes_item_id, reader)
            batch_ids = self._receipt_ids() if replaced or evicted else None
            with self._memory_write() as stage:
                for batch, eviction in ((replaced, False), (evicted, True)):
                    for old in batch:
                        stage(self.working_memory, (tenant, session, old.item_id), old)
                        receipt = working_receipt(old, "local", incoming=item, evicted=eviction)
                        if not self._audit(tenant, batch_ids=batch_ids, **receipt):
                            raise ValueError("working item has an existing audit lifecycle")
                stage(self.working_memory, key, item)
                if not self._audit(tenant, batch_ids=batch_ids, **working_receipt(item, "local", superseded=superseded)):
                    raise ValueError("working item has an existing audit lifecycle")
                self._persist()
            return superseded

    def _touch_working(
        self, tenant_id, session_id, item_id, clock, salience, salience_delta, extend_ttl_seconds,
    ) -> WorkingMemoryItem | None:
        with self._lock:
            key = self._working_key(tenant_id, session_id, item_id)
            item = self.working_memory.get(key)
            if item is None or item.status != "active":
                return None
            updated = _shallow_record(item)
            if not working_touch(updated, clock, salience, salience_delta, extend_ttl_seconds):
                return None
            if not self._working_sources(tenant_id, (item,)).refresh(updated):
                return None
            with self._memory_write() as stage:
                stage(self.working_memory, key, updated)
                if not self._audit(tenant_id, **working_touch_receipt(updated, clock)):
                    raise ValueError("working item has an existing audit lifecycle")
                self._persist()
            return clone_record(updated)

    def get_working(
        self, tenant_id: str, session_id: str, item_id: str, *, as_of: datetime,
    ) -> WorkingMemoryItem | None:
        clock = working_datetime(as_of, "as_of")
        with self._lock:
            item = self.working_memory.get((tenant_id, session_id, item_id))
            if item is None or item.status != "active" or not item.created_at <= clock < item.expires_at:
                return None
            detached = clone_record(item)
            return detached if self._working_sources(tenant_id, (item,)).refresh(detached) else None

    def list_working(
        self, tenant_id: str, session_id: str, *, as_of: datetime,
    ) -> list[WorkingMemoryItem]:
        clock = working_datetime(as_of, "as_of")
        with self._lock:
            items = [
                clone_record(item) for (tenant, session, _), item in self.working_memory.items()
                if tenant == tenant_id and session == session_id and item.status == "active"
                and item.created_at <= clock < item.expires_at
            ]
            sources = self._working_sources(tenant_id, items)
            items.sort(key=lambda row: (-row.created_at.timestamp(), row.item_id))
            return [row for row in items if sources.refresh(row)]

    def expire_working(
        self, tenant_id: str, *, expired_at: datetime, session_id: str | None = None,
        user_id: str | None = None, agent_id: str | None = None, task_id: str | None = None,
        branch: str | None = None,
    ) -> list[WorkingMemoryItem]:
        sweep = working_datetime(expired_at, "expired_at")
        with self._lock:
            due = [
                _shallow_record(row) for (tenant, session, _), row in self.working_memory.items()
                if tenant == tenant_id and row.status == "active" and row.expires_at <= sweep
                and (session_id is None or session == session_id)
                and (user_id is None or row.user_id == user_id)
                and (agent_id is None or row.agent_id == agent_id)
                and (task_id is None or row.task_id == task_id)
                and (branch is None or row.metadata.get("branch") == branch)
            ]
            if not due:
                return []
            due.sort(key=lambda row: (row.expires_at, row.session_id, row.item_id))
            sources = self._working_sources(tenant_id, due)
            expired = []
            batch_ids = self._receipt_ids() if len(due) > 1 else None
            with self._memory_write() as stage:
                for row in due:
                    visible = sources.refresh(row)
                    row.status, row.expired_at = "expired", sweep
                    stage(self.working_memory, (tenant_id, row.session_id, row.item_id), row)
                    if not self._audit(tenant_id, batch_ids=batch_ids, **working_receipt(row, "local")):
                        raise ValueError("working item has an existing audit lifecycle")
                    if visible:
                        expired.append(clone_record(row))
                self._persist()
            return expired

    def _bump_store_version(self) -> None:
        """The memo-invalidating half of ``_persist``, for writes that are not persisted."""
        self._store_version += 1
        self._record_source_change(True)

    def _persist_source_change(
        self, change: tuple[str, str, str, str] | bool, *, inserted: bool = False,
    ) -> None:
        previous = getattr(self, "_source_change_hint", (True, False))
        self._source_change_hint = change, inserted
        try:
            self._persist()
        finally:
            self._source_change_hint = previous

    def _persist(self, *, receipt_only: bool = False) -> None:
        state = self._source_transaction_state
        if state is not None and not state["operation_depth"]:
            state["failed"] = True
            raise RuntimeError(
                "only source operations are allowed in source_transaction"
            )
        if not receipt_only:
            self._store_version += 1
            source_change, inserted = getattr(self, "_source_change_hint", (True, False))
            if source_change:
                self._record_source_change(source_change)
            # A new row can extend the index. Reads recheck the authorized prefix first.
            if not inserted:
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
        data = {
            "policy": self.policy.to_dict(),
            "learning_state": getattr(self, "_learning_data", {}),
            "branches": self.branches,
            # Same JSON as each row's to_dict(), without deep-copying shared source lists.
            "evidence": [_store_row(item) for item in self.evidence.values()],
            "assertions": [_store_row(item) for item in self.assertions.values()],
            "relations": [_store_row(item) for item in self.relations.values()],
            "preferences": [item.to_dict() for item in self.preferences.values()],
            "justifications": [item.to_dict() for item in self.justifications.values()],
            "contradictions": [item.to_dict() for item in self.contradictions.values()],
            "calibrations": [item.to_dict() for item in self.calibrations.values()],
            # An entity named by every fact of a batch cites the batch's whole shared list.
            "entities": list(self.entities.values()),
            "intentions": [item.to_dict() for item in self.intentions.values()],
            "working_memory": [item.to_dict() for item in self.working_memory.values()],
            "audit_log": self.audit_log,
            "deletion_log": self.deletion_log,
            "merge_log": self.merge_log,
        }
        if self.mental_models:
            # Preserve the legacy store bytes when this optional feature is unused.
            data["mental_models"] = list(self.mental_models.values())
            # A revision number is enough. Never persist the in-memory change
            # stream, which can contain source identifiers.
            data["model_source_revision"] = self._source_change_revision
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
        payload = json.dumps(_encode_local_store(data), indent=2, sort_keys=True)
        with self.store_lock(self.store_path), self._lock:
            # Writing over a file another process saved after this engine loaded it would erase its writes.
            if _file_stamp(self.store_path) != self._disk_stamp:
                raise RuntimeError(
                    "local memory store was changed by another process; write inside store_operation()"
                )
            publish_locked_text(self.store_path, payload)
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
                data = _decode_local_store(handle.read(), self.store_path)
        except FileNotFoundError:
            disk_stamp, data = None, {}  # deleted by another process: start empty, never write it back
        self.policy = OperatingPolicy.from_dict(data.get("policy"))
        self._learning_data = data.get("learning_state", {})
        branches = data.get("branches")
        if isinstance(branches, list):
            loaded_branches: dict[str, dict[str, Any]] = {}
            for row in branches:
                if not isinstance(row, dict) or not row.get("name"):
                    continue
                name = str(row["name"])
                info = {"from": row.get("from_branch"), "kind": row.get("kind") or "scratch",
                        "created_at": row.get("created_at") or utc_now().isoformat()}
                tenant = row.get("tenant_id")
                loaded_branches[name] = (info if tenant is None else
                                         change_scope(loaded_branches.get(name, {}), tenant, info))
            self.branches = loaded_branches or self.branches
        else:
            self.branches = branches or self.branches
            restore_branch_scopes(self.branches, data.get("audit_log", ()))
        loaded = {
            self._evidence_key(ev.tenant_id, ev.branch, ev.cid or ""): ev
            for ev in (Evidence.from_dict(item) for item in data.pop("evidence", ()))
        }
        # A different writer can replace a vector with another of exactly the same width.
        for segment_key in tuple(self._segment_vectors):
            key = self._evidence_key(*segment_key)
            old, new = self.evidence.get(key), loaded.get(key)
            if (not old or not new or new.erased or new.retired_at is not None or not new.embedding
                    or new.modality != "text" or old.content != new.content or old.embedding != new.embedding
                    or old.metadata.get("embedding_space") != new.metadata.get("embedding_space")):
                del self._segment_vectors[segment_key]
        self.evidence = loaded
        self.assertions = {
            self._branch_key(item.tenant_id, item.branch, item.id): _share_sources(item)
            for item in (Assertion.from_dict(row) for row in data.pop("assertions", ()))
        }
        self.relations = {
            self._branch_key(item.tenant_id, item.branch, item.id): _share_sources(item)
            for item in (Relation.from_dict(row) for row in data.pop("relations", ()))
        }
        self.preferences = {
            item.id: item
            for item in (
                Preference.from_dict(row) for row in data.pop("preferences", ())
            )
        }
        self.justifications = {
            item.id: item
            for item in (
                Justification.from_dict(row) for row in data.pop("justifications", ())
            )
        }
        self.contradictions = {
            item.id: item
            for item in (
                Contradiction.from_dict(row) for row in data.pop("contradictions", ())
            )
        }
        self.calibrations = {
            (item.tenant_id, item.memory_type): item
            for item in (CalibrationSet(**row) for row in data.pop("calibrations", ()))
        }
        self._isotonic_calibrators = {}
        for row in data.pop("isotonic_calibrators", ()):
            if isinstance(row, Mapping) and row.get("tenant_id"):
                mt = str(row.get("memory_type") or "fact")
                self._isotonic_calibrators[(str(row["tenant_id"]), mt)] = (
                    IsotonicCalibrator.from_dict(row)
                )
        self.entities = {
            (str(row["tenant_id"]), str(row["canonical"])): dict(row)
            for row in data.pop("entities", ())
            if row.get("tenant_id") and row.get("canonical")
        }
        self.intentions = {
            (item.tenant_id, item.intention_id): item
            for item in (Intention.from_dict(row) for row in data.pop("intentions", ()))
        }
        self.mental_models = {}
        for row in data.pop("mental_models", ()):
            item = validate_model_record(
                row["tenant_id"], row["model_id"], row, row["branch"]
            )
            validate_model_version(item.get("version"))
            self.mental_models[
                model_key(item["tenant_id"], item["model_id"], item["branch"])
            ] = item
        if self.mental_models:
            # Do not reuse pre-restart event numbers. Reads can prove changes
            # since this checkpoint only. Older stores have no such checkpoint.
            latest = max((r["source_revision"] for r in self.mental_models.values()
                          if type(r.get("source_revision")) is int), default=0)
            saved = data.get("model_source_revision")
            checkpoint = saved if type(saved) is int and saved >= latest else latest + 1
            self._source_change_revision = max(checkpoint, self._source_change_revision)
            self._source_change_events = [(self._source_change_revision, "*", "*", "*", "*")]
            self._source_change_epoch = evidence_epoch()
        self.document_records = {}
        for row in data.pop("documents", ()):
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
                for row in data.pop("working_memory", ())
            )
        }
        self._projection_order.clear()
        self.observations = {
            (
                str(row["tenant_id"]),
                str(row["observation_id"]),
                str(row.get("branch", "main")),
            ): dict(row)
            for row in data.pop("observations", ())
            if isinstance(row, dict) and "tenant_id" in row and "observation_id" in row
        }
        self.knowledge_pages = {
            (
                str(row["tenant_id"]),
                str(row["page_id"]),
                str(row.get("branch", "main")),
            ): dict(row)
            for row in data.pop("knowledge_pages", ())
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
            self._require_branch(branch, tenant_id)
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
            # Source operations replace records in these collections. Mutable evidence
            # rows get a shallow before-image on first edit, so unrelated vectors stay shared.
            names = ("assertions", "relations", "preferences", "entities", "intentions", "working_memory",
                     "branches", "justifications", "contradictions", "calibrations", "_isotonic_calibrators",
                     "_store_version", "_access_marks_dirty", "policy", "overlay_stats")
            before = copy.deepcopy({name: getattr(self, name) for name in names})
            before["evidence"] = dict(self.evidence)
            for name in ("mental_models", "document_records", "observations", "knowledge_pages",
                         "audit_log", "deletion_log", "merge_log", "_learning_data", "_item_embeddings",
                         "_item_embedding_spaces", "_segment_vectors"):
                before[name] = getattr(self, name).copy()
            before["_evidence_temporal_anchors"] = self._temporal_anchors_cache().copy()
            before["_evidence_temporal_intervals"] = self._temporal_intervals_cache().copy()
            persistence = (
                self._persistence_defer_depth,
                self._persistence_deferred_dirty,
                self._persistence_aborted,
            )
            state: dict[str, Any] = {
                "scope": (tenant_id, branch),
                "failed": False,
                "operation_depth": 0,
                "evidence": before["evidence"],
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
                self._record_source_change(True)
                self._discard_search_caches()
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

    def _preserve_source(self, key: str) -> None:
        """Snapshot the original row once. Source mutators replace fields, including metadata."""
        if (state := self._source_transaction_state) is not None:
            original = state["evidence"].get(key)
            if original is not None and original is self.evidence.get(key):
                state["evidence"][key] = _shallow_record(original)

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
                source_key = self._evidence_key(tenant_id, branch, cid)
                self._preserve_source(source_key)
                self.evidence[source_key].retired_at = parse_dt(saved["updated_at"])
            self._scrub_automatic_knowledge(tenant_id, branch, set(removed), models=True)
            self.document_records[key] = saved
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
        self, tenant_id: str, branch: str = "main", *, owner_id: str | None = None
    ) -> list[dict[str, Any]]:
        model_key(tenant_id, "list", branch)
        with self._lock:
            rows = (row for (tenant, name, _), row in self.mental_models.items()
                    if tenant == tenant_id and name == branch and (owner_id is None or row["owner_id"] == owner_id))
            return [copy_model_json(row) for row in sorted(rows, key=lambda row: row["model_id"])]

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
            self._require_branch(branch, tenant_id, durable=True)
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

    def _store_observation(self, obs: Observation, *, reconcile=False, expected=None):
        tenant, branch = obs.tenant_id, obs.branch
        with self._lock, self._memory_write() as stage:
            if self._read_only:
                raise PermissionError("observation storage is read-only")
            self._require_branch(branch, tenant, durable=True)
            existing = None
            if reconcile:
                for (t, _, b), row in self.observations.items():
                    if (t == tenant and b == branch and row.get("subject") == obs.subject
                            and row.get("topic") == obs.topic and row.get("user_id") == obs.user_id
                            and row.get("status") == "active"):
                        existing = Observation.from_dict(row)
                        break
            items, conflict = observation_changes(
                obs, existing, lambda ids: {cid: self._evidence_row(tenant, branch, cid) for cid in ids}, reconcile,
                lambda ids: self._observation_records(tenant, branch, ids),
            )
            if not items:
                return existing, False
            index = self._projection_order.get("observations")
            order = index.setdefault((tenant, branch), []) if index is not None else None
            added = []
            for item in items:
                key = (tenant, item.observation_id, branch)
                vector_key = ("observation", tenant, branch, item.observation_id)
                if revise_observation(item, self.observations.get(key), expected,
                                      embedded=vector_key in self._item_embeddings):
                    stage(self._item_embeddings, vector_key, None)
                    stage(self._item_embedding_spaces, vector_key, None)
                if order is not None and key not in self.observations:
                    added.append(key)
                stage(self.observations, key, item.to_dict())
                self.audit_log.append({
                    "op": "observation_upsert", "tenant_id": tenant, "branch": branch,
                    "observation_id": item.observation_id, "subject": item.subject, "topic": item.topic,
                    "standing": item.standing, "at": dt_to_json(utc_now()),
                })
            saved = items[-1]
            if existing:
                self.audit_log.append({
                    "op": "observation_reconcile", "tenant_id": tenant, "branch": branch,
                    "observation_id": saved.observation_id, "is_contradiction": conflict, "at": dt_to_json(utc_now()),
                })
            self._persist()
            for key in added:
                if not order or self._observation_sort_key(order[-1]) < self._observation_sort_key(key):
                    order.append(key)
                else:
                    insort(order, key, key=self._observation_sort_key)
            return saved, conflict

    def _observation_records(self, tenant, branch, ids):
        with self._lock:
            return {key: row for key in ids if (row := self.observations.get((tenant, key, branch)))}

    def _read_observation(self, tenant, key, branch):
        with self._lock:
            row = self.observations.get((tenant, key, branch))
            return Observation.from_dict(row) if row else None

    def _observation_sort_key(self, key):
        return parse_dt(self.observations[key]["created_at"]), key[1]

    def _page_sort_key(self, key):
        return self.knowledge_pages[key]["path"], key[1]

    def _ordered_projections(self, tenant, branch, pages, prefix=None, *, exact=False):
        """Keep only references to the store's keys. Always read the current values under the lock."""
        name = "knowledge_pages" if pages else "observations"
        store = getattr(self, name)
        index = self._projection_order.get(name)
        if index is None:
            index = {}
            for key in store:
                index.setdefault((key[0], key[2]), []).append(key)
            sort_key = self._page_sort_key if pages else self._observation_sort_key
            for keys in index.values():
                keys.sort(key=sort_key)
            self._projection_order[name] = index
        order = index.get((tenant, branch), ())
        if prefix is None:
            for key in order if pages else reversed(order):
                yield store[key]
        else:
            root = prefix if exact else prefix.rstrip("/")
            start = bisect_left(order, (root,), key=self._page_sort_key)
            stop = bisect_left(order, (root + ("\0" if exact else "0"),), key=self._page_sort_key)
            for i in range(start, stop):
                yield store[order[i]]

    def _projection_windows(self, query, size):
        with self._lock:
            pages = query.pages
            decode = KnowledgePage.from_dict if pages else Observation.from_dict
            folder = query.prefix.rstrip("/") + "/" if query.prefix is not None else None
            tags = set(query.tags)
            owners = (query.user_id, "") if pages else (query.user_id,)
            window = []
            for row in self._ordered_projections(query.tenant, query.branch, pages, query.prefix):
                if query.user_id is not None and row.get("user_id", "") not in owners:
                    continue
                if query.status != "all" and row.get("status") != query.status:
                    continue
                if pages:
                    if folder is not None and row["path"] != query.prefix and not row["path"].startswith(folder):
                        continue
                    if tags and not tags.issubset(row.get("tags", ())):
                        continue
                elif ((query.subject is not None and row.get("subject") != query.subject)
                      or (query.topic is not None and row.get("topic") != query.topic)):
                    continue
                window.append(decode(row))
                if len(window) == size:
                    yield window
                    window = []
                    size = min(256, max(8, 2 * size))
            if window:
                yield window

    def observation_watermark(self, tenant_id: str, branch: str = "main") -> tuple[Any, ...]:
        """Moves whenever an observation changes: every mutator persists, bumping the version."""
        with self._lock:
            return (id(self), self._store_version)

    def _retract_observation(self, obs, actor, reason, *, custody):
        tenant, branch, key = obs.tenant_id, obs.branch, obs.observation_id
        with self._lock, self._memory_write() as stage:
            if self._read_only:
                if custody:
                    return True  # Report lost custody without changing a read-only snapshot.
                raise PermissionError("observation storage is read-only")
            row = self.observations.get((tenant, key, branch))
            if not row or row["version"] != obs.version - 1:
                return False
            stage(self.observations, (tenant, key, branch), obs.to_dict())
            vector_key = ("observation", tenant, branch, key)
            stage(self._item_embeddings, vector_key, None)
            stage(self._item_embedding_spaces, vector_key, None)
            self.audit_log.append({"op": "observation_retract", "tenant_id": tenant, "branch": branch,
                                   "observation_id": key, "reason": reason, "actor": actor, "status": obs.status,
                                   "standing": obs.standing, "version": obs.version, "at": dt_to_json(obs.updated_at)})
            self._persist()
            return True

    def _scrub_automatic_knowledge(self, tenant_id: str, branch: str, affected_cids: set[str], *,
                                   models=False, stage=_set_entry) -> None:
        from mnemosyne.knowledge_pages import scrub_automatic_pages
        if not affected_cids:
            return
        index = self._projection_order.get("automatic")
        if index is None:
            index = {}
            for key, row in self.knowledge_pages.items():
                if (row.get("maintenance") or {}).get("schema") == "mnemosyne.automatic-knowledge/v1":
                    index.setdefault((key[0], key[2]), []).append(key)
            self._projection_order["automatic"] = index
        scope = tenant_id, branch
        records = [self.knowledge_pages[key] for key in index.get(scope, ())]
        answers = {k: r for k, r in self.mental_models.items() if k[:2] == scope} if models else {}
        if not records and not answers:
            return
        affected = projection_impact(affected_cids, [*records, *answers.values()],
                                     lambda ids: self.evidence_metadata_many(tenant_id, ids, branch))
        for key, model in answers.items():
            if record_affected_model(model, affected):
                stage(self.mental_models, key, invalidate_model_record(model))
        pages = scrub_automatic_pages(records, affected)
        if not pages:
            return
        self._projection_order.pop("knowledge_pages", None)
        for row in pages:
            key = ("knowledge_page", tenant_id, branch, row["page_id"])
            stage(self.knowledge_pages, (tenant_id, row["page_id"], branch), row)
            stage(self._item_embeddings, key, None)
            stage(self._item_embedding_spaces, key, None)
        # Once links have gone, a later forget cannot find the source of a topic title.
        from mnemosyne.erasure_ids import PAGE_AUDIT_OPS
        removed = {row["page_id"] for row in pages}
        for i, event in enumerate(self.audit_log):
            if (event.get("tenant_id") == tenant_id and event.get("branch", branch) == branch
                    and event.get("op") in PAGE_AUDIT_OPS and event.get("page_id") in removed):
                stage(self.audit_log, i, {k: v for k, v in event.items() if k not in {"title", "path", "reason"}})

    def knowledge_source_batch(self, tenant_id: str, branch: str = "main", *,
                               collection: str = "assertions", after: str = "",
                               limit: int = 256, ids: list[str] | None = None,
                               user_id: str | None = None, entity_bearing: bool = False,
                               citing: str | None = None, _predicate: str | None = None) -> list[dict[str, Any]]:
        """Bounded ordered source rows for automatic knowledge maintenance (preferences are tenant-wide).

        Assertions and relations can be filtered by citation. Relations have no owner column."""
        _check_knowledge_source_scan(collection, limit, entity_bearing, citing, user_id, _predicate)
        with self._lock:
            prefs = collection == "preferences"
            if ids is None:
                if prefs:
                    self.preferences = indexed(self.preferences, "preference")
                rows = getattr(self, collection).after(tenant_id, None if prefs else branch, after)
            else:
                # Engine keys are scoped. In-memory oracles also use the bare ID.
                store = self.preferences if prefs else getattr(self, collection).in_branch(tenant_id, branch)
                key = "cid" if collection == "evidence" else "id"
                rows = (row for identifier in sorted({i for i in ids if isinstance(i, str) and i > after})
                        for row in [(None if prefs else store.get(self._branch_key(tenant_id, branch, identifier)))
                                    or store.get(identifier)]
                        if row is not None and getattr(row, key) == identifier and row.tenant_id == tenant_id)
            selected = (r for r in rows if (user_id is None or r.user_id == user_id)
                        and (_predicate is None or r.predicate == _predicate)
                        and (citing is None or citing in r.source_evidence_cids)
                        and (not entity_bearing or entity_bearing_assertion(
                            r.predicate, r.status, r.calibration)))
            return [r.to_dict() for r in islice(selected, limit)]

    _source_batch_orig = knowledge_source_batch

    def _page_parents(self, tenant, branch, observations, assertions):
        with self._lock:
            obs = {i: self.observations.get((tenant, i, branch)) for i in observations}
            facts = {i: self.assertions.get(self._branch_key(tenant, branch, i)) for i in assertions}
            return obs, facts

    def _read_page(self, tenant, branch, key, path, user):
        with self._lock:
            if key is not None:
                row = self.knowledge_pages.get((tenant, key, branch))
                if row and user is not None and row.get("user_id", "") not in (user, ""):
                    return None
            else:
                row = None
                for item in self._ordered_projections(tenant, branch, True, path, exact=True):
                    if item["status"] in ("retired", "archived"):
                        continue
                    if user is None or item.get("user_id", "") == user:
                        row = item
                        break
                    if not item.get("user_id"):
                        row = item
            return KnowledgePage.from_dict(row) if row else None

    def _store_page(self, page, action, expected=None, actor=None, reason=None):
        tenant, branch = page.tenant_id, page.branch
        key = tenant, page.page_id, branch
        with self._lock:
            if self._read_only:
                raise PermissionError("knowledge page storage is read-only")
            self._require_branch(branch, tenant, durable=True)
            row = self.knowledge_pages.get(key)
            old = KnowledgePage.from_dict(row) if row else None
            page, keep = prepare_page_write(self, page, old, action, expected)
            if page.status not in ("retired", "archived") and (not old or old.path != page.path
                    or old.user_id != page.user_id or old.status in ("retired", "archived")):
                owner = self._read_page(tenant, branch, None, page.path, page.user_id)
                if owner and owner.user_id == page.user_id and owner.page_id != page.page_id:
                    raise KnowledgePageConflict(f"KnowledgePage already exists at path {page.path!r}")
            with self._memory_write() as stage:
                stage(self.knowledge_pages, key, page.to_dict())
                if not keep:
                    vector = page.maintenance.get("embedding")
                    vector_key = ("knowledge_page", tenant, branch, page.page_id)
                    stage(self._item_embeddings, vector_key,
                          [float(x) for x in vector] if isinstance(vector, list) and vector else None)
                    stage(self._item_embedding_spaces, vector_key, None)
                if action != "stale":
                    details = {"path": page.path} if action == "create" else {"version": page.version}
                    if action == "archive":
                        details.update(reason=reason, actor=actor)
                    self.audit_log.append({"op": f"knowledge_page_{action}", "tenant_id": tenant, "branch": branch,
                                           "page_id": page.page_id, "at": dt_to_json(utc_now()), **details})
                self._persist()
            if page.maintenance.get("schema") != (old.maintenance.get("schema") if old else None):
                self._projection_order.pop("automatic", None)
            index = self._projection_order.get("knowledge_pages")
            if index is not None:
                if old is None:
                    insort(index.setdefault((tenant, branch), []), key, key=self._page_sort_key)
                elif old.path != page.path:
                    del self._projection_order["knowledge_pages"]
            return page

    @contextmanager
    def _append_batch(self, tenant_id):
        """An append needs only the inserted rows for rollback. Journals publish after commit."""
        with self._lock:
            if (self._journal_dir is not None or self._source_transaction_state is not None
                    or self._read_only or self._mental_model_guard_depth):
                with self.source_transaction(tenant_id):
                    yield
                return
            try:
                with self._memory_write(batch=True):
                    yield
            except BaseException:
                self._discard_search_caches()
                raise

    @contextmanager
    def _evidence_mutation_guard(self, key=None):
        """Watch existing fields before an update. An insert stages each new entry instead."""
        if self._source_transaction_state is not None:
            if key is not None:
                self._preserve_source(key)
            yield _set_entry
            return
        with self._memory_write() as stage:
            if key is not None:
                row = self.evidence[key]
                stage.remember(self.evidence, key, mutable=True)
                stage.remember(self._segment_vectors, (row.tenant_id, row.branch, row.cid))
            yield stage

    def _admit_evidence(self, ev: Evidence, branch: str, fresh_capture: bool) -> tuple[str, bool]:
        with self._source_operation(ev.tenant_id, branch):
            return self._append_source_evidence(ev, branch, fresh_capture)

    def _append_source_evidence(self, ev: Evidence, branch: str, fresh_capture: bool) -> tuple[str, bool]:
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
            self._require_branch(branch, ev.tenant_id)
            cid = ev.computed_cid()
            # Fresh statements still respect a tombstone at their own CID below.
            keys = () if fresh_capture else self.evidence.tombstone_keys(ev.tenant_id, branch)
            if keys:
                rows = (self.evidence[key] for key in keys)
                cid = erased_replay_cid(
                    ((row.cid, row.user_id, row.sensitivity, row.document_segment_id)
                     for row in rows if row.cid and row.source_type == ev.source_type
                     and row.content_pointer == ev.content_pointer and row.modality == ev.modality),
                    content=ev.content, tenant_id=ev.tenant_id, source_type=ev.source_type,
                    content_pointer=ev.content_pointer, modality=ev.modality,
                    user_id=ev.user_id, document_segment_id=ev.document_segment_id,
                ) or cid
            key = self._evidence_key(ev.tenant_id, branch, cid)
            with self._evidence_mutation_guard() as stage:
                existing = self.evidence.get(key)
                reality_class = self._classify_evidence_reality(ev)
                budget_report = None if existing else self._generation_budget(ev, branch, reality_class)
                diff = self._append_diff(ev, branch, erased=bool(existing and existing.erased))
                if existing or (budget_report is not None and not budget_report["allowed"]):
                    if existing:
                        op = "append_evidence.blocked_erased_replay" if existing.erased else "append_evidence.noop_dedup"
                    else:
                        op = "append_evidence.self_generation_budget_deferred"
                        diff = self._deferred_generation_diff(ev, branch, reality_class, budget_report)
                    self._audit(ev.tenant_id, ev.actor, op, cid, diff, source=ev.source_type,
                                trust_tier=ev.trust_tier, capability_tags=ev.capability_tags)
                    self._persist_source_change((ev.tenant_id, "evidence", branch, cid))
                    return cid, False
                stored = self._stored_evidence(ev, cid, branch, access_policy, reality_class, budget_report)
                stage(self.evidence, key, stored)
                anchors, intervals = _evidence_dates(stored)
                stage(self._temporal_anchors_cache(), key, anchors)
                stage(self._temporal_intervals_cache(), key, intervals)
                self._audit(ev.tenant_id, ev.actor, "append_evidence", cid, diff, source=ev.source_type,
                            trust_tier=ev.trust_tier, capability_tags=ev.capability_tags)
                self._persist_source_change((ev.tenant_id, "evidence", branch, cid), inserted=True)
            start, end = self._append_window
            previous = self._store_version - 1
            self._append_window = (start if end == previous else previous, self._store_version)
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
            return cid, True

    def _self_generation_budget_usage(self, *, tenant_id: str, branch: str, incoming=()):
        def grounded(ids):
            return {cid for cid in ids if (row := self._get_evidence_readonly(tenant_id, cid, branch))
                    and row.tenant_id == tenant_id and row.branch == branch
                    and not corroboration_rejection(row, self._classify_evidence_reality(row))}

        def rows():
            for r in reversed(self.evidence.in_branch(tenant_id, branch).values()):
                if not r.erased:
                    n = len(r.content) if r.content.isascii() else len(r.content.encode("utf-8"))
                    yield r.actor, r.source_type, r.trust_tier, r.metadata, n

        return self._generation_window(rows, grounded, incoming)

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
            return self._scoped_evidence(tenant_id, cid, branch, detached=True)

    _get_evidence_orig = get_evidence

    def _scoped_evidence(self, tenant_id, cid, branch, *, detached=False):
        """Caller holds the source scope. A thin canary can borrow its parent's row."""
        row = self._evidence_row(tenant_id, branch, cid)
        if row is None or row.erased:
            return None
        if detached or row.branch != branch:
            row = clone_record(row) if detached else _shallow_record(row)
            row.branch = branch
        return row

    def _evidence_column(
        self, tenant_id: str, cids: Sequence[str], branch: str, field: str
    ) -> dict[str, Any]:
        found = {}
        with self._source_operation(tenant_id, branch):
            for cid in dict.fromkeys(cids):
                ev = self._evidence_row(tenant_id, branch, cid) if cid else None
                if ev is None:
                    continue
                if field == "capture":
                    found[cid] = (ev.user_id, ev.actor, ev.session_id, ev.erased)
                elif ev.erased:
                    continue
                elif field == "turn":
                    found[cid] = (ev.user_id, ev.actor, ev.content_pointer, ev.source_type, ev.modality)
                elif field == "experiment" and ev.actor != "assistant" and ev.retired_at is None:
                    if "python_expression" in ev.content or r"\u00" in ev.content:
                        found[cid] = True
                elif field == "metadata":
                    found[cid] = copy.deepcopy(ev.metadata)
                elif field == "created_at" and ev.retired_at is None and ev.created_at is not None:
                    found[cid] = ev.created_at
        return found

    def _citation_rows(self, tenant: str, branch: str, ids, *, dialogue=False, host_turns=False, dated=False):
        # A page never leaves the reader or persists beyond this operation.
        with self._source_operation(tenant, branch):
            read = self._get_evidence_readonly
            if getattr(read, "__func__", None) is LocalMemoryEngine._readonly_orig:
                read = self._scoped_evidence
            return {cid: ev for cid in ids if (ev := read(tenant, cid, branch))
                    and (not host_turns or ev.actor == "user" and ev.source_type == "learning_turn")}

    def _get_evidence_readonly(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> Evidence | None:
        """Read-only view of an evidence row for internal custody checks (no deep copy)."""
        with self._source_operation(tenant_id, branch):
            return self._scoped_evidence(tenant_id, cid, branch)

    _readonly_orig = _get_evidence_readonly

    def _citing(self, tenant_id, cids, branch, *, listing):
        wanted = set(cids)
        if not wanted:
            return []
        with self._lock, self._overlay_context():
            rows = self._assertion_items.in_branch(tenant_id, branch).values()
            overlay = (self._overlays or {}).get(branch)
            if overlay is not None and overlay.tenant_id == tenant_id:
                # Shadow copied rows in place without materializing a canary.
                parent = self._assertion_items.in_branch(tenant_id, overlay.parent)
                combined = {item.id: item for item in parent.values()}
                combined.update((item.id, item) for item in rows)
                rows = combined.values()
            found, matched = {}, {}
            statuses = {"active", "contested", "candidate" if listing else "superseded"}
            candidates = rows if overlay is not None else self._assertion_items.citation_candidates(
                (tenant_id, branch), rows, wanted
            )
            for item in candidates:
                if item.status not in statuses:
                    continue
                sources = item.source_evidence_cids
                if len(sources) == 1:
                    relevant = sources[0] in wanted
                elif len(sources) < _SHARED_VALUE_MIN:
                    relevant = not wanted.isdisjoint(sources)
                else:
                    # Consolidation can attach one long source list to thousands of facts.
                    key = id(sources)
                    if key not in matched:
                        matched[key] = not wanted.isdisjoint(sources)
                    relevant = matched[key]
                if relevant:
                    found[item.id] = item
            if listing:
                return set(found)
            chain = [item.superseded_by for item in found.values() if item.status == "superseded" and item.superseded_by]
            # Usually there is a single, recent successor. Preserve last-ID-wins for unusual keys.
            by_id = None
            while chain:
                target = chain.pop()
                if by_id is None and not chain:
                    successor = next((item for item in reversed(rows) if item.id == target), None)
                    by_id = {}
                else:
                    if not by_id:
                        by_id = {item.id: item for item in rows}
                    successor = by_id.get(target)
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

    def _source_evidence(self, tenant_id, branch, source_type, identity=None):
        with self._lock:
            return [clone_record(item) for item in self.evidence.in_branch(tenant_id, branch).values()
                    if not item.erased and item.source_type == source_type
                    and (identity is None or item.source_identity == identity)]

    def _branch_assertions(self, tenant_id, branch, cids=None):
        with self._lock:
            return [item.to_dict() for item in self.assertions.in_branch(tenant_id, branch).values()
                    if cids is None or not cids.isdisjoint(item.source_evidence_cids)]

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

    def _write_evidence_vectors(self, tenant_id, update: _EvidenceVectors):
        cid, branch = update.cid, update.branch
        key = self._evidence_key(tenant_id, branch, cid)
        ev = self.evidence.get(key)
        if ev is None or ev.erased:
            return False
        if update.expected_content is not None and (ev.embedding is not None or ev.content != update.expected_content):
            return False
        chars = len(ev.content or "") if update.segments is not None and ev.modality == "text" else None
        if not update.applies(ev.metadata, len(ev.embedding or ()), chars):
            return False
        partition = source_embedding_partition(
            lambda ids: {key: self._evidence_row(tenant_id, branch, key) for key in ids}, row=ev,
        )
        if update.segments is not None and partition == "none":
            return False
        segment_key = tenant_id, branch, cid
        with self._evidence_mutation_guard(key):
            if update.segments is not None:
                self._segment_vectors[segment_key] = list(update.rows((), lambda vector: list(map(float, vector))))
            elif partition != "none":
                if ev.embedding != update.embedding or ev.metadata.get("embedding_space") != update.space:
                    self._segment_vectors.pop(segment_key, None)
                ev.embedding = list(update.embedding)
                ev.metadata = update.stamped(ev.metadata, partition)
            update.audit(self._audit, tenant_id, partition=partition, source_type=ev.source_type,
                         tier=ev.trust_tier, tags=ev.capability_tags)
            self._persist_source_change((tenant_id, "evidence", branch, cid))
        return partition != "none"

    def _item_vector_current(
        self, emb_key: tuple[str, str, str, str], space: str | None, restamp_unstamped: bool
    ) -> bool:
        return bool(self._item_embeddings.get(emb_key)) and not stored_vector_stale(
            self._item_embedding_spaces.get(emb_key), space, restamp_unstamped)

    def _replace_item_vector(
        self, emb_key: tuple[str, str, str, str], vector: list[float] | None, space: str | None = None
    ) -> None:
        if vector is None:
            self._item_embeddings.pop(emb_key, None)
        else:
            self._item_embeddings[emb_key] = vector
        if vector is not None and space:
            self._item_embedding_spaces[emb_key] = space
        else:
            self._item_embedding_spaces.pop(emb_key, None)

    def _write_projection_embedding(self, update: ProjectionEmbedding) -> bool:
        tenant, branch, ident = update.tenant_id, update.branch, update.item_id

        def lookup(table, item_id):
            if table == "observations":
                return self.observations.get((tenant, item_id, branch))
            if table == "knowledge_pages":
                return self.knowledge_pages.get((tenant, item_id, branch))
            if table == "preferences":
                item = self.preferences.get(item_id)
            else:
                item = self.assertions.get(self._branch_key(tenant, branch, item_id))
            if item is None or item.tenant_id != tenant or getattr(item, "branch", branch) != branch:
                return None
            return projection_record(table, item)

        def sources(cids, partition):
            return source_embedding_partition(
                lambda ids: {cid: self.evidence.get(self._evidence_key(tenant, branch, cid)) for cid in ids},
                cids, partition=partition,
            )

        with self._lock:
            if self._read_only:
                raise PermissionError(f"{update.kind.replace('_', ' ')} embedding storage is read-only")
            scope = "*" if update.kind == "preference" else branch
            key = (update.kind, tenant, scope, ident)
            row = lookup(update.table, ident)
            if row is None or not update.applies(
                row, bool(self._item_embeddings.get(key)), self._item_embedding_spaces.get(key),
            ):
                return False
            vector = None
            if update.embedding is not None:
                if update.partition(row, lookup, sources) == "none":
                    tier = row.get("trust_tier") if update.kind == "assertion" else None
                    update.audit(self._audit, tenant, tier=tier)
                    return False
                vector = [float(v) for v in update.embedding]
            self._replace_item_vector(key, vector, update.space)
            if update.kind == "knowledge_page":
                maint = dict(row.get("maintenance") or {})
                if vector is not None:
                    maint["embedding"] = vector.copy()
                elif maint.get("schema") == "mnemosyne.automatic-knowledge/v1" and "embedding" in maint:
                    maint["embedding"] = []
                else:
                    maint.pop("embedding", None)
                if update.space and vector is not None:
                    maint["embedding_space"] = update.space
                else:
                    maint.pop("embedding_space", None)
                self.knowledge_pages[tenant, ident, branch] = {**row, "maintenance": maint}
            self._persist_source_change((tenant, update.table, scope, ident))
            return True

    def _collect_embedding_targets(
        self, tenant_id: str, branch: str, targets: EmbeddingTargets, start: str, user_id: str | None
    ) -> None:
        space, restamp_unstamped = targets.space, targets.restamp

        def rotate(rows: Iterable[Any], key: Callable[[Any], str]) -> Iterable[Any]:
            # Sort scalar keys. Splitting at the cursor avoids allocating one tuple per row.
            ordered = sorted(rows, key=key)
            split = bisect_left(ordered, start, key=key) if start else 0
            return chain(islice(ordered, split, None), islice(ordered, split)) if split else ordered

        def owned(item: Evidence | Assertion | Preference) -> bool:
            return item.tenant_id == tenant_id and (user_id is None or item.user_id == user_id)

        def pending(kind: str, key: str) -> bool:
            scope = "*" if kind == "preference" else branch
            return not self._item_vector_current((kind, tenant_id, scope, key), space, restamp_unstamped)

        with self._lock:
            due, segments = [], []
            for ev in self.evidence.in_branch(tenant_id, branch).values():
                if (not owned(ev) or ev.branch != branch or ev.erased or ev.retired_at is not None
                        or ev.source_type in OPERATIONAL_SOURCE_TYPES):
                    continue
                if not ev.embedding or (space is not None and not ev.metadata.get("media_embedding")
                        and stored_vector_stale(ev.metadata.get("embedding_space"), space, restamp_unstamped)):
                    due.append(ev)
                elif (ev.modality == "text" and len(ev.content or "") >= SEGMENT_MIN_CHARS
                      and (tenant_id, branch, ev.cid) not in self._segment_vectors):
                    segments.append(ev)
            for group, rows in (("evidence", due), ("evidence_segments", segments)):
                for ev in rotate(rows, attrgetter("cid")):
                    targets.add(group, {
                        "cid": ev.cid, "user_id": ev.user_id, "source_type": ev.source_type,
                        "content": ev.content, "metadata": ev.metadata, "access_policy": ev.access_policy,
                        "sensitivity": ev.sensitivity,
                    })
                    if targets.full(group):
                        break

            assertions = self.assertions.in_branch(tenant_id, branch).values()
            for item in rotate(
                (a for a in assertions if owned(a) and a.branch == branch and a.status in {"active", "contested"}
                 and pending("assertion", a.id)), attrgetter("id"),
            ):
                targets.add("assertions", projection_record("assertions", item))
                if targets.full("assertions"):
                    break

            for pref in rotate(
                (p for p in self.preferences.values() if owned(p) and p.status == "active"
                 and pending("preference", p.id)), attrgetter("id"),
            ):
                targets.add("preferences", projection_record("preferences", pref))
                if targets.full("preferences"):
                    break

            for group, kind, key, records in (
                ("observations", "observation", "observation_id", self.observations),
                ("knowledge_pages", "knowledge_page", "page_id", self.knowledge_pages),
            ):
                records_due = (
                    (oid, row) for (t, oid, b), row in records.items()
                    if t == tenant_id and b == branch and (user_id is None or row.get("user_id") == user_id)
                    and row.get("status", "active") == "active" and pending(kind, oid)
                )
                for oid, row in rotate(records_due, itemgetter(0)):
                    targets.add(group, {**row, key: oid})
                    if targets.full(group):
                        break

    def _update_source_metadata(self, tenant_id, cid, patch, branch, actor, source):
        key = self._evidence_key(tenant_id, branch, cid)
        ev = self.evidence.get(key)
        if ev is None or ev.erased:
            return False
        # The caller, retained source and retained audit record must own independent values.
        updated, diff, scrub = metadata_update(ev.metadata, copy.deepcopy(patch), branch, ev.source_type)
        diff["patch"] = copy.deepcopy(diff["patch"])
        with self._evidence_mutation_guard(key) as stage:
            if ev.metadata.get("embedding_space") != updated.get("embedding_space"):
                self._segment_vectors.pop((tenant_id, branch, cid), None)
            ev.metadata = updated
            self._audit(tenant_id, actor, "update_evidence_metadata", cid, diff, source=source,
                        trust_tier=ev.trust_tier, capability_tags=ev.capability_tags)
            if scrub:
                self._scrub_automatic_knowledge(tenant_id, branch, {cid}, stage=stage)
            self._persist_source_change((tenant_id, "evidence", branch, cid))
        return True

    def _change_source_status(self, tenant_id, cid, branch, change):
        key = self._evidence_key(tenant_id, branch, cid)
        ev = self.evidence.get(key)
        if ev is None or ev.erased or ev.retired_at is not None:
            return False
        if not change.retiring and int(ev.trust_tier) != change.expected:
            return False
        with self._evidence_mutation_guard(key) as stage:
            if change.retiring:
                ev.retired_at = utc_now()
            else:
                ev.trust_tier = change.target
            self._scrub_automatic_knowledge(tenant_id, branch, {cid}, models=change.retiring, stage=stage)
            change.audit(self._audit, tenant_id, cid=cid, tier=ev.trust_tier, tags=ev.capability_tags)
            self._persist_source_change((tenant_id, "evidence", branch, cid))
        return True

    def _backfill_source_privacy(self, tenant_id, cid, branch, actor, source, prepare):
        key = self._evidence_key(tenant_id, branch, cid)
        ev = self.evidence.get(key)
        if ev is None or ev.erased:
            return False
        plan = prepare(ev.sensitivity, ev.access_policy, ev.metadata, ev.source_type)
        with self._evidence_mutation_guard(key) as stage:
            ev.sensitivity = plan.target_sensitivity
            ev.access_policy = plan.access_policy
            ev.metadata = plan.metadata
            if plan.clear_embedding:
                ev.embedding = None
                self._segment_vectors.pop((tenant_id, branch, cid), None)
            self._audit(tenant_id, actor, "backfill_evidence_privacy", cid, plan.audit_diff,
                        source=source, trust_tier=ev.trust_tier, capability_tags=ev.capability_tags)
            self._scrub_automatic_knowledge(tenant_id, branch, {cid}, stage=stage)
            self._persist_source_change((tenant_id, "evidence", branch, cid))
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
        stage=None,
    ) -> None:
        """Close matching edges along with the assertion they describe."""
        if valid_to is None:
            return
        rows = self.relations.in_branch(tenant_id, branch).values()
        for rel in superseded_relations(rows, subject, predicate, obj, valid_to, source_evidence_cids):
            if stage is not None:
                stage.watch(rel)
            rel.valid_to = valid_to

    def _invalidate_item_vector(self, stage, key):
        for table in (self._item_embeddings, self._item_embedding_spaces):
            if key in table:
                stage(table, key, None)

    def _upsert_assertion_core(
        self,
        assertion: Assertion,
        branch: str = "main",
        *,
        now: datetime | None = None,
        audit: bool = True,
        persist: bool = True,
        reopen: bool = False,
        replay=None,
    ) -> str:
        """The body of ``upsert_assertion``."""
        with self._lock, self._memory_write() as stage:
            self._require_branch(branch, assertion.tenant_id)
            incoming = _share_sources(prepare_write(assertion, "assertion", branch))
            hold_assertion_closure(incoming, self.assertions.get(
                self._branch_key(incoming.tenant_id, branch, incoming.id)), reopen=reopen, replay=replay)
            cited = {cid: self._evidence_row(incoming.tenant_id, branch, cid) for cid in incoming.source_evidence_cids}
            strip_erased_citations(incoming, {cid for cid, ev in cited.items() if ev is not None and ev.erased},
                                   {cid: ev.content for cid, ev in cited.items() if ev is not None and not ev.erased})
            _share_sources(incoming)
            # The transition replaces complete fields on active peers. Keep the
            # original records for rollback, including a superseded user's wording.
            records = self.assertions
            peers = records.peers(incoming.tenant_id, branch, incoming.subject,
                                  assertion_predicate_key(incoming.predicate)[0])
            holders = [stage.watch(item) for item in peers.values()
                       if item.user_id == incoming.user_id and item.scope == incoming.scope
                       and item.status in {"active", "contested"}]
            result_id, inserted, emitted_audits = upsert_assertion_transition(
                incoming,
                branch,
                holders=holders, replay=replay,
                sync_relations=lambda subj, pred, obj, vt, src_cids: self._sync_relation_supersession(
                    tenant_id=incoming.tenant_id,
                    branch=branch,
                    subject=subj,
                    predicate=pred,
                    obj=obj,
                    valid_to=vt,
                    source_evidence_cids=src_cids, stage=stage,
                ),
                apply_reality_monitoring=self._apply_projection_reality_monitoring,
                policy=self.policy,
                corroborate=lambda cids: self._independent_corroboration_report(
                    tenant_id=incoming.tenant_id, branch=branch, source_evidence_cids=cids,
                ),
                invalidate_vector=lambda a: self._invalidate_item_vector(stage, ("assertion", a.tenant_id, branch, a.id)),
                now=now,
                audit=audit,
                row_snapshot=_row_snapshot,
                union_sources=_union_sorted_sources,
            )
            if inserted is not None:
                key = self._branch_key(inserted.tenant_id, branch, inserted.id)
                previous = self.assertions.get(key)
                if previous is not None and (previous.subject, previous.predicate, previous.object) != (
                    inserted.subject, inserted.predicate, inserted.object
                ):
                    self._invalidate_item_vector(stage, ("assertion", inserted.tenant_id, branch, inserted.id))
                stage(records, key, inserted)
                if replay and replay.same_fact(inserted):
                    origin = ("assertion", inserted.tenant_id, replay.source.branch, replay.source.id)
                    model = self.adapters.embedding
                    if (self._item_embedding_spaces.get(origin) == embedding_space_id(model)
                            and len(self._item_embeddings.get(origin, ())) == getattr(model, "dims", None)
                            and source_embedding_partition(
                                lambda ids: {cid: self._evidence_row(inserted.tenant_id, branch, cid) for cid in ids},
                                inserted.source_evidence_cids, partition=assertion_vector_partition(inserted),
                            ) != "none"):
                        self._copy_assertion_embedding(inserted.tenant_id, replay.source.branch, branch, inserted.id, stage)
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
        item = _share_sources(prepare_relation(relation, branch))
        with self._lock, self._memory_write() as stage:
            self._require_branch(branch, relation.tenant_id)
            key = self._branch_key(item.tenant_id, branch, item.id)
            existing = self.relations.get(key)
            strip_erased_relation_sources(item, self._erased_on(item.tenant_id, branch, item.source_evidence_cids),
                                          existing)
            _share_sources(item)
            if existing == item:
                return item.id
            stage(self.relations, key, item)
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

    def _store_belief_link(self, item: Justification | Contradiction, kind: str, diff: dict) -> str:
        with self._lock, self._memory_write() as stage:
            if isinstance(item, Contradiction):
                self.contradictions = indexed(self.contradictions, kind)
                records = self.contradictions
                for row in records.peers(*contradiction_group(item)).values():
                    if row.status == "open":
                        return row.id
            else:
                records = self.justifications
            if item.id in records and records[item.id].tenant_id != item.tenant_id:
                raise ValueError(f"{kind} id belongs to another tenant")
            stage(records, item.id, clone_record(item))
            self._audit(item.tenant_id, "engine", f"add_{kind}", item.id, diff, source=kind)
            self._persist_source_change(False)
            return item.id

    def add_preference(self, preference: Preference) -> str:
        with self._lock, self._memory_write() as stage:
            pref = prepare_write(preference, "preference")
            check_preference_owner(pref, self.preferences.get(pref.id))
            strip_erased_preference_sources(pref, self._erased_on(pref.tenant_id, "main", pref.source_evidence_cids))
            # Build the replay index on the first local write. Read-only scan oracles stay lean.
            self.preferences = indexed(self.preferences, "preference")
            apply_preference_replay(pref, self.preferences.peers(*preference_group(pref)).values())
            previous = self.preferences.get(pref.id)
            if previous is not None and not preference_vector_current(previous, pref):
                self._invalidate_item_vector(stage, ("preference", pref.tenant_id, "*", pref.id))
            stage(self.preferences, pref.id, pref)
            self._audit(
                pref.tenant_id,
                "engine",
                "add_preference",
                pref.id,
                preference_audit(pref),
                source="preference",
                trust_tier=0 if pref.explicit else None,
            )
            self._persist()
            return pref.id

    def _hash_projection(self, native, templates, dims):
        series = getattr(self, "_trial_indexes", None)
        if series is None or templates.evidence_count < 128:
            return native(text_kernels.hashing_index_rows(templates, dims), dims)
        # Trials authorize fresh rows before this point. Keep numeric postings
        # only for the exact ordered evidence texts and their opt-out mask.
        at = templates.evidence_count
        sources = templates[:at]
        keys = [text_sha(value) if value is not None else None
                for value in map(text_kernels.hashing_text, sources)]
        cached = series.get("hashing")
        if cached and cached[:2] == (dims, keys):
            prefix = cached[2]
        else:
            prefix = native(text_kernels.hashing_index_rows(sources, dims), dims)
            series["hashing"] = dims, keys, prefix
        if at == len(templates):
            return prefix
        tail = native(text_kernels.hashing_index_rows(templates[at:], dims), dims)
        return _TrialHashes(prefix, tail, at)

    def _indexed_hashing_rows(
        self, query: list[float], templates: _ScanRows, k: int, filt: dict[str, Any],
    ) -> Iterator[tuple[float, Hit, bool]] | None:
        """Index only a complete, reusable projection with no stored vectors to override."""
        native = getattr(text_kernels.NATIVE, "NativeHashingIndex", None)
        if native is None or k < 0 or len(templates) < 128 or not _candidate_memo_enabled():
            return None
        dims, reuse = len(query), self.adapters.reuse_stored_embeddings
        cached = templates.hashing_index
        if cached is not None and cached[:2] == (dims, reuse):
            index = cached[2]
        else:
            stored = reuse and any(self._stored_embedding_value(hit, filt) is not None for hit in templates)
            index = None if stored else self._hash_projection(native, templates, dims)
            templates.hashing_index = dims, reuse, index
        if index is None:
            return None
        return ((score, templates[i], False) for i, score in index.top_k(query, min(k, len(templates))))

    def _hashing_scores(
        self, query_vec: list[float], templates: Sequence[Hit], filt: dict[str, Any],
    ) -> Iterator[tuple[float, Hit, bool]]:
        sparse = SparseCosine(query_vec)
        dims = int(self.adapters.embedding.dims)
        for template in templates:
            stored = self._stored_embedding_value(template, filt)
            if stored is not None:
                score = cosine(query_vec, stored)
            elif self.adapters.embed_missing_on_read and template.metadata.get("embedding_partition") != "none":
                score = sparse.hashing(template.text, dims)
            else:
                continue
            if score > 0:
                yield score, template, stored is not None

    def vector_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]:
        adapters = self.adapters
        if k == 0 or not (adapters.reuse_stored_embeddings or adapters.embed_missing_on_read):
            return []
        query_vec = embed_query(adapters.embedding, query)
        templates = self._candidate_templates(filt)
        background = None if is_hashing_embedding_provider(adapters.embedding) else []
        mode = None
        if type(adapters.embedding) is HashingEmbeddingProvider:
            if not self._segment_vectors and adapters.embed_missing_on_read:
                indexed = self._indexed_hashing_rows(query_vec, templates, k, filt)
                if indexed is not None:
                    hits = _ranked_template_hits(indexed, None, getattr(templates, "finish", None))
                    return self._mark_retrieved_text_as_data(hits)
            rows = self._hashing_scores(query_vec, templates, filt)
        else:
            # Scope the index to the exact readable rows and their authorization deadline.
            quantize = len(templates) >= 64 and (
                filt.get("quantized_prefilter") or getattr(self.policy, "quantized_prefilter", False)
            )
            space = embedding_space_id(adapters.embedding) if quantize else None
            projection = templates.quantized if quantize else None
            if (projection is None or projection.adapters is not adapters
                    or projection.space != space or projection.index.dims != len(query_vec)):
                # A thin canary applies its child branch before looking up stored vectors.
                candidates = [templates.clone(row) for row in templates] if hasattr(templates, "finish") else templates
                vectors, stored = self._resolve_vectors(candidates, filt)
                projection = templates.index_vectors(adapters, space, len(query_vec), stored, vectors) if quantize else None
            if projection is None:
                rows = _score_vectors(query_vec, templates, vectors, stored, background)
            else:
                mode = filt.get("quantized_mode")
                if mode not in {"exact", "int8_rescore", "binary_int8_rescore"}:
                    mode = "auto"
                rows = projection.search(query_vec, templates, k, mode, self._segment_vectors)
                if background is not None:
                    background = [(cid, cosine(query_vec, v)) for cid, v in projection.background]
        best = self._segment_matches(query_vec, filt, self._segment_vectors, templates) if self._segment_vectors else None
        return self._finish_dense_search(query, templates, rows, k, filt, best, background, quantized=mode)

    def _finish_dense_search(self, query, templates, rows, k, filt, best, background, *, sqlite=None, quantized=None):
        hits = _ranked_template_hits(rows, k, getattr(templates, "finish", None), segments=best, quantized=quantized)
        if not self.adapters.embed_missing_on_read:
            from .dense_projection import expand_source_vectors

            hits = expand_source_vectors(
                self if sqlite is None else sqlite, query, hits, templates, k, filt,
                oracle=self if sqlite is not None else None,
            )
        if background is not None:
            bg = dense_background(background)
            for hit in hits:
                hit.metadata.update(bg)
        return self._mark_retrieved_text_as_data(hits)

    def _segment_matches(
        self, query_vec, filt, segments: Mapping[tuple[str, str, str], Sequence[DenseSegment]], templates, packed=None,
    ):
        if not self.adapters.reuse_stored_embeddings:
            return None
        candidates = range(len(templates))
        if type(templates) is _ScanRows and len(segments) * 2 < len(templates):
            # Restore scan order on ties even when SQLite returned segments by CID.
            positions = templates.evidence_positions
            candidates = sorted({positions[cid] for _, _, cid in segments if cid in positions})
        groups = []
        for index in candidates:
            template = templates[index]
            if template.kind != "evidence":
                continue
            rows = segments.get((template.tenant_id, template.branch, template.id))
            if not rows:
                continue
            # A stored parent in this exact packed projection already passed
            # the same access and space checks. Never infer that from a vector
            # generated on read, or from the existence of segment rows alone.
            if packed is not None and (pos := packed.position(index)) is not None and packed.stored[pos]:
                groups.append((template, rows))
                continue
            ev = self._evidence_row(template.tenant_id, template.branch, template.id)
            if ev and stored_embedding_from_record(
                template, ev, ev.embedding, filt, self.adapters, self.policy.max_sensitivity,
                segment_dims=len(query_vec),
            ) is not None:
                groups.append((template, rows))
        return _best_segments(query_vec, groups) if groups else None

    def _passage_rows(self, filt: dict[str, Any]) -> list[Hit]:
        # On an evidence-only store, dense and passage reads can share the
        # authorized rows. Both passage consumers still apply is_passage.
        if not (self._overlays or self.assertions or self.preferences or self.observations or self.knowledge_pages):
            filt = {key: value for key, value in filt.items() if key != "query_mode"}
        templates = self._candidate_templates(filt)
        return self._candidate_hits(filt) if hasattr(templates, "finish") else templates

    def passage_candidates(self, filt: dict[str, Any]) -> list[Hit]:
        """Every source passage the caller may read. Clone a row before changing it."""
        rows = self._passage_rows({**filt, "query_mode": "passages"})
        return [hit for hit in rows if is_passage(hit)]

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
                        return replace(clone_record(row), branch=branch) if row is not None else None
                else:
                    row = self.assertions.get(key)
                    # SQLite's per-branch scan stores assertions by bare ID.
                    if row is None:
                        row = self.assertions.get(item_id)
                        if row is not None and (row.id != item_id or row.branch != branch):
                            return None
            elif kind == "preference":
                row = self.preferences.get(item_id)
            else:
                return None
            return (
                clone_record(row)
                if row is not None and row.tenant_id == tenant_id
                else None
            )

    def lexical_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]:
        tenant_id = str(filt.get("tenant_id") or "")
        branch = str(filt.get("branch") or "main")
        if filt.get("query_mode") == "passages" and self.adapters.lexical_retriever is None:
            return self._rank_passages(query, k, lambda: self._passage_rows(filt))
        if self.adapters.lexical_retriever is not None:
            return self._lexical_adapter_hits(query, k, filt, tenant_id, branch)
        stats = self._bm25_stats_cache
        templates = self._candidate_templates(filt)
        return self._mark_retrieved_text_as_data(templates.lexical_hits(query, k, stats))

    def _statement_candidates(self, source, previous, lookup):
        # Cache only identifiers. Mutation of a stored row invalidates this
        # shortlist. The caller rechecks custody, expiry and dates each time.
        tenant, branch = source.tenant_id, source.branch
        key = evidence_epoch(), tenant, branch, source.user_id, lookup
        cached, ids = getattr(self, "_statement_ids", (None, None))
        if cached != key or not evidence_caching_safe():
            import re

            possible = re.compile("|".join(lookup.prefixes())).search
            match = lookup.match
            ids = sorted((row.created_at, row.cid) for row in self.evidence.in_branch(tenant, branch).values()
                         if row.actor == "user" and row.user_id == source.user_id and not row.erased
                         and len(row.content) <= 256 and possible(row.content.lower()) and match(row.content))
            if evidence_caching_safe() and evidence_epoch() == key[0]:
                self._statement_ids = key, ids
        for at, cid in reversed(ids):
            if at <= previous.created_at:
                break
            if at < source.created_at and (row := self._evidence_row(tenant, branch, cid)) and row.content != source.content:
                yield cid, row.content

    def _owner_candidates(self, lookup, k, filt):
        rows = self._candidate_templates(filt)
        return [rows.clone(rows[i]) for i in lookup.positions(rows, self, filt)[:k]]

    def _compute_graph_ppr(self, seeds, k, *, as_of, tenant_id, branch, filt, limit=None, snapshot=False):
        graph_filter = filt
        moment = parse_dt(as_of) or utc_now()
        if self.adapters.graph_retriever is not None and tenant_id:
            return self._graph_adapter_hits(seeds, k, moment, graph_filter)
        seed_set = {seed.lower() for seed in seeds}
        limits = search_limits(graph_filter, self.policy)
        include_quarantined, max_trust, max_sensitivity = limits
        security_context_key = _access_context_key(graph_filter)
        graph_memo = (
            None
            if (getattr(self, "_overlays", None) or security_context_key is None
                or not evidence_caching_safe() or not _native_evidence_reader(self))
            else getattr(self, "_graph_ppr_auth_memo", None)
        )
        # Bind the scratch space to this traversal and this authority only.
        security = dict(
            include_quarantined=include_quarantined,
            max_trust=max_trust,
            max_sensitivity=max_sensitivity,
            access_context=graph_filter,
            context_key=security_context_key,
            graph_sources=_GraphSources(self) if graph_memo is not None else None,
        )
        graph_memo_key = None if graph_memo is None else (
            # SQLite replaces this private oracle on every graph or custody
            # change. Building unrelated lexical and vector snapshots also
            # advances the process-wide evidence epoch, even on a plain read.
            self._read_version(),
            None if snapshot else evidence_epoch(),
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
            validity, authorization, graph = cached_graph
            if validity.contains(moment) and authorization.contains(utc_now()):
                graph_memo.move_to_end(graph_memo_key)
            else:
                graph_memo.pop(graph_memo_key, None)
                cached_graph = None

        if cached_graph is None:
            graph = RelationGraph()
            validity = GraphWindow(moment)
            authorization = GraphWindow(utc_now())
            if snapshot and graph_memo is not None:
                # SQLite hydrates only the complete graph ancestry and replaces
                # this private snapshot on custody changes. A grandparent can
                # expire without a write and disconnect an otherwise readable edge.
                for source in self.evidence.values():
                    authorization.cut(evidence_expiry_deadline(source.access_policy, source.metadata))
            # (relation, its branch): a thin canary lists its parent's relations as its own.
            for rel, rel_branch in self._graph_relation_rows(tenant_id, branch):
                if tenant_id is not None and rel.tenant_id != tenant_id:
                    continue
                if branch is not None and rel_branch != branch:
                    continue
                if rel.status != "active":
                    continue
                rel_start, rel_end = parse_dt(rel.valid_from), rel.effective_end
                validity.cut(rel_start)
                validity.cut(rel_end)
                if moment < rel_start or (rel_end is not None and moment >= rel_end):
                    continue
                if graph_memo is not None:
                    authorization.cut(evidence_expiry_deadline(rel.access_policy))
                if graph_memo is not None and not snapshot:
                    for cid in rel.source_evidence_cids:
                        source = self._evidence_row(rel.tenant_id, rel_branch, cid)
                        if source is None:
                            continue
                        if is_derived_evidence(source):
                            # A transitive input may expire without an epoch change.
                            graph_memo = None
                            break
                        authorization.cut(evidence_expiry_deadline(source.access_policy, source.metadata))
                # (trust_tier, sensitivity) or None: all the graph needs. The full security dict -
                # the same function of the same rows - is built only for relations that become hits.
                verdict = self._relation_security_verdict(rel, branch=rel_branch, **security)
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
                graph.add(rel, rel_branch, relation_decision)
            if graph_memo is not None:
                graph_memo[graph_memo_key] = (validity, authorization, graph)
                graph_memo.move_to_end(graph_memo_key)
                while len(graph_memo) > 16:
                    graph_memo.popitem(last=False)

        def hit_security(rel: Relation, rel_branch: str) -> dict[str, Any] | None:
            return self._relation_hit_security(rel, branch=rel_branch, **security)

        hits, emitted_relations = graph.search(seed_set, k, resolve=hit_security, limit=limit)
        # Live-only supporting-evidence lifting: when remaining slots < k exist, lift
        # readable citing evidence from emitted relations so multi-hop graph hits carry
        # full evidence context into RRF/reranking (skipped when as_of is pinned to avoid
        # leaking post-change evidence into historical queries).
        if limit is None and as_of is None and len(hits) < k and emitted_relations:
            seen_evidence_cids: set[str] = set()
            include_operational = bool(graph_filter.get("include_operational", False))
            for rel, rel_branch, rel_score in emitted_relations:
                for cid in rel.source_evidence_cids:
                    if not cid or cid in seen_evidence_cids:
                        continue
                    ev = self._evidence_row(rel.tenant_id, rel_branch, cid)
                    if ev is None or ev.erased or ev.tenant_id != rel.tenant_id or ev.branch != rel_branch:
                        continue
                    if not include_operational and ev.source_type in OPERATIONAL_SOURCE_TYPES:
                        continue
                    hit = self._project_evidence(ev, graph_filter, limits, source_id=cid, relation_id=rel.id)
                    if hit is None:
                        continue
                    seen_evidence_cids.add(cid)
                    hit.score = float(rel_score) * 0.90
                    hits.append(hit)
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
            stamp = utc_now()
            assertions_map, evidence_map = {}, {}
            visits = 0
            for (tenant, branch), (counts, cids) in retrieval_access_refs(hits).items():
                for ident, count in counts.items():
                    item = self.assertions.get(self._branch_key(tenant, branch, ident))
                    if item is None:
                        continue
                    assertions_map[tenant, branch, ident] = item
                    item.last_accessed = stamp
                    item.access_count += count
                    visits += count
                    cids.update(str(cid) for cid in item.source_evidence_cids if cid)
                for cid in cids:
                    ev = self._evidence_row(tenant, branch, cid)
                    if ev is not None and not ev.erased:
                        if self._source_transaction_state is not None:
                            self._preserve_source(self._evidence_key(tenant, branch, cid))
                        ev._mark_access(next_access_lifecycle(ev.metadata, stamp))
                        evidence_map[tenant, branch, cid] = ev
            result = {"assertions": visits, "evidence": len(evidence_map)}
            if result["assertions"] or result["evidence"]:
                # Access marks are lifecycle telemetry, not source content: keep them
                # in memory and let the next real write (or close) persist them.
                self._store_version = getattr(self, "_store_version", 0) + 1
                self._access_marks_dirty = True
                # Only access marks changed. Keep each policy scope and its original
                # expiry deadline, without promoting entries from earlier writes.
                if getattr(self, "_candidate_memo", None):
                    with self._candidate_memo_lock:
                        for key, (deadline, templates) in list(self._candidate_memo.items()):
                            if key[2] != self._store_version - 1:
                                continue
                            scope = key[:2]
                            updated = _refresh_access_templates(
                                templates,
                                {k[2]: e for k, e in evidence_map.items() if k[:2] == scope},
                                {k[2]: a for k, a in assertions_map.items() if k[:2] == scope},
                            )
                            new_key = (*scope, self._store_version, *key[3:])
                            del self._candidate_memo[key]
                            self._candidate_memo[new_key] = (deadline, updated)
                            if key in self._candidate_memo_filts:
                                self._candidate_memo_filts[new_key] = self._candidate_memo_filts.pop(key)
            return result

    def _graph_adapter_security(self, groups, context):
        quarantine, trust, sensitivity = search_limits(context, self.policy)
        for ids in groups:
            rel = Relation(context["tenant_id"], "", "", "", branch=context["branch"], source_evidence_cids=list(ids))
            groups[ids] = self._relation_hit_security(
                rel, branch=rel.branch, include_quarantined=quarantine, max_trust=trust,
                max_sensitivity=sensitivity, access_context=context,
            )
        return groups

    def _relation_hit_security(self, relation: Relation, **scope) -> dict[str, Any] | None:
        """Security and corroboration of a relation hit, derived from its cited rows."""
        return self._relation_security_memoised(relation, full=True, **scope)

    def _relation_security_verdict(self, relation: Relation, **scope) -> tuple[int, int] | None:
        """Apply the same checks without building a corroboration report."""
        return self._relation_security_memoised(relation, full=False, **scope)

    def _relation_security_memoised(
        self,
        relation: Relation,
        *,
        branch: str,
        include_quarantined: bool,
        max_trust: int,
        max_sensitivity: int,
        full: bool,
        access_context: dict[str, Any] | None = None,
        context_key: str | None = None,
        graph_sources: _GraphSources | None = None,
    ) -> Any:
        if context_key is None:
            context_key = _access_context_key(access_context)
        source = relation.source_evidence_cids
        caching = type(source) is CidList and context_key is not None and evidence_caching_safe()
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
        entry = memo.get(memo_key) if caching else None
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
            graph_sources=graph_sources,
        )
        if caching and cacheable and evidence_epoch() == epoch:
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
        graph_sources: _GraphSources | None,
    ) -> tuple[Any, bool]:
        """Build a visibility verdict or full corroboration report in citation order."""
        source_cids = relation.source_evidence_cids
        if not source_cids or not valid_citations(source_cids):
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
                graph_sources=graph_sources,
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
        graph_sources: _GraphSources | None,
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
            if entry is None and graph_sources is not None:
                entry = graph_sources.rows.get(key)
            if entry is not None and entry[0] is ev and entry[1] == epoch:
                return entry[2]
        facts = self._security_row_facts_compute(
            ev,
            tenant_id=tenant_id,
            include_quarantined=include_quarantined,
            access_context=access_context,
            graph_sources=graph_sources,
        )
        if caching and evidence_epoch() == epoch:
            if facts.expires:
                if graph_sources is not None and not graph_sources.timed:
                    graph_sources.rows[key] = (ev, epoch, facts)
                return facts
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
        graph_sources: _GraphSources | None,
    ) -> _RowSecurity:
        facts = _RowSecurity()
        # Ancestor policies may expire independently. Do not memoize derived
        # security facts beyond this operation without their entire closure.
        timed = _policy_expires(ev.access_policy, ev.metadata)
        if graph_sources is not None:
            graph_sources.timed = timed
        facts.expires = timed or is_derived_evidence(ev)
        if not derived_evidence_readable(
            graph_sources or self,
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
        if not decision.allowed or decision.redacted:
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
        cid = ev.cid or ""
        reason = corroboration_rejection(ev, reality_class)
        facts.counts_self_generated = reason in {"not_grounded:self_generated", "not_grounded:simulated"}
        root = independent_source_key_from_evidence(ev)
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
        facts.weight, facts.accepted = source_vote(cid, root, facts.trust_tier)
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

    def _standing_sources(self, hits):
        for hit in hits:
            cids = self._standing_cids(hit)
            yield cids, self._independent_corroboration_report(
                tenant_id=hit.tenant_id, branch=hit.branch, source_evidence_cids=cids,
            )

    def _independent_corroboration_report(
        self,
        *,
        tenant_id: str,
        branch: str,
        source_evidence_cids: list[str],
    ) -> dict[str, Any]:
        """Independent-corroboration report over the evidence rows the CIDs resolve to."""
        ids = _source_set(source_evidence_cids)
        key = ids, tenant_id, self._evidence_resolution_branch(tenant_id, branch)
        epoch = evidence_epoch()
        memo = self._corroboration_memo if evidence_caching_safe() else None
        entry = memo.get(key) if memo is not None else None
        if entry is not None and entry[0] == epoch:
            report = entry[1]
        else:
            rows, missing = [], []
            for cid in sorted(ids):
                ev = self._evidence_row(tenant_id, branch, cid)
                if ev is None:
                    missing.append(cid)
                else:
                    rows.append(ev)
                    # A clock boundary can change this vote without a store mutation.
                    if memo is not None and _policy_expires(ev.access_policy, ev.metadata):
                        memo = None
            report = self._independent_corroboration_report_from_evidence(rows, missing_cids=missing)
            if memo is None or evidence_epoch() != epoch:
                return report
            memo.pop(key, None)
            memo[key] = epoch, report
            while len(memo) > _SET_MEMO_SIZE:
                del memo[next(iter(memo))]
        return {
            **report,
            "accepted_corroborators": [row.copy() for row in report["accepted_corroborators"]],
            "rejected_corroborators": [row.copy() for row in report["rejected_corroborators"]],
        }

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

    def _forget(
        self, tenant_id: str, cid: str, branch: str, requested_by: str, erasure_mode: ErasureMode | str,
        *, owner_id: str | None = None,
    ) -> dict[str, Any]:
        mode = ErasureMode(erasure_mode)
        with self._lock:
            key = self._evidence_key(tenant_id, branch, cid)
            ev = self.evidence.get(key)
            if not ev or (owner_id is not None and owner_id != ev.user_id):
                return self._forget_miss(tenant_id, cid, mode, absent=ev is None)
            candidates = (
                (item.cid, item.metadata, item.source_type)
                for item in self.evidence.in_branch(tenant_id, branch).values()
                if item.tenant_id == tenant_id and item.branch == branch and item.cid and not item.erased
            )
            derived_cids, retained_derived, cascade = prepare_evidence_erasure(cid, candidates, mode, requested_by)
            affected_cids = {cid, *derived_cids}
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
            hard_delete = mode is ErasureMode.HARD_DELETE_LEGAL
            hashes = {}
            for erased_cid in (cid, *derived_cids):
                source_key = self._evidence_key(tenant_id, branch, erased_cid)
                original = self.evidence.get(source_key)
                if original is None:
                    continue
                if self._journal_dir is not None:
                    hashes[erased_cid] = erasure_tombstone_hash(original.content, tenant_id, original.user_id)
                if hard_delete:
                    del self.evidence[source_key]
                else:
                    self._preserve_source(source_key)
                    original.content = ""
                    original.erased = True
                    original.embedding = None
                    original.metadata = erased_metadata(original.metadata)
                self._temporal_anchors_cache().pop(source_key, None)
                self._temporal_intervals_cache().pop(source_key, None)
                self._segment_vectors.pop((tenant_id, branch, erased_cid), None)
            for retained_cid, metadata in retained_derived.items():
                source_key = self._evidence_key(tenant_id, branch, retained_cid)
                if retained := self.evidence.get(source_key):
                    self._preserve_source(source_key)
                    retained.metadata = metadata
            for document_id, document in list(self.document_records.items()):
                if document_id[:2] == (tenant_id, branch):
                    scrubbed = scrub_document_record(document, affected_cids)
                    if scrubbed is not None:
                        self.document_records[document_id] = scrubbed
            self._scrub_automatic_knowledge(tenant_id, branch, affected_cids, models=True)
            retracted_observations: list[str] = []
            histories = []
            predecessors = []
            for obs_key, row in self.observations.items():
                if obs_key[0] != tenant_id or obs_key[2] != branch:
                    continue
                if not affected_cids.isdisjoint(direct_citations(row)):
                    obs = Observation.from_dict(row)
                    if erase_observation_for_sources(obs, affected_cids):
                        self.observations[obs_key] = obs.to_dict()
                        self._replace_item_vector(("observation", tenant_id, branch, obs_key[1]), None)
                        retracted_observations.append(obs_key[1])
                        continue
                if row.get("superseded_by"):
                    predecessors.append((obs_key[1], row["superseded_by"]))
                if row.get("contradiction_history"):
                    histories.append((obs_key, row))
            removed = set(retracted_observations)
            blocked = removed | {oid for oid, target in predecessors if target in removed}
            for obs_key, row in histories:
                history = row["contradiction_history"]
                kept = remaining_snapshots(history, blocked, affected_cids)
                if len(kept) != len(history):
                    self.observations[obs_key] = {**row, "contradiction_history": kept,
                                                  "version": row["version"] + 1, "updated_at": dt_to_json(utc_now())}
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
                "erased_knowledge_pages": [],
            }
            for intention_key, intention in list(self.intentions.items()):
                if intention.tenant_id != tenant_id:
                    continue
                if not affected_cids.intersection(intention.evidence_ids):
                    continue
                self.intentions.pop(intention_key, None)
                propagated["removed_intentions"].append(intention.intention_id)
            propagated["standing_cascade"] = cascade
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
                    self._replace_item_vector(("assertion", tenant_id, branch, assertion.id), None)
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
            for page in erase_manual_knowledge_pages(
                [r for (t, _, b), r in self.knowledge_pages.items() if t == tenant_id and b == branch],
                affected_cids, propagated,
            ):
                self.knowledge_pages[(tenant_id, page["page_id"], branch)] = page
                self._replace_item_vector(("knowledge_page", tenant_id, branch, page["page_id"]), None)
                propagated["erased_knowledge_pages"].append(page["page_id"])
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
                    self._replace_item_vector(("preference", tenant_id, "*", preference.id), None)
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
                self._working_sources(tenant_id, (working,)).refresh(working)
            for working_key, _ in working_removals:
                self.working_memory.pop(working_key, None)
            log = ErasureLog(tenant_id, ev.user_id, cid, affected_cids, propagated, branch, mode)
            logs = [self.audit_log]
            if hard_delete:
                logs.extend((self.deletion_log, self.merge_log))
            for rows in logs:
                for index, row in enumerate(rows):
                    owner = row.get("tenant_id")
                    if owner == tenant_id:
                        rows[index] = log.redact(row, audit=rows is self.audit_log)
                    elif hard_delete and owner in (None, "*"):
                        # Legacy merge reports name a branch, not a tenant. Match only exact source IDs.
                        rows[index] = log.redact(row)
            entry = log.entry(tenant_id, requested_by, mode)
            self.deletion_log.append(entry)
            self._audit(
                tenant_id,
                requested_by,
                "forget",
                log.target,
                {
                    **log.propagated,
                    "erasure_mode": mode.value,
                    "source_type": ev.source_type,
                },
                source=ev.source_type,
                trust_tier=ev.trust_tier,
                capability_tags=ev.capability_tags,
            )
            self._persist()
            if hashes:
                # The tenant journal can discard the text only after its last live branch does.
                live = {r.cid for r in self.evidence.of_tenant(tenant_id).values() if not r.erased}
                erased_at = utc_now().isoformat()
                for erased_cid, digest in hashes.items():
                    if erased_cid not in live:
                        self._write_source_journal("purge" if hard_delete else "tombstone", {
                            "tenant_id": tenant_id, "cid": erased_cid, "salted_hash": digest, "erased_at": erased_at,
                        })
            return {
                "erased": True,
                "cid": cid,
                "erasure_mode": mode.value,
                "propagated": propagated,
            }

    def _mutation_scope(self, tenant_id, branch):
        with self._lock:
            facts = {row.id for row in self.assertions.in_branch(tenant_id, branch).values()
                     if row.id and row.status == "active"}
            live = {row.cid for row in self.evidence.in_branch(tenant_id, branch).values()
                    if row.cid and not row.erased and row.retired_at is None and not is_retired_summary_metadata(row.metadata)}
        return facts, live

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
        def records(items: Iterable[Any]) -> list[dict[str, Any]]:
            return [item.to_dict() for item in items if item.tenant_id == tenant_id]

        def snapshots(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
            return [copy.deepcopy(item) for item in items if item.get("tenant_id") == tenant_id]

        return {
            "tenant_id": tenant_id,
            "evidence": records(item for item in self.evidence.of_tenant(tenant_id).values() if not item.erased),
            "assertions": records(self.assertions.of_tenant(tenant_id).values()),
            "relations": records(self.relations.of_tenant(tenant_id).values()),
            "preferences": records(self.preferences.values()),
            "calibrations": records(self.calibrations.values()),
            "entities": snapshots(self.entities.values()),
            "mental_models": [
                copy_model_json(item) for item in self.mental_models.values() if item["tenant_id"] == tenant_id
            ],
            "documents": snapshots(self.document_records.values()),
            "justifications": records(self.justifications.values()),
            "contradictions": records(self.contradictions.values()),
            "working_memory": records(self.working_memory.values()),
            "observations": snapshots(self.observations.values()),
            "knowledge_pages": snapshots(self.knowledge_pages.values()),
            "audit_log": snapshots(self.audit_log),
            "deletion_log": snapshots(self.deletion_log),
            "merge_log": copy.deepcopy(list(self._merge_history(tenant_id))),
        }

    def _merge_history(self, tenant_id):
        legacy = [item for item in self.merge_log if not item.get("tenant_id")]
        receipts = merge_receipts(legacy, self.audit_log)
        unscoped = None
        for item in self.merge_log:
            owner = item.get("tenant_id")
            if not owner:
                owner = (next(receipts) or {}).get("tenant_id")
                if owner == "*" or (owner is None and "assertion_id_map" not in item):
                    # Some early single-tenant stores wrote only a summary of a global merge.
                    if unscoped is None:
                        unscoped = {a.get("target_id") for a in self.audit_log
                                    if a.get("op") == "merge" and a.get("tenant_id") == "*"
                                    } if self._tenant_ids() == {tenant_id} else set()
                    if item.get("from_branch") in unscoped:
                        owner = tenant_id
            if owner == tenant_id:
                yield merge_payload(item)

    def _record_merge(self, tenant, report):
        data = report.to_dict()
        self.merge_log.append({"tenant_id": tenant, **data})
        self._audit(tenant or "*", "engine", "merge", report.from_branch, data)
        self._persist()

    def _copy_branch_item(self, store, item, key, branch, put=_set_entry):
        """Copy the current representation only when its parent row is new here."""
        clone = clone_record(item)
        clone.branch = branch
        put(store, key, clone)
        if isinstance(item, Evidence):
            spans = self._segment_vectors.get((item.tenant_id, item.branch, item.cid))
            if spans and not item.erased:
                # Segment writes replace the whole list. Never expose it outside the engine.
                put(self._segment_vectors, (item.tenant_id, branch, item.cid), spans)
        elif isinstance(item, Assertion):
            self._copy_assertion_embedding(item.tenant_id, item.branch, branch, item.id, put)

    def branch(
        self, name: str, frm: str = "main", kind: str = "scratch", tenant_id: str | None = None,
    ) -> None:
        with self._lock:
            self._require_branch(frm, tenant_id)
            if self._branch_visible(name, tenant_id):
                return
            if self._overlays and name in self._overlays:
                # An overlay has one owner. Materialize it before another tenant shares the name.
                self._overlay_settle(reset=True)
            documents = self._document_branch_copies(frm, name, tenant_id)
            if not documents and self._overlay_create(name, frm, kind, tenant_id):
                return
            meta = {"from": frm, "kind": kind, "created_at": utc_now().isoformat()}
            if tenant_id is not None:
                meta = change_scope(self.branches.get(name, {}), tenant_id, meta)
            with self._memory_write() as stage:
                stage(self.branches, name, meta)
                for store in (self.evidence, self.assertions, self.relations):
                    for item in store.branch_view(tenant_id, frm).values():
                        ident = item.cid if isinstance(item, Evidence) else item.id
                        if ident:
                            key = self._branch_key(item.tenant_id, name, ident)
                            self._copy_branch_item(store, item, key, name, stage)
                for key, record in documents.items():
                    stage(self.document_records, key, record)
                self._audit(tenant_id or "*", "engine", "branch", name, {"from": frm, "kind": kind})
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
            self._require_branch(frm, tenant_id)
            self._require_branch(into, tenant_id)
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
        with self._memory_write(batch=True) as stage:
            report = MergeReport(frm, into, 0, 0, 0, 0, [])
            for ev in self.evidence.branch_view(tenant_id, frm).values():
                if ev.cid and not ev.erased:
                    key = self._evidence_key(ev.tenant_id, into, ev.cid)
                    if key not in self.evidence:
                        self._copy_branch_item(self.evidence, ev, key, into, stage)
                        report.evidence_added += 1
            rows = list(self.assertions.branch_view(tenant_id, frm).values())
            absorbed = replay_assertions(
                report, rows, {}, scope_of(self.branches[frm], tenant_id).get("created_at"),
                lambda row, replay: self._upsert_assertion_core(row, into, replay=replay),
            )
            if absorbed:
                for row in rows:
                    key = self._branch_key(row.tenant_id, into, report.assertion_id_map[row.id])
                    if (dest := self.assertions.get(key)) is not None:
                        remap_assertion_links(stage.watch(dest), absorbed)
            for rel in list(self.relations.branch_view(tenant_id, frm).values()):
                self._merge_relation(rel, into, stage, report)
            for key, record in document_copies.items():
                stage(self.document_records, key, record)
            self._record_merge(tenant_id, report)
            return report

    def _merge_relation(self, rel, into, stage, report):
        if rel.status != "active":
            return
        if erased := self._erased_on(rel.tenant_id, into, rel.source_evidence_cids):
            rel = clone_record(rel)
            if strip_erased_relation_sources(rel, erased):
                return  # every source it cites is erased on ``into``: nothing of it lands
        peers = self.relations.peers(rel.tenant_id, into, rel.source, rel.predicate, rel.target)
        winner, redundant = _merge_relation_overlap_component(rel, [stage.watch(p) for p in peers.values()])
        if winner is not None:
            for peer in redundant:
                stage(self.relations, self._branch_key(peer.tenant_id, into, peer.id), None)
            return
        cloned = clone_record(rel)
        cloned.branch = into
        target_key = self._branch_key(cloned.tenant_id, into, cloned.id)
        if target_key in self.relations:
            cloned.id = new_id()
            target_key = self._branch_key(cloned.tenant_id, into, cloned.id)
        stage(self.relations, target_key, cloned)
        report.relations_added += 1
        return target_key

    def _copy_assertion_embedding(self, tenant_id, parent, branch, item_id, put=_set_entry):
        origin = ("assertion", tenant_id, parent, item_id)
        if vector := self._item_embeddings.get(origin):
            key = ("assertion", tenant_id, branch, item_id)
            put(self._item_embeddings, key, list(vector))
            put(self._item_embedding_spaces, key, self._item_embedding_spaces.get(origin))

    def _discard_branch_derived(self, branch, tenant_id, put=_set_entry):
        self._projection_order.clear()
        for table, owner, name in (
            (self._item_embeddings, 1, 2), (self._item_embedding_spaces, 1, 2), (self._segment_vectors, 0, 1),
            (self.mental_models, 0, 1), (self.document_records, 0, 1),
            (self.observations, 0, 2), (self.knowledge_pages, 0, 2),
        ):
            for key in [k for k in table if k[name] == branch and (tenant_id is None or k[owner] == tenant_id)]:
                put(table, key, None)

    def discard(self, branch: str, tenant_id: str | None = None) -> None:
        if branch == "main":
            raise ValueError("main branch cannot be discarded")
        with self._lock, self._memory_write() as stage, self._overlay_context():
            self._require_branch(branch, tenant_id)
            removed = {(a.tenant_id, a.id) for a in self.assertions.branch_view(tenant_id, branch).values()}
            overlay = self._overlays.get(branch) if self._overlays else None
            if overlay:
                self._overlay_drop(branch, overlay.tenant_id, stage)
            else:
                self._discard_branch_derived(branch, tenant_id, stage)
                stores = self.evidence, self.assertions, self.relations
                for store in stores:
                    for key in list(store.branch_view(tenant_id, branch)):
                        stage(store, key, None)
                meta = self.branches[branch]
                remaining = set(meta.get("tenants") or ()) - {tenant_id}
                keep = tenant_id is not None and (
                    remaining or any(store.in_any_branch(branch) for store in stores)
                    or any(key[1] == branch for table in (self.mental_models, self.document_records) for key in table)
                )
                stage(self.branches, branch, (change_scope(meta, tenant_id) or meta) if keep else None)
            if removed:
                removed.difference_update((a.tenant_id, a.id) for a in self.assertions.select(tenant_id).values())
            if removed:
                for key, row in list(self.justifications.items()):
                    if ((row.tenant_id, row.assertion_id) in removed
                            or any((row.tenant_id, dep) in removed for dep in row.dependency_ids)):
                        stage(self.justifications, key, None)
                for key, row in list(self.contradictions.items()):
                    if (row.tenant_id, row.a) in removed or (row.tenant_id, row.b) in removed:
                        stage(self.contradictions, key, None)
            self._audit(tenant_id or "*", "engine", "discard", branch, {})
            self._persist()
            if overlay:
                self.overlay_stats["discarded"] += 1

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
        return [templates.clone(row) for row in templates]

    def retrieval_channels_fit_one_batch(self, width: int) -> bool:
        """Local CPU channels need no worker handoff for a single candidate batch."""
        return len(self._evidence_items) + len(self._assertion_items) + len(self._relation_items) <= width

    def _candidate_memo_key(self, filt: dict[str, Any]) -> tuple[Any, ...]:
        obs_store = getattr(self, "observations", None)
        kp_store = getattr(self, "knowledge_pages", None)
        return (
            filt.get("tenant_id"),
            filt.get("branch", "main"),
            *self._read_version(),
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

    def _extend_candidates(self, key: tuple, filt: dict[str, Any], now: datetime):
        """After uninterrupted inserts, only new evidence needs projecting.

        A previously absent source may unlock a summary or assertion. Rebuild
        such projections, and any whose scope, policy or clock boundary changed.
        """
        start, end = self._append_window
        if end != key[2] or self._overlays or (filt.get("include_synthesized") and (key[7] or key[8])):
            return None
        with self._candidate_memo_lock:
            for old in reversed(self._candidate_memo):
                if (start <= old[2] < end and old[:2] == key[:2] and old[3] == key[3]
                        and old[5:] == key[5:] and key[4] - old[4] == end - old[2]):
                    break
            else:
                return None
            deadline, rows = self._candidate_memo.pop(old)
            self._candidate_memo_filts.pop(old, None)
        if rows.unresolved_sources or (deadline is not None and now >= deadline):
            return None
        added = [ev for ev in islice(reversed(self.evidence.values()), end - old[2])
                 if ev.tenant_id == key[0] and ev.branch == key[1]]
        if self._store_version != end or len(self.evidence) != key[4]:
            return None
        added.reverse()
        for ev in added:
            expiry = evidence_expiry_deadline(ev.access_policy, ev.metadata)
            if expiry and now < expiry and (deadline is None or expiry < deadline):
                deadline = expiry
        extra = self._candidate_hits_uncached(
            filt, evidence_items=added, assertion_items=(), include_preferences=False,
        )
        if not extra and not extra.unresolved_sources:
            return deadline, rows
        combined = rows.with_evidence(extra, reuse_hashes=not any(ev.embedding for ev in added))
        combined.unresolved_sources = extra.unresolved_sources
        return deadline, combined

    def _candidate_templates(self, filt: dict[str, Any]) -> _ScanRows:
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
        memo = self._candidate_memo
        key = self._candidate_memo_key(filt)
        now = utc_now()
        cached: _ScanRows | None = None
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
                key = self._candidate_memo_key(filt)
                now = utc_now()
        if cached is None:
            try:
                updated = self._extend_candidates(key, filt, now)
                if updated is not None:
                    deadline, cached = updated
                else:
                    cached = self._candidate_hits_uncached(filt)
                    deadline = self._candidate_memo_deadline(key[0], key[1], now)
                # A revocation or expiry during this scan also affects its first reader.
                if (deadline is not None and utc_now() >= deadline) or key != self._candidate_memo_key(filt):
                    return self._candidate_hits_uncached(filt)
                with self._candidate_memo_lock:
                    if memo is not self._candidate_memo:
                        return cached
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
        for record in chain(
            self.evidence.in_branch(tenant_id, branch).values(),
            self.assertions.in_branch(tenant_id, branch).values(),
            self.preferences.values(),
        ):
            if record.tenant_id != tenant_id or getattr(record, "branch", branch) != branch:
                continue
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

    def _project_evidence(
        self, ev: Evidence, filt: dict[str, Any], limits: tuple[bool, int, int],
        *, candidates: _ScanRows | None = None, source_id: str = "", relation_id: str = "",
    ) -> Hit | None:
        """Project an in-scope row for a candidate scan or a live graph citation."""
        include_quarantined, max_trust, max_sensitivity = limits
        if ev.trust_tier > max_trust or ev.sensitivity > max_sensitivity:
            return None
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
            return None
        if not include_quarantined and ev.metadata.get("quarantine_reason"):
            return None
        if is_retired_summary_metadata(ev.metadata):
            return None
        if candidates is not None and is_textless_media_without_vector(ev.content, ev.modality, ev.metadata):
            return None
        scope = EmbeddingScope() if candidates is not None else None
        if not derived_evidence_readable(
            self,
            ev,
            tenant_id=ev.tenant_id,
            branch=ev.branch,
            filt=filt,
            policy=self.policy,
            embedding=scope,
        ):
            if candidates is not None:
                candidates.unresolved_sources = True
            return None
        text, privacy_metadata = apply_text_redactions(
            evidence_hit_text(ev.content, ev.content_pointer, ev.modality, ev.metadata),
            ev.access_policy,
            decision,
        )
        visible = _hit_annotations(ev.metadata, privacy_metadata)
        if visible is None:
            return None
        precomputed_anchors: list[str] | None = None
        precomputed_intervals: list[dict[str, str]] | None = None
        if not decision.redacted and ev.cid and ev.source_type not in OPERATIONAL_SOURCE_TYPES:
            ev_key = self._evidence_key(ev.tenant_id, ev.branch, ev.cid)
            anchors_cache = self._temporal_anchors_cache()
            intervals_cache = self._temporal_intervals_cache()
            if ev_key not in anchors_cache or ev_key not in intervals_cache:
                anchors, intervals = _evidence_dates(ev, text)
                anchors_cache.setdefault(ev_key, anchors)
                intervals_cache.setdefault(ev_key, intervals)
            precomputed_anchors = anchors_cache[ev_key]
            precomputed_intervals = intervals_cache[ev_key]
        metadata = {
            "actor": ev.actor,
            "source_type": ev.source_type,
            "modality": ev.modality,
            "content_pointer": None if decision.redacted else ev.content_pointer,
            "reality_class": self._classify_evidence_reality(ev),
        }
        if scope is None:
            metadata["graph_lifted_from_relation"] = relation_id
        else:
            metadata["stored_media_embedding"] = bool(ev.embedding and ev.modality != "text")
            metadata["embedding_partition"] = scope.for_item(ev.sensitivity, ev.access_policy)
        metadata["privacy"] = privacy_metadata
        metadata.update(writer_metadata(visible))
        metadata.update(_candidate_time_metadata(
            ev.created_at, ev.metadata, redacted=decision.redacted, text=text,
            actor=ev.actor, source_type=ev.source_type,
            precomputed_anchors=precomputed_anchors, precomputed_intervals=precomputed_intervals,
        ))
        if candidates is not None:
            if isinstance(visible.get("media_embedding"), dict):
                metadata["media_embedding"] = dict(visible["media_embedding"])
            metadata.update({key: visible[key] for key in MEDIA_LINEAGE_KEYS if key in visible})
            _copy_evidence_metadata(visible, metadata)
        if ((reader := filt.get("user_id")) and ev.user_id and ev.user_id != reader
                and ev.source_type in PERSONAL_SOURCE_TYPES):
            metadata["shared_turn"] = True
        cid = ev.cid or source_id
        return Hit(
            id=cid, kind="evidence", tenant_id=ev.tenant_id, branch=ev.branch, text=text,
            score=0.0, channel="candidate" if candidates is not None else "graph_ppr",
            provenance=[cid] if cid else [], trust_tier=ev.trust_tier,
            sensitivity=ev.sensitivity, metadata=metadata,
        )

    def _candidate_hits_uncached(
        self,
        filt: dict[str, Any],
        *,
        evidence_items: Any = None,
        assertion_items: Any = None,
        include_preferences: bool = True,
        source_custody: dict[tuple[Any, ...], tuple[Any, EmbeddingScope | None]] | None = None,
    ) -> _ScanRows:
        """Project the branch's readable rows into candidate hits.

        ``evidence_items``/``assertion_items`` replace the branch's own rows - a thin canary
        projects single rows through this same code (canary_overlay).
        """
        tenant_id = filt.get("tenant_id")
        branch = filt.get("branch", "main")
        limits = search_limits(filt, self.policy)
        include_quarantined, max_trust, max_sensitivity = limits
        hits = _ScanRows()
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
            hit = self._project_evidence(ev, filt, limits, candidates=hits)
            if hit is not None:
                hits.append(hit)
        if filt.get("query_mode") == "passages":
            hits[:] = [hit for hit in hits if is_passage(hit)]
            return hits
        hits.evidence_count = len(hits)
        # Consolidation interns a batch's source list across many projections.
        # Validate each actual list once per scan, retaining it to avoid id reuse.
        # This cache never survives a scan, so ACL expiry and writes still use
        # the candidate memo's existing invalidation and expiry deadlines.
        if source_custody is None:
            source_custody = {}

        def source_scope(cids: Any) -> EmbeddingScope | None:
            if not isinstance(cids, (list, tuple)):
                return None
            shared = type(cids) is CidList
            key = (tenant_id, branch, id(cids) if shared else tuple(cids))
            try:
                cached = source_custody.get(key)
            except TypeError:  # Malformed, unhashable source IDs.
                return None
            if cached is not None and (not shared or cached[0] is cids):
                return cached[1]
            scope = EmbeddingScope()
            allowed = projection_sources_readable(
                self, cids, tenant_id=tenant_id, branch=branch, filt=filt, policy=self.policy, embedding=scope,
            )
            result = scope if allowed else None
            source_custody[key] = (cids, result)
            return result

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
            sources = source_scope(assertion.source_evidence_cids)
            if sources is None:
                hits.unresolved_sources = True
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
                    provenance=shared_or_copy(assertion.source_evidence_cids),
                    trust_tier=assertion.trust_tier,
                    sensitivity=assertion.sensitivity,
                    metadata={
                        "status": assertion.status,
                        **sources.restrictions(assertion.sensitivity, assertion.access_policy),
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
            pref_readers = allowed_owner_ids(str(filt.get("user_id") or ""))
        for pref in self.preferences.values() if include_preferences else ():
            if pref.tenant_id != tenant_id or pref.status != "active":
                continue
            if pref.user_id and pref.user_id not in pref_readers:
                continue  # a preference is one person's standing directive, not tenant knowledge
            sources = source_scope(pref.source_evidence_cids)
            if sources is None:
                hits.unresolved_sources = True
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
                        **sources.restrictions(0, pref.access_policy),
                        "explicit": pref.explicit,
                        "created_at": iso_utc(pref.valid_from),
                        "privacy": privacy_metadata,
                    },
                )
            )
        if bool(filt.get("include_synthesized", False)):
            for kind, store in (("observation", self.observations), ("knowledge_page", self.knowledge_pages)):
                for (owner, item_id, item_branch), row in store.items():
                    if owner != tenant_id or item_branch != branch:
                        continue
                    candidate = synthesized_candidate(
                        self, row, kind, filt, branch, max_trust, max_sensitivity, item_id,
                    )
                    if candidate is not None:
                        hits.append(candidate[0])
        return hits

    def _projection_row(self, hit: Hit):
        if hit.kind == "assertion":
            # A SQLite scan oracle contains one branch and keys its assertions by bare id.
            return self.assertions.get(self._branch_key(hit.tenant_id, hit.branch, hit.id)) or self.assertions.get(hit.id)
        if hit.kind == "preference":
            return self.preferences.get(hit.id)
        if hit.kind in {"observation", "knowledge_page"}:
            store = self.observations if hit.kind == "observation" else self.knowledge_pages
            return store.get((hit.tenant_id, hit.id, hit.branch))
        return None

    def _stored_vectors(self, hits, filt):
        return [self._stored_embedding_value(hit, filt) for hit in hits]

    def _stored_embedding_value(
        self, hit: Hit, filt: dict[str, Any] | None = None
    ) -> list[float] | None:
        """Check the current row without modifying a shared candidate template."""
        if not self.adapters.reuse_stored_embeddings:
            return None
        stamp = None
        if hit.kind == "evidence":
            row = self._evidence_row(hit.tenant_id, hit.branch, hit.id)
            if row is None or not row.embedding:
                return None
            vector = row.embedding
        else:
            key = embedding_key(hit)
            vector = self._item_embeddings.get(key)
            if not vector and hit.kind != "knowledge_page":
                return None
            stamp = self._item_embedding_spaces.get(key)
            row = self._projection_row(hit)
        return stored_embedding_from_record(hit, row, vector, filt, self.adapters, self.policy.max_sensitivity, stamp)

    def stored_embedding_dims(self) -> int | None:
        """Most common width of the stored text vectors (media vectors excluded); None when none are stored."""
        from collections import Counter

        widths = Counter(
            len(ev.embedding)
            for ev in self.evidence.values()
            if ev.embedding and not ev.metadata.get("media_embedding")
        )
        return widths.most_common(1)[0][0] if widths else None

    @staticmethod
    def _metadata_source_cids(metadata: dict[str, Any]) -> set[str]:
        return metadata_source_cids(metadata)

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

    def _branch_visible(self, name, tenant):
        meta = self.branches.get(name)
        return meta is not None and (name == "main" or tenant is None or not meta.get("tenants")
                                     or tenant in meta["tenants"])

    def _require_branch(self, branch: str, tenant_id: str | None = None, *, durable=False) -> None:
        if not self._branch_visible(branch, tenant_id):
            raise ValueError(f"unknown branch: {branch}")
        if durable and self._overlays and branch in self._overlays:
            # A saved projection must survive promotion and remain addressable until an explicit discard.
            self._overlay_settle(reset=True)

    def _export_branches(self) -> list[dict[str, Any]]:
        owners = {}
        for store in (self.evidence, self.assertions, self.relations):
            for item in store.values():
                owners.setdefault(item.branch, set()).add(item.tenant_id)
        for table in (self.mental_models, self.document_records):
            for tenant, branch, *_ in table:
                owners.setdefault(branch, set()).add(tenant)
        return list(branch_rows(self.branches, owners))

    def _tenant_ids(self) -> set[str]:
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
        return tenant_ids

    def export_all(self) -> dict[str, Any]:
        tenant_exports = [self.export_tenant(tenant) for tenant in sorted(self._tenant_ids())]
        return self._combine_exports(
            tenant_exports, self._export_branches(), copy.deepcopy(list(map(merge_payload, self.merge_log))), local_order=True,
        )

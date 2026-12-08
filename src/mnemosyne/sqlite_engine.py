"""SQLite MemoryEngine backend — one WAL database file per tenant (spec §4.2).

Phase-2 Task 2 ships the store core: construction (kwargs mirror
``LocalMemoryEngine``), per-tenant file mapping through
``journal.safe_tenant_filename`` (hostile tenant ids hash into the root
directory, never out of it), pragma discipline on every connect
(``journal_mode=WAL``, ``synchronous=FULL``, ``foreign_keys=ON``,
``busy_timeout=5000`` plus a ``PRAGMA integrity_check`` on first open per
file), the 13-collection schema (:mod:`mnemosyne.sqlite_schema`), and Evidence
row marshalling that round-trips byte-identically against the
LocalMemoryEngine oracle.

Decisions locked by the Phase-2 grounding (do not relitigate):

* external tenant/user/session ids stored VERBATIM — no uuid5 mapping (CR-03);
* every TEXT timestamp is a ``models.dt_to_json`` string (trailing ``"Z"``)
  and every SQL comparison parameter must use the same serializer — never raw
  ``datetime.isoformat()`` output;
* CIDs stored as TEXT hex; embeddings as packed little-endian f64 BLOBs;
* backend names ``sqlite-fts5`` / ``sqlite-cached-ppr`` (outside the
  ``local-`` forbid_local denylist).

Phase-2 Task 3 adds the ledger surface (``append_evidence`` with the
erased-replay blocklist + CID-journal wiring, ``get_evidence``,
``update_evidence_metadata``, ``set_evidence_embedding``,
``backfill_evidence_privacy``, and the ``export_tenant`` /
``export_tenant_filtered`` / ``export_all`` byte-compatible exports) over
these primitives, reproducing ``LocalMemoryEngine``'s flow exactly.

Phase-2 Task 4 adds the scan surfaces — ``vector_search`` (the PACKED-BLOB
dense seam feeding ``dense_scan_packed`` with zero per-call conversion),
``lexical_search`` (FTS5-safe candidate prefilter + shared ``lexical_score``
rescore), and ``graph_ppr`` (live PPR). They keep byte-parity with the
LocalMemoryEngine oracle by hydrating a scoped, policy/adapter-sharing Local
instance from SQL and reusing its exact candidate/graph bodies (see the
``scan surfaces`` block).

Phase-2 Task 5 adds the assertion / bitemporal / remaining-write surface —
``upsert_assertion`` (replay/supersede/contest), ``add_relation``,
``add_preference`` (replay dedup), ``register_entity``, ``set_calibration`` /
``_calibration_for``, ``as_of`` (half-open [valid_from, valid_to) window over
``dt_to_json`` TEXT), ``correct``, and the ``deep_search`` / ``explain``
delegators. The stateful writes run Local's actual body over a scoped oracle
and persist only new/changed rows (rowid preserved) plus Local's audit rows, so
``export_tenant`` byte-matches the oracle (see the ``assertions`` block). The
remaining ``MemoryEngine`` Protocol methods (``branch`` / ``merge`` /
``discard`` / ``retrieve`` / ``forget``) stay ``NotImplementedError`` stubs
naming their Phase-2 task, so ``isinstance(engine, MemoryEngine)`` already holds
— the runtime_checkable Protocol checks method presence.
"""

from __future__ import annotations

import array
import copy
import hashlib
import json
import os
import queue
import re
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable, Mapping, Sequence


from mnemosyne import text as text_kernels
from mnemosyne.assertion_semantics import (
    _PREDICATE_ALIASES,
    assertion_predicate_key,
    predicate_group_spellings,
    tenant_fact_holds,
)
from mnemosyne._temporal_anchors import (
    TEMPORAL_ANCHOR_VERSION,
    extract_iso_dates_from_text,
    anchor_reference_time,
    extract_write_time_temporal_anchors,
    extract_write_time_temporal_intervals,
    format_temporal_anchor_index_text,
    lexical_index_text_for_hit,
    normalize_temporal_intervals,
)
from mnemosyne.access_policy import (
    VECTOR_PARTITION_NONE,
    VECTOR_PARTITION_PUBLIC,
    effective_max_sensitivity,
    filter_export_for_context,
    merge_access_policies,
    may_embed_item,
    may_read_item,
    may_use_stored_embedding,
    validate_access_policy,
    vector_partition_for_item,
)
from mnemosyne.algorithms import mmr_select
from mnemosyne.calibration import CalibrationSet, IsotonicCalibrator
from mnemosyne.canary_overlay import _relation_group_keys
from mnemosyne.cid_lists import intern_cids
from mnemosyne.engine import (
    _CANDIDATE_MEMO_SIZE,
    _clone_candidate_hit,
    LocalMemoryEngine,
    _candidate_context_key,
    _candidate_memo_enabled,
    _check_knowledge_source_scan,
    _merge_relation_overlap_component,
    reality_monitoring_report,
    live_entity_sources,
    strip_erased_citations,
    strip_erased_preference_sources,
    strip_erased_relation_sources,
    trimmed_calibration,
)
from mnemosyne._engine_common import (
    assertion_closure,
    hold_assertion_closure,
    keep_target_reopen,
    merge_carries_reopen,
    metadata_field_values,
    metadata_patch_affects_custody,
    _EngineCommonMixin,
    _to_utc_opt,
    add_preference_transition,
    apply_retrieval_access_marks,
    evidence_segments_storable,
    graph_ppr_as_of_key as _shared_graph_ppr_as_of_key,
    graph_ppr_seed_hash as _shared_graph_ppr_seed_hash,
    independent_corroboration_report_from_evidence,
    register_entity_transition,
    reinstate_after_erasure,
    relation_closed_with,
    stored_embedding_from_record,
    upsert_assertion_transition,
)
from mnemosyne._engine_custody import (
    _EngineCustodyMixin,
    derived_evidence_forget_plan,
    drop_lost_custody_observations,
    erase_manual_knowledge_pages,
    erase_observation_for_sources,
    erased_metadata,
    filter_knowledge_pages,
    normalise_privacy_tags as _normalise_privacy_tags,
    normalize_knowledge_page_arg,
    normalize_observation_arg,
    observation_lost_custody,
    observation_cited_cids,
    prepare_observation_for_upsert,
    prepare_privacy_backfill_plan,
    retier_audit_diff,
    validate_retier,
    resolve_knowledge_page_lookup,
    retract_observation_for_custody,
)
from mnemosyne._engine_prospective import (
    Intention,
    ProspectiveOperatingPoint,
    TriggerEvaluationContext,
    build_cancel_audit_diff,
    build_update_audit_diff,
    canonicalize_intention,
    evaluate_due_intentions_core,
    intention_audit_context,
    intention_audit_diff,
    prepare_intention_cancel,
    prepare_intention_update,
    validate_intention_dependencies,
    validate_intention_evaluation_inputs,
    validate_intention_provenance_claim,
    validate_intention_retry,
)
from mnemosyne._engine_working_memory import (
    _WORKING_FIELDS as _WORKING_FIELDS,
    _WORKING_MEMORY_KINDS as _WORKING_MEMORY_KINDS,
    WorkingMemoryItem as WorkingMemoryItem,
    normalize_working_json as _normalize_working_json,  # noqa: F401
    working_audit_diff,
    working_datetime as _working_datetime,
    working_from_payload as _working_from_payload,
    working_from_values as _working_from_values,
    working_payload as _working_payload,
    working_snapshot as _working_snapshot,
)
from mnemosyne.erasure_ids import (
    build_erasure_placeholder_map,
    erasure_deletion_record_id,
    erasure_tombstone_hash,
    redact_erased_cids,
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
from mnemosyne.journal import CIDJournal, journal_filename, safe_tenant_filename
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
)
from mnemosyne.models import (
    Assertion,
    Contradiction,
    Evidence,
    Hit,
    Justification,
    MergeReport,
    OPERATIONAL_SOURCE_TYPES,
    OPERATIONAL_SOURCE_TYPES_SQL,
    Preference,
    Relation,
    dt_to_json,
    parse_dt,
    utc_now,
)
from mnemosyne.observations import (
    Observation,
    reconcile_observation,
)
from mnemosyne.knowledge_pages import (
    CustodyNotFoundError,
    KnowledgePage,
    KnowledgePageConflict,
    validate_knowledge_page_path,
    verify_knowledge_page_acyclic_custody,
)
from mnemosyne.observability import MetricsRegistry
from mnemosyne.passages import SEGMENT_MIN_CHARS
from mnemosyne.policy import OperatingPolicy
from mnemosyne.privacy import ErasureMode
from mnemosyne.projections import ProjectionRegistry, ProjectionSpec
from mnemosyne.retrieval_maintenance import _embed_text_for_partition, embed_missing
from mnemosyne.retrieval import (
    embedding_space_id,
    stored_vector_in_space,
    dense_background,
    derived_evidence_readable,
    is_hashing_embedding_provider,
    evidence_current_for_context,
    filter_derived_adapter_hits,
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
from mnemosyne.security import TrustTier
from mnemosyne.sqlite_schema import (
    stored_embedding_dtype,
    BUSY_TIMEOUT_MS,
    ENSURE_STATEMENTS,
    SCHEMA_VERSION,
    _RELATION_UPDATE_WHEN,
    configure_connection,
    embedding_blob_to_f64_bytes,
    json_text,
    pack_embedding,
    unpack_embedding,
)
from mnemosyne.standing import (
    standing_erasure_cascade_report,
)
from mnemosyne.text import SparseCosine, cosine, tokenize
from mnemosyne.standing import self_generation_budget_report, source_backed_summary


LEXICAL_BACKEND = "sqlite-fts5"
GRAPH_BACKEND = "sqlite-cached-ppr"
_LOCAL_RECORD_RETRIEVAL_ACCESS = LocalMemoryEngine._record_retrieval_access


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    return code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)

# A query token is FTS5-safe when it is a bare word under the unicode61
# tokenizer (``_`` included: unicode61 splits it like the app tokenizer's identifier parts).
_FTS_SAFE_TOKEN = re.compile(r"_*[a-z0-9][a-z0-9_]*")  # an all-"_" token has no FTS term


def fts_safe_query(tokens: list[str]) -> bool:
    """True IFF every query token is unicode61-safe (``[a-z0-9_]+`` after
    :func:`mnemosyne.text.tokenize`).

    Rationale (tokenizer-mismatch): the ``evidence_fts`` index tokenizes with
    unicode61, which splits on ``:+./-`` — characters the
    app-side tokenizer keeps INSIDE a token (URLs, ``v1.2.3``, ``data-only``).
    When a query token carries any of those characters the two tokenizers can
    disagree on the term boundary, so an FTS MATCH could MISS a row that
    ``lexical_score`` would rank > 0 (a recall regression vs the Local oracle,
    which full-scans every candidate). This predicate is the deterministic
    guard: only when EVERY query token is a bare ``[a-z0-9_]+`` word — for
    which unicode61 and the app tokenizer provably agree — is the FTS MATCH
    candidate set a superset of the rescored-positive rows, making the FTS
    prefilter safe. Otherwise the engine full-scans. Empty (no tokens) is
    vacuously true; the caller guards the empty case before building a MATCH.
    """
    return all(bool(_FTS_SAFE_TOKEN.fullmatch(token)) for token in tokens)


def sqlite_vec_available() -> bool:
    """Whether the optional ``sqlitevec`` extra could register a vec0 dense index.

    True only when the ``sqlite_vec`` package imports AND this Python's sqlite3
    build actually permits loadable extensions (``enable_load_extension``). The
    DEFAULT dense path is ALWAYS the packed-BLOB kernel exact scan
    (:func:`SqliteEngine.vector_search` → ``dense_scan_packed``); this detector
    is the gate for the OPTIONAL vec0 approximate candidate index, whose full
    wiring behind the projection registry is deferred to Task 8. It lets tests
    skip vec0-specific paths when the extra is absent without touching the
    default scan (which is unaffected either way).
    """
    try:
        import sqlite_vec  # noqa: F401  # type: ignore[import-not-found]
    except Exception:
        return False
    probe = sqlite3.connect(":memory:")
    try:
        probe.enable_load_extension(True)
        return True
    except (AttributeError, sqlite3.OperationalError, sqlite3.NotSupportedError):
        return False
    finally:
        probe.close()


# --- Task 8 embedding-cache admission (A1) ----------------------------------
#
# The A1 embedding cache never admits an item whose vector partition is ``none``
# (S4, ``embed_ok: false``, ``restricted``, any ``hold``/``hold:*`` flag, an
# unknown access-policy key, or an erased/non-live row — all collapse to
# VECTOR_PARTITION_NONE in ``access_policy.vector_partition_for_item``). S3
# (sensitivity 3) has a non-none partition but is admitted ONLY under a
# sensitive-embedding deployment flag. No such flag exists anywhere in
# ``access_policy.py`` / ``OperatingPolicy`` today (verified 2026-07-02), so S3
# (and, by the partition rule, S4) FAILS CLOSED — never cached. If such a
# deployment flag is introduced later, gate it here rather than inventing new
# salting (the subject-scoped cid already closes the dedup-oracle rail).
_SENSITIVE_EMBEDDING_CACHE_ENABLED = False


def _graph_ppr_seed_hash(seed_set: set[str]) -> str:
    """Order-independent hash of a lowercased seed set — the cached-PPR key
    discipline mirrored from PostgresEngine's materialization path."""
    return _shared_graph_ppr_seed_hash(seed_set)


def _graph_ppr_as_of_key(as_of: datetime | None, moment: datetime) -> str:
    """Cache partition key for the as-of dimension."""
    return _shared_graph_ppr_as_of_key(as_of, moment, none_key="live", fixed_width=True)


def _metadata_patch_tightens_privacy(patch: dict[str, Any]) -> bool:
    """Whether a metadata patch signals a restriction/hold/quarantine change (or
    drops the embedding partition) that must invalidate a cached embedding."""
    for key, value in patch.items():
        name = str(key)
        if name in {
            "restricted",
            "hold",
            "quarantine_reason",
            "quarantined",
        } or name.startswith("hold:"):
            return True
        if name == "embedding_partition" and str(value) == "none":
            return True
    return False


_EVIDENCE_DATA_COLUMNS = (
    "tenant_id", "cid", "user_id", "actor", "source_type", "content",
    "source_identity", "session_id", "metadata", "content_pointer", "modality",
    "embedding", "signed_provenance", "trust_tier", "capability_tags",
    "sensitivity", "access_policy", "created_at", "erased", "document_segment_id",
    "retired_at", "temporal_anchors", "anchor_version", "temporal_intervals",
)
_EVIDENCE_INSERT_COLUMNS = (_EVIDENCE_DATA_COLUMNS[0], "branch", *_EVIDENCE_DATA_COLUMNS[1:])
_EVIDENCE_INSERT = (
    f"INSERT INTO evidence ({', '.join(_EVIDENCE_INSERT_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in _EVIDENCE_INSERT_COLUMNS)})"
)
# Copy persisted source rows directly, including original BLOB encodings and
# already-migrated temporal anchors. SQLite assigns new rowids in source order
# and maintains the target's FTS rows through the ordinary insert trigger.
_EVIDENCE_BRANCH_COPY = (
    f"INSERT OR IGNORE INTO evidence (branch, {', '.join(_EVIDENCE_DATA_COLUMNS)}) "
    f"SELECT ?, {', '.join(_EVIDENCE_DATA_COLUMNS)} FROM evidence "
    "WHERE tenant_id = ? AND branch = ? ORDER BY rowid"
)

# Task-5 assertion / relation column writers. The column order matches
# ``_assertion_from_row`` / ``_relation_from_row`` (which feed the byte-parity
# export). ``_ASSERTION_UPDATE`` rewrites every mutable column in place (rowid
# preserved → ``export_tenant``'s ``ORDER BY rowid`` parity holds) while
# ``_ASSERTION_INSERT`` appends a genuinely new row.
_ASSERTION_INSERT = """
INSERT INTO assertions (
    tenant_id, branch, id, user_id, subject, predicate, object, scope,
    confidence, calibration, valid_from, valid_to, transaction_time, expired_at,
    justification_id, source_evidence_cids, status, version, superseded_by,
    trust_tier, sensitivity, access_policy, last_accessed, access_count
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_ASSERTION_UPDATE = """
UPDATE assertions SET
    embedding = CASE WHEN subject = ? AND predicate = ? AND object = ? THEN embedding ELSE NULL END,
    user_id = ?, subject = ?, predicate = ?, object = ?, scope = ?,
    confidence = ?, calibration = ?, valid_from = ?, valid_to = ?,
    transaction_time = ?, expired_at = ?, justification_id = ?,
    source_evidence_cids = ?, status = ?, version = ?, superseded_by = ?,
    trust_tier = ?, sensitivity = ?, access_policy = ?, last_accessed = ?,
    access_count = ?
WHERE tenant_id = ? AND branch = ? AND id = ?
"""

_RELATION_INSERT = """
INSERT INTO relations (
    tenant_id, branch, id, source, predicate, target, confidence,
    valid_from, valid_to, source_evidence_cids, access_policy
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_BRANCH_COPY_INSERT = (
    "INSERT OR REPLACE INTO branch_copies(tenant_id, branch, kind, id, origin_id) VALUES (?, ?, ?, ?, ?)"
)

_RELATION_UPSERT = (
    _RELATION_INSERT
    + """
ON CONFLICT (tenant_id, branch, id) DO UPDATE SET
    source = excluded.source,
    predicate = excluded.predicate,
    target = excluded.target,
    confidence = excluded.confidence,
    valid_from = excluded.valid_from,
    valid_to = excluded.valid_to,
    source_evidence_cids = excluded.source_evidence_cids,
    access_policy = excluded.access_policy
"""
)


def _assertion_insert_values(a: Assertion) -> tuple[Any, ...]:
    """INSERT bind tuple for an ``Assertion`` (dt columns via ``dt_to_json``,
    JSON columns via ``json_text`` — byte-identical to the export round-trip)."""
    return (
        a.tenant_id,
        a.branch,
        a.id,
        a.user_id,
        a.subject,
        a.predicate,
        a.object,
        json_text(a.scope),
        float(a.confidence),
        json_text(a.calibration),
        dt_to_json(a.valid_from),
        dt_to_json(a.valid_to),
        dt_to_json(a.transaction_time),
        dt_to_json(a.expired_at),
        a.justification_id,
        json_text(a.source_evidence_cids),
        a.status,
        int(a.version),
        a.superseded_by,
        int(a.trust_tier),
        int(a.sensitivity),
        json_text(a.access_policy),
        dt_to_json(a.last_accessed),
        int(a.access_count),
    )


def _evidence_insert_values(ev: Evidence) -> tuple[Any, ...]:
    """INSERT bind tuple for an ``Evidence`` row (column order matches
    ``_EVIDENCE_INSERT`` and ``_evidence_from_row``; embedding packed LE f64,
    JSON columns via ``json_text``, timestamps via ``dt_to_json``)."""
    if not ev.cid:
        raise ValueError("sqlite evidence rows require a cid")
    anchor_text = ""
    intervals: list[dict[str, str]] = []
    if not ev.erased and ev.source_type not in OPERATIONAL_SOURCE_TYPES and ev.content:
        anchors = extract_write_time_temporal_anchors(
            ev.content,
            created_at=anchor_reference_time(ev.created_at, ev.metadata),
            actor=ev.actor,
            tz=ev.metadata.get("source_timezone"),
        )
        anchor_text = format_temporal_anchor_index_text(anchors)
        intervals = extract_write_time_temporal_intervals(
            ev.content,
            created_at=anchor_reference_time(ev.created_at, ev.metadata),
            actor=ev.actor,
            tz=ev.metadata.get("source_timezone"),
        )
    return (
        ev.tenant_id,
        ev.branch,
        ev.cid,
        ev.user_id,
        ev.actor,
        ev.source_type,
        ev.content,
        ev.source_identity,
        ev.session_id,
        json_text(ev.metadata),
        ev.content_pointer,
        ev.modality,
        pack_embedding(ev.embedding, dtype=stored_embedding_dtype()),
        None if ev.signed_provenance is None else json_text(ev.signed_provenance),
        int(ev.trust_tier),
        json_text(ev.capability_tags),
        int(ev.sensitivity),
        json_text(ev.access_policy),
        dt_to_json(ev.created_at),
        int(bool(ev.erased)),
        ev.document_segment_id,
        dt_to_json(ev.retired_at),
        anchor_text,
        TEMPORAL_ANCHOR_VERSION,
        json_text(intervals),
    )


def _relation_insert_values(rel: Relation) -> tuple[Any, ...]:
    return (
        rel.tenant_id,
        rel.branch,
        rel.id,
        rel.source,
        rel.predicate,
        rel.target,
        float(rel.confidence),
        dt_to_json(rel.valid_from),
        dt_to_json(rel.valid_to),
        json_text(rel.source_evidence_cids),
        json_text(rel.access_policy),
    )


_PACKED_EMBEDDING_PRESENT: Any = (0.0,)
_PENDING_EMBEDDING: Any = object()  # sentinel: queued for one batched on-read embed
_SCHEMA_FAST_STAMP = 20261209
_FTS5_BYPASS_THRESHOLD = 2500
_INTEGRITY_CHECK_MAX_BYTES = 16 * 1024 * 1024
_GRAPH_EVIDENCE_COLUMNS = (
    "tenant_id, branch, cid, user_id, actor, source_type, content, "
    "source_identity, document_segment_id, retired_at, session_id, metadata, "
    "content_pointer, modality, NULL AS embedding, signed_provenance, trust_tier, "
    "capability_tags, sensitivity, access_policy, created_at, erased, temporal_anchors"
)


def _row_temporal_intervals(row: sqlite3.Row) -> list[dict[str, str]] | None:
    """Stored typed intervals, or None when the row predates them (derived lazily on read)."""
    raw = row["temporal_intervals"] if "temporal_intervals" in row.keys() else None
    if raw is None:
        return None
    try:
        return normalize_temporal_intervals(json.loads(raw or "[]"))
    except ValueError:
        return None


def _evidence_from_row(row: sqlite3.Row) -> Evidence:
    """Rehydrate an evidence row through the exact model constructor."""
    signed_provenance = row["signed_provenance"]
    keys = row.keys()
    return Evidence(
        tenant_id=row["tenant_id"],
        user_id=row["user_id"],
        actor=row["actor"],
        source_type=row["source_type"],
        content=row["content"],
        source_identity=row["source_identity"],
        document_segment_id=row["document_segment_id"]
        if "document_segment_id" in keys
        else None,
        retired_at=parse_dt(row["retired_at"]) if "retired_at" in keys else None,
        session_id=row["session_id"],
        metadata=json.loads(row["metadata"]),
        content_pointer=row["content_pointer"],
        modality=row["modality"],
        embedding=unpack_embedding(row["embedding"]),
        signed_provenance=None
        if signed_provenance is None
        else json.loads(signed_provenance),
        trust_tier=row["trust_tier"],
        capability_tags=json.loads(row["capability_tags"]),
        sensitivity=row["sensitivity"],
        access_policy=json.loads(row["access_policy"]),
        branch=row["branch"],
        cid=row["cid"],
        created_at=parse_dt(row["created_at"]) or utc_now(),
        erased=bool(row["erased"]),
    )


def _evidence_from_row_packed(row: sqlite3.Row) -> Evidence:
    """Rehydrate a scan-oracle evidence row without unpacking its f64 BLOB.

    Raw BLOBs stay in ``raw_blobs`` for ``dense_scan_packed``; fallback paths
    that need Python float lists unpack on demand.
    """
    signed_provenance = row["signed_provenance"]
    keys = row.keys()
    raw_emb = row["embedding"]
    return Evidence(
        tenant_id=row["tenant_id"],
        user_id=row["user_id"],
        actor=row["actor"],
        source_type=row["source_type"],
        content=row["content"],
        source_identity=row["source_identity"],
        document_segment_id=row["document_segment_id"]
        if "document_segment_id" in keys
        else None,
        retired_at=parse_dt(row["retired_at"]) if "retired_at" in keys else None,
        session_id=row["session_id"],
        metadata=json.loads(row["metadata"]),
        content_pointer=row["content_pointer"],
        modality=row["modality"],
        embedding=_PACKED_EMBEDDING_PRESENT if raw_emb else None,
        signed_provenance=None
        if signed_provenance is None
        else json.loads(signed_provenance),
        trust_tier=row["trust_tier"],
        capability_tags=json.loads(row["capability_tags"]),
        sensitivity=row["sensitivity"],
        access_policy=json.loads(row["access_policy"]),
        branch=row["branch"],
        cid=row["cid"],
        created_at=parse_dt(row["created_at"]) or utc_now(),
        erased=bool(row["erased"]),
    )


def _assertion_from_row(row: sqlite3.Row) -> Assertion:
    """Rehydrate an assertion row through ``Assertion`` (Task-5 writers
    populate these columns; Task-3 export reads them so exports stay complete)."""
    return Assertion(
        tenant_id=row["tenant_id"],
        branch=row["branch"],
        id=row["id"],
        user_id=row["user_id"],
        subject=row["subject"],
        predicate=row["predicate"],
        object=row["object"],
        scope=json.loads(row["scope"]),
        confidence=row["confidence"],
        calibration=json.loads(row["calibration"]),
        valid_from=parse_dt(row["valid_from"]) or utc_now(),
        valid_to=parse_dt(row["valid_to"]),
        transaction_time=parse_dt(row["transaction_time"]) or utc_now(),
        expired_at=parse_dt(row["expired_at"]),
        justification_id=row["justification_id"],
        source_evidence_cids=json.loads(row["source_evidence_cids"]),
        status=row["status"],
        version=row["version"],
        superseded_by=row["superseded_by"],
        trust_tier=row["trust_tier"],
        sensitivity=row["sensitivity"],
        access_policy=json.loads(row["access_policy"]),
        last_accessed=parse_dt(row["last_accessed"]),
        access_count=row["access_count"],
    )


def _relation_from_row(row: sqlite3.Row) -> Relation:
    """Rehydrate a relation row through ``Relation.from_dict``."""
    return Relation.from_dict(
        {
            "tenant_id": row["tenant_id"],
            "branch": row["branch"],
            "id": row["id"],
            "source": row["source"],
            "predicate": row["predicate"],
            "target": row["target"],
            "confidence": row["confidence"],
            "valid_from": row["valid_from"],
            "valid_to": row["valid_to"],
            "source_evidence_cids": json.loads(row["source_evidence_cids"]),
            "access_policy": json.loads(row["access_policy"]),
        }
    )


def _observation_from_row(row: sqlite3.Row) -> Observation:
    """Rehydrate an observation row through ``Observation.from_dict``."""
    return Observation.from_dict(
        {
            "tenant_id": row["tenant_id"],
            "branch": row["branch"],
            "observation_id": row["observation_id"],
            "user_id": row["user_id"],
            "subject": row["subject"],
            "topic": row["topic"],
            "content": row["content"],
            "proof_quotes": json.loads(row["proof_quotes"]),
            "source_evidence_cids": json.loads(row["source_evidence_cids"]),
            "independent_source_count": row["independent_source_count"],
            "corroboration_velocity": row["corroboration_velocity"],
            "contradiction_history": json.loads(row["contradiction_history"]),
            "freshness_watermark": row["freshness_watermark"],
            "standing": row["standing"],
            "salience": row["salience"],
            "access_velocity": row["access_velocity"],
            "access_count": row["access_count"],
            "last_accessed_at": row["last_accessed_at"],
            "status": row["status"],
            "superseded_by": row["superseded_by"],
            "version": row["version"],
            "trust_tier": row["trust_tier"],
            "sensitivity": row["sensitivity"],
            "access_policy": json.loads(row["access_policy"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
    )


def _split_kp_embedding(
    maintenance: dict[str, Any] | None,
) -> tuple[dict[str, Any], bytes | None, bool]:
    """Strip ``maintenance['embedding']`` into a packed BLOB for ``knowledge_pages.embedding``.

    Returns ``(clean_maintenance, blob_or_none, had_embedding_key)`` so updates
    know whether the caller explicitly supplied or cleared ``embedding``.
    """
    if not isinstance(maintenance, dict):
        return {}, None, False
    if "embedding" not in maintenance:
        return dict(maintenance), None, False
    emb = maintenance.get("embedding")
    clean = {k: v for k, v in maintenance.items() if k != "embedding"}
    if isinstance(emb, list) and emb:
        return clean, pack_embedding([float(v) for v in emb], dtype=stored_embedding_dtype()), True
    return clean, None, True


def _row_vector_blob(row: sqlite3.Row, space: str) -> bytes | None:
    """An item row's embedding blob when it is in ``space`` (or unstamped), else None."""
    keys = row.keys()
    if "embedding" not in keys:
        return None
    stamp = row["embedding_space"] if "embedding_space" in keys else None
    return row["embedding"] if stored_vector_in_space(stamp, space) else None


def _page_dict_in_space(row: sqlite3.Row, space: str) -> dict[str, Any]:
    """The page as a dict without the maintenance copy of a vector from another space."""
    page = _knowledge_page_from_row(row).to_dict()
    if row["embedding"] is not None and _row_vector_blob(row, space) is None:
        page["maintenance"] = {k: v for k, v in (page.get("maintenance") or {}).items() if k != "embedding"}
    return page


def _knowledge_page_from_row(row: sqlite3.Row) -> KnowledgePage:
    """Rehydrate a knowledge page row through ``KnowledgePage.from_dict``."""
    maint = json.loads(row["maintenance"])
    if not isinstance(maint, dict):
        maint = {}
    emb_blob = row["embedding"] if "embedding" in row.keys() else None
    if emb_blob is not None:
        unpacked = unpack_embedding(emb_blob)
        if unpacked is not None:
            maint["embedding"] = unpacked
    elif (
        maint.get("schema") == "mnemosyne.automatic-knowledge/v1"
        and "embedding" not in maint
    ):
        maint["embedding"] = []
    return KnowledgePage.from_dict(
        {
            "tenant_id": row["tenant_id"],
            "branch": row["branch"],
            "page_id": row["page_id"],
            "user_id": row["user_id"],
            "path": row["path"],
            "title": row["title"],
            "content_markdown": row["content_markdown"],
            "source_observation_ids": json.loads(row["source_observation_ids"]),
            "source_assertion_ids": json.loads(row["source_assertion_ids"]),
            "source_evidence_cids": json.loads(row["source_evidence_cids"]),
            "tags": json.loads(row["tags"]),
            "version": row["version"],
            "status": row["status"],
            "trust_tier": row["trust_tier"],
            "sensitivity": row["sensitivity"],
            "access_policy": json.loads(row["access_policy"]),
            "maintenance": maint,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
    )


def _working_from_row(row: sqlite3.Row) -> Any:
    keys = row.keys()
    salience = row["salience"] if "salience" in keys else 0.5
    access_count = row["access_count"] if "access_count" in keys else 0
    last_accessed_at = row["last_accessed_at"] if "last_accessed_at" in keys else None
    superseded_by = row["superseded_by"] if "superseded_by" in keys else None
    return _working_from_payload(
        {
            "item_id": row["item_id"],
            "tenant_id": row["tenant_id"],
            "session_id": row["session_id"],
            "user_id": row["user_id"],
            "agent_id": row["agent_id"],
            "kind": row["kind"],
            "task_id": row["task_id"],
            "content": row["content"],
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "evidence_ids": json.loads(row["evidence_ids"]),
            "trust_tier": row["trust_tier"],
            "access_policy": json.loads(row["access_policy"]),
            "metadata": json.loads(row["metadata"]),
            "capability_tags": json.loads(row["capability_tags"]),
            "sensitivity": row["sensitivity"],
            "salience": salience,
            "access_count": access_count,
            "last_accessed_at": last_accessed_at,
            "status": row["status"],
            "expired_at": row["expired_at"],
            "superseded_by": superseded_by,
        }
    )


def _working_audit_diff(
    values: dict[str, Any], *, status: str, sweep: datetime | None = None
) -> dict[str, Any]:
    return working_audit_diff(
        values,
        status=status,
        sweep=sweep,
        digest_key="working_digest",
        redact_evidence_ids=False,
        include_item_metadata=False,
    )


class _SourceConnection(sqlite3.Connection):
    """Keep an explicit source transaction under its outer owner's control."""

    _source_guard: dict[str, Any] | None = None

    def _reject_source_control(self) -> None:
        if self._source_guard is not None:
            self._source_guard["failed"] = True
            raise RuntimeError("source transaction owns commit and rollback")

    def __enter__(self):
        self._reject_source_control()
        return super().__enter__()

    def __exit__(self, *args):
        self._reject_source_control()
        return super().__exit__(*args)

    def commit(self):
        self._reject_source_control()
        return super().commit()

    def rollback(self):
        self._reject_source_control()
        return super().rollback()

    def close(self):
        self._reject_source_control()
        return super().close()

    def executescript(self, *args, **kwargs):
        self._reject_source_control()
        return super().executescript(*args, **kwargs)

    def set_authorizer(self, *args, **kwargs):
        self._reject_source_control()
        return super().set_authorizer(*args, **kwargs)

    def _authorize_source(self, action, *args):
        state = self._source_guard
        if (
            state is not None
            and not state.get("ending")
            and action in {sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT}
        ):
            state["failed"] = True
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def execute(self, sql, *args, **kwargs):
        try:
            return super().execute(sql, *args, **kwargs)
        except BaseException:
            if self._source_guard is not None:
                self._source_guard["failed"] = True
            raise


class SqliteEngine(_EngineCommonMixin, _EngineCustodyMixin):
    """One-SQLite-file-per-tenant engine; LocalMemoryEngine is the parity oracle."""

    def __init__(
        self,
        root_dir: str | Path,
        policy: OperatingPolicy | None = None,
        adapters: RetrievalAdapters | None = None,
        journal_dir: str | Path | None = None,
        metrics: MetricsRegistry | None = None,
    ):
        self.root_dir = Path(root_dir).expanduser()
        root_created = not self.root_dir.exists()
        self.root_dir.mkdir(parents=True, exist_ok=True)
        if root_created:
            self.root_dir.chmod(0o700)
        self._journal_dir = Path(journal_dir).expanduser() if journal_dir else None
        self.policy = policy or OperatingPolicy()
        if adapters is None:
            embedding = HashingEmbeddingProvider()
            adapters = RetrievalAdapters(
                embedding=embedding,
                reranker=LocalSimilarityReranker(embedding_provider=embedding),
                lexical_backend=LEXICAL_BACKEND,
                graph_backend=GRAPH_BACKEND,
            )
        self.adapters = adapters
        self._lock = threading.RLock()
        self._connections: dict[str, sqlite3.Connection] = {}
        self._mental_model_guard_state: tuple[str, sqlite3.Connection] | None = None
        self._source_transaction_state: dict[str, Any] | None = None
        self._embedding_batch_connection: sqlite3.Connection | None = None
        self._source_operation_depth = 0
        self._integrity_checked: set[str] = set()
        self._retrieval_result_cache_nonce = secrets.token_hex(16)
        # Task 8: the per-tenant projection registries (cached-ppr /
        # evidence-fts / optional vec0), built lazily on first use.
        self._registries: dict[str, ProjectionRegistry] = {}
        # Scan-oracle memo (see _scan_oracle): one SQL hydration serves the
        # dense + lexical channels of a retrieve (and repeats until a write).
        # Keyed on sqlite write fingerprints — conn.total_changes for this
        # engine's own writes, PRAGMA data_version for other connections — so
        # any committed change re-hydrates. Shares the Local candidate-memo
        # kill-switch MNEMOSYNE_CANDIDATE_MEMO=0 (CONFIG-DRIFT-CHECKS.md).
        self._scan_oracle_memo: OrderedDict[
            tuple[Any, ...], Any
        ] = OrderedDict()
        self._graph_oracle_memo: OrderedDict[
            tuple[Any, ...], Any
        ] = OrderedDict()
        self._segment_vector_memo: dict[tuple[str, str], tuple[tuple[Any, ...], dict[Any, Any]]] = {}
        self._validated_owners: dict[str, tuple[str, int]] = {}
        # Opt-in background worker for MNEMOSYNE_ASYNC_ACCESS_TRACKING=1 (default off/sync).
        self._async_access_queue: queue.Queue[list[Hit] | threading.Event | None] | None = None
        self._async_access_thread: threading.Thread | None = None
        self._async_access_lock = threading.Lock()
        # Observability checklist §1-3 signals (evidence-durability, rebuild-lag,
        # per-write audit stream, erasure-propagation). The engine emits directly
        # into this registry — durability is the highest SLO (§15) so the loss
        # counter is materialized at zero from construction. Always present so
        # signals are produced even when no external registry is injected.
        self.metrics = metrics or MetricsRegistry()
        self.metrics.increment("sqlite.evidence.durability.loss", 0)

    # --- store core (connections, schema, row marshalling) -------------------

    def _retrieval_result_cache_token(
        self, tenant_id: str, branch: str, effective_filter: dict[str, Any]
    ) -> tuple[Any, ...] | None:
        if not tenant_id:
            return None
        conn = self._connect(tenant_id)
        with self._lock:
            row = conn.execute("PRAGMA data_version").fetchone()
            data_version = int(row[0]) if row is not None else 0
            return (
                "sqlite",
                self._retrieval_result_cache_nonce,
                str(self.root_dir),
                tenant_id,
                branch,
                conn.total_changes,
                data_version,
                effective_filter.get("_retrieval_deep", False),
                self._scan_oracle(
                    {**effective_filter, "tenant_id": tenant_id, "branch": branch}
                )._retrieval_policy_deadline_token(tenant_id, branch),
            )

    def _tenant_db_path(self, tenant_id: str) -> Path:
        """Per-tenant database path; hostile ids hash inside ``root_dir``."""
        return self.root_dir / safe_tenant_filename(tenant_id, ".db")

    def _connect(self, tenant_id: str) -> sqlite3.Connection:
        """Open (or reuse) the tenant connection with pragmas + schema applied."""
        with self._lock:
            state = self._source_transaction_state
            if state is not None:
                if state["tenant_id"] != tenant_id:
                    state["failed"] = True
                    raise ValueError("source transaction tenant scope mismatch")
                if self._source_operation_depth == 0:
                    state["failed"] = True
                    raise RuntimeError(
                        "operation is not supported inside a source transaction"
                    )
            path = self._tenant_db_path(tenant_id)
            key = str(path)
            cached = self._connections.get(key)
            if cached is not None:
                validated = self._validated_owners.get(key)
                if validated is None or validated[0] != tenant_id:
                    self._validate_tenant_file_owner(cached, tenant_id)
                    dv = int(cached.execute("PRAGMA data_version").fetchone()[0])
                    self._validated_owners[key] = (tenant_id, dv)
                self._maybe_trim_source_changes(cached, tenant_id)
                return cached
            existed = path.exists()
            conn = sqlite3.connect(
                path, check_same_thread=False, factory=_SourceConnection
            )
            try:
                conn.row_factory = sqlite3.Row
                try:
                    self._validate_tenant_file_owner(conn, tenant_id)
                    configure_connection(conn)
                    if (
                        os.environ.get("MNEMOSYNE_SQLITE_SYNCHRONOUS", "")
                        .strip()
                        .upper()
                        == "NORMAL"
                    ):
                        conn.execute("PRAGMA synchronous=NORMAL")
                    if key not in self._integrity_checked:
                        self._run_integrity_check(conn, path)
                        self._integrity_checked.add(key)
                    self._ensure_schema(conn, tenant_id)
                    self._backfill_temporal_anchors(conn, tenant_id)
                except sqlite3.DatabaseError as exc:
                    raise RuntimeError(
                        f"sqlite store failed to open cleanly at {path}: {exc}"
                    ) from exc
            except Exception:
                conn.close()
                raise
            if not existed:
                path.chmod(0o600)
            self._connections[key] = conn
            dv = int(conn.execute("PRAGMA data_version").fetchone()[0])
            self._validated_owners[key] = (tenant_id, dv)
            return conn

    @staticmethod
    def _run_integrity_check(conn: sqlite3.Connection, path: Path) -> None:
        # Always verify SQLite header and schema readability (instant fail-closed on
        # non-database/truncated files). Full B-tree integrity_check scans every page
        # of the database (seconds on 500MB+ stores); run it automatically on small
        # stores or whenever MNEMOSYNE_SQLITE_FULL_INTEGRITY_CHECK=1 is set.
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        full_check = os.environ.get("MNEMOSYNE_SQLITE_FULL_INTEGRITY_CHECK") == "1"
        if not full_check:
            try:
                size = path.stat().st_size if path.exists() else 0
            except OSError:
                size = 0
            full_check = size <= _INTEGRITY_CHECK_MAX_BYTES
        if full_check:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            result = row[0] if row else "missing integrity_check result"
            if result != "ok":
                raise RuntimeError(f"sqlite integrity_check failed for {path}: {result}")

    @staticmethod
    def _validate_tenant_file_owner(conn: sqlite3.Connection, tenant_id: str) -> None:
        """Reject filename aliases before accessing another tenant's store.

        Every initialized database has a main branch, including legacy stores.
        This also fails closed for files already containing colliding tenants.
        """
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'branches'"
        ).fetchone() is None:
            return
        if conn.execute(
            "SELECT 1 FROM branches WHERE tenant_id != ? LIMIT 1", (tenant_id,)
        ).fetchone() is not None:
            raise ValueError("tenant database ownership mismatch")

    @staticmethod
    def _ensure_schema(conn: sqlite3.Connection, tenant_id: str) -> None:
        # Refuse a store a newer release wrote before touching it: older code could
        # drop or misread its erasure, trust or history fields.
        try:
            stored = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        except sqlite3.OperationalError:
            stored = None
        if stored is not None and not (str(stored[0]).isdigit() and int(stored[0]) <= SCHEMA_VERSION):
            raise RuntimeError(
                f"sqlite store was written by a newer Mnemosyne (schema {stored[0]!r} > {SCHEMA_VERSION}); "
                "upgrade or restore a backup"
            )
        # Fast read-only check: when our schema stamp matches SQLite's own
        # schema_version (which bumps automatically on any DDL) and the main
        # branch exists, avoid acquiring a BEGIN IMMEDIATE write lock on open.
        try:
            schema_ver = int(conn.execute("PRAGMA schema_version").fetchone()[0])
            expected_stamp = f"{_SCHEMA_FAST_STAMP}:{schema_ver}"
            stamp_row = conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_fast_stamp'"
            ).fetchone()
            if (
                stamp_row is not None
                and stamp_row[0] == expected_stamp
                and conn.execute(
                    "SELECT 1 FROM branches WHERE tenant_id = ? AND name = 'main'",
                    (tenant_id,),
                ).fetchone()
                is not None
            ):
                SqliteEngine._validate_tenant_file_owner(conn, tenant_id)
                return
        except sqlite3.OperationalError:
            pass
        with conn:
            # Serialize first-owner admission across independently opened engines.
            conn.execute("BEGIN IMMEDIATE")
            SqliteEngine._validate_tenant_file_owner(conn, tenant_id)
            for statement in ENSURE_STATEMENTS:
                conn.execute(statement)
            evidence_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(evidence)")
            }
            if "document_segment_id" not in evidence_columns:
                conn.execute("ALTER TABLE evidence ADD COLUMN document_segment_id TEXT")
            if "retired_at" not in evidence_columns:
                conn.execute("ALTER TABLE evidence ADD COLUMN retired_at TEXT")
            if "temporal_anchors" not in evidence_columns:
                conn.execute(
                    "ALTER TABLE evidence ADD COLUMN temporal_anchors TEXT NOT NULL DEFAULT ''"
                )
                if "anchor_version" in evidence_columns:
                    conn.execute("UPDATE evidence SET anchor_version = 0")
            if "anchor_version" not in evidence_columns:
                # Rows start at 0, so the batched backfill after open re-derives them.
                conn.execute(
                    "ALTER TABLE evidence ADD COLUMN anchor_version INTEGER NOT NULL DEFAULT 0"
                )
                conn.execute(
                    "DELETE FROM meta WHERE key IN ('temporal_anchor_version', 'temporal_anchor_backfill')"
                )
            if "temporal_intervals" not in evidence_columns:
                # NULL means not yet derived: reads derive it, the anchor backfill persists it.
                conn.execute("ALTER TABLE evidence ADD COLUMN temporal_intervals TEXT")
            # Keeps the stale-row probe after every open cheap.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS evidence_anchor_version_idx ON evidence(anchor_version)"
            )
            # Older stores kept '_' inside FTS tokens; identifier parts need the
            # current tokenizer, so recreate the table and re-index it below.
            fts_table = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'evidence_fts'"
            ).fetchone()
            retokenize = fts_table is not None and "tokenchars" in (fts_table[0] or "")
            if retokenize:
                conn.execute("DROP TABLE evidence_fts")
                conn.execute(next(
                    statement for statement in ENSURE_STATEMENTS
                    if statement.strip().startswith("CREATE VIRTUAL TABLE IF NOT EXISTS evidence_fts")
                ))
            # Migrate legacy evidence_fts triggers so metadata-only updates do not
            # re-index content and learning_tool_result/erased rows stay excluded.
            fts_triggers = {
                row[0]: (row[1] or "")
                for row in conn.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
                    "AND name IN ('evidence_fts_ai', 'evidence_fts_ad', 'evidence_fts_au')"
                ).fetchall()
            }
            if (
                retokenize
                or "learning_tool_result" not in fts_triggers.get("evidence_fts_ai", "")
                or "new.erased = 0" not in fts_triggers.get("evidence_fts_ai", "")
                or "learning_tool_result" not in fts_triggers.get("evidence_fts_ad", "")
                or "learning_tool_result" not in fts_triggers.get("evidence_fts_au", "")
                or "learning_host_amendment" not in fts_triggers.get("evidence_fts_ai", "")
                or "learning_host_amendment" not in fts_triggers.get("evidence_fts_ad", "")
                or "learning_host_amendment" not in fts_triggers.get("evidence_fts_au", "")
                or "AFTER UPDATE OF" not in fts_triggers.get("evidence_fts_au", "")
                or "temporal_anchors" not in fts_triggers.get("evidence_fts_au", "")
                or "new.erased = 0" not in fts_triggers.get("evidence_fts_au", "")
            ):
                conn.execute("DROP TRIGGER IF EXISTS evidence_fts_ai")
                conn.execute("DROP TRIGGER IF EXISTS evidence_fts_ad")
                conn.execute("DROP TRIGGER IF EXISTS evidence_fts_au")
                conn.execute(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS evidence_fts_ai AFTER INSERT ON evidence
                    WHEN new.source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL} AND new.erased = 0
                    BEGIN
                        INSERT INTO evidence_fts(rowid, cid, tenant_id, branch, content)
                        VALUES (
                            new.rowid,
                            new.cid,
                            new.tenant_id,
                            new.branch,
                            CASE
                                WHEN new.content != '' AND new.temporal_anchors != ''
                                    THEN new.content || char(10) || new.temporal_anchors
                                ELSE new.content
                            END
                        );
                    END
                    """
                )
                conn.execute(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS evidence_fts_ad AFTER DELETE ON evidence
                    WHEN old.source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL}
                    BEGIN
                        DELETE FROM evidence_fts WHERE rowid = old.rowid;
                    END
                    """
                )
                conn.execute(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS evidence_fts_au
                    AFTER UPDATE OF cid, tenant_id, branch, content, source_type, erased, temporal_anchors ON evidence
                    BEGIN
                        DELETE FROM evidence_fts WHERE rowid = old.rowid;
                        INSERT INTO evidence_fts(rowid, cid, tenant_id, branch, content)
                        SELECT
                            new.rowid,
                            new.cid,
                            new.tenant_id,
                            new.branch,
                            CASE
                                WHEN new.content != '' AND new.temporal_anchors != ''
                                    THEN new.content || char(10) || new.temporal_anchors
                                ELSE new.content
                            END
                        WHERE new.source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL} AND new.erased = 0;
                    END
                    """
                )
                conn.execute("DELETE FROM evidence_fts")
                conn.execute(
                    f"""
                    INSERT INTO evidence_fts(rowid, cid, tenant_id, branch, content)
                    SELECT
                        rowid,
                        cid,
                        tenant_id,
                        branch,
                        CASE
                            WHEN content != '' AND temporal_anchors != ''
                                THEN content || char(10) || temporal_anchors
                            ELSE content
                        END
                    FROM evidence
                    WHERE tenant_id = ? AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL} AND erased = 0
                    """,
                    (tenant_id,),
                )
            # Migrate legacy memory_source_relations_update trigger to skip no-op rewrites.
            rel_upd_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'trigger' "
                "AND name = 'memory_source_relations_update'"
            ).fetchone()
            if rel_upd_row is not None and (
                "WHEN" not in (rel_upd_row[0] or "") or "revision - 4096" in (rel_upd_row[0] or "")
            ):
                conn.execute("DROP TRIGGER IF EXISTS memory_source_relations_update")
                conn.execute(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS memory_source_relations_update
                    AFTER UPDATE ON relations
                    {_RELATION_UPDATE_WHEN}
                    BEGIN
                        INSERT INTO memory_source_revisions(tenant_id, revision)
                        VALUES (new.tenant_id, 1)
                        ON CONFLICT(tenant_id) DO UPDATE SET revision = revision + 1;
                        INSERT INTO memory_source_changes(tenant_id, revision, collection, branch, item_id)
                        SELECT new.tenant_id, revision, 'relations', new.branch, new.id
                        FROM memory_source_revisions
                        WHERE tenant_id = new.tenant_id;
                    END
                    """
                )
            # Replace older evidence/assertion update triggers so access marks stop counting as source changes.
            for statement in ENSURE_STATEMENTS:
                for trigger in ("memory_source_evidence_update", "memory_source_assertions_update"):
                    if statement.startswith(f"CREATE TRIGGER IF NOT EXISTS {trigger} "):
                        stored = conn.execute(
                            "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = ?",
                            (trigger,),
                        ).fetchone()
                        if stored is None or stored[0] != statement.replace(" IF NOT EXISTS", "", 1):
                            conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
                            conn.execute(statement)
            # FTS5 only marks deleted terms; secure-delete removes them, so a forgotten token leaves the index.
            # shortcut: needs SQLite 3.42, older builds keep erased terms until segments merge; a store that
            # has this option set can no longer be opened by SQLite older than 3.42.
            if sqlite3.sqlite_version_info >= (3, 42) and conn.execute(
                "SELECT 1 FROM evidence_fts_config WHERE k = 'secure-delete'"
            ).fetchone() is None:
                conn.execute("INSERT INTO evidence_fts(evidence_fts, rank) VALUES('secure-delete', 1)")
            page_columns = {row[1] for row in conn.execute("PRAGMA table_info(knowledge_pages)")}
            if "maintenance" not in page_columns:
                conn.execute("ALTER TABLE knowledge_pages ADD COLUMN maintenance TEXT NOT NULL DEFAULT '{}'")
            if "embedding" not in page_columns:
                conn.execute("ALTER TABLE knowledge_pages ADD COLUMN embedding BLOB")
            for _emb_table in ("assertions", "preferences", "observations"):
                _cols = {
                    row[1] for row in conn.execute(f"PRAGMA table_info({_emb_table})")
                }
                if "embedding" not in _cols:
                    conn.execute(f"ALTER TABLE {_emb_table} ADD COLUMN embedding BLOB")
            for _emb_table in ("assertions", "preferences", "observations", "knowledge_pages"):
                # The vector space (embedding_space_id) an item vector was written in.
                if "embedding_space" not in {row[1] for row in conn.execute(f"PRAGMA table_info({_emb_table})")}:
                    conn.execute(f"ALTER TABLE {_emb_table} ADD COLUMN embedding_space TEXT")
            working_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(working_memory)")
            }
            if "trust_tier" not in working_columns:
                conn.execute(
                    "ALTER TABLE working_memory ADD COLUMN trust_tier INTEGER NOT NULL "
                    "DEFAULT 0 CHECK (trust_tier BETWEEN 0 AND 4)"
                )
            if "salience" not in working_columns:
                conn.execute(
                    "ALTER TABLE working_memory ADD COLUMN salience REAL NOT NULL DEFAULT 0.5"
                )
            if "access_count" not in working_columns:
                conn.execute(
                    "ALTER TABLE working_memory ADD COLUMN access_count INTEGER NOT NULL DEFAULT 0"
                )
            if "last_accessed_at" not in working_columns:
                conn.execute(
                    "ALTER TABLE working_memory ADD COLUMN last_accessed_at TEXT"
                )
            if "superseded_by" not in working_columns:
                conn.execute("ALTER TABLE working_memory ADD COLUMN superseded_by TEXT")
            # Needs salience, which stores older than the column only get from the ALTER above.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS working_memory_eviction_idx "
                "ON working_memory(tenant_id, session_id, status, salience, created_at)"
            )
            # Lease C residual #3 (Plan CR-C1 admit): migration-safe relation columns.
            relation_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(relations)")
            }
            relation_alters = (
                (
                    "weight",
                    "ALTER TABLE relations ADD COLUMN weight REAL NOT NULL DEFAULT 1.0",
                ),
                ("recorded_at", "ALTER TABLE relations ADD COLUMN recorded_at TEXT"),
                ("expired_at", "ALTER TABLE relations ADD COLUMN expired_at TEXT"),
                (
                    "justification_id",
                    "ALTER TABLE relations ADD COLUMN justification_id TEXT",
                ),
                (
                    "status",
                    "ALTER TABLE relations ADD COLUMN status TEXT NOT NULL DEFAULT 'active'",
                ),
            )
            for name, statement in relation_alters:
                if name not in relation_columns:
                    conn.execute(statement)
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value "
                "WHERE CAST(value AS INTEGER) < CAST(excluded.value AS INTEGER)",
                (str(SCHEMA_VERSION),),
            )
            conn.execute(
                "INSERT OR IGNORE INTO branches(tenant_id, name, from_branch, kind, created_at) "
                "VALUES (?, 'main', NULL, 'protected', ?)",
                (tenant_id, dt_to_json(utc_now())),
            )
            schema_ver = int(conn.execute("PRAGMA schema_version").fetchone()[0])
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_fast_stamp', ?)",
                (f"{_SCHEMA_FAST_STAMP}:{schema_ver}",),
            )

    def backfill_temporal_anchors(self, tenant_id: str) -> None:
        """Re-derive stale anchors now; opening the store already ran this once."""
        conn = self._connect(tenant_id)
        with self._lock:
            self._backfill_temporal_anchors(conn, tenant_id)

    @staticmethod
    def _backfill_temporal_anchors(
        conn: sqlite3.Connection, tenant_id: str, budget_s: float = 0.5, batch: int = 500
    ) -> None:
        """Re-derive anchors of rows an older resolver wrote, one short transaction per batch.

        Freshness is per row (``anchor_version``), so rows a still-running older
        release writes later are caught too, and rows a newer release wrote are
        never touched. Each batch commits, so interrupted opens lose nothing, and
        other processes wait for one batch at most.
        """
        version = TEMPORAL_ANCHOR_VERSION
        stale_sql = (
            "SELECT rowid, content, created_at, actor, metadata, temporal_anchors, source_type, erased "
            "FROM evidence WHERE anchor_version < ? LIMIT ?"
        )
        if not conn.execute(stale_sql, (version, 1)).fetchone():
            return
        deadline = time.monotonic() + budget_s
        while True:
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    # Erasure is re-checked inside each transaction, so a forget always wins.
                    rows = conn.execute(stale_sql, (version, batch)).fetchall()
                    updates: list[tuple[str, int, str, int]] = []
                    intervals_by_row: dict[int, str] = {}
                    for erow in rows:
                        intervals_by_row[erow["rowid"]] = "[]"
                        if erow["erased"] or not erow["content"] or erow["source_type"] in OPERATIONAL_SOURCE_TYPES:
                            continue
                        try:
                            row_meta = json.loads(erow["metadata"] or "{}")
                            source_tz = row_meta.get("source_timezone")
                        except (ValueError, AttributeError):
                            row_meta, source_tz = {}, None
                        anchor_text = format_temporal_anchor_index_text(
                            extract_write_time_temporal_anchors(
                                erow["content"] or "",
                                created_at=anchor_reference_time(erow["created_at"], row_meta),
                                actor=erow["actor"] or "user",
                                tz=source_tz,
                            )
                        )
                        intervals_by_row[erow["rowid"]] = json_text(
                            extract_write_time_temporal_intervals(
                                erow["content"] or "",
                                created_at=anchor_reference_time(erow["created_at"], row_meta),
                                actor=erow["actor"] or "user",
                                tz=source_tz,
                            )
                        )
                        if anchor_text != (erow["temporal_anchors"] or ""):
                            updates.append((anchor_text, version, intervals_by_row[erow["rowid"]], erow["rowid"]))
                    if updates:
                        conn.executemany(
                            "UPDATE evidence SET temporal_anchors = ?, anchor_version = ?, temporal_intervals = ? "
                            "WHERE rowid = ?",
                            updates,
                        )
                        # One wildcard source change per batch (anchor updates skip the row trigger).
                        conn.execute(
                            "INSERT INTO memory_source_revisions VALUES (?, 1) "
                            "ON CONFLICT(tenant_id) DO UPDATE SET revision = revision + 1",
                            (tenant_id,),
                        )
                        conn.execute(
                            "INSERT INTO memory_source_changes SELECT tenant_id, revision, '*', '*', '*' "
                            "FROM memory_source_revisions WHERE tenant_id = ?",
                            (tenant_id,),
                        )
                    # Unchanged rows only get the stamp: touching temporal_anchors would reindex them.
                    conn.executemany(
                        "UPDATE evidence SET anchor_version = ?, temporal_intervals = ? "
                        "WHERE rowid = ? AND anchor_version < ?",
                        [(version, intervals_by_row[erow["rowid"]], erow["rowid"], version) for erow in rows],
                    )
                    if len(rows) < batch:
                        return
            except sqlite3.OperationalError as exc:
                # Another process is writing or backfilling; the next open resumes.
                if (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    return
                raise
            if time.monotonic() >= deadline:
                return

    def close(self) -> None:
        """Close every cached tenant connection (tests / shutdown)."""
        thread: threading.Thread | None = None
        with self._async_access_lock:
            if self._async_access_queue is not None:
                self._async_access_queue.put(None)
                thread = self._async_access_thread
                self._async_access_queue = None
                self._async_access_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)
        with self._lock:
            for conn in self._connections.values():
                conn.close()
            self._connections.clear()
            self._validated_owners.clear()
            self._scan_oracle_memo.clear()
            self._graph_oracle_memo.clear()
            self.__dict__.pop("_learning_state_cache", None)
            self.__dict__.pop("_knowledge_context_cache", None)
            self._retrieval_result_cache_nonce = secrets.token_hex(16)

    def _insert_evidence(self, ev: Evidence) -> None:
        """Store-core evidence row write (append_evidence layers CID computation,
        policy gates, dedup, and journal wiring on top). Opens its own
        transaction; ``append_evidence`` uses :meth:`_insert_evidence_row` to
        share one commit with the audit write."""
        conn = self._connect(ev.tenant_id)
        with self._lock, conn:
            self._insert_evidence_row(conn, ev)

    @staticmethod
    def _insert_evidence_row(conn: sqlite3.Connection, ev: Evidence) -> None:
        """Execute the evidence INSERT on ``conn`` without owning the transaction."""
        conn.execute(_EVIDENCE_INSERT, _evidence_insert_values(ev))

    @staticmethod
    def _write_evidence_mutable(conn: sqlite3.Connection, ev: Evidence) -> None:
        """Rewrite the mutable evidence columns from ``ev``. Content and the
        erased flag are never written and an erased row is never touched, so a
        stale ``ev`` snapshot cannot undo a forget."""
        conn.execute(
            "UPDATE evidence SET metadata = ?, embedding = ?, "
            "sensitivity = ?, access_policy = ? "
            "WHERE tenant_id = ? AND branch = ? AND cid = ? AND erased = 0",
            (
                json_text(ev.metadata),
                pack_embedding(ev.embedding, dtype=stored_embedding_dtype()),
                int(ev.sensitivity),
                json_text(ev.access_policy),
                ev.tenant_id,
                ev.branch,
                ev.cid,
            ),
        )

    @staticmethod
    def _write_evidence_metadata(conn: sqlite3.Connection, ev: Evidence) -> None:
        """Access marks change metadata only: leave the embedding blob (and its
        stored dtype) alone. Same erased guard as ``_write_evidence_mutable``."""
        conn.execute(
            "UPDATE evidence SET metadata = ? "
            "WHERE tenant_id = ? AND branch = ? AND cid = ? AND erased = 0",
            (json_text(ev.metadata), ev.tenant_id, ev.branch, ev.cid),
        )

    def _require_branch(
        self, conn: sqlite3.Connection, tenant_id: str, branch: str
    ) -> None:
        """Local-parity branch guard — raises BEFORE the composite FK can fire
        so hostile/unknown branches surface as ``ValueError`` not IntegrityError."""
        row = conn.execute(
            "SELECT 1 FROM branches WHERE tenant_id = ? AND name = ?",
            (tenant_id, branch),
        ).fetchone()
        if row is None:
            raise ValueError(f"unknown branch: {branch}")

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
    ) -> None:
        """Public audit entrypoint matching ``LocalMemoryEngine._audit`` (the
        parity oracle) exactly — no ``conn``/``cur`` first arg — so shared
        consumers that signature-sniff for a Local-shaped ``_audit`` (e.g.
        ``learning.py``'s LearningModule) write through here. Opens its own
        connection + transaction; internal engine methods that already own a
        transaction call :meth:`_audit_row` directly."""
        with self._lock:
            conn = self._connect(tenant_id or "__system__")
            with conn:
                self._audit_row(
                    conn,
                    tenant_id,
                    actor,
                    op,
                    target_id,
                    diff,
                    source=source,
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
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

    def _audit_row(
        self,
        conn: sqlite3.Connection,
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
        """Append an audit row riding the caller's transaction; the record dict
        byte-matches ``LocalMemoryEngine._audit`` (round-trips via export).

        ``event_id`` / ``occurred_at`` mirror Local's deterministic-fire audit
        path: when supplied (prospective-memory fire), the record ``id`` and
        ``at`` are the caller's deterministic values instead of ``new_id()`` /
        ``utc_now()``, so a replay at a different wall clock cannot mint a
        second receipt (idempotency invariant)."""
        normalized_tags = sorted(set(capability_tags or []))
        audit_diff = dict(diff)
        audit_diff.setdefault("source", source or actor)
        if trust_tier is not None:
            audit_diff.setdefault("trust_tier", trust_tier)
        if normalized_tags:
            audit_diff.setdefault("capability_tags", normalized_tags)
        event_time = occurred_at or utc_now()
        if event_time.tzinfo is None:
            raise ValueError("audit event time must be timezone-aware")
        if event_id is not None and conn.execute(
            "SELECT 1 FROM audit_log WHERE json_valid(record) "
            "AND json_extract(record, '$.id') = ? LIMIT 1",
            (event_id,),
        ).fetchone():
            return
        record = {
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
        conn.execute(
            "INSERT INTO audit_log(tenant_id, record) VALUES (?, ?)",
            (tenant_id, json_text(record)),
        )
        # Security audit stream (§3): every mediated write emits an entry carrying
        # actor · source · trust-tier · diff (all four persisted in `record`);
        # surface the live per-write counter for the observability checklist.
        self.metrics.increment("sqlite.audit.writes")

    def _erased_evidence_rows(
        self, conn: sqlite3.Connection, tenant_id: str, branch: str
    ) -> list[Evidence]:
        """Erased evidence for the erased-replay blocklist probe (insertion order
        matches Local's dict iteration so 'first match' semantics are identical)."""
        rows = conn.execute(
            "SELECT * FROM evidence WHERE tenant_id = ? AND branch = ? AND erased = 1 ORDER BY rowid",
            (tenant_id, branch),
        ).fetchall()
        return [_evidence_from_row(row) for row in rows]

    def _working_provenance(
        self, conn: sqlite3.Connection, values: dict[str, Any]
    ) -> tuple[int, list[str]]:
        """Validate all backing evidence before a working read or mutation."""
        if values["trust_tier"] > int(self.policy.max_trust_tier):
            raise PermissionError(
                "working item exceeds the working write trust ceiling"
            )
        trust_tiers: list[int] = [values["trust_tier"]]
        capability_tags: set[str] = set(values["capability_tags"])
        sensitivities = [values["sensitivity"]]
        access_policies = [
            validate_access_policy(
                values["access_policy"],
                tenant_id=values["tenant_id"],
                location="working_memory.access_policy",
            )
        ]
        for cid in values["evidence_ids"]:
            row = conn.execute(
                "SELECT * FROM evidence "
                "WHERE tenant_id = ? AND branch = 'main' AND cid = ?",
                (values["tenant_id"], cid),
            ).fetchone()
            if row is None:
                raise ValueError(
                    f"evidence {cid!r} is missing or outside the working tenant"
                )
            evidence = _evidence_from_row(row)
            if evidence.erased:
                raise ValueError(f"evidence {cid!r} is erased")
            if evidence.retired_at is not None:
                raise ValueError(f"evidence {cid!r} is retired")
            if evidence.user_id != values["user_id"]:
                raise ValueError("working item user must match originating evidence")
            if evidence.session_id != values["session_id"]:
                raise ValueError("working item session must match originating evidence")
            if type(evidence.trust_tier) is not int:
                raise ValueError("originating evidence trust tier is invalid")
            if (
                not int(TrustTier.DIRECT_USER)
                <= evidence.trust_tier
                <= int(TrustTier.UNTRUSTED_EXTERNAL)
            ):
                raise ValueError("originating evidence trust tier is out of range")
            if evidence.trust_tier > int(self.policy.max_trust_tier):
                raise PermissionError(
                    "originating evidence exceeds the working write trust ceiling"
                )
            trust_tiers.append(evidence.trust_tier)
            if type(evidence.capability_tags) is not list or any(
                type(tag) is not str or not tag.strip()
                for tag in evidence.capability_tags
            ):
                raise ValueError("originating evidence capability tags are invalid")
            capability_tags.update(evidence.capability_tags)
            if type(evidence.sensitivity) is not int or isinstance(
                evidence.sensitivity, bool
            ):
                raise ValueError("originating evidence sensitivity is invalid")
            if evidence.sensitivity < 0:
                raise ValueError("originating evidence sensitivity is negative")
            sensitivities.append(evidence.sensitivity)
            access_policies.append(
                validate_access_policy(
                    evidence.access_policy,
                    tenant_id=values["tenant_id"],
                    location="evidence.access_policy",
                )
            )
        values["capability_tags"] = sorted(capability_tags)
        values["sensitivity"] = max(sensitivities)
        values["access_policy"] = merge_access_policies(
            access_policies,
            tenant_id=values["tenant_id"],
        )
        values["trust_tier"] = max(trust_tiers)
        return values["trust_tier"], values["capability_tags"]

    @staticmethod
    def _working_insert_values(values: dict[str, Any]) -> tuple[Any, ...]:
        return (
            values["tenant_id"],
            values["session_id"],
            values["item_id"],
            values["user_id"],
            values["agent_id"],
            values["kind"],
            values["task_id"],
            values["content"],
            dt_to_json(values["created_at"]),
            dt_to_json(values["expires_at"]),
            values["trust_tier"],
            json_text(values["capability_tags"]),
            values["sensitivity"],
            values["status"],
            dt_to_json(values["expired_at"]),
            json_text(values["evidence_ids"]),
            json_text(values["access_policy"]),
            json_text(values["metadata"]),
            float(values.get("salience", 0.5)),
            int(values.get("access_count", 0)),
            dt_to_json(values.get("last_accessed_at")),
            values.get("superseded_by"),
        )

    def _evict_working_session_capacity(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        session_id: str,
        incoming_created_at: datetime,
        capacity: int | None,
        actor: str,
    ) -> None:
        if capacity is None or capacity <= 0:
            return
        row = conn.execute(
            "SELECT COUNT(*) FROM working_memory "
            "WHERE tenant_id = ? AND session_id = ? AND status = 'active'",
            (tenant_id, session_id),
        ).fetchone()
        active_count = row[0] if row else 0
        if active_count + 1 <= capacity:
            return
        deficit = (active_count + 1) - capacity
        candidates = conn.execute(
            "SELECT * FROM working_memory "
            "WHERE tenant_id = ? AND session_id = ? AND status = 'active' "
            "AND kind NOT IN ('active_goal', 'active_constraint', 'current_plan') "
            "ORDER BY salience ASC, created_at ASC, item_id ASC "
            "LIMIT ?",
            (tenant_id, session_id, deficit),
        ).fetchall()
        for cand_row in candidates:
            cand_item = _working_from_row(cand_row)
            cand_values = _working_payload(cand_item)
            trust_tier, capability_tags = self._working_provenance(conn, cand_values)
            cand_values["status"] = "expired"
            cand_values["expired_at"] = incoming_created_at
            cand_values["metadata"] = dict(cand_values["metadata"] or {})
            cand_values["metadata"]["evicted"] = True
            cand_values["metadata"]["eviction_reason"] = "capacity"
            conn.execute(
                "UPDATE working_memory "
                "SET status = 'expired', expired_at = ?, metadata = ? "
                "WHERE tenant_id = ? AND session_id = ? AND item_id = ? AND status = 'active'",
                (
                    dt_to_json(incoming_created_at),
                    json_text(cand_values["metadata"]),
                    tenant_id,
                    session_id,
                    cand_values["item_id"],
                ),
            )
            audit_diff = _working_audit_diff(
                cand_values, status="expired", sweep=incoming_created_at
            )
            audit_diff["reason"] = "capacity_eviction"
            self._audit_row(
                conn,
                tenant_id,
                actor,
                "expire_working",
                cand_values["item_id"],
                audit_diff,
                source="working_memory",
                trust_tier=trust_tier,
                capability_tags=capability_tags,
                event_id=content_cid(
                    "working_memory_audit",
                    {
                        "tenant_id": tenant_id,
                        "session_id": session_id,
                        "item_id": cand_values["item_id"],
                        "op": "expire_working",
                        "reason": "capacity_eviction",
                    },
                ),
                occurred_at=incoming_created_at,
            )

    def put_working(
        self,
        item: Any,
        *,
        max_working_items_per_session: int | None = None,
    ) -> str:
        """Persist one validated working item and its audit event atomically."""
        if not isinstance(item, WorkingMemoryItem):
            raise TypeError("item must be a WorkingMemoryItem")
        values = _working_payload(item)
        if values["status"] != "active":
            raise ValueError("put_working accepts only active working items")
        with self._lock:
            conn = self._connect(values["tenant_id"])
            try:
                conn.execute("BEGIN IMMEDIATE")
                effective_capacity = (
                    max_working_items_per_session
                    if max_working_items_per_session is not None
                    else getattr(self.policy, "max_working_items_per_session", None)
                )
                self._evict_working_session_capacity(
                    conn,
                    values["tenant_id"],
                    values["session_id"],
                    values["created_at"],
                    effective_capacity,
                    actor=values["agent_id"],
                )

                trust_tier, capability_tags = self._working_provenance(conn, values)
                audit_diff = _working_audit_diff(values, status="active")
                event_id = content_cid("put_working", _working_snapshot(values))
                conn.execute(
                    "INSERT INTO working_memory ("
                    "tenant_id, session_id, item_id, user_id, agent_id, kind, task_id, content, "
                    "created_at, expires_at, trust_tier, capability_tags, sensitivity, status, expired_at, "
                    "evidence_ids, access_policy, metadata, salience, access_count, last_accessed_at, superseded_by"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    self._working_insert_values(values),
                )
                self._audit_row(
                    conn,
                    values["tenant_id"],
                    values["agent_id"],
                    "put_working",
                    values["item_id"],
                    audit_diff,
                    source="working_memory",
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                    event_id=event_id,
                    occurred_at=values["created_at"],
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                message = str(exc).upper()
                if "UNIQUE" in message or "PRIMARY KEY" in message:
                    raise ValueError(
                        f"working item already exists: {values['item_id']!r}"
                    ) from exc
                raise
            except BaseException:
                conn.rollback()
                raise
            item.capability_tags = list(values["capability_tags"])
            item.trust_tier = values["trust_tier"]
            item.sensitivity = values["sensitivity"]
            item.access_policy = copy.deepcopy(values["access_policy"])
            return values["item_id"]

    def replace_working(
        self,
        item: Any,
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
        values = _working_payload(item)

        with self._lock:
            conn = self._connect(values["tenant_id"])
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT 1 FROM working_memory WHERE tenant_id = ? AND session_id = ? AND item_id = ?",
                    (values["tenant_id"], values["session_id"], values["item_id"]),
                ).fetchone()
                if existing:
                    raise ValueError(
                        f"working item already exists: {values['item_id']!r}"
                    )

                items_to_supersede: list[dict[str, Any]] = []
                if supersedes_item_id is not None:
                    row = conn.execute(
                        "SELECT * FROM working_memory WHERE tenant_id = ? AND session_id = ? AND item_id = ? AND status = 'active'",
                        (values["tenant_id"], values["session_id"], supersedes_item_id),
                    ).fetchone()
                    if row is None:
                        raise KeyError(
                            f"working item to supersede {supersedes_item_id!r} not found in session"
                        )
                    items_to_supersede.append(_working_payload(_working_from_row(row)))
                elif singleton_kind or values["kind"] in {
                    "active_goal",
                    "current_plan",
                }:
                    rows = conn.execute(
                        "SELECT * FROM working_memory WHERE tenant_id = ? AND session_id = ? AND status = 'active' AND kind = ?",
                        (values["tenant_id"], values["session_id"], values["kind"]),
                    ).fetchall()
                    items_to_supersede.extend(
                        _working_payload(_working_from_row(r)) for r in rows
                    )
                else:
                    raise ValueError(
                        "supersedes_item_id is required when singleton_kind is not enabled"
                    )

                superseded_ids = []
                for old_val in items_to_supersede:
                    old_tt, old_ct = self._working_provenance(conn, old_val)
                    old_val["status"] = "expired"
                    old_val["expired_at"] = values["created_at"]
                    old_val["superseded_by"] = values["item_id"]
                    old_val["metadata"] = dict(old_val["metadata"] or {})
                    old_val["metadata"]["superseded_by"] = values["item_id"]
                    superseded_ids.append(old_val["item_id"])

                    conn.execute(
                        "UPDATE working_memory "
                        "SET status = 'expired', expired_at = ?, superseded_by = ?, metadata = ? "
                        "WHERE tenant_id = ? AND session_id = ? AND item_id = ? AND status = 'active'",
                        (
                            dt_to_json(values["created_at"]),
                            values["item_id"],
                            json_text(old_val["metadata"]),
                            values["tenant_id"],
                            values["session_id"],
                            old_val["item_id"],
                        ),
                    )
                    old_diff = _working_audit_diff(
                        old_val, status="expired", sweep=values["created_at"]
                    )
                    old_diff["superseded_by"] = values["item_id"]
                    self._audit_row(
                        conn,
                        values["tenant_id"],
                        values["agent_id"],
                        "expire_working",
                        old_val["item_id"],
                        old_diff,
                        source="working_memory",
                        trust_tier=old_tt,
                        capability_tags=old_ct,
                        event_id=content_cid(
                            "working_memory_audit",
                            {
                                "tenant_id": old_val["tenant_id"],
                                "session_id": old_val["session_id"],
                                "item_id": old_val["item_id"],
                                "op": "replace_working_supersede",
                            },
                        ),
                        occurred_at=values["created_at"],
                    )

                if superseded_ids:
                    values["metadata"] = dict(values["metadata"] or {})
                    values["metadata"]["supersedes"] = list(superseded_ids)

                effective_capacity = (
                    max_working_items_per_session
                    if max_working_items_per_session is not None
                    else getattr(self.policy, "max_working_items_per_session", None)
                )
                self._evict_working_session_capacity(
                    conn,
                    values["tenant_id"],
                    values["session_id"],
                    values["created_at"],
                    effective_capacity,
                    actor=values["agent_id"],
                )

                trust_tier, capability_tags = self._working_provenance(conn, values)
                conn.execute(
                    "INSERT INTO working_memory ("
                    "tenant_id, session_id, item_id, user_id, agent_id, kind, task_id, content, "
                    "created_at, expires_at, trust_tier, capability_tags, sensitivity, status, expired_at, "
                    "evidence_ids, access_policy, metadata, salience, access_count, last_accessed_at, superseded_by"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    self._working_insert_values(values),
                )
                put_diff = _working_audit_diff(values, status="active")
                if superseded_ids:
                    put_diff["supersedes"] = list(superseded_ids)
                event_id = content_cid("put_working", _working_snapshot(values))
                self._audit_row(
                    conn,
                    values["tenant_id"],
                    values["agent_id"],
                    "put_working",
                    values["item_id"],
                    put_diff,
                    source="working_memory",
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                    event_id=event_id,
                    occurred_at=values["created_at"],
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                message = str(exc).upper()
                if "UNIQUE" in message or "PRIMARY KEY" in message:
                    raise ValueError(
                        f"working item already exists: {values['item_id']!r}"
                    ) from exc
                raise
            except BaseException:
                conn.rollback()
                raise

            item.capability_tags = list(values["capability_tags"])
            item.trust_tier = values["trust_tier"]
            item.sensitivity = values["sensitivity"]
            item.access_policy = copy.deepcopy(values["access_policy"])
            if superseded_ids:
                item.metadata = dict(item.metadata or {})
                item.metadata["supersedes"] = list(superseded_ids)
            return values["item_id"]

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
    ) -> Any | None:
        """Rehearse an active working item, incrementing access_count and updating last_accessed_at."""
        clock_arg = accessed_at if accessed_at is not None else touched_at
        clock = (
            self._require_working_clock(clock_arg, "accessed_at")
            if clock_arg is not None
            else utc_now()
        )

        with self._lock:
            conn = self._connect(tenant_id)
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM working_memory "
                    "WHERE tenant_id = ? AND session_id = ? AND item_id = ? "
                    "AND status = 'active' AND created_at <= ?",
                    (tenant_id, session_id, item_id, dt_to_json(clock)),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    return None

                values = _working_payload(_working_from_row(row))
                hard_ceiling = values["created_at"] + timedelta(hours=24)
                if clock > hard_ceiling:
                    conn.rollback()
                    return None

                trust_tier, capability_tags = self._working_provenance(conn, values)

                values["access_count"] = int(values.get("access_count", 0)) + 1
                values["last_accessed_at"] = clock

                if salience is not None:
                    values["salience"] = min(1.0, max(0.0, float(salience)))
                elif salience_delta is not None:
                    values["salience"] = min(
                        1.0,
                        max(
                            0.0,
                            float(values.get("salience", 0.5)) + float(salience_delta),
                        ),
                    )

                hard_ceiling = values["created_at"] + timedelta(hours=24)
                if extend_ttl_seconds is not None and float(extend_ttl_seconds) > 0.0:
                    proposed = clock + timedelta(seconds=float(extend_ttl_seconds))
                    values["expires_at"] = min(
                        hard_ceiling, max(values["expires_at"], proposed)
                    )

                conn.execute(
                    "UPDATE working_memory "
                    "SET access_count = ?, last_accessed_at = ?, salience = ?, expires_at = ? "
                    "WHERE tenant_id = ? AND session_id = ? AND item_id = ? AND status = 'active'",
                    (
                        values["access_count"],
                        dt_to_json(values["last_accessed_at"]),
                        values["salience"],
                        dt_to_json(values["expires_at"]),
                        tenant_id,
                        session_id,
                        item_id,
                    ),
                )
                audit_diff = {
                    "tenant_id": tenant_id,
                    "session_id": session_id,
                    "item_id": item_id,
                    "access_count": values["access_count"],
                    "last_accessed_at": values["last_accessed_at"].isoformat(),
                    "salience": values["salience"],
                    "expires_at": values["expires_at"].isoformat(),
                    "status": "active",
                }
                self._audit_row(
                    conn,
                    tenant_id,
                    values["agent_id"],
                    "touch_working",
                    item_id,
                    audit_diff,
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
                            "access_count": values["access_count"],
                        },
                    ),
                    occurred_at=clock,
                )
                conn.commit()
                return _working_from_values(values)
            except BaseException:
                conn.rollback()
                raise

    @staticmethod
    def _require_working_clock(value: datetime, field_name: str) -> datetime:
        return _working_datetime(value, field_name)

    def get_working(
        self, tenant_id: str, session_id: str, item_id: str, *, as_of: datetime
    ) -> Any | None:
        """Return a detached active item only inside its half-open TTL window."""
        moment = self._require_working_clock(as_of, "as_of")
        with self._lock:
            conn = self._connect(tenant_id)
            row = conn.execute(
                "SELECT * FROM working_memory "
                "WHERE tenant_id = ? AND session_id = ? AND item_id = ? "
                "AND status = 'active' AND created_at <= ? AND expires_at > ?",
                (
                    tenant_id,
                    session_id,
                    item_id,
                    dt_to_json(moment),
                    dt_to_json(moment),
                ),
            ).fetchone()
            if row is None:
                return None
            values = _working_payload(_working_from_row(row))
            self._working_provenance(conn, values)
            return _working_from_values(values)

    def list_working(
        self, tenant_id: str, session_id: str, *, as_of: datetime
    ) -> list[Any]:
        """List visible working items in the shared created-desc/id order."""
        moment = self._require_working_clock(as_of, "as_of")
        with self._lock:
            conn = self._connect(tenant_id)
            rows = conn.execute(
                "SELECT * FROM working_memory "
                "WHERE tenant_id = ? AND session_id = ? AND status = 'active' "
                "AND created_at <= ? AND expires_at > ? "
                "ORDER BY created_at DESC, item_id ASC",
                (tenant_id, session_id, dt_to_json(moment), dt_to_json(moment)),
            ).fetchall()
            values = [_working_payload(_working_from_row(row)) for row in rows]
            for item_values in values:
                self._working_provenance(conn, item_values)
            return [_working_from_values(item_values) for item_values in values]

    def expire_working(
        self,
        tenant_id: str,
        *,
        session_id: str | None = None,
        expired_at: datetime,
        user_id: str | None = None,
        agent_id: str | None = None,
        task_id: str | None = None,
        branch: str | None = None,
    ) -> list[Any]:
        """Atomically transition due items to expired, auditing each once."""
        sweep = self._require_working_clock(expired_at, "expired_at")
        with self._lock:
            conn = self._connect(tenant_id)
            try:
                # BEGIN IMMEDIATE is the cross-connection linearization point:
                # two engine instances on the same tenant file cannot both
                # select and expire the same active rows.
                conn.execute("BEGIN IMMEDIATE")
                query = (
                    "SELECT * FROM working_memory WHERE tenant_id = ? "
                    "AND status = 'active' AND expires_at <= ?"
                )
                params: list[Any] = [tenant_id, dt_to_json(sweep)]
                if session_id is not None:
                    query += " AND session_id = ?"
                    params.append(session_id)
                for column, value in (
                    ("user_id", user_id),
                    ("agent_id", agent_id),
                    ("task_id", task_id),
                ):
                    if value is not None:
                        query += f" AND {column} = ?"
                        params.append(value)
                if branch is not None:
                    query += " AND json_extract(metadata, '$.branch') = ?"
                    params.append(branch)
                query += " ORDER BY expires_at ASC, session_id ASC, item_id ASC"
                rows = conn.execute(query, params).fetchall()
                due_values = [_working_payload(_working_from_row(row)) for row in rows]
                # Validate the complete batch before changing the first row or
                # appending the first audit record.
                audit_context = [
                    self._working_provenance(conn, values) for values in due_values
                ]
                expired_values: list[dict[str, Any]] = []
                for values, (trust_tier, capability_tags) in zip(
                    due_values, audit_context, strict=True
                ):
                    values["capability_tags"] = capability_tags
                    values["status"] = "expired"
                    values["expired_at"] = sweep
                    updated = conn.execute(
                        "UPDATE working_memory SET trust_tier = ?, capability_tags = ?, sensitivity = ?, "
                        "access_policy = ?, status = 'expired', expired_at = ? "
                        "WHERE tenant_id = ? AND session_id = ? AND item_id = ? "
                        "AND status = 'active'",
                        (
                            values["trust_tier"],
                            json_text(values["capability_tags"]),
                            values["sensitivity"],
                            json_text(values["access_policy"]),
                            dt_to_json(values["expired_at"]),
                            values["tenant_id"],
                            values["session_id"],
                            values["item_id"],
                        ),
                    )
                    if updated.rowcount != 1:
                        raise RuntimeError(
                            "working-memory expiry lost its serialization claim"
                        )
                    audit_diff = _working_audit_diff(
                        values, status="expired", sweep=sweep
                    )
                    self._audit_row(
                        conn,
                        values["tenant_id"],
                        values["agent_id"],
                        "expire_working",
                        values["item_id"],
                        audit_diff,
                        source="working_memory",
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                        event_id=content_cid(
                            "expire_working",
                            {
                                "tenant_id": values["tenant_id"],
                                "session_id": values["session_id"],
                                "item_id": values["item_id"],
                                "deadline": values["expires_at"].isoformat(),
                                "sweep": sweep.isoformat(),
                            },
                        ),
                        occurred_at=sweep,
                    )
                    expired_values.append(values)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            return [_working_from_values(values) for values in expired_values]

    def _self_generation_budget_usage(
        self, conn: sqlite3.Connection, *, tenant_id: str, branch: str
    ) -> tuple[int, int]:
        """Non-erased self-generated/simulated event + byte counts (Local parity)."""
        events = 0
        byte_count = 0
        ticks = 0
        # NOT INDEXED: newest-first rowid scan that stops early; the PK index would sort every row.
        for row in conn.execute(
            "SELECT * FROM evidence NOT INDEXED WHERE tenant_id = ? AND branch = ? "
            "AND erased = 0 ORDER BY rowid DESC",
            (tenant_id, branch),
        ):
            item = _evidence_from_row(row)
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

    def _fetch_evidence(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> Evidence | None:
        """Store-core evidence row read (no policy filtering — Task 3's
        get_evidence adds the erased/deepcopy contract)."""
        conn = self._connect(tenant_id)
        with self._lock:
            row = conn.execute(
                "SELECT * FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ?",
                (tenant_id, branch, cid),
            ).fetchone()
        if row is None:
            return None
        return _evidence_from_row(row)

    def write_fingerprint(self, tenant_id: str) -> tuple[int, int]:
        """Moves whenever anything in the tenant's database changes: this engine's own writes
        (``total_changes`` of its one cached connection) and commits by any other connection
        (``PRAGMA data_version``). Caches over the tenant's rows key on it."""
        with self._lock:
            conn = self._connect(tenant_id)
            return conn.total_changes, conn.execute("PRAGMA data_version").fetchone()[0]

    def mental_model_source_revision(self, tenant_id: str) -> int:
        with self._lock:
            row = self._connect(tenant_id).execute(
                "SELECT revision FROM memory_source_revisions WHERE tenant_id = ?", (tenant_id,)
            ).fetchone()
            return int(row[0]) if row else 0

    def list_branches(self, tenant_id: str) -> list[str]:
        with self._lock:
            return [row[0] for row in self._connect(tenant_id).execute(
                "SELECT name FROM branches WHERE tenant_id = ? ORDER BY name", (tenant_id,)
            )]

    def mental_model_source_changes(self, tenant_id: str, branch: str, after: int) -> list[tuple[str, str, str]]:
        if type(after) is not int or after < 0:
            raise ValueError("source revision must be a nonnegative integer")
        with self._lock:
            current = self.mental_model_source_revision(tenant_id)
            rows = self._connect(tenant_id).execute(
                "SELECT collection, branch, item_id FROM memory_source_changes "
                "WHERE tenant_id = ? AND revision > ? AND revision <= ? ORDER BY revision LIMIT 4097",
                (tenant_id, after, current),
            ).fetchall()
        if len(rows) != current - after or len(rows) > 4096:
            return [("*", "*", "*")]
        return list(dict.fromkeys(tuple(row) for row in rows if row[1] in {branch, "*"}))

    def prune_source_changes(self, tenant_id: str, keep: int = 4096, batch: int = 50_000) -> int:
        """Drop change rows older than the newest ``keep`` revisions, in short
        transactions. No reader looks further back: the scan oracles patch at
        most 128 revisions and :meth:`mental_model_source_changes` 4096."""
        pruned = 0
        while True:
            with self._lock:
                conn = self._connect(tenant_id)
                with conn:
                    current, oldest = conn.execute(
                        "SELECT (SELECT revision FROM memory_source_revisions WHERE tenant_id = ?), "
                        "(SELECT MIN(revision) FROM memory_source_changes WHERE tenant_id = ?)",
                        (tenant_id, tenant_id),
                    ).fetchone()
                    if current is None or oldest is None or oldest >= current - keep:
                        return pruned
                    pruned += conn.execute(
                        "DELETE FROM memory_source_changes WHERE tenant_id = ? AND revision < ?",
                        (tenant_id, min(oldest + batch, current - keep)),
                    ).rowcount

    def mental_model_source_rows(self, tenant_id: str, changes: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
        result = []
        parsers = {"evidence": _evidence_from_row, "assertions": _assertion_from_row,
                   "relations": _relation_from_row}
        with self._lock:
            conn = self._connect(tenant_id)
            for collection, branch, item_id in changes:
                if collection == "preferences":
                    row = conn.execute("SELECT record FROM preferences WHERE tenant_id = ? AND id = ?", (tenant_id, item_id)).fetchone()
                    record = json.loads(row[0]) if row else None
                else:
                    if collection not in parsers:
                        raise ValueError("unknown source collection")
                    column = "cid" if collection == "evidence" else "id"
                    row = conn.execute(
                        f"SELECT * FROM {collection} WHERE tenant_id = ? AND branch = ? AND {column} = ?",
                        (tenant_id, branch, item_id),
                    ).fetchone()
                    record = parsers[collection](row).to_dict() if row else None
                    if record and record.get("erased"):
                        record = None
                result.append({"key": (collection, branch, item_id), "record": record})
        return result

    def main_evidence(self, tenant_id: str) -> list[Evidence]:
        """Every live main-branch evidence row of the tenant, in insertion order."""
        conn = self._connect(tenant_id)
        with self._lock:
            rows = conn.execute(
                "SELECT * FROM evidence WHERE tenant_id = ? AND branch = 'main' "
                "AND erased = 0 AND retired_at IS NULL ORDER BY rowid",
                (tenant_id,),
            ).fetchall()
        return [_evidence_from_row(row) for row in rows]

    def evidence_metadata_values(
        self, tenant_id: str, user_id: str, fields: Sequence[str], branch: str = "main"
    ) -> set[str]:
        """Values of metadata ``fields`` (list items flattened) over a user's unerased rows, retired included."""
        if not fields:
            return set()
        like = " OR ".join("metadata LIKE ?" for _ in fields)  # prefilter; the JSON decides below
        with self._source_operation(tenant_id, branch, writable=False):
            rows = self._connect(tenant_id).execute(
                "SELECT metadata FROM evidence WHERE tenant_id = ? AND branch = ? AND erased = 0 "
                f"AND user_id = ? AND ({like})",
                (tenant_id, branch, user_id, *(f'%"{name}"%' for name in fields)),
            ).fetchall()
        return metadata_field_values((json.loads(raw or "{}") for (raw,) in rows), fields)

    # --- MemoryEngine Protocol surface (stubs name their implementing task) --

    def _check_source_scope(self, tenant_id: str, branch: str) -> dict[str, Any] | None:
        state = self._source_transaction_state
        if state is not None:
            if (state["tenant_id"], state["branch"]) != (tenant_id, branch):
                state["failed"] = True
                raise ValueError("source transaction tenant/branch scope mismatch")
            if state["failed"] or not state["connection"].in_transaction:
                state["failed"] = True
                raise RuntimeError("source transaction is aborted")
        return state

    @contextmanager
    def _source_operation(self, tenant_id: str, branch: str, *, writable: bool = True):
        with self._lock:
            state = self._check_source_scope(tenant_id, branch)
            if writable and self._mental_model_guard_state is not None:
                raise RuntimeError(
                    "source operations cannot run inside a mental model guard"
                )
            self._source_operation_depth += 1
            try:
                yield
            except BaseException:
                if state is not None:
                    state["failed"] = True
                raise
            finally:
                self._source_operation_depth -= 1

    #: Change rows readers need: ``_scan_oracle`` patches at most this many.
    SOURCE_CHANGE_WINDOW = 4096
    _TRIM_EVERY = 256
    _TRIM_BATCH = 2000

    def _maybe_trim_source_changes(self, conn: sqlite3.Connection, tenant_id: str) -> None:
        """Keep ``memory_source_changes`` near its window with small, bounded deletes.

        The change log used to be trimmed only inside one trigger, all at once, so
        a single relation update could delete tens of millions of rows inside a
        user-facing write. Here every few hundred connection uses remove at most
        ``_TRIM_BATCH`` old rows in their own short transaction.
        """
        counters = self.__dict__.setdefault("_trim_counters", {})
        counters[tenant_id] = counters.get(tenant_id, 0) + 1
        if counters[tenant_id] % self._TRIM_EVERY or self.__dict__.get("_trimming"):
            return
        if self._source_transaction_state is not None or conn.in_transaction:
            return
        try:
            self.trim_source_changes(tenant_id, max_rows=self._TRIM_BATCH, _conn=conn)
        except sqlite3.Error:
            pass  # housekeeping never fails a caller's operation

    def trim_source_changes(
        self,
        tenant_id: str,
        *,
        keep: int | None = None,
        batch: int | None = None,
        max_rows: int | None = None,
        _conn: sqlite3.Connection | None = None,
    ) -> int:
        """Delete change rows older than the reader window in short transactions.

        Returns the number of rows removed. ``max_rows`` bounds the work of one
        call; omit it to clear the whole backlog.
        """
        keep = self.SOURCE_CHANGE_WINDOW if keep is None else max(int(keep), self.SOURCE_CHANGE_WINDOW)
        batch = int(batch or self._TRIM_BATCH)
        removed = 0
        with self._lock:
            if self._source_transaction_state is not None or self.__dict__.get("_trimming"):
                return 0
            self.__dict__["_trimming"] = True
            try:
                conn = _conn or self._connect(tenant_id)
                if conn.in_transaction:
                    return 0
                row = conn.execute(
                    "SELECT revision FROM memory_source_revisions WHERE tenant_id = ?", (tenant_id,)
                ).fetchone()
                if row is None:
                    return 0
                cutoff = int(row[0]) - keep + 1  # keep exactly the newest `keep` revisions
                while max_rows is None or removed < max_rows:
                    low = conn.execute(
                        "SELECT min(revision) FROM memory_source_changes WHERE tenant_id = ?", (tenant_id,)
                    ).fetchone()[0]
                    if low is None or low >= cutoff:
                        break
                    step = batch if max_rows is None else min(batch, max_rows - removed)
                    upper = min(cutoff, int(low) + step)
                    with conn:
                        cursor = conn.execute(
                            "DELETE FROM memory_source_changes WHERE tenant_id = ? AND revision < ?",
                            (tenant_id, upper),
                        )
                    removed += cursor.rowcount or 0
            finally:
                self.__dict__["_trimming"] = False
        return removed

    @contextmanager
    def _source_write(self, conn: sqlite3.Connection):
        state = self._source_transaction_state
        if state is None:
            with conn:
                yield
        else:
            if (
                state["connection"] is not conn
                or state["failed"]
                or not conn.in_transaction
            ):
                state["failed"] = True
                raise RuntimeError("source transaction connection is not active")
            yield

    def _after_source_commit(self, callback) -> None:
        state = self._source_transaction_state
        if state is None:
            callback()
        else:
            state["after_commit"].append(callback)

    @contextmanager
    def source_transaction(self, tenant_id: str, branch: str = "main"):
        """Atomically compose source append, metadata update, read and erasure.

        Nested same-scope calls join; a caught inner error still aborts the
        outer transaction. Journal effects run after SQL commits. Providers,
        unrelated mutators and mental-model guards do not belong in this scope.
        """
        with self._lock:
            if self._mental_model_guard_state is not None:
                raise RuntimeError(
                    "source transaction cannot run inside a mental model guard"
                )
            state = self._check_source_scope(tenant_id, branch)
            if state is not None:
                try:
                    yield
                except BaseException:
                    state["failed"] = True
                    raise
                return
            model_key(tenant_id, "source-transaction", branch)
            conn = self._connect(tenant_id)
            if conn.in_transaction:
                raise RuntimeError(
                    "source transaction cannot adopt an existing transaction"
                )
            conn.execute("BEGIN IMMEDIATE")
            state = {
                "tenant_id": tenant_id,
                "branch": branch,
                "connection": conn,
                "failed": False,
                "after_commit": [],
            }
            self._source_transaction_state = state
            conn._source_guard = state
            # The authorizer also covers existing cursors and commented SQL;
            # parsing only Connection.execute would permit premature commits.
            sqlite3.Connection.set_authorizer(conn, conn._authorize_source)
            try:
                self._require_branch(conn, tenant_id, branch)
                yield
                if state["failed"] or not conn.in_transaction:
                    raise RuntimeError("source transaction is aborted")
                state["ending"] = True
                sqlite3.Connection.commit(conn)
            except BaseException:
                state["ending"] = True
                sqlite3.Connection.rollback(conn)
                self._scan_oracle_memo.clear()
                self._graph_oracle_memo.clear()
                self._registries.clear()
                self._passage_bm25_index = None
                self._retrieval_result_cache_nonce = secrets.token_hex(16)
                raise
            finally:
                sqlite3.Connection.set_authorizer(conn, None)
                conn._source_guard = None
                self._source_transaction_state = None
            first_error: BaseException | None = None
            for callback in state["after_commit"]:
                try:
                    callback()
                except BaseException as error:
                    # An append failure must not skip a later erasure purge.
                    # SQL already committed; attempt every queued side effect.
                    if first_error is None:
                        first_error = error
            if first_error is not None:
                raise first_error

    def append_evidence(self, ev: Evidence, branch: str = "main", *, fresh_capture: bool = False) -> str:
        with self._source_operation(ev.tenant_id, branch):
            if ev.retired_at is not None:
                raise ValueError("append_evidence cannot set retired_at")
            return self._append_evidence_impl(ev, branch, fresh_capture)

    def _append_evidence_impl(self, ev: Evidence, branch: str = "main", fresh_capture: bool = False) -> str:
        """Ledger write mirroring ``LocalMemoryEngine.append_evidence`` over SQL:
        validate policy, require the branch (ValueError before the FK), compute the
        subject-scoped CID, apply the erased-replay blocklist (scoped + legacy
        unscoped probes), honour the self-generation budget, then commit the row +
        audit atomically and journal AFTER commit (success path only, exactly once)."""
        access_policy = validate_access_policy(
            ev.access_policy, tenant_id=ev.tenant_id, location="evidence.access_policy"
        )
        with self._lock, ExitStack() as journal_scope:
            conn = self._connect(ev.tenant_id)
            journal_append = None
            if self._journal_dir is not None:
                journal = CIDJournal(self._journal_dir / journal_filename(ev.tenant_id))
                if self._source_transaction_state is None:
                    # Hold tenant admission from here through the commit and its journal line
                    # (committed_effects runs before this block exits), so an aliasing tenant
                    # id is refused before either is stored.
                    journal_append = journal_scope.enter_context(journal.owned_append(ev.tenant_id))
                else:
                    # shortcut: inside a source_transaction the line is published at commit, where
                    # CIDJournal.append checks ownership again; the lock is not held across a batch.
                    journal.validate_owner(ev.tenant_id)
            self._require_branch(conn, ev.tenant_id, branch)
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
            for existing in () if fresh_capture else self._erased_evidence_rows(conn, ev.tenant_id, branch):
                if (
                    existing.source_type == ev.source_type
                    and existing.content_pointer == ev.content_pointer
                    and existing.modality == ev.modality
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
                    and existing.cid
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
                    if existing.cid in replay_cids or (
                        existing.document_segment_id is None
                        and existing.cid in unscoped_cids
                    ):
                        cid = existing.cid
                        break
            existing = self._fetch_evidence(ev.tenant_id, cid, branch)
            reality_class = self._classify_evidence_reality(ev)
            if existing is not None:
                op = (
                    "append_evidence.blocked_erased_replay"
                    if existing.erased
                    else "append_evidence.noop_dedup"
                )
                with self._source_write(conn):
                    self._audit_row(
                        conn,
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
                    conn, tenant_id=ev.tenant_id, branch=branch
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
                    with self._source_write(conn):
                        self._audit_row(
                            conn,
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
            with self._source_write(conn):
                op = "append_evidence"
                try:
                    self._insert_evidence_row(conn, stored)
                except sqlite3.IntegrityError:
                    # Another connection may have stored this cid since the probe above.
                    raced = conn.execute(
                        "SELECT erased FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ?",
                        (ev.tenant_id, branch, cid),
                    ).fetchone()
                    if raced is None:
                        raise
                    op = (
                        "append_evidence.blocked_erased_replay"
                        if raced["erased"]
                        else "append_evidence.noop_dedup"
                    )
                self._audit_row(
                    conn,
                    ev.tenant_id,
                    ev.actor,
                    op,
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
            if op != "append_evidence":
                return cid

            def committed_effects():
                # A later operation in the same batch may already have erased
                # this source. Never publish that plaintext after commit.
                if self._journal_dir is not None:
                    live_copy = conn.execute(
                        "SELECT 1 FROM evidence WHERE tenant_id = ? AND cid = ? "
                        "AND erased = 0 LIMIT 1",
                        (stored.tenant_id, stored.cid),
                    ).fetchone()
                    if live_copy is not None:
                        self._append_source_journal(stored, journal_append)
                self.metrics.increment("sqlite.evidence.durability.appends")
                self.metrics.increment("sqlite.evidence.durability.loss", 0)

            self._after_source_commit(committed_effects)
            return cid

    def _append_source_journal(self, stored: Evidence, owned_append=None) -> None:
        if self._journal_dir is not None:
            # Keep durable journal publication outside the SQL transaction.
            journal_start = time.perf_counter()
            (owned_append or CIDJournal(self._journal_dir / journal_filename(stored.tenant_id)).append)(
                {
                    "cid": stored.cid,
                    "tenant_id": stored.tenant_id,
                    "kind": "evidence",
                    "content": stored.content,
                    "created_at": stored.created_at.isoformat(),
                }
            )
            self.metrics.observe(
                "sqlite.evidence.durability.journal_lag_ms",
                (time.perf_counter() - journal_start) * 1000.0,
            )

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
            conn = self._connect(tenant_id)
            with conn:
                # Read under the write lock so a concurrent tightening cannot be overwritten.
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                ev = self._fetch_evidence(tenant_id, cid, branch)
                if ev is None or ev.erased:
                    return False
                plan = prepare_privacy_backfill_plan(
                    tenant_id=tenant_id,
                    branch=branch,
                    source_type=ev.source_type,
                    current_sensitivity=int(ev.sensitivity),
                    current_access_policy=ev.access_policy,
                    current_metadata=ev.metadata,
                    tags=tags,
                    pii_sensitivity=int(pii_sensitivity),
                    owner_principal=owner_principal,
                )
                ev.sensitivity = plan.target_sensitivity
                ev.access_policy = plan.access_policy
                ev.metadata = plan.metadata
                if plan.clear_embedding:
                    ev.embedding = None
                self._write_evidence_mutable(conn, ev)
                self._scrub_automatic_knowledge(conn, tenant_id, branch, {cid})
                # Privacy tightening (raised sensitivity / added restriction /
                # nulled embedding) always invalidates any cached vector for this
                # cid — purge unconditionally (restriction/hold purge rail, R4).
                self._purge_embedding_cache_row(conn, tenant_id, cid)
                self._audit_row(
                    conn,
                    tenant_id,
                    actor,
                    "backfill_evidence_privacy",
                    cid,
                    plan.audit_diff,
                    source=source,
                    trust_tier=ev.trust_tier,
                    capability_tags=ev.capability_tags,
                )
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
            conn = self._connect(tenant_id)
            with conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT capability_tags FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ? "
                    "AND erased = 0 AND retired_at IS NULL AND trust_tier = ?",
                    (tenant_id, branch, cid, int(expected_trust_tier)),
                ).fetchone()
                if row is None:
                    return False
                conn.execute(
                    "UPDATE evidence SET trust_tier = ? WHERE tenant_id = ? AND branch = ? AND cid = ? AND erased = 0",
                    (target, tenant_id, branch, cid),
                )
                self._scrub_automatic_knowledge(conn, tenant_id, branch, {cid})
                self._audit_row(conn, tenant_id, actor, "retier_evidence_trust", cid,
                                retier_audit_diff(branch, expected_trust_tier, target, reason),
                                source=source, trust_tier=target,
                                capability_tags=json.loads(row[0] or "[]"))
            from mnemosyne.mental_model_sources import purge_source_snapshot_caches
            self._after_source_commit(lambda: purge_source_snapshot_caches(self, tenant_id))
            return True

    @contextmanager
    def mental_model_guard(self, tenant_id: str):
        """Protect final source reads and model publication in one transaction.

        All tenant reads reuse this engine's connection. BEGIN IMMEDIATE also
        excludes source writes from other connections until publication commits.
        Only model save/delete may write inside this narrowly scoped guard; do
        not run providers or unrelated mutators, which manage their own commits.
        """
        with self._lock:
            if self._source_transaction_state is not None:
                self._source_transaction_state["failed"] = True
                raise RuntimeError(
                    "mental model guard cannot join a source transaction"
                )
            model_key(tenant_id, "guard", "main")
            conn = self._connect(tenant_id)
            if self._mental_model_guard_state is not None:
                if (
                    self._mental_model_guard_state != (tenant_id, conn)
                    or not conn.in_transaction
                ):
                    raise RuntimeError("mental model guard transaction scope mismatch")
                yield
                return
            if conn.in_transaction:
                raise RuntimeError(
                    "mental model guard cannot adopt an existing transaction"
                )
            conn.execute("BEGIN IMMEDIATE")
            self._mental_model_guard_state = (tenant_id, conn)
            try:
                yield
                if not conn.in_transaction:
                    raise RuntimeError(
                        "mental model guard transaction ended unexpectedly"
                    )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                self._mental_model_guard_state = None

    def get_document_record(
        self,
        tenant_id: str,
        owner_id: str,
        document_id: str,
        branch: str = "main",
    ) -> dict[str, Any] | None:
        with self._source_operation(tenant_id, branch, writable=False):
            document_key(tenant_id, owner_id, document_id, branch)
            conn = self._connect(tenant_id)
            row = conn.execute(
                "SELECT record FROM documents WHERE tenant_id = ? AND branch = ? "
                "AND owner_id = ? AND document_id = ?",
                (tenant_id, branch, owner_id, document_id),
            ).fetchone()
            return json.loads(row["record"]) if row else None

    def list_document_records(
        self, tenant_id: str, branch: str = "main"
    ) -> list[dict[str, Any]]:
        with self._source_operation(tenant_id, branch, writable=False):
            document_key(tenant_id, "document-list", "document-list", branch)
            conn = self._connect(tenant_id)
            return [
                json.loads(row["record"])
                for row in conn.execute(
                    "SELECT record FROM documents WHERE tenant_id = ? AND branch = ? "
                    "ORDER BY owner_id, document_id",
                    (tenant_id, branch),
                ).fetchall()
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
        """Publish a manifest and retire removed sources in the caller's transaction."""
        with self._source_operation(tenant_id, branch):
            if self._source_transaction_state is None:
                raise RuntimeError(
                    "document save requires an active source transaction"
                )
            document_key(tenant_id, owner_id, document_id, branch)
            conn = self._connect(tenant_id)
            current = self.get_document_record(tenant_id, owner_id, document_id, branch)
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
                self,
                saved,
                current,
                self.list_document_records(tenant_id, branch),
            )
            retired_at = dt_to_json(parse_dt(saved["updated_at"]))
            for cid in removed:
                changed = conn.execute(
                    "UPDATE evidence SET retired_at = ? WHERE tenant_id = ? AND branch = ? "
                    "AND cid = ? AND erased = 0 AND retired_at IS NULL",
                    (retired_at, tenant_id, branch, cid),
                ).rowcount
                if changed != 1:
                    raise DocumentConflict("document source changed during retirement")
            conn.execute(
                "INSERT INTO documents(tenant_id, branch, owner_id, document_id, revision, record) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(tenant_id, branch, owner_id, document_id) "
                "DO UPDATE SET revision = excluded.revision, record = excluded.record",
                (
                    tenant_id,
                    branch,
                    owner_id,
                    document_id,
                    saved["revision"],
                    json_text(saved),
                ),
            )
            self._invalidate_mental_models(conn, tenant_id, branch, set(removed))
            conn.execute(
                "DELETE FROM graph_ppr_cache WHERE tenant_id = ? AND branch = ?",
                (tenant_id, branch),
            )
            self._scan_oracle_memo.clear()
            self._graph_oracle_memo.clear()
            self._registries.clear()
            self._passage_bm25_index = None
            self._retrieval_result_cache_nonce = secrets.token_hex(16)
            return copy.deepcopy(saved)

    @staticmethod
    def _scrub_document_records(
        conn: sqlite3.Connection,
        tenant_id: str,
        branch: str,
        erased_cids: set[str],
    ) -> None:
        for row in conn.execute(
            "SELECT record FROM documents WHERE tenant_id = ? AND branch = ?",
            (tenant_id, branch),
        ).fetchall():
            saved = scrub_document_record(json.loads(row["record"]), erased_cids)
            if saved is not None:
                conn.execute(
                    "UPDATE documents SET revision = ?, record = ? WHERE tenant_id = ? "
                    "AND branch = ? AND owner_id = ? AND document_id = ?",
                    (
                        saved["revision"],
                        json_text(saved),
                        tenant_id,
                        branch,
                        saved["owner_id"],
                        saved["document_id"],
                    ),
                )

    def get_mental_model_record(
        self, tenant_id: str, model_id: str, branch: str = "main"
    ) -> dict[str, Any] | None:
        model_key(tenant_id, model_id, branch)
        with self._lock:
            row = (
                self._connect(tenant_id)
                .execute(
                    "SELECT record FROM mental_models WHERE tenant_id = ? AND branch = ? AND model_id = ?",
                    (tenant_id, branch, model_id),
                )
                .fetchone()
            )
        return json.loads(row["record"]) if row is not None else None

    def list_mental_model_records(
        self, tenant_id: str, branch: str = "main"
    ) -> list[dict[str, Any]]:
        model_key(tenant_id, "list", branch)
        with self._lock:
            return [
                json.loads(row["record"])
                for row in self._connect(tenant_id).execute(
                    "SELECT record FROM mental_models WHERE tenant_id = ? AND branch = ? ORDER BY model_id",
                    (tenant_id, branch),
                )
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
        model_key(tenant_id, model_id, branch)
        validate_model_version(expected_version, allow_create=True)
        with self._lock:
            conn = self._connect(tenant_id)
            guarded = self._mental_model_guard_state == (tenant_id, conn)
            if guarded:
                if not conn.in_transaction:
                    raise RuntimeError(
                        "mental model guard transaction ended unexpectedly"
                    )
            else:
                conn.execute("BEGIN IMMEDIATE")
            try:
                self._require_branch(conn, tenant_id, branch)
                row = conn.execute(
                    "SELECT record FROM mental_models WHERE tenant_id = ? AND branch = ? AND model_id = ?",
                    (tenant_id, branch, model_id),
                ).fetchone()
                current = json.loads(row["record"]) if row is not None else None
                saved = prepare_model_save(
                    tenant_id, model_id, record, branch, current, expected_version
                )
                saved = scrub_erased_model(saved, self._erased_on(conn, tenant_id, branch, cited_model_cids(saved)))
                conn.execute(
                    "INSERT INTO mental_models(tenant_id, branch, model_id, version, record) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(tenant_id, branch, model_id) DO UPDATE SET version = excluded.version, record = excluded.record",
                    (tenant_id, branch, model_id, saved["version"], json_text(saved)),
                )
                if not guarded:
                    conn.commit()
            except BaseException:
                if not guarded:
                    conn.rollback()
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
        model_key(tenant_id, model_id, branch)
        validate_model_version(expected_version)
        with self._lock:
            conn = self._connect(tenant_id)
            guarded = self._mental_model_guard_state == (tenant_id, conn)
            if guarded:
                if not conn.in_transaction:
                    raise RuntimeError(
                        "mental model guard transaction ended unexpectedly"
                    )
            else:
                conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT version FROM mental_models WHERE tenant_id = ? AND branch = ? AND model_id = ?",
                    (tenant_id, branch, model_id),
                ).fetchone()
                if row is not None and row["version"] != expected_version:
                    raise MentalModelConflict("mental model version conflict")
                conn.execute(
                    "DELETE FROM mental_models WHERE tenant_id = ? AND branch = ? AND model_id = ?",
                    (tenant_id, branch, model_id),
                )
                if not guarded:
                    conn.commit()
            except BaseException:
                if not guarded:
                    conn.rollback()
                raise
        return row is not None

    @staticmethod
    def _invalidate_mental_models(
        conn: sqlite3.Connection, tenant_id: str, branch: str, affected_cids: set[str] | None = None
    ) -> None:
        rows = conn.execute(
            "SELECT record FROM mental_models WHERE tenant_id = ? AND branch = ?",
            (tenant_id, branch),
        ).fetchall()
        for row in rows:
            record = json.loads(row["record"])
            if not record_affected_model(record, affected_cids):
                continue
            saved = invalidate_model_record(record)
            conn.execute(
                "UPDATE mental_models SET version = ?, record = ? WHERE tenant_id = ? AND branch = ? AND model_id = ?",
                (
                    saved["version"],
                    json_text(saved),
                    tenant_id,
                    branch,
                    saved["model_id"],
                ),
            )
        SqliteEngine._scrub_automatic_knowledge(conn, tenant_id, branch, affected_cids)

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

    def get_evidence(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> Evidence | None:
        with self._source_operation(tenant_id, branch, writable=False):
            ev = self._fetch_evidence(tenant_id, cid, branch)
            if ev and not ev.erased:
                return ev
            return None

    def evidence_created_at(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> datetime | None:
        """The row's own time, without the access-policy snapshot ``get_evidence`` returns.

        Retrieval dates hits from this read. Grounded answering fingerprints
        ``access_policy`` across ``get_evidence`` calls, so a timestamp lookup
        must not be one of those observations.
        """

        ev = self._fetch_evidence(tenant_id, cid, branch)
        if ev and not ev.erased:
            return ev.created_at
        return None

    def evidence_created_at_many(
        self, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> dict[str, datetime]:
        """Times of several rows in one statement (see ``evidence_created_at``).

        A cid with no live row is absent from the mapping, never ``None``.
        """

        wanted = [cid for cid in dict.fromkeys(cids) if cid]
        if not wanted:
            return {}
        conn = self._connect(tenant_id)
        found: dict[str, datetime] = {}
        with self._lock:
            # One statement per batch of 500, so a long result never builds a
            # statement past SQLITE_MAX_VARIABLE_NUMBER.
            for start in range(0, len(wanted), 500):
                chunk = wanted[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    "SELECT cid, created_at FROM evidence "
                    f"WHERE tenant_id = ? AND branch = ? AND erased = 0 AND cid IN ({placeholders})",
                    (tenant_id, branch, *chunk),
                ).fetchall()
                for row in rows:
                    created = (
                        parse_dt(row["created_at"])
                        if row["created_at"] is not None
                        else None
                    )
                    if created is not None:
                        found[str(row["cid"])] = created
        return found

    def evidence_metadata_many(
        self, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> dict[str, dict[str, Any]]:
        """Metadata of live evidence rows in one batched query without unpacking embeddings."""
        wanted = [cid for cid in dict.fromkeys(cids) if cid]
        if not wanted:
            return {}
        conn = self._connect(tenant_id)
        found: dict[str, dict[str, Any]] = {}
        with self._lock:
            for start in range(0, len(wanted), 500):
                chunk = wanted[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    "SELECT cid, metadata FROM evidence "
                    f"WHERE tenant_id = ? AND branch = ? AND erased = 0 AND cid IN ({placeholders})",
                    (tenant_id, branch, *chunk),
                ).fetchall()
                for row in rows:
                    found[str(row["cid"])] = json.loads(row["metadata"])
        return found

    def evidence_turn_scope(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> tuple[str | None, str, str | None, str, str] | None:
        """Lightweight turn-dedup scope fields without reading content or embedding."""
        conn = self._connect(tenant_id)
        with self._lock:
            row = conn.execute(
                "SELECT user_id, actor, content_pointer, source_type, modality FROM evidence "
                "WHERE tenant_id = ? AND branch = ? AND cid = ? AND erased = 0",
                (tenant_id, branch, cid),
            ).fetchone()
        if row is None:
            return None
        return (
            row["user_id"],
            row["actor"],
            row["content_pointer"],
            row["source_type"],
            row["modality"],
        )

    def assertions_citing(
        self, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> list[Assertion]:
        """Live and superseded assertions that cite any of ``cids`` (one result page of them)."""

        wanted = [cid for cid in dict.fromkeys(cids) if cid]
        if not wanted:
            return []
        conn = self._connect(tenant_id)
        placeholders = ",".join("?" for _ in wanted)
        # shortcut: scans the branch's assertions on every search; index the cited cids if that shows up in latency
        with self._lock:
            rows = conn.execute(
                "SELECT * FROM assertions AS a WHERE tenant_id = ? AND branch = ? "
                "AND status IN ('active', 'contested', 'superseded') AND EXISTS ("
                f"SELECT 1 FROM json_each(a.source_evidence_cids) WHERE value IN ({placeholders}))",
                (tenant_id, branch, *wanted),
            ).fetchall()
        return [_assertion_from_row(row) for row in rows]

    def evidence_is_erased(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> bool:
        """Engine-neutral tombstone probe (see ``MemoryEngine.evidence_is_erased``).

        A tombstoned row is retained with ``erased = 1`` as the replay blocklist
        (``_fetch_evidence`` is store-core: no erased/policy masking); a legal
        hard-delete removes the row and returns False.
        """
        ev = self._fetch_evidence(tenant_id, cid, branch)
        return bool(ev and ev.erased)

    def has_live_pointer_reference(self, content_pointer: str) -> bool:
        """See ``MemoryEngine.has_live_pointer_reference``: scans every tenant file."""
        for path in self._iter_tenant_db_paths():
            conn, owned = self._borrow_conn(path)
            try:
                if conn.execute(
                    "SELECT 1 FROM evidence WHERE content_pointer = ? AND erased = 0 LIMIT 1",
                    (content_pointer,),
                ).fetchone():
                    return True
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc):
                    raise
                # A queue-only file holds no evidence.
            finally:
                if owned:
                    conn.close()
        return False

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
            return self._update_evidence_metadata_impl(
                tenant_id,
                cid,
                metadata_patch,
                branch,
                actor=actor,
                source=source,
            )

    def _update_evidence_metadata_impl(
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
            conn = self._connect(tenant_id)
            with self._source_write(conn):
                # Read under the write lock so another connection's patch cannot be overwritten.
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                ev = self._fetch_evidence(tenant_id, cid, branch)
                if ev is None or ev.erased:
                    return False
                before_keys = sorted(ev.metadata.keys())
                ev.metadata = {**ev.metadata, **metadata_patch}
                self._write_evidence_mutable(conn, ev)
                if metadata_patch_affects_custody(metadata_patch):
                    self._scrub_automatic_knowledge(conn, tenant_id, branch, {cid})
                # A metadata patch that signals a restriction/hold/quarantine
                # change (or drops the embedding partition to "none") invalidates
                # the cached vector for this cid — purge on those paths (R4).
                if _metadata_patch_tightens_privacy(
                    metadata_patch
                ) or not self._embedding_cache_admits(
                    sensitivity=int(ev.sensitivity),
                    access_policy=ev.access_policy,
                    erased=ev.erased,
                ):
                    self._purge_embedding_cache_row(conn, tenant_id, cid)
                self._audit_row(
                    conn,
                    tenant_id,
                    actor,
                    "update_evidence_metadata",
                    cid,
                    {
                        "branch": branch,
                        "patch": metadata_patch,
                        "before_keys": before_keys,
                        "after_keys": sorted(ev.metadata.keys()),
                        "source_type": ev.source_type,
                    },
                    source=source,
                    trust_tier=ev.trust_tier,
                    capability_tags=ev.capability_tags,
                )
            return True

    def retire_evidence(
        self, tenant_id: str, cid: str, branch: str = "main", *, actor: str = "agent"
    ) -> bool:
        """Close a live source's transaction time; its text stays readable as history."""
        with self._source_operation(tenant_id, branch), self._lock:
            conn = self._connect(tenant_id)
            with self._source_write(conn):
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                ev = self._fetch_evidence(tenant_id, cid, branch)
                if ev is None or ev.erased or ev.retired_at is not None:
                    return False
                conn.execute(
                    "UPDATE evidence SET retired_at = ? WHERE tenant_id = ? AND branch = ? "
                    "AND cid = ? AND erased = 0 AND retired_at IS NULL",
                    (dt_to_json(utc_now()), tenant_id, branch, cid),
                )
                self._scrub_automatic_knowledge(conn, tenant_id, branch, {cid})
                self._invalidate_mental_models(conn, tenant_id, branch)
                self._audit_row(conn, tenant_id, actor, "retire_evidence", cid, {"branch": branch},
                                source="evidence_revision", trust_tier=ev.trust_tier,
                                capability_tags=ev.capability_tags)
            self._passage_bm25_index = None
            self._retrieval_result_cache_nonce = secrets.token_hex(16)
            return True

    @contextmanager
    def embedding_transaction(self, tenant_id: str):
        """Commit an offline batch of embedding updates and its cache invalidation together."""
        with self._lock:
            conn = self._connect(tenant_id)
            if conn.in_transaction or self._embedding_batch_connection is not None:
                raise RuntimeError("embedding migration requires its own transaction")
            conn.execute("BEGIN IMMEDIATE")
            self._embedding_batch_connection = conn
            try:
                with conn:
                    yield conn
            finally:
                self._embedding_batch_connection = None

    def _embedding_write(self, conn: sqlite3.Connection, *, source=False):
        if self._embedding_batch_connection is not None:
            if conn is not self._embedding_batch_connection or not conn.in_transaction:
                raise RuntimeError("embedding migration connection mismatch")
            return nullcontext()
        return self._source_write(conn) if source else conn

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
        # The missing check and policy snapshot must share the write lock
        # across independently opened engines, not only this instance's RLock.
        with self._lock, ExitStack() as scope:
            if self._embedding_batch_connection is None:
                scope.enter_context(self.source_transaction(tenant_id, branch))
            scope.enter_context(self._source_operation(tenant_id, branch))
            conn = self._connect(tenant_id)
            ev = self._fetch_evidence(tenant_id, cid, branch)
            if ev is None or ev.erased or (only_if_missing and ev.embedding and (
                space is None or ev.metadata.get("embedding_space") == space
            )):
                return False
            if not may_embed_item(
                sensitivity=int(ev.sensitivity),
                access_policy=ev.access_policy,
                erased=ev.erased,
            ):
                with self._embedding_write(conn, source=True):
                    self._audit_row(
                        conn,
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
                return False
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
            with self._embedding_write(conn, source=True):
                self._write_evidence_mutable(conn, ev)
                self._audit_row(
                    conn,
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
            return True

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
        with self._lock, ExitStack() as scope:
            if self._embedding_batch_connection is None:
                scope.enter_context(self.source_transaction(tenant_id, branch))
            scope.enter_context(self._source_operation(tenant_id, branch))
            conn = self._connect(tenant_id)
            ev = self._fetch_evidence(tenant_id, cid, branch)
            if not evidence_segments_storable(ev, segments):
                return False
            with self._embedding_write(conn, source=True):
                conn.execute(
                    "DELETE FROM evidence_segment_vectors WHERE tenant_id = ? AND branch = ? AND cid = ?",
                    (tenant_id, branch, cid),
                )
                conn.executemany(
                    "INSERT INTO evidence_segment_vectors "
                    "(tenant_id, branch, cid, segment_index, char_start, char_end, embedding) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [
                        (tenant_id, branch, cid, index, int(start), int(end), pack_embedding(vector))
                        for index, (start, end, vector) in enumerate(segments)
                    ],
                )
                self._audit_row(
                    conn,
                    tenant_id,
                    actor,
                    "set_evidence_segment_vectors",
                    cid,
                    {"branch": branch, "segments": len(segments), "embedding_dims": len(ev.embedding)},
                    source=source,
                    trust_tier=ev.trust_tier,
                    capability_tags=ev.capability_tags,
                )
            return True

    def _segment_vector_map(
        self, tenant_id: str, branch: str
    ) -> dict[tuple[str, str, str], list[tuple[int, int, int, list[float]]]]:
        """The branch's segment vectors, re-read only when the table changed (count, max seq)."""
        conn = self._connect(tenant_id)
        with self._lock:
            fingerprint = tuple(conn.execute(
                "SELECT count(*), max(seq) FROM evidence_segment_vectors WHERE tenant_id = ? AND branch = ?",
                (tenant_id, branch),
            ).fetchone())
            cached = self._segment_vector_memo.get((tenant_id, branch))
            if cached is not None and cached[0] == fingerprint:
                return cached[1]
            segments: dict[tuple[str, str, str], list[tuple[int, int, int, list[float]]]] = {}
            for row in conn.execute(
                "SELECT cid, segment_index, char_start, char_end, embedding FROM evidence_segment_vectors "
                "WHERE tenant_id = ? AND branch = ? ORDER BY cid, segment_index",
                (tenant_id, branch),
            ):
                segments.setdefault((tenant_id, branch, row[0]), []).append(
                    (row[1], row[2], row[3], unpack_embedding(row[4]) or [])
                )
            self._segment_vector_memo[(tenant_id, branch)] = (fingerprint, segments)
            return segments

    def _sources_allow_embedding_sql(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        branch: str,
        source_cids: list[str],
    ) -> bool:
        if not source_cids:
            return True
        placeholders = ",".join("?" for _ in source_cids)
        rows = conn.execute(
            f"SELECT erased, sensitivity, access_policy FROM evidence "
            f"WHERE tenant_id = ? AND branch = ? AND cid IN ({placeholders})",
            (tenant_id, branch, *source_cids),
        ).fetchall()
        for row in rows:
            erased = bool(row["erased"])
            if erased or not may_embed_item(
                sensitivity=int(row["sensitivity"]),
                access_policy=json.loads(row["access_policy"]),
                erased=erased,
            ):
                return False
        return True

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
        with self._lock, ExitStack() as scope:
            conn = self._connect(tenant_id)
            if only_if_missing and not conn.in_transaction:
                scope.enter_context(self.embedding_transaction(tenant_id))
            row = conn.execute(
                "SELECT status, sensitivity, access_policy, trust_tier, source_evidence_cids, embedding, embedding_space "
                "FROM assertions WHERE tenant_id = ? AND branch = ? AND id = ?",
                (tenant_id, branch, assertion_id),
            ).fetchone()
            if row is None:
                return False
            if embedding is None:
                with self._embedding_write(conn):
                    conn.execute(
                        "UPDATE assertions SET embedding = NULL, embedding_space = NULL "
                        "WHERE tenant_id = ? AND branch = ? AND id = ?",
                        (tenant_id, branch, assertion_id),
                    )
                return True
            status = str(row["status"])
            if status not in {"active", "contested"}:
                return False
            if only_if_missing and row["embedding"] is not None and (
                space is None or row["embedding_space"] == space
            ):
                return False
            sensitivity = int(row["sensitivity"])
            access_policy = json.loads(row["access_policy"])
            source_cids = json.loads(row["source_evidence_cids"] or "[]")
            if not may_embed_item(
                sensitivity=sensitivity,
                access_policy=access_policy,
                status=status,
            ) or not self._sources_allow_embedding_sql(
                conn, tenant_id, branch, source_cids
            ):
                with self._embedding_write(conn):
                    self._audit_row(
                        conn,
                        tenant_id,
                        actor,
                        "set_assertion_embedding.blocked_policy",
                        assertion_id,
                        {"branch": branch, "reason": "embedding_not_allowed"},
                        source=source,
                        trust_tier=int(row["trust_tier"]),
                    )
                return False
            blob = pack_embedding([float(v) for v in embedding], dtype=stored_embedding_dtype())
            with self._embedding_write(conn):
                conn.execute(
                    "UPDATE assertions SET embedding = ?, embedding_space = ? "
                    "WHERE tenant_id = ? AND branch = ? AND id = ?",
                    (blob, space, tenant_id, branch, assertion_id),
                )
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
        with self._lock, ExitStack() as scope:
            conn = self._connect(tenant_id)
            if only_if_missing and not conn.in_transaction:
                scope.enter_context(self.embedding_transaction(tenant_id))
            row = conn.execute(
                "SELECT status, sensitivity, access_policy, source_evidence_cids, embedding, embedding_space "
                "FROM observations WHERE tenant_id = ? AND branch = ? AND observation_id = ?",
                (tenant_id, branch, observation_id),
            ).fetchone()
            if row is None:
                return False
            if embedding is None:
                with self._embedding_write(conn):
                    conn.execute(
                        "UPDATE observations SET embedding = NULL, embedding_space = NULL "
                        "WHERE tenant_id = ? AND branch = ? AND observation_id = ?",
                        (tenant_id, branch, observation_id),
                    )
                return True
            status = str(row["status"])
            if status != "active":
                return False
            if only_if_missing and row["embedding"] is not None and (
                space is None or row["embedding_space"] == space
            ):
                return False
            sensitivity = int(row["sensitivity"])
            access_policy = json.loads(row["access_policy"])
            source_cids = json.loads(row["source_evidence_cids"] or "[]")
            if not may_embed_item(
                sensitivity=sensitivity,
                access_policy=access_policy,
                status=status,
            ) or not self._sources_allow_embedding_sql(
                conn, tenant_id, branch, source_cids
            ):
                with self._embedding_write(conn):
                    self._audit_row(
                        conn,
                        tenant_id,
                        actor,
                        "set_observation_embedding.blocked_policy",
                        observation_id,
                        {"branch": branch, "reason": "embedding_not_allowed"},
                        source=source,
                    )
                return False
            blob = pack_embedding([float(v) for v in embedding], dtype=stored_embedding_dtype())
            with self._embedding_write(conn):
                conn.execute(
                    "UPDATE observations SET embedding = ?, embedding_space = ? "
                    "WHERE tenant_id = ? AND branch = ? AND observation_id = ?",
                    (blob, space, tenant_id, branch, observation_id),
                )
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
        with self._lock, ExitStack() as scope:
            conn = self._connect(tenant_id)
            if only_if_missing and not conn.in_transaction:
                scope.enter_context(self.embedding_transaction(tenant_id))
            row = conn.execute(
                "SELECT record, embedding, embedding_space FROM preferences WHERE tenant_id = ? AND id = ?",
                (tenant_id, pref_id),
            ).fetchone()
            if row is None:
                return False
            if embedding is None:
                with self._embedding_write(conn):
                    conn.execute(
                        "UPDATE preferences SET embedding = NULL, embedding_space = NULL WHERE tenant_id = ? AND id = ?",
                        (tenant_id, pref_id),
                    )
                return True
            pref = Preference.from_dict(json.loads(row["record"]))
            if pref.status != "active":
                return False
            if only_if_missing and row["embedding"] is not None and (
                space is None or row["embedding_space"] == space
            ):
                return False
            if not may_embed_item(
                sensitivity=0,
                access_policy=pref.access_policy,
                status=pref.status,
            ):
                with self._embedding_write(conn):
                    self._audit_row(
                        conn,
                        tenant_id,
                        actor,
                        "set_preference_embedding.blocked_policy",
                        pref_id,
                        {"reason": "embedding_not_allowed"},
                        source=source,
                    )
                return False
            blob = pack_embedding([float(v) for v in embedding], dtype=stored_embedding_dtype())
            with self._embedding_write(conn):
                conn.execute(
                    "UPDATE preferences SET embedding = ?, embedding_space = ? WHERE tenant_id = ? AND id = ?",
                    (blob, space, tenant_id, pref_id),
                )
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
        with self._lock, ExitStack() as scope:
            conn = self._connect(tenant_id)
            if only_if_missing and not conn.in_transaction:
                scope.enter_context(self.embedding_transaction(tenant_id))
            row = conn.execute(
                "SELECT status, sensitivity, access_policy, source_evidence_cids, maintenance, embedding, embedding_space "
                "FROM knowledge_pages WHERE tenant_id = ? AND branch = ? AND page_id = ?",
                (tenant_id, branch, page_id),
            ).fetchone()
            if row is None:
                return False
            if embedding is None:
                maint = json.loads(row["maintenance"] or "{}")
                if isinstance(maint, dict) and "embedding" in maint:
                    maint.pop("embedding", None)
                with self._embedding_write(conn):
                    conn.execute(
                        "UPDATE knowledge_pages SET embedding = NULL, embedding_space = NULL, maintenance = ? "
                        "WHERE tenant_id = ? AND branch = ? AND page_id = ?",
                        (json_text(maint), tenant_id, branch, page_id),
                    )
                return True
            status = str(row["status"])
            if status in {"archived", "retired"}:
                return False
            if only_if_missing and row["embedding"] is not None and (
                space is None or row["embedding_space"] == space
            ):
                return False
            sensitivity = int(row["sensitivity"])
            access_policy = json.loads(row["access_policy"])
            source_cids = json.loads(row["source_evidence_cids"] or "[]")
            if not may_embed_item(
                sensitivity=sensitivity,
                access_policy=access_policy,
                status=status,
            ) or not self._sources_allow_embedding_sql(
                conn, tenant_id, branch, source_cids
            ):
                with self._embedding_write(conn):
                    self._audit_row(
                        conn,
                        tenant_id,
                        actor,
                        "set_knowledge_page_embedding.blocked_policy",
                        page_id,
                        {"branch": branch, "reason": "embedding_not_allowed"},
                        source=source,
                    )
                return False
            blob = pack_embedding([float(v) for v in embedding], dtype=stored_embedding_dtype())
            with self._embedding_write(conn):
                conn.execute(
                    "UPDATE knowledge_pages SET embedding = ?, embedding_space = ? "
                    "WHERE tenant_id = ? AND branch = ? AND page_id = ?",
                    (blob, space, tenant_id, branch, page_id),
                )
            return True

    def next_embedding_canary(self, tenant_id: str, user_id: str, after: int = 0):
        """Round-robin among canary snapshots that still have unindexed records."""
        with self._lock:
            row = self._connect(tenant_id).execute(
                f"""SELECT b.rowid, b.name FROM branches b
                   WHERE b.tenant_id = ? AND b.kind = 'canary' AND (
                       EXISTS (SELECT 1 FROM assertions a WHERE a.tenant_id = b.tenant_id
                           AND a.branch = b.name AND a.user_id = ? AND a.embedding IS NULL
                           AND a.status IN ('active', 'contested')) OR
                       EXISTS (SELECT 1 FROM evidence e WHERE e.tenant_id = b.tenant_id
                           AND e.branch = b.name AND e.user_id = ? AND e.embedding IS NULL
                           AND e.erased = 0 AND e.retired_at IS NULL AND e.modality = 'text'
                           AND e.trust_tier <= ?
                           AND COALESCE(json_extract(e.metadata, '$.quarantine_reason'), '') = ''
                           AND COALESCE(json_extract(e.access_policy, '$.embed_ok'), 1) != 0
                           AND e.source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL} AND e.content != ''))
                   ORDER BY (b.rowid <= ?), b.rowid LIMIT 1""",
                (tenant_id, user_id, user_id, self.policy.max_trust_tier, after),
            ).fetchone()
            return (int(row[0]), str(row[1])) if row else None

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
        # Rows keyed >= start come first, then the scan wraps around: a rotating start lets
        # every row reach the window even behind rows the worker keeps skipping.
        # shortcut: prefixed ids (kp-...) all sort after a hex start, so pages do not rotate.
        cap = max(0, int(limit))
        # A vector stamped with another space (or unstamped, when restamping) is due again.
        unembedded, ev_unembedded, space_args = "embedding IS NULL", "embedding IS NULL", ()
        if space is not None:
            unembedded = (f"(embedding IS NULL OR {'embedding_space IS NULL OR ' if restamp_unstamped else ''}"
                          "embedding_space != ?)")
            ev_stamp = "json_extract(metadata, '$.embedding_space')"
            ev_unembedded = (f"(embedding IS NULL OR (json_extract(metadata, '$.media_embedding') IS NULL AND ("
                             f"{ev_stamp + ' IS NULL OR ' if restamp_unstamped else ''}{ev_stamp} != ?)))")
            space_args = (space,)
        if cap == 0:
            return {
                "evidence": [],
                "evidence_segments": [],
                "assertions": [],
                "observations": [],
                "preferences": [],
                "knowledge_pages": [],
            }
        conn = self._connect(tenant_id)
        with self._lock:
            ev_targets: list[dict[str, Any]] = []
            for row in conn.execute(
                "SELECT cid, user_id, content, source_type, sensitivity, access_policy, metadata "
                "FROM evidence WHERE tenant_id = ? AND branch = ? AND erased = 0 "
                f"AND retired_at IS NULL AND {ev_unembedded} "
                f"AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL} ORDER BY cid < ?, cid",
                (tenant_id, branch, *space_args, start),
            ):
                if len(ev_targets) >= cap:
                    break
                meta = json.loads(row["metadata"] or "{}")
                if is_retired_summary_metadata(meta):
                    continue
                policy_dict = json.loads(row["access_policy"] or "{}")
                sens = int(row["sensitivity"])
                if not may_embed_item(
                    sensitivity=sens, access_policy=policy_dict, erased=False
                ):
                    continue
                ev_targets.append(
                    {
                        "cid": row["cid"],
                        "user_id": row["user_id"],
                        "content": row["content"],
                        "text": row["content"],
                        "source_type": row["source_type"],
                        "sensitivity": sens,
                        "access_policy": policy_dict,
                    }
                )

            seg_targets: list[dict[str, Any]] = []
            for row in conn.execute(
                "SELECT cid, user_id, source_type, sensitivity, access_policy, metadata "
                "FROM evidence e WHERE tenant_id = ? AND branch = ? AND erased = 0 "
                "AND retired_at IS NULL AND embedding IS NOT NULL AND modality = 'text' "
                f"AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL} "
                # CASE, not AND: rows already segmented never load their (long) text each tick.
                "AND CASE WHEN EXISTS (SELECT 1 FROM evidence_segment_vectors s WHERE s.tenant_id = e.tenant_id "
                "AND s.branch = e.branch AND s.cid = e.cid) THEN 0 ELSE length(content) >= ? END "
                "ORDER BY cid < ?, cid",
                (tenant_id, branch, SEGMENT_MIN_CHARS, start),
            ):
                if len(seg_targets) >= cap:
                    break
                if is_retired_summary_metadata(json.loads(row["metadata"] or "{}")) or not may_embed_item(
                    sensitivity=int(row["sensitivity"]),
                    access_policy=json.loads(row["access_policy"] or "{}"),
                    erased=False,
                ):
                    continue
                seg_targets.append(
                    {"cid": row["cid"], "user_id": row["user_id"], "source_type": row["source_type"]}
                )

            as_targets: list[dict[str, Any]] = []
            for row in conn.execute(
                "SELECT id, user_id, subject, predicate, object, status, sensitivity, "
                "access_policy, source_evidence_cids "
                "FROM assertions WHERE tenant_id = ? AND branch = ? "
                f"AND status IN ('active', 'contested') AND {unembedded} ORDER BY id < ?, id",
                (tenant_id, branch, *space_args, start),
            ):
                if len(as_targets) >= cap:
                    break
                policy_dict = json.loads(row["access_policy"] or "{}")
                sens = int(row["sensitivity"])
                if not may_embed_item(
                    sensitivity=sens,
                    access_policy=policy_dict,
                    status=str(row["status"]),
                ):
                    continue
                as_targets.append(
                    {
                        "id": row["id"],
                        "user_id": row["user_id"],
                        "subject": row["subject"],
                        "predicate": row["predicate"],
                        "object": row["object"],
                        "text": f"{row['subject']} {row['predicate']} {row['object']}".strip(),
                        "source_evidence_cids": json.loads(
                            row["source_evidence_cids"] or "[]"
                        ),
                        "sensitivity": sens,
                        "access_policy": policy_dict,
                    }
                )

            obs_targets: list[dict[str, Any]] = []
            for row in conn.execute(
                "SELECT observation_id, user_id, subject, topic, content, status, "
                "sensitivity, access_policy, source_evidence_cids "
                "FROM observations WHERE tenant_id = ? AND branch = ? "
                f"AND status = 'active' AND {unembedded} ORDER BY observation_id < ?, observation_id",
                (tenant_id, branch, *space_args, start),
            ):
                if len(obs_targets) >= cap:
                    break
                policy_dict = json.loads(row["access_policy"] or "{}")
                sens = int(row["sensitivity"])
                if not may_embed_item(
                    sensitivity=sens,
                    access_policy=policy_dict,
                    status="active",
                ):
                    continue
                content = str(row["content"] or "")
                obs_targets.append(
                    {
                        "observation_id": row["observation_id"],
                        "user_id": row["user_id"],
                        "subject": row["subject"],
                        "topic": row["topic"],
                        "statement": content,
                        "content": content,
                        "text": content,
                        "source_evidence_cids": json.loads(
                            row["source_evidence_cids"] or "[]"
                        ),
                        "status": str(row["status"]),
                    }
                )

            pref_targets: list[dict[str, Any]] = []
            for row in conn.execute(
                "SELECT id, record FROM preferences WHERE tenant_id = ? "
                f"AND {unembedded} ORDER BY id < ?, id",
                (tenant_id, *space_args, start),
            ):
                if len(pref_targets) >= cap:
                    break
                pref = Preference.from_dict(json.loads(row["record"]))
                if pref.status != "active" or not may_embed_item(
                    sensitivity=0,
                    access_policy=pref.access_policy,
                    status=pref.status,
                ):
                    continue
                pref_targets.append(
                    {
                        "id": pref.id,
                        "user_id": pref.user_id,
                        "category": pref.category,
                        "statement": pref.statement,
                        "text": pref.statement,
                        "source_evidence_cids": list(pref.source_evidence_cids),
                        "access_policy": dict(pref.access_policy or {}),
                    }
                )

            kp_targets: list[dict[str, Any]] = []
            for row in conn.execute(
                "SELECT page_id, user_id, path, title, content_markdown, status, "
                "sensitivity, access_policy, source_evidence_cids, maintenance "
                "FROM knowledge_pages WHERE tenant_id = ? AND branch = ? "
                f"AND status = 'active' AND {unembedded} ORDER BY page_id < ?, page_id",
                (tenant_id, branch, *space_args, start),
            ):
                if len(kp_targets) >= cap:
                    break
                policy_dict = json.loads(row["access_policy"] or "{}")
                sens = int(row["sensitivity"])
                if not may_embed_item(
                    sensitivity=sens,
                    access_policy=policy_dict,
                    status="active",
                ):
                    continue
                maint = json.loads(row["maintenance"] or "{}")
                if isinstance(maint, dict) and isinstance(maint.get("embedding"), list) and maint["embedding"]:
                    continue
                title = str(row["title"] or "")
                body = str(row["content_markdown"] or "")
                page_text = (
                    f"{title}\n{body}".strip() if title and body else (title or body)
                )
                kp_targets.append(
                    {
                        "page_id": row["page_id"],
                        "user_id": row["user_id"],
                        "path": row["path"],
                        "title": title,
                        "summary": str(
                            (maint.get("summary") if isinstance(maint, dict) else None)
                            or title
                        ),
                        "body": body,
                        "content_markdown": body,
                        "text": page_text,
                        "source_evidence_cids": json.loads(
                            row["source_evidence_cids"] or "[]"
                        ),
                        "status": str(row["status"]),
                    }
                )

            return {
                "evidence": ev_targets,
                "evidence_segments": seg_targets,
                "assertions": as_targets,
                "observations": obs_targets,
                "preferences": pref_targets,
                "knowledge_pages": kp_targets,
            }

    def list_raptor_summaries(
        self, tenant_id: str, branch: str = "main"
    ) -> list[Evidence]:
        """Return RAPTOR rows without materializing the tenant export."""

        conn = self._connect(tenant_id)
        with self._lock:
            rows = [
                _evidence_from_row(row)
                for row in conn.execute(
                    """
                    SELECT * FROM evidence
                    WHERE tenant_id = ? AND branch = ? AND erased = 0
                      AND source_type = 'consolidation-summary'
                    ORDER BY cid
                    """,
                    (tenant_id, branch),
                )
            ]
        return [row for row in rows if is_raptor_summary_item(row)]

    def export_tenant(self, tenant_id: str, ids: set[str] | None = None) -> dict[str, Any]:
        conn = self._connect(tenant_id)
        if ids is not None:
            # Keyed read for get/supersede: the named rows plus the evidence they cite.
            by_id = f"WHERE tenant_id = ? AND id IN ({','.join('?' * len(ids))}) ORDER BY rowid"
            with self._lock:
                rows = {
                    "assertions": [
                        _assertion_from_row(row).to_dict()
                        for row in conn.execute(f"SELECT * FROM assertions {by_id}", (tenant_id, *ids))
                    ],
                    "relations": [
                        _relation_from_row(row).to_dict()
                        for row in conn.execute(f"SELECT * FROM relations {by_id}", (tenant_id, *ids))
                    ],
                    "preferences": [
                        json.loads(row["record"])
                        for row in conn.execute(f"SELECT record FROM preferences {by_id}", (tenant_id, *ids))
                    ],
                }
                wanted = set(ids).union(
                    *(row.get("source_evidence_cids") or [] for group in rows.values() for row in group)
                )
                evidence = [
                    _evidence_from_row(row).to_dict()
                    for row in conn.execute(
                        "SELECT * FROM evidence WHERE tenant_id = ? AND erased = 0 "
                        f"AND cid IN ({','.join('?' * len(wanted))}) ORDER BY rowid",
                        (tenant_id, *wanted),
                    )
                ]
            return {"tenant_id": tenant_id, "evidence": evidence, **rows}
        with self._lock:
            evidence = [
                _evidence_from_row(row).to_dict()
                for row in conn.execute(
                    "SELECT * FROM evidence WHERE tenant_id = ? AND erased = 0 ORDER BY rowid",
                    (tenant_id,),
                )
            ]
            assertions = [
                _assertion_from_row(row).to_dict()
                for row in conn.execute(
                    "SELECT * FROM assertions WHERE tenant_id = ? ORDER BY rowid",
                    (tenant_id,),
                )
            ]
            relations = [
                _relation_from_row(row).to_dict()
                for row in conn.execute(
                    "SELECT * FROM relations WHERE tenant_id = ? ORDER BY rowid",
                    (tenant_id,),
                )
            ]
            preferences = self._records(conn, "preferences", tenant_id)
            calibrations = self._records(conn, "calibrations", tenant_id)
            entities = self._records(conn, "entities", tenant_id)
            mental_models = self._records(conn, "mental_models", tenant_id)
            documents = self._records(conn, "documents", tenant_id)
            justifications = self._records(conn, "justifications", tenant_id)
            contradictions = self._records(conn, "contradictions", tenant_id)
            observations = [
                _observation_from_row(row).to_dict()
                for row in conn.execute(
                    "SELECT * FROM observations WHERE tenant_id = ? ORDER BY rowid",
                    (tenant_id,),
                )
            ]
            knowledge_pages = [
                _knowledge_page_from_row(row).to_dict()
                for row in conn.execute(
                    "SELECT * FROM knowledge_pages WHERE tenant_id = ? ORDER BY rowid",
                    (tenant_id,),
                )
            ]
            working_memory = [
                _working_from_row(row).to_dict()
                for row in conn.execute(
                    "SELECT * FROM working_memory WHERE tenant_id = ? ORDER BY rowid",
                    (tenant_id,),
                )
            ]
            all_audit = [
                json.loads(row["record"])
                for row in conn.execute("SELECT record FROM audit_log ORDER BY seq")
            ]
            deletion_log = [
                item
                for item in (
                    json.loads(row["record"])
                    for row in conn.execute(
                        "SELECT record FROM deletion_log ORDER BY seq"
                    )
                )
                if item.get("tenant_id") == tenant_id
            ]
            merge_records = [
                json.loads(row["record"])
                for row in conn.execute("SELECT record FROM merge_log ORDER BY seq")
            ]
        audit_log = [item for item in all_audit if item.get("tenant_id") == tenant_id]
        merge_log = [
            item
            for item in merge_records
            if any(
                audit.get("op") == "merge"
                and audit.get("target_id") == item.get("from_branch")
                and audit.get("tenant_id") in {tenant_id, "*"}
                for audit in all_audit
            )
        ]
        exported = {
            "tenant_id": tenant_id,
            "evidence": evidence,
            "assertions": assertions,
            "relations": relations,
            "preferences": preferences,
            "calibrations": calibrations,
            "entities": entities,
            "mental_models": mental_models,
            "documents": documents,
            "justifications": justifications,
            "contradictions": contradictions,
            "observations": observations,
            "knowledge_pages": knowledge_pages,
            "working_memory": working_memory,
            "audit_log": audit_log,
            "deletion_log": deletion_log,
            "merge_log": merge_log,
        }
        return exported

    def export_tenant_filtered(
        self, tenant_id: str, access_context: dict[str, Any], ids: set[str] | None = None
    ) -> dict[str, Any]:
        return filter_export_for_context(
            self.export_tenant(tenant_id) if ids is None else self.export_tenant(tenant_id, ids),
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

    @staticmethod
    def _records(
        conn: sqlite3.Connection, table: str, tenant_id: str
    ) -> list[dict[str, Any]]:
        """JSON-record collections rehydrate to the exact ``to_dict()`` shape."""
        return [
            json.loads(row["record"])
            for row in conn.execute(
                f"SELECT record FROM {table} WHERE tenant_id = ? ORDER BY rowid",
                (tenant_id,),
            )
        ]

    def _iter_tenant_db_paths(self) -> list[Path]:
        return sorted(self.root_dir.glob("*.db"))

    def _borrow_conn(self, path: Path) -> tuple[sqlite3.Connection, bool]:
        """Return (connection, owned); a cached connection is reused (owned=False),
        otherwise a short-lived read connection is opened (owned=True → caller closes)."""
        cached = self._connections.get(str(path))
        if cached is not None:
            return cached, False
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        return conn, True

    def _all_tenant_ids(self) -> list[str]:
        """Every real tenant id across the per-tenant files (excludes None/'*'),
        mirroring ``LocalMemoryEngine.export_all``'s tenant discovery."""
        tables = (
            "branches",
            "evidence",
            "assertions",
            "relations",
            "preferences",
            "justifications",
            "contradictions",
            "calibrations",
            "entities",
            "mental_models",
            "documents",
            "observations",
            "knowledge_pages",
            "working_memory",
            "audit_log",
            "deletion_log",
            "merge_log",
        )
        found: set[str] = set()
        for path in self._iter_tenant_db_paths():
            conn, owned = self._borrow_conn(path)
            try:
                available_tables = {
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
                for table in tables:
                    if table not in available_tables:
                        continue
                    for (tenant_id,) in conn.execute(
                        f"SELECT DISTINCT tenant_id FROM {table}"
                    ):
                        if tenant_id and tenant_id != "*":
                            found.add(tenant_id)
            finally:
                if owned:
                    conn.close()
        return sorted(found)

    def _export_branches(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for path in self._iter_tenant_db_paths():
            conn, owned = self._borrow_conn(path)
            try:
                for row in conn.execute(
                    "SELECT tenant_id, name, from_branch, kind, created_at FROM branches ORDER BY rowid"
                ):
                    rows.append(
                        {
                            "tenant_id": row["tenant_id"],
                            "name": row["name"],
                            "from_branch": row["from_branch"],
                            "kind": row["kind"],
                            "head": None,
                            "created_at": row["created_at"],
                        }
                    )
            finally:
                if owned:
                    conn.close()
        return rows

    def export_all(self) -> dict[str, Any]:
        tenant_exports = [
            self.export_tenant(tenant_id) for tenant_id in self._all_tenant_ids()
        ]
        merge_log: list[dict[str, Any]] = []
        for path in self._iter_tenant_db_paths():
            conn, owned = self._borrow_conn(path)
            try:
                merge_log.extend(
                    json.loads(row["record"])
                    for row in conn.execute("SELECT record FROM merge_log ORDER BY seq")
                )
            finally:
                if owned:
                    conn.close()
        exported = {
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
            "observations": [
                item
                for exported in tenant_exports
                for item in exported.get("observations", [])
            ],
            "knowledge_pages": [
                item
                for exported in tenant_exports
                for item in exported.get("knowledge_pages", [])
            ],
            "audit_log": [
                item for exported in tenant_exports for item in exported["audit_log"]
            ],
            "deletion_log": [
                item for exported in tenant_exports for item in exported["deletion_log"]
            ],
            "merge_log": merge_log,
            "tenants": tenant_exports,
            "working_memory": [
                item
                for tenant_export in tenant_exports
                for item in tenant_export["working_memory"]
            ],
        }
        return exported

    # --- scan surfaces (dense / lexical / graph) -----------------------------
    #
    # Parity strategy (Task 4): LocalMemoryEngine is the byte-parity ORACLE.
    # Rather than re-derive the ~200-line candidate/graph security+redaction
    # surface over SQL (a copy that could drift), the scan methods hydrate a
    # SCOPED LocalMemoryEngine from SQL — one that SHARES this engine's policy
    # and adapters — and reuse Local's ACTUAL ``_candidate_hits`` / ``graph_ppr``
    # / ``_embedding_for_hit`` bodies (the strongest form of the task-3
    # "import Local's pure helpers, do not re-derive" rule; it transitively
    # reuses ``_relation_hit_security`` / ``_valid_at`` /
    # ``_filter_graph_adapter_hits`` / ``_projection_reality_monitoring_from_calibration``
    # etc. verbatim). The SQL SELECT is the permitted prefilter; ``may_read_item``
    # + redactions stay the app-side authority inside Local's bodies. The two
    # genuinely SQLite-specific seams — the PACKED-BLOB dense scan and the FTS5
    # lexical prefilter — are implemented directly on top of that oracle.

    def _embed_text(self, text: str) -> list[float]:
        return self.adapters.embedding.embed(text)

    def _candidate_scope_bounds(
        self, filt: dict[str, Any]
    ) -> tuple[Any, str, int, int]:
        """Replicate ``LocalMemoryEngine._candidate_hits``'s cheap, indexable
        filter bounds (tenant, branch, max_trust_tier, max_sensitivity) VERBATIM
        (engine.py ``_candidate_hits`` head, incl. the ``min_trust_tier`` legacy
        fallback and the ``include_quarantined`` trust ceiling) so the SQL
        prefilter selects EXACTLY the superset ``_candidate_hits`` iterates —
        the app-side ``may_read_item`` + quarantine/retired/redaction authority
        then narrows identically. NOTE: no valid-window bound is computed here —
        ``_candidate_hits`` has none (bitemporal windows live only in
        ``graph_ppr``/``as_of``, kept in Python), so the DATETIME HAZARD never
        touches this path."""
        tenant_id = filt.get("tenant_id")
        branch = str(filt.get("branch", "main"))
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
        return tenant_id, branch, max_trust, max_sensitivity

    @staticmethod
    def _source_revision_unlocked(conn: sqlite3.Connection, tenant_id: str) -> int:
        row = conn.execute(
            "SELECT revision FROM memory_source_revisions WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def _ensure_oracle_embeddings_unpacked(
        self,
        oracle: LocalMemoryEngine,
        raw_blobs: dict[str, bytes | None],
    ) -> None:
        if getattr(oracle, "_embeddings_unpacked", True):
            return
        with self._lock:
            if getattr(oracle, "_embeddings_unpacked", True):
                return
            for key, ev in oracle.evidence.items():
                if ev.embedding is _PACKED_EMBEDDING_PRESENT:
                    ev.embedding = unpack_embedding(raw_blobs.get(key))
            item_raw = getattr(oracle, "_item_raw_blobs", None)
            if item_raw:
                for emb_key, blob in item_raw.items():
                    if blob is not None and emb_key not in oracle._item_embeddings:
                        vec = unpack_embedding(blob)
                        if vec is not None:
                            oracle._item_embeddings[emb_key] = vec
            oracle._embeddings_unpacked = True

    @staticmethod
    def _assertion_lifecycle_only_equal(old_a: Assertion, new_a: Assertion) -> bool:
        """True iff every field on ``Assertion`` except ``last_accessed`` / ``access_count`` matches."""
        return (
            old_a.tenant_id == new_a.tenant_id
            and old_a.branch == new_a.branch
            and old_a.id == new_a.id
            and old_a.user_id == new_a.user_id
            and old_a.subject == new_a.subject
            and old_a.predicate == new_a.predicate
            and old_a.object == new_a.object
            and old_a.scope == new_a.scope
            and old_a.confidence == new_a.confidence
            and old_a.calibration == new_a.calibration
            and old_a.valid_from == new_a.valid_from
            and old_a.valid_to == new_a.valid_to
            and old_a.transaction_time == new_a.transaction_time
            and old_a.expired_at == new_a.expired_at
            and old_a.justification_id == new_a.justification_id
            and list(old_a.source_evidence_cids) == list(new_a.source_evidence_cids)
            and old_a.status == new_a.status
            and old_a.version == new_a.version
            and old_a.superseded_by == new_a.superseded_by
            and old_a.trust_tier == new_a.trust_tier
            and old_a.sensitivity == new_a.sensitivity
            and old_a.access_policy == new_a.access_policy
        )

    def _scan_oracle(
        self, filt: dict[str, Any], *, with_blobs: bool = False
    ) -> LocalMemoryEngine | tuple[LocalMemoryEngine, dict[str, bytes | None]]:
        """Memoizing front for :meth:`_hydrate_scan_oracle`.

        One hydration (and, via the oracle's own candidate memo, ONE
        may_read_item+redaction scan) serves both the dense and lexical
        channels of a retrieve. Uses ``memory_source_revisions`` and
        ``memory_source_changes`` so writes to non-source tables (learning,
        audit, working memory) do not invalidate the scan oracle, and small
        source updates (such as ``record_access`` or newly captured turns)
        patch only the touched rows in place while preserving exact
        ``ORDER BY rowid`` parity. Pure lifecycle-only updates preserve the
        packed dense buffer and candidate memo. Kill-switch: ``MNEMOSYNE_CANDIDATE_MEMO=0``.
        """
        if not _candidate_memo_enabled():
            oracle, raw_blobs, _meta = self._hydrate_scan_oracle(filt)
            return (oracle, raw_blobs) if with_blobs else oracle
        tenant_id, branch, max_trust, max_sensitivity = self._candidate_scope_bounds(
            filt
        )
        exclude_operational = bool(filt.get("_exclude_operational_evidence"))
        include_synthesized = bool(filt.get("include_synthesized", False))
        if tenant_id:
            conn = self._connect(tenant_id)
            with self._lock:
                scope_key = (
                    tenant_id,
                    branch,
                    max_trust,
                    max_sensitivity,
                    exclude_operational,
                    include_synthesized,
                    # Item vectors from another space are left out when the oracle loads.
                    embedding_space_id(self.adapters.embedding),
                )
                fp = (
                    conn.total_changes,
                    int(conn.execute("PRAGMA data_version").fetchone()[0]),
                )
                entry = self._scan_oracle_memo.get(scope_key)
                if entry is not None:
                    if entry["fp"] == fp:
                        self._scan_oracle_memo.move_to_end(scope_key)
                    else:
                        current_rev = self._source_revision_unlocked(conn, tenant_id)
                        if current_rev == entry["source_rev"]:
                            entry["fp"] = fp
                            self._scan_oracle_memo.move_to_end(scope_key)
                        elif self._try_patch_scan_oracle(
                            conn,
                            entry,
                            tenant_id=tenant_id,
                            branch=branch,
                            max_trust=max_trust,
                            max_sensitivity=max_sensitivity,
                            exclude_operational=exclude_operational,
                            include_synthesized=include_synthesized,
                            current_rev=current_rev,
                            fp=fp,
                        ):
                            self._scan_oracle_memo.move_to_end(scope_key)
                        else:
                            entry = None
                if entry is None:
                    oracle, raw_blobs, meta = self._hydrate_scan_oracle(filt)
                    entry = {
                        "oracle": oracle,
                        "raw_blobs": raw_blobs,
                        "fp": fp,
                        **meta,
                    }
                    self._scan_oracle_memo[scope_key] = entry
                    self._scan_oracle_memo.move_to_end(scope_key)
                    while len(self._scan_oracle_memo) > _CANDIDATE_MEMO_SIZE:
                        self._scan_oracle_memo.popitem(last=False)
                oracle = entry["oracle"]
                raw_blobs = entry["raw_blobs"]
                oracle.policy = self.policy
                oracle.adapters = self.adapters
        else:
            oracle, raw_blobs, _meta = self._hydrate_scan_oracle(filt)
        return (oracle, raw_blobs) if with_blobs else oracle

    def _try_patch_scan_oracle(
        self,
        conn: sqlite3.Connection,
        entry: dict[str, Any],
        *,
        tenant_id: str,
        branch: str,
        max_trust: int,
        max_sensitivity: int,
        exclude_operational: bool,
        include_synthesized: bool = False,
        current_rev: int,
        fp: tuple[int, int],
    ) -> bool:
        prev_rev = entry["source_rev"]
        delta = current_rev - prev_rev
        if delta <= 0 or delta > 128:
            return False
        changes = conn.execute(
            "SELECT collection, branch, item_id FROM memory_source_changes "
            "WHERE tenant_id = ? AND revision > ? AND revision <= ? ORDER BY revision LIMIT 129",
            (tenant_id, prev_rev, current_rev),
        ).fetchall()
        if len(changes) != delta:
            return False
        relevant: list[tuple[str, str]] = []
        seen_relevant: set[tuple[str, str]] = set()
        for row in changes:
            collection = row[0]
            row_branch = row[1]
            item_id = row[2]
            if collection == "*":
                return False
            if include_synthesized and collection in {"observations", "knowledge_pages"}:
                if row_branch in {branch, "*"}:
                    return False
                continue
            if collection not in {"evidence", "assertions", "preferences"}:
                continue
            if collection != "preferences" and row_branch not in {branch, "*"}:
                continue
            pair = (collection, item_id)
            if pair not in seen_relevant:
                seen_relevant.add(pair)
                relevant.append(pair)
        if not relevant:
            entry["source_rev"] = current_rev
            entry["fp"] = fp
            return True
        return self._apply_scan_oracle_changes(
            conn,
            entry,
            relevant,
            tenant_id=tenant_id,
            branch=branch,
            max_trust=max_trust,
            max_sensitivity=max_sensitivity,
            exclude_operational=exclude_operational,
            current_rev=current_rev,
            fp=fp,
        )

    def _apply_scan_oracle_changes(
        self,
        conn: sqlite3.Connection,
        entry: dict[str, Any],
        relevant: list[tuple[str, str]],
        *,
        tenant_id: str,
        branch: str,
        max_trust: int,
        max_sensitivity: int,
        exclude_operational: bool,
        current_rev: int,
        fp: tuple[int, int],
    ) -> bool:
        """Re-read the ``(collection, item_id)`` rows in ``relevant`` into ``entry``'s
        oracle; False means the entry cannot be patched and must be rehydrated."""
        oracle: LocalMemoryEngine = entry["oracle"]
        raw_blobs: dict[str, bytes | None] = entry["raw_blobs"]
        old_item_blobs: dict[tuple[str, str, str, str], bytes | None] = dict(
            getattr(oracle, "_item_raw_blobs", None) or {}
        )
        cited_op: set[str] = entry["cited_operational_cids"]
        ev_rows_to_apply: list[tuple[str, Evidence | None, bytes | None, int | None]] = []
        ev_anchors_to_apply: dict[str, list[str]] = {}
        ev_intervals_to_apply: dict[str, list[dict[str, str]] | None] = {}
        a_rows_to_apply: list[tuple[str, Assertion | None, bytes | None, int | None]] = []
        p_rows_to_apply: list[tuple[str, Preference | None, bytes | None, int | None]] = []
        extra_cited_cids: set[str] = set()
        # Erased or hard-deleted text must not linger as a BM25 stats-cache key.
        purge_bm25_stats = False

        for collection, item_id in relevant:
            if collection == "evidence":
                row = conn.execute(
                    "SELECT rowid, * FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ?",
                    (tenant_id, branch, item_id),
                ).fetchone()
                key = oracle._evidence_key(tenant_id, branch, item_id)
                if (row is None or row["erased"] != 0) and key in oracle.evidence:
                    purge_bm25_stats = True
                if (
                    row is None
                    or row["erased"] != 0
                    or row["trust_tier"] > max_trust
                    or row["sensitivity"] > max_sensitivity
                    or (
                        exclude_operational
                        and row["source_type"] in OPERATIONAL_SOURCE_TYPES
                        and item_id not in cited_op
                    )
                ):
                    ev_rows_to_apply.append((key, None, None, None))
                else:
                    rowid = int(row["rowid"])
                    if key not in oracle.evidence and rowid <= entry["max_ev_rowid"]:
                        return False
                    ev = _evidence_from_row_packed(row)
                    ev_anchors_to_apply[key] = (
                        extract_iso_dates_from_text(row["temporal_anchors"] or "")
                        if "temporal_anchors" in row.keys()
                        else []
                    )
                    ev_intervals_to_apply[key] = _row_temporal_intervals(row)
                    if getattr(oracle, "_embeddings_unpacked", False):
                        ev.embedding = unpack_embedding(row["embedding"])
                    ev_rows_to_apply.append((key, ev, row["embedding"], rowid))
                    if exclude_operational:
                        from mnemosyne.retrieval import derived_source_cids

                        sources, valid = derived_source_cids(ev)
                        if valid:
                            extra_cited_cids.update(sources)
            elif collection == "assertions":
                row = conn.execute(
                    "SELECT rowid, * FROM assertions WHERE tenant_id = ? AND branch = ? AND id = ?",
                    (tenant_id, branch, item_id),
                ).fetchone()
                if (row is None or row["status"] == "retracted") and item_id in oracle.assertions:
                    purge_bm25_stats = True
                if (
                    row is None
                    or row["status"] not in ("active", "contested")
                    or row["trust_tier"] > max_trust
                    or row["sensitivity"] > max_sensitivity
                ):
                    a_rows_to_apply.append((item_id, None, None, None))
                else:
                    rowid = int(row["rowid"])
                    if item_id not in oracle.assertions and rowid <= entry["max_a_rowid"]:
                        return False
                    assertion = _assertion_from_row(row)
                    if isinstance(assertion.source_evidence_cids, list):
                        assertion.source_evidence_cids = intern_cids(assertion.source_evidence_cids)
                    a_blob = _row_vector_blob(row, embedding_space_id(self.adapters.embedding))
                    a_rows_to_apply.append((item_id, assertion, a_blob, rowid))
                    if exclude_operational:
                        extra_cited_cids.update(assertion.source_evidence_cids)
            elif collection == "preferences":
                row = conn.execute(
                    "SELECT rowid, record, embedding, embedding_space FROM preferences WHERE tenant_id = ? AND id = ?",
                    (tenant_id, item_id),
                ).fetchone()
                if row is None:
                    purge_bm25_stats = True
                    p_rows_to_apply.append((item_id, None, None, None))
                else:
                    rowid = int(row["rowid"])
                    if item_id not in oracle.preferences and rowid <= entry["max_p_rowid"]:
                        return False
                    pref = Preference.from_dict(json.loads(row["record"]))
                    if pref.status == "retracted":
                        purge_bm25_stats = True
                    if isinstance(pref.source_evidence_cids, list):
                        pref.source_evidence_cids = intern_cids(pref.source_evidence_cids)
                    p_rows_to_apply.append((item_id, pref, _row_vector_blob(row, embedding_space_id(self.adapters.embedding)), rowid))

        if exclude_operational and extra_cited_cids:
            applied = {key for key, ev, _blob, _rowid in ev_rows_to_apply if ev is not None}
            missing_cited = [
                cid
                for cid in extra_cited_cids
                if oracle._evidence_key(tenant_id, branch, cid) not in oracle.evidence
                and oracle._evidence_key(tenant_id, branch, cid) not in applied
            ]
            if missing_cited:
                # A newly inserted/updated assertion cites an operational row we
                # skipped during pushdown; full hydrate keeps custody exact.
                return False

        # Determine whether EVERY mutated row is a pure lifecycle-only update
        # (no inserts, no deletes, no content/custody/embedding/preference changes).
        # Only in that strict case may we carry forward the packed dense buffer
        # and candidate memo; any other mutation invalidates them fail-closed.
        lifecycle_only = not p_rows_to_apply
        # An embedding backfill of a text row (custody unchanged) also keeps every
        # template; only the packed dense buffers, which hold the vectors, are rebuilt.
        embedding_changed = False
        touched_ev_lifecycle: dict[str, dict[str, Any] | None] = {}
        touched_a_lifecycle: dict[str, tuple[str | None, int]] = {}
        if lifecycle_only:
            for key, ev, blob, _rowid in ev_rows_to_apply:
                old_ev = oracle.evidence.get(key)
                if (
                    ev is None
                    or old_ev is None
                    or not self._evidence_graph_custody_equal(old_ev, ev)
                    or (raw_blobs.get(key) != blob and ev.modality != "text")
                ):
                    lifecycle_only = False
                    break
                embedding_changed = embedding_changed or raw_blobs.get(key) != blob
                if ev.cid:
                    lc = ev.metadata.get("lifecycle")
                    touched_ev_lifecycle[ev.cid] = dict(lc) if isinstance(lc, dict) else None
        if lifecycle_only:
            for item_id, assertion, a_blob, _rowid in a_rows_to_apply:
                old_a = oracle.assertions.get(item_id)
                emb_key = ("assertion", tenant_id, branch, item_id)
                if (
                    assertion is None
                    or old_a is None
                    or not self._assertion_lifecycle_only_equal(old_a, assertion)
                    or old_item_blobs.get(emb_key) != a_blob
                ):
                    lifecycle_only = False
                    break
                touched_a_lifecycle[item_id] = (
                    assertion.last_accessed.isoformat() if assertion.last_accessed else None,
                    int(assertion.access_count),
                )

        # Insert-only deltas (the common captured turn) carry the templates and
        # packed buffer too, projecting only the new rows. Fail closed: any update,
        # delete or preference change, or a new cid an existing row already cites
        # (its custody could flip deny -> allow), takes the full rebuild.
        new_ev_items: list[Evidence] = []
        new_a_items: list[Assertion] = []
        insert_only = not lifecycle_only and not p_rows_to_apply
        if insert_only:
            for key, ev, _blob, rowid in ev_rows_to_apply:
                if ev is None:
                    insert_only = key not in oracle.evidence
                elif key in oracle.evidence or rowid is None or rowid <= entry["max_ev_rowid"]:
                    insert_only = False
                else:
                    new_ev_items.append(ev)
                if not insert_only:
                    break
        if insert_only:
            for item_id, assertion, _blob, rowid in a_rows_to_apply:
                if assertion is None:
                    insert_only = item_id not in oracle.assertions
                elif item_id in oracle.assertions or rowid is None or rowid <= entry["max_a_rowid"]:
                    insert_only = False
                else:
                    new_a_items.append(assertion)
                if not insert_only:
                    break
        if insert_only:
            cited = self._oracle_cited_cids(oracle)
            insert_only = not any(ev.cid in cited for ev in new_ev_items)

        # Copy into a fresh LocalMemoryEngine shell when rows actually change so
        # concurrent readers and identity-based invalidation tests never observe
        # in-place mutation of a previously returned oracle.
        next_ev = dict(oracle.evidence)
        next_blobs = dict(raw_blobs)
        next_temporal_anchors = dict(oracle._temporal_anchors_cache())
        next_temporal_intervals = dict(oracle._temporal_intervals_cache())
        next_assertions = dict(oracle.assertions)
        next_prefs = dict(oracle.preferences)
        next_item_blobs = dict(old_item_blobs)
        next_item_embs = dict(getattr(oracle, "_item_embeddings", None) or {})
        unpacked = getattr(oracle, "_embeddings_unpacked", False)
        mutated = False
        bm25_stale = 0
        for key, ev, blob, rowid in ev_rows_to_apply:
            if ev is None:
                if key in next_ev:
                    del next_ev[key]
                    next_blobs.pop(key, None)
                    next_temporal_anchors.pop(key, None)
                    next_temporal_intervals.pop(key, None)
                    mutated = True
                    bm25_stale += 1
            else:
                old_ev = next_ev.get(key)
                if old_ev is not None and old_ev.content != ev.content:
                    bm25_stale += 1
                next_ev[key] = ev
                next_blobs[key] = blob
                if key in ev_anchors_to_apply:
                    next_temporal_anchors[key] = ev_anchors_to_apply[key]
                if ev_intervals_to_apply.get(key) is not None:
                    next_temporal_intervals[key] = ev_intervals_to_apply[key]
                else:
                    next_temporal_intervals.pop(key, None)
                if rowid is not None and rowid > entry["max_ev_rowid"]:
                    entry["max_ev_rowid"] = rowid
                mutated = True
        for item_id, assertion, a_blob, rowid in a_rows_to_apply:
            emb_key = ("assertion", tenant_id, branch, item_id)
            if assertion is None:
                if item_id in next_assertions:
                    del next_assertions[item_id]
                    next_item_blobs.pop(emb_key, None)
                    next_item_embs.pop(emb_key, None)
                    mutated = True
                    bm25_stale += 1
            else:
                old_a = next_assertions.get(item_id)
                if old_a is not None and not self._assertion_lifecycle_only_equal(
                    old_a, assertion
                ):
                    bm25_stale += 1
                next_assertions[item_id] = assertion
                if a_blob is not None:
                    next_item_blobs[emb_key] = a_blob
                    if unpacked:
                        vec = unpack_embedding(a_blob)
                        if vec is not None:
                            next_item_embs[emb_key] = vec
                else:
                    next_item_blobs.pop(emb_key, None)
                    next_item_embs.pop(emb_key, None)
                if rowid is not None and rowid > entry["max_a_rowid"]:
                    entry["max_a_rowid"] = rowid
                mutated = True
        for item_id, pref, p_blob, rowid in p_rows_to_apply:
            emb_key = ("preference", tenant_id, "*", item_id)
            if pref is None:
                if item_id in next_prefs:
                    del next_prefs[item_id]
                    next_item_blobs.pop(emb_key, None)
                    next_item_embs.pop(emb_key, None)
                    mutated = True
            else:
                next_prefs[item_id] = pref
                if p_blob is not None:
                    next_item_blobs[emb_key] = p_blob
                    if unpacked:
                        vec = unpack_embedding(p_blob)
                        if vec is not None:
                            next_item_embs[emb_key] = vec
                else:
                    next_item_blobs.pop(emb_key, None)
                    next_item_embs.pop(emb_key, None)
                if rowid is not None and rowid > entry["max_p_rowid"]:
                    entry["max_p_rowid"] = rowid
                mutated = True

        if mutated:
            new_oracle = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
            new_oracle._embeddings_unpacked = unpacked
            new_oracle._packed_dense_cache = {}
            new_oracle._bm25_avgdl_cache = {}
            # Doc stats are a pure function of the text, so the dict carries across
            # every patch; drop it once stale keys pile up, or on erasure.
            stats = getattr(oracle, "_bm25_stats_cache", None)
            stale = getattr(oracle, "_bm25_stats_stale", 0) + bm25_stale
            if stats is None or purge_bm25_stats or stale > max(1024, len(stats) // 8):
                stats, stale = {}, 0
            new_oracle._bm25_stats_cache = stats
            new_oracle._bm25_stats_stale = stale
            new_oracle._temporal_anchors_cache().update(next_temporal_anchors)
            new_oracle._temporal_intervals_cache().update(next_temporal_intervals)
            # Bulk structural clone, then only the touched rows (next_ev's order exactly):
            # re-inserting every row one by one was most of the patch's cost.
            new_oracle.evidence = oracle.evidence.copy()
            for key, ev, _blob, _rowid in ev_rows_to_apply:
                if ev is None:
                    new_oracle.evidence.pop(key, None)
                else:
                    new_oracle.evidence[key] = ev
            new_oracle.assertions = oracle.assertions.copy()
            for item_id, assertion, _blob, _rowid in a_rows_to_apply:
                if assertion is None:
                    new_oracle.assertions.pop(item_id, None)
                else:
                    new_oracle.assertions[item_id] = assertion
            new_oracle.preferences.update(next_prefs)
            if oracle.observations:
                new_oracle.observations.update(oracle.observations)
            if oracle.knowledge_pages:
                new_oracle.knowledge_pages.update(oracle.knowledge_pages)
            new_oracle._item_raw_blobs = next_item_blobs
            new_oracle._item_embeddings = next_item_embs
            if lifecycle_only:
                # Carry forward candidate templates (shallow-updating only touched
                # rows' lifecycle metadata into fresh Hit copies) and remap the
                # packed dense buffer + BM25 avgdl cache with zero rebuild cost.
                old_packed = getattr(oracle, "_packed_dense_cache", None) or {}
                old_avgdl = getattr(oracle, "_bm25_avgdl_cache", None) or {}
                id_remap: dict[int, int] = {}
                with oracle._candidate_memo_lock:
                    old_memo_items = list(oracle._candidate_memo.items())
                for memo_key, (deadline, old_templates) in old_memo_items:
                    updated_templates: list[Hit] = []
                    for tpl in old_templates:
                        if tpl.kind == "evidence" and tpl.id in touched_ev_lifecycle:
                            cloned = _clone_candidate_hit(tpl)
                            lc_val = touched_ev_lifecycle[tpl.id]
                            if lc_val is not None:
                                cloned.metadata["lifecycle"] = dict(lc_val)
                            else:
                                cloned.metadata.pop("lifecycle", None)
                            updated_templates.append(cloned)
                        elif tpl.kind == "assertion" and tpl.id in touched_a_lifecycle:
                            cloned = _clone_candidate_hit(tpl)
                            last_acc, acc_cnt = touched_a_lifecycle[tpl.id]
                            cloned.metadata["last_accessed"] = last_acc
                            cloned.metadata["access_count"] = acc_cnt
                            updated_templates.append(cloned)
                        else:
                            updated_templates.append(tpl)
                    new_oracle._candidate_memo[memo_key] = (deadline, updated_templates)
                    if memo_key in oracle._candidate_memo_filts:
                        new_oracle._candidate_memo_filts[memo_key] = oracle._candidate_memo_filts[memo_key]
                    id_remap[id(old_templates)] = id(updated_templates)
                for p_key, p_val in old_packed.items() if not embedding_changed else ():
                    new_tid = id_remap.get(p_key[0])
                    if new_tid is not None:
                        new_oracle._packed_dense_cache[(new_tid, *p_key[1:])] = p_val
                for old_tid, avgdl_val in old_avgdl.items():
                    new_tid = id_remap.get(old_tid)
                    if new_tid is not None:
                        new_oracle._bm25_avgdl_cache[new_tid] = avgdl_val
                if getattr(oracle, "_cited_cids", None) is not None:
                    new_oracle._cited_cids = oracle._cited_cids
            elif insert_only:
                self._carry_inserted_templates(
                    oracle, new_oracle, new_ev_items, new_a_items, next_blobs
                )
            entry["oracle"] = new_oracle
            entry["raw_blobs"] = next_blobs
        entry["source_rev"] = current_rev
        entry["fp"] = fp
        return True

    @staticmethod
    def _oracle_cited_cids(oracle: LocalMemoryEngine) -> set[str]:
        """Every evidence cid an oracle row cites (lazily built, carried on carries)."""
        cited = getattr(oracle, "_cited_cids", None)
        if cited is None:
            from mnemosyne.retrieval import derived_source_cids

            cited = set()
            for item in (*oracle.assertions.values(), *oracle.preferences.values()):
                cited.update(item.source_evidence_cids or ())
            for ev in oracle.evidence.values():
                cited.update(derived_source_cids(ev)[0])
            for store in (oracle.observations, oracle.knowledge_pages):
                for row in (store or {}).values():
                    cited.update(row.get("source_evidence_cids") or ())
            oracle._cited_cids = cited
        return cited

    def _carry_inserted_templates(
        self,
        oracle: LocalMemoryEngine,
        new_oracle: LocalMemoryEngine,
        new_ev: list[Evidence],
        new_a: list[Assertion],
        raw_blobs: dict[str, bytes | None],
    ) -> None:
        """Splice the projected new rows into each memoized template list and packed
        buffer at the positions a full scan would give them (evidence, then
        assertions, then the rest), so results stay byte-identical."""
        from bisect import bisect_left

        from mnemosyne.retrieval import derived_source_cids, evidence_expiry_deadline

        cited = set(self._oracle_cited_cids(oracle))
        for item in new_a:
            cited.update(item.source_evidence_cids or ())
        for ev in new_ev:
            cited.update(derived_source_cids(ev)[0])
        new_oracle._cited_cids = cited
        now = utc_now()
        new_deadline: datetime | None = None
        for record in (*new_ev, *new_a):
            candidate = evidence_expiry_deadline(record.access_policy, getattr(record, "metadata", None))
            if candidate is not None and candidate > now and (new_deadline is None or candidate < new_deadline):
                new_deadline = candidate
        embed_on_read = bool(self.adapters.embed_missing_on_read)
        embedder_id = id(self.adapters.embedding) if embed_on_read else 0
        old_packed = getattr(oracle, "_packed_dense_cache", None) or {}
        with oracle._candidate_memo_lock:
            old_memo_items = list(oracle._candidate_memo.items())
        built: list[tuple[Any, ...]] = []
        for memo_key, (deadline, old_templates) in old_memo_items:
            filt = oracle._candidate_memo_filts.get(memo_key)
            if filt is None or (deadline is not None and now >= deadline):
                continue
            projected = new_oracle._candidate_hits_uncached(
                filt, evidence_items=new_ev, assertion_items=new_a, include_preferences=False
            )
            ev_hits = [hit for hit in projected if hit.kind == "evidence"]
            a_hits = [hit for hit in projected if hit.kind == "assertion"]
            n_ev = sum(1 for tpl in old_templates if tpl.kind == "evidence")
            a_end = n_ev + sum(1 for tpl in old_templates if tpl.kind == "assertion")
            templates = [
                *old_templates[:n_ev], *ev_hits, *old_templates[n_ev:a_end], *a_hits,
                *old_templates[a_end:],
            ]
            if new_deadline is not None and (deadline is None or new_deadline < deadline):
                deadline = new_deadline
            new_key = new_oracle._candidate_memo_key(filt)
            new_oracle._candidate_memo[new_key] = (deadline, templates)
            new_oracle._candidate_memo_filts[new_key] = filt
            # shortcut: one copy of the whole packed buffer per carried entry; a segmented
            # buffer is the upgrade if this shows up at 100k+ rows.
            for p_key, p_val in old_packed.items():
                if (
                    p_key[0] != id(old_templates)
                    or p_val[0] != "packed"
                    or p_key[2] != embed_on_read
                    or p_key[3] != embedder_id
                ):
                    continue
                step = p_key[1] * 8
                inserted: list[list[tuple[int, bytes, bool]]] = [[], []]
                ok = True
                for part, (offset, hits) in enumerate(((n_ev, ev_hits), (a_end + len(ev_hits), a_hits))):
                    for pos, hit in enumerate(hits):
                        chunk, stored = self._packed_embedding_for_template(
                            hit, filt, oracle=new_oracle, raw_blobs=raw_blobs
                        )
                        if chunk is None:
                            continue
                        if len(chunk) != step:
                            ok = False
                            break
                        inserted[part].append((offset + pos, chunk, stored))
                if not ok:
                    continue
                _, indices, stored_flags, rows_bytes, _mask, chunks = p_val
                cut_ev = bisect_left(indices, n_ev)
                cut_a = bisect_left(indices, a_end)
                shift_a, shift_rest = len(ev_hits), len(ev_hits) + len(a_hits)
                ins_ev, ins_a = inserted
                new_indices = [
                    *indices[:cut_ev],
                    *(i for i, _, _ in ins_ev),
                    *(i + shift_a for i in indices[cut_ev:cut_a]),
                    *(i for i, _, _ in ins_a),
                    *(i + shift_rest for i in indices[cut_a:]),
                ]
                new_stored = [
                    *stored_flags[:cut_ev], *(s for _, _, s in ins_ev),
                    *stored_flags[cut_ev:cut_a], *(s for _, _, s in ins_a), *stored_flags[cut_a:],
                ]
                new_chunks = None
                if chunks is not None and all(s for _, _, s in (*ins_ev, *ins_a)):
                    new_chunks = [
                        *chunks[:cut_ev], *(c for _, c, _ in ins_ev),
                        *chunks[cut_ev:cut_a], *(c for _, c, _ in ins_a), *chunks[cut_a:],
                    ]
                shared = next(
                    (b for b in built if new_chunks is not None and b[5] == new_chunks), None
                )
                if shared is not None:
                    new_rows, new_mask = shared[3], shared[4]
                else:
                    new_rows = b"".join(
                        (
                            rows_bytes[: cut_ev * step],
                            *(c for _, c, _ in ins_ev),
                            rows_bytes[cut_ev * step : cut_a * step],
                            *(c for _, c, _ in ins_a),
                            rows_bytes[cut_a * step :],
                        )
                    )
                    new_mask = b"\x01" * len(new_indices)
                packed = ("packed", new_indices, new_stored, new_rows, new_mask, new_chunks)
                built.append(packed)
                new_oracle._packed_dense_cache[(id(templates), *p_key[1:])] = packed

    def _hydrate_scan_oracle(
        self, filt: dict[str, Any]
    ) -> tuple[LocalMemoryEngine, dict[str, bytes | None], dict[str, Any]]:
        """Hydrate a candidate-scope oracle by SQL-PREDICATE PUSHDOWN (Task 7,
        spec §4.2 binding scale requirement): rather than loading the whole
        (tenant, branch) — O(tenant-rows) — the WHERE pushes the cheap, indexable
        subset of ``_candidate_hits``'s filter (tenant, branch, NOT erased,
        ``trust_tier <= max_trust``, ``sensitivity <= max_sensitivity``, and for
        assertions ``status IN ('active','contested')``) so only the O(candidates)
        superset is read. When ``_exclude_operational_evidence`` is set, unreferenced
        ``learning_tool_result`` rows are skipped in SQL while any operational rows
        cited by assertions or derived evidence are still hydrated for exact custody
        parity. Raw packed embedding BLOBs stay packed in ``raw_blobs``."""
        tenant_id, branch, max_trust, max_sensitivity = self._candidate_scope_bounds(
            filt
        )
        exclude_operational = bool(filt.get("_exclude_operational_evidence"))
        include_synthesized = bool(filt.get("include_synthesized", False))
        oracle = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
        oracle._embeddings_unpacked = False
        oracle._packed_dense_cache = {}
        oracle._bm25_avgdl_cache = {}
        oracle._bm25_stats_cache = {}
        oracle._bm25_stats_stale = 0
        raw_blobs: dict[str, bytes | None] = {}
        item_blobs: dict[tuple[str, str, str, str], bytes | None] = {}
        oracle._item_raw_blobs = item_blobs
        meta: dict[str, Any] = {
            "source_rev": 0,
            "max_ev_rowid": 0,
            "max_a_rowid": 0,
            "max_p_rowid": 0,
            "cited_operational_cids": set(),
        }
        if tenant_id:
            conn = self._connect(tenant_id)
            with self._lock:
                meta["source_rev"] = self._source_revision_unlocked(conn, tenant_id)
                a_rows = conn.execute(
                    "SELECT rowid, * FROM assertions WHERE tenant_id = ? AND branch = ? "
                    "AND status IN ('active', 'contested') "
                    "AND trust_tier <= ? AND sensitivity <= ? ORDER BY rowid",
                    (tenant_id, branch, max_trust, max_sensitivity),
                ).fetchall()
                p_rows = conn.execute(
                    "SELECT rowid, record, embedding, embedding_space FROM preferences WHERE tenant_id = ? ORDER BY rowid",
                    (tenant_id,),
                ).fetchall()
                if exclude_operational:
                    ev_rows = conn.execute(
                        "SELECT rowid, * FROM evidence WHERE tenant_id = ? AND branch = ? "
                        f"AND erased = 0 AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL} "
                        "AND trust_tier <= ? AND sensitivity <= ? ORDER BY rowid",
                        (tenant_id, branch, max_trust, max_sensitivity),
                    ).fetchall()
                else:
                    ev_rows = conn.execute(
                        "SELECT rowid, * FROM evidence WHERE tenant_id = ? AND branch = ? "
                        "AND erased = 0 AND trust_tier <= ? AND sensitivity <= ? ORDER BY rowid",
                        (tenant_id, branch, max_trust, max_sensitivity),
                    ).fetchall()

                for row in a_rows:
                    assertion = _assertion_from_row(row)
                    if isinstance(assertion.source_evidence_cids, list):
                        assertion.source_evidence_cids = intern_cids(assertion.source_evidence_cids)
                    oracle.assertions[assertion.id] = assertion
                    a_blob = _row_vector_blob(row, embedding_space_id(self.adapters.embedding))
                    if a_blob is not None:
                        item_blobs[("assertion", tenant_id, branch, assertion.id)] = a_blob
                    rowid = int(row["rowid"])
                    if rowid > meta["max_a_rowid"]:
                        meta["max_a_rowid"] = rowid
                for row in p_rows:
                    pref = Preference.from_dict(json.loads(row["record"]))
                    if isinstance(pref.source_evidence_cids, list):
                        pref.source_evidence_cids = intern_cids(pref.source_evidence_cids)
                    oracle.preferences[pref.id] = pref
                    p_blob = _row_vector_blob(row, embedding_space_id(self.adapters.embedding))
                    if p_blob is not None:
                        item_blobs[("preference", tenant_id, "*", pref.id)] = p_blob
                    rowid = int(row["rowid"])
                    if rowid > meta["max_p_rowid"]:
                        meta["max_p_rowid"] = rowid
                for row in ev_rows:
                    ev = _evidence_from_row_packed(row)
                    key = oracle._evidence_key(ev.tenant_id, ev.branch, ev.cid or "")
                    oracle._temporal_anchors_cache()[key] = (
                        extract_iso_dates_from_text(row["temporal_anchors"] or "")
                        if "temporal_anchors" in row.keys()
                        else []
                    )
                    row_intervals = _row_temporal_intervals(row)
                    if row_intervals is not None:
                        oracle._temporal_intervals_cache()[key] = row_intervals
                    oracle.evidence[key] = ev
                    raw_blobs[key] = row["embedding"]
                    rowid = int(row["rowid"])
                    if rowid > meta["max_ev_rowid"]:
                        meta["max_ev_rowid"] = rowid

                if include_synthesized:
                    obs_rows = conn.execute(
                        "SELECT * FROM observations WHERE tenant_id = ? AND branch = ? "
                        "AND status = 'active' AND trust_tier <= ? AND sensitivity <= ? ORDER BY rowid",
                        (tenant_id, branch, max_trust, max_sensitivity),
                    ).fetchall()
                    for row in obs_rows:
                        obs_dict = _observation_from_row(row).to_dict()
                        oid = obs_dict["observation_id"]
                        oracle.observations[(tenant_id, oid, branch)] = obs_dict
                        o_blob = _row_vector_blob(row, embedding_space_id(self.adapters.embedding))
                        if o_blob is not None:
                            item_blobs[("observation", tenant_id, branch, oid)] = o_blob
                    kp_rows = conn.execute(
                        "SELECT * FROM knowledge_pages WHERE tenant_id = ? AND branch = ? "
                        "AND status = 'active' AND trust_tier <= ? AND sensitivity <= ? ORDER BY rowid",
                        (tenant_id, branch, max_trust, max_sensitivity),
                    ).fetchall()
                    for row in kp_rows:
                        kp_dict = _page_dict_in_space(row, embedding_space_id(self.adapters.embedding))
                        pid = kp_dict["page_id"]
                        oracle.knowledge_pages[(tenant_id, pid, branch)] = kp_dict
                        k_blob = _row_vector_blob(row, embedding_space_id(self.adapters.embedding))
                        if k_blob is not None:
                            item_blobs[("knowledge_page", tenant_id, branch, pid)] = k_blob

                if exclude_operational:
                    # Hydrate the transitive custody closure of operational rows cited
                    # by loaded assertions, preferences, synthesized rows, or derived
                    # evidence. These rows are never emitted as candidate hits (Local
                    # skips learning_tool_result under _exclude_operational_evidence),
                    # so row order does not affect hit tie-breaking while custody checks
                    # remain 100% exact.
                    from mnemosyne.retrieval import derived_source_cids

                    pending: set[str] = set()
                    for assertion in oracle.assertions.values():
                        pending.update(assertion.source_evidence_cids)
                    for pref in oracle.preferences.values():
                        pending.update(pref.source_evidence_cids)
                    if include_synthesized:
                        for obs_row in oracle.observations.values():
                            pending.update(obs_row.get("source_evidence_cids") or ())
                        for kp_row in oracle.knowledge_pages.values():
                            pending.update(kp_row.get("source_evidence_cids") or ())
                    for ev in oracle.evidence.values():
                        sources, valid = derived_source_cids(ev)
                        if valid:
                            pending.update(sources)
                    seen_cids = {
                        ev.cid for ev in oracle.evidence.values() if ev.cid
                    }
                    pending.difference_update(seen_cids)
                    cited_op: set[str] = meta["cited_operational_cids"]
                    while pending:
                        batch = list(pending)[:500]
                        pending.difference_update(batch)
                        seen_cids.update(batch)
                        placeholders = ",".join("?" for _ in batch)
                        op_rows = conn.execute(
                            f"SELECT rowid, {_GRAPH_EVIDENCE_COLUMNS} FROM evidence "
                            "WHERE tenant_id = ? AND branch = ? AND erased = 0 "
                            f"AND trust_tier <= ? AND sensitivity <= ? AND cid IN ({placeholders})",
                            (tenant_id, branch, max_trust, max_sensitivity, *batch),
                        ).fetchall()
                        for row in op_rows:
                            ev = _evidence_from_row_packed(row)
                            key = oracle._evidence_key(ev.tenant_id, ev.branch, ev.cid or "")
                            oracle._temporal_anchors_cache()[key] = []
                            oracle._temporal_intervals_cache()[key] = []
                            oracle.evidence[key] = ev
                            raw_blobs[key] = None
                            if ev.cid:
                                cited_op.add(ev.cid)
                            rowid = int(row["rowid"])
                            if rowid > meta["max_ev_rowid"]:
                                meta["max_ev_rowid"] = rowid
                            sources, valid = derived_source_cids(ev)
                            if valid:
                                pending.update(cid for cid in sources if cid not in seen_cids)
        return oracle, raw_blobs, meta

    @staticmethod
    def _evidence_graph_custody_equal(old_ev: Evidence, new_ev: Evidence) -> bool:
        """True iff every field affecting graph/candidate security & content is identical.

        Allows ``record_access`` lifecycle-only metadata updates to preserve the
        memoized graph/scan oracles without losing fail-closed custody invalidation.
        """
        if (
            old_ev.erased != new_ev.erased
            or old_ev.content != new_ev.content
            or old_ev.trust_tier != new_ev.trust_tier
            or old_ev.sensitivity != new_ev.sensitivity
            or old_ev.access_policy != new_ev.access_policy
            or old_ev.retired_at != new_ev.retired_at
            or old_ev.source_type != new_ev.source_type
            or old_ev.source_identity != new_ev.source_identity
            or old_ev.actor != new_ev.actor
            or old_ev.user_id != new_ev.user_id
            or old_ev.created_at != new_ev.created_at
            or old_ev.modality != new_ev.modality
            or old_ev.content_pointer != new_ev.content_pointer
            or old_ev.document_segment_id != new_ev.document_segment_id
            or old_ev.capability_tags != new_ev.capability_tags
            or old_ev.signed_provenance != new_ev.signed_provenance
        ):
            return False
        old_meta = old_ev.metadata
        new_meta = new_ev.metadata
        if old_meta == new_meta:
            return True
        if not isinstance(old_meta, dict) or not isinstance(new_meta, dict):
            return False
        old_keys = set(old_meta.keys()) - {"lifecycle"}
        new_keys = set(new_meta.keys()) - {"lifecycle"}
        if old_keys != new_keys:
            return False
        return all(old_meta[k] == new_meta[k] for k in old_keys)

    def _graph_oracle(
        self,
        tenant_id: str | None,
        branch: str | None,
        filt: dict[str, Any] | None,
    ) -> LocalMemoryEngine:
        """Hydrate (or reuse) a graph-scope oracle: relations plus the evidence
        their source-CID security lookups read. Memoized keyed on
        ``memory_source_revisions`` (preserving ``_relation_verdict_memo`` and
        avoiding repeated SQLite reads and embedding BLOB I/O)."""
        target = tenant_id or dict(filt or {}).get("tenant_id")
        if not target:
            return LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
        has_adapter = self.adapters.graph_retriever is not None
        conn = self._connect(target)
        memo_enabled = _candidate_memo_enabled()
        if memo_enabled:
            with self._lock:
                gkey = (target, branch, has_adapter)
                fp = (
                    conn.total_changes,
                    int(conn.execute("PRAGMA data_version").fetchone()[0]),
                )
                cached = self._graph_oracle_memo.get(gkey)
                if cached is not None:
                    if cached["fp"] == fp:
                        self._graph_oracle_memo.move_to_end(gkey)
                        oracle = cached["oracle"]
                        oracle.policy = self.policy
                        oracle.adapters = self.adapters
                        return oracle
                    current_rev = self._source_revision_unlocked(conn, target)
                    if current_rev == cached["source_rev"]:
                        cached["fp"] = fp
                        self._graph_oracle_memo.move_to_end(gkey)
                        oracle = cached["oracle"]
                        oracle.policy = self.policy
                        oracle.adapters = self.adapters
                        return oracle
                    # Check if only unrelated rows (or lifecycle-only metadata on
                    # cited evidence rows) changed.
                    delta = current_rev - cached["source_rev"]
                    if 0 < delta <= 128 and not has_adapter:
                        changes = conn.execute(
                            "SELECT collection, branch, item_id FROM memory_source_changes "
                            "WHERE tenant_id = ? AND revision > ? AND revision <= ? "
                            "ORDER BY revision LIMIT 129",
                            (target, cached["source_rev"], current_rev),
                        ).fetchall()
                        if len(changes) == delta:
                            ev_cids: set[str] = cached["ev_cids"]
                            affects_graph = False
                            touched_ev: list[tuple[str, str]] = []
                            touched_rel: list[str] = []
                            for col, r_branch, item_id in changes:
                                if col == "relations" and branch is not None and r_branch == branch and item_id != "*":
                                    touched_rel.append(item_id)
                                elif col == "*" or col == "relations":
                                    if col == "*" or branch is None or r_branch in {branch, "*"}:
                                        affects_graph = True
                                        break
                                elif col == "evidence":
                                    if branch is None or r_branch in {branch, "*"}:
                                        if r_branch == "*" or item_id == "*":
                                            affects_graph = True
                                            break
                                        if item_id in ev_cids:
                                            touched_ev.append((r_branch, item_id))
                            if not affects_graph and touched_ev:
                                cached_oracle = cached["oracle"]
                                for ev_branch, ev_cid in dict.fromkeys(touched_ev):
                                    old_ev = cached_oracle.evidence.get(
                                        cached_oracle._evidence_key(target, ev_branch, ev_cid)
                                    )
                                    if old_ev is None:
                                        affects_graph = True
                                        break
                                    ev_row = conn.execute(
                                        f"SELECT {_GRAPH_EVIDENCE_COLUMNS} FROM evidence "
                                        "WHERE tenant_id = ? AND branch = ? AND cid = ?",
                                        (target, ev_branch, ev_cid),
                                    ).fetchone()
                                    if ev_row is None:
                                        affects_graph = True
                                        break
                                    new_ev = _evidence_from_row(ev_row)
                                    if not self._evidence_graph_custody_equal(old_ev, new_ev):
                                        affects_graph = True
                                        break
                            if not affects_graph and touched_rel:
                                # Copy-on-write: graph_ppr traverses the cached oracle outside self._lock.
                                old = cached["oracle"]
                                new = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
                                new.relations = dict(old.relations)
                                for ev_key, ev_item in old.evidence.items():
                                    new.evidence[ev_key] = ev_item
                                pending: set[tuple[str, str]] = set()
                                for rel_id in dict.fromkeys(touched_rel):
                                    row = conn.execute(
                                        "SELECT * FROM relations WHERE tenant_id = ? AND branch = ? AND id = ?",
                                        (target, branch, rel_id),
                                    ).fetchone()
                                    if row is None:
                                        new.relations.pop(rel_id, None)
                                        continue
                                    rel = _relation_from_row(row)
                                    if isinstance(rel.source_evidence_cids, list):
                                        rel.source_evidence_cids = intern_cids(rel.source_evidence_cids)
                                    new.relations[rel.id] = rel
                                    pending.update((branch, cid) for cid in rel.source_evidence_cids
                                                   if cid not in ev_cids)
                                ev_cids = set(ev_cids)
                                self._hydrate_graph_custody(
                                    conn, target, new, pending, {(branch, cid) for cid in ev_cids}, ev_cids
                                )
                                cached = self._graph_oracle_memo[gkey] = {**cached, "oracle": new, "ev_cids": ev_cids}
                            if not affects_graph:
                                cached["source_rev"] = current_rev
                                cached["fp"] = fp
                                self._graph_oracle_memo.move_to_end(gkey)
                                oracle = cached["oracle"]
                                oracle.policy = self.policy
                                oracle.adapters = self.adapters
                                return oracle

        oracle = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
        if branch is not None:
            rel_sql = "SELECT * FROM relations WHERE tenant_id = ? AND branch = ? ORDER BY rowid"
            ev_sql = f"SELECT {_GRAPH_EVIDENCE_COLUMNS} FROM evidence WHERE tenant_id = ? AND branch = ? ORDER BY rowid"
            params: tuple[str, ...] = (target, branch)
        else:
            rel_sql = "SELECT * FROM relations WHERE tenant_id = ? ORDER BY rowid"
            ev_sql = f"SELECT {_GRAPH_EVIDENCE_COLUMNS} FROM evidence WHERE tenant_id = ? ORDER BY rowid"
            params = (target,)
        with self._lock:
            source_rev = self._source_revision_unlocked(conn, target)
            fp = (
                conn.total_changes,
                int(conn.execute("PRAGMA data_version").fetchone()[0]),
            )
            rel_rows = conn.execute(rel_sql, params).fetchall()
        for row in rel_rows:
            rel = _relation_from_row(row)
            if isinstance(rel.source_evidence_cids, list):
                rel.source_evidence_cids = intern_cids(rel.source_evidence_cids)
            oracle.relations[rel.id] = rel
        ev_cids_loaded: set[str] = set()
        if has_adapter:
            # An external graph adapter may return sources absent from the
            # native relations; retain its complete scoped custody surface.
            with self._lock:
                ev_rows = conn.execute(ev_sql, params).fetchall()
            for row in ev_rows:
                ev = _evidence_from_row(row)
                oracle.evidence[oracle._evidence_key(ev.tenant_id, ev.branch, ev.cid or "")] = ev
                if ev.cid:
                    ev_cids_loaded.add(ev.cid)
        else:
            self._hydrate_graph_custody(
                conn,
                target,
                oracle,
                {(rel.branch, cid) for rel in oracle.relations.values()
                 for cid in rel.source_evidence_cids},
                set(),
                ev_cids_loaded,
            )
        if memo_enabled:
            with self._lock:
                gkey = (target, branch, has_adapter)
                self._graph_oracle_memo[gkey] = {
                    "oracle": oracle,
                    "source_rev": source_rev,
                    "fp": fp,
                    "ev_cids": ev_cids_loaded,
                }
                self._graph_oracle_memo.move_to_end(gkey)
                while len(self._graph_oracle_memo) > _CANDIDATE_MEMO_SIZE:
                    self._graph_oracle_memo.popitem(last=False)
        return oracle

    def _hydrate_graph_custody(
        self,
        conn: sqlite3.Connection,
        target: str,
        oracle: LocalMemoryEngine,
        pending: set[tuple[str, str]],
        seen: set[tuple[str, str]],
        ev_cids_loaded: set[str],
    ) -> None:
        """Load relation sources and their transitive custody into ``oracle``.

        Native graph traversal reads only relation sources and their transitive
        custody. Do not hydrate unrelated (potentially large) tool transcripts.
        Retain branch identity, erased/retired rows, and malformed lineage for
        the existing fail-closed read gates.
        """
        from mnemosyne.retrieval import derived_source_cids

        pending = set(pending) - seen
        while pending:
            source_branch = next(iter(pending))[0]
            batch = [cid for candidate_branch, cid in pending
                     if candidate_branch == source_branch][:500]
            keys = {(source_branch, cid) for cid in batch}
            pending.difference_update(keys)
            seen.update(keys)
            ev_cids_loaded.update(batch)
            placeholders = ",".join("?" for _ in batch)
            with self._lock:
                rows = conn.execute(
                    f"SELECT {_GRAPH_EVIDENCE_COLUMNS} FROM evidence "
                    "WHERE tenant_id = ? AND branch = ? "
                    f"AND cid IN ({placeholders})",
                    (target, source_branch, *batch),
                ).fetchall()
            for row in rows:
                ev = _evidence_from_row(row)
                oracle.evidence[oracle._evidence_key(ev.tenant_id, ev.branch, ev.cid or "")] = ev
                sources, valid = derived_source_cids(ev)
                if valid:
                    pending.update((ev.branch, cid) for cid in sources
                                   if (ev.branch, cid) not in seen)

    def _packed_embedding_for_template(
        self,
        template: Hit,
        filt: dict[str, Any] | None,
        *,
        oracle: LocalMemoryEngine,
        raw_blobs: dict[str, bytes | None],
        pending: list[tuple[str, str]] | None = None,
    ) -> tuple[bytes | None, bool]:
        """Like :meth:`_packed_embedding_for_hit` without mutating ``template``.

        With ``pending``, an on-read miss is queued there as ``(text, partition)`` for
        one batched :func:`embed_missing` call and ``_PENDING_EMBEDDING`` is returned.
        """
        embedder = self.adapters.embedding
        is_hashing = type(embedder) is HashingEmbeddingProvider
        item_blobs = getattr(oracle, "_item_raw_blobs", None) or {}
        if template.kind == "evidence":
            key = oracle._evidence_key(template.tenant_id, template.branch, template.id)
            ev = oracle.evidence.get(key)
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
                    f64 = embedding_blob_to_f64_bytes(raw_blobs.get(key))
                    if f64 is not None and not (
                        is_hashing
                        and len(f64) != int(embedder.dims) * 8
                        and not ev.metadata.get("media_embedding")
                    ) and stored_vector_in_space(ev.metadata.get("embedding_space"), embedding_space_id(embedder)):
                        return f64, True
        elif template.kind == "assertion":
            blob = item_blobs.get(
                ("assertion", template.tenant_id, template.branch, template.id)
            )
            if blob is not None:
                assertion = oracle.assertions.get(template.id)
                if assertion is None:
                    assertion = oracle.assertions.get(
                        oracle._branch_key(template.tenant_id, template.branch, template.id)
                    )
                if assertion is not None and assertion.status in {"active", "contested"}:
                    decision = may_read_item(
                        item_tenant_id=assertion.tenant_id,
                        sensitivity=int(assertion.sensitivity),
                        access_policy=assertion.access_policy,
                        context=filt,
                        policy_max_sensitivity=self.policy.max_sensitivity,
                        status=assertion.status,
                        erased=False,
                    )
                    if may_use_stored_embedding(
                        decision=decision,
                        sensitivity=int(assertion.sensitivity),
                        access_policy=assertion.access_policy,
                    ):
                        f64 = embedding_blob_to_f64_bytes(blob)
                        if f64 is not None and not (
                            is_hashing and len(f64) != int(embedder.dims) * 8
                        ):
                            return f64, True
        elif template.kind == "preference":
            blob = item_blobs.get(("preference", template.tenant_id, "*", template.id))
            if blob is not None:
                pref = oracle.preferences.get(template.id)
                if (
                    pref is not None
                    and pref.tenant_id == template.tenant_id
                    and pref.status == "active"
                ):
                    decision = may_read_item(
                        item_tenant_id=pref.tenant_id,
                        sensitivity=0,
                        access_policy=pref.access_policy,
                        context=filt,
                        policy_max_sensitivity=self.policy.max_sensitivity,
                        status=pref.status,
                        erased=False,
                    )
                    if may_use_stored_embedding(
                        decision=decision,
                        sensitivity=0,
                        access_policy=pref.access_policy,
                    ):
                        f64 = embedding_blob_to_f64_bytes(blob)
                        if f64 is not None and not (
                            is_hashing and len(f64) != int(embedder.dims) * 8
                        ):
                            return f64, True
        elif template.kind == "observation":
            blob = item_blobs.get(
                ("observation", template.tenant_id, template.branch, template.id)
            )
            if blob is not None:
                obs = oracle.observations.get(
                    (template.tenant_id, template.id, template.branch)
                )
                if obs is not None and str(obs.get("status", "active")) == "active":
                    obs_sens = int(obs.get("sensitivity", 0) or 0)
                    obs_policy = obs.get("access_policy")
                    decision = may_read_item(
                        item_tenant_id=template.tenant_id,
                        sensitivity=obs_sens,
                        access_policy=obs_policy,
                        context=filt,
                        policy_max_sensitivity=self.policy.max_sensitivity,
                        status="active",
                        erased=False,
                    )
                    if may_use_stored_embedding(
                        decision=decision,
                        sensitivity=obs_sens,
                        access_policy=obs_policy,
                    ):
                        f64 = embedding_blob_to_f64_bytes(blob)
                        if f64 is not None and not (
                            is_hashing and len(f64) != int(embedder.dims) * 8
                        ):
                            return f64, True
        elif template.kind == "knowledge_page":
            blob = item_blobs.get(
                ("knowledge_page", template.tenant_id, template.branch, template.id)
            )
            if blob is not None:
                kp = oracle.knowledge_pages.get(
                    (template.tenant_id, template.id, template.branch)
                )
                if kp is not None and str(kp.get("status", "active")) == "active":
                    kp_sens = int(kp.get("sensitivity", 0) or 0)
                    kp_policy = kp.get("access_policy")
                    decision = may_read_item(
                        item_tenant_id=template.tenant_id,
                        sensitivity=kp_sens,
                        access_policy=kp_policy,
                        context=filt,
                        policy_max_sensitivity=self.policy.max_sensitivity,
                        status="active",
                        erased=False,
                    )
                    if may_use_stored_embedding(
                        decision=decision,
                        sensitivity=kp_sens,
                        access_policy=kp_policy,
                    ):
                        f64 = embedding_blob_to_f64_bytes(blob)
                        if f64 is not None and not (
                            is_hashing and len(f64) != int(embedder.dims) * 8
                        ):
                            return f64, True
        partition = str(
            template.metadata.get("embedding_partition") or VECTOR_PARTITION_PUBLIC
        )
        if partition == "none" or not self.adapters.embed_missing_on_read:
            return None, False
        if pending is not None:
            pending.append((template.text, partition))
            return _PENDING_EMBEDDING, False
        if partition != VECTOR_PARTITION_PUBLIC:
            # Private text never enters the provider's shared caches (Postgres parity).
            vec = _embed_text_for_partition(self.adapters.embedding, template.text, partition)
            return (None, False) if vec is None else (array.array("d", vec).tobytes(), False)
        return array.array("d", self._embed_text(template.text)).tobytes(), False

    def _share_packed_rows(
        self,
        oracle: LocalMemoryEngine,
        raw_blobs: dict[str, Any],
        cache_dict: dict[Any, Any] | None,
        chunks: list[Any],
        rows_bytes: bytes,
        step: int,
    ) -> list[memoryview]:
        """Rows of a fresh packed buffer as views, so the buffer is the only copy.

        The returned views are what the cache entry retains (never the chunk objects).
        On the oracle's first such buffer, every raw blob that IS one of its rows
        (raw f64, packed as is) is replaced by its view, freeing the per-row copy; a
        view left over from a previous oracle's buffer is materialized so that buffer
        can go. Views compare equal to the bytes they replace, so patch comparisons hold.
        """
        whole = memoryview(rows_bytes)
        views = [whole[pos * step : (pos + 1) * step] for pos in range(len(chunks))]
        with self._lock:
            if cache_dict is None or any(
                other[0] == "packed" and other[5] is not None for other in cache_dict.values()
            ):
                return views
            owner = {id(chunk): pos for pos, chunk in enumerate(chunks)}
            for store in (raw_blobs, getattr(oracle, "_item_raw_blobs", None) or {}):
                for key, blob in store.items():
                    pos = owner.get(id(blob)) if blob is not None else None
                    if pos is not None:
                        store[key] = views[pos]
                    elif isinstance(blob, memoryview):
                        store[key] = blob.tobytes()
        return views

    def _packed_embedding_for_hit(
        self,
        hit: Hit,
        filt: dict[str, Any] | None,
        dims: int,
        *,
        oracle: LocalMemoryEngine,
        raw_blobs: dict[str, bytes | None],
    ) -> bytes | None:
        chunk, stored_used = self._packed_embedding_for_template(
            hit, filt, oracle=oracle, raw_blobs=raw_blobs
        )
        if chunk is not None:
            hit.metadata["stored_embedding_used"] = stored_used
        return chunk

    @staticmethod
    def _apply_dense_channel(hit: Hit, score: float) -> None:
        hit.score = score
        stored_raw = bool(hit.metadata.get("stored_embedding_used"))
        base = (
            "dense_media"
            if stored_raw and hit.metadata.get("stored_media_embedding")
            else "dense_hash"
        )
        hit.channel = scored_channel_for_hit(kind=hit.kind, base_channel=base)

    def _fts_candidate_cids(
        self, conn: sqlite3.Connection, tenant_id: str, branch: str, tokens: list[str]
    ) -> set[str]:
        """FTS5 MATCH recall set: evidence cids whose content matches ANY query
        token (OR-of-quoted-terms). Prefilter only — never ranking."""
        return self._fts_candidate_cids_clauses(
            conn, tenant_id, branch, [f'"{token}"' for token in tokens]
        )

    def _fts_candidate_cids_clauses(
        self,
        conn: sqlite3.Connection,
        tenant_id: str,
        branch: str,
        clauses: list[str],
    ) -> set[str]:
        if not clauses:
            return set()
        match_query = " OR ".join(clauses)
        with self._lock:
            rows = conn.execute(
                "SELECT cid FROM evidence_fts "
                "WHERE evidence_fts MATCH ? AND tenant_id = ? AND branch = ?",
                (match_query, tenant_id, branch),
            ).fetchall()
        return {row[0] for row in rows}

    def vector_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]:
        """Dense scan over the PACKED-BLOB seam (spec §8 Phase-1 exit item).

        Scores memoized ``_candidate_templates`` directly and clones only the
        kept top-``k`` hits. Only candidates with non-null embeddings are
        packed into the contiguous buffer for ``dense_scan_packed`` (and the
        packed buffer is cached on the oracle so repeated queries allocate zero
        bytes). Guard: heterogeneous BLOB widths fall back to list
        ``dense_scan`` (still byte-parity). Channels: dense_hash / dense_media."""
        if not self.adapters.reuse_stored_embeddings:
            # The sparse text scorer uses the same authorized candidate set as
            # the packed scanner and needs no unpacking of legacy vector blobs.
            return self._scan_oracle(filt).vector_search(query, k, filt)
        query_vec = embed_query(self.adapters.embedding, query)
        dims = len(query_vec)
        oracle, raw_blobs = self._scan_oracle(filt, with_blobs=True)
        templates = oracle._candidate_templates(filt)
        finish = getattr(templates, "finish", None)
        hits: list[Hit] = []
        # (passage id, cosine) of every scored row: the query's background, as Local measures it.
        background: list[tuple[str, float]] = []
        if (
            text_kernels.NATIVE is None
            and self.adapters.embed_missing_on_read
            and type(self.adapters.embedding) is HashingEmbeddingProvider
        ):
            self._ensure_oracle_embeddings_unpacked(oracle, raw_blobs)
            sparse = SparseCosine(query_vec)
            scored_sparse: list[tuple[float, int, bool]] = []
            for idx, template in enumerate(templates):
                stored_vec = oracle._stored_embedding_value(template, filt)
                if stored_vec is None and str(
                    template.metadata.get("embedding_partition") or VECTOR_PARTITION_PUBLIC
                ) == "none":
                    continue
                score = (
                    cosine(query_vec, stored_vec)
                    if stored_vec is not None
                    else sparse.hashing(template.text, int(self.adapters.embedding.dims))
                )
                if score > 0:
                    scored_sparse.append((score, idx, stored_vec is not None))
            scored_sparse.sort(key=lambda item: item[0], reverse=True)
            for score, idx, stored_used in scored_sparse[: max(0, k)]:
                template = templates[idx]
                hit = _clone_candidate_hit(template)
                if finish is not None:
                    hit = finish(hit, template)
                hit.metadata["stored_embedding_used"] = stored_used
                self._apply_dense_channel(hit, score)
                hits.append(hit)
            hits = self._with_dense_segments(oracle, query_vec, hits, filt, templates)
            return self._mark_retrieved_text_as_data(
                sorted(hits, key=lambda item: item.score, reverse=True)[:k]
            )

        if text_kernels.NATIVE is not None:
            cache_dict = getattr(oracle, "_packed_dense_cache", None)
            embed_on_read = bool(self.adapters.embed_missing_on_read)
            cache_key = (
                id(templates),
                dims,
                embed_on_read,
                id(self.adapters.embedding) if embed_on_read else 0,
                _candidate_context_key(filt),
            )
            packed_entry = None
            if cache_dict is not None and _candidate_memo_enabled():
                with self._lock:
                    packed_entry = cache_dict.get(cache_key)
            if packed_entry is None:
                active_indices: list[int] = []
                active_chunks: list[bytes] = []
                active_stored: list[bool] = []
                heterogeneous = False
                expected_bytes = dims * 8
                pending: list[tuple[str, str]] = []
                for idx, template in enumerate(templates):
                    chunk, stored_used = self._packed_embedding_for_template(
                        template, filt, oracle=oracle, raw_blobs=raw_blobs, pending=pending
                    )
                    if chunk is None:
                        continue
                    if chunk is not _PENDING_EMBEDDING and len(chunk) != expected_bytes:
                        heterogeneous = True
                        break
                    active_indices.append(idx)
                    active_chunks.append(chunk)
                    active_stored.append(stored_used)
                if pending and not heterogeneous:
                    # Every on-read miss of this query in one provider batch, in template order.
                    embedded = iter(embed_missing(self.adapters.embedding, pending))
                    kept = []
                    for idx, chunk, stored_used in zip(active_indices, active_chunks, active_stored):
                        if chunk is _PENDING_EMBEDDING:
                            vec = next(embedded)
                            if vec is None:
                                continue
                            chunk = array.array("d", vec).tobytes()
                            if len(chunk) != expected_bytes:
                                heterogeneous = True
                                break
                        kept.append((idx, chunk, stored_used))
                    active_indices = [idx for idx, _, _ in kept]
                    active_chunks = [chunk for _, chunk, _ in kept]
                    active_stored = [stored_used for _, _, stored_used in kept]
                if heterogeneous:
                    packed_entry = ("heterogeneous",)
                else:
                    # Filter variants that read the same rows (session, agent, ...)
                    # share one buffer instead of another N x dims x 8 copy. Only
                    # stored chunks are retained: they are raw_blobs' own objects.
                    shared = None
                    if cache_dict is not None and _candidate_memo_enabled():
                        with self._lock:
                            shared = next(
                                (
                                    other
                                    for other in cache_dict.values()
                                    if other[0] == "packed"
                                    and other[5] is not None
                                    and other[5] == active_chunks
                                ),
                                None,
                            )
                    if shared is not None:
                        rows_bytes, row_mask = shared[3], shared[4]
                    else:
                        rows_bytes = b"".join(active_chunks)
                        row_mask = b"\x01" * len(active_chunks)
                        if all(active_stored):
                            active_chunks = self._share_packed_rows(
                                oracle, raw_blobs, cache_dict, active_chunks, rows_bytes, expected_bytes
                            )
                    packed_entry = (
                        "packed",
                        active_indices,
                        active_stored,
                        rows_bytes,
                        row_mask,
                        active_chunks if all(active_stored) else None,
                    )
                if cache_dict is not None and _candidate_memo_enabled():
                    with self._lock:
                        cache_dict[cache_key] = packed_entry
                        if len(cache_dict) > 8:
                            cache_dict.pop(next(iter(cache_dict)))

            if packed_entry[0] == "heterogeneous":
                self._ensure_oracle_embeddings_unpacked(oracle, raw_blobs)
                candidates = oracle._candidate_hits(filt)
                vectors = oracle._embeddings_for_hits(candidates, filt)
                scores = text_kernels.NATIVE.dense_scan(query_vec, vectors)
                for hit, hit_vec, score in zip(
                    candidates, vectors, scores, strict=True
                ):
                    if hit_vec is None:
                        continue
                    if hit.kind == "evidence":
                        background.append((hit.id, score))
                    if score > 0:
                        self._apply_dense_channel(hit, score)
                        hits.append(hit)
            else:
                _, active_indices, active_stored, rows_bytes, row_mask, _chunks = packed_entry
                if active_indices:
                    query_bytes = array.array("d", query_vec).tobytes()
                    scores = text_kernels.NATIVE.dense_scan_packed(
                        query_bytes, rows_bytes, dims, row_mask
                    )
                    if not is_hashing_embedding_provider(self.adapters.embedding):
                        background.extend(
                            (templates[active_indices[pos]].id, score) for pos, score in enumerate(scores)
                            if templates[active_indices[pos]].kind == "evidence"
                        )
                    scored_rows = [
                        (score, active_indices[pos], active_stored[pos])
                        for pos, score in enumerate(scores)
                        if score > 0
                    ]
                    scored_rows.sort(key=lambda item: item[0], reverse=True)
                    for score, idx, stored_used in scored_rows[: max(0, k)]:
                        template = templates[idx]
                        hit = _clone_candidate_hit(template)
                        if finish is not None:
                            hit = finish(hit, template)
                        hit.metadata["stored_embedding_used"] = stored_used
                        self._apply_dense_channel(hit, score)
                        hits.append(hit)
        else:
            self._ensure_oracle_embeddings_unpacked(oracle, raw_blobs)
            candidates = oracle._candidate_hits(filt)
            for hit, hit_vec in zip(candidates, oracle._embeddings_for_hits(candidates, filt)):
                if hit_vec is None:
                    continue
                score = cosine(query_vec, hit_vec)
                if hit.kind == "evidence":
                    background.append((hit.id, score))
                if score > 0:
                    self._apply_dense_channel(hit, score)
                    hits.append(hit)
        hits = self._with_dense_segments(oracle, query_vec, hits, filt, templates)
        if not self.adapters.embed_missing_on_read:
            from .dense_projection import expand_source_vectors

            hits = self._dedup_expanded_hits(
                expand_source_vectors(
                    self, query, hits, templates, k, filt, oracle=oracle
                )
            )
        kept = sorted(hits, key=lambda item: item.score, reverse=True)[:k]
        if not is_hashing_embedding_provider(self.adapters.embedding):
            bg = dense_background(background)
            for hit in kept:
                hit.metadata.update(bg)
        return self._mark_retrieved_text_as_data(kept)

    def _with_dense_segments(
        self,
        oracle: LocalMemoryEngine,
        query_vec: list[float],
        hits: list[Hit],
        filt: dict[str, Any],
        templates: Sequence[Hit],
    ) -> list[Hit]:
        tenant_id = str(filt.get("tenant_id") or "")
        if not tenant_id:
            return hits
        segments = self._segment_vector_map(tenant_id, str(filt.get("branch") or "main"))
        return oracle._merge_dense_segments(query_vec, hits, filt, segments, templates)

    def passage_candidates(self, filt: dict[str, Any]) -> list[Hit]:
        """Every source passage ``filt`` may read, as memoized read-only rows - clone to change."""
        scoped = {**filt, "query_mode": "passages"}
        return self._scan_oracle(scoped).passage_candidates(scoped)

    def _get_projection_for_adapter(
        self,
        tenant_id: str,
        branch: str,
        kind: str,
        item_id: str,
    ) -> Assertion | Preference | None:
        conn = self._connect(tenant_id)
        with self._lock:
            if kind == "assertion":
                row = conn.execute(
                    "SELECT * FROM assertions WHERE tenant_id = ? AND branch = ? AND id = ?",
                    (tenant_id, branch, item_id),
                ).fetchone()
                return _assertion_from_row(row) if row is not None else None
            if kind == "preference":
                row = conn.execute(
                    "SELECT record FROM preferences WHERE tenant_id = ? AND id = ?",
                    (tenant_id, item_id),
                ).fetchone()
                return (
                    Preference.from_dict(json.loads(row["record"]))
                    if row is not None
                    else None
                )
        return None

    def lexical_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]:
        """FTS5-prefiltered lexical scan (spec §4.2).

        The adapter branch is honoured first (mirrors Local). Fallback: the FTS5
        MATCH is candidate RECALL ONLY — it never ranks. When every query token
        is :func:`fts_safe_query`-safe the evidence candidates are narrowed to
        the FTS MATCH set (a proven superset of the rows the shared
        ``lexical_score`` would score > 0); otherwise the engine full-scans (the
        unicode61 tokenizer-mismatch guard). Either way the shared
        ``lexical_score`` rescore over the surviving candidates is the SOLE
        ranking authority, so results byte-match Local's full-scan. Assertions
        and preferences are always rescored (never FTS-narrowed — the index
        covers evidence content only). Clones only the kept top-``k`` hits.
        Channel: lexical."""
        tenant_id = str(filt.get("tenant_id") or "")
        branch = str(filt.get("branch") or "main")
        if self.adapters.lexical_retriever is not None:
            hits = self.adapters.lexical_retriever.search(
                query, tenant_id=tenant_id, branch=branch, k=k, filt=filt
            )
            hits = validate_adapter_hit_scope(
                hits, tenant_id=tenant_id, branch=branch, k=k, adapter_name="lexical"
            )
            hits = filter_derived_adapter_hits(self, hits, filt)
            return self._mark_retrieved_text_as_data(hits)
        if filt.get("query_mode") == "passages":
            from mnemosyne.passages import rank_passages

            return self._mark_retrieved_text_as_data(
                [
                    _clone_candidate_hit(hit)
                    for hit in rank_passages(self, query, self.passage_candidates(filt), k)
                ]
            )
        oracle = self._scan_oracle(filt)
        templates = oracle._candidate_templates(filt)
        finish = getattr(templates, "finish", None)
        allowed_evidence_cids: set[str] | None = None
        include_operational = bool(filt.get("include_operational", False))
        ev_count = sum(1 for template in templates if template.kind == "evidence")
        tokens = tokenize(query)
        if (
            not include_operational
            and ev_count > _FTS5_BYPASS_THRESHOLD
            and tenant_id
            and tokens
            and fts_safe_query(tokens)
        ):
            clauses = text_kernels.bm25_fts_match_clauses(query)
            if clauses:
                conn = self._connect(tenant_id)
                # Past about a third of rows matched, the prefilter's per-match
                # content fetch costs more than the full scan it narrows.
                limit = ev_count // 3
                with self._lock:
                    dense = conn.execute(
                        "SELECT count(*) FROM (SELECT 1 FROM evidence_fts "
                        "WHERE evidence_fts MATCH ? LIMIT ?)",
                        (" OR ".join(clauses), limit + 1),
                    ).fetchone()[0] > limit
                if not dense:
                    allowed_evidence_cids = self._fts_candidate_cids_clauses(
                        conn, tenant_id, branch, clauses
                    )
        stats_cache = getattr(oracle, "_bm25_stats_cache", None)
        if allowed_evidence_cids is None:
            scored_templates = templates
            scores = text_kernels.bm25_lexical_scan(
                query,
                [lexical_index_text_for_hit(template) for template in templates],
                stats_cache=stats_cache,
            )
        else:
            scored_templates = [
                template
                for template in templates
                if not (
                    template.kind == "evidence"
                    and template.id not in allowed_evidence_cids
                    # unicode61 and the app tokenizer only agree on ASCII rows
                    and template.text.isascii()
                )
            ]
            avgdl_cache = getattr(oracle, "_bm25_avgdl_cache", None)
            avg_dl = avgdl_cache.get(id(templates)) if avgdl_cache is not None else None
            if avg_dl is None:
                avg_dl = text_kernels.bm25_corpus_avg_doc_len(
                    [lexical_index_text_for_hit(template) for template in templates],
                    stats_cache=stats_cache,
                )
                if avgdl_cache is not None:
                    avgdl_cache[id(templates)] = avg_dl
            scores = text_kernels.bm25_lexical_scan(
                query,
                [lexical_index_text_for_hit(template) for template in scored_templates],
                corpus_size=len(templates),
                avg_doc_len=avg_dl,
                stats_cache=stats_cache,
            )
        scored_pairs: list[tuple[float, Hit]] = [
            (score, template)
            for template, score in zip(scored_templates, scores, strict=True)
            if score > 0
        ]
        scored_pairs.sort(key=lambda item: item[0], reverse=True)
        hits: list[Hit] = []
        for score, template in scored_pairs[: max(0, k)]:
            hit = _clone_candidate_hit(template)
            if finish is not None:
                hit = finish(hit, template)
            hit.score = score
            hit.channel = scored_channel_for_hit(kind=hit.kind, base_channel="lexical")
            hits.append(hit)
        return self._mark_retrieved_text_as_data(hits)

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
        """Live personalized-PageRank over the relations graph (spec §4.2).

        Delegated to LocalMemoryEngine's exact ``graph_ppr`` body over a
        graph-scope oracle hydrated from SQL (relations + the evidence their
        security lookups read). Seed lowercasing, the bitemporal validity window
        (``_valid_at``), ``_relation_hit_security`` + ``may_read_item`` gating,
        the graph adapter branch, ``ppr_power_iteration``, direct-seed-first Hit
        construction, and ``_mark_retrieved_text_as_data`` are thereby reused
        verbatim — byte-identical to the oracle.

        ``use_cache=True`` (Task 8): when a materialized cached-PPR payload for
        this (branch, seed-set, as-of) exists AND its relations+custody watermark
        still matches AND it holds >= k hits AND the context is the default
        reader, that payload is served (each hit re-tagged
        ``metadata['graph_signal_cached'] = True`` — GraphSignalCache-compatible;
        the hit ``channel`` is unchanged so results are signature-identical to a
        live traversal). Any miss/staleness/elevated-context falls THROUGH to the
        live path, so ``use_cache=False`` and an unpopulated/stale cache are both
        byte-identical to the pre-Task-8 oracle behaviour."""
        if use_cache:
            cached = self._read_ppr_cache(
                seeds, k, as_of=as_of, tenant_id=tenant_id, branch=branch, filt=filt
            )
            if cached is not None:
                return cached
        return self._compute_graph_ppr(
            seeds, k, as_of=as_of, tenant_id=tenant_id, branch=branch, filt=filt
        )

    def _compute_graph_ppr(
        self,
        seeds: list[str],
        k: int,
        *,
        as_of: datetime | None = None,
        tenant_id: str | None = None,
        branch: str | None = None,
        filt: dict[str, Any] | None = None,
    ) -> list[Hit]:
        """Live traversal (the pre-Task-8 ``graph_ppr`` body). A distinct method
        so ``refresh_graph_ppr_cache`` and the TOCTOU tests can hook the compute
        step between the pre-rebuild fingerprint capture and the payload write."""
        oracle = self._graph_oracle(tenant_id, branch, filt)
        return oracle.graph_ppr(
            seeds,
            k,
            as_of=as_of,
            tenant_id=tenant_id,
            branch=branch,
            use_cache=False,
            filt=filt,
        )

    # --- Task 8: embedding cache (A1) ----------------------------------------
    #
    # The ``embedding_cache`` table is no longer written: nothing read it back,
    # so it was a second copy of every evidence embedding. The purge paths stay
    # so rows already in existing stores are still erased on forget/restrict.

    def _embedding_cache_admits(
        self,
        *,
        sensitivity: int,
        access_policy: Any,
        erased: bool = False,
        status: str = "active",
    ) -> bool:
        """Admission predicate (spec §4.2 A1). Never admits a ``none`` partition
        (S4 / ``embed_ok:false`` / ``restricted`` / ``hold`` / unknown-policy /
        erased). S3 is admitted only under the sensitive-embedding deployment
        flag, which does not exist → S3 fails closed. S0–S2 with a usable
        partition are admitted (their cid is already subject-salted for S2)."""
        partition = vector_partition_for_item(
            sensitivity=int(sensitivity),
            access_policy=access_policy,
            status=status,
            erased=erased,
        )
        if partition == VECTOR_PARTITION_NONE:
            return False
        if int(sensitivity) >= 3:
            return _SENSITIVE_EMBEDDING_CACHE_ENABLED
        return True

    @staticmethod
    def _purge_embedding_cache_row(
        conn: sqlite3.Connection, tenant_id: str, cache_key: str
    ) -> int:
        cur = conn.execute(
            "DELETE FROM embedding_cache WHERE tenant_id = ? AND cache_key = ?",
            (tenant_id, str(cache_key)),
        )
        return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    def stored_embedding_dims(self) -> int | None:
        """Most common width of the newest stored text vectors across every tenant
        file (media vectors excluded); None when none are stored."""
        widths: dict[int, int] = {}
        for path in self._iter_tenant_db_paths():
            conn, owned = self._borrow_conn(path)
            try:
                # The newest vectors show the writer's width; a full scan cost ~200 ms per open at 20k rows.
                for dims, count in conn.execute(
                    # Opt-in f32 blobs carry an 8-byte tag and 4 bytes per value.
                    "SELECT dims, COUNT(*) FROM (SELECT CASE WHEN substr(embedding, 1, 8) = X'4D4E454D46333200' "
                    "THEN (length(embedding) - 8) / 4 WHEN substr(embedding, 1, 8) = X'4D4E454D46313600' "
                    "THEN (length(embedding) - 8) / 2 ELSE length(embedding) / 8 END AS dims FROM evidence "
                    "WHERE embedding IS NOT NULL AND json_extract(metadata, '$.media_embedding') IS NULL "
                    "ORDER BY rowid DESC LIMIT 256) GROUP BY 1"
                ):
                    widths[dims] = widths.get(dims, 0) + count
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc):
                    raise
                # A queue-only file holds no evidence vectors.
            finally:
                if owned:
                    conn.close()
        return max(widths, key=widths.__getitem__) if widths else None

    def purge_embedding_cache(self, tenant_id: str, cid: str) -> int:
        """Purge every cached vector for ``cid`` (all model_ids). Exposed for the
        Task-9 ``forget`` wiring and invoked internally by the restriction/hold
        privacy paths. Removes the row entirely so no cid-recoverable trace of
        the erased content survives in the cache (privacy class 13)."""
        with self._lock:
            conn = self._connect(tenant_id)
            with conn:
                removed = self._purge_embedding_cache_row(conn, tenant_id, cid)
        return removed

    # --- Task 8: cached-PPR projection + projection registry -----------------

    def _relations_fingerprint(self, tenant_id: str, branch: str) -> str:
        """Relations+source-custody watermark for (tenant, branch): a stable hash
        over relation rows AND the custody (trust/sensitivity/metadata/erased/
        access_policy/presence) of their source evidence. Adding/removing/editing
        a relation OR changing a source's custody (quarantine, erasure, backfill)
        changes the digest, so a dependent cached-PPR payload self-invalidates on
        the next read. Timestamps are hashed verbatim (never compared lexically —
        the DATETIME HAZARD does not apply to equality)."""
        conn = self._connect(tenant_id)
        branch_key = str(branch or "main")
        with self._lock:
            rel_rows = conn.execute(
                "SELECT id, source, predicate, target, confidence, valid_from, valid_to, "
                "source_evidence_cids, access_policy FROM relations "
                "WHERE tenant_id = ? AND branch = ? ORDER BY id",
                (tenant_id, branch_key),
            ).fetchall()
            rel_payload: list[tuple[sqlite3.Row, list[str]]] = []
            wanted: set[str] = set()
            for row in rel_rows:
                source_cids = [
                    str(c) for c in json.loads(row["source_evidence_cids"] or "[]") if c
                ]
                wanted.update(source_cids)
                rel_payload.append((row, source_cids))
            custody: dict[str, sqlite3.Row] = {}
            if wanted:
                ordered = sorted(wanted)
                placeholders = ",".join("?" for _ in ordered)
                ev_rows = conn.execute(
                    "SELECT cid, trust_tier, sensitivity, metadata, erased, retired_at, "
                    "user_id, document_segment_id, source_type, actor, access_policy "
                    f"FROM evidence WHERE tenant_id = ? AND branch = ? AND cid IN ({placeholders})",
                    (tenant_id, branch_key, *ordered),
                ).fetchall()
                custody = {row["cid"]: row for row in ev_rows}
        payload = [
            {
                "id": row["id"],
                "source": row["source"],
                "predicate": row["predicate"],
                "target": row["target"],
                "confidence": float(row["confidence"]),
                "valid_from": row["valid_from"],
                "valid_to": row["valid_to"],
                "source_evidence_cids": list(source_cids),
                "access_policy": json.loads(row["access_policy"] or "{}"),
                "source_evidence_custody": [
                    {
                        "cid": cid,
                        "present": cid in custody,
                        "trust_tier": int(custody[cid]["trust_tier"])
                        if cid in custody
                        else None,
                        "sensitivity": int(custody[cid]["sensitivity"])
                        if cid in custody
                        else None,
                        "metadata": json.loads(custody[cid]["metadata"] or "{}")
                        if cid in custody
                        else None,
                        "erased": bool(custody[cid]["erased"])
                        if cid in custody
                        else None,
                        "retired_at": custody[cid]["retired_at"]
                        if cid in custody
                        else None,
                        "user_id": custody[cid]["user_id"] if cid in custody else None,
                        "document_segment_id": custody[cid]["document_segment_id"]
                        if cid in custody
                        else None,
                        "source_type": str(custody[cid]["source_type"])
                        if cid in custody
                        else None,
                        "actor": str(custody[cid]["actor"]) if cid in custody else None,
                        "access_policy": json.loads(
                            custody[cid]["access_policy"] or "{}"
                        )
                        if cid in custody
                        else None,
                    }
                    for cid in source_cids
                ],
            }
            for row, source_cids in rel_payload
        ]
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        return hashlib.sha256(encoded).hexdigest()

    def _relations_fingerprint_all(self, tenant_id: str) -> str:
        """Tenant-wide relations watermark (all branches) for the registered
        ``cached-ppr`` ProjectionSpec fingerprint."""
        conn = self._connect(tenant_id)
        with self._lock:
            rows = conn.execute(
                "SELECT branch, id, source, predicate, target, confidence, valid_from, valid_to, "
                "source_evidence_cids, access_policy FROM relations WHERE tenant_id = ? ORDER BY branch, id",
                (tenant_id,),
            ).fetchall()
        encoded = json.dumps(
            [list(row) for row in rows], sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _is_default_reader_context(self, filt: dict[str, Any] | None) -> bool:
        """Whether ``filt`` is the default reader visibility the cache was
        materialized under. Any elevation (quarantine, raised trust/sensitivity,
        non-reader role, extra context keys) bypasses the cache and goes live, so
        the cache can never leak elevated-visibility hits to a plain reader."""
        ctx = dict(filt or {})
        if bool(ctx.get("include_quarantined", False)):
            return False
        default_max_trust = int(self.policy.max_trust_tier)
        if "max_trust_tier" in ctx or "min_trust_tier" in ctx:
            max_trust = int(
                ctx.get("max_trust_tier", ctx.get("min_trust_tier", default_max_trust))
            )
            if max_trust != default_max_trust:
                return False
        role = str(ctx.get("role") or ctx.get("mnemosyne_role") or "reader").lower()
        if role != "reader":
            return False
        default_reader_sensitivity = effective_max_sensitivity(
            {"role": "reader"}, self.policy.max_sensitivity
        )
        if (
            effective_max_sensitivity(ctx, self.policy.max_sensitivity)
            != default_reader_sensitivity
        ):
            return False
        if set(ctx) - {"tenant_id", "tenant", "branch", "role", "mnemosyne_role"}:
            return False
        return True

    @staticmethod
    def _store_ppr_cache(
        conn: sqlite3.Connection,
        tenant_id: str,
        branch: str,
        seed_hash: str,
        as_of_key: str,
        fingerprint: str,
        depth: int,
        seeds: list[str],
        hits: list[Hit],
    ) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO graph_ppr_cache "
            "(tenant_id, branch, seed_hash, as_of_key, relation_fingerprint, cache_depth, seeds, hits, refreshed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                tenant_id,
                branch,
                seed_hash,
                as_of_key,
                fingerprint,
                int(depth),
                json.dumps(list(seeds), separators=(",", ":")),
                json.dumps([hit.to_dict() for hit in hits], separators=(",", ":")),
                dt_to_json(utc_now()),
            ),
        )

    def _read_ppr_cache(
        self,
        seeds: list[str],
        k: int,
        *,
        as_of: datetime | None,
        tenant_id: str | None,
        branch: str | None,
        filt: dict[str, Any] | None = None,
    ) -> list[Hit] | None:
        """Serve a materialized cached-PPR payload iff the seed-set/as-of key
        exists, the relations+custody watermark still matches, the payload holds
        >= k hits, and the context is the default reader. Each served hit is
        re-tagged ``metadata['graph_signal_cached'] = True`` (channel unchanged →
        signature-identical to a live traversal). Any failure returns ``None`` so
        the caller falls through to the live path (byte-parity preserved)."""
        seed_set = {str(seed).lower() for seed in seeds}
        if not seed_set or not tenant_id:
            return None
        if not self._is_default_reader_context(filt):
            return None
        branch_key = str(branch or "main")
        moment = as_of or utc_now()
        moment = moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)
        seed_hash = _graph_ppr_seed_hash(seed_set)
        as_of_key = _graph_ppr_as_of_key(as_of, moment)
        fingerprint = self._relations_fingerprint(tenant_id, branch_key)
        conn = self._connect(tenant_id)
        with self._lock:
            row = conn.execute(
                "SELECT relation_fingerprint, cache_depth, hits FROM graph_ppr_cache "
                "WHERE tenant_id = ? AND branch = ? AND seed_hash = ? AND as_of_key = ?",
                (tenant_id, branch_key, seed_hash, as_of_key),
            ).fetchone()
        if row is None or row["relation_fingerprint"] != fingerprint:
            return None
        stored = json.loads(row["hits"] or "[]")
        if int(row["cache_depth"] or 0) < k or len(stored) < k:
            return None
        hits: list[Hit] = []
        for item in stored[:k]:
            data = dict(item)
            metadata = dict(data.get("metadata") or {})
            metadata["graph_signal_cached"] = True
            data["metadata"] = metadata
            hits.append(Hit(**data))
        return hits

    def refresh_graph_ppr_cache(
        self,
        seeds: list[str],
        k: int,
        as_of: datetime | None = None,
        tenant_id: str | None = None,
        branch: str = "main",
    ) -> dict[str, Any]:
        """Materialize the cached-PPR payload for this (seed-set, as-of), mirroring
        PostgresEngine.refresh_graph_ppr_cache. The relations+custody watermark is
        captured BEFORE the live recompute (TOCTOU handoff, Phase-0 T9 review): if
        relations mutate during the compute, the stored fingerprint is the
        pre-mutation snapshot, so the next read recomputes rather than serving a
        payload that never reflected a consistent graph."""
        seed_set = {str(seed).lower() for seed in seeds}
        if not seed_set or not tenant_id:
            return {
                "refreshed": False,
                "reason": "missing_seed_or_tenant",
                "hit_count": 0,
            }
        tenant_id = str(tenant_id)
        branch_key = str(branch or "main")
        moment = as_of or utc_now()
        moment = moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)
        seed_hash = _graph_ppr_seed_hash(seed_set)
        as_of_key = _graph_ppr_as_of_key(as_of, moment)
        with self._lock:
            fingerprint = self._relations_fingerprint(
                tenant_id, branch_key
            )  # BEFORE compute (TOCTOU)
            hits = self._compute_graph_ppr(
                seeds, k, as_of=as_of, tenant_id=tenant_id, branch=branch_key
            )
            conn = self._connect(tenant_id)
            with conn:
                self._store_ppr_cache(
                    conn,
                    tenant_id,
                    branch_key,
                    seed_hash,
                    as_of_key,
                    fingerprint,
                    k,
                    sorted(seed_set),
                    hits,
                )
        return {
            "refreshed": True,
            "hit_count": len(hits),
            "seed_hash": seed_hash,
            "as_of_key": as_of_key,
            "relation_fingerprint": fingerprint,
        }

    def _rebuild_cached_ppr(self, tenant_id: str) -> None:
        """ProjectionRegistry rebuild for ``cached-ppr``: re-materialize every
        stored ``live`` payload against the current graph (as-of-pinned payloads
        are left for their own refresh — the original moment isn't recoverable
        from the key alone)."""
        conn = self._connect(tenant_id)
        with self._lock:
            rows = conn.execute(
                "SELECT branch, seeds, cache_depth FROM graph_ppr_cache "
                "WHERE tenant_id = ? AND as_of_key = 'live'",
                (tenant_id,),
            ).fetchall()
        for row in rows:
            seeds = json.loads(row["seeds"] or "[]")
            self.refresh_graph_ppr_cache(
                seeds,
                int(row["cache_depth"] or 0),
                tenant_id=tenant_id,
                branch=row["branch"],
            )

    def _evidence_fts_fingerprint(self, tenant_id: str) -> str:
        conn = self._connect(tenant_id)
        with self._lock:
            rows = conn.execute(
                "SELECT branch, cid, content, erased, temporal_anchors FROM evidence "
                f"WHERE tenant_id = ? AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL} "
                "ORDER BY branch, cid",
                (tenant_id,),
            ).fetchall()
        encoded = json.dumps(
            [
                [row["branch"], row["cid"], row["content"], row["erased"], row["temporal_anchors"]]
                for row in rows
            ],
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _rebuild_evidence_fts(self, tenant_id: str) -> None:
        """Re-derive the FTS5 candidate-recall index from non-operational evidence rows (the
        triggers keep it in lockstep in steady state; this is the disaster/first-
        run rebuild path the ProjectionRegistry drives on a fingerprint miss)."""
        conn = self._connect(tenant_id)
        with self._lock, conn:
            conn.execute("DELETE FROM evidence_fts")
            conn.execute(
                "INSERT INTO evidence_fts(rowid, cid, tenant_id, branch, content) "
                "SELECT rowid, cid, tenant_id, branch, "
                "CASE "
                "WHEN content != '' AND temporal_anchors != '' "
                "THEN content || char(10) || temporal_anchors "
                "ELSE content "
                "END "
                "FROM evidence "
                f"WHERE tenant_id = ? AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL} AND erased = 0",
                (tenant_id,),
            )

    def _evidence_vec0_fingerprint(
        self, tenant_id: str
    ) -> str:  # pragma: no cover - needs sqlite-vec
        conn = self._connect(tenant_id)
        with self._lock:
            rows = conn.execute(
                "SELECT branch, cid FROM evidence WHERE tenant_id = ? AND embedding IS NOT NULL ORDER BY branch, cid",
                (tenant_id,),
            ).fetchall()
        encoded = json.dumps(
            [[row["branch"], row["cid"]] for row in rows],
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _rebuild_evidence_vec0(
        self, tenant_id: str
    ) -> None:  # pragma: no cover - needs sqlite-vec
        """OPTIONAL dense candidate index (vec0). Only registered/run when
        ``sqlite_vec_available()``; the DEFAULT dense channel is always the
        packed-BLOB kernel exact scan, so this is a pure approximate-recall
        optimization behind the projection registry."""
        import sqlite_vec  # type: ignore[import-not-found]

        conn = self._connect(tenant_id)
        with self._lock, conn:
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            probe = conn.execute(
                "SELECT embedding FROM evidence WHERE tenant_id = ? AND embedding IS NOT NULL LIMIT 1",
                (tenant_id,),
            ).fetchone()
            if probe is None:
                return
            dims = len(unpack_embedding(probe["embedding"]) or [])
            if dims <= 0:
                return
            conn.execute(
                f"CREATE VIRTUAL TABLE IF NOT EXISTS evidence_vec0 USING vec0(cid TEXT, embedding float[{dims}])"
            )
            conn.execute("DELETE FROM evidence_vec0")
            for row in conn.execute(
                "SELECT cid, embedding FROM evidence WHERE tenant_id = ? AND embedding IS NOT NULL",
                (tenant_id,),
            ).fetchall():
                vector = unpack_embedding(row["embedding"]) or []
                if len(vector) == dims:
                    conn.execute(
                        "INSERT INTO evidence_vec0(cid, embedding) VALUES (?, ?)",
                        (row["cid"], json.dumps(vector)),
                    )

    def _projection_registry(self, tenant_id: str) -> ProjectionRegistry:
        """Per-tenant ProjectionRegistry (state in ``<tenant>.proj/projections.json``)
        registering the rebuildable projections: cached-ppr, evidence-fts, and —
        only when ``sqlite_vec_available()`` — the optional evidence-vec0 index."""
        key = str(tenant_id)
        self._connect(key)  # validate ownership before opening projection state
        registry = self._registries.get(key)
        if registry is not None:
            return registry
        state_dir = self.root_dir / safe_tenant_filename(key, ".proj")
        registry = ProjectionRegistry(state_dir)
        registry.register(
            ProjectionSpec(
                name="cached-ppr",
                version=1,
                fingerprint=lambda t=key: self._relations_fingerprint_all(t),
                rebuild=lambda t=key: self._rebuild_cached_ppr(t),
            )
        )
        registry.register(
            ProjectionSpec(
                name="evidence-fts",
                version=2,
                fingerprint=lambda t=key: self._evidence_fts_fingerprint(t),
                rebuild=lambda t=key: self._rebuild_evidence_fts(t),
            )
        )
        if sqlite_vec_available():  # pragma: no cover - needs sqlite-vec
            registry.register(
                ProjectionSpec(
                    name="evidence-vec0",
                    version=1,
                    fingerprint=lambda t=key: self._evidence_vec0_fingerprint(t),
                    rebuild=lambda t=key: self._rebuild_evidence_vec0(t),
                )
            )
        self._registries[key] = registry
        return registry

    def ensure_projections(
        self, tenant_id: str, branch: str = "main"
    ) -> dict[str, bool]:
        """Consolidation/maintenance hook: rebuild-on-mismatch for every
        registered projection (mirrors ``refresh_graph_ppr_cache`` for the graph
        signal). Returns which projections were rebuilt this call."""
        registry = self._projection_registry(str(tenant_id))
        rebuilt = {
            "cached-ppr": registry.ensure("cached-ppr"),
            "evidence-fts": registry.ensure("evidence-fts"),
        }
        if sqlite_vec_available():  # pragma: no cover - needs sqlite-vec
            rebuilt["evidence-vec0"] = registry.ensure("evidence-vec0")
        # Per-store rebuild-lag signal (§1b): a projection that was stale on this
        # pass (ensure returned True) had a non-zero watermark delta vs the ledger;
        # gauge 1.0 when it had to rebuild, 0.0 when already fresh, and count the
        # rebuilds so derived-store lag is tracked distinctly from durability.
        for name, was_rebuilt in rebuilt.items():
            self.metrics.gauge(
                f"sqlite.projection.rebuild_lag.{name}", 1.0 if was_rebuilt else 0.0
            )
            if was_rebuilt:
                self.metrics.increment("sqlite.projection.rebuilds")
        return rebuilt

    def projection_status(self, tenant_id: str) -> dict[str, dict[str, Any]]:
        """Per-projection ``{version, fresh, stored}`` (observability §rebuild-lag)."""
        return self._projection_registry(str(tenant_id)).status()

    def dense_channel(self, tenant_id: str | None = None) -> str:
        """Active dense retrieval channel: the packed-BLOB kernel exact scan by
        default; ``sqlite-vec-vec0`` only when the optional extra is present AND
        its projection is fresh for the tenant."""
        if (
            tenant_id is not None and sqlite_vec_available()
        ):  # pragma: no cover - needs sqlite-vec
            registry = self._projection_registry(str(tenant_id))
            try:
                if registry.check("evidence-vec0"):
                    return "sqlite-vec-vec0"
            except KeyError:
                pass
        return "packed-blob-exact-scan"

    def dense_channel_report(self, tenant_id: str | None = None) -> str:
        """doctor/startup line reporting the active dense channel."""
        vec = "available" if sqlite_vec_available() else "absent"
        return (
            f"[sqlite] dense channel active: {self.dense_channel(tenant_id)} "
            f"(sqlite-vec {vec}; default = packed-BLOB kernel exact scan)"
        )

    # --- assertions / bitemporal / remaining writes (Task 5) -----------------
    #
    # Parity strategy: the graph/scan surfaces already established the
    # "hydrate a scoped LocalMemoryEngine from SQL and reuse its exact body"
    # pattern for read paths. The stateful WRITE paths whose cross-row semantics
    # are non-trivial — ``upsert_assertion`` (replay/supersede/contest +
    # projection-reality-monitoring + schema-fast-path calibration mutation),
    # ``add_preference`` (replay dedup), ``register_entity`` (merge upsert) —
    # run Local's ACTUAL method over an oracle hydrated from SQL, then persist
    # only the genuinely new/changed rows back (rowid preserved for unchanged
    # rows → ``export_tenant`` ORDER BY rowid parity holds) and replay Local's
    # emitted audit rows verbatim. That guarantees the resulting assertions
    # table + audit_log byte-match ``LocalMemoryEngine.export_tenant``. The
    # simple, single-row writes (``add_relation``, ``set_calibration``,
    # ``correct``) mirror Local's short body directly over SQL.

    def _assertion_oracle(
        self, conn: sqlite3.Connection, tenant_id: str, branch: str,
        incoming: Assertion | None = None,
    ) -> SimpleNamespace:
        """Hydrate the assertion upsert scope from SQL.

        Keys match Local's internal keying (``(tenant_id, branch, id/cid)``)."""
        scope = SimpleNamespace(
            branches={},
            evidence={},
            assertions={},
            relations={},
        )
        with self._lock:
            branch_rows = conn.execute(
                "SELECT name, from_branch, kind, created_at FROM branches "
                "WHERE tenant_id = ? ORDER BY rowid",
                (tenant_id,),
            ).fetchall()
            if incoming is None:
                ev_rows = conn.execute(
                    "SELECT * FROM evidence WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                    (tenant_id, branch),
                ).fetchall()
                a_rows = conn.execute(
                    "SELECT * FROM assertions WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                    (tenant_id, branch),
                ).fetchall()
                rel_rows = conn.execute(
                    "SELECT * FROM relations WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                    (tenant_id, branch),
                ).fetchall()
            else:
                group = assertion_predicate_key(incoming.predicate)[0]
                alias_groups = frozenset(_PREDICATE_ALIASES.values())
                like_clauses = ""
                like_params: list[str] = []
                if group not in alias_groups:
                    ascii_parts = [
                        part for part in group.split("_") if part and part.isascii()
                    ]
                    if ascii_parts:
                        token = ascii_parts[-1]
                        escaped = (
                            token.replace("\\", "\\\\")
                            .replace("%", "\\%")
                            .replace("_", "\\_")
                        )
                        like_clauses = " AND LOWER(predicate) LIKE ? ESCAPE '\\'"
                        like_params.append(f"%{escaped}%")
                spellings = [
                    row["predicate"]
                    for row in conn.execute(
                        "SELECT DISTINCT predicate FROM assertions "
                        "WHERE tenant_id = ? AND branch = ? AND subject = ?"
                        + like_clauses,
                        (tenant_id, branch, incoming.subject, *like_params),
                    )
                    if row["predicate"] == incoming.predicate
                    or assertion_predicate_key(row["predicate"])[0] == group
                ]
                found = {
                    row["id"]: row for row in self._rows_by_key(
                        conn, "assertions", "id", tenant_id, branch, [incoming.id]
                    )
                }
                for start in range(0, len(spellings), 500):
                    chunk = spellings[start:start + 500]
                    for row in conn.execute(
                        "SELECT rowid AS _rowid, * FROM assertions "
                        "WHERE tenant_id = ? AND branch = ? AND subject = ? "
                        f"AND predicate IN ({','.join('?' * len(chunk))}) "
                        "AND status IN ('active', 'contested')",
                        (tenant_id, branch, incoming.subject, *chunk),
                    ):
                        found[row["id"]] = row
                a_rows = sorted(found.values(), key=lambda row: row["_rowid"])
                cids = {str(cid) for cid in incoming.source_evidence_cids if cid}
                for row in a_rows:
                    cids.update(str(cid) for cid in json.loads(row["source_evidence_cids"]) if cid)
                ev_rows = self._rows_by_key(
                    conn, "evidence", "cid", tenant_id, branch, sorted(cids)
                )
                rel_rows = []
                if any(row["id"] != incoming.id for row in a_rows) or (
                    incoming.status == "superseded" and incoming.valid_to is not None
                ):
                    source = incoming.subject.strip().lower()
                    rel_rows = self._rows_by_key(
                        conn, "relations", "id", tenant_id, branch,
                        [
                            row["id"] for row in conn.execute(
                                "SELECT id, source FROM relations "
                                "WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                                (tenant_id, branch),
                            )
                            if row["source"].strip().lower() == source
                        ],
                    )
        for row in branch_rows:
            scope.branches[row["name"]] = {
                "from": row["from_branch"],
                "kind": row["kind"],
                "created_at": row["created_at"],
            }
        for row in ev_rows:
            ev = _evidence_from_row(row)
            scope.evidence[(ev.tenant_id, ev.branch, ev.cid or "")] = ev
        for row in a_rows:
            assertion = _assertion_from_row(row)
            scope.assertions[(assertion.tenant_id, assertion.branch, assertion.id)] = assertion
        for row in rel_rows:
            rel = _relation_from_row(row)
            scope.relations[(rel.tenant_id, rel.branch, rel.id)] = rel
        return scope

    @staticmethod
    def _rows_by_key(
        conn: sqlite3.Connection, table: str, column: str, tenant_id: str, branch: str,
        keys: list[str],
    ) -> list[sqlite3.Row]:
        """Rows of one (tenant, branch) whose primary-key column is in ``keys``, in rowid order."""
        rows: list[sqlite3.Row] = []
        for start in range(0, len(keys), 500):
            chunk = keys[start:start + 500]
            rows.extend(conn.execute(
                f"SELECT rowid AS _rowid, * FROM {table} WHERE tenant_id = ? AND branch = ? "
                f"AND {column} IN ({','.join('?' * len(chunk))})",
                (tenant_id, branch, *chunk),
            ).fetchall())
        rows.sort(key=lambda row: row["_rowid"])
        return rows

    def _erased_on(self, conn: sqlite3.Connection, tenant_id: str, branch: str, cids: Iterable[str]) -> set[str]:
        """The cids in ``cids`` whose evidence on ``branch`` is a tombstone."""
        return {row["cid"] for row in self._rows_by_key(conn, "evidence", "cid", tenant_id, branch,
                                                        list(dict.fromkeys(cids))) if row["erased"]}

    def _preference_oracle(
        self, conn: sqlite3.Connection, tenant_id: str
    ) -> list[Preference]:
        """Hydrate all preferences for a tenant (replay dedup is tenant-scoped)."""
        with self._lock:
            rows = conn.execute(
                "SELECT record FROM preferences WHERE tenant_id = ? ORDER BY rowid",
                (tenant_id,),
            ).fetchall()
        return [Preference.from_dict(json.loads(row["record"])) for row in rows]

    def _insert_assertion_row(
        self, conn: sqlite3.Connection, assertion: Assertion
    ) -> None:
        conn.execute(_ASSERTION_INSERT, _assertion_insert_values(assertion))

    def _update_assertion_row(
        self, conn: sqlite3.Connection, assertion: Assertion
    ) -> None:
        values = _assertion_insert_values(assertion)
        conn.execute(
            _ASSERTION_UPDATE,
            (
                assertion.subject,
                assertion.predicate,
                assertion.object,
                *values[3:],
                assertion.tenant_id,
                assertion.branch,
                assertion.id,
            ),
        )

    def upsert_assertion(self, assertion: Assertion, branch: str = "main", *, reopen: bool = False) -> str:
        """Replay/supersede/contest over SQL, byte-parity with Local (``reopen`` as Local's)."""
        access_policy = validate_access_policy(
            assertion.access_policy,
            tenant_id=assertion.tenant_id,
            location="assertion.access_policy",
        )
        with self._lock:
            conn = self._connect(assertion.tenant_id)
            with conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                self._require_branch(conn, assertion.tenant_id, branch)
                incoming = copy.deepcopy(assertion)
                incoming.access_policy = access_policy
                incoming.branch = branch
                # Before the oracle: a held supersession still loads the edges it closes.
                stored = self._rows_by_key(conn, "assertions", "id", assertion.tenant_id, branch, [assertion.id])
                if not stored and (own := conn.execute(  # the id of another branch's row: this branch's copy of it
                        "SELECT id FROM branch_copies WHERE tenant_id = ? AND branch = ? AND kind = 'assertion' "
                        "AND origin_id = ?", (assertion.tenant_id, branch, assertion.id)).fetchone()) is not None:
                    incoming.id = own["id"]
                    stored = self._rows_by_key(conn, "assertions", "id", assertion.tenant_id, branch, [incoming.id])
                hold_assertion_closure(incoming, _assertion_from_row(stored[0]) if stored else None, reopen=reopen)
                cited = self._rows_by_key(conn, "evidence", "cid", incoming.tenant_id, branch,
                                          list(dict.fromkeys(incoming.source_evidence_cids)))
                strip_erased_citations(incoming, {row["cid"] for row in cited if row["erased"]},
                                       {row["cid"]: row["content"] for row in cited if not row["erased"]})
                scope = self._assertion_oracle(conn, assertion.tenant_id, branch, incoming)
                before = {item.id: item.to_dict() for item in scope.assertions.values()}
                before_relations = {
                    item.id: item.to_dict() for item in scope.relations.values()
                }
                incoming_group = assertion_predicate_key(incoming.predicate)[0]
                holders = [
                    item
                    for item in scope.assertions.values()
                    if item.tenant_id == incoming.tenant_id
                    and item.branch == branch
                    and item.subject == incoming.subject
                    and assertion_predicate_key(item.predicate)[0] == incoming_group
                    and item.user_id == incoming.user_id
                    and item.scope == incoming.scope
                    and item.status in {"active", "contested"}
                ]

                def _apply_rm(item: Assertion) -> None:
                    source_classes: dict[str, str] = {}
                    for src_cid in sorted({str(c) for c in item.source_evidence_cids if c}):
                        ev = scope.evidence.get((item.tenant_id, item.branch, src_cid))
                        source_classes[src_cid] = (
                            self._classify_evidence_reality(ev)
                            if ev is not None and not ev.erased
                            else "unknown"
                        )
                    monitoring = reality_monitoring_report(source_classes)
                    calibration = dict(item.calibration)
                    calibration["reality_monitoring"] = monitoring
                    calibration["reality_class"] = monitoring["reality_class"]
                    item.calibration = calibration

                def _apply_sfp(item: Assertion, requested_status: str) -> None:
                    if not bool(getattr(self.policy, "schema_fast_path_enabled", True)):
                        return
                    if requested_status not in {"candidate", "active"}:
                        return
                    calibration = dict(item.calibration)
                    schema_fast_path = calibration.get("schema_fast_path")
                    schema_fast_path = (
                        dict(schema_fast_path) if isinstance(schema_fast_path, dict) else {}
                    )
                    sc = item.scope if isinstance(item.scope, dict) else {}
                    congruent = bool(
                        calibration.get("schema_congruent")
                        or schema_fast_path.get("schema_congruent")
                        or sc.get("schema_congruent")
                        or sc.get("schema_fast_path")
                    )
                    if not congruent:
                        return
                    minimum = max(
                        1, int(getattr(self.policy, "schema_fast_path_min_corroboration", 2))
                    )
                    cids = sorted({str(c) for c in item.source_evidence_cids if c})
                    rows: list[Evidence] = []
                    missing: list[str] = []
                    for c in cids:
                        ev = scope.evidence.get((item.tenant_id, item.branch, c))
                        if ev is not None:
                            rows.append(ev)
                        else:
                            missing.append(c)
                    corroboration_report = independent_corroboration_report_from_evidence(
                        rows, missing_cids=missing
                    )
                    corroboration = int(corroboration_report["independent_corroboration_count"])
                    schema_fast_path.update(
                        {
                            "schema_congruent": True,
                            "corroboration_count": corroboration,
                            "raw_source_count": len(
                                {c for c in item.source_evidence_cids if c}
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
                        item.status = "contested"
                        schema_fast_path["reason"] = "uncorroborated_but_congruent"
                    else:
                        schema_fast_path["reason"] = "corroborated_schema_fast_path"
                    calibration["schema_fast_path"] = schema_fast_path
                    item.calibration = calibration

                def _sync_relations(
                    subj: str,
                    pred: str,
                    obj: str,
                    valid_to: datetime | None,
                    src_cids: Sequence[str] | None = None,
                ) -> None:
                    if valid_to is None:
                        return
                    obj_low = obj.strip().lower()
                    relation_groups = _relation_group_keys(subj, pred)
                    for rel in scope.relations.values():
                        if rel.tenant_id != incoming.tenant_id or rel.branch != branch:
                            continue
                        if src_cids is not None and not set(src_cids).intersection(
                            rel.source_evidence_cids
                        ):
                            continue
                        if (
                            rel.source.strip().lower(),
                            rel.predicate.strip().lower(),
                        ) not in relation_groups:
                            continue
                        if rel.target.strip().lower() != obj_low:
                            continue
                        rel_vt = _to_utc_opt(rel.valid_to)
                        tgt_vt = _to_utc_opt(valid_to)
                        rel_vf = _to_utc_opt(rel.valid_from)
                        if rel_vf is not None and tgt_vt is not None and rel_vf >= tgt_vt:
                            continue
                        if rel.valid_to is None or (
                            rel_vt is not None and tgt_vt is not None and rel_vt > tgt_vt
                        ):
                            rel.valid_to = valid_to

                result_id, inserted, emitted_audits = upsert_assertion_transition(
                    incoming,
                    branch,
                    holders=holders,
                    sync_relations=_sync_relations,
                    apply_reality_monitoring=_apply_rm,
                    apply_schema_fast_path=_apply_sfp,
                )
                if inserted is not None:
                    scope.assertions[(inserted.tenant_id, branch, inserted.id)] = inserted
                for item in scope.assertions.values():
                    if item.tenant_id != assertion.tenant_id or item.branch != branch:
                        continue
                    snapshot = before.get(item.id)
                    if snapshot is None:
                        self._insert_assertion_row(conn, item)
                    elif item.to_dict() != snapshot:
                        self._update_assertion_row(conn, item)
                for rel in scope.relations.values():
                    if rel.tenant_id != assertion.tenant_id or rel.branch != branch:
                        continue
                    snapshot_rel = before_relations.get(rel.id)
                    if snapshot_rel is not None and rel.to_dict() != snapshot_rel:
                        conn.execute(_RELATION_UPSERT, _relation_insert_values(rel))
                for op, target_id, diff, trust_tier in emitted_audits:
                    self._audit_row(
                        conn,
                        incoming.tenant_id,
                        "engine",
                        op,
                        target_id,
                        diff,
                        source="assertion",
                        trust_tier=trust_tier,
                    )
            return result_id

    def _sync_relation_supersession(
        self,
        tenant_id: str,
        branch: str,
        subject: str,
        predicate: str,
        obj: str,
        valid_to: datetime | None,
    ) -> None:
        """Synchronize relation supersession in SQLite storage."""
        if valid_to is None:
            return
        subj_low = subject.strip().lower()
        pred_low = predicate.strip().lower()
        obj_low = obj.strip().lower()

        canonical_preds = {pred_low}
        if pred_low in {"residence", "lives_in"}:
            canonical_preds.update({"residence", "lives_in"})
        elif pred_low in {"education", "graduated_from"}:
            canonical_preds.update({"education", "graduated_from"})
        elif pred_low in {"works_at", "employed_by"}:
            canonical_preds.update({"works_at", "employed_by"})

        with self._lock:
            conn = self._connect(tenant_id)
            with conn:
                rows = conn.execute(
                    "SELECT * FROM relations WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                    (tenant_id, branch),
                ).fetchall()
                for row in rows:
                    rel = _relation_from_row(row)
                    if rel.source.strip().lower() != subj_low:
                        continue
                    if rel.predicate.strip().lower() not in canonical_preds:
                        continue
                    if rel.target.strip().lower() != obj_low:
                        continue
                    rel_vt = _to_utc_opt(rel.valid_to)
                    tgt_vt = _to_utc_opt(valid_to)
                    if rel.valid_to is None or (
                        rel_vt is not None and tgt_vt is not None and rel_vt > tgt_vt
                    ):
                        rel.valid_to = valid_to
                        conn.execute(_RELATION_UPSERT, _relation_insert_values(rel))

    def add_relation(self, relation: Relation, branch: str = "main") -> str:
        """Single-row relation write mirroring ``LocalMemoryEngine.add_relation``:
        validate policy, require the branch (ValueError before the FK), deepcopy,
        set access_policy/branch, UPSERT + audit atomically, return the id."""
        access_policy = validate_access_policy(
            relation.access_policy,
            tenant_id=relation.tenant_id,
            location="relation.access_policy",
        )
        with self._lock:
            conn = self._connect(relation.tenant_id)
            self._require_branch(conn, relation.tenant_id, branch)
            item = copy.deepcopy(relation)
            item.access_policy = access_policy
            item.branch = branch
            existing_row = conn.execute(
                "SELECT * FROM relations WHERE tenant_id = ? AND branch = ? AND id = ?",
                (item.tenant_id, branch, item.id),
            ).fetchone()
            existing = _relation_from_row(existing_row) if existing_row is not None else None
            strip_erased_relation_sources(item, self._erased_on(conn, item.tenant_id, branch, item.source_evidence_cids),
                                          existing)
            new_values = _relation_insert_values(item)
            if existing is not None and _relation_insert_values(existing) == new_values:
                return item.id
            with conn:
                conn.execute(_RELATION_UPSERT, new_values)
                self._audit_row(
                    conn,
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
            return item.id

    def add_justification(self, justification: Justification) -> str:
        """Store a TMS justification (record JSON, PK id), byte-parity with
        ``LocalMemoryEngine.add_justification`` — store-then-audit; the row
        rehydrates through ``Justification.from_dict`` on export."""
        with self._lock:
            item = copy.deepcopy(justification)
            conn = self._connect(item.tenant_id)
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO justifications(id, tenant_id, record) VALUES (?, ?, ?)",
                    (item.id, item.tenant_id, json_text(item.to_dict())),
                )
                self._audit_row(
                    conn,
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
            return item.id

    def add_contradiction(self, contradiction: Contradiction) -> str:
        """Store a TMS contradiction with Local's open-dedup: an existing OPEN
        row over the same unordered ``{a, b}`` pair for the tenant returns its id
        without inserting (byte-parity with ``LocalMemoryEngine``)."""
        with self._lock:
            item = copy.deepcopy(contradiction)
            conn = self._connect(item.tenant_id)
            with conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute(
                    "SELECT record FROM contradictions WHERE tenant_id = ?",
                    (item.tenant_id,),
                ).fetchall()
                for row in rows:
                    existing = Contradiction.from_dict(json.loads(row["record"]))
                    if existing.status == "open" and {existing.a, existing.b} == {
                        item.a,
                        item.b,
                    }:
                        return existing.id
                conn.execute(
                    "INSERT OR REPLACE INTO contradictions(id, tenant_id, record) VALUES (?, ?, ?)",
                    (item.id, item.tenant_id, json_text(item.to_dict())),
                )
                self._audit_row(
                    conn,
                    item.tenant_id,
                    "engine",
                    "add_contradiction",
                    item.id,
                    {"a": item.a, "b": item.b},
                    source="contradiction",
                )
            return item.id

    def add_preference(self, preference: Preference) -> str:
        """Tenant-scoped preference write, byte-parity with Local."""
        with self._lock:
            conn = self._connect(preference.tenant_id)
            with conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                if erased := self._erased_on(conn, preference.tenant_id, "main", preference.source_evidence_cids):
                    preference = copy.deepcopy(preference)  # the caller's object is left alone
                    strip_erased_preference_sources(preference, erased)
                existing_prefs = self._preference_oracle(conn, preference.tenant_id)
                before = {pref.id: pref.to_dict() for pref in existing_prefs}
                pref, audit_diff = add_preference_transition(
                    preference, existing_prefs
                )
                current = pref.to_dict()
                snapshot = before.get(pref.id)
                if snapshot is None:
                    conn.execute(
                        "INSERT INTO preferences(id, tenant_id, record) VALUES (?, ?, ?)",
                        (pref.id, pref.tenant_id, json_text(current)),
                    )
                elif current != snapshot:
                    conn.execute(
                        "UPDATE preferences SET record = ?, embedding = CASE WHEN ? THEN NULL ELSE embedding END "
                        "WHERE id = ?",
                        (json_text(current), current.get("statement") != snapshot.get("statement"), pref.id),
                    )
                self._audit_row(
                    conn,
                    pref.tenant_id,
                    "engine",
                    "add_preference",
                    pref.id,
                    audit_diff,
                    source="preference",
                    trust_tier=0 if pref.explicit else None,
                )
            return pref.id

    def as_of(
        self,
        subject: str,
        predicate: str,
        t: datetime,
        tenant_id: str | None = None,
        branch: str = "main",
    ) -> list[Assertion]:
        """Bitemporal read over the half-open [valid_from, valid_to) UTC window.

        Coerces ``t`` to UTC exactly like Local, loads the subject/predicate-scoped
        candidate rows with the cheap indexable predicates (tenant, branch, subject,
        predicate, status) in SQL, then applies the half-open ``[valid_from,
        valid_to)`` window in Python via :func:`mnemosyne.models.parse_dt` — mirroring
        :meth:`LocalMemoryEngine._valid_at` exactly. The window filter must run in
        Python, NOT as a lexical TEXT comparison in SQL, because ``dt_to_json`` emits
        variable-width fractional seconds (0 or 6 digits): ``'...00Z'`` sorts *after*
        ``'...00.500000Z'`` lexically even though it precedes it chronologically, so a
        SQL TEXT compare would include/exclude sub-second boundary rows differently
        from the Local oracle (a byte-parity divergence). Tenant-optional like Local:
        with a tenant the one file is queried; without one every tenant file is
        scanned. Rows return as deep-copied ``Assertion`` objects sorted by
        ``valid_from`` then ``id``, as Local sorts them."""
        moment = t.astimezone(UTC) if t.tzinfo else t.replace(tzinfo=UTC)

        def _valid_at(
            valid_from: datetime | str | None, valid_to: datetime | str | None
        ) -> bool:
            start = parse_dt(valid_from)
            end = parse_dt(valid_to)
            if start is None:
                return False
            if start.tzinfo is None:
                start = start.replace(tzinfo=UTC)
            if end is not None and end.tzinfo is None:
                end = end.replace(tzinfo=UTC)
            return start <= moment and (end is None or moment < end)

        sql = (
            "SELECT * FROM assertions "
            "WHERE tenant_id = ? AND branch = ? AND subject = ? AND predicate = ? "
            "AND status IN ('active', 'superseded', 'contested') "
            "ORDER BY valid_from ASC"
        )
        matches: list[Assertion] = []
        with self._lock:
            if tenant_id:
                conn = self._connect(tenant_id)
                rows = conn.execute(
                    sql, (tenant_id, branch, subject, predicate)
                ).fetchall()
                for row in rows:
                    assertion = _assertion_from_row(row)
                    if _valid_at(assertion.valid_from, assertion.valid_to):
                        matches.append(assertion)
            else:
                for path in self._iter_tenant_db_paths():
                    conn, owned = self._borrow_conn(path)
                    try:
                        for (tid,) in conn.execute(
                            "SELECT DISTINCT tenant_id FROM assertions"
                        ):
                            rows = conn.execute(
                                sql, (tid, branch, subject, predicate)
                            ).fetchall()
                            for row in rows:
                                assertion = _assertion_from_row(row)
                                if _valid_at(assertion.valid_from, assertion.valid_to):
                                    matches.append(assertion)
                    finally:
                        if owned:
                            conn.close()
        # Local's order: valid_from, then id. Rows that start at the same instant
        # must not come back in whatever order the query plan read them.
        return sorted(matches, key=lambda item: (
            item.valid_from.astimezone(UTC) if item.valid_from.tzinfo else item.valid_from.replace(tzinfo=UTC),
            str(item.id),
        ))

    def tenant_fact_is_current(self, tenant_id: str, branch: str, subject: str, predicate: str,
                               obj: str | None = None) -> bool:
        """Local's keyed read: a current unowned, unscoped fact in the whole predicate group."""
        with self._lock:
            conn = self._connect(tenant_id)
            current = "WHERE tenant_id = ? AND branch = ? AND subject = ? AND user_id IS NULL " \
                      "AND status IN ('active', 'contested')"
            params = (tenant_id, branch, subject)
            spellings = predicate_group_spellings(predicate, (
                row["predicate"] for row in conn.execute(f"SELECT DISTINCT predicate FROM assertions {current}", params)))
            rows = [] if not spellings else conn.execute(
                f"SELECT * FROM assertions {current} AND predicate IN ({','.join('?' * len(spellings))})",
                (*params, *spellings)).fetchall()
            return any(tenant_fact_holds(_assertion_from_row(row), predicate, obj) for row in rows)

    def set_calibration(self, calibration: CalibrationSet) -> None:
        """Store the conformal calibration set at PK(tenant_id, memory_type),
        mirroring ``LocalMemoryEngine.set_calibration`` (deepcopy semantics + the
        same audit shape). ON CONFLICT DO UPDATE preserves rowid on replacement."""
        with self._lock:
            conn = self._connect(calibration.tenant_id)
            stored = copy.deepcopy(calibration)
            with conn:
                conn.execute(
                    "INSERT INTO calibrations(tenant_id, memory_type, record) VALUES (?, ?, ?) "
                    "ON CONFLICT(tenant_id, memory_type) DO UPDATE SET record = excluded.record",
                    (stored.tenant_id, stored.memory_type, json_text(stored.to_dict())),
                )
                self._audit_row(
                    conn,
                    calibration.tenant_id,
                    "engine",
                    "set_calibration",
                    calibration.memory_type,
                    {
                        "scores": len(calibration.scores),
                        "target_coverage": calibration.target_coverage,
                    },
                )

    def _calibration_for(
        self, tenant_id: str, memory_type: str
    ) -> CalibrationSet | None:
        """Rehydrate the stored ``CalibrationSet`` (or None), matching Local."""
        with self._lock:
            conn = self._connect(tenant_id)
            row = conn.execute(
                "SELECT record FROM calibrations WHERE tenant_id = ? AND memory_type = ?",
                (tenant_id, memory_type),
            ).fetchone()
        if row is None:
            return None
        return CalibrationSet(**json.loads(row["record"]))

    def set_isotonic_calibrator(
        self,
        tenant_id: str,
        calibrator: IsotonicCalibrator,
        *,
        memory_type: str = "fact",
    ) -> None:
        if not isinstance(calibrator, IsotonicCalibrator):
            raise TypeError("calibrator must be an IsotonicCalibrator")
        tid = str(tenant_id)
        mt = str(memory_type or "fact")
        stored = copy.deepcopy(calibrator)
        with self._lock:
            conn = self._connect(tid)
            with conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS isotonic_calibrators ("
                    "tenant_id TEXT NOT NULL, memory_type TEXT NOT NULL, record TEXT NOT NULL, "
                    "PRIMARY KEY (tenant_id, memory_type))"
                )
                conn.execute(
                    "INSERT INTO isotonic_calibrators(tenant_id, memory_type, record) VALUES (?, ?, ?) "
                    "ON CONFLICT(tenant_id, memory_type) DO UPDATE SET record = excluded.record",
                    (tid, mt, json_text(stored.to_dict())),
                )
                self._audit_row(
                    conn,
                    tid,
                    "engine",
                    "set_isotonic_calibrator",
                    mt,
                    {"knots": len(stored.knots_x)},
                )

    def _isotonic_for(
        self, tenant_id: str, memory_type: str = "fact"
    ) -> IsotonicCalibrator | None:
        tid = str(tenant_id)
        mt = str(memory_type or "fact")
        with self._lock:
            conn = self._connect(tid)
            table_row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'isotonic_calibrators'"
            ).fetchone()
            if table_row is None:
                return None
            row = conn.execute(
                "SELECT record FROM isotonic_calibrators WHERE tenant_id = ? AND memory_type = ?",
                (tid, mt),
            ).fetchone()
        if row is None:
            return None
        return IsotonicCalibrator.from_dict(json.loads(row["record"]))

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
        """Entity upsert at PK(tenant_id, canonical), byte-parity with Local."""
        norm_canonical = canonical.strip() or "unknown-entity"
        with self._lock:
            conn = self._connect(tenant_id)
            with conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                erased = self._erased_on(conn, tenant_id, "main", source_evidence_cids or [])
                if (source_evidence_cids := live_entity_sources(source_evidence_cids, erased)) is None:
                    return {}  # every source is erased: forget removed what this stale write would bring back
                existing_row = conn.execute(
                    "SELECT record FROM entities WHERE tenant_id = ? AND canonical = ?",
                    (tenant_id, norm_canonical),
                ).fetchone()
                existing = (
                    json.loads(existing_row["record"])
                    if existing_row is not None
                    else None
                )
                norm_canonical, record, audit_diff = register_entity_transition(
                    tenant_id,
                    norm_canonical,
                    existing,
                    alias=alias,
                    entity_type=entity_type,
                    summary=summary,
                    source_evidence_cids=source_evidence_cids,
                    access_policy=access_policy,
                )
                conn.execute(
                    "INSERT INTO entities(tenant_id, canonical, record) VALUES (?, ?, ?) "
                    "ON CONFLICT(tenant_id, canonical) DO UPDATE SET record = excluded.record",
                    (tenant_id, norm_canonical, json_text(record)),
                )
                self._audit_row(
                    conn,
                    tenant_id,
                    "engine",
                    "register_entity",
                    norm_canonical,
                    audit_diff,
                )
            return copy.deepcopy(record)

    # --- branch / merge / discard (Task 6) -----------------------------------
    #
    # Parity strategy: one SQLite file per tenant means these ops are strictly
    # tenant-scoped (PostgresEngine-style: tenant_id REQUIRED, ValueError when
    # falsy — Local's tenant=None broadcast has no single-file analogue). The
    # branch registry is the per-file ``branches`` table T2 seeded (protected
    # ``main`` per tenant) with the composite FK evidence/assertions/relations
    # reference; the registry row is therefore written BEFORE any row-copy.
    # ``branch`` row-copies verbatim (PG-shaped: evidence keeps its cid via
    # INSERT OR IGNORE, assertions/relations get fresh uuid4 ids). ``merge`` is
    # the Local-style replay-upsert — each frm assertion is cloned onto ``into``
    # and pushed through this engine's OWN :meth:`upsert_assertion` (so the
    # supersede/contest resolution runs), counting added-vs-merged by the
    # (tenant, into) row-count delta; evidence/relations copy with dedup.
    # ``discard`` deletes the branch-scoped rows (child rows BEFORE the registry
    # row — foreign_keys=ON), then prunes justifications/contradictions that
    # referenced now-orphaned assertion ids, mirroring Local's discard body.

    @property
    def branches(self) -> dict[str, dict[str, Any]]:
        """Dict-shaped branch registry aggregated across every tenant file
        (``PromotionGate._reset_branch`` requirement, R3). Shape mirrors
        ``LocalMemoryEngine.branches``: ``{name: {"from", "kind", "created_at"}}``.
        A ``PromotionGate`` binds to one engine and mints per-candidate branch
        names, so single-tenant gate usage sees exactly that tenant's registry."""
        result: dict[str, dict[str, Any]] = {}
        with self._lock:
            for path in self._iter_tenant_db_paths():
                conn, owned = self._borrow_conn(path)
                try:
                    for row in conn.execute(
                        "SELECT name, from_branch, kind, created_at FROM branches ORDER BY rowid"
                    ):
                        result[row["name"]] = {
                            "from": row["from_branch"],
                            "kind": row["kind"],
                            "created_at": row["created_at"],
                        }
                finally:
                    if owned:
                        conn.close()
        return result

    @staticmethod
    def _count_assertions(conn: sqlite3.Connection, tenant_id: str, branch: str) -> int:
        return conn.execute(
            "SELECT COUNT(*) FROM assertions WHERE tenant_id = ? AND branch = ?",
            (tenant_id, branch),
        ).fetchone()[0]

    def branch(
        self,
        name: str,
        frm: str = "main",
        kind: str = "scratch",
        tenant_id: str | None = None,
    ) -> None:
        """Row-copy branch, tenant-scoped (PG-shaped).

        Registry row FIRST (composite FK), then copy evidence (cid kept, INSERT
        OR IGNORE), assertions and relations (fresh uuid4 ids, PG-style) from
        ``frm`` onto ``name`` — copies include the packed embedding BLOB,
        ``embedding_partition`` (inside evidence metadata), ``last_accessed`` and
        ``access_count``. No-op when ``name == frm`` or the branch already exists
        (idempotent, matching PG's ON CONFLICT..RETURNING skip). ``frm`` must
        exist (``ValueError('unknown branch: ...')``)."""
        if not tenant_id:
            raise ValueError("SqliteEngine.branch requires tenant_id")
        if name == frm:
            return
        with self._lock:
            conn = self._connect(tenant_id)
            self._require_branch(conn, tenant_id, frm)
            if (
                conn.execute(
                    "SELECT 1 FROM branches WHERE tenant_id = ? AND name = ?",
                    (tenant_id, name),
                ).fetchone()
                is not None
            ):
                return
            with conn:
                conn.execute(
                    "INSERT INTO branches(tenant_id, name, from_branch, kind, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (tenant_id, name, frm, kind, dt_to_json(utc_now())),
                )
                # Preserve validation and normalization of legacy or malformed rows.
                # Keep the large text/lexical-index rebuild and SQL writes in SQLite.
                copy_canonical = True
                for row in conn.execute(
                    "SELECT * FROM evidence WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                    (tenant_id, frm),
                ):
                    ev = _evidence_from_row(row)
                    if (not ev.cid or dt_to_json(ev.created_at) != row["created_at"]
                            or dt_to_json(ev.retired_at) != row["retired_at"]
                            or type(ev.trust_tier) is not int or type(ev.sensitivity) is not int
                            or row["erased"] not in (0, 1) or not isinstance(ev.content, str)):
                        copy_canonical = False
                        break
                if copy_canonical:
                    conn.execute(_EVIDENCE_BRANCH_COPY, (name, tenant_id, frm))
                else:
                    for row in conn.execute(
                        "SELECT * FROM evidence WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                        (tenant_id, frm),
                    ).fetchall():
                        ev = _evidence_from_row(row)
                        ev.branch = name
                        conn.execute(_EVIDENCE_INSERT, _evidence_insert_values(ev))
                for row in conn.execute(
                    "SELECT record FROM documents WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                    (tenant_id, frm),
                ).fetchall():
                    record = validate_document_record(json.loads(row["record"]))
                    record["branch"] = name
                    conn.execute(
                        "INSERT INTO documents(tenant_id, branch, owner_id, document_id, revision, record) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            tenant_id,
                            name,
                            record["owner_id"],
                            record["document_id"],
                            record["revision"],
                            json_text(record),
                        ),
                    )
                for row in conn.execute(
                    "SELECT * FROM assertions WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                    (tenant_id, frm),
                ).fetchall():
                    assertion = _assertion_from_row(row)
                    assertion.branch = name
                    assertion.id = new_id()
                    self._insert_assertion_row(conn, assertion)
                    if row["embedding"] is not None:
                        conn.execute(
                            "UPDATE assertions SET embedding = ?, embedding_space = ? "
                            "WHERE tenant_id = ? AND branch = ? AND id = ?",
                            (row["embedding"], row["embedding_space"], tenant_id, name, assertion.id),
                        )
                    conn.execute(_BRANCH_COPY_INSERT, (tenant_id, name, "assertion", assertion.id, row["id"]))
                for row in conn.execute(
                    "SELECT * FROM relations WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                    (tenant_id, frm),
                ).fetchall():
                    rel = _relation_from_row(row)
                    rel.branch = name
                    rel.id = new_id()
                    conn.execute(_RELATION_INSERT, _relation_insert_values(rel))
                    conn.execute(_BRANCH_COPY_INSERT, (tenant_id, name, "relation", rel.id, row["id"]))
                self._audit_row(
                    conn,
                    tenant_id,
                    "engine",
                    "branch",
                    name,
                    {"from": frm, "kind": kind},
                )

    @staticmethod
    def _copy_roots(conn: sqlite3.Connection, tenant_id: str, branch: str) -> dict[str, str]:
        """{assertion copy id on ``branch``: the id Local holds it under}, its origin followed up the fork lineage."""
        parents = {row["name"]: row["from_branch"] for row in conn.execute(
            "SELECT name, from_branch FROM branches WHERE tenant_id = ?", (tenant_id,))}

        def copies(name: str) -> dict[str, str]:
            return {row["id"]: row["origin_id"] for row in conn.execute(
                "SELECT id, origin_id FROM branch_copies WHERE tenant_id = ? AND branch = ? AND kind = 'assertion'",
                (tenant_id, name))}

        links, roots, seen = copies(branch), {}, {branch}
        while links and (branch := parents.get(branch)) is not None and branch not in seen:
            seen.add(branch)
            above = copies(branch)
            roots.update((copy_id, link) for copy_id, link in links.items() if link not in above)
            links = {copy_id: above[link] for copy_id, link in links.items() if link in above}
        return {**roots, **links}

    def merge(
        self, frm: str, into: str = "main", tenant_id: str | None = None
    ) -> MergeReport:
        """Local-style replay-upsert merge, tenant-scoped.

        Evidence: non-erased ``frm`` rows copied onto ``into`` with cid-dedup
        (``evidence_added`` counts genuinely new rows; erased rows skipped,
        matching Local not PG). Assertions: each ``frm`` assertion is cloned onto
        ``into`` and pushed through this engine's OWN :meth:`upsert_assertion`
        (supersede/contest runs) — ``assertions_added`` when the (tenant, into)
        row count grows, else ``assertions_merged`` (the reinforce path). A row
        that ``branch()`` copied from ``into`` is replayed under the id of the
        row it came from, as Local replays a copy under its own id: a copy the
        branch left alone, or superseded, lands on its original instead of
        beside it. (A superseded copy takes no part in revision, so under a
        fresh id every merge used to add one more row per superseded fact.)
        Relations: overlapping semantic peers reinforce provenance, confidence,
        validity, and restrictive access policy; disjoint windows stay distinct.
        Returns ``MergeReport(frm, into, evidence_added, assertions_added,
        assertions_merged, relations_added, conflicts=[])``
        constructed POSITIONALLY (R1 field order); ``conflicts`` is always ``[]``.
        The report is appended to ``merge_log`` and audited (op ``merge``,
        target ``frm``) so ``export_tenant`` reconstructs the merge_log."""
        if not tenant_id:
            raise ValueError("SqliteEngine.merge requires tenant_id")
        with self._lock:
            conn = self._connect(tenant_id)
            self._require_branch(conn, tenant_id, frm)
            self._require_branch(conn, tenant_id, into)
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                # Check all document conflicts before copying even unrelated rows.
                # This intentionally rejects divergent histories; merge does not
                # guess which document revision should be current.
                documents_to_copy: list[dict[str, Any]] = []
                target_documents = [
                    json.loads(row["record"])
                    for row in conn.execute(
                        "SELECT record FROM documents WHERE tenant_id = ? AND branch = ?",
                        (tenant_id, into),
                    ).fetchall()
                ]

                def merged_evidence(
                    tenant: str, cid: str, branch: str
                ) -> Evidence | None:
                    # Existing destination custody wins, including a tombstone.
                    item = self._fetch_evidence(tenant, cid, branch)
                    if item is None:
                        item = self._fetch_evidence(tenant, cid, frm)
                        if item is not None:
                            item.branch = branch
                    return item

                for row in conn.execute(
                    "SELECT record FROM documents WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                    (tenant_id, frm),
                ).fetchall():
                    record = validate_document_record(json.loads(row["record"]))
                    record["branch"] = into
                    target = conn.execute(
                        "SELECT record FROM documents WHERE tenant_id = ? AND branch = ? "
                        "AND owner_id = ? AND document_id = ?",
                        (tenant_id, into, record["owner_id"], record["document_id"]),
                    ).fetchone()
                    if target is not None:
                        if not document_records_equivalent(
                            json.loads(target["record"]), record
                        ):
                            raise DocumentConflict(
                                "document merge conflict: divergent revisions"
                            )
                    else:
                        documents_to_copy.append(record)
                    for segment in record["segments"]:
                        source = self._fetch_evidence(tenant_id, segment["cid"], frm)
                        if (
                            source is None
                            or source.erased
                            or source.retired_at is not None
                        ):
                            raise DocumentConflict(
                                "document merge conflict: source segment is unavailable"
                            )
                        destination = self._fetch_evidence(
                            tenant_id, segment["cid"], into
                        )
                        if destination is not None and (
                            destination.erased or destination.retired_at is not None
                        ):
                            raise DocumentConflict(
                                "document merge conflict: destination segment is unavailable"
                            )
                    validate_document_sources(
                        SimpleNamespace(get_evidence=merged_evidence),
                        record,
                        None,
                        target_documents + documents_to_copy,
                    )
                report = MergeReport(frm, into, 0, 0, 0, 0, [])
                ev_rows = conn.execute(
                    "SELECT * FROM evidence WHERE tenant_id = ? AND branch = ? AND erased = 0 ORDER BY rowid",
                    (tenant_id, frm),
                ).fetchall()
                for row in ev_rows:
                    ev = _evidence_from_row(row)
                    if not ev.cid:
                        continue
                    present = conn.execute(
                        "SELECT 1 FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ?",
                        (tenant_id, into, ev.cid),
                    ).fetchone()
                    if present is None:
                        ev.branch = into
                        self._insert_evidence_row(conn, ev)
                        report.evidence_added += 1
                for record in documents_to_copy:
                    conn.execute(
                        "INSERT INTO documents(tenant_id, branch, owner_id, document_id, revision, record) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            tenant_id,
                            into,
                            record["owner_id"],
                            record["document_id"],
                            record["revision"],
                            json_text(record),
                        ),
                    )
            # Replay-upsert OUTSIDE any open transaction — upsert_assertion opens
            # (and commits) its own per-call transaction on the same connection.
            a_rows = conn.execute(
                "SELECT * FROM assertions WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                (tenant_id, frm),
            ).fetchall()
            # Copies of ``into`` rows made when ``frm`` was branched from it.
            origins: dict[str, dict[str, str]] = {"assertion": {}, "relation": {}}
            parent = conn.execute(
                "SELECT from_branch, created_at FROM branches WHERE tenant_id = ? AND name = ?",
                (tenant_id, frm),
            ).fetchone()
            if parent is not None and parent["from_branch"] == into:
                for copied in conn.execute(
                    "SELECT kind, id, origin_id FROM branch_copies WHERE tenant_id = ? AND branch = ? "
                    "AND kind = 'relation'",
                    (tenant_id, frm),
                ):
                    origins[copied["kind"]][copied["id"]] = copied["origin_id"]
            # Every assertion lands on the row ``into`` holds under the id Local holds it under (a copy's root, up
            # its fork lineage), whichever branch it came from; else on a new row under that id, as on Local.
            into_holds = {root: copy_id for copy_id, root in self._copy_roots(conn, tenant_id, into).items()}
            for copy_id, root in self._copy_roots(conn, tenant_id, frm).items():
                origins["assertion"][copy_id] = into_holds.get(root, root)
            origins["assertion"].update(
                (row["id"], into_holds[row["id"]]) for row in a_rows
                if row["id"] in into_holds and row["id"] not in origins["assertion"])
            # Phase 1: replay each source assertion, recording its real
            # destination id (identity when preserved, the existing peer's id
            # under semantic absorption). One complete entry per source.
            assertion_id_map: dict[str, str] = {}
            for row in a_rows:
                cloned = copy.deepcopy(_assertion_from_row(row))
                source_id = cloned.id
                cloned.branch = into
                cloned.id = origins["assertion"].get(source_id, source_id)
                replaced = cloned.calibration.get("replaces_assertion_id")
                if isinstance(replaced, str) and replaced in origins["assertion"]:
                    cloned.calibration = {
                        **cloned.calibration, "replaces_assertion_id": origins["assertion"][replaced],
                    }
                before = self._count_assertions(conn, tenant_id, into)
                found = (self._rows_by_key(conn, "assertions", "id", tenant_id, into, [cloned.id])
                         if cloned.calibration.get("reopened_closure") or assertion_closure(cloned) else [])
                stored = _assertion_from_row(found[0]) if found else None
                keep_target_reopen(cloned, stored, None if parent is None else parent["created_at"])
                assertion_id_map[source_id] = self.upsert_assertion(
                    cloned, branch=into, reopen=merge_carries_reopen(cloned, stored))
                after = self._count_assertions(conn, tenant_id, into)
                if after > before:
                    report.assertions_added += 1
                else:
                    report.assertions_merged += 1
            # Phase 2: repoint superseded_by chains that still reference a source
            # id onto its actual destination id. Snapshot the current links FIRST
            # so a row already remapped in this pass is never re-matched by a later
            # map entry whose source id equals an earlier destination id — a
            # per-source bulk UPDATE matching on the mutated column would otherwise
            # transitively double-hop X->Y->Z. Each row is remapped at most once via
            # a single map lookup, matching the Local/PostgreSQL engines and keeping
            # the result independent of iteration order.
            superseded_rows = conn.execute(
                "SELECT id, superseded_by FROM assertions "
                "WHERE tenant_id = ? AND branch = ? AND superseded_by IS NOT NULL",
                (tenant_id, into),
            ).fetchall()
            with conn:
                for row in superseded_rows:
                    dest_id = assertion_id_map.get(row["superseded_by"])
                    if dest_id is None or dest_id == row["superseded_by"]:
                        continue
                    conn.execute(
                        "UPDATE assertions SET superseded_by = ? "
                        "WHERE tenant_id = ? AND branch = ? AND id = ?",
                        (dest_id, tenant_id, into, row["id"]),
                    )
            report.assertion_id_map = assertion_id_map
            rel_rows = conn.execute(
                "SELECT * FROM relations WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                (tenant_id, frm),
            ).fetchall()
            with conn:
                for row in rel_rows:
                    rel = _relation_from_row(row)
                    rel.id = origins["relation"].get(rel.id, rel.id)
                    if strip_erased_relation_sources(rel, self._erased_on(conn, tenant_id, into,
                                                                          rel.source_evidence_cids)):
                        continue  # every source it cites is erased on ``into``: nothing of it lands
                    peers = [
                        _relation_from_row(item)
                        for item in conn.execute(
                            "SELECT * FROM relations WHERE tenant_id = ? AND branch = ? "
                            "AND source = ? AND predicate = ? AND target = ? "
                            "ORDER BY valid_from, id",
                            (tenant_id, into, rel.source, rel.predicate, rel.target),
                        ).fetchall()
                    ]
                    winner, redundant = _merge_relation_overlap_component(rel, peers)
                    if winner is not None:
                        conn.execute(
                            _RELATION_UPSERT,
                            _relation_insert_values(winner),
                        )
                        for peer in redundant:
                            conn.execute(
                                "DELETE FROM relations "
                                "WHERE tenant_id = ? AND branch = ? AND id = ?",
                                (tenant_id, into, peer.id),
                            )
                        continue
                    rel.branch = into
                    id_exists = conn.execute(
                        "SELECT 1 FROM relations WHERE tenant_id = ? AND branch = ? AND id = ?",
                        (tenant_id, into, rel.id),
                    ).fetchone()
                    if id_exists is not None:
                        rel.id = new_id()
                    conn.execute(_RELATION_INSERT, _relation_insert_values(rel))
                    report.relations_added += 1
                conn.execute(
                    "INSERT INTO merge_log(tenant_id, record) VALUES (?, ?)",
                    (tenant_id, json_text(report.to_dict())),
                )
                self._audit_row(
                    conn, tenant_id, "engine", "merge", frm, report.to_dict()
                )
            return report

    def discard(self, branch: str, tenant_id: str | None = None) -> None:
        """Delete a branch and its rows, tenant-scoped.

        Guards ``main`` (``ValueError``). Deletes relations → mental models,
        observations, knowledge pages, documents → assertions → evidence (child rows before the registry row, since foreign_keys=ON),
        then prunes justifications whose ``assertion_id``/``dependency_ids`` and
        contradictions whose ``a``/``b`` reference assertion ids orphaned by the
        discard (present on no surviving branch), mirroring Local's discard body,
        then deletes the branch registry row and audits."""
        if branch == "main":
            raise ValueError("main branch cannot be discarded")
        if not tenant_id:
            raise ValueError("SqliteEngine.discard requires tenant_id")
        with self._lock:
            conn = self._connect(tenant_id)
            self._require_branch(conn, tenant_id, branch)
            with conn:
                discarded_ids = {
                    row[0]
                    for row in conn.execute(
                        "SELECT id FROM assertions WHERE tenant_id = ? AND branch = ?",
                        (tenant_id, branch),
                    )
                }
                conn.execute(
                    "DELETE FROM relations WHERE tenant_id = ? AND branch = ?",
                    (tenant_id, branch),
                )
                conn.execute(
                    "DELETE FROM branch_copies WHERE tenant_id = ? AND branch = ?",
                    (tenant_id, branch),
                )
                conn.execute(
                    "DELETE FROM mental_models WHERE tenant_id = ? AND branch = ?",
                    (tenant_id, branch),
                )
                conn.execute(
                    "DELETE FROM observations WHERE tenant_id = ? AND branch = ?",
                    (tenant_id, branch),
                )
                conn.execute(
                    "DELETE FROM knowledge_pages WHERE tenant_id = ? AND branch = ?",
                    (tenant_id, branch),
                )
                conn.execute(
                    "DELETE FROM documents WHERE tenant_id = ? AND branch = ?",
                    (tenant_id, branch),
                )
                conn.execute(
                    "DELETE FROM assertions WHERE tenant_id = ? AND branch = ?",
                    (tenant_id, branch),
                )
                conn.execute(
                    "DELETE FROM evidence WHERE tenant_id = ? AND branch = ?",
                    (tenant_id, branch),
                )
                if discarded_ids:
                    surviving = {
                        row[0]
                        for row in conn.execute(
                            "SELECT id FROM assertions WHERE tenant_id = ?",
                            (tenant_id,),
                        )
                    }
                    orphaned = discarded_ids - surviving
                    if orphaned:
                        self._prune_dangling(conn, tenant_id, orphaned)
                conn.execute(
                    "DELETE FROM branches WHERE tenant_id = ? AND name = ?",
                    (tenant_id, branch),
                )
                self._audit_row(conn, tenant_id, "engine", "discard", branch, {})

    @staticmethod
    def _prune_dangling(
        conn: sqlite3.Connection, tenant_id: str, orphaned: set[str]
    ) -> None:
        """Prune justifications/contradictions that reference orphaned assertion
        ids (Local discard parity: justification kept iff its assertion_id and
        every dependency_id survive; contradiction kept iff both a and b survive)."""
        for row in conn.execute(
            "SELECT id, record FROM justifications WHERE tenant_id = ?", (tenant_id,)
        ).fetchall():
            record = json.loads(row["record"])
            dependency_ids = set(record.get("dependency_ids") or [])
            if record.get("assertion_id") in orphaned or (dependency_ids & orphaned):
                conn.execute("DELETE FROM justifications WHERE id = ?", (row["id"],))
        for row in conn.execute(
            "SELECT id, record FROM contradictions WHERE tenant_id = ?", (tenant_id,)
        ).fetchall():
            record = json.loads(row["record"])
            if record.get("a") in orphaned or record.get("b") in orphaned:
                conn.execute("DELETE FROM contradictions WHERE id = ?", (row["id"],))

    # --- retrieve() via the shared pipeline (Task 7) -------------------------
    #
    # SqliteEngine satisfies ``pipeline.RetrievalPipelineOps`` so ``retrieve()``
    # is a thin delegation to the SAME ``run_retrieval_pipeline`` orchestrator
    # LocalMemoryEngine and PostgresEngine use (spec §4.0 — no third copy). The
    # channel searches push their candidate filter into SQL (see ``_scan_oracle``
    # / ``graph_ppr``). Every PURE pipeline helper is reused VERBATIM from
    # LocalMemoryEngine (class-attribute aliases below — the spec forbids a third
    # copy of pure pipeline logic); the store-touching helpers run Local's ACTUAL
    # bodies over a hits-scoped oracle (O(hits)) for byte-parity.
    #
    # ``_record_retrieval_access`` is a SYNCHRONOUS write-on-read, matching the
    # shipped Local/Postgres engines (test_shared_engine_contract asserts
    # read_marks["assertions"] >= 1 synchronously); the spec's async-telemetry
    # optimization is DEFERRED here — shipped-behaviour parity wins (ledger).
    retrieval_explain_channel_keys: tuple[str, str, str] = (
        "dense_hash",
        "lexical",
        "graph_ppr",
    )

    def _corroboration_for_hit_sources(
        self,
        *,
        tenant_id: str,
        branch: str,
        source_evidence_cids: Sequence[str],
    ) -> dict[str, Any]:
        cids = sorted({str(cid) for cid in source_evidence_cids if cid})
        if not cids or not tenant_id:
            return self._independent_corroboration_report_from_evidence([])
        conn = self._connect(tenant_id)
        found: dict[str, Evidence] = {}
        with self._lock:
            for row in self._rows_by_key(conn, "evidence", "cid", tenant_id, branch, cids):
                ev = _evidence_from_row(row)
                if ev.cid:
                    found[ev.cid] = ev
        rows = [found[cid] for cid in cids if cid in found]
        missing = [cid for cid in cids if cid not in found]
        return self._independent_corroboration_report_from_evidence(
            rows, missing_cids=missing
        )

    def _mmr(
        self,
        query: str,
        hits: list[Hit],
        k: int,
        filt: dict[str, Any] | None = None,
    ) -> list[Hit]:
        """Security-gated MMR over hits using batched SQL loads (zero Local oracle)."""
        wanted_ev: dict[str, dict[str, set[str]]] = {}
        wanted_assertions: dict[str, dict[str, set[str]]] = {}
        wanted_prefs: dict[str, set[str]] = {}
        wanted_obs: dict[str, dict[str, set[str]]] = {}
        wanted_kps: dict[str, dict[str, set[str]]] = {}
        stored_candidates = hits if self.adapters.reuse_stored_embeddings else ()
        for hit in stored_candidates:
            if not hit.tenant_id or not hit.id:
                continue
            if hit.kind == "evidence":
                wanted_ev.setdefault(hit.tenant_id, {}).setdefault(hit.branch, set()).add(str(hit.id))
            elif hit.kind == "assertion":
                wanted_assertions.setdefault(hit.tenant_id, {}).setdefault(hit.branch, set()).add(str(hit.id))
            elif hit.kind == "preference":
                wanted_prefs.setdefault(hit.tenant_id, set()).add(str(hit.id))
            elif hit.kind == "observation":
                wanted_obs.setdefault(hit.tenant_id, {}).setdefault(hit.branch, set()).add(str(hit.id))
            elif hit.kind == "knowledge_page":
                wanted_kps.setdefault(hit.tenant_id, {}).setdefault(hit.branch, set()).add(str(hit.id))

        ev_map: dict[tuple[str, str, str], Evidence] = {}
        a_map: dict[tuple[str, str, str], tuple[Assertion, list[float] | None]] = {}
        pref_map: dict[tuple[str, str], tuple[Preference, list[float] | None]] = {}
        obs_map: dict[tuple[str, str, str], tuple[dict[str, Any], list[float] | None]] = {}
        kp_map: dict[tuple[str, str, str], tuple[dict[str, Any], list[float] | None]] = {}

        all_tenants = (
            set(wanted_ev)
            | set(wanted_assertions)
            | set(wanted_prefs)
            | set(wanted_obs)
            | set(wanted_kps)
        )
        for tenant_id in all_tenants:
            conn = self._connect(tenant_id)
            with self._lock:
                for branch, cids in wanted_ev.get(tenant_id, {}).items():
                    for row in self._rows_by_key(conn, "evidence", "cid", tenant_id, branch, sorted(cids)):
                        ev = _evidence_from_row(row)
                        if ev.cid:
                            ev_map[(tenant_id, branch, ev.cid)] = ev
                for branch, aids in wanted_assertions.get(tenant_id, {}).items():
                    for row in self._rows_by_key(conn, "assertions", "id", tenant_id, branch, sorted(aids)):
                        a = _assertion_from_row(row)
                        a_blob = _row_vector_blob(row, embedding_space_id(self.adapters.embedding))
                        vec = unpack_embedding(a_blob) if a_blob is not None else None
                        a_map[(tenant_id, branch, a.id)] = (a, vec)
                pids = wanted_prefs.get(tenant_id)
                if pids:
                    pid_list = sorted(pids)
                    for start in range(0, len(pid_list), 500):
                        batch = pid_list[start : start + 500]
                        placeholders = ",".join("?" for _ in batch)
                        for row in conn.execute(
                            f"SELECT id, record, embedding, embedding_space FROM preferences WHERE tenant_id = ? AND id IN ({placeholders})",
                            (tenant_id, *batch),
                        ).fetchall():
                            pref = Preference.from_dict(json.loads(row["record"]))
                            p_blob = _row_vector_blob(row, embedding_space_id(self.adapters.embedding))
                            vec = unpack_embedding(p_blob) if p_blob is not None else None
                            pref_map[(tenant_id, pref.id)] = (pref, vec)
                for branch, oids in wanted_obs.get(tenant_id, {}).items():
                    for row in self._rows_by_key(conn, "observations", "observation_id", tenant_id, branch, sorted(oids)):
                        obs_dict = _observation_from_row(row).to_dict()
                        o_blob = _row_vector_blob(row, embedding_space_id(self.adapters.embedding))
                        vec = unpack_embedding(o_blob) if o_blob is not None else None
                        obs_map[(tenant_id, branch, obs_dict["observation_id"])] = (obs_dict, vec)
                for branch, kpids in wanted_kps.get(tenant_id, {}).items():
                    for row in self._rows_by_key(conn, "knowledge_pages", "page_id", tenant_id, branch, sorted(kpids)):
                        kp_dict = _page_dict_in_space(row, embedding_space_id(self.adapters.embedding))
                        k_blob = _row_vector_blob(row, embedding_space_id(self.adapters.embedding))
                        vec = unpack_embedding(k_blob) if k_blob is not None else None
                        kp_map[(tenant_id, branch, kp_dict["page_id"])] = (kp_dict, vec)

        embedder = self.adapters.embedding

        def _stored_vec(hit: Hit) -> list[float] | None:
            if hit.kind == "evidence":
                ev = ev_map.get((hit.tenant_id, hit.branch, hit.id))
                if ev is not None and ev.embedding and evidence_current_for_context(ev, filt):
                    return stored_embedding_from_record(
                        item_tenant_id=ev.tenant_id,
                        sensitivity=int(ev.sensitivity),
                        access_policy=ev.access_policy,
                        status="active",
                        erased=ev.erased,
                        embedding=ev.embedding,
                        embedding_partition=ev.metadata.get("embedding_partition"),
                        media_embedding=bool(ev.metadata.get("media_embedding")),
                        embedding_space=ev.metadata.get("embedding_space"),
                        filt=filt,
                        policy_max_sensitivity=self.policy.max_sensitivity,
                        embedder=embedder,
                    )
                return None
            if hit.kind == "assertion":
                entry = a_map.get((hit.tenant_id, hit.branch, hit.id))
                if entry is None:
                    return None
                a, vec = entry
                if a.status not in {"active", "contested"}:
                    return None
                return stored_embedding_from_record(
                    item_tenant_id=a.tenant_id,
                    sensitivity=int(a.sensitivity),
                    access_policy=a.access_policy,
                    status=a.status,
                    erased=False,
                    embedding=vec,
                    filt=filt,
                    policy_max_sensitivity=self.policy.max_sensitivity,
                    embedder=embedder,
                )
            if hit.kind == "preference":
                entry_p = pref_map.get((hit.tenant_id, hit.id))
                if entry_p is None:
                    return None
                pref, vec = entry_p
                if pref.status != "active":
                    return None
                return stored_embedding_from_record(
                    item_tenant_id=pref.tenant_id,
                    sensitivity=0,
                    access_policy=pref.access_policy,
                    status=pref.status,
                    erased=False,
                    embedding=vec,
                    filt=filt,
                    policy_max_sensitivity=self.policy.max_sensitivity,
                    embedder=embedder,
                )
            if hit.kind == "observation":
                entry_o = obs_map.get((hit.tenant_id, hit.branch, hit.id))
                if entry_o is None:
                    return None
                obs_dict, vec = entry_o
                if str(obs_dict.get("status", "active")) != "active":
                    return None
                return stored_embedding_from_record(
                    item_tenant_id=hit.tenant_id,
                    sensitivity=int(obs_dict.get("sensitivity", 0) or 0),
                    access_policy=obs_dict.get("access_policy"),
                    status="active",
                    erased=False,
                    embedding=vec,
                    filt=filt,
                    policy_max_sensitivity=self.policy.max_sensitivity,
                    embedder=embedder,
                )
            if hit.kind == "knowledge_page":
                entry_k = kp_map.get((hit.tenant_id, hit.branch, hit.id))
                if entry_k is None:
                    return None
                kp_dict, vec = entry_k
                if str(kp_dict.get("status", "active")) != "active":
                    return None
                if not vec:
                    maint = kp_dict.get("maintenance")
                    if isinstance(maint, dict) and isinstance(maint.get("embedding"), list) and maint["embedding"]:
                        vec = maint["embedding"]
                return stored_embedding_from_record(
                    item_tenant_id=hit.tenant_id,
                    sensitivity=int(kp_dict.get("sensitivity", 0) or 0),
                    access_policy=kp_dict.get("access_policy"),
                    status="active",
                    erased=False,
                    embedding=vec,
                    filt=filt,
                    policy_max_sensitivity=self.policy.max_sensitivity,
                    embedder=embedder,
                )
            return None

        def _embed_hit(hit: Hit) -> list[float] | None:
            stored = _stored_vec(hit)
            if stored is not None:
                hit.metadata["stored_embedding_used"] = True
                return stored
            if not self.adapters.embed_missing_on_read:
                return None
            partition = str(
                hit.metadata.get("embedding_partition") or VECTOR_PARTITION_PUBLIC
            )
            if partition == "none":
                return None
            hit.metadata["stored_embedding_used"] = False
            return embedder.embed(hit.text)

        return mmr_select(
            hits,
            k,
            query_vec=embed_query(embedder, query),
            embed_hit=_embed_hit,
            mmr_lambda=self.policy.mmr_lambda,
            embed_once=type(embedder) is HashingEmbeddingProvider,
        )

    def _async_access_worker_loop(
        self, q: queue.Queue[list[Hit] | threading.Event | None]
    ) -> None:
        while True:
            item = q.get()
            if item is None:
                q.task_done()
                return
            if isinstance(item, threading.Event):
                item.set()
                q.task_done()
                continue
            fences: list[threading.Event] = []
            stop_after = False
            try:
                # Drain any queued batches to coalesce writes under contention.
                merged = list(item)
                while True:
                    try:
                        nxt = q.get_nowait()
                    except queue.Empty:
                        break
                    if nxt is None:
                        stop_after = True
                        q.task_done()
                        break
                    if isinstance(nxt, threading.Event):
                        fences.append(nxt)
                        q.task_done()
                        continue
                    merged.extend(nxt)
                    q.task_done()
                # Never wait on another process's write lock while holding the
                # engine lock: try without waiting, sleep outside the lock.
                deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
                delay = 0.05
                while True:
                    try:
                        self._record_retrieval_access_sync(merged, wait=False)
                        break
                    except sqlite3.OperationalError as exc:
                        if not _is_busy_error(exc) or time.monotonic() >= deadline:
                            self.metrics.increment("sqlite.access_tracking.dropped")
                            break
                    time.sleep(delay)
                    delay = min(delay * 2, 1.0)
            except Exception:
                pass
            finally:
                for fence in fences:
                    fence.set()
                q.task_done()
            if stop_after:
                return

    def _enqueue_retrieval_access(self, hits: list[Hit]) -> None:
        with self._async_access_lock:
            if self._async_access_queue is None:
                q: queue.Queue[list[Hit] | threading.Event | None] = queue.Queue()
                t = threading.Thread(
                    target=self._async_access_worker_loop,
                    args=(q,),
                    name="mnemosyne-async-access",
                    daemon=True,
                )
                self._async_access_queue = q
                self._async_access_thread = t
                t.start()
            self._async_access_queue.put(list(hits))

    def flush_access_tracking(self, timeout: float = 5.0) -> None:
        """Block until all queued async retrieval-access updates have committed."""
        with self._async_access_lock:
            q = self._async_access_queue
            t = self._async_access_thread
        if q is None or t is None or not t.is_alive():
            return
        fence = threading.Event()
        q.put(fence)
        fence.wait(timeout=timeout)

    def _record_retrieval_access(self, hits: list[Hit]) -> dict[str, int]:
        """Write-on-read lifecycle tracking (synchronous by default for exact parity).

        When ``MNEMOSYNE_ASYNC_ACCESS_TRACKING=1`` is explicitly opted into (e.g.
        in long-lived recall daemons), lifecycle writes are dispatched to a
        background worker thread flushed cleanly on :meth:`close`.
        """
        if not hits:
            return {"assertions": 0, "evidence": 0}
        if os.environ.get("MNEMOSYNE_ASYNC_ACCESS_TRACKING") != "1":
            # A read must not stall or fail behind another process's write
            # transaction: try once without waiting, else defer the marks.
            try:
                return self._record_retrieval_access_sync(hits, wait=False)
            except sqlite3.OperationalError as exc:
                if not _is_busy_error(exc):
                    raise
                self.metrics.increment("sqlite.access_tracking.deferred")
        a_seen: set[tuple[str, str, str]] = set()
        ev_seen: set[tuple[str, str, str]] = set()
        for hit in hits:
            if hit.kind == "working":
                continue
            if hit.kind == "assertion" and hit.id and hit.tenant_id:
                a_seen.add((hit.tenant_id, hit.branch, hit.id))
            elif hit.kind == "evidence" and hit.id and hit.tenant_id:
                ev_seen.add((hit.tenant_id, hit.branch, hit.id))
            for cid in hit.provenance:
                if cid and hit.tenant_id:
                    ev_seen.add((hit.tenant_id, hit.branch, str(cid)))
        self._enqueue_retrieval_access(hits)
        return {"assertions": len(a_seen), "evidence": len(ev_seen)}

    def _record_retrieval_access_sync(
        self, hits: list[Hit], *, wait: bool = True
    ) -> dict[str, int]:
        """SYNCHRONOUS write-on-read via shared ``apply_retrieval_access_marks``.

        ``wait=False`` raises the busy ``sqlite3.OperationalError`` at once
        instead of holding the engine lock for the whole busy timeout."""
        if not hits:
            return {"assertions": 0, "evidence": 0}
        assertions_map: dict[tuple[str, str, str], Assertion] = {}
        evidence_map: dict[tuple[str, str, str], Evidence] = {}
        assertion_refs: dict[str, set[tuple[str, str]]] = {}
        for hit in hits:
            if hit.kind == "working":
                continue
            if hit.kind == "assertion" and hit.id:
                assertion_refs.setdefault(hit.tenant_id, set()).add(
                    (hit.branch, hit.id)
                )
        ev_refs: dict[str, set[tuple[str, str]]] = {}

        def _want(tenant: str, branch: str, cid: Any) -> None:
            if tenant and cid:
                ev_refs.setdefault(tenant, set()).add((branch, str(cid)))

        for hit in hits:
            if hit.kind == "working":
                continue
            if hit.kind == "evidence" and hit.id:
                _want(hit.tenant_id, hit.branch, hit.id)
            for cid in hit.provenance:
                _want(hit.tenant_id, hit.branch, cid)
        written: dict[str, dict[str, list[tuple[str, str]]]] = {}
        with self._lock, ExitStack() as txns:
            conns = [
                self._connect(tenant_id)
                for tenant_id in sorted({*assertion_refs, *ev_refs})
            ]
            # Inside a caller's transaction, keep the blocking behaviour.
            nested = any(conn.in_transaction for conn in conns)
            nowait = not wait and not nested
            try:
                for conn in conns:
                    if nowait:
                        conn.execute("PRAGMA busy_timeout=0")
                    txns.enter_context(conn)
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
            finally:
                if nowait:
                    for conn in conns:
                        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            for tenant_id, refs in assertion_refs.items():
                conn = self._connect(tenant_id)
                for branch, aid in refs:
                    row = conn.execute(
                        "SELECT * FROM assertions WHERE tenant_id = ? AND branch = ? AND id = ?",
                        (tenant_id, branch, aid),
                    ).fetchone()
                    if row is not None:
                        a = _assertion_from_row(row)
                        assertions_map[(a.tenant_id, a.branch, a.id)] = a
            for a in assertions_map.values():
                for cid in a.source_evidence_cids:
                    _want(a.tenant_id, a.branch, cid)
            for tenant_id, refs in ev_refs.items():
                conn = self._connect(tenant_id)
                for branch, cid in refs:
                    row = conn.execute(
                        "SELECT * FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ?",
                        (tenant_id, branch, cid),
                    ).fetchone()
                    if row is not None:
                        ev = _evidence_from_row(row)
                        evidence_map[(ev.tenant_id, ev.branch, ev.cid or "")] = ev
            a_before = {key: item.to_dict() for key, item in assertions_map.items()}
            ev_before = {key: item.to_dict() for key, item in evidence_map.items()}
            if LocalMemoryEngine._record_retrieval_access is not _LOCAL_RECORD_RETRIEVAL_ACCESS:
                shim = SimpleNamespace(
                    _overlays=None,
                    _read_only=False,
                    _lock=nullcontext(),
                    assertions=assertions_map,
                    evidence=evidence_map,
                    _branch_key=lambda t, b, i: (t, b, i),
                    _evidence_row=lambda t, b, c: evidence_map.get((t, b, c)),
                    _persist=lambda: None,
                )
                result = LocalMemoryEngine._record_retrieval_access(shim, hits)
            else:
                result = apply_retrieval_access_marks(hits, assertions_map, evidence_map)
            for tenant_id in {*assertion_refs, *ev_refs}:
                conn = self._connect(tenant_id)
                for key, item in assertions_map.items():
                    if item.tenant_id == tenant_id and item.to_dict() != a_before.get(
                        key
                    ):
                        self._update_assertion_row(conn, item)
                        written.setdefault(tenant_id, {}).setdefault(item.branch, []).append(
                            ("assertions", item.id)
                        )
                for key, item in evidence_map.items():
                    if item.tenant_id == tenant_id and item.to_dict() != ev_before.get(
                        key
                    ):
                        self._write_evidence_metadata(conn, item)
                        written.setdefault(tenant_id, {}).setdefault(item.branch, []).append(
                            ("evidence", item.cid or "")
                        )
        if written:
            self._refresh_scan_oracles_after_access(written, drop=nested)
        return result

    def _refresh_scan_oracles_after_access(
        self, written: dict[str, dict[str, list[tuple[str, str]]]], *, drop: bool
    ) -> None:
        """Lifecycle-only updates emit no source change rows (trigger WHEN), so patch
        this process's scan oracles from the written rows. Other processes keep
        slightly old access counters until a row really changes; nothing ranks on
        them. Inside a caller's transaction (which may roll back) drop instead."""
        with self._lock:
            for scope_key, entry in list(self._scan_oracle_memo.items()):
                tenant_id, branch, max_trust, max_sensitivity, exclude_operational, *_ = scope_key
                relevant = written.get(tenant_id, {}).get(branch)
                if not relevant:
                    continue
                if drop or not self._apply_scan_oracle_changes(
                    self._connect(tenant_id),
                    entry,
                    relevant,
                    tenant_id=tenant_id,
                    branch=branch,
                    max_trust=max_trust,
                    max_sensitivity=max_sensitivity,
                    exclude_operational=exclude_operational,
                    current_rev=entry["source_rev"],
                    fp=entry["fp"],
                ):
                    del self._scan_oracle_memo[scope_key]

    @staticmethod
    def _redact_working_digests(value: Any, placeholder_map: dict[str, str]) -> Any:
        """Redact erased working provenance and invalidate affected audit ids."""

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
                    if "id" in result:
                        result["id"] = new_id()
                return result
            if isinstance(node, list):
                return [scrub(item) for item in node]
            return node

        return scrub(redacted)

    def forget(
        self,
        tenant_id: str,
        cid: str,
        branch: str = "main",
        requested_by: str = "user",
        erasure_mode: ErasureMode | str = ErasureMode.TOMBSTONE_RECOMPUTE,
    ) -> dict[str, Any]:
        with self.source_transaction(tenant_id, branch):
            return self._forget_scoped(tenant_id, cid, branch, requested_by, erasure_mode)

    def _forget_scoped(
        self,
        tenant_id: str,
        cid: str,
        branch: str = "main",
        requested_by: str = "user",
        erasure_mode: ErasureMode | str = ErasureMode.TOMBSTONE_RECOMPUTE,
    ) -> dict[str, Any]:
        with self._source_operation(tenant_id, branch):
            result = self._forget_impl(tenant_id, cid, branch, requested_by, erasure_mode)
            if result.get("erased") and branch == "main":
                from mnemosyne.experience.runtime import LearningRuntime
                LearningRuntime(self).erase(tenant_id, cid)
            if result.get("erased"):
                self._after_source_commit(self._purge_erased_embedding_cache)
                from mnemosyne.mental_model_sources import purge_source_snapshot_caches
                self._after_source_commit(lambda: purge_source_snapshot_caches(self, tenant_id))

                def truncate_wal() -> None:
                    # The WAL still holds the pre-forget pages. Best effort: a reader that keeps a
                    # snapshot open makes this wait busy_timeout and leaves them to the next checkpoint.
                    try:
                        self._connect(tenant_id).execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                    except sqlite3.OperationalError:
                        pass  # forget is already committed; it must not fail on housekeeping

                self._after_source_commit(truncate_wal)
            return result

    def _forget_impl(
        self,
        tenant_id: str,
        cid: str,
        branch: str = "main",
        requested_by: str = "user",
        erasure_mode: ErasureMode | str = ErasureMode.TOMBSTONE_RECOMPUTE,
    ) -> dict[str, Any]:
        """Erase evidence + cascade, byte-parity with ``LocalMemoryEngine.forget``.

        A direct SQL port of ``PostgresEngine.forget`` (the derived-evidence plan is
        the shared engine-independent ``_engine_custody.derived_evidence_forget_plan``
        with ``legal_blind=True`` on a legal shred):

        * ``tombstone_recompute`` — ``UPDATE evidence SET content='', erased=1`` on the
          target + its derived footprint (every other column, incl. the cid, is kept;
          the erased row IS the replay blocklist ``append_evidence`` probes).
        * ``hard_delete_legal`` — ``DELETE`` those rows outright.

        Cascade asymmetry mirrors Local exactly: assertions/relations are
        branch-scoped, preferences/entities tenant-scoped. An operator (non-``legal``)
        hard delete is refused (``min_corroboration_for_delete``) when it would strand
        an active assertion below the corroboration floor. Erasure propagation:
        the embedding cache is purged for every affected cid (both modes, privacy
        class 13), the branch's cached-PPR rows are dropped (targeted invalidation —
        ``evidence_fts`` self-syncs via its UPDATE/DELETE triggers; the relations
        watermark self-invalidates the rest), the deletion_log records an HMAC id for
        hard deletes (spec §7 invariant 13; the cid is kept for tombstones), and the
        CID journal is tombstoned/purged per affected cid AFTER commit so a
        journal-rebuild stays byte-equivalent to a ledger-rebuild.

        BRANCH SCOPE (Local-match, ledgered): Local/Postgres both scope the
        evidence/assertion/relation cascade to the single ``branch`` argument (the
        spec §4.2 ideal is erase-across-all-branches). This port MATCHES the shipped
        oracle rather than diverging; the spec>shipped gap is recorded in the Task-9
        report."""
        self._passage_bm25_index = None
        mode = ErasureMode(erasure_mode)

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
            "erased_derived_evidence": [],
            "retained_derived_evidence": [],
            "trimmed_derived_evidence": [],
            "removed_working_items": [],
            "trimmed_working_items": [],
            "retracted_observations": [],
            "erased_knowledge_pages": [],
        }
        with self._lock:
            conn = self._connect(tenant_id)
            with self._source_write(conn):
                target = conn.execute(
                    "SELECT cid, source_type, trust_tier, capability_tags, metadata, user_id "
                    "FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ?",
                    (tenant_id, branch, cid),
                ).fetchone()
                if target is None:
                    return {"erased": False, "reason": "evidence_not_found", "cid": cid, "erasure_mode": mode.value}
                if self._journal_dir is not None:
                    CIDJournal(self._journal_dir / journal_filename(tenant_id)).validate_owner(tenant_id)
                candidate_rows = conn.execute(
                    "SELECT cid, metadata, source_type FROM evidence "
                    "WHERE tenant_id = ? AND branch = ? AND erased = 0 AND cid <> ? ORDER BY rowid",
                    (tenant_id, branch, cid),
                ).fetchall()
                candidates = [
                    (row["cid"], json.loads(row["metadata"] or "{}"))
                    for row in candidate_rows
                ]
                cascade_metadata: dict[str, dict[str, Any]] = {
                    cid: {
                        **json.loads(target["metadata"] or "{}"),
                        "source_type": target["source_type"],
                    }
                }
                for row in candidate_rows:
                    cascade_metadata[row["cid"]] = {
                        **json.loads(row["metadata"] or "{}"),
                        "source_type": row["source_type"] or "",
                    }
                legal_blind = (
                    mode is ErasureMode.HARD_DELETE_LEGAL and requested_by == "legal"
                )
                derived_cids, retained_metadata = derived_evidence_forget_plan(
                    cid,
                    candidates,
                    legal_blind=legal_blind,
                    source_types={
                        key: str(value.get("source_type") or "")
                        for key, value in cascade_metadata.items()
                    },
                )
                affected_cids = {cid, *derived_cids}
                propagated["erased_derived_evidence"] = derived_cids
                if mode is ErasureMode.HARD_DELETE_LEGAL and requested_by != "legal":
                    minimum = self.policy.min_corroboration_for_delete
                    blocking: list[str] = []
                    for row in conn.execute(
                        "SELECT id, source_evidence_cids FROM assertions "
                        "WHERE tenant_id = ? AND branch = ? AND status = 'active' ORDER BY rowid",
                        (tenant_id, branch),
                    ).fetchall():
                        sources = set(json.loads(row["source_evidence_cids"] or "[]"))
                        if (
                            sources
                            and sources <= affected_cids
                            and len(sources) < minimum
                        ):
                            blocking.append(row["id"])
                    if blocking:
                        return {
                            "erased": False,
                            "reason": "min_corroboration_for_delete",
                            "cid": cid,
                            "erasure_mode": mode.value,
                            "min_corroboration_for_delete": minimum,
                            "blocking_assertions": blocking,
                        }
                working_rows = conn.execute(
                    "SELECT * "
                    "FROM working_memory WHERE tenant_id = ? ORDER BY session_id, item_id",
                    (tenant_id,),
                ).fetchall()
                working_removals: list[dict[str, str]] = []
                working_trims: list[tuple[dict[str, str], dict[str, Any]]] = []
                for row in working_rows:
                    evidence_ids = json.loads(row["evidence_ids"] or "[]")
                    surviving = [
                        item for item in evidence_ids if item not in affected_cids
                    ]
                    if len(surviving) == len(evidence_ids):
                        continue
                    descriptor = {
                        "tenant_id": row["tenant_id"],
                        "session_id": row["session_id"],
                        "item_id": row["item_id"],
                    }
                    if not surviving:
                        working_removals.append(descriptor)
                        continue
                    values = _working_payload(_working_from_row(row))
                    values["evidence_ids"] = surviving
                    self._working_provenance(conn, values)
                    working_trims.append((descriptor, values))
                propagated["removed_working_items"] = working_removals
                propagated["trimmed_working_items"] = [
                    descriptor for descriptor, _ in working_trims
                ]
                propagated["retained_derived_evidence"] = sorted(retained_metadata)
                propagated["trimmed_derived_evidence"] = list(
                    propagated["retained_derived_evidence"]
                )
                retained_cascade_metadata = {
                    retained_cid: {
                        **dict(metadata),
                        "source_type": cascade_metadata.get(retained_cid, {}).get(
                            "source_type", ""
                        ),
                    }
                    for retained_cid, metadata in retained_metadata.items()
                }
                propagated["standing_cascade"] = standing_erasure_cascade_report(
                    source_cid=cid,
                    erasure_mode=mode.value,
                    affected_cids=affected_cids
                    | set(propagated["retained_derived_evidence"]),
                    erased_derived_cids=derived_cids,
                    retained_metadata_by_cid=retained_cascade_metadata,
                    metadata_by_cid=cascade_metadata,
                )
                affected_order = [cid, *derived_cids]
                # Capture original content/user before erasing (needed for the
                # tombstone journal salted-hash — the UPDATE nulls content).
                originals: dict[str, tuple[str, str]] = {}
                original_metadata: dict[str, str] = {}
                if affected_order:
                    placeholders = ",".join("?" for _ in affected_order)
                    for row in conn.execute(
                        f"SELECT cid, content, user_id, metadata FROM evidence "
                        f"WHERE tenant_id = ? AND branch = ? AND cid IN ({placeholders})",
                        (tenant_id, branch, *affected_order),
                    ).fetchall():
                        originals[row["cid"]] = (
                            row["content"] or "",
                            row["user_id"] or "",
                        )
                        original_metadata[row["cid"]] = row["metadata"] or "{}"
                if mode is ErasureMode.HARD_DELETE_LEGAL:
                    for affected_cid in affected_order:
                        conn.execute(
                            "DELETE FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ?",
                            (tenant_id, branch, affected_cid),
                        )
                else:
                    for affected_cid in affected_order:
                        conn.execute(
                            "UPDATE evidence SET content = '', erased = 1, embedding = NULL, temporal_anchors = '', temporal_intervals = '[]', "
                            "metadata = ? WHERE tenant_id = ? AND branch = ? AND cid = ?",
                            (
                                json_text(erased_metadata(json.loads(original_metadata.get(affected_cid, "{}")))),
                                tenant_id,
                                branch,
                                affected_cid,
                            ),
                        )
                for retained_cid, metadata in retained_metadata.items():
                    conn.execute(
                        "UPDATE evidence SET metadata = ? WHERE tenant_id = ? AND branch = ? AND cid = ?",
                        (
                            json_text(metadata),
                            tenant_id,
                            branch,
                            retained_cid,
                        ),
                    )
                # Assertions (branch-scoped): trim surviving sources or retract.
                self._invalidate_mental_models(conn, tenant_id, branch, affected_cids)
                self._scrub_document_records(conn, tenant_id, branch, affected_cids)
                dependent_relations = set()
                for row in conn.execute(
                    "SELECT id, source_evidence_cids, calibration, subject, predicate, object FROM assertions "
                    "WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                    (tenant_id, branch),
                ).fetchall():
                    sources = json.loads(row["source_evidence_cids"] or "[]")
                    if not affected_cids.intersection(sources):
                        continue
                    calibration = json.loads(row["calibration"] or "{}")
                    conjunctive = calibration.get("source_dependency_mode") == "all" or bool(calibration.get("coreference"))
                    if conjunctive:
                        dependent_relations.add((row["subject"], row["predicate"], row["object"], frozenset(sources)))
                    surviving = [item for item in sources if item not in affected_cids]
                    if surviving and not conjunctive:
                        live = dict(conn.execute(
                            "SELECT cid, content FROM evidence WHERE tenant_id = ? AND branch = ? "
                            "AND erased = 0 AND cid IN (SELECT value FROM json_each(?))",
                            (tenant_id, branch, json_text(surviving)),
                        ).fetchall())
                        conn.execute(
                            "UPDATE assertions SET source_evidence_cids = ?, calibration = ? "
                            "WHERE tenant_id = ? AND branch = ? AND id = ?",
                            (json_text(surviving), json_text(trimmed_calibration(calibration, surviving, live)),
                             tenant_id, branch, row["id"]),
                        )
                        propagated["trimmed_assertions"].append(row["id"])
                    else:
                        # A belief with no source left must not keep the erased text (object, quote).
                        conn.execute(
                            "UPDATE assertions SET status = 'retracted', expired_at = ?, source_evidence_cids = ?, "
                            "subject = '[erased]', predicate = 'erased', object = '[erased]', scope = '{}', calibration = ?, embedding = NULL "
                            "WHERE tenant_id = ? AND branch = ? AND id = ?",
                            (
                                dt_to_json(utc_now()),
                                json_text([]),
                                json_text({"dependency_erased": True}),
                                tenant_id,
                                branch,
                                row["id"],
                            ),
                        )
                        propagated["retracted_assertions"].append(row["id"])
                # Preferences (tenant-scoped): rehydrate to keep the record byte-shape.
                for row in conn.execute(
                    "SELECT id, record FROM preferences WHERE tenant_id = ? ORDER BY rowid",
                    (tenant_id,),
                ).fetchall():
                    pref = Preference.from_dict(json.loads(row["record"]))
                    sources = list(pref.source_evidence_cids)
                    if not affected_cids.intersection(sources):
                        continue
                    surviving = [item for item in sources if item not in affected_cids]
                    if surviving:
                        pref.source_evidence_cids = surviving
                        propagated["trimmed_preferences"].append(pref.id)
                        conn.execute(
                            "UPDATE preferences SET record = ? WHERE id = ?",
                            (json_text(pref.to_dict()), pref.id),
                        )
                    else:
                        pref.status = "retracted"
                        pref.valid_to = utc_now()
                        pref.source_evidence_cids = []
                        pref.statement = "[erased]"
                        pref.scope = {}
                        pref.exceptions = {}
                        propagated["retracted_preferences"].append(pref.id)
                        conn.execute(
                            "UPDATE preferences SET record = ?, embedding = NULL WHERE id = ?",
                            (json_text(pref.to_dict()), pref.id),
                        )
                # Observations (any status) citing an affected source: retract and blank.
                for row in conn.execute(
                    "SELECT * FROM observations WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                    (tenant_id, branch),
                ).fetchall():
                    obs = _observation_from_row(row)
                    if not erase_observation_for_sources(obs, affected_cids):
                        continue
                    propagated["retracted_observations"] += self._erase_observations(
                        conn, tenant_id, branch, [obs.observation_id])
                # Hand-made knowledge pages citing an affected source or retracted observation.
                for page in erase_manual_knowledge_pages(
                    [_knowledge_page_from_row(r).to_dict() for r in conn.execute(
                        "SELECT * FROM knowledge_pages WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                        (tenant_id, branch))],
                    affected_cids, set(propagated["retracted_observations"]),
                ):
                    conn.execute(
                        "UPDATE knowledge_pages SET title = ?, content_markdown = '', maintenance = '{}', "
                        "source_evidence_cids = ?, source_observation_ids = ?, version = ?, status = ?, "
                        "updated_at = ?, embedding = NULL WHERE tenant_id = ? AND branch = ? AND page_id = ?",
                        (page["title"], json_text(page["source_evidence_cids"]),
                         json_text(page["source_observation_ids"]), page["version"], page["status"],
                         page["updated_at"], tenant_id, branch, page["page_id"]),
                    )
                    propagated["erased_knowledge_pages"].append(page["page_id"])
                # Relations (branch-scoped).
                for row in conn.execute(
                    "SELECT id, source_evidence_cids, source, predicate, target FROM relations "
                    "WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                    (tenant_id, branch),
                ).fetchall():
                    sources = json.loads(row["source_evidence_cids"] or "[]")
                    if not affected_cids.intersection(sources):
                        continue
                    conjunctive = (row["source"], row["predicate"], row["target"], frozenset(sources)) in dependent_relations
                    surviving = [item for item in sources if item not in affected_cids]
                    if surviving and not conjunctive:
                        conn.execute(
                            "UPDATE relations SET source_evidence_cids = ? "
                            "WHERE tenant_id = ? AND branch = ? AND id = ?",
                            (json_text(surviving), tenant_id, branch, row["id"]),
                        )
                        propagated["trimmed_relations"].append(row["id"])
                    else:
                        conn.execute(
                            "UPDATE relations SET valid_to = ?, source_evidence_cids = ?, "
                            "source = '[erased]', predicate = 'erased', target = '[erased]' "
                            "WHERE tenant_id = ? AND branch = ? AND id = ?",
                            (
                                dt_to_json(utc_now()),
                                json_text([]),
                                tenant_id,
                                branch,
                                row["id"],
                            ),
                        )
                        propagated["expired_relations"].append(row["id"])
                propagated["reinstated_assertions"] = []
                retracted_ids = set(propagated["retracted_assertions"])
                # Only an erased update can leave a predecessor to reopen.
                branch_assertions = [_assertion_from_row(row) for row in conn.execute(
                    "SELECT * FROM assertions WHERE tenant_id = ? AND branch = ? ORDER BY rowid", (tenant_id, branch),
                ).fetchall()] if retracted_ids else []
                for assertion in reinstate_after_erasure(retracted_ids, branch_assertions):
                    closed_at = assertion.valid_to
                    assertion.status, assertion.valid_to, assertion.superseded_by = "active", None, None
                    self._update_assertion_row(conn, assertion)
                    for row in conn.execute(
                        "SELECT * FROM relations WHERE tenant_id = ? AND branch = ? AND valid_to IS NOT NULL ORDER BY rowid",
                        (tenant_id, branch),
                    ).fetchall():
                        relation = _relation_from_row(row)
                        if relation_closed_with(assertion, closed_at, relation):
                            relation.valid_to = None
                            conn.execute(_RELATION_UPSERT, _relation_insert_values(relation))
                    propagated["reinstated_assertions"].append(assertion.id)
                    self._audit_row(conn, tenant_id, "engine", "upsert_assertion.reinstated_after_erasure", assertion.id,
                                    {"source_evidence_cids": list(assertion.source_evidence_cids)},
                                    source="assertion", trust_tier=assertion.trust_tier)
                # Entities (tenant-scoped, plain dict record).
                for row in conn.execute(
                    "SELECT canonical, record FROM entities WHERE tenant_id = ? ORDER BY rowid",
                    (tenant_id,),
                ).fetchall():
                    record = json.loads(row["record"])
                    sources = list(record.get("source_evidence_cids") or [])
                    if not sources or not affected_cids.intersection(sources):
                        continue
                    surviving = [item for item in sources if item not in affected_cids]
                    if surviving:
                        record["source_evidence_cids"] = surviving
                        record["updated_at"] = utc_now().isoformat()
                        conn.execute(
                            "UPDATE entities SET record = ? WHERE tenant_id = ? AND canonical = ?",
                            (json_text(record), tenant_id, row["canonical"]),
                        )
                        propagated["trimmed_entities"].append(record["canonical"])
                    else:
                        conn.execute(
                            "DELETE FROM entities WHERE tenant_id = ? AND canonical = ?",
                            (tenant_id, row["canonical"]),
                        )
                        propagated["removed_entities"].append(record["canonical"])
                # Intentions (tenant-scoped, matching Local's
                # ``for intention_key, intention in list(self.intentions.items())``
                # cascade at engine.py 2858-2864): drop every intention whose
                # evidence_ids intersect the affected cid set. The record JSON's
                # evidence_ids list is parsed for the intersection test; the
                # deleted intention_id is appended to propagated. No audit row
                # is emitted for the cascade itself (Local emits none either —
                # the ``forget`` audit row carries the propagated dict).
                for row in conn.execute(
                    "SELECT intention_id, record FROM intentions WHERE tenant_id = ? ORDER BY rowid",
                    (tenant_id,),
                ).fetchall():
                    record = json.loads(row["record"])
                    sources = set(record.get("evidence_ids") or [])
                    if affected_cids.intersection(sources):
                        conn.execute(
                            "DELETE FROM intentions WHERE tenant_id = ? AND intention_id = ?",
                            (tenant_id, row["intention_id"]),
                        )
                        propagated["removed_intentions"].append(row["intention_id"])
                for descriptor in propagated["removed_working_items"]:
                    conn.execute(
                        "DELETE FROM working_memory "
                        "WHERE tenant_id = ? AND session_id = ? AND item_id = ?",
                        (
                            descriptor["tenant_id"],
                            descriptor["session_id"],
                            descriptor["item_id"],
                        ),
                    )
                for descriptor, values in working_trims:
                    conn.execute(
                        "UPDATE working_memory SET evidence_ids = ?, capability_tags = ?, "
                        "sensitivity = ?, access_policy = ? "
                        "WHERE tenant_id = ? AND session_id = ? AND item_id = ?",
                        (
                            json_text(values["evidence_ids"]),
                            json_text(values["capability_tags"]),
                            values["sensitivity"],
                            json_text(values["access_policy"]),
                            descriptor["tenant_id"],
                            descriptor["session_id"],
                            descriptor["item_id"],
                        ),
                    )
                from mnemosyne.erasure_ids import (
                    audit_custody_names, redact_source_audit_payload, rekey_audit_custody,
                )
                audit_targets = {identifier for name in (
                    "retracted_assertions", "trimmed_assertions", "expired_relations", "trimmed_relations",
                    "retracted_preferences", "trimmed_preferences",
                    "retracted_observations", "erased_knowledge_pages",
                ) for identifier in propagated[name]}
                # Rows whose working-memory custody names an erased source:
                # erasing the payload removes that list, and a legal hard
                # delete still has to re-key them.
                custody_rows: set[int] = set()
                for row in conn.execute(
                    "SELECT seq, record FROM audit_log WHERE tenant_id = ?", (tenant_id,),
                ).fetchall():
                    record = json.loads(row["record"])
                    if audit_custody_names(record, affected_cids):
                        custody_rows.add(row["seq"])
                    if record.get("op") == "forget":
                        # An erasure's own record is its custody report (ids,
                        # never source text): a forget spanning several branches
                        # must not wipe the report of the previous one.
                        continue
                    diff = redact_source_audit_payload(
                        record.get("diff", {}), affected_cids,
                        target_affected=record.get("target_id") in audit_targets, branch=branch,
                    )
                    if diff != record.get("diff", {}):
                        record["diff"] = diff
                        conn.execute("UPDATE audit_log SET record = ? WHERE seq = ?",
                                     (json_text(record), row["seq"]))
                # deletion_log — spec §7 invariant 13: NO retained record for a hard
                # delete may carry the erased cid (deletion evidence_cid, the
                # provenance/standing-cascade refs inside `propagated`, or the audit
                # target_id). Redact every retained copy with one per-erasure
                # placeholder map (stable within the record, non-recomputable); the
                # dict RETURNED to the caller keeps the real cids. A tombstone keeps
                # the cid (the row still exists as the replay blocklist).
                if mode is ErasureMode.HARD_DELETE_LEGAL:
                    placeholder_map = build_erasure_placeholder_map(
                        {cid, *derived_cids}, tenant_id
                    )
                    stored_propagated = redact_erased_cids(propagated, placeholder_map)
                    for table in ("audit_log", "deletion_log", "merge_log"):
                        for row in conn.execute(
                            f"SELECT seq, record FROM {table}"
                        ).fetchall():
                            redacted = self._redact_working_digests(
                                json.loads(row["record"]), placeholder_map
                            )
                            if table == "audit_log" and row["seq"] in custody_rows:
                                redacted = rekey_audit_custody(redacted, new_id())
                            conn.execute(
                                f"UPDATE {table} SET record = ? WHERE seq = ?",
                                (json_text(redacted), row["seq"]),
                            )
                    deletion_record_cid = erasure_deletion_record_id(
                        cid, tenant_id, target["user_id"] or ""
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
                conn.execute(
                    "INSERT INTO deletion_log(tenant_id, record) VALUES (?, ?)",
                    (tenant_id, json_text(entry)),
                )
                self._audit_row(
                    conn,
                    tenant_id,
                    requested_by,
                    "forget",
                    audit_target_id,
                    {
                        **stored_propagated,
                        "erasure_mode": mode.value,
                        "source_type": target["source_type"],
                    },
                    source=target["source_type"],
                    trust_tier=target["trust_tier"],
                    capability_tags=json.loads(target["capability_tags"] or "[]"),
                )
                # Erasure propagation (both modes): purge every affected cid's cached
                # vector, then drop this branch's cached-PPR payloads (targeted — no
                # full projection rebuild; the relations watermark handles the rest).
                for affected_cid in affected_order:
                    self._purge_embedding_cache_row(conn, tenant_id, affected_cid)
                conn.execute(
                    "DELETE FROM graph_ppr_cache WHERE tenant_id = ? AND branch = ?",
                    (tenant_id, branch),
                )

            # Journal AFTER commit (append-parity): tombstone keeps a salted-hash
            # marker per affected cid; a hard delete purges the lines outright.
            def committed_effects():
                journal_steps = 0.0
                first_error: BaseException | None = None
                if self._journal_dir is not None:
                    journal = CIDJournal(
                        self._journal_dir / journal_filename(tenant_id)
                    )
                    erased_at = utc_now().isoformat()
                    for affected_cid in affected_order:
                        try:
                            # Journals are tenant-wide, while erasure is scoped
                            # to this branch. Preserve surviving branch content.
                            live_copy = conn.execute(
                                "SELECT 1 FROM evidence WHERE tenant_id = ? AND cid = ? "
                                "AND erased = 0 LIMIT 1",
                                (tenant_id, affected_cid),
                            ).fetchone()
                            if live_copy is not None:
                                continue
                            if mode is ErasureMode.HARD_DELETE_LEGAL:
                                journal.purge(affected_cid, tenant_id=tenant_id)
                            else:
                                original_content, original_user = originals.get(
                                    affected_cid, ("", "")
                                )
                                journal.tombstone(
                                    affected_cid,
                                    salted_hash=erasure_tombstone_hash(
                                        original_content, tenant_id, original_user
                                    ),
                                    erased_at=erased_at,
                                    tenant_id=tenant_id,
                                )
                            journal_steps += 1.0
                        except BaseException as error:
                            # A failed source purge must not skip its derived
                            # records. Surface the first error after all attempts.
                            if first_error is None:
                                first_error = error
                self.metrics.increment("sqlite.erasure.propagations")
                self.metrics.observe(
                    "sqlite.erasure.propagation.cache_purges",
                    float(len(affected_order)),
                )
                self.metrics.observe(
                    "sqlite.erasure.propagation.journal_steps", journal_steps
                )
                if first_error is not None:
                    raise first_error

            self._after_source_commit(committed_effects)
        # Erasure / deletion-propagation signal (§3): an erasure produces a
        # traceable propagation log — the deletion_log entry plus the crypto-shred
        # / transitive-invalidation steps across derived projections. Surface the
        # cache-purge and journal (compaction/tombstone) step counts so a purge is
        # observable live, distinct from the returned `propagated` cascade dict
        # (which stays byte-parity with Local/Postgres — no new keys added there).
        return {
            "erased": True,
            "cid": cid,
            "erasure_mode": mode.value,
            "propagated": propagated,
        }

    # --- prospective memory (Phase 2, exact Local parity) --------------------
    #
    # The four Protocol methods below mirror ``LocalMemoryEngine``'s Phase-1
    # exact_time semantics byte-for-byte: the same provenance, trust-ceiling,
    # write-taint, tenant-scope, cancellation-ownership, and idempotent-fire
    # invariants, the same canonical audit ``diff`` shape, and the same
    # deterministic firing key ``(tenant_id, intention_id, 'fire')`` so a
    # replay cannot mint a second receipt. Atomicity is the SQLite
    # ``with conn:`` transaction — audit append and status transition share one
    # commit, matching Local's ``_persist``-under-``_lock`` coupling.

    def _intention_provenance_rows(
        self, conn: sqlite3.Connection, intention: Intention
    ) -> list[Evidence]:
        """SQLite port of ``LocalMemoryEngine._intention_provenance``: resolve
        every evidence_id to a live, same-tenant, same-user evidence row and
        enforce the trust ceiling + write-taint rails. Raises the same
        ``ValueError`` / ``PermissionError`` messages as Local so shared
        rejection tests pass unchanged."""
        evidence: list[Evidence] = []
        for cid in intention.evidence_ids:
            row = conn.execute(
                "SELECT * FROM evidence "
                "WHERE tenant_id = ? AND branch = 'main' AND cid = ?",
                (intention.tenant_id, cid),
            ).fetchone()
            if row is None or row["erased"] or row["retired_at"] is not None:
                raise ValueError(
                    f"evidence {cid!r} is missing or outside the intention tenant"
                )
            source = _evidence_from_row(row)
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

    def _intention_rows(
        self, conn: sqlite3.Connection, tenant_id: str
    ) -> dict[tuple[str, str], Intention]:
        rows = conn.execute(
            "SELECT record FROM intentions WHERE tenant_id = ? ORDER BY intention_id",
            (tenant_id,),
        ).fetchall()
        return {
            (intention.tenant_id, intention.intention_id): intention
            for row in rows
            for intention in [Intention.from_dict(json.loads(row["record"]))]
        }

    def schedule_intention(
        self, intention: Intention, *, idempotent: bool = False
    ) -> str:
        """Store an intention after tenant, provenance, trust, and taint checks."""
        intention = canonicalize_intention(intention, require_scheduled=True)
        with self._lock:
            conn = self._connect(intention.tenant_id)
            conn.execute("BEGIN IMMEDIATE")
            try:
                if idempotent:
                    # ponytail: audit JSON scan; index operation/target if retry volume warrants it.
                    rows = conn.execute(
                        "SELECT record FROM audit_log WHERE tenant_id = ?",
                        (intention.tenant_id,),
                    )
                    creation_diffs = [
                        record["diff"]
                        for row in rows
                        for record in [json.loads(row["record"])]
                        if record.get("op") == "schedule_intention"
                        and record.get("target_id") == intention.intention_id
                    ]
                    if (
                        conn.execute(
                            "SELECT 1 FROM intentions WHERE tenant_id = ? AND intention_id = ?",
                            (intention.tenant_id, intention.intention_id),
                        ).fetchone()
                        is not None
                    ):
                        self._intention_provenance_rows(conn, intention)
                        validate_intention_retry(intention, creation_diffs)
                        conn.commit()
                        return intention.intention_id
                    if creation_diffs:
                        raise ValueError("cannot retry a removed intention")
                receipt = conn.execute(
                    "SELECT 1 FROM intention_fire_receipts "
                    "WHERE tenant_id = ? AND intention_id = ?",
                    (intention.tenant_id, intention.intention_id),
                ).fetchone()
                if receipt is not None:
                    raise ValueError(
                        f"intention {intention.intention_id!r} already has a durable firing receipt"
                    )
                existing = conn.execute(
                    "SELECT 1 FROM intentions WHERE tenant_id = ? AND intention_id = ?",
                    (intention.tenant_id, intention.intention_id),
                ).fetchone()
                if existing is not None:
                    raise ValueError(
                        f"intention {intention.intention_id!r} already exists"
                    )
                tenant_intentions = self._intention_rows(conn, intention.tenant_id)
                validate_intention_dependencies(intention, tenant_intentions)
                provenance = self._intention_provenance_rows(conn, intention)
                trust_tier, capability_tags = intention_audit_context(provenance)
                conn.execute(
                    "INSERT INTO intentions(tenant_id, intention_id, status, due_at, record) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        intention.tenant_id,
                        intention.intention_id,
                        intention.status,
                        dt_to_json(intention.due_at),
                        json_text(intention.to_dict()),
                    ),
                )
                self._audit_row(
                    conn,
                    intention.tenant_id,
                    intention.agent_id,
                    "schedule_intention",
                    intention.intention_id,
                    intention_audit_diff(intention, status=intention.status),
                    source="prospective_memory",
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            return intention.intention_id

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
            conn = self._connect(tenant_id)
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT record FROM intentions WHERE tenant_id = ? AND intention_id = ?",
                    (tenant_id, intention_id),
                ).fetchone()
                if row is None:
                    raise KeyError(intention_id)
                current = Intention.from_dict(json.loads(row["record"]))
                previous_diffs = []
                if idempotency_key is not None:
                    previous_diffs = [
                        record["diff"]
                        for item in conn.execute(
                            "SELECT record FROM audit_log WHERE tenant_id = ?",
                            (tenant_id,),
                        )
                        for record in [json.loads(item["record"])]
                        if record.get("op") == "cancel_intention"
                        and record.get("target_id") == intention_id
                    ]
                intention, receipt, replay = prepare_intention_cancel(
                    current,
                    cancelled_by=cancelled_by,
                    session_id=session_id,
                    expected_revision=expected_revision,
                    idempotency_key=idempotency_key,
                    previous_diffs=previous_diffs,
                )
                if replay:
                    self._intention_provenance_rows(conn, current)
                    conn.commit()
                    return
                if intention == current and receipt is None:
                    conn.commit()
                    return
                was_scheduled = current.status == "scheduled"
                provenance = self._intention_provenance_rows(conn, intention)
                trust_tier, capability_tags = intention_audit_context(provenance)
                cursor = conn.execute(
                    "UPDATE intentions SET status = ?, record = ? "
                    "WHERE tenant_id = ? AND intention_id = ? AND status = ?",
                    (
                        intention.status,
                        json_text(intention.to_dict()),
                        tenant_id,
                        intention_id,
                        current.status,
                    ),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(
                        "intention cancellation lost its state transition"
                    )
                if was_scheduled or receipt is not None:
                    self._audit_row(
                        conn,
                        tenant_id,
                        cancelled_by,
                        "cancel_intention",
                        intention_id,
                        build_cancel_audit_diff(intention, receipt),
                        source="prospective_memory",
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                    )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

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
            conn = self._connect(tenant_id)
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT record FROM intentions WHERE tenant_id = ? AND intention_id = ?",
                    (tenant_id, intention_id),
                ).fetchone()
                if row is None:
                    raise KeyError(intention_id)
                current = Intention.from_dict(json.loads(row["record"]))
                previous_diffs = []
                if idempotency_key is not None:
                    previous_diffs = [
                        record["diff"]
                        for item in conn.execute(
                            "SELECT record FROM audit_log WHERE tenant_id = ?",
                            (tenant_id,),
                        )
                        for record in [json.loads(item["record"])]
                        if record.get("op") == "update_intention"
                        and record.get("target_id") == intention_id
                    ]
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
                provenance = self._intention_provenance_rows(conn, updated)
                if replay or (updated == current and receipt is None):
                    conn.commit()
                    return copy.deepcopy(current)
                trust_tier, capability_tags = intention_audit_context(provenance)
                cursor = conn.execute(
                    "UPDATE intentions SET due_at = ?, record = ? "
                    "WHERE tenant_id = ? AND intention_id = ? AND status = 'scheduled'",
                    (
                        dt_to_json(updated.due_at),
                        json_text(updated.to_dict()),
                        tenant_id,
                        intention_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("intention update lost its scheduled transition")
                self._audit_row(
                    conn,
                    tenant_id,
                    user_id,
                    "update_intention",
                    intention_id,
                    build_update_audit_diff(updated, receipt),
                    source="prospective_memory",
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                )
                conn.commit()
                return copy.deepcopy(updated)
            except BaseException:
                conn.rollback()
                raise

    def _has_retired_intention_sources(
        self, conn: sqlite3.Connection, tenant_id: str, item: Intention
    ) -> bool:
        for cid in item.evidence_ids:
            row = conn.execute(
                "SELECT retired_at, document_segment_id, erased, user_id FROM evidence "
                "WHERE tenant_id = ? AND branch = 'main' AND cid = ?",
                (tenant_id, cid),
            ).fetchone()
            if row is not None and (
                row["retired_at"] is not None
                or (
                    row["document_segment_id"] is not None
                    and (row["erased"] or row["user_id"] != item.user_id)
                )
            ):
                return True
        return False

    def evaluate_due_intentions(
        self,
        tenant_id: str,
        *,
        evaluated_at: datetime,
        trigger_context: TriggerEvaluationContext,
        operating_point: ProspectiveOperatingPoint,
    ) -> list[Intention]:
        """Fire satisfied intentions once in deterministic order."""
        evaluated_at = validate_intention_evaluation_inputs(
            tenant_id,
            evaluated_at=evaluated_at,
            trigger_context=trigger_context,
            operating_point=operating_point,
        )
        with self._lock:
            conn = self._connect(tenant_id)
            conn.execute("BEGIN IMMEDIATE")
            try:
                tenant_intentions = self._intention_rows(conn, tenant_id)
                evaluated_at_utc = evaluated_at

                def _apply_fire(
                    fired_occurrence: Intention,
                    stored: Intention,
                    occurrence: int,
                    fire_diff: dict[str, Any],
                    event_id: str,
                    trust_tier: int | None,
                    capability_tags: list[str],
                ) -> bool:
                    cursor = conn.execute(
                        "UPDATE intentions SET status = ?, due_at = ?, record = ? "
                        "WHERE tenant_id = ? AND intention_id = ? AND status = 'scheduled'",
                        (
                            stored.status,
                            dt_to_json(stored.due_at),
                            json_text(stored.to_dict()),
                            tenant_id,
                            fired_occurrence.intention_id,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise RuntimeError(
                            "intention firing lost its scheduled transition"
                        )
                    conn.execute(
                        "INSERT INTO intention_fire_receipts "
                        "(event_id, tenant_id, intention_id, occurred_at) VALUES (?, ?, ?, ?)",
                        (
                            event_id,
                            tenant_id,
                            fired_occurrence.intention_id,
                            dt_to_json(evaluated_at_utc),
                        ),
                    )
                    self._audit_row(
                        conn,
                        tenant_id,
                        fired_occurrence.agent_id,
                        "fire_intention",
                        fired_occurrence.intention_id,
                        fire_diff,
                        source="prospective_memory",
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                        event_id=event_id,
                        occurred_at=evaluated_at_utc,
                    )
                    return True

                fired = evaluate_due_intentions_core(
                    tenant_id,
                    evaluated_at_utc=evaluated_at_utc,
                    trigger_context=trigger_context,
                    operating_point=operating_point,
                    candidates=list(tenant_intentions.values()),
                    tenant_intentions=tenant_intentions,
                    has_retired_sources=lambda item: self._has_retired_intention_sources(
                        conn, tenant_id, item
                    ),
                    load_provenance=lambda intention: self._intention_provenance_rows(
                        conn, intention
                    ),
                    apply_fire=_apply_fire,
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            return fired

    def list_intentions(self, tenant_id: str) -> list[Intention]:
        with self._lock:
            conn = self._connect(tenant_id)
            rows = conn.execute(
                "SELECT record FROM intentions WHERE tenant_id = ? ORDER BY intention_id",
                (tenant_id,),
            ).fetchall()
            items: list[Intention] = []
            for row in rows:
                item = Intention.from_dict(json.loads(row["record"]))
                if self._has_retired_intention_sources(conn, tenant_id, item):
                    continue
                items.append(item)
            return items

    # --- observations & knowledge pages (Milestone 2) ------------------------

    def observation_upsert(
        self,
        observation_or_tenant: Observation | dict[str, Any] | str,
        observation: Observation | dict[str, Any] | None = None,
        branch: str = "main",
    ) -> str:
        tenant_id, obs, branch = normalize_observation_arg(
            observation_or_tenant, observation, branch=branch
        )
        with self._lock:
            conn = self._connect(tenant_id)
            self._require_branch(conn, tenant_id, branch)
            prepare_observation_for_upsert(
                obs,
                get_evidence=lambda cid: self.get_evidence(tenant_id, cid, branch=branch),
                erased=self._erased_on(conn, tenant_id, branch, observation_cited_cids(obs)),
            )
            row = conn.execute(
                "SELECT * FROM observations WHERE tenant_id = ? AND branch = ? AND observation_id = ?",
                (tenant_id, branch, obs.observation_id),
            ).fetchone()
            now_iso = dt_to_json(utc_now())
            if row is not None:
                existing = _observation_from_row(row)
                version = existing.version + 1
                created_at = dt_to_json(existing.created_at) or now_iso
                updated_at = now_iso
                # A vector of the old text (or of a less restricted row) must not survive the edit.
                stale_vector = (
                    existing.content != obs.content
                    or obs.sensitivity > existing.sensitivity
                    or obs.access_policy != existing.access_policy
                )
                conn.execute(
                    """
                    UPDATE observations SET
                        embedding = CASE WHEN ? THEN NULL ELSE embedding END,
                        user_id = ?, subject = ?, topic = ?, content = ?,
                        proof_quotes = ?, source_evidence_cids = ?, independent_source_count = ?,
                        corroboration_velocity = ?, contradiction_history = ?, freshness_watermark = ?,
                        standing = ?, salience = ?, access_velocity = ?, access_count = ?,
                        last_accessed_at = ?, status = ?, superseded_by = ?, version = ?,
                        trust_tier = ?, sensitivity = ?, access_policy = ?, updated_at = ?
                    WHERE tenant_id = ? AND branch = ? AND observation_id = ?
                    """,
                    (
                        stale_vector,
                        obs.user_id,
                        obs.subject,
                        obs.topic,
                        obs.content,
                        json_text([q.to_dict() for q in obs.proof_quotes]),
                        json_text(obs.source_evidence_cids),
                        obs.independent_source_count,
                        obs.corroboration_velocity,
                        json_text([c.to_dict() for c in obs.contradiction_history]),
                        dt_to_json(obs.freshness_watermark),
                        obs.standing,
                        obs.salience,
                        obs.access_velocity,
                        obs.access_count,
                        dt_to_json(obs.last_accessed_at),
                        obs.status,
                        obs.superseded_by,
                        version,
                        obs.trust_tier,
                        obs.sensitivity,
                        json_text(obs.access_policy),
                        updated_at,
                        tenant_id,
                        branch,
                        obs.observation_id,
                    ),
                )
                self._audit_row(
                    conn,
                    tenant_id,
                    obs.user_id,
                    "upsert_observation",
                    obs.observation_id,
                    {
                        "op": "update",
                        "version": version,
                        "subject": obs.subject,
                        "topic": obs.topic,
                    },
                    source=obs.user_id,
                    trust_tier=obs.trust_tier,
                )
                obs.version = version
                obs.created_at = created_at
                obs.updated_at = updated_at
            else:
                created_at = dt_to_json(obs.created_at) or now_iso
                updated_at = dt_to_json(obs.updated_at) or now_iso
                version = obs.version or 1
                conn.execute(
                    """
                    INSERT INTO observations (
                        tenant_id, branch, observation_id, user_id, subject, topic, content,
                        proof_quotes, source_evidence_cids, independent_source_count,
                        corroboration_velocity, contradiction_history, freshness_watermark,
                        standing, salience, access_velocity, access_count, last_accessed_at,
                        status, superseded_by, version, trust_tier, sensitivity, access_policy,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tenant_id,
                        branch,
                        obs.observation_id,
                        obs.user_id,
                        obs.subject,
                        obs.topic,
                        obs.content,
                        json_text([q.to_dict() for q in obs.proof_quotes]),
                        json_text(obs.source_evidence_cids),
                        obs.independent_source_count,
                        obs.corroboration_velocity,
                        json_text([c.to_dict() for c in obs.contradiction_history]),
                        dt_to_json(obs.freshness_watermark),
                        obs.standing,
                        obs.salience,
                        obs.access_velocity,
                        obs.access_count,
                        dt_to_json(obs.last_accessed_at),
                        obs.status,
                        obs.superseded_by,
                        version,
                        obs.trust_tier,
                        obs.sensitivity,
                        json_text(obs.access_policy),
                        created_at,
                        updated_at,
                    ),
                )
                self._audit_row(
                    conn,
                    tenant_id,
                    obs.user_id,
                    "upsert_observation",
                    obs.observation_id,
                    {
                        "op": "create",
                        "version": version,
                        "subject": obs.subject,
                        "topic": obs.topic,
                    },
                    source=obs.user_id,
                    trust_tier=obs.trust_tier,
                )
                obs.version = version
                obs.created_at = created_at
                obs.updated_at = updated_at
            conn.commit()
            return obs.observation_id

    def _erase_observations(self, conn: Any, tenant_id: str, branch: str, observation_ids: list[str]) -> list[str]:
        """Retract observations and blank their text, as ``erase_observation_for_sources`` does."""
        for observation_id in observation_ids:
            conn.execute(
                "UPDATE observations SET status = 'retracted', standing = 0.0, subject = '[erased]', topic = 'erased', "
                "content = '[erased]', proof_quotes = '[]', contradiction_history = '[]', source_evidence_cids = '[]', "
                "independent_source_count = 0, version = version + 1, updated_at = ?, embedding = NULL "
                "WHERE tenant_id = ? AND branch = ? AND observation_id = ?",
                (dt_to_json(utc_now()), tenant_id, branch, observation_id),
            )
        return list(observation_ids)

    def observation_get(
        self,
        tenant_id: str,
        observation_id: str,
        branch: str = "main",
        *,
        validate_custody: bool = True,
    ) -> Observation | None:
        with self._lock:
            conn = self._connect(tenant_id)
            row = conn.execute(
                "SELECT * FROM observations WHERE tenant_id = ? AND branch = ? AND observation_id = ?",
                (tenant_id, branch, observation_id),
            ).fetchone()
            if row is None:
                return None
            obs = _observation_from_row(row)
            if validate_custody and obs.status == "active" and observation_lost_custody(
                obs,
                get_evidence=lambda cid: self.get_evidence(tenant_id, cid, branch=branch),
            ):
                retract_observation_for_custody(obs)
                obs.updated_at = dt_to_json(utc_now())
                conn.execute(
                    "UPDATE observations SET status = 'retracted', standing = ?, updated_at = ? "
                    "WHERE tenant_id = ? AND branch = ? AND observation_id = ?",
                    (
                        obs.standing,
                        obs.updated_at,
                        tenant_id,
                        branch,
                        observation_id,
                    ),
                )
                self._audit_row(
                    conn,
                    tenant_id,
                    "system",
                    "retract_observation",
                    observation_id,
                    {
                        "reason": "transitive_custody_erasure",
                        "status": "retracted",
                        "standing": obs.standing,
                    },
                    source="transitive_custody",
                )
                conn.commit()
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
            conn = self._connect(tenant_id)
            query = "SELECT * FROM observations WHERE tenant_id = ? AND branch = ?"
            params: list[Any] = [tenant_id, branch]
            if subject is not None:
                query += " AND subject = ?"
                params.append(subject)
            if topic is not None:
                query += " AND topic = ?"
                params.append(topic)
            if user_id is not None:
                query += " AND user_id = ?"
                params.append(user_id)
            if status != "all":
                query += " AND status = ?"
                params.append(status)
            query += " ORDER BY created_at DESC LIMIT ?"
            params.append(limit)
            rows = conn.execute(query, tuple(params)).fetchall()
            return drop_lost_custody_observations(
                self, tenant_id, branch, [_observation_from_row(r) for r in rows], status)

    def observation_watermark(self, tenant_id: str, branch: str = "main") -> tuple[Any, ...]:
        """Moves whenever an observation of the branch is added, changed or removed."""
        with self._lock:
            conn = self._connect(tenant_id)
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(version), 0), COALESCE(MAX(updated_at), '') "
                "FROM observations WHERE tenant_id = ? AND branch = ?",
                (tenant_id, branch),
            ).fetchone()
            return (id(conn), *row)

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
            conn = self._connect(tenant_id)
            self._require_branch(conn, tenant_id, branch)
            row = conn.execute(
                "SELECT * FROM observations WHERE tenant_id = ? AND branch = ? AND subject = ? AND topic = ? "
                "AND user_id = ? AND status = 'active'",
                (tenant_id, branch, obs.subject, obs.topic, obs.user_id),
            ).fetchone()
            if row is not None:
                existing_obs = _observation_from_row(row)
                reconciled, is_contradiction = reconcile_observation(
                    existing_obs, obs,
                    evidence_getter=lambda cid: self.get_evidence(tenant_id, cid, branch=branch),
                )
                if is_contradiction:
                    existing_obs.status = "superseded"
                    existing_obs.superseded_by = reconciled.observation_id
                    existing_obs.updated_at = dt_to_json(utc_now())
                    self.observation_upsert(existing_obs, branch=branch)
                    self.observation_upsert(reconciled, branch=branch)
                else:
                    self.observation_upsert(reconciled, branch=branch)
                self._audit_row(
                    conn,
                    tenant_id,
                    obs.user_id or "system",
                    "observation_reconcile",
                    reconciled.observation_id,
                    {"is_contradiction": is_contradiction, "status": reconciled.status},
                    source="reconcile",
                )
                conn.commit()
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
        with self._lock:
            conn = self._connect(tenant_id)
            row = conn.execute(
                "SELECT * FROM observations WHERE tenant_id = ? AND branch = ? AND observation_id = ?",
                (tenant_id, branch, observation_id),
            ).fetchone()
            if row is None:
                return False
            obs = _observation_from_row(row)
            version = obs.version + 1
            updated_at = dt_to_json(utc_now())
            conn.execute(
                "UPDATE observations SET status = 'retracted', standing = 0.0, version = ?, updated_at = ?, embedding = NULL "
                "WHERE tenant_id = ? AND branch = ? AND observation_id = ?",
                (version, updated_at, tenant_id, branch, observation_id),
            )
            self._audit_row(
                conn,
                tenant_id,
                actor,
                "retract_observation",
                observation_id,
                {"reason": reason, "status": "retracted", "version": version},
                source=actor,
            )
            conn.commit()
            return True

    @staticmethod
    def _scrub_automatic_knowledge(conn: sqlite3.Connection, tenant_id: str, branch: str,
                                   affected_cids: set[str] | None = None) -> None:
        from mnemosyne.knowledge_pages import scrub_automatic_pages
        records = [_knowledge_page_from_row(r).to_dict() for r in conn.execute(
            "SELECT * FROM knowledge_pages WHERE tenant_id = ? AND branch = ?", (tenant_id, branch))]
        for row in scrub_automatic_pages(records, affected_cids):
            conn.execute("UPDATE knowledge_pages SET title = ?, path = ?, content_markdown = '', "
                         "source_evidence_cids = '[]', source_assertion_ids = '[]', source_observation_ids = '[]', "
                         "maintenance = ?, version = ?, status = ?, updated_at = ?, embedding = NULL "
                         "WHERE tenant_id = ? AND branch = ? AND page_id = ?",
                         (row["title"], row["path"], json_text(row["maintenance"]), row["version"],
                          row["status"], row["updated_at"], tenant_id, branch, row["page_id"]))

    def knowledge_source_batch(self, tenant_id: str, branch: str = "main", *,
                               collection: str = "assertions", after: str = "",
                               limit: int = 256, ids: list[str] | None = None,
                               user_id: str | None = None, entity_bearing: bool = False,
                               citing: str | None = None) -> list[dict[str, Any]]:
        """Bounded keyset scan; no whole-tenant export on a maintenance tick. Preferences are tenant-wide."""
        _check_knowledge_source_scan(collection, limit, entity_bearing, citing)
        key = "cid" if collection == "evidence" else "id"
        tenant_wide = collection == "preferences"
        where = ""
        args: list[Any] = [tenant_id, *([] if tenant_wide else [branch]), after]
        if ids is not None:
            if not ids:
                return []
            where = f" AND {key} IN ({','.join('?' for _ in ids)})"
            args.extend(ids)
        if user_id is not None:
            where += " AND user_id = ?"
            args.append(user_id)
        if citing is not None:
            where += " AND EXISTS (SELECT 1 FROM json_each(source_evidence_cids) WHERE value = ?)"
            args.append(citing)
        if entity_bearing:
            # engine.entity_bearing_assertion; falsy JSON values mirror Python truthiness.
            where += (" AND status IN ('active', 'superseded') AND json_valid(calibration)"
                      " AND json_extract(calibration, '$.epistemic_class') = 'direct_user'"
                      " AND (predicate = 'entity_alias' OR COALESCE("
                      "json_extract(calibration, '$.entity_mentions'), '') NOT IN ('', '[]', '{}', 0))")
        args.append(limit)
        with self._lock:
            rows = self._connect(tenant_id).execute(
                f"SELECT * FROM {collection} WHERE tenant_id = ?{'' if tenant_wide else ' AND branch = ?'} AND {key} > ?"
                f"{where} ORDER BY {key} LIMIT ?", args).fetchall()
        parser = {"assertions": _assertion_from_row, "evidence": _evidence_from_row, "relations": _relation_from_row,
                  "preferences": lambda row: Preference.from_dict(json.loads(row["record"]))}[collection]
        return [parser(row).to_dict() for row in rows]

    def knowledge_page_create(
        self,
        page_or_tenant: KnowledgePage | dict[str, Any] | str,
        page: KnowledgePage | dict[str, Any] | None = None,
        branch: str = "main",
    ) -> str:
        tenant_id, kp, branch = normalize_knowledge_page_arg(
            page_or_tenant, page, branch=branch
        )
        validate_knowledge_page_path(kp.path)
        with self._lock:
            conn = self._connect(tenant_id)
            self._require_branch(conn, tenant_id, branch)
            verify_knowledge_page_acyclic_custody(
                kp,
                get_observation=lambda oid: self.observation_get(
                    tenant_id, oid, branch=branch
                ),
                get_evidence=lambda cid: self.get_evidence(
                    tenant_id, cid, branch=branch
                ),
            )
            row = conn.execute(
                "SELECT page_id FROM knowledge_pages WHERE tenant_id = ? AND branch = ? AND path = ? "
                "AND user_id = ? AND status NOT IN ('retired', 'archived')",
                (tenant_id, branch, kp.path, kp.user_id),
            ).fetchone()
            if row is not None:
                raise KnowledgePageConflict(
                    f"KnowledgePage already exists at path '{kp.path}'"
                )
            row_id = conn.execute(
                "SELECT page_id FROM knowledge_pages WHERE tenant_id = ? AND branch = ? AND page_id = ?",
                (tenant_id, branch, kp.page_id),
            ).fetchone()
            if row_id is not None:
                raise KnowledgePageConflict(
                    f"KnowledgePage already exists with page_id '{kp.page_id}'"
                )
            now_iso = dt_to_json(utc_now())
            created_at = dt_to_json(kp.created_at) or now_iso
            updated_at = dt_to_json(kp.updated_at) or now_iso
            clean_maint, emb_blob, _ = _split_kp_embedding(kp.maintenance)
            conn.execute(
                """
                INSERT INTO knowledge_pages (
                    tenant_id, branch, page_id, user_id, path, title, content_markdown,
                    source_observation_ids, source_assertion_ids, source_evidence_cids,
                    tags, version, status, trust_tier, sensitivity, access_policy, maintenance,
                    created_at, updated_at, embedding
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tenant_id,
                    branch,
                    kp.page_id,
                    kp.user_id,
                    kp.path,
                    kp.title,
                    kp.content_markdown,
                    json_text(kp.source_observation_ids),
                    json_text(kp.source_assertion_ids),
                    json_text(kp.source_evidence_cids),
                    json_text(kp.tags),
                    kp.version,
                    kp.status,
                    kp.trust_tier,
                    kp.sensitivity,
                    json_text(kp.access_policy),
                    json_text(clean_maint),
                    created_at,
                    updated_at,
                    emb_blob,
                ),
            )
            self._audit_row(
                conn,
                tenant_id,
                kp.user_id or "system",
                "create_knowledge_page",
                kp.page_id,
                {"path": kp.path, "title": kp.title, "version": kp.version},
                source=kp.user_id or "system",
                trust_tier=kp.trust_tier,
            )
            if self._mental_model_guard_state is None:
                conn.commit()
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
            page_or_tenant, page, branch=branch
        )
        validate_knowledge_page_path(kp.path)
        with self._lock:
            conn = self._connect(tenant_id)
            self._require_branch(conn, tenant_id, branch)
            verify_knowledge_page_acyclic_custody(
                kp,
                get_observation=lambda oid: self.observation_get(
                    tenant_id, oid, branch=branch
                ),
                get_evidence=lambda cid: self.get_evidence(
                    tenant_id, cid, branch=branch
                ),
            )
            row = conn.execute(
                "SELECT * FROM knowledge_pages WHERE tenant_id = ? AND branch = ? AND page_id = ?",
                (tenant_id, branch, kp.page_id),
            ).fetchone()
            if row is None:
                raise CustodyNotFoundError(f"KnowledgePage '{kp.page_id}' not found")
            current = _knowledge_page_from_row(row)
            if expected_version is not None and current.version != expected_version:
                raise KnowledgePageConflict(
                    f"Version conflict: expected {expected_version}, got {current.version}"
                )
            if (kp.path, kp.user_id) != (current.path, current.user_id):
                conflict_row = conn.execute(
                    "SELECT page_id FROM knowledge_pages WHERE tenant_id = ? AND branch = ? AND path = ? "
                    "AND user_id = ? AND page_id != ? AND status NOT IN ('retired', 'archived')",
                    (tenant_id, branch, kp.path, kp.user_id, kp.page_id),
                ).fetchone()
                if conflict_row is not None:
                    raise KnowledgePageConflict(
                        f"KnowledgePage already exists at path '{kp.path}'"
                    )
            new_version = current.version + 1
            updated_at = dt_to_json(utc_now())
            clean_maint, emb_blob, had_emb_key = _split_kp_embedding(kp.maintenance)
            # New title/content drops the old vector unless the caller supplied a new one
            # (a vector that only round-tripped through the loaded page is the old one).
            text_changed = (kp.title, kp.content_markdown) != (current.title, current.content_markdown)
            round_tripped = had_emb_key and kp.maintenance.get("embedding") == current.maintenance.get("embedding")
            if kp.status in {"archived", "retired"}:
                final_emb_blob: bytes | None = None
            elif had_emb_key and not (text_changed and round_tripped):
                final_emb_blob = emb_blob
            elif text_changed:
                final_emb_blob = None
            else:
                final_emb_blob = row["embedding"] if "embedding" in row.keys() else None
            changed = conn.execute(
                """
                UPDATE knowledge_pages SET
                    user_id = ?, path = ?, title = ?, content_markdown = ?,
                    source_observation_ids = ?, source_assertion_ids = ?, source_evidence_cids = ?,
                    tags = ?, version = ?, status = ?, trust_tier = ?, sensitivity = ?,
                    access_policy = ?, maintenance = ?, updated_at = ?,
                    embedding_space = CASE WHEN embedding IS ? THEN embedding_space END, embedding = ?
                WHERE tenant_id = ? AND branch = ? AND page_id = ? AND version = ?
                """,
                (
                    kp.user_id,
                    kp.path,
                    kp.title,
                    kp.content_markdown,
                    json_text(kp.source_observation_ids),
                    json_text(kp.source_assertion_ids),
                    json_text(kp.source_evidence_cids),
                    json_text(kp.tags),
                    new_version,
                    kp.status,
                    kp.trust_tier,
                    kp.sensitivity,
                    json_text(kp.access_policy),
                    json_text(clean_maint),
                    updated_at,
                    final_emb_blob,
                    final_emb_blob,
                    tenant_id,
                    branch,
                    kp.page_id,
                    current.version,
                ),
            )
            if changed.rowcount != 1:
                if self._mental_model_guard_state is None:
                    conn.rollback()
                raise KnowledgePageConflict("knowledge page changed during update")
            self._audit_row(
                conn,
                tenant_id,
                kp.user_id or "system",
                "update_knowledge_page",
                kp.page_id,
                {"path": kp.path, "title": kp.title, "version": new_version},
                source=kp.user_id or "system",
                trust_tier=kp.trust_tier,
            )
            if self._mental_model_guard_state is None:
                conn.commit()
            saved = copy.deepcopy(kp)
            saved.version = new_version
            saved.updated_at = parse_dt(updated_at)
            saved.created_at = current.created_at
            return saved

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
            page_id_or_path_or_branch,
            branch=branch,
            page_id=page_id,
            path=path,
        )

        with self._lock:
            conn = self._connect(tenant_id)
            row = None
            if actual_page_id is not None:
                # Another owner's page reads as missing; an unowned page is tenant-shared.
                owner_sql, owner_args = ("", ()) if user_id is None else (" AND user_id IN (?, '')", (user_id,))
                row = conn.execute(
                    "SELECT * FROM knowledge_pages WHERE tenant_id = ? AND branch = ? AND page_id = ?" + owner_sql,
                    (tenant_id, actual_branch, actual_page_id, *owner_args),
                ).fetchone()
            elif actual_path is not None:
                norm = validate_knowledge_page_path(actual_path)
                # With an owner: their own page first, else the tenant-shared one.
                owner_sql, owner_args = (
                    ("", ()) if user_id is None else (" AND user_id IN (?, '') ORDER BY user_id = '' LIMIT 1", (user_id,))
                )
                row = conn.execute(
                    "SELECT * FROM knowledge_pages WHERE tenant_id = ? AND branch = ? AND path = ? "
                    "AND status NOT IN ('retired', 'archived')" + owner_sql,
                    (tenant_id, actual_branch, norm, *owner_args),
                ).fetchone()
            if row is None:
                return None
            page = _knowledge_page_from_row(row)
            if validate_custody and page.maintenance.get("schema") == "mnemosyne.automatic-knowledge/v1":
                from mnemosyne.knowledge_maintenance import automatic_page_current
                from mnemosyne.knowledge_pages import scrub_automatic_pages
                if not automatic_page_current(self, page):
                    return KnowledgePage.from_dict(scrub_automatic_pages([page.to_dict()])[0])
            if validate_custody:
                try:
                    verify_knowledge_page_acyclic_custody(
                        page,
                        get_observation=lambda oid: self.observation_get(
                            tenant_id, oid, branch=actual_branch, validate_custody=False
                        ),
                        get_evidence=lambda cid: self.get_evidence(
                            tenant_id, cid, branch=actual_branch
                        ),
                    )
                except Exception:
                    page.status = "stale"
                    page.updated_at = dt_to_json(utc_now())
                    conn.execute(
                        "UPDATE knowledge_pages SET status = 'stale', updated_at = ? WHERE tenant_id = ? AND branch = ? AND page_id = ?",
                        (page.updated_at, tenant_id, actual_branch, page.page_id),
                    )
                    conn.commit()
            return page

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
            conn = self._connect(tenant_id)
            query = "SELECT * FROM knowledge_pages WHERE tenant_id = ? AND branch = ?"
            params: list[Any] = [tenant_id, branch]
            if status != "all":
                query += " AND status = ?"
                params.append(status)
            if user_id is not None:
                query += " AND user_id IN (?, '')"
                params.append(user_id)
            # Filter before LIMIT so other pages never take the slots (Local parity).
            for tag in tags or []:
                query += " AND EXISTS (SELECT 1 FROM json_each(tags) WHERE value = ?)"
                params.append(tag)
            prefix = folder or path_prefix
            if prefix is not None and prefix.isascii():
                exact = prefix.strip().lower()
                like = (exact.rstrip("/") + "/").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                query += " AND (lower(path) LIKE ? ESCAPE '\\' OR lower(path) = ?)"
                params += [like + "%", exact]
            query += " ORDER BY path ASC LIMIT ?"
            params.append(limit)
            rows = conn.execute(query, tuple(params)).fetchall()
            pages = [_knowledge_page_from_row(r) for r in rows]
            return filter_knowledge_pages(
                pages,
                engine=self,
                path_prefix=path_prefix,
                folder=folder,
                tags=tags,
                status=status,
            )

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
        page = self.knowledge_page_get(
            tenant_id,
            page_id_or_path_or_branch,
            branch=branch,
            page_id=page_id,
            path=path,
            validate_custody=False,
            user_id=user_id,
        )
        if page is None:
            return False
        with self._lock:
            conn = self._connect(tenant_id)
            new_version = page.version + 1
            updated_at = dt_to_json(utc_now())
            conn.execute(
                "UPDATE knowledge_pages SET status = 'archived', version = ?, updated_at = ?, embedding = NULL "
                "WHERE tenant_id = ? AND branch = ? AND page_id = ?",
                (new_version, updated_at, tenant_id, branch, page.page_id),
            )
            self._audit_row(
                conn,
                tenant_id,
                actor,
                "archive_knowledge_page",
                page.page_id,
                {"status": "archived", "version": new_version, "reason": reason},
                source=actor,
            )
            conn.commit()
            return True

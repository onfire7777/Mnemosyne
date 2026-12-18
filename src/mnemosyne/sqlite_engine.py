"""SQLite storage, with one WAL database per tenant.

External tenant, user and session IDs remain strings. Tenant filenames use
``journal.safe_tenant_filename``, timestamps use ``models.dt_to_json``, and the
database stores embeddings as packed little-endian doubles. Connections enable
foreign keys and full synchronous writes. The first open checks file integrity.

Retrieval hydrates a scoped LocalMemoryEngine from SQLite. Revision tracking
allows a reader to reuse that snapshot or patch it after writes. Both engines
rank the readable rows with the same BM25 implementation. The native index
stores postings once per distinct text, with a separate view for each scope.
On the scalar path FTS5 can narrow the evidence rows before scoring. Dense
search can scan packed embeddings without unpacking every row.
"""

from __future__ import annotations

import array
import copy
import hashlib
import heapq
import json
import os
import queue
import re
import secrets
import sqlite3
import sys
import threading
import time
from collections import Counter, OrderedDict, defaultdict
from contextlib import ExitStack, contextmanager, nullcontext
from bisect import bisect_left
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from operator import attrgetter, itemgetter
from pathlib import Path
from types import SimpleNamespace
from itertools import batched
from typing import Any, Iterable, Sequence


from mnemosyne import text as text_kernels
from mnemosyne.assertion_semantics import (
    assertion_predicate_key,
    predicate_group_spellings,
    indexed_predicate_spellings,
    tenant_fact_holds,
)
from mnemosyne._temporal_anchors import (
    TEMPORAL_ANCHOR_VERSION,
    extract_iso_dates_from_text,
    anchor_reference_time,
    extract_write_time_dates,
    format_temporal_anchor_index_text,
    normalize_temporal_intervals,
)
from mnemosyne.access_policy import (
    same_json_object,
    VECTOR_PARTITION_NONE,
    VECTOR_PARTITION_PUBLIC,
    validate_access_policy,
    vector_partition_for_item,
)
from mnemosyne.calibration import CalibrationSet, IsotonicCalibrator
from mnemosyne.cid_lists import intern_cids
from mnemosyne._assertion_sources import AssertionSources, TEXT_EVIDENCE_FIELDS
from mnemosyne.engine import (
    _evidence_dates,
    _row_snapshot,
    _CANDIDATE_MEMO_SIZE,
    _score_vectors,
    _refresh_access_templates, _shallow_record,
    LocalMemoryEngine,
    _candidate_memo_enabled,
    _check_knowledge_source_scan, _SOURCE_FIELDS, _store_row,
    _merge_relation_overlap_component,
    live_entity_sources,
    strip_erased_preference_sources,
    prepare_relation,
    strip_erased_relation_sources,
    trimmed_calibration,
)
from mnemosyne._engine_common import (
    DenseSegment,
    audit_record,
    EvidenceReview,
    search_limits,
    assertion_vector_partition,
    hold_assertion_closure,
    remap_assertion_links,
    replay_assertions,
    metadata_field_values,
    metadata_update,
    _EngineCommonMixin,
    apply_preference_replay, prepare_write, preference_audit, check_preference_owner, preference_vector_current,
    AccessRefs, retrieval_access_refs,
    next_access_lifecycle,
    _GraphCacheMixin,
    register_entity_transition,
    reinstate_after_erasure,
    relation_closed_with,
    embedding_key,
    stored_embedding_from_record,
    superseded_relations,
    upsert_assertion_transition,
)
from mnemosyne._engine_custody import (
    decode_custody_json,
    observation_records_sql,
    EmbeddingTargets,
    _EngineCustodyMixin,
    ProjectionEmbedding,
    _EvidenceVectors,
    projection_scans,
    projection_selection,
    ErasureLog,
    prepare_evidence_erasure,
    sqlite_evidence_rows,
    sqlite_ids,
    erase_observations_sql,
    erase_pages_sql,
    erased_metadata,
    read_page_parents,
    read_page_sql,
    write_page_sql,
    direct_citations,
    OBSERVATION_SOURCES,
    OBSERVATION_SELECT,
    projection_from_row,
    observation_source,
    write_observations,
    retract_observation_sql,
)
from mnemosyne._engine_prospective import (
    INTENTION_SOURCE_FIELDS,
    IntentionChange,
    Intention,
    ProspectiveOperatingPoint,
    TriggerEvaluationContext,
    canonicalize_intention,
    evaluate_due_intentions_core,
    intention_audit_context,
    intention_audit_diff,
    validate_intention_dependencies,
    validate_intention_evaluation_inputs,
    intention_provenance,
    validate_intention_retry,
)
from mnemosyne._engine_working_memory import (
    _WORKING_FIELDS as _WORKING_FIELDS,
    _WORKING_MEMORY_KINDS as _WORKING_MEMORY_KINDS,
    WorkingItemExists,
    WorkingMemoryItem as WorkingMemoryItem,
    normalize_working_json as _normalize_working_json,  # noqa: F401
    WORKING_SOURCE_FIELDS,
    WorkingReader,
    WorkingSources,
    working_replacements,
    working_receipt,
    working_values,
    working_audit_diff,
    working_touch,
    working_touch_receipt,
    working_datetime as _working_datetime,
    parse_working_times,
    working_payload as _working_payload,  # noqa: F401
    working_snapshot as _working_snapshot,  # noqa: F401
)
from mnemosyne.erasure_ids import erasure_tombstone_hash
from mnemosyne.ids import REPLAY_PREFIX, erased_replay_cid, new_id, validate_document_segment_id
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
    read_source_changes,
    MentalModelConflict,
    expected_version as validate_model_version,
    model_key,
    prepare_save as prepare_model_save,
    cited_cids as cited_model_cids,
    scrub_erased as scrub_erased_model,
)
from mnemosyne.models import (
    Assertion,
    assertion_dates,
    Contradiction,
    Evidence,
    Hit,
    Justification,
    MergeReport,
    OPERATIONAL_SOURCE_TYPES,
    OPERATIONAL_SOURCE_TYPES_SQL,
    Preference,
    RELATION_COLUMNS,
    Relation,
    dt_to_json,
    parse_dt,
    utc_now,
)
from mnemosyne.observations import (
    Observation,
)
from mnemosyne.knowledge_pages import (
    KnowledgePage,
    KnowledgePageConflict,
)
from mnemosyne.observability import MetricsRegistry
from mnemosyne.passages import SEGMENT_MIN_CHARS
from mnemosyne.policy import OperatingPolicy
from mnemosyne.privacy import ErasureMode
from mnemosyne.projections import ProjectionRegistry, ProjectionSpec
from mnemosyne.retrieval_maintenance import _embed_text_for_partition, embed_missing
from mnemosyne.retrieval import (
    DENSE_BACKGROUND_ROWS,
    EVIDENCE_LINEAGE_KEYS,
    embedding_space_id,
    source_embedding_partition,
    stored_vector_in_space,
    is_hashing_embedding_provider,
    HashingEmbeddingProvider,
    LocalSimilarityReranker,
    RetrievalAdapters,
    embed_query,
    is_retired_summary_metadata,
)
from mnemosyne.sqlite_schema import (
    EMBEDDING_ALIGNED_SQL, EMBEDDING_DIMS_SQL, TEXT_WIDTH,
    begin_immediate,
    audit_lookup_valid,
    ensure_audit_lookup,
    split_audit_maps,
    stored_embedding_dtype,
    BUSY_TIMEOUT_MS,
    CONTRADICTION_PAIR, OPEN_CONTRADICTION,
    PREDICATE_VARIANT, ENTITY_BEARING, CITATION_SLOTS, CITATION_TAIL, PREFERENCE_KEY, PREFERENCE_PREFIX,
    BASE_STATEMENTS, OBSERVATION_CLOCK,
    refresh_evidence_fts,
    SCHEMA_VERSION,
    check_schema_version,
    configure_connection,
    embedding_blob_to_f64_bytes,
    packed_embedding_width,
    json_text,
    json_value,
    pack_embedding,
    unpack_embedding,
)
from mnemosyne.text import tokenize


LEXICAL_BACKEND = "sqlite-fts5"
GRAPH_BACKEND = "sqlite-cached-ppr"


def _tracking_triggers(*prefixes):
    names = tuple("CREATE TRIGGER IF NOT EXISTS " + p for p in prefixes)
    return {sql.split()[5]: sql.strip().replace(" IF NOT EXISTS", "", 1)
            for sql in BASE_STATEMENTS if sql.strip().startswith(names)}


_SOURCE_TRIGGERS = _tracking_triggers("memory_source_", "evidence_segment_vectors_")
_LEARNING_TRIGGERS = _tracking_triggers("learning_")


def _installed_triggers(conn):
    return dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'"))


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
_COPY_COLUMNS = ", ".join(_EVIDENCE_DATA_COLUMNS)

# Task-5 assertion / relation column writers. The column order matches
# ``_assertion_from_row`` / ``_relation_from_row`` (which feed the byte-parity
# export). ``_ASSERTION_UPDATE`` rewrites every mutable column in place (rowid
# preserved → ``export_tenant``'s ``ORDER BY rowid`` parity holds) while
# ``_ASSERTION_INSERT`` appends a genuinely new row.
_ASSERTION_FIELDS = """
    tenant_id branch id user_id subject predicate object scope confidence calibration
    valid_from valid_to transaction_time expired_at justification_id source_evidence_cids
    status version superseded_by trust_tier sensitivity access_policy last_accessed access_count
""".split()
_ASSERTION_COLUMNS = ", ".join(_ASSERTION_FIELDS)
# Probe the compact index once per source. Full equality handles collisions and
# also lets older stores use their full-width indexes. UNION removes duplicates.
_CITING = {
    table: "rowid IN (" + " UNION ".join((
        *(f"SELECT r.rowid FROM json_each(?3) AS ids CROSS JOIN {table} AS r "
          f"WHERE tenant_id=?1 AND branch=?2 AND json_valid(source_evidence_cids) "
          f"AND substr({slot}, -12)=substr(ids.value, -12) AND {slot}=ids.value"
          for slot in CITATION_SLOTS),
        f"SELECT rowid FROM {table} WHERE tenant_id=?1 AND branch=?2 AND {CITATION_TAIL} "
        f"AND EXISTS (SELECT 1 FROM json_each(source_evidence_cids)"
        f" WHERE key >= {len(CITATION_SLOTS)} AND value IN (SELECT value FROM json_each(?3)))",
    )) + ")" for table in ("assertions", "relations")
}
_ASSERTION_INSERT = f"INSERT INTO assertions ({_ASSERTION_COLUMNS}) VALUES ({','.join('?' * len(_ASSERTION_FIELDS))})"
_ASSERTION_UPDATE = f"""
UPDATE assertions SET
    embedding = CASE WHEN ?1 AND subject = ?2 AND predicate = ?3 AND object = ?4 THEN embedding END,
    embedding_space = CASE WHEN ?1 AND subject = ?2 AND predicate = ?3 AND object = ?4 THEN embedding_space END,
    {", ".join(f"{field} = ?" for field in _ASSERTION_FIELDS[3:])}
WHERE tenant_id = ? AND branch = ? AND id = ?
"""

_RELATION_INSERT = f"INSERT INTO relations ({', '.join(RELATION_COLUMNS)}) VALUES ({','.join('?' * len(RELATION_COLUMNS))})"
_RELATION_UPSERT = _RELATION_INSERT + " ON CONFLICT (tenant_id, branch, id) DO UPDATE SET " + ", ".join(
    f"{field}=excluded.{field}" for field in RELATION_COLUMNS[3:]
)

_BRANCH_COPY_INSERT = (
    "INSERT INTO branch_copies(tenant_id, branch, kind, id, origin_id) VALUES (?, ?, ?, ?, ?)"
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
    anchors, intervals = _evidence_dates(ev)
    anchor_text = format_temporal_anchor_index_text(anchors)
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


def _relation_insert_values(rel: Relation, original: sqlite3.Row | None = None) -> tuple[Any, ...]:
    return (rel.tenant_id, rel.branch, rel.id, rel.source, rel.predicate, rel.target, float(rel.confidence),
            dt_to_json(rel.valid_from), dt_to_json(rel.valid_to), json_text(rel.source_evidence_cids),
            json_text(rel.access_policy), rel.weight,
            original["recorded_at"] if original is not None else dt_to_json(rel.recorded_at),
            original["expired_at"] if original is not None else dt_to_json(rel.expired_at),
            rel.justification_id, rel.status)


_PACKED_EMBEDDING_PRESENT: Any = (0.0,)
_PENDING_EMBEDDING: Any = object()  # sentinel: queued for one batched on-read embed
_SCHEMA_FAST_STAMP = f"2026121602.{TEMPORAL_ANCHOR_VERSION}"
_REPLAY_KEY = f"coalesce(substr(document_segment_id, 1, {REPLAY_PREFIX}), '')"
_STALE_ANCHOR = f"anchor_version < {TEMPORAL_ANCHOR_VERSION}"
_FTS5_BYPASS_THRESHOLD = 2500
_INTEGRITY_CHECK_MAX_BYTES = 16 * 1024 * 1024
# Compare every field by default, including future additions. JSON objects
# require type-sensitive equality. Vectors are compared as packed bytes.
_evidence_fields = attrgetter(*(f.name for f in fields(Evidence)
                               if f.name not in {"embedding", "access_policy", "metadata", "signed_provenance"}))
_assertion_fields = attrgetter(*(f.name for f in fields(Assertion)
                                if f.name not in {"last_accessed", "access_count", "access_policy", "scope", "calibration"}))


_GRAPH_EVIDENCE_COLUMNS = TEXT_EVIDENCE_FIELDS + ", created_at, temporal_anchors"


def _stored_dates(row: sqlite3.Row) -> tuple[list[str], list[dict[str, str]]] | None:
    """Leave old dates uncached. The first authorized read derives them from the visible source."""
    if row["anchor_version"] < TEMPORAL_ANCHOR_VERSION:
        return None
    raw = row["temporal_intervals"]
    try:
        intervals = [] if raw == "[]" else normalize_temporal_intervals(json_value(raw or "[]"))
    except ValueError:
        return None
    text = row["temporal_anchors"]
    return (extract_iso_dates_from_text(text) if text else []), intervals


def _evidence_from_row(row: sqlite3.Row) -> Evidence:
    """Rehydrate an evidence row through the exact model constructor."""
    return _decode_evidence(row, unpack_embedding(row["embedding"]))


def _ordered_evidence(where: str, columns: str = "*") -> str:
    """Order just the matching rowids. A sort of full tool transcripts can spill gigabytes."""
    return (f"SELECT {columns} FROM evidence WHERE rowid IN "
            f"(SELECT rowid FROM evidence e WHERE {where}) ORDER BY rowid")


def _evidence_from_row_packed(row: sqlite3.Row, provider, space: str) -> tuple[Evidence, bytes | None]:
    """Keep packed vectors, except text vectors that the hashing scorer cannot use."""
    blob = row["embedding"]
    ev = _decode_evidence(row, _PACKED_EMBEDDING_PRESENT if blob else None)
    if (blob and type(provider) is HashingEmbeddingProvider and ev.modality == "text"
            and isinstance(ev.metadata, dict) and not ev.metadata.get("media_embedding")):
        dims = packed_embedding_width(blob)
        if dims is not None and (
            dims != provider.dims or not stored_vector_in_space(ev.metadata.get("embedding_space"), space)
        ):
            blob = None
    return ev, blob


# Use the dataclasses' positional constructor order, independent of the table's column order.
_evidence_args = itemgetter(*Evidence.__match_args__)
_assertion_args = itemgetter(*Assertion.__match_args__)
_working_args = itemgetter(*_WORKING_FIELDS)


def _decoded_row(row, json_fields):
    # sqlite3.Row scans the header for each named lookup. Index it once, in SELECT order.
    data = dict(zip(row.keys(), row)) if type(row) is sqlite3.Row else dict(row)
    for name in json_fields:
        data[name] = json_value(data[name])
    return data


def _decode_evidence(row: sqlite3.Row, embedding: list[float] | None) -> Evidence:
    data = _decoded_row(row, ("metadata", "capability_tags", "access_policy"))
    data.setdefault("document_segment_id", None)
    if data["signed_provenance"] is not None:
        data["signed_provenance"] = json_value(data["signed_provenance"])
    data["retired_at"] = parse_dt(data.get("retired_at"))
    data["created_at"] = parse_dt(data["created_at"]) or utc_now()
    data["erased"] = bool(data["erased"])
    data["embedding"] = embedding
    return Evidence(*_evidence_args(data))


_ASSERTION_VIEW = ", ".join(_SOURCE_FIELDS["assertions"])
_ASSERTION_JSON = ("scope", "calibration", "source_evidence_cids", "access_policy")


def _assertion_data(row: sqlite3.Row) -> dict[str, Any]:
    """Views select only assertion fields in wire order. Each row owns its decoded values."""
    return assertion_dates(_decoded_row(row, _ASSERTION_JSON), export=True)


def _assertion_from_row(row: sqlite3.Row) -> Assertion:
    data = _decoded_row(row, _ASSERTION_JSON)
    return Assertion(*_assertion_args(assertion_dates(data)))


def _relation_from_row(row: sqlite3.Row) -> Relation:
    # Pre-migration files can lack the history columns.
    data = _decoded_row(row, ("source_evidence_cids", "access_policy"))
    return Relation.from_dict({key: data[key] for key in RELATION_COLUMNS if key in data})


def _observation_from_row(row: sqlite3.Row) -> Observation:
    return projection_from_row(row, Observation)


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
        return clean, pack_embedding(emb, dtype=stored_embedding_dtype()), True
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
    """Restore the maintenance vector stored separately on SQLite."""
    maint = json_value(row["maintenance"])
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
    return projection_from_row(row, KnowledgePage, maintenance=maint)


_WORKING_JSON = ("evidence_ids", "access_policy", "metadata", "capability_tags")
_WORKING_INSERT = (
    f"INSERT INTO working_memory ({', '.join(_WORKING_FIELDS)}) "
    f"VALUES ({', '.join(':' + name for name in _WORKING_FIELDS)})"
)


def _working_insert_values(item: WorkingMemoryItem) -> dict[str, Any]:
    values = working_values(item)
    for key in _WORKING_JSON:
        values[key] = json_text(values[key])
    for key in ("created_at", "expires_at", "expired_at", "last_accessed_at"):
        values[key] = dt_to_json(values[key])
    return values


# dt_to_json emits UTC with an optional fractional part. The Z of a whole
# second sorts after the decimal point of every later tick in that second.
_DUE_WORKING = "status = 'active' AND replace(expires_at, 'Z', '+00:00') <= ?"


def _working_from_row(row: sqlite3.Row) -> WorkingMemoryItem:
    values = parse_working_times(_decoded_row(row, _WORKING_JSON))
    try:
        args = _working_args(values)
    except KeyError:  # Older read-only rows can omit fields with defaults.
        return WorkingMemoryItem(**{k: values[k] for k in _WORKING_FIELDS if k in values})
    return WorkingMemoryItem(*args)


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
    _tracked_schema: tuple[int, bool, bool] = (-1, False, False)
    _audit_schema: tuple[int, bool] = (-1, False)

    def audit_lookup_available(self) -> bool:
        version = self.execute("PRAGMA schema_version").fetchone()[0]
        if self._audit_schema[0] != version:
            self._audit_schema = version, audit_lookup_valid(self)
        return self._audit_schema[1] and self._source_guard is None

    def tracking_schema(self, *, learning=False) -> int | None:
        """Validate the change feed once per schema version, including external DDL."""
        version = self.execute("PRAGMA schema_version").fetchone()[0]
        if self._tracked_schema[0] != version:
            installed = _installed_triggers(self).items()
            self._tracked_schema = version, _SOURCE_TRIGGERS.items() <= installed, _LEARNING_TRIGGERS.items() <= installed
        _, sources_ok, learning_ok = self._tracked_schema
        return version if (learning_ok if learning else sources_ok) else None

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


def _embedding_record(raw: sqlite3.Row) -> dict[str, Any]:
    row = dict(raw)
    if "record" in row:
        return {**json_value(row.pop("record")), **row}
    for field in ("access_policy", "metadata", "source_evidence_cids", "maintenance",
                  "proof_quotes", "source_assertion_ids", "source_observation_ids"):
        if field in row:
            row[field] = json_value(row[field]) if row[field] else None
    return row


@dataclass(slots=True)
class _PackedVectors:
    """Rows from one authorized projection, always in increasing template order."""

    indices: list[int]
    stored: list[bool]
    data: bytes
    mask: bytes
    chunks: list[bytes | memoryview] | None
    sample: list[int] | None = None

    def position(self, index):
        if index < len(self.indices) and self.indices[index] == index:
            return index
        pos = bisect_left(self.indices, index)
        if pos < len(self.indices) and self.indices[pos] == index:
            return pos
        return None

    def rank(self, query, templates, k, best, background):
        native = text_kernels.NATIVE
        vector = array.array("d", query).tobytes()
        if background is not None and self.sample is None:
            # Choose rows by CID, never by relevance. Reuse only their positions.
            self.sample = heapq.nsmallest(
                DENSE_BACKGROUND_ROWS,
                (i for i, j in enumerate(self.indices) if templates[j].kind == "evidence"),
                key=lambda i: templates[self.indices[i]].id,
            )
        sample = self.sample if background is not None else ()
        if rank := getattr(native, "dense_rank_packed", None):
            boosts = []
            if best:
                positions = templates.evidence_positions
                for score, hit, _ in best.values():
                    if (i := self.position(positions[hit.id])) is not None:
                        boosts.append((i, score))
            winners, raw = rank(vector, self.data, self.mask, k, boosts, sample)
        else:  # Older wheels return every score. The shared merge still applies boosts.
            scores = native.dense_scan_packed(vector, self.data, len(query), self.mask)
            raw = (scores[i] for i in sample)
            winners = ((i, score) for i, score in enumerate(scores) if score > 0)
        if background is not None:
            background.extend((templates[self.indices[i]].id, s) for i, s in zip(sample, raw, strict=True))
        return ((score, templates[self.indices[i]], self.stored[i]) for i, score in winners)


class _AccessQueue(queue.SimpleQueue[AccessRefs | threading.Event | None]):
    closed = False  # Set under the engine lock after the shutdown grace period.


class _StaleTrial(RuntimeError):
    """Another connection committed while protected cases were running."""


class SqliteEngine(_GraphCacheMixin, _EngineCommonMixin, _EngineCustodyMixin):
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
        self._tenant_connections: dict[tuple[Path, str], sqlite3.Connection] = {}
        self._trim_counters: dict[str, int] = {}
        self._trimming = False
        self._mental_model_guard_state: tuple[str, sqlite3.Connection] | None = None
        self._source_transaction_state: dict[str, Any] | None = None
        self._embedding_batch_connection: sqlite3.Connection | None = None
        self._source_operation_depth = 0
        self._integrity_checked: set[str] = set()
        # Task 8: the per-tenant projection registries (cached-ppr /
        # evidence-fts / optional vec0), built lazily on first use.
        self._registries: dict[str, ProjectionRegistry] = {}
        # Scan-oracle memo (see _scan_oracle): one SQL hydration serves the
        # dense + lexical channels of a retrieve (and repeats until a write).
        # Keyed on sqlite write fingerprints — conn.total_changes for this
        # engine's own writes, PRAGMA data_version for other connections — so
        # any committed change re-hydrates. Shares the Local candidate-memo
        # kill-switch MNEMOSYNE_CANDIDATE_MEMO=0 (CONFIG-DRIFT-CHECKS.md).
        self._discard_search_caches()
        # Opt-in background worker for MNEMOSYNE_ASYNC_ACCESS_TRACKING=1 (default off/sync).
        self._async_access_queue: _AccessQueue | None = None
        self._async_access_thread: threading.Thread | None = None
        self._async_access_lock = threading.Lock()
        # Observability checklist §1-3 signals (evidence-durability, rebuild-lag,
        # per-write audit stream, erasure-propagation). The engine emits directly
        # into this registry — durability is the highest SLO (§15) so the loss
        # counter is materialized at zero from construction. Always present so
        # signals are produced even when no external registry is injected.
        self.metrics = metrics or MetricsRegistry()
        self.metrics.increment("sqlite.evidence.durability.loss", 0)

        from mnemosyne.mental_model_sources import register_source_cache_engine
        register_source_cache_engine(self)

    def _discard_search_caches(self) -> None:
        # A peer can revoke rows while a reader holds its own connection lock.
        # Rotate the maps instead of taking a second engine lock. In-flight
        # readers publish only into the old maps, which die with those reads.
        self._scan_oracle_memo: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        self._graph_oracle_memo: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
        self._segment_vector_memo: dict[tuple[str, str], tuple[tuple[Any, ...], dict[Any, Any]]] = {}
        self._passage_bm25_index = None
        self._fact_indexes = threading.local()
        self._retrieval_result_cache_nonce = secrets.token_hex(16)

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
            # Different names can yield the same filename. Only reuse a handle
            # for the exact tenant whose ownership was checked on open.
            owner = (self.root_dir, str.__str__(tenant_id))
            cached = self._tenant_connections.get(owner)
            if cached is not None:
                self._maybe_trim_source_changes(cached, tenant_id)
                return cached
            path = self._tenant_db_path(tenant_id)
            key = str(path)
            if key in self._connections:
                raise ValueError("tenant database ownership mismatch")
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
            self._tenant_connections[owner] = conn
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
        version = check_schema_version(conn)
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
                version == SCHEMA_VERSION and stamp_row is not None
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
            version = check_schema_version(conn)
            SqliteEngine._validate_tenant_file_owner(conn, tenant_id)
            previous = _installed_triggers(conn)
            for statement in BASE_STATEMENTS:
                conn.execute(statement)
            evidence_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(evidence)")
            }
            if "document_segment_id" not in evidence_columns:
                conn.execute("ALTER TABLE evidence ADD COLUMN document_segment_id TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS evidence_erased_source ON evidence"
                         f"(tenant_id, branch, source_type, {_REPLAY_KEY}) WHERE erased=1")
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
            # Only rows awaiting backfill belong in the index. Inserts by
            # current clients need no extra index page in their commit.
            index = "evidence_anchor_version_idx"
            ddl = f"CREATE INDEX {index} ON evidence(anchor_version) WHERE {_STALE_ANCHOR}"
            prior = conn.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (index,)).fetchone()
            if not prior or prior[0] != ddl:
                conn.execute(f"DROP INDEX IF EXISTS {index}")
                conn.execute(ddl)
            refresh_evidence_fts(conn)
            # A trigger repair restores future events. Mark the missing interval
            # explicitly so later unrelated changes cannot mask a correction.
            repaired = False
            for name, sql in _SOURCE_TRIGGERS.items():
                if previous.get(name) == sql:
                    continue
                if name in previous:
                    conn.execute(f"DROP TRIGGER IF EXISTS {name}")
                    conn.execute(sql)
                repaired |= name.startswith("memory_source_")
            if repaired:
                conn.execute("UPDATE memory_source_revisions SET revision=revision+1 WHERE tenant_id=?", (tenant_id,))
                conn.execute("INSERT INTO memory_source_changes SELECT tenant_id, revision, '*', '*', '*' "
                             "FROM memory_source_revisions WHERE tenant_id=?", (tenant_id,))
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
            ensure_audit_lookup(conn)
            if version < 2:
                split_audit_maps(conn, tenant_id)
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
        if not conn.execute(f"SELECT 1 FROM evidence WHERE {_STALE_ANCHOR} LIMIT 1").fetchone():
            return
        eligible = f"erased = 0 AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL}"
        stale_sql = f"""SELECT rowid, created_at, actor, temporal_anchors, temporal_intervals,
                               CASE WHEN {eligible} THEN content END AS content,
                               CASE WHEN {eligible} THEN metadata END AS metadata
                        FROM evidence WHERE {_STALE_ANCHOR} LIMIT ?"""
        deadline = time.monotonic() + budget_s
        while True:
            try:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    # Erasure is re-checked inside each transaction, so a forget always wins.
                    rows = conn.execute(stale_sql, (batch,)).fetchall()
                    updates: list[tuple[str, int, str, int]] = []
                    intervals_only = []
                    stamps = []
                    for row in rows:
                        anchors, intervals = [], []
                        if row["content"]:
                            try:
                                meta = json_value(row["metadata"] or "{}")
                                source_tz = meta.get("source_timezone")
                            except (ValueError, AttributeError):
                                meta, source_tz = {}, None
                            anchors, intervals = extract_write_time_dates(
                                row["content"], created_at=anchor_reference_time(row["created_at"], meta),
                                actor=row["actor"], tz=source_tz,
                            )
                        anchor_text = format_temporal_anchor_index_text(anchors) if anchors else ""
                        interval_text = json_text(intervals)
                        if anchor_text != (row["temporal_anchors"] or ""):
                            updates.append((anchor_text, version, interval_text, row["rowid"]))
                        elif interval_text != row["temporal_intervals"]:
                            intervals_only.append((version, interval_text, row["rowid"]))
                        else:
                            stamps.append(row["rowid"])
                    # Only dates that actually changed need to regenerate their search tokens.
                    if stamps:
                        conn.execute("UPDATE evidence SET anchor_version = ? WHERE rowid IN "
                                     "(SELECT value FROM json_each(?))", (version, json_text(stamps)))
                    conn.executemany(
                        "UPDATE evidence SET anchor_version = ?, temporal_intervals = ? WHERE rowid = ?",
                        intervals_only,
                    )
                    if updates:
                        conn.executemany(
                            "UPDATE evidence SET temporal_anchors = ?, anchor_version = ?, temporal_intervals = ? "
                            "WHERE rowid = ?",
                            updates,
                        )
                    if updates or intervals_only:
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
        with self._async_access_lock:
            q, thread = self._async_access_queue, self._async_access_thread
            self._async_access_queue = self._async_access_thread = None
        if q is not None and thread is not None:
            q.put(None)
            thread.join(timeout=BUSY_TIMEOUT_MS / 1000)
        with self._lock:
            if q is not None:
                q.closed = True
            for conn in self._connections.values():
                conn.close()
            self._connections.clear()
            self._tenant_connections.clear()
            self._discard_search_caches()
            self._registries.clear()
            self.__dict__.pop("_learning_state_cache", None)
            self.__dict__.pop("_knowledge_context_cache", None)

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
    ) -> bool:
        """Append within the caller's transaction. A repeated event is never a new receipt."""
        record = audit_record(tenant_id, actor, op, target_id, diff, source, trust_tier,
                              capability_tags, event_id, occurred_at or utc_now())
        if event_id is not None and conn.execute(
            "SELECT 1 FROM audit_log WHERE json_valid(record) "
            "AND json_extract(record, '$.id') = ? LIMIT 1", (event_id,),
        ).fetchone():
            return False
        conn.execute("INSERT INTO audit_log(tenant_id, record) VALUES (?, ?)", (tenant_id, json_text(record)))
        self.metrics.increment("sqlite.audit.writes")
        return True

    @staticmethod
    def _main_sources(
        conn: sqlite3.Connection, tenant_id: str, cids: Iterable[str], fields: tuple[str, ...],
    ) -> dict[str, dict[str, Any]]:
        sources = {}
        for row in sqlite_evidence_rows(conn, tenant_id, "main", dict.fromkeys(cids), "cid, " + ", ".join(fields)):
            source = dict(row)
            source["capability_tags"] = json_value(source["capability_tags"])
            if "access_policy" in source:
                source["access_policy"] = json_value(source["access_policy"])
            sources[row["cid"]] = source
        return sources

    def _working_sources(
        self, conn: sqlite3.Connection, tenant: str, items: Iterable[WorkingMemoryItem],
    ) -> WorkingSources:
        cids = (cid for row in items for cid in row.evidence_ids)
        return WorkingSources(self._main_sources(conn, tenant, cids, WORKING_SOURCE_FIELDS),
                              self.policy.max_trust_tier, "sqlite")

    def _write_working(
        self, item: WorkingMemoryItem, effective_capacity: int | None, *,
        replacing: bool, supersedes_item_id: str | None, reader: WorkingReader | None,
    ) -> list[str]:
        tenant = item.tenant_id
        scope = (tenant, item.session_id)
        where = "FROM working_memory WHERE tenant_id = ? AND session_id = ?"
        active = where + " AND status = 'active'"
        with self._lock, self._connect(tenant) as conn:
            conn.execute("BEGIN IMMEDIATE")
            replaced = []
            if replacing:
                if conn.execute(f"SELECT 1 {where} AND item_id = ?", (*scope, item.item_id)).fetchone():
                    raise WorkingItemExists(f"working item already exists: {item.item_id!r}")
                field, value = ("kind", item.kind) if supersedes_item_id is None else ("item_id", supersedes_item_id)
                rows = conn.execute(f"SELECT * {active} AND {field} = ?", (*scope, value))
                replaced = working_replacements(item, map(_working_from_row, rows), supersedes_item_id)

            evicted = []
            if effective_capacity is not None and effective_capacity > 0:
                count = conn.execute(f"SELECT COUNT(*) {active}", scope).fetchone()[0]
                deficit = count + 1 - effective_capacity - len(replaced)
                if deficit > 0:
                    rows = conn.execute(
                        f"SELECT * {active} AND kind NOT IN ('active_goal', 'active_constraint', 'current_plan') "
                        "ORDER BY salience, replace(created_at, 'Z', '+00:00'), item_id LIMIT ?", (*scope, deficit + len(replaced)),
                    )
                    removed = {row.item_id for row in replaced}
                    evicted = [_working_from_row(row) for row in rows if row["item_id"] not in removed][:deficit]

            sources = self._working_sources(conn, tenant, (item, *replaced, *evicted))
            superseded = sources.prepare(item, replaced, evicted, supersedes_item_id, reader)
            for batch, eviction in ((replaced, False), (evicted, True)):
                for old in batch:
                    updated = conn.execute(
                        "UPDATE working_memory SET status = 'expired', expired_at = ?, superseded_by = ?, metadata = ? "
                        "WHERE tenant_id = ? AND session_id = ? AND item_id = ? AND status = 'active'",
                        (dt_to_json(item.created_at), old.superseded_by, json_text(old.metadata), *scope, old.item_id),
                    )
                    if updated.rowcount != 1:
                        raise RuntimeError("working-memory replacement lost its serialization claim")
                    receipt = working_receipt(old, "sqlite", incoming=item, evicted=eviction)
                    if not self._audit_row(conn, tenant, **receipt):
                        raise ValueError("working item has an existing audit lifecycle")

            try:
                conn.execute(_WORKING_INSERT, _working_insert_values(item))
            except sqlite3.IntegrityError as exc:
                if exc.sqlite_errorcode in (sqlite3.SQLITE_CONSTRAINT_UNIQUE, sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY):
                    raise WorkingItemExists(f"working item already exists: {item.item_id!r}") from exc
                raise
            if not self._audit_row(conn, tenant, **working_receipt(item, "sqlite", superseded=superseded)):
                raise ValueError("working item has an existing audit lifecycle")
            return superseded

    def _touch_working(
        self, tenant_id, session_id, item_id, clock, salience, salience_delta, extend_ttl_seconds,
    ) -> WorkingMemoryItem | None:
        key = (tenant_id, session_id, item_id)
        with self._lock, self._connect(tenant_id) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM working_memory WHERE tenant_id = ? AND session_id = ? AND item_id = ? "
                "AND status = 'active'", key,
            ).fetchone()
            if row is None:
                return None
            item = _working_from_row(row)
            if not working_touch(item, clock, salience, salience_delta, extend_ttl_seconds):
                return None
            if not self._working_sources(conn, tenant_id, (item,)).refresh(item):
                return None
            conn.execute(
                "UPDATE working_memory SET access_count = ?, last_accessed_at = ?, salience = ?, expires_at = ? "
                "WHERE tenant_id = ? AND session_id = ? AND item_id = ? AND status = 'active'",
                (item.access_count, dt_to_json(item.last_accessed_at), item.salience, dt_to_json(item.expires_at), *key),
            )
            if not self._audit_row(conn, tenant_id, **working_touch_receipt(item, clock)):
                raise ValueError("working item has an existing audit lifecycle")
            return item

    def _read_working(
        self, tenant_id: str, session_id: str, as_of: datetime, item_id: str | None = None,
    ) -> list[WorkingMemoryItem]:
        moment = _working_datetime(as_of, "as_of").isoformat()
        query = ("SELECT * FROM working_memory WHERE tenant_id = ? AND session_id = ? "
                 "AND status = 'active' AND replace(created_at, 'Z', '+00:00') <= ? "
                 "AND replace(expires_at, 'Z', '+00:00') > ?")
        params = [tenant_id, session_id, moment, moment]
        if item_id is None:
            query += " ORDER BY replace(created_at, 'Z', '+00:00') DESC, item_id ASC"
        else:
            query += " AND item_id = ?"
            params.append(item_id)
        with self._lock:
            conn = self._connect(tenant_id)
            items = [_working_from_row(row) for row in conn.execute(query, params)]
            sources = self._working_sources(conn, tenant_id, items)
            return [item for item in items if sources.refresh(item)]

    def get_working(
        self, tenant_id: str, session_id: str, item_id: str, *, as_of: datetime,
    ) -> Any | None:
        """Return a detached active item only inside its half-open TTL window."""
        if item_id is None:
            return None
        rows = self._read_working(tenant_id, session_id, as_of, item_id)
        return rows[0] if rows else None

    def list_working(self, tenant_id: str, session_id: str, *, as_of: datetime) -> list[Any]:
        """List visible working items in the shared created-desc/id order."""
        return self._read_working(tenant_id, session_id, as_of)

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
        sweep = _working_datetime(expired_at, "expired_at")
        query = f"SELECT * FROM working_memory WHERE tenant_id = ? AND {_DUE_WORKING}"
        params: list[Any] = [tenant_id, sweep.isoformat()]
        for column, value in (("session_id", session_id), ("user_id", user_id), ("agent_id", agent_id),
                              ("task_id", task_id), ("json_extract(metadata, '$.branch')", branch)):
            if value is not None:
                query += f" AND {column} = ?"
                params.append(value)
        query += " ORDER BY replace(expires_at, 'Z', '+00:00'), session_id, item_id"
        with self._lock, self._connect(tenant_id) as conn:
            # Claim the sweep before selecting so two engines cannot expire the same row.
            conn.execute("BEGIN IMMEDIATE")
            return self._expire_working_rows(conn, tenant_id, sweep, conn.execute(query, params))

    def _expire_working_rows(self, conn, tenant_id, sweep, rows, *, purging=False):
        """Compaction records the same transitions, then deletes the rows in this transaction."""
        expired = []
        for items in batched(map(_working_from_row, rows), 256):
            sources = self._working_sources(conn, tenant_id, items)
            for item in items:
                if sources.refresh(item) and not purging:
                    expired.append(item)
                item.status, item.expired_at = "expired", sweep
                if not self._audit_row(conn, tenant_id, **working_receipt(item, "sqlite")):
                    raise ValueError("working item has an existing audit lifecycle")
                if purging:
                    continue
                updated = conn.execute(
                    "UPDATE working_memory SET trust_tier = ?, capability_tags = ?, sensitivity = ?, "
                    "access_policy = ?, status = 'expired', expired_at = ? "
                    "WHERE tenant_id = ? AND session_id = ? AND item_id = ? AND status = 'active'",
                    (item.trust_tier, json_text(item.capability_tags), item.sensitivity,
                     json_text(item.access_policy), dt_to_json(sweep), tenant_id, item.session_id, item.item_id),
                )
                if updated.rowcount != 1:
                    raise RuntimeError("working-memory expiry lost its serialization claim")
        return expired

    def _self_generation_budget_usage(self, conn, *, tenant_id: str, branch: str, incoming=()):
        def rows():
            cur = conn.execute(
                "SELECT actor, source_type, trust_tier, metadata, length(CAST(content AS BLOB)) "
                "FROM evidence WHERE tenant_id = ? AND branch = ? AND erased = 0 ORDER BY rowid DESC",
                (tenant_id, branch),
            )
            cur.row_factory = None
            for actor, kind, tier, metadata, size in cur:
                yield actor, kind, tier, json_value(metadata), size

        return self._generation_window(rows, AssertionSources(conn, tenant_id, branch).grounded, incoming)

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

    def _corroboration_revision(self, tenant_id: str):
        """A rolled-back source must never be published to a later promotion."""
        with self._lock:
            conn = self._connect(tenant_id)
            if not conn.in_transaction and (revision := self._graph_revision(conn, tenant_id)) is not None:
                return self._retrieval_result_cache_nonce, *revision

    def _mental_model_marker(self, tenant_id: str, branch: str) -> tuple[int, int]:
        conn = self._connect(tenant_id)
        return conn.total_changes, conn.execute("PRAGMA data_version").fetchone()[0]

    def mental_model_source_revision(self, tenant_id: str) -> int | None:
        with self._lock:
            conn = self._connect(tenant_id)
            return self._source_revision_unlocked(conn, tenant_id) if conn.tracking_schema() is not None else None

    def list_branches(self, tenant_id: str) -> list[str]:
        with self._lock:
            return [row[0] for row in self._connect(tenant_id).execute(
                "SELECT name FROM branches WHERE tenant_id = ? ORDER BY name", (tenant_id,)
            )]

    def _gate_branches(self, tenant, name):
        with self._lock:
            if not self._tenant_db_path(tenant).is_file():
                return {}
            query = "SELECT name, kind, created_at FROM branches WHERE tenant_id=?"
            if name is not None:
                query += " AND name=?"
            rows = self._connect(tenant).execute(query, (tenant,) if name is None else (tenant, name))
            return {key: {"kind": kind, "created_at": at} for key, kind, at in rows}

    def mental_model_source_changes(self, tenant_id: str, branch: str, after: int) -> list[tuple[str, str, str]]:
        if type(after) is not int or after < 0:
            raise ValueError("source revision must be a nonnegative integer")
        with self._lock:
            current = self.mental_model_source_revision(tenant_id)
            return read_source_changes(self._connect(tenant_id), tenant_id, branch, after, current)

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

    def _review_evidence(self, tenant_id, review: EvidenceReview):
        with self._lock:
            for record in self._connect(tenant_id).execute(*review.select(tenant_id)):
                row = dict(record)
                if "metadata" in row:
                    row["metadata"] = json_value(row["metadata"])
                    row["access_policy"] = json_value(row["access_policy"])
                yield row

    def main_evidence(self, tenant_id: str) -> list[Evidence]:
        """Every live main-branch evidence row of the tenant, in insertion order."""
        return self._read_main_evidence(tenant_id)

    def _read_main_evidence(self, tenant_id, *, witnesses=False):
        fields = TEXT_EVIDENCE_FIELDS + ", created_at" if witnesses else "*"
        scope = f" AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL}" if witnesses else ""
        with self._lock:
            rows = self._connect(tenant_id).execute(
                _ordered_evidence(f"tenant_id=? AND branch='main' AND erased=0 AND retired_at IS NULL{scope}", fields),
                (tenant_id,),
            )
            if witnesses:
                return [_evidence_from_row(row) for row in rows]
            rows = rows.fetchall()
        return [_evidence_from_row(row) for row in rows]

    def _statement_candidates(self, source, previous, lookup):
        times = (parse_dt(at).replace(tzinfo=None).isoformat(" ", timespec="microseconds")
                 for at in (previous.created_at, source.created_at))
        with self._lock:
            return self._connect(source.tenant_id).execute(
                "SELECT e.cid, e.content FROM evidence_fts f CROSS JOIN evidence e USING (tenant_id,branch,cid) "
                "WHERE f.tenant_id=? AND f.branch=? AND e.user_id=? AND e.actor='user' "
                "AND evidence_fts MATCH ? AND e.content<>? "
                f"AND {OBSERVATION_CLOCK}>? AND {OBSERVATION_CLOCK}<? ORDER BY {OBSERVATION_CLOCK} DESC, e.cid DESC",
                (source.tenant_id, source.branch, source.user_id, " OR ".join(t + "*" for t in lookup.prefixes()),
                 source.content, *times),
            ).fetchall()

    def _matching_turn_ids(self, tenant, user, session, actor, tier, text):
        with self._lock:
            return [row[0] for row in self._connect(tenant).execute(
                "SELECT cid FROM evidence WHERE tenant_id=? AND user_id=? AND branch='main' "
                "AND source_type='learning_turn' AND erased=0 AND retired_at IS NULL "
                "AND session_id=? AND actor=? AND trust_tier=? AND content=? "
                "AND json_valid(metadata) AND json_type(metadata)='object' "
                "AND json_valid(access_policy) AND json_valid(capability_tags) ORDER BY created_at DESC, rowid DESC",
                (tenant, user, session, actor, tier, text),
            )]

    def _repeated_template(self, tenant, user, session, prefix):
        with self._lock:
            return len(self._connect(tenant).execute(
                "SELECT DISTINCT session_id FROM evidence WHERE tenant_id=? AND user_id=? AND branch='main' "
                "AND source_type='learning_turn' AND erased=0 AND retired_at IS NULL AND actor='user' "
                "AND session_id<>'' AND session_id<>? AND json_valid(metadata) "
                "AND length(json_extract(metadata,'$.prefix_hash'))=64 AND json_extract(metadata,'$.prefix_hash')=? LIMIT 2",
                (tenant, user, session, prefix),
            ).fetchall()) == 2

    def _prior_user_turns(self, source, *, session_only):
        """Newest first, including neutral turns that block cross-session focus."""
        session = " AND session_id IS ?" if session_only else ""
        before = parse_dt(source.created_at).replace(tzinfo=None).isoformat(" ", timespec="microseconds")
        args = (source.tenant_id, source.branch, source.user_id, before)
        with self._lock:
            cursor = self._connect(source.tenant_id).execute(
                "SELECT cid, user_id, actor, branch, metadata, created_at, session_id, content "
                "FROM evidence WHERE tenant_id = ? AND branch = ? AND user_id = ? AND actor = 'user' "
                f"AND {OBSERVATION_CLOCK} < ?{session} ORDER BY {OBSERVATION_CLOCK} DESC, cid DESC",
                (*args, source.session_id) if session_only else args,
            )
            for row in cursor:
                data = dict(row)
                try:
                    metadata = json_value(data["metadata"])
                except (TypeError, ValueError):
                    metadata = {}
                data["metadata"] = metadata if isinstance(metadata, dict) else {}
                yield data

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
        return metadata_field_values((json_value(raw or "{}") for (raw,) in rows), fields)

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
        counters = self._trim_counters
        counters[tenant_id] = counters.get(tenant_id, 0) + 1
        if counters[tenant_id] % self._TRIM_EVERY or self._trimming:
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
            if self._source_transaction_state is not None or self._trimming:
                return 0
            self._trimming = True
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
                        # Opportunistic cleanup runs on the reader's thread.
                        # If a peer is writing, leave the batch for a later read.
                        if _conn is not None:
                            begin_immediate(conn, nowait=True)
                        cursor = conn.execute(
                            "DELETE FROM memory_source_changes WHERE tenant_id = ? AND revision < ?",
                            (tenant_id, upper),
                        )
                    removed += cursor.rowcount or 0
            finally:
                self._trimming = False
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
                self._discard_search_caches()
                self._registries.clear()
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

    def _admit_evidence(self, ev: Evidence, branch: str, fresh_capture: bool) -> tuple[str, bool]:
        with self._source_operation(ev.tenant_id, branch):
            if ev.retired_at is not None:
                raise ValueError("append_evidence cannot set retired_at")
            return self._append_evidence_impl(ev, branch, fresh_capture)

    def _append_evidence_impl(self, ev: Evidence, branch: str, fresh_capture: bool) -> tuple[str, bool]:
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
            reality_class = self._classify_evidence_reality(ev)
            cid = ev.computed_cid()
            stored = None
            # Acquire the writer slot before checking tombstones and the generation
            # budget. A concurrent forget or append may commit while we wait.
            with self._source_write(conn):
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                self._require_branch(conn, ev.tenant_id, branch)
                if not fresh_capture:
                    # +rowid preserves Local's first-match order without favoring
                    # an ordered scan of every tombstone over two index probes.
                    rows = conn.execute(
                        "SELECT cid, user_id, sensitivity, document_segment_id FROM evidence "
                        "WHERE tenant_id = ? AND branch = ? AND erased = 1 AND source_type = ? "
                        f"AND {_REPLAY_KEY} IN ('', ?) AND content_pointer IS ? AND modality = ? ORDER BY +rowid",
                        (ev.tenant_id, branch, ev.source_type, (ev.document_segment_id or "")[:REPLAY_PREFIX],
                         ev.content_pointer, ev.modality),
                    )
                    cid = erased_replay_cid(
                        rows,
                        content=ev.content, tenant_id=ev.tenant_id, source_type=ev.source_type,
                        content_pointer=ev.content_pointer, modality=ev.modality,
                        user_id=ev.user_id, document_segment_id=ev.document_segment_id,
                    ) or cid
                existing = conn.execute(
                    "SELECT erased FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ?",
                    (ev.tenant_id, branch, cid),
                ).fetchone()
                diff = self._append_diff(ev, branch, erased=existing and existing[0])
                if existing is not None:
                    op = "append_evidence.blocked_erased_replay" if existing[0] else "append_evidence.noop_dedup"
                else:
                    budget = self._generation_budget(ev, branch, reality_class, conn)
                    if budget is not None and not budget["allowed"]:
                        op = "append_evidence.self_generation_budget_deferred"
                        diff = self._deferred_generation_diff(ev, branch, reality_class, budget)
                    else:
                        op = "append_evidence"
                        stored = self._stored_evidence(ev, cid, branch, access_policy, reality_class, budget)
                        self._insert_evidence_row(conn, stored)
                self._audit_row(
                    conn, ev.tenant_id, ev.actor, op, cid, diff,
                    source=ev.source_type, trust_tier=ev.trust_tier, capability_tags=ev.capability_tags,
                )
            if stored is None:
                return cid, False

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
            return cid, True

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

    @contextmanager
    def _locked_source(self, tenant_id, cid, branch):
        conn = self._connect(tenant_id)
        with self._source_write(conn):
            # A deferred read followed by a write could lose a concurrent edit.
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            yield conn, (tenant_id, branch, cid)

    def _backfill_source_privacy(self, tenant_id, cid, branch, actor, source, prepare):
        with self._locked_source(tenant_id, cid, branch) as (conn, key):
            row = conn.execute(
                "SELECT metadata, source_type, sensitivity, access_policy, trust_tier, capability_tags "
                "FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ? AND erased = 0", key,
            ).fetchone()
            if row is None:
                return False
            plan = prepare(row["sensitivity"], json_value(row["access_policy"]), json_value(row["metadata"]),
                           row["source_type"])
            clear = ", embedding = NULL" if plan.clear_embedding else ""
            conn.execute(
                f"UPDATE evidence SET sensitivity = ?, access_policy = ?, metadata = ?{clear} "
                "WHERE tenant_id = ? AND branch = ? AND cid = ? AND erased = 0",
                (plan.target_sensitivity, json_text(plan.access_policy), json_text(plan.metadata), *key),
            )
            erase_pages_sql(conn.cursor(), tenant_id, branch, {cid})
            self._purge_embedding_cache_row(conn, tenant_id, cid)
            self._audit_row(conn, tenant_id, actor, "backfill_evidence_privacy", cid, plan.audit_diff, source=source,
                            trust_tier=row["trust_tier"], capability_tags=json_value(row["capability_tags"]))
        return True

    def _change_source_status(self, tenant_id, cid, branch, change):
        with self._locked_source(tenant_id, cid, branch) as (conn, key):
            row = conn.execute(
                "SELECT trust_tier, capability_tags FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ? "
                "AND erased = 0 AND retired_at IS NULL", key,
            ).fetchone()
            if row is None or (not change.retiring and row["trust_tier"] != change.expected):
                return False
            if change.retiring:
                column, value, tier = "retired_at", dt_to_json(utc_now()), row["trust_tier"]
            else:
                column, value, tier = "trust_tier", change.target, change.target
            conn.execute(
                f"UPDATE evidence SET {column} = ? WHERE tenant_id = ? AND branch = ? AND cid = ? "
                "AND erased = 0 AND retired_at IS NULL", (value, *key),
            )
            erase_pages_sql(conn.cursor(), tenant_id, branch, {cid}, models=change.retiring)
            change.audit(self._audit_row, conn, tenant_id, cid=cid, tier=tier, tags=json_value(row["capability_tags"]))
        if change.retiring:
            self._passage_bm25_index = None
            self._retrieval_result_cache_nonce = secrets.token_hex(16)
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
            return json_value(row["record"]) if row else None

    def list_document_records(
        self, tenant_id: str, branch: str = "main"
    ) -> list[dict[str, Any]]:
        with self._source_operation(tenant_id, branch, writable=False):
            document_key(tenant_id, "document-list", "document-list", branch)
            conn = self._connect(tenant_id)
            return [
                json_value(row["record"])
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
            erase_pages_sql(conn.cursor(), tenant_id, branch, set(removed), models=True)
            conn.execute(
                "DELETE FROM graph_ppr_cache WHERE tenant_id = ? AND branch = ?",
                (tenant_id, branch),
            )
            self._discard_search_caches()
            self._registries.clear()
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
            saved = scrub_document_record(json_value(row["record"]), erased_cids)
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
        return json_value(row["record"]) if row is not None else None

    def list_mental_model_records(
        self, tenant_id: str, branch: str = "main", *, owner_id: str | None = None
    ) -> list[dict[str, Any]]:
        model_key(tenant_id, "list", branch)
        sql = "SELECT record FROM mental_models WHERE tenant_id = ? AND branch = ?"
        args = [tenant_id, branch]
        if owner_id is not None:
            sql += " AND json_extract(record, '$.owner_id') = ?"
            args.append(owner_id)
        with self._lock:
            return [json_value(row[0]) for row in self._connect(tenant_id).execute(sql + " ORDER BY model_id", args)]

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
                current = json_value(row["record"]) if row is not None else None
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
        return saved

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

    def get_evidence(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> Evidence | None:
        with self._source_operation(tenant_id, branch, writable=False):
            ev = self._fetch_evidence(tenant_id, cid, branch)
            if ev and not ev.erased:
                return ev
            return None

    _get_evidence_orig = get_evidence

    def _evidence_page(self, tenant_id, branch, cids, *, vectors):
        fields = "evidence.*" if vectors else TEXT_EVIDENCE_FIELDS + ", created_at"
        with self._source_operation(tenant_id, branch, writable=False):
            rows = sqlite_evidence_rows(
                self._connect(tenant_id), tenant_id, branch, cids, fields, "AND erased = 0"
            )
            by_id = {row["cid"]: row for row in rows}
            return [_evidence_from_row(by_id[cid]) if cid in by_id else None for cid in cids]

    def _citation_rows(self, tenant: str, branch: str, ids, *, dialogue=False, host_turns=False, dated=False):
        return self._evidence_column(tenant, ids, branch, "custody", dialogue=dialogue, host_turns=host_turns, dated=dated)

    def _evidence_column(
        self, tenant_id: str, cids: Iterable[str], branch: str, field: str, *, dialogue=False, host_turns=False, dated=False
    ) -> dict[str, Any]:
        """Read one small column without decoding content or embeddings."""
        wanted = list(dict.fromkeys(cid for cid in cids if cid))
        if not wanted:
            return {}
        projection = {
            "capture": "user_id, actor, session_id, erased",
            "turn": "user_id, actor, content_pointer, source_type, modality",
            "custody": ("user_id, source_type, metadata, document_segment_id, "
                        "trust_tier, sensitivity, capability_tags, access_policy"),
            "metadata": "metadata", "created_at": "created_at", "experiment": "1",
        }[field]
        if dialogue is True or dated:
            projection += ", created_at"
        if dialogue == "user":
            projection += ", actor, CASE WHEN actor = 'user' THEN content END AS content"
        elif dialogue:
            projection += ", actor, session_id, CASE WHEN actor IN ('user','assistant') THEN content END AS content"
        clause = "" if field == "capture" else "AND erased = 0"
        if host_turns:
            projection += ", actor, content"
            clause = "AND actor = 'user' AND source_type = 'learning_turn' " + clause
        if field in {"created_at", "custody"}:
            clause += " AND retired_at IS NULL"
        if field == "experiment":
            clause += (r" AND retired_at IS NULL AND actor <> 'assistant' "
                       r"AND (instr(content, 'python_expression') OR instr(content, '\u00'))")
        found: dict[str, Any] = {}
        decoded = {}
        with self._source_operation(tenant_id, branch, writable=False):
            conn = self._connect(tenant_id)
            for row in sqlite_evidence_rows(conn, tenant_id, branch, wanted, "cid, " + projection, clause):
                if field == "custody":
                    data = dict(row, tenant_id=tenant_id, branch=branch)
                    if dialogue is True:
                        data["created_at"] = parse_dt(data["created_at"])
                    decode_custody_json(data, ("metadata", "capability_tags", "access_policy"), decoded)
                    found[row[0]] = data
                elif field in {"turn", "capture"}:
                    found[row[0]] = row[1:]
                elif field == "experiment":
                    found[row[0]] = True
                elif field == "metadata":
                    found[row[0]] = json_value(row[1])
                elif (stamp := parse_dt(row[1])) is not None:
                    found[row[0]] = stamp
        return found

    def _citing(self, tenant_id, cids, branch, *, listing):
        wanted = [cid for cid in dict.fromkeys(cids) if cid]
        if not wanted:
            return []
        with self._lock:
            rows = self._connect(tenant_id).execute(
                f"SELECT {'id' if listing else _ASSERTION_COLUMNS} FROM assertions WHERE {_CITING['assertions']} "
                "AND status IN ('active', 'contested', ?4) ORDER BY rowid",
                (tenant_id, branch, json.dumps(wanted), "candidate" if listing else "superseded"),
            )
            return {row[0] for row in rows} if listing else [_assertion_from_row(row) for row in rows]

    def evidence_is_erased(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> bool:
        """Engine-neutral tombstone probe (see ``MemoryEngine.evidence_is_erased``).

        A tombstoned row is retained with ``erased = 1`` as the replay blocklist
        (``_fetch_evidence`` is store-core: no erased/policy masking); a legal
        hard-delete removes the row and returns False.
        """
        with self._lock:
            row = self._connect(tenant_id).execute(
                "SELECT erased FROM evidence WHERE tenant_id=? AND branch=? AND cid=?", (tenant_id, branch, cid),
            ).fetchone()
            return bool(row and row[0])

    _erased_probe_orig = evidence_is_erased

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

    def _update_source_metadata(self, tenant_id, cid, patch, branch, actor, source):
        with self._locked_source(tenant_id, cid, branch) as (conn, key):
            row = conn.execute(
                "SELECT metadata, source_type, sensitivity, access_policy, trust_tier, capability_tags "
                "FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ? AND erased = 0", key,
            ).fetchone()
            if row is None:
                return False
            current = json_value(row["metadata"])
            updated, diff, scrub = metadata_update(current, patch, branch, row["source_type"])
            if current.get("embedding_space") != updated.get("embedding_space"):
                conn.execute("DELETE FROM evidence_segment_vectors WHERE tenant_id = ? AND branch = ? AND cid = ?", key)
            conn.execute(
                "UPDATE evidence SET metadata = ? WHERE tenant_id = ? AND branch = ? AND cid = ? AND erased = 0",
                (json_text(updated), *key),
            )
            if scrub:
                erase_pages_sql(conn.cursor(), tenant_id, branch, {cid})
            if _metadata_patch_tightens_privacy(patch) or not self._embedding_cache_admits(
                sensitivity=int(row["sensitivity"]), access_policy=json_value(row["access_policy"]), erased=False,
            ):
                self._purge_embedding_cache_row(conn, tenant_id, cid)
            self._audit_row(conn, tenant_id, actor, "update_evidence_metadata", cid, diff, source=source,
                            trust_tier=row["trust_tier"], capability_tags=json_value(row["capability_tags"]))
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

    def _embedding_write(self, conn: sqlite3.Connection):
        if self._embedding_batch_connection is not None:
            if conn is not self._embedding_batch_connection or not conn.in_transaction:
                raise RuntimeError("embedding migration connection mismatch")
            return nullcontext()
        return conn

    def _write_evidence_vectors(self, tenant_id, update: _EvidenceVectors):
        cid, branch = update.cid, update.branch
        conn = self._connect(tenant_id)
        batch = self._embedding_batch_connection is not None
        with self._embedding_write(conn) if batch else self.source_transaction(tenant_id, branch):
            key = tenant_id, branch, cid
            fields, guard, args = f"{EMBEDDING_DIMS_SQL} AS width", "", ()
            if update.segments is not None:
                fields += ", length(content) AS chars"
                guard = " AND modality = 'text'"
            elif update.expected_content is not None:
                guard, args = " AND embedding IS NULL AND content = ?", (update.expected_content,)
            raw = conn.execute(
                f"SELECT source_type, trust_tier, capability_tags, sensitivity, access_policy, metadata, retired_at, {fields} "
                f"FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ? AND erased = 0{guard}", (*key, *args),
            ).fetchone()
            if raw is None:
                return False
            row = _embedding_record(raw)
            chars = row.get("chars")
            if chars is not None and any(type(end) is int and end > chars for _, end, _ in update.segments):
                # length(text) stops at NUL. Read the body only when SQLite may have undercounted.
                full = conn.execute(
                    "SELECT content FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ? "
                    "AND instr(content, char(0)) > 0", key,
                ).fetchone()
                if full:
                    chars = len(full[0])
            if not update.applies(row["metadata"], row["width"], chars):
                return False
            partition = self._source_partition_sql(conn, tenant_id, branch, row=row)
            if update.segments is not None:
                if partition == "none":
                    return False
                conn.execute("DELETE FROM evidence_segment_vectors WHERE tenant_id = ? AND branch = ? AND cid = ?", key)
                conn.executemany(
                    "INSERT INTO evidence_segment_vectors "
                    "(tenant_id, branch, cid, segment_index, char_start, char_end, embedding) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    update.rows(key, pack_embedding),
                )
            elif partition != "none":
                try:
                    blob = pack_embedding(update.embedding, dtype=stored_embedding_dtype())
                except OverflowError:
                    return False
                metadata = update.stamped(row["metadata"], partition)
                conn.execute(
                    "UPDATE evidence SET metadata = ?, embedding = ? "
                    "WHERE tenant_id = ? AND branch = ? AND cid = ? AND erased = 0",
                    (json_text(metadata), blob, *key),
                )
            update.audit(self._audit_row, conn, tenant_id, partition=partition, source_type=row["source_type"],
                         tier=row["trust_tier"], tags=json_value(row["capability_tags"]))
        return partition != "none"

    def _segment_vector_map(
        self, tenant_id: str, branch: str
    ) -> dict[tuple[str, str, str], list[DenseSegment]]:
        """Cache packed spans only at committed, tracked revisions."""
        with self._lock:
            conn = self._connect(tenant_id)
            key = tenant_id, branch
            fingerprint = None
            if not conn.in_transaction and (schema := conn.tracking_schema()) is not None:
                fingerprint = id(conn), schema, self._derived_revision(conn, "segment_revision")
                cached = self._segment_vector_memo.get(key)
                if cached is not None and cached[0] == fingerprint:
                    return cached[1]
            segments: dict[tuple[str, str, str], list[DenseSegment]] = {}
            for row in conn.execute(
                "SELECT cid, segment_index, char_start, char_end, embedding FROM evidence_segment_vectors "
                "WHERE tenant_id = ? AND branch = ? ORDER BY cid, segment_index",
                (tenant_id, branch),
            ):
                vector = (memoryview(embedding_blob_to_f64_bytes(row[4])).cast("d")
                          if sys.byteorder == "little" else unpack_embedding(row[4]))
                segments.setdefault((tenant_id, branch, row[0]), []).append((row[1], row[2], row[3], vector))
            if fingerprint is not None:
                self._segment_vector_memo[key] = (fingerprint, segments)
            return segments

    @staticmethod
    def _source_partition_sql(
        conn: sqlite3.Connection, tenant_id: str, branch: str, cids: Sequence[str] = (), *,
        row: Any = None, partition: str = "public",
    ) -> str:
        def fetch(ids):
            rows = sqlite_evidence_rows(conn, tenant_id, branch, ids,
                                        "cid, sensitivity, access_policy, metadata, source_type",
                                        "AND erased = 0 AND retired_at IS NULL")
            return {r["cid"]: {**r, "access_policy": json_value(r["access_policy"]),
                               "metadata": json_value(r["metadata"])} for r in rows}

        return source_embedding_partition(fetch, cids, row=row, partition=partition)

    def _write_projection_embedding(self, update: ProjectionEmbedding) -> bool:
        tenant, branch, table = update.tenant_id, update.branch, update.table

        def lookup(group, key):
            columns, where, params = projection_selection(
                group, tenant, branch, key, with_text=update.expected is not None and group == table,
            )
            raw = conn.execute(
                f"SELECT {columns}, embedding IS NOT NULL AS embedded, embedding_space "
                f"FROM {group} WHERE {where}", params,
            ).fetchone()
            return _embedding_record(raw) if raw is not None else None

        def sources(cids, partition):
            return self._source_partition_sql(conn, tenant, branch, cids, partition=partition)

        with self._lock:
            conn = self._connect(tenant)
            with self._embedding_write(conn):
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                row = lookup(table, update.item_id)
                if row is None or not update.applies(row, row["embedded"], row["embedding_space"]):
                    return False
                blob, stamp = None, None
                if update.embedding is not None:
                    if update.partition(row, lookup, sources) == "none":
                        tier = row.get("trust_tier") if table == "assertions" else None
                        update.audit(self._audit_row, conn, tenant, tier=tier)
                        return False
                    blob = pack_embedding(update.embedding, dtype=stored_embedding_dtype())
                    stamp = update.space
                _, where, params = projection_selection(table, tenant, branch, update.item_id)
                assignments, values = "embedding = ?, embedding_space = ?", [blob, stamp]
                if table == "knowledge_pages":
                    # Never leave a second, stale vector in a legacy page.
                    maint = row["maintenance"] or {}
                    if "embedding" in maint or "embedding_space" in maint:
                        maint.pop("embedding", None)
                        maint.pop("embedding_space", None)
                        assignments += ", maintenance = ?"
                        values.append(json_text(maint))
                conn.execute(f"UPDATE {table} SET {assignments} WHERE {where}", (*values, *params))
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

    def _collect_embedding_targets(
        self, tenant_id: str, branch: str, targets: EmbeddingTargets, start: str, user_id: str | None
    ) -> None:
        for group, row in self._embedding_rows(tenant_id, branch, targets, start, user_id):
            targets.add(group, row)

    def _embedding_rows(
        self, tenant_id: str, branch: str | None, targets: EmbeddingTargets | None = None,
        start: str = "", user_id: str | None = None,
    ) -> Iterable[tuple[str, dict[str, Any]]]:
        """Read pending maintenance rows or all eligible rows for an offline model migration."""
        migration = targets is None
        space = targets.space if targets else None

        # Only fixed columns and predicates from the calls below enter the query.
        # Bind all user input and apply the owner filter before rotating the window.
        def scan(group: str, key: str, fields: str, where: str, *args: Any):
            table = "evidence" if group == "evidence_segments" else group
            conditions = ["tenant_id = ?"]
            params: list[Any] = [tenant_id]
            if group != "preferences":
                if migration:
                    fields += ", branch"
                if branch is not None:
                    conditions.append("branch = ?")
                    params.append(branch)
            if user_id is not None:
                owner = "json_extract(record, '$.user_id')" if group == "preferences" else "user_id"
                conditions.append(f"{owner} = ?")
                params.append(user_id)
            conditions.append(where)
            params.extend(args)
            if not migration and group != "evidence_segments":
                due = "embedding IS NULL"
                if space is not None:
                    stamp, guard = "embedding_space", ""
                    if group == "evidence":
                        stamp = "json_extract(metadata, '$.embedding_space')"
                        guard = "json_extract(metadata, '$.media_embedding') IS NULL AND "
                    missing = f"{stamp} IS NULL OR " if targets.restamp else ""
                    due += f" OR ({guard}({missing}{stamp} != ?))"
                    params.append(space)
                conditions.append(f"({due})")
            sql = f"SELECT {fields} FROM {table} e WHERE {' AND '.join(conditions)}"
            if not migration:
                sql += f" ORDER BY {key} < ?, {key}"
                params.append(start)
            for raw in conn.execute(sql, params):
                yield group, _embedding_record(raw)
                if targets is not None and targets.full(group):
                    break

        with self._lock:
            conn = self._connect(tenant_id)
            live = f"erased = 0 AND retired_at IS NULL AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL}"
            identity = "cid, user_id, source_type, sensitivity, access_policy, metadata"
            if migration:
                identity += ", trust_tier, document_segment_id, tenant_id"
                live += " AND modality = 'text' AND content != ''"
            yield from scan("evidence", "cid", f"{identity}, content", live)
            if not migration:
                # CASE avoids loading the long content of already segmented rows.
                yield from scan("evidence_segments", "cid", identity,
                    f"{live} AND embedding IS NOT NULL AND modality = 'text' "
                    "AND CASE WHEN EXISTS (SELECT 1 FROM evidence_segment_vectors s WHERE s.tenant_id = e.tenant_id "
                    "AND s.branch = e.branch AND s.cid = e.cid) THEN 0 ELSE length(content) >= ? END",
                    SEGMENT_MIN_CHARS)
            for spec in projection_scans():
                yield from scan(*spec)

    def _source_evidence(self, tenant_id, branch, source_type, identity=None):
        query = "tenant_id=? AND branch=? AND erased=0 AND source_type=?"
        args = (tenant_id, branch, source_type)
        if identity is not None:
            query += " AND source_identity=?"
            args += (identity,)
        with self._lock:
            return [_evidence_from_row(row) for row in self._connect(tenant_id).execute(_ordered_evidence(query), args)]

    def _branch_assertions(self, tenant_id, branch, cids=None):
        clause, args = "tenant_id=? AND branch=?", (tenant_id, branch)
        if cids is not None:
            clause, args = _CITING["assertions"], (*args, sqlite_ids(cids))
        with self._lock:
            rows = self._connect(tenant_id).execute(
                f"SELECT {_ASSERTION_VIEW} FROM assertions WHERE {clause} ORDER BY rowid", args,
            )
            return [_assertion_data(row) for row in rows]

    def _mutation_scope(self, tenant_id, branch):
        with self._lock:
            conn = self._connect(tenant_id)
            facts = {r[0] for r in conn.execute(
                "SELECT id FROM assertions WHERE tenant_id=? AND branch=? AND status='active'", (tenant_id, branch),
            ) if r[0]}
            rows = conn.execute(
                "SELECT cid, CASE WHEN json_type(metadata, '$.summary')='object' "
                "THEN json_extract(metadata, '$.summary') END FROM evidence "
                "WHERE tenant_id=? AND branch=? AND erased=0 AND retired_at IS NULL", (tenant_id, branch),
            )
            live = {cid for cid, summary in rows
                    if cid and not (summary and is_retired_summary_metadata({"summary": json_value(summary)}))}
        return facts, live

    def superseded_fact_ids_on_branch(self, tenant_id, branch, fact_ids):
        with self._lock:
            # A canary forks fresh IDs. Charge each change to the fact in its parent.
            rows = self._connect(tenant_id).execute(
                "SELECT a.id, c.origin_id FROM assertions a LEFT JOIN branch_copies c "
                "ON c.tenant_id=a.tenant_id AND c.branch=a.branch AND c.kind='assertion' AND c.id=a.id "
                "WHERE a.tenant_id=? AND a.branch=? AND a.status='superseded'", (tenant_id, branch),
            )
            return {identifier for row in rows for identifier in row if identifier in fact_ids}

    def export_tenant(self, tenant_id: str, ids: set[str] | None = None) -> dict[str, Any]:
        conn = self._connect(tenant_id)
        if ids is not None:
            # Keyed read for get/supersede: the named rows plus the evidence they cite.
            args = (tenant_id, sqlite_ids(ids))

            def keyed(table, columns="*"):
                return conn.execute(f"SELECT {columns} FROM {table} WHERE tenant_id = ? "
                                    "AND id IN (SELECT value FROM json_each(?)) ORDER BY rowid", args)

            with self._lock:
                rows = {
                    "assertions": [_assertion_data(r) for r in keyed("assertions", _ASSERTION_VIEW)],
                    "relations": [_relation_from_row(r).to_dict() for r in keyed("relations")],
                    "preferences": [json_value(r[0]) for r in keyed("preferences", "record")],
                }
                wanted = set(ids)
                for group in rows.values():
                    for row in group:
                        wanted.update(row.get("source_evidence_cids") or ())
                evidence = [_evidence_from_row(r).to_dict() for r in conn.execute(
                    "SELECT * FROM evidence WHERE tenant_id = ? AND erased = 0 "
                    "AND cid IN (SELECT value FROM json_each(?)) ORDER BY rowid", (tenant_id, sqlite_ids(wanted)),
                )]
            return {"tenant_id": tenant_id, "evidence": evidence, **rows}
        with self._lock:
            evidence = [
                _evidence_from_row(row).to_dict()
                for row in conn.execute(
                    _ordered_evidence("tenant_id = ? AND erased = 0"),
                    (tenant_id,),
                )
            ]
            assertions = [
                _assertion_data(row)
                for row in conn.execute(
                    f"SELECT {_ASSERTION_VIEW} FROM assertions WHERE tenant_id = ? ORDER BY rowid",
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
            audit_log, deletion_log, merge_log = (
                [item for row in conn.execute(
                    f"SELECT record FROM {table} WHERE tenant_id=? ORDER BY seq", (tenant_id,)
                ) if (item := json_value(row["record"])).get("tenant_id", tenant_id) == tenant_id]
                for table in ("audit_log", "deletion_log", "merge_log")
            )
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

    @staticmethod
    def _records(
        conn: sqlite3.Connection, table: str, tenant_id: str
    ) -> list[dict[str, Any]]:
        """JSON-record collections rehydrate to the exact ``to_dict()`` shape."""
        return [
            json_value(row["record"])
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
                    json_value(row["record"])
                    for row in conn.execute("SELECT record FROM merge_log ORDER BY seq")
                )
            finally:
                if owned:
                    conn.close()
        return self._combine_exports(tenant_exports, self._export_branches(), merge_log)

    # --- scan surfaces (dense / lexical / graph) -----------------------------
    #
    # Hydrate just the rows needed for LocalMemoryEngine's read and redaction
    # rules. Dense scans keep packed vectors and lexical reads can use FTS5.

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
        _, max_trust, max_sensitivity = search_limits(filt, self.policy)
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
        raw_blobs: dict[str, bytes | memoryview],
    ) -> None:
        if getattr(oracle, "_embeddings_unpacked", True):
            return
        with self._lock:
            if getattr(oracle, "_embeddings_unpacked", True):
                return
            for key, ev in oracle.evidence.items():
                if ev.embedding is _PACKED_EMBEDDING_PRESENT:
                    # This replaces an internal presence marker with the same persisted
                    # vector. No stored data or visibility policy has changed.
                    object.__setattr__(ev, "embedding", unpack_embedding(raw_blobs.get(key)))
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
            _assertion_fields(old_a) == _assertion_fields(new_a)
            and same_json_object(old_a.access_policy, new_a.access_policy)
            and same_json_object(old_a.scope, new_a.scope)
            and same_json_object(old_a.calibration, new_a.calibration)
        )

    @staticmethod
    def _derived_revision(conn, key):
        return tuple(conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone() or ())

    def _knowledge_watermark(self, tenant_id):
        return self._derived_watermark(tenant_id, "page_revision")

    def _derived_watermark(self, tenant_id, key):
        with self._lock:
            conn = self._connect(tenant_id)
            if not conn.in_transaction and (schema := conn.tracking_schema()) is not None:
                return id(conn), schema, self._derived_revision(conn, key)

    def _scan_oracle(
        self, filt: dict[str, Any], *, with_blobs: bool = False
    ) -> LocalMemoryEngine | tuple[LocalMemoryEngine, dict[str, bytes | memoryview]]:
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
                memo = self._scan_oracle_memo
                schema = conn.tracking_schema()
                if schema is None:
                    oracle, raw_blobs, _meta = self._hydrate_scan_oracle(filt)
                    return (oracle, raw_blobs) if with_blobs else oracle
                scope_key = (
                    tenant_id,
                    branch,
                    max_trust,
                    max_sensitivity,
                    exclude_operational,
                    include_synthesized,
                    # The built-in has stricter width rules than a compatible custom provider.
                    embedding_space_id(self.adapters.embedding),
                    type(self.adapters.embedding) is HashingEmbeddingProvider,
                    schema,
                )
                fp = (
                    conn.total_changes,
                    int(conn.execute("PRAGMA data_version").fetchone()[0]),
                )
                entry = memo.get(scope_key)
                if (entry is not None and include_synthesized and entry["fp"] != fp
                        and entry["page_revision"] != self._derived_revision(conn, "page_revision")):
                    entry = None
                if entry is not None:
                    if entry["fp"] == fp:
                        memo.move_to_end(scope_key)
                    else:
                        current_rev = self._source_revision_unlocked(conn, tenant_id)
                        if current_rev == entry["source_rev"]:
                            entry["fp"] = fp
                            memo.move_to_end(scope_key)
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
                            memo.move_to_end(scope_key)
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
                    memo[scope_key] = entry
                    memo.move_to_end(scope_key)
                    while len(memo) > _CANDIDATE_MEMO_SIZE:
                        memo.popitem(last=False)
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
            if include_synthesized and collection == "observations":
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
        relevant: Iterable[tuple[str, str]],
        *,
        tenant_id: str,
        branch: str,
        max_trust: int,
        max_sensitivity: int,
        exclude_operational: bool,
        current_rev: int,
        fp: tuple[int, int],
        access: dict[tuple[str, str], Any] | None = None,
    ) -> bool:
        """Re-read the ``(collection, item_id)`` rows in ``relevant`` into ``entry``'s
        oracle; False means the entry cannot be patched and must be rehydrated."""
        oracle: LocalMemoryEngine = entry["oracle"]
        raw_blobs: dict[str, bytes | memoryview] = entry["raw_blobs"]
        provider = self.adapters.embedding
        space = embedding_space_id(provider)
        old_item_blobs = getattr(oracle, "_item_raw_blobs", None) or {}
        cited_op: set[str] = entry["cited_operational_cids"]
        ev_rows_to_apply: list[tuple[str, Evidence | None, bytes | None, int | None]] = []
        dates_to_apply = {}
        a_rows_to_apply: list[tuple[str, Assertion | None, bytes | None, int | None]] = []
        p_rows_to_apply: list[tuple[str, Preference | None, bytes | None, int | None]] = []
        extra_cited_cids: set[str] = set()
        # Erased or hard-deleted text must not linger as a BM25 stats-cache key.
        purge_bm25_stats = False

        for collection, item_id in relevant:
            if access is not None:
                # The caller already holds the committed counters. Patch copies of
                # rows in this scope, never re-read their bodies or vector BLOBs.
                mark = access[collection, item_id]
                if collection == "evidence":
                    key = oracle._evidence_key(tenant_id, branch, item_id)
                    if key in oracle.evidence:
                        ev = _shallow_record(oracle.evidence[key])
                        ev._mark_access(mark)
                        ev_rows_to_apply.append((key, ev, None, None))
                elif item_id in oracle.assertions:
                    assertion = _shallow_record(oracle.assertions[item_id])
                    assertion.last_accessed, assertion.access_count = mark
                    a_rows_to_apply.append((item_id, assertion, None, None))
                continue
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
                    ev, blob = _evidence_from_row_packed(row, provider, space)
                    dates_to_apply[key] = _stored_dates(row)
                    if getattr(oracle, "_embeddings_unpacked", False):
                        ev.embedding = unpack_embedding(blob)
                    ev_rows_to_apply.append((key, ev, blob, rowid))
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
                    assertion = _assertion_from_row(row)
                    if isinstance(assertion.source_evidence_cids, list):
                        assertion.source_evidence_cids = intern_cids(assertion.source_evidence_cids)
                    a_blob = _row_vector_blob(row, space)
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
                    pref = Preference.from_dict(json_value(row["record"]))
                    if pref.status == "retracted":
                        purge_bm25_stats = True
                    if isinstance(pref.source_evidence_cids, list):
                        pref.source_evidence_cids = intern_cids(pref.source_evidence_cids)
                    p_rows_to_apply.append((item_id, pref, _row_vector_blob(row, space), rowid))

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

        # Readers may still hold this snapshot. Copy just the collections we
        # replace. Access stamps never change blobs, dates or vector positions.
        next_ev = oracle.evidence.copy() if ev_rows_to_apply else oracle.evidence
        next_assertions = oracle.assertions.copy() if a_rows_to_apply else oracle.assertions
        next_prefs = oracle.preferences.copy() if p_rows_to_apply else oracle.preferences
        next_blobs = raw_blobs
        next_temporal_anchors = oracle._temporal_anchors_cache()
        next_temporal_intervals = oracle._temporal_intervals_cache()
        if access is None and ev_rows_to_apply:
            next_blobs = raw_blobs.copy()
            next_temporal_anchors = next_temporal_anchors.copy()
            next_temporal_intervals = next_temporal_intervals.copy()
        next_item_blobs = old_item_blobs
        next_item_embs = oracle._item_embeddings
        if access is None and (a_rows_to_apply or p_rows_to_apply):
            next_item_blobs = next_item_blobs.copy()
            next_item_embs = next_item_embs.copy()
        unpacked = getattr(oracle, "_embeddings_unpacked", False)

        # Classify the delta as we apply it. Only pure access updates (or a
        # text embedding backfill) and pure appends can keep candidate templates.
        lifecycle_only = insert_only = not p_rows_to_apply
        embedding_changed = mutated = False
        bm25_stale = 0
        touched_evidence: dict[str, Evidence] = {}
        touched_assertions: dict[str, Assertion] = {}
        new_ev_items: list[Evidence] = []
        new_a_items: list[Assertion] = []
        # New keys must follow both the saved order and earlier appends in this batch.
        for key, ev, blob, rowid in ev_rows_to_apply:
            old_ev = next_ev.get(key)
            if old_ev is not None:
                insert_only = False
            if ev is None:
                lifecycle_only = False
                if old_ev is not None:
                    del next_ev[key]
                    next_blobs.pop(key, None)
                    next_temporal_anchors.pop(key, None)
                    next_temporal_intervals.pop(key, None)
                    mutated = True
                    bm25_stale += 1
                continue
            mutated = True
            next_ev[key] = ev
            if access is None:
                if old_ev is None:
                    lifecycle_only = False
                    new_ev_items.append(ev)
                else:
                    if old_ev.content != ev.content:
                        bm25_stale += 1
                    if lifecycle_only and not self._evidence_graph_custody_equal(old_ev, ev):
                        lifecycle_only = False
                    if raw_blobs.get(key) != blob:
                        embedding_changed = True
                        if ev.modality != "text":
                            lifecycle_only = False
                if blob:
                    next_blobs[key] = blob
                else:
                    next_blobs.pop(key, None)
                if (dates := dates_to_apply[key]) is None:
                    next_temporal_anchors.pop(key, None)
                    next_temporal_intervals.pop(key, None)
                else:
                    next_temporal_anchors[key], next_temporal_intervals[key] = dates
                if old_ev is None and rowid is not None:
                    if rowid <= entry["max_ev_rowid"]:
                        return False
                    entry["max_ev_rowid"] = rowid
            if lifecycle_only and ev.cid:
                touched_evidence[ev.cid] = ev

        for kind, scope, rows, store, watermark in (
            ("assertion", branch, a_rows_to_apply, next_assertions, "max_a_rowid"),
            ("preference", "*", p_rows_to_apply, next_prefs, "max_p_rowid"),
        ):
            for item_id, item, blob, rowid in rows:
                old = store.get(item_id)
                if old is not None:
                    insert_only = False
                if item is None:
                    lifecycle_only = False
                    if old is None:
                        continue
                    del store[item_id]
                    bm25_stale += kind == "assertion"
                else:
                    store[item_id] = item
                mutated = True
                if access is not None:
                    touched_assertions[item_id] = item
                    continue
                emb_key = (kind, tenant_id, scope, item_id)
                if kind == "assertion" and item is not None:
                    if old is None:
                        lifecycle_only = False
                        new_a_items.append(item)
                    elif not self._assertion_lifecycle_only_equal(old, item):
                        bm25_stale += 1
                        lifecycle_only = False
                    elif old_item_blobs.get(emb_key) != blob:
                        lifecycle_only = False
                    elif lifecycle_only:
                        touched_assertions[item_id] = item
                if blob is None or blob != old_item_blobs.get(emb_key):
                    next_item_embs.pop(emb_key, None)
                    if blob is None:
                        next_item_blobs.pop(emb_key, None)
                    else:
                        next_item_blobs[emb_key] = blob
                        if unpacked and (vec := unpack_embedding(blob)) is not None:
                            next_item_embs[emb_key] = vec
                if old is None and rowid is not None:
                    if rowid <= entry[watermark]:
                        return False
                    entry[watermark] = rowid

        if insert_only and new_ev_items:
            # An existing row may cite a missing source. Resolving it can flip visibility.
            cited = self._oracle_cited_cids(oracle)
            insert_only = not any(ev.cid in cited for ev in new_ev_items)

        if mutated:
            new_oracle = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
            new_oracle._embeddings_unpacked = unpacked
            new_oracle._packed_dense_cache = {}
            # Postings are pure functions of text. Reuse them across row patches,
            # but never retain erased text or an unbounded number of stale keys.
            stats = oracle._bm25_stats_cache
            stale = oracle._bm25_stats_stale + bm25_stale
            if not purge_bm25_stats and stale <= max(1024, len(stats) // 8):
                new_oracle._bm25_stats_cache = stats
                new_oracle._bm25_stats_stale = stale
            new_oracle._evidence_temporal_anchors = next_temporal_anchors
            new_oracle._evidence_temporal_intervals = next_temporal_intervals
            new_oracle.evidence = next_ev
            new_oracle.assertions = next_assertions
            new_oracle.preferences = next_prefs
            if oracle.observations:
                new_oracle.observations.update(oracle.observations)
            if oracle.knowledge_pages:
                new_oracle.knowledge_pages.update(oracle.knowledge_pages)
            new_oracle._item_raw_blobs = next_item_blobs
            new_oracle._item_embeddings = next_item_embs
            if lifecycle_only:
                # The refreshed rows have the same text and vector positions.
                live_tokens = set()
                for filt, deadline, old_templates in self._live_templates(oracle, utc_now()):
                    updated_templates = _refresh_access_templates(
                        old_templates, touched_evidence, touched_assertions
                    )
                    key = new_oracle._candidate_memo_key(filt)
                    new_oracle._candidate_memo[key] = (deadline, updated_templates)
                    new_oracle._candidate_memo_filts[key] = filt
                    live_tokens.add(updated_templates.index_token)
                if not embedding_changed:
                    new_oracle._packed_dense_cache = {
                        key: value for key, value in oracle._packed_dense_cache.items()
                        if key[0] in live_tokens
                    }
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
                    cited.update(direct_citations(row))
            oracle._cited_cids = cited
        return cited

    @staticmethod
    def _live_templates(oracle, now):
        with oracle._candidate_memo_lock:
            items = [(key, oracle._candidate_memo_filts.get(key), entry)
                     for key, entry in oracle._candidate_memo.items()]
        for key, filt, (deadline, rows) in items:
            if (deadline is None or now < deadline) and filt is not None and key == oracle._candidate_memo_key(filt):
                yield filt, deadline, rows

    def _carry_inserted_templates(
        self,
        oracle: LocalMemoryEngine,
        new_oracle: LocalMemoryEngine,
        new_ev: list[Evidence],
        new_a: list[Assertion],
        raw_blobs: dict[str, bytes | memoryview],
    ) -> None:
        """Splice the projected new rows into each memoized template list and packed
        buffer at the positions a full scan would give them (evidence, then
        assertions, then the rest), so results stay byte-identical."""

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
        built: list[_PackedVectors] = []
        for filt, deadline, old_templates in self._live_templates(oracle, now):
            projected = new_oracle._candidate_hits_uncached(
                filt, evidence_items=new_ev, assertion_items=new_a, include_preferences=False
            )
            ev_hits = [hit for hit in projected if hit.kind == "evidence"]
            a_hits = [hit for hit in projected if hit.kind == "assertion"]
            n_ev = old_templates.evidence_count
            templates = old_templates.with_evidence(
                ev_hits, reuse_hashes=not a_hits and not raw_blobs,
            )
            a_end = len(old_templates)
            if a_hits:
                a_end = n_ev + sum(tpl.kind == "assertion" for tpl in old_templates[n_ev:])
                at = a_end + len(ev_hits)
                templates[at:at] = a_hits
                vars(templates).pop("lexical_texts", None)
                vars(templates).pop("_passage_inputs", None)
            if new_deadline is not None and (deadline is None or new_deadline < deadline):
                deadline = new_deadline
            new_key = new_oracle._candidate_memo_key(filt)
            new_oracle._candidate_memo[new_key] = (deadline, templates)
            new_oracle._candidate_memo_filts[new_key] = filt
            # shortcut: one copy of the whole packed buffer per carried entry; a segmented
            # buffer is the upgrade if this shows up at 100k+ rows.
            for p_key, p_val in old_packed.items():
                if (
                    p_key[0] != old_templates.index_token
                    or p_val is None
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
                indices, stored_flags, rows_bytes, chunks = p_val.indices, p_val.stored, p_val.data, p_val.chunks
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
                    (b for b in built if new_chunks is not None and b.chunks == new_chunks), None
                )
                if shared is not None:
                    new_rows, new_mask = shared.data, shared.mask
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
                packed = _PackedVectors(new_indices, new_stored, new_rows, new_mask, new_chunks)
                built.append(packed)
                new_oracle._packed_dense_cache[(templates.index_token, *p_key[1:])] = packed

    def _hydrate_scan_oracle(
        self, filt: dict[str, Any]
    ) -> tuple[LocalMemoryEngine, dict[str, bytes | memoryview], dict[str, Any]]:
        """Hydrate a candidate-scope oracle by SQL-PREDICATE PUSHDOWN (Task 7,
        spec §4.2 binding scale requirement): rather than loading the whole
        (tenant, branch) — O(tenant-rows) — the WHERE pushes the cheap, indexable
        subset of ``_candidate_hits``'s filter (tenant, branch, NOT erased,
        ``trust_tier <= max_trust``, ``sensitivity <= max_sensitivity``, and for
        assertions ``status IN ('active','contested')``) so only the O(candidates)
        superset is read. When ``_exclude_operational_evidence`` is set, unreferenced
        ``learning_tool_result`` rows are skipped in SQL while any operational rows
        cited by assertions or derived evidence are still hydrated for exact custody
        parity. Only usable, nonempty packed vectors occupy ``raw_blobs``."""
        tenant_id, branch, max_trust, max_sensitivity = self._candidate_scope_bounds(
            filt
        )
        exclude_operational = bool(filt.get("_exclude_operational_evidence"))
        include_synthesized = bool(filt.get("include_synthesized", False))
        oracle = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
        if self._fact_branch and (indexes := getattr(self._fact_indexes, "active", None)) is not None:
            # Reproject the newly authorized texts. Only the term counts are reusable.
            oracle._bm25_stats_cache = indexes.setdefault("lexical", oracle._bm25_stats_cache)
            oracle._trial_indexes = indexes
        oracle._embeddings_unpacked = False
        oracle._packed_dense_cache = {}
        raw_blobs: dict[str, bytes | memoryview] = {}
        item_blobs: dict[tuple[str, str, str, str], bytes | None] = {}
        oracle._item_raw_blobs = item_blobs
        provider = self.adapters.embedding
        space = embedding_space_id(provider)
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
                if include_synthesized:
                    meta["page_revision"] = self._derived_revision(conn, "page_revision")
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
                for row in a_rows:
                    assertion = _assertion_from_row(row)
                    if isinstance(assertion.source_evidence_cids, list):
                        assertion.source_evidence_cids = intern_cids(assertion.source_evidence_cids)
                    oracle.assertions[assertion.id] = assertion
                    a_blob = _row_vector_blob(row, space)
                    if a_blob is not None:
                        item_blobs[("assertion", tenant_id, branch, assertion.id)] = a_blob
                    rowid = int(row["rowid"])
                    if rowid > meta["max_a_rowid"]:
                        meta["max_a_rowid"] = rowid
                for row in p_rows:
                    pref = Preference.from_dict(json_value(row["record"]))
                    if isinstance(pref.source_evidence_cids, list):
                        pref.source_evidence_cids = intern_cids(pref.source_evidence_cids)
                    oracle.preferences[pref.id] = pref
                    p_blob = _row_vector_blob(row, space)
                    if p_blob is not None:
                        item_blobs[("preference", tenant_id, "*", pref.id)] = p_blob
                    rowid = int(row["rowid"])
                    if rowid > meta["max_p_rowid"]:
                        meta["max_p_rowid"] = rowid
                scope = "tenant_id=? AND branch=? AND erased=0 AND trust_tier<=? AND sensitivity<=?"
                if exclude_operational:
                    scope += f" AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL}"
                for row in conn.execute(_ordered_evidence(scope, "rowid, *"), (tenant_id, branch, max_trust, max_sensitivity)):
                    ev, blob = _evidence_from_row_packed(row, provider, space)
                    key = oracle._evidence_key(ev.tenant_id, ev.branch, ev.cid or "")
                    if (dates := _stored_dates(row)) is not None:
                        oracle._temporal_anchors_cache()[key], oracle._temporal_intervals_cache()[key] = dates
                    oracle.evidence[key] = ev
                    if blob:
                        raw_blobs[key] = blob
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
                        o_blob = _row_vector_blob(row, space)
                        if o_blob is not None:
                            item_blobs[("observation", tenant_id, branch, oid)] = o_blob
                    prior_ids = {s["prior_observation_id"] for row in oracle.observations.values()
                                 for s in row["contradiction_history"] if s["prior_observation_id"]}
                    if prior_ids:
                        prior = observation_records_sql(conn.cursor(), tenant_id, branch, prior_ids)
                        for key, old in prior.items():
                            if old["status"] == "superseded":
                                oracle.observations[(tenant_id, key, branch)] = old
                    kp_rows = conn.execute(
                        "SELECT * FROM knowledge_pages WHERE tenant_id = ? AND branch = ? "
                        "AND status = 'active' AND trust_tier <= ? AND sensitivity <= ? ORDER BY rowid",
                        (tenant_id, branch, max_trust, max_sensitivity),
                    ).fetchall()
                    for row in kp_rows:
                        kp_dict = _page_dict_in_space(row, space)
                        pid = kp_dict["page_id"]
                        oracle.knowledge_pages[(tenant_id, pid, branch)] = kp_dict
                        k_blob = _row_vector_blob(row, space)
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
                            pending.update(direct_citations(obs_row))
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
                        op_rows = sqlite_evidence_rows(
                            conn, tenant_id, branch, batch, "evidence.rowid, " + _GRAPH_EVIDENCE_COLUMNS,
                            "AND erased = 0 AND trust_tier <= ? AND sensitivity <= ?", max_trust, max_sensitivity,
                        )
                        for row in op_rows:
                            ev, _ = _evidence_from_row_packed(row, provider, space)
                            key = oracle._evidence_key(ev.tenant_id, ev.branch, ev.cid or "")
                            oracle._temporal_anchors_cache()[key] = []
                            oracle._temporal_intervals_cache()[key] = []
                            oracle.evidence[key] = ev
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
        if (_evidence_fields(old_ev) != _evidence_fields(new_ev)
                or not same_json_object(old_ev.access_policy, new_ev.access_policy)
                or not same_json_object(old_ev.signed_provenance, new_ev.signed_provenance)
                or not isinstance(old_ev.metadata, dict) or not isinstance(new_ev.metadata, dict)):
            return False
        # Lifecycle is reprojected on every changed hit. Other annotations
        # must match in JSON type too, even when Python considers them equal.
        return same_json_object(
            {k: v for k, v in old_ev.metadata.items() if k != "lifecycle"},
            {k: v for k, v in new_ev.metadata.items() if k != "lifecycle"},
        )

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
        with self._lock:
            memo = self._graph_oracle_memo
            schema = conn.tracking_schema() if _candidate_memo_enabled() else None
        if schema is not None:
            with self._lock:
                gkey = (target, branch, has_adapter, schema)
                fp = (
                    conn.total_changes,
                    int(conn.execute("PRAGMA data_version").fetchone()[0]),
                )
                cached = memo.get(gkey)
                if cached is not None:
                    if cached["fp"] == fp:
                        memo.move_to_end(gkey)
                        oracle = cached["oracle"]
                        oracle.policy = self.policy
                        oracle.adapters = self.adapters
                        return oracle
                    current_rev = self._source_revision_unlocked(conn, target)
                    if current_rev == cached["source_rev"]:
                        cached["fp"] = fp
                        memo.move_to_end(gkey)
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
                                        "SELECT * FROM relations WHERE status = 'active' AND tenant_id = ? AND branch = ? AND id = ?",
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
                                cached = memo[gkey] = {**cached, "oracle": new, "ev_cids": ev_cids}
                            if not affects_graph:
                                cached["source_rev"] = current_rev
                                cached["fp"] = fp
                                memo.move_to_end(gkey)
                                oracle = cached["oracle"]
                                oracle.policy = self.policy
                                oracle.adapters = self.adapters
                                return oracle

        oracle = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
        if branch is not None:
            rel_sql = "SELECT * FROM relations WHERE status = 'active' AND tenant_id = ? AND branch = ? ORDER BY rowid"
            ev_sql = f"SELECT {_GRAPH_EVIDENCE_COLUMNS} FROM evidence WHERE tenant_id = ? AND branch = ? ORDER BY rowid"
            params: tuple[str, ...] = (target, branch)
        else:
            rel_sql = "SELECT * FROM relations WHERE status = 'active' AND tenant_id = ? ORDER BY rowid"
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
        if schema is not None:
            with self._lock:
                memo[gkey] = {
                    "oracle": oracle,
                    "source_rev": source_rev,
                    "fp": fp,
                    "ev_cids": ev_cids_loaded,
                }
                memo.move_to_end(gkey)
                while len(memo) > _CANDIDATE_MEMO_SIZE:
                    memo.popitem(last=False)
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
            with self._lock:
                rows = sqlite_evidence_rows(conn, target, source_branch, batch, _GRAPH_EVIDENCE_COLUMNS).fetchall()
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
        raw_blobs: dict[str, bytes | memoryview],
        pending: list[tuple[str, str]] | None = None,
    ) -> tuple[bytes | None, bool]:
        """Return packed bytes and whether a stored embedding was used, leaving the template intact.

        With ``pending``, an on-read miss is queued there as ``(text, partition)`` for
        one batched :func:`embed_missing` call and ``_PENDING_EMBEDDING`` is returned.
        """
        if template.metadata.get("embedding_partition") == "none":
            return None, False
        if template.kind == "evidence":
            key = oracle._evidence_key(template.tenant_id, template.branch, template.id)
            blob = raw_blobs.get(key)
            row = oracle.evidence.get(key) if blob else None
        else:
            blob = oracle._item_raw_blobs.get(embedding_key(template))
            row = oracle._projection_row(template) if blob or template.kind == "knowledge_page" else None
        if row is not None:
            vector = stored_embedding_from_record(
                template, row, embedding_blob_to_f64_bytes(blob), filt, self.adapters, self.policy.max_sensitivity,
            )
            if vector is not None:
                # A legacy knowledge page may still hold a JSON vector.
                return (array.array("d", vector).tobytes() if isinstance(vector, list) else vector), True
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
                other is not None and other.chunks is not None for other in cache_dict.values()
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
        """Rank authorized rows, sharing packed buffers when vector widths agree."""
        if k == 0 or not (self.adapters.reuse_stored_embeddings or self.adapters.embed_missing_on_read):
            return []
        if not self.adapters.reuse_stored_embeddings:
            # The sparse text scorer uses the same authorized candidate set as
            # the packed scanner and needs no unpacking of legacy vector blobs.
            return self._scan_oracle(filt).vector_search(query, k, filt)
        query_vec = embed_query(self.adapters.embedding, query)
        dims = len(query_vec)
        oracle, raw_blobs = self._scan_oracle(filt, with_blobs=True)
        templates = oracle._candidate_templates(filt)
        background = None if is_hashing_embedding_provider(self.adapters.embedding) else []
        rows = None
        if self.adapters.embed_missing_on_read and type(self.adapters.embedding) is HashingEmbeddingProvider:
            if text_kernels.NATIVE is None:
                self._ensure_oracle_embeddings_unpacked(oracle, raw_blobs)
                rows = oracle._hashing_scores(query_vec, templates, filt)
            elif not raw_blobs and not any(oracle._item_raw_blobs.values()):
                rows = oracle._indexed_hashing_rows(query_vec, templates, max(0, k), filt)
        packed = None
        if rows is None and text_kernels.NATIVE is not None:
            packed = self._packed_dense(oracle, raw_blobs, templates, dims, filt)
        if rows is None and packed is None:
            # Mixed widths and installations without the native extension share the scalar path.
            self._ensure_oracle_embeddings_unpacked(oracle, raw_blobs)
            vectors, stored = oracle._resolve_vectors(templates, filt)
            rows = _score_vectors(query_vec, templates, vectors, stored, background)
        elif k < 0:
            return []
        tenant_id = str(filt.get("tenant_id") or "")
        segments = self._segment_vector_map(tenant_id, str(filt.get("branch") or "main")) if tenant_id else {}
        best = oracle._segment_matches(query_vec, filt, segments, templates, packed) if segments else None
        if packed is not None:
            rows = packed.rank(query_vec, templates, k, best, background)
        return oracle._finish_dense_search(query, templates, rows, k, filt, best, background, sqlite=self)

    def _packed_dense(self, oracle, raw_blobs, templates, dims, filt):
        cache_dict = getattr(oracle, "_packed_dense_cache", None)
        embed_on_read = bool(self.adapters.embed_missing_on_read)
        cache_key = (
            templates.index_token,
            dims,
            embed_on_read,
            id(self.adapters.embedding) if embed_on_read else 0,
        )
        if cache_dict is not None and _candidate_memo_enabled():
            with self._lock:
                if cache_key in cache_dict:
                    return cache_dict[cache_key]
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
            packed_entry = None
        else:
            # Filter variants that read the same rows (session, agent, ...)
            # share one buffer instead of another N x dims x 8 copy. Only
            # stored chunks are retained: they are raw_blobs' own objects.
            shared = None
            if cache_dict is not None and _candidate_memo_enabled():
                with self._lock:
                    shared = next((other for other in cache_dict.values()
                                   if other is not None and other.chunks == active_chunks), None)
            if shared is not None:
                rows_bytes, row_mask = shared.data, shared.mask
            else:
                rows_bytes = b"".join(active_chunks)
                row_mask = b"\x01" * len(active_chunks)
                if all(active_stored):
                    active_chunks = self._share_packed_rows(
                        oracle, raw_blobs, cache_dict, active_chunks, rows_bytes, expected_bytes
                    )
            packed_entry = _PackedVectors(active_indices, active_stored, rows_bytes, row_mask,
                                          active_chunks if all(active_stored) else None)
        if cache_dict is not None and _candidate_memo_enabled():
            with self._lock:
                cache_dict[cache_key] = packed_entry
                if len(cache_dict) > 8:
                    cache_dict.pop(next(iter(cache_dict)))
        return packed_entry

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
                    Preference.from_dict(json_value(row["record"]))
                    if row is not None
                    else None
                )
        return None

    def lexical_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]:
        """Rank readable rows by BM25 using the shared index or a scalar scan.

        For large scalar scans only, safe FTS5 clauses narrow ASCII evidence
        candidates. FTS5 never supplies scores or filters other row kinds.
        """
        tenant_id = str(filt.get("tenant_id") or "")
        branch = str(filt.get("branch") or "main")
        if self.adapters.lexical_retriever is not None:
            return self._lexical_adapter_hits(query, k, filt, tenant_id, branch)
        if filt.get("query_mode") == "passages":
            return self._rank_passages(query, k, lambda: self._scan_oracle(filt)._passage_rows(filt))
        oracle = self._scan_oracle(filt)
        templates = oracle._candidate_templates(filt)
        hits = templates.lexical_hits(
            query, max(0, k), oracle._bm25_stats_cache,
            lambda: self._fts_filter(query, tenant_id, branch, templates.evidence_count, filt),
        )
        return self._mark_retrieved_text_as_data(hits)

    def _owner_candidates(self, lookup, k, filt):
        return self._scan_oracle(filt)._owner_candidates(lookup, k, filt)

    def _fts_filter(self, query, tenant_id, branch, count, filt) -> set[str] | None:
        if count <= _FTS5_BYPASS_THRESHOLD or not tenant_id or filt.get("include_operational"):
            return None
        tokens = tokenize(query)
        if not tokens or not fts_safe_query(tokens) or not (clauses := text_kernels.bm25_fts_match_clauses(query)):
            return None
        conn = self._connect(tenant_id)
        # Fetching more than a third of the rows costs more than a full scan.
        limit = count // 3
        with self._lock:
            # Before backfill, the stored index can omit a date that the reader just derived.
            if conn.execute(f"SELECT 1 FROM evidence WHERE {_STALE_ANCHOR} LIMIT 1").fetchone():
                return None
            matches = conn.execute(
                "SELECT count(*) FROM (SELECT 1 FROM evidence_fts WHERE evidence_fts MATCH ? LIMIT ?)",
                (" OR ".join(clauses), limit + 1),
            ).fetchone()[0]
        return None if matches > limit else self._fts_candidate_cids_clauses(conn, tenant_id, branch, clauses)

    def _compute_graph_ppr(self, seeds, k, *, as_of=None, tenant_id=None, branch=None, filt=None, limit=None):
        oracle = self._graph_oracle(tenant_id, branch, filt)
        return oracle._compute_graph_ppr(seeds, k, as_of=as_of, tenant_id=tenant_id, branch=branch,
                                         filt=filt, limit=limit, snapshot=True)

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
                # Files may still be unopened or from an older installation. On
                # indexed files count at most 256 votes, proving uniformity with
                # the opposite end of the index. NULL widths are media.
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='evidence_text_width'").fetchone():
                    low, count, high = conn.execute(
                        f"SELECT MIN(dims), COUNT(*), (SELECT MAX({TEXT_WIDTH}) FROM evidence WHERE embedding IS NOT NULL) "
                        f"FROM (SELECT {TEXT_WIDTH} AS dims FROM evidence WHERE embedding IS NOT NULL "
                        "AND dims >= -1 ORDER BY dims LIMIT 256)"
                    ).fetchone()
                    if not count:
                        continue
                    if low == high and low >= 0:
                        widths[low] = widths.get(low, 0) + count
                        continue
                # A change of model can leave more than one width. Recency matters then.
                for dims, count in conn.execute(
                    f"SELECT dims, COUNT(*) FROM (SELECT {EMBEDDING_DIMS_SQL} AS dims FROM evidence "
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

    @classmethod
    def _graph_revision(cls, conn, tenant):
        # Recreating a missing trigger cannot validate cached pre-repair results.
        schema = conn.tracking_schema()
        if schema is not None:
            return [schema, cls._source_revision_unlocked(conn, tenant)]
        return None

    def _relations_fingerprint(self, tenant_id: str, branch: str) -> str | None:
        with self._lock:
            conn = self._connect(tenant_id)
            revision = self._graph_revision(conn, tenant_id)
            oracle = self._graph_oracle(tenant_id, branch, None)
            def boundaries():
                for rel in oracle.relations.values():
                    yield rel.valid_from, rel.effective_end, rel.access_policy.get("expires_at")
                for ev in oracle.evidence.values():
                    yield ev.access_policy.get("expires_at"), ev.metadata.get("expires_at"), ev.metadata.get("valid_until")
            return self._graph_stamp(revision, boundaries())

    def _relations_fingerprint_all(self, tenant_id: str) -> str:
        """Tenant-wide relations watermark (all branches) for the registered
        ``cached-ppr`` ProjectionSpec fingerprint."""
        conn = self._connect(tenant_id)
        with self._lock:
            rows = conn.execute(
                "SELECT branch, id, source, predicate, target, confidence, valid_from, valid_to, "
                "source_evidence_cids, access_policy, status, expired_at FROM relations WHERE tenant_id = ? ORDER BY branch, id",
                (tenant_id,),
            ).fetchall()
        encoded = json.dumps(
            [list(row) for row in rows], sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _graph_payload(self, tenant, branch, seed_hash, key):
        with self._lock:
            conn = self._connect(tenant)
            row = conn.execute(
                "SELECT relation_fingerprint, cache_depth, hits FROM graph_ppr_cache "
                "WHERE tenant_id = ? AND branch = ? AND seed_hash = ? AND as_of_key = ?",
                (tenant, branch, seed_hash, key),
            ).fetchone()
            return (*row, self._graph_revision(conn, tenant)) if row is not None else None

    def _publish_graph(self, tenant, branch, seed_hash, key, stamp, k, seeds, as_of, hits):
        with self._lock:
            conn = self._connect(tenant)
            with self._source_write(conn):
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                if not self._graph_current(stamp, self._graph_revision(conn, tenant)):
                    return False
                conn.execute(
                    "INSERT OR REPLACE INTO graph_ppr_cache "
                    "(tenant_id, branch, seed_hash, as_of_key, relation_fingerprint, cache_depth, seeds, hits, refreshed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (tenant, branch, seed_hash, key, stamp, k, json.dumps(seeds, separators=(",", ":")),
                     json.dumps(hits, separators=(",", ":")), dt_to_json(utc_now())),
                )
                return True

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
            seeds = json_value(row["seeds"] or "[]")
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
        with self._lock, self._connect(tenant_id) as conn:
            conn.execute("BEGIN IMMEDIATE")
            refresh_evidence_fts(conn, force=True)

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
                f"SELECT {EMBEDDING_DIMS_SQL} AS dims FROM evidence WHERE tenant_id = ? AND embedding IS NOT NULL LIMIT 1",
                (tenant_id,),
            ).fetchone()
            if probe is None:
                return
            dims = probe["dims"]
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
        self, conn: sqlite3.Connection, tenant_id: str, branch: str, incoming: Assertion,
    ) -> tuple[list[Assertion], AssertionSources]:
        """Read peers and their citations in the caller's write transaction, without vectors."""
        # SQL LOWER/LIKE cannot reproduce Unicode casefold or predicate aliases.
        spellings = indexed_predicate_spellings(incoming.predicate, (
            row["predicate"] for row in conn.execute(
                "SELECT DISTINCT predicate FROM assertions WHERE tenant_id = ? AND branch = ? "
                f"AND subject = ? AND {PREDICATE_VARIANT}", (tenant_id, branch, incoming.subject),
            )
        ))
        rows = self._rows_by_key(
            conn, "assertions", "predicate", tenant_id, branch, spellings, columns=_ASSERTION_COLUMNS,
            where="AND subject = ? AND user_id IS ? AND status IN ('active', 'contested')",
            params=(incoming.subject, incoming.user_id),
        )
        return list(map(_assertion_from_row, rows)), AssertionSources(conn, tenant_id, branch)

    @staticmethod
    def _rows_by_key(
        conn: sqlite3.Connection, table: str, column: str, tenant_id: str, branch: str,
        keys: list[str], *, columns: str = "*", where: str = "", params: tuple = (),
    ) -> list[sqlite3.Row]:
        """Read exact keys, retaining insertion order across parameter-limited batches."""
        args = (tenant_id, branch, *params)
        width = min(500, conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - len(args))
        rows = []
        for chunk in batched(keys, width):
            rows.extend(conn.execute(
                f"SELECT rowid AS _rowid, {columns} FROM {table} WHERE tenant_id = ? AND branch = ? "
                f"{where} AND {column} IN ({','.join('?' * len(chunk))})", (*args, *chunk),
            ))
        rows.sort(key=lambda row: row["_rowid"])
        return rows

    def _erased_on(self, conn: sqlite3.Connection, tenant_id: str, branch: str, cids: Iterable[str]) -> set[str]:
        """The cids in ``cids`` whose evidence on ``branch`` is a tombstone."""
        wanted = dict.fromkeys(cids)
        if not wanted:
            return set()
        return {row[0] for row in sqlite_evidence_rows(conn, tenant_id, branch, wanted, "cid", "AND erased = 1")}

    @staticmethod
    def _preference_oracle(conn: sqlite3.Connection, pref: Preference) -> dict[str, Preference]:
        """Read the row being revised and only plausible replays, in insertion order."""
        rows = conn.execute(
            f"""SELECT id, record FROM preferences WHERE rowid IN (
                SELECT rowid FROM preferences WHERE id = ?
                UNION ALL SELECT rowid FROM preferences WHERE tenant_id = ? AND json_valid(record)
                    AND ({PREFERENCE_KEY}) = (?, ?, ?, substr(?, 1, 128))
            ) ORDER BY rowid""",
            (pref.id, pref.tenant_id, pref.user_id,
             pref.statement.strip()[:32].lower() if pref.statement.isascii() and pref.statement.isprintable() else "",
             pref.category, pref.statement),
        )
        return {key: Preference.from_dict(json_value(record)) for key, record in rows}

    @staticmethod
    def _insert_assertion_row(conn, assertion, vector=None, stamp=None):
        conn.execute(
            f"INSERT INTO assertions ({_ASSERTION_COLUMNS}, embedding, embedding_space) "
            f"VALUES ({','.join('?' * (len(_ASSERTION_FIELDS) + 2))})",
            (*_assertion_insert_values(assertion), vector, stamp),
        )

    def _merged_vector(self, conn, item, replay):
        if not replay or not replay.same_fact(item):
            return None, None
        model = self.adapters.embedding
        row = conn.execute(
            f"SELECT embedding, embedding_space FROM assertions WHERE tenant_id=? AND branch=? AND id=? "
            f"AND embedding_space=? AND ({EMBEDDING_DIMS_SQL})=? AND {EMBEDDING_ALIGNED_SQL}",
            (item.tenant_id, replay.source.branch, replay.source.id, embedding_space_id(model), getattr(model, "dims", None)),
        ).fetchone()
        if row and self._source_partition_sql(conn, item.tenant_id, item.branch, item.source_evidence_cids,
                                               partition=assertion_vector_partition(item)) != "none":
            return row
        return None, None

    def _update_assertion_row(
        self, conn: sqlite3.Connection, assertion: Assertion
    ) -> None:
        values = _assertion_insert_values(assertion)
        keep = assertion_vector_partition(assertion) != "none"
        conn.execute(
            _ASSERTION_UPDATE,
            (
                keep, assertion.subject, assertion.predicate, assertion.object,
                *values[3:],
                assertion.tenant_id,
                assertion.branch,
                assertion.id,
            ),
        )

    def upsert_assertion(self, assertion: Assertion, branch: str = "main", *, reopen: bool = False) -> str:
        """Replay/supersede/contest over SQL, byte-parity with Local (``reopen`` as Local's)."""
        with self._lock, self._connect(assertion.tenant_id) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            self._require_branch(conn, assertion.tenant_id, branch)
            return self._write_assertion(conn, assertion, branch, reopen=reopen)

    def _write_assertion(self, conn, assertion, branch, *, reopen=False, replay=None):
        incoming = prepare_write(assertion, "assertion", branch)
        stored = self._rows_by_key(conn, "assertions", "id", assertion.tenant_id, branch,
                                   [assertion.id], columns=_ASSERTION_COLUMNS)
        if not stored and (own := conn.execute(  # the id of another branch's row: this branch's copy of it
                "SELECT id FROM branch_copies WHERE tenant_id = ? AND branch = ? AND kind = 'assertion' "
                "AND origin_id = ?", (assertion.tenant_id, branch, assertion.id)).fetchone()) is not None:
            incoming.id = own["id"]
            stored = self._rows_by_key(conn, "assertions", "id", assertion.tenant_id, branch,
                                       [incoming.id], columns=_ASSERTION_COLUMNS)
        hold_assertion_closure(incoming, _assertion_from_row(stored[0]) if stored else None, reopen=reopen, replay=replay)
        candidates, sources = self._assertion_oracle(conn, assertion.tenant_id, branch, incoming)
        sources.guard(incoming)
        incoming_group = assertion_predicate_key(incoming.predicate)[0]
        holders = [
            item
            for item in candidates
            if item.tenant_id == incoming.tenant_id
            and item.branch == branch
            and item.subject == incoming.subject
            and assertion_predicate_key(item.predicate)[0] == incoming_group
            and item.user_id == incoming.user_id
            and item.scope == incoming.scope
            and item.status in {"active", "contested"}
        ]

        # The transition replaces calibration and source collections rather than
        # editing them in place, so the old peer values need only a shallow copy.
        before = [copy.copy(item) for item in holders]

        result_id, inserted, emitted_audits = upsert_assertion_transition(
            incoming,
            branch,
            holders=holders, replay=replay,
            sync_relations=lambda subject, predicate, obj, end, sources: self._sync_relation_supersession(
                incoming.tenant_id, branch, subject, predicate, obj, end,
                conn=conn, source_evidence_cids=sources,
            ),
            apply_reality_monitoring=sources.monitor,
            policy=self.policy, corroborate=sources.corroborate,
            row_snapshot=_row_snapshot,
        )
        for old, item in zip(before, holders, strict=True):
            if item != old and (inserted is None or item.id != inserted.id):
                self._update_assertion_row(conn, item)
        if inserted is not None:
            if stored:
                self._update_assertion_row(conn, inserted)
            else:
                self._insert_assertion_row(conn, inserted, *self._merged_vector(conn, inserted, replay))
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
        self, tenant_id: str, branch: str, subject: str, predicate: str, obj: str, valid_to: datetime | None,
        *, conn: sqlite3.Connection | None = None, source_evidence_cids: Sequence[str] | None = None,
    ) -> None:
        if valid_to is None or (source_evidence_cids is not None and not source_evidence_cids):
            return
        with self._lock, (nullcontext(conn) if conn is not None else self._connect(tenant_id)) as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            if source_evidence_cids is not None:
                rows = db.execute(f"SELECT * FROM relations WHERE {_CITING['relations']} ORDER BY rowid",
                                  (tenant_id, branch, sqlite_ids(source_evidence_cids))).fetchall()
            else:
                names = [row["source"] for row in db.execute(
                    "SELECT DISTINCT source FROM relations WHERE tenant_id = ? AND branch = ?", (tenant_id, branch)
                ) if row["source"].strip().lower() == subject.strip().lower()]
                rows = self._rows_by_key(db, "relations", "source", tenant_id, branch, names)
            closing = superseded_relations(map(_relation_from_row, rows), subject, predicate, obj,
                                           valid_to, source_evidence_cids)
            db.executemany(
                "UPDATE relations SET valid_to = ? WHERE tenant_id = ? AND branch = ? AND id = ?",
                ((dt_to_json(valid_to), tenant_id, branch, rel.id) for rel in closing),
            )

    def add_relation(self, relation: Relation, branch: str = "main") -> str:
        item = prepare_relation(relation, branch)
        with self._lock, self._connect(item.tenant_id) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            self._require_branch(conn, item.tenant_id, branch)
            existing_row = conn.execute(
                "SELECT * FROM relations WHERE tenant_id = ? AND branch = ? AND id = ?",
                (item.tenant_id, branch, item.id),
            ).fetchone()
            existing = _relation_from_row(existing_row) if existing_row is not None else None
            strip_erased_relation_sources(item, self._erased_on(conn, item.tenant_id, branch, item.source_evidence_cids),
                                          existing)
            if existing == item:
                return item.id
            conn.execute(_RELATION_UPSERT, _relation_insert_values(item))
            self._audit_row(conn, item.tenant_id, "engine", "add_relation", item.id, {
                "relation_source": item.source, "target": item.target, "source_evidence_cids": item.source_evidence_cids,
            }, source="relation")
        return item.id

    def _store_belief_link(self, item: Justification | Contradiction, kind: str, diff: dict) -> str:
        with self._lock:
            conn = self._connect(item.tenant_id)
            with conn:
                table = "justifications"
                if isinstance(item, Contradiction):
                    table = "contradictions"
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                    existing = conn.execute(
                        f"SELECT id FROM contradictions WHERE tenant_id = ? AND {OPEN_CONTRADICTION} "
                        f"AND ({CONTRADICTION_PAIR}) = (?, ?) ORDER BY rowid LIMIT 1",
                        (item.tenant_id, *sorted((item.a, item.b))),
                    ).fetchone()
                    if existing:
                        return existing[0]
                conn.execute(
                    f"INSERT OR REPLACE INTO {table}(id, tenant_id, record) VALUES (?, ?, ?)",
                    (item.id, item.tenant_id, json_text(item.to_dict())),
                )
                self._audit_row(conn, item.tenant_id, "engine", f"add_{kind}", item.id, diff, source=kind)
            return item.id

    def _active_preference_ids(self, tenant: str, user: str, norm: str) -> list[str]:
        # SQLite lower() cannot match Unicode case folds such as Straße / STRASSE.
        with self._lock:
            rows = self._connect(tenant).execute(
                f"""SELECT id, json_extract(record, '$.statement') FROM preferences
                   WHERE tenant_id = ? AND json_valid(record) AND json_extract(record, '$.user_id') = ?
                     AND {PREFERENCE_PREFIX} IN (?, '') AND json_extract(record, '$.status') = 'active'""",
                (tenant, user, norm[:32]),
            )
            return [key for key, text in rows if text.strip().casefold() == norm]

    def add_preference(self, preference: Preference) -> str:
        """Tenant-scoped preference write, byte-parity with Local."""
        with self._lock:
            conn = self._connect(preference.tenant_id)
            with conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                pref = prepare_write(preference, "preference")
                erased = self._erased_on(conn, pref.tenant_id, "main", pref.source_evidence_cids)
                strip_erased_preference_sources(pref, erased)
                peers = self._preference_oracle(conn, pref)
                check_preference_owner(pref, peers.get(pref.id))
                apply_preference_replay(pref, peers.values())
                current, snapshot = pref.to_dict(), peers.get(pref.id)
                if snapshot is None:
                    conn.execute(
                        "INSERT INTO preferences(id, tenant_id, record) VALUES (?, ?, ?)",
                        (pref.id, pref.tenant_id, json_text(current)),
                    )
                elif current != snapshot.to_dict():
                    reset = "" if preference_vector_current(snapshot, pref) else ", embedding = NULL, embedding_space = NULL"
                    conn.execute(
                        f"UPDATE preferences SET record = ?{reset} WHERE id = ?",
                        (json_text(current), pref.id),
                    )
                self._audit_row(
                    conn,
                    pref.tenant_id,
                    "engine",
                    "add_preference",
                    pref.id,
                    preference_audit(pref),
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
        return CalibrationSet(**json_value(row["record"]))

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
        return IsotonicCalibrator.from_dict(json_value(row["record"]))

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
                    json_value(existing_row["record"])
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
        for legacy inspection. Shape mirrors
        ``LocalMemoryEngine.branches``: ``{name: {"from", "kind", "created_at"}}``.
        Names may collide here. Promotion and cleanup use the scoped lookup."""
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
    def _canonical_evidence_rows(conn, source, params):
        """Ordered row IDs for a lossless fork, or None if the Python decoder is required."""
        # Test the same boundaries as the Python row decoder. Noncanonical rows
        # take that decoder and writer, including legacy timestamp normalization.
        checks = _ordered_evidence(source, f"""rowid, created_at, retired_at, document_segment_id,
            cid<>'' AND typeof(content)='text' AND erased IN (0,1)
            AND typeof(trust_tier)='integer' AND typeof(sensitivity)='integer'
            AND json_valid(metadata) AND json_valid(capability_tags) AND json_valid(access_policy)
            AND (signed_provenance IS NULL OR json_valid(signed_provenance))
            AND (embedding IS NULL OR (typeof(embedding)='blob' AND {EMBEDDING_ALIGNED_SQL}))""")
        rowids = []
        for rowid, created, retired, segment, valid in conn.execute(checks, params):
            rowids.append(rowid)
            if segment is not None:
                validate_document_segment_id(segment)
            if (not valid or not created or dt_to_json(parse_dt(created)) != created
                    or dt_to_json(parse_dt(retired)) != retired):
                return None
        return rowids

    @staticmethod
    def _copy_evidence(conn, tenant, frm, into, *, merge=False):
        """Validate once and keep bodies, packed vectors and full-text writes inside SQLite."""
        args = (tenant, frm, into)
        source = "tenant_id=?1 AND branch=?2"
        if merge:
            source += """ AND erased=0 AND cid<>'' AND NOT EXISTS (
                SELECT 1 FROM evidence d WHERE d.tenant_id=?1 AND d.branch=?3 AND d.cid=e.cid)"""
        params = args if merge else args[:2]
        cutoff = conn.execute("SELECT max(rowid) FROM evidence").fetchone()[0]
        count = 0
        rowids = SqliteEngine._canonical_evidence_rows(conn, source, params)
        if rowids is None:
            for row in conn.execute(_ordered_evidence(source), params):
                ev = _evidence_from_row(row)
                ev.branch = into
                conn.execute(_EVIDENCE_INSERT, _evidence_insert_values(ev))
                count += 1
        else:
            # INSERT ... SELECT from the same table spools every selected
            # body before writing. Feed it bounded chunks in source order.
            count = conn.executemany(
                f"""INSERT INTO evidence (branch, {_COPY_COLUMNS})
                    SELECT ?, {_COPY_COLUMNS} FROM evidence
                    WHERE rowid IN (SELECT value FROM json_each(?)) ORDER BY rowid""",
                ((into, json_text(group)) for group in batched(rowids, 64)),
            ).rowcount
        if count:
            # Only new parents can receive child vectors. Replaying a merge
            # must never revive an old span after the destination was edited.
            conn.execute("""
                INSERT INTO evidence_segment_vectors
                    (tenant_id, branch, cid, segment_index, char_start, char_end, embedding)
                SELECT s.tenant_id, ?3, s.cid, s.segment_index, s.char_start, s.char_end, s.embedding
                FROM evidence_segment_vectors s JOIN evidence d
                  ON d.tenant_id=?1 AND d.branch=?3 AND d.cid=s.cid AND d.rowid>?4
                WHERE s.tenant_id=?1 AND s.branch=?2 ORDER BY s.seq
            """, (*args, cutoff))
        return count

    _fact_branch: str | None = None

    @contextmanager
    def _fact_series(self):
        """One reader, one series of independent trials. Purges rotate the slot."""
        slot = self._fact_indexes
        prior = getattr(slot, "active", None)
        slot.active = {} if _candidate_memo_enabled() else None
        try:
            yield
        finally:
            slot.active = prior

    def _fact_trial(self, tenant, name, evaluate):
        """Test a fact against one WAL snapshot without copying evidence or blocking writers."""
        if type(self) is not SqliteEngine or self._source_transaction_state is not None:
            return evaluate(self)
        for attempt in range(2):
            with SqliteEngine(self.root_dir, self.policy, self.adapters, metrics=self.metrics) as trial:
                conn = trial._connect(tenant)
                # Inner 'with conn' blocks must leave the snapshot to this owner.
                conn.autocommit = True
                conn.execute("BEGIN")
                if trial._gate_branches(tenant, name):
                    raise ValueError("a canary cannot replace an existing branch")
                source = "tenant_id=? AND branch='main'"
                if (conn.execute(f"SELECT 1 FROM documents WHERE {source} LIMIT 1", (tenant,)).fetchone()
                        or self._canonical_evidence_rows(conn, source, (tenant,)) is None):
                    conn.execute("ROLLBACK")
                    return evaluate(self)
                trial._fact_branch = name
                indexes = getattr(self._fact_indexes, "active", None)
                if indexes is not None:
                    trial._fact_indexes.active = indexes
                    # Passage reuse still requires the exact authorized IDs and texts.
                    trial._passage_bm25_index = indexes.get("passages")
                trial._stage_trial(conn, tenant, name)
                try:
                    result = evaluate(trial)
                except _StaleTrial:
                    if attempt:
                        raise
                    continue
                conn.execute("COMMIT")
                if indexes is not None:
                    indexes["passages"] = trial._passage_bm25_index
                return result

    @staticmethod
    def _stage_trial(conn, tenant, name):
        # Only assertions and relations are mutable in a fact trial. The
        # shadow tables and views are private to the evaluation connection.
        for table, key in (("branches", "name"), ("assertions", "branch, id"),
                           ("relations", "branch, id"), ("branch_copies", "branch, kind, id")):
            where = "tenant_id=?" if table == "branches" else "tenant_id=? AND branch='main'"
            conn.execute(f"CREATE TEMP TABLE {table} AS SELECT * FROM main.{table} WHERE {where} ORDER BY rowid", (tenant,))
            conn.execute(f"CREATE UNIQUE INDEX temp.{table}_key ON {table}(tenant_id, {key})")
        conn.execute("CREATE TEMP TABLE audit_log AS SELECT * FROM main.audit_log WHERE 0")
        # SQLite does not allow parameter bindings in views.
        branch = conn.execute("SELECT quote(?)", (name,)).fetchone()[0]
        for table, columns in (("evidence", _COPY_COLUMNS), ("evidence_segment_vectors",
                "seq,tenant_id,cid,segment_index,char_start,char_end,embedding")):
            conn.execute(f"""CREATE TEMP VIEW {table} AS
                SELECT rowid,{branch} AS branch,{columns} FROM main.{table} WHERE branch='main'""")

    def _publish_trial(self, tenant, name):
        """Upgrade the exact read snapshot before charging rails or merging any rows."""
        conn = self._connect(tenant)
        if not conn.in_transaction or self._fact_branch != name:
            raise RuntimeError("fact trial lost its snapshot")
        try:
            conn.execute("INSERT INTO main.branches SELECT * FROM temp.branches WHERE tenant_id=? AND name=?",
                         (tenant, name))
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY_SNAPSHOT:
                raise _StaleTrial("fact trial snapshot changed") from exc
            raise
        for table in ("assertions", "relations", "branch_copies"):
            conn.execute(f"""INSERT INTO main.{table} SELECT * FROM temp.{table}
                             WHERE tenant_id=? AND branch=? ORDER BY rowid""", (tenant, name))
        conn.execute("""INSERT INTO main.audit_log(tenant_id, record)
                        SELECT tenant_id, record FROM temp.audit_log ORDER BY rowid""")
        for table in ("branches", "assertions", "relations", "branch_copies", "audit_log"):
            conn.execute(f"DROP TABLE temp.{table}")
        for view in ("evidence", "evidence_segment_vectors"):
            conn.execute(f"DROP VIEW temp.{view}")

    def branch(self, name: str, frm: str = "main", kind: str = "scratch", tenant_id: str | None = None) -> None:
        """Fork a complete source snapshot with fresh assertion and relation IDs in insertion order."""
        if not tenant_id:
            raise ValueError("SqliteEngine.branch requires tenant_id")
        if name == frm:
            return
        with self._lock, self._connect(tenant_id) as conn:
            if self._fact_branch is None:
                conn.execute("BEGIN IMMEDIATE")
            self._require_branch(conn, tenant_id, frm)
            if not conn.execute(
                "INSERT INTO branches(tenant_id, name, from_branch, kind, created_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(tenant_id, name) DO NOTHING", (tenant_id, name, frm, kind, dt_to_json(utc_now())),
            ).rowcount:
                return
            if self._fact_branch is None:
                self._copy_evidence(conn, tenant_id, frm, name)
            where = "WHERE tenant_id=? AND branch=? ORDER BY rowid"
            args = tenant_id, frm
            for row in conn.execute(f"SELECT record FROM documents {where}", args):
                record = validate_document_record(json_value(row["record"]))
                record["branch"] = name
                self._insert_document_copy(conn, tenant_id, name, record)
            ids = {row[0]: new_id() for row in conn.execute(f"SELECT id FROM assertions {where}", args)}
            conn.executemany(_BRANCH_COPY_INSERT, (
                (tenant_id, name, "assertion", dest, src) for src, dest in ids.items()
            ))
            for row in conn.execute(f"SELECT * FROM assertions {where}", args):
                item = _assertion_from_row(row)
                item.branch, item.id = name, ids[item.id]
                remap_assertion_links(item, ids)
                self._insert_assertion_row(conn, item, row["embedding"], row["embedding_space"])
            for row in conn.execute(f"SELECT * FROM relations {where}", args):
                rel = _relation_from_row(row)
                rel.branch, rel.id = name, new_id()
                conn.execute(_RELATION_INSERT, _relation_insert_values(rel, row))
                conn.execute(_BRANCH_COPY_INSERT, (tenant_id, name, "relation", rel.id, row["id"]))
            self._audit_row(conn, tenant_id, "engine", "branch", name, {"from": frm, "kind": kind})

    @staticmethod
    def _insert_document_copy(conn, tenant, into, record):
        conn.execute(
            "INSERT INTO documents(tenant_id, branch, owner_id, document_id, revision, record) VALUES (?,?,?,?,?,?)",
            (tenant, into, record["owner_id"], record["document_id"], record["revision"], json_text(record)),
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

    def merge(self, frm: str, into: str = "main", tenant_id: str | None = None) -> MergeReport:
        """Replay under a single write lock. Facts, sources, relations and receipts commit together."""
        if not tenant_id:
            raise ValueError("SqliteEngine.merge requires tenant_id")
        with self._lock, self._connect(tenant_id) as conn:
            if self._fact_branch is None:
                conn.execute("BEGIN IMMEDIATE")
            self._require_branch(conn, tenant_id, frm)
            self._require_branch(conn, tenant_id, into)
            # Check all document conflicts before copying even unrelated rows.
            # This intentionally rejects divergent histories; merge does not
            # guess which document revision should be current.
            documents_to_copy: list[dict[str, Any]] = []
            target_documents = [
                json_value(row["record"])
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
                record = validate_document_record(json_value(row["record"]))
                record["branch"] = into
                target = conn.execute(
                    "SELECT record FROM documents WHERE tenant_id = ? AND branch = ? "
                    "AND owner_id = ? AND document_id = ?",
                    (tenant_id, into, record["owner_id"], record["document_id"]),
                ).fetchone()
                if target is not None:
                    if not document_records_equivalent(
                        json_value(target["record"]), record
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
            report = MergeReport(frm, into, self._copy_evidence(conn, tenant_id, frm, into, merge=True), 0, 0, 0, [])
            for record in documents_to_copy:
                self._insert_document_copy(conn, tenant_id, into, record)
            parent = conn.execute(
                "SELECT from_branch, created_at FROM branches WHERE tenant_id=? AND name=?", (tenant_id, frm),
            ).fetchone()
            rows = [_assertion_from_row(row) for row in conn.execute(
                f"SELECT {_ASSERTION_COLUMNS} FROM assertions WHERE tenant_id=? AND branch=? ORDER BY rowid",
                (tenant_id, frm))]
            if rows:
                # A branch copy lands on the destination's copy of its root, or on the root itself.
                targets = {root: item for item, root in self._copy_roots(conn, tenant_id, into).items()}
                roots = self._copy_roots(conn, tenant_id, frm)
                planned = {row.id: targets.get(root, root) for row in rows if (root := roots.get(row.id, row.id))}
                absorbed = replay_assertions(
                    report, rows, planned, parent["created_at"],
                    lambda item, replay: self._write_assertion(conn, item, into, replay=replay),
                )
                if absorbed:
                    for row in self._rows_by_key(conn, "assertions", "id", tenant_id, into,
                                                 list(set(report.assertion_id_map.values())), columns=_ASSERTION_COLUMNS):
                        item = _assertion_from_row(row)
                        remap_assertion_links(item, absorbed)
                        if item.superseded_by != row["superseded_by"] or item.calibration != json_value(row["calibration"]):
                            self._update_assertion_row(conn, item)
            origins = {row[0]: row[1] for row in conn.execute(
                "SELECT id, origin_id FROM branch_copies WHERE tenant_id=? AND branch=? AND kind='relation'",
                (tenant_id, frm))} if parent["from_branch"] == into else {}
            rel_rows = conn.execute(
                "SELECT * FROM relations WHERE tenant_id=? AND branch=? AND status='active' ORDER BY rowid",
                (tenant_id, frm),
            ).fetchall()
            for row in rel_rows:
                rel = _relation_from_row(row)
                rel.id = origins.get(rel.id, rel.id)
                if strip_erased_relation_sources(rel, self._erased_on(conn, tenant_id, into,
                                                                      rel.source_evidence_cids)):
                    continue  # every source it cites is erased on ``into``: nothing of it lands
                peers = [
                    _relation_from_row(item)
                    for item in conn.execute(
                        "SELECT * FROM relations WHERE tenant_id = ? AND branch = ? "
                        "AND status='active' AND source = ? AND predicate = ? AND target = ? "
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
                conn.execute(_RELATION_INSERT, _relation_insert_values(rel, row))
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
            with conn:
                if self._fact_branch is None:
                    conn.execute("BEGIN IMMEDIATE")
                self._require_branch(conn, tenant_id, branch)
                args = tenant_id, branch
                orphaned = {row[0] for row in conn.execute(
                    """SELECT id FROM assertions WHERE tenant_id = ?1 AND branch = ?2
                       EXCEPT SELECT id FROM assertions WHERE tenant_id = ?1 AND branch <> ?2""", args
                )}
                for table in ("relations", "branch_copies", "mental_models", "observations",
                              "knowledge_pages", "documents", "assertions", "evidence"):
                    conn.execute(f"DELETE FROM {table} WHERE tenant_id = ? AND branch = ?", args)
                if orphaned:
                    self._prune_dangling(conn, tenant_id, orphaned)
                conn.execute(
                    "DELETE FROM branches WHERE tenant_id = ? AND name = ?",
                    (tenant_id, branch),
                )
                self._audit_row(conn, tenant_id, "engine", "discard", branch, {})
            # A discarded gate snapshot can otherwise outlive its data by several
            # more whole-store copies. Keep unrelated readers warm.
            for memo in (self._scan_oracle_memo, self._graph_oracle_memo):
                for key in tuple(memo):
                    if key[0] == tenant_id and key[1] in (branch, None):
                        del memo[key]
            self._segment_vector_memo.pop((tenant_id, branch), None)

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
            record = json_value(row["record"])
            dependency_ids = set(record.get("dependency_ids") or [])
            if record.get("assertion_id") in orphaned or (dependency_ids & orphaned):
                conn.execute("DELETE FROM justifications WHERE id = ?", (row["id"],))
        for row in conn.execute(
            "SELECT id, record FROM contradictions WHERE tenant_id = ?", (tenant_id,)
        ).fetchall():
            record = json_value(row["record"])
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

    def _standing_reports(self, tenant_id, branch, groups):
        if not tenant_id or not any(groups):
            return (self._independent_corroboration_report_from_evidence([]) for _ in groups)
        conn = self._connect(tenant_id)
        with self._lock:
            return AssertionSources(conn, tenant_id, branch).standing_reports(groups)

    def _stored_vectors(self, hits, filt):
        """Fetch only the vectors and policy fields MMR needs, grouped by branch and kind."""
        groups = {}
        for hit in hits:
            if (hit.id and hit.tenant_id and hit.metadata.get("embedding_partition") != "none"
                    and hit.kind in {"evidence", "assertion", "preference", "observation", "knowledge_page"}):
                kind, tenant, branch, item_id = embedding_key(hit)
                groups.setdefault((kind, tenant, branch), set()).add(item_id)

        stored = {}
        space = embedding_space_id(self.adapters.embedding)
        for (kind, tenant, branch), ids in groups.items():
            table = "evidence" if kind == "evidence" else kind + "s"
            column = {"evidence": "cid", "observation": "observation_id", "knowledge_page": "page_id"}.get(kind, "id")
            where, params = "tenant_id = ?", [tenant]
            if kind != "preference":
                where += " AND branch = ?"
                params.append(branch)
            if kind == "evidence":
                fields = "metadata, access_policy, sensitivity, erased, retired_at, document_segment_id, user_id"
            elif kind == "preference":
                fields = "record, embedding_space"
            else:
                fields = "access_policy, sensitivity, status, embedding_space"
                if kind == "knowledge_page":
                    fields += ", maintenance"
            if kind != "knowledge_page":
                where += " AND embedding IS NOT NULL"
            with self._lock:
                conn = self._connect(tenant)
                for batch in batched(ids, 500):
                    rows = conn.execute(
                        f"SELECT {column}, embedding, {fields} FROM {table} WHERE {where} "
                        f"AND {column} IN ({','.join('?' * len(batch))})", (*params, *batch),
                    )
                    for raw in rows:
                        blob = _row_vector_blob(raw, space)
                        if raw["embedding"] is not None and blob is None:
                            continue
                        stored[kind, tenant, branch, raw[column]] = _embedding_record(raw), unpack_embedding(blob)

        def lookup(hit):
            data = stored.get(embedding_key(hit))
            if data is None:
                return None
            return stored_embedding_from_record(hit, *data, filt, self.adapters, self.policy.max_sensitivity)

        return [lookup(hit) for hit in hits]

    def _async_access_worker_loop(self, q: _AccessQueue) -> None:
        while (item := q.get()) is not None:
            if isinstance(item, threading.Event):
                item.set()
                continue
            # Share the write transaction, never the deduplication scope.
            # Stop at the next flush barrier, even with continuous readers.
            batches = [item]
            barrier = None
            for _ in range(255):
                try:
                    nxt = q.get_nowait()
                except queue.Empty:
                    break
                if nxt is None:
                    q.put(None)
                    break
                if isinstance(nxt, threading.Event):
                    barrier = nxt
                    break
                batches.append(nxt)
            deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
            delay = 0.05
            while True:
                try:
                    self._write_access_batches(batches, q)
                    break
                except Exception as exc:
                    left = deadline - time.monotonic()
                    if not isinstance(exc, sqlite3.OperationalError) or not _is_busy_error(exc) or left <= 0:
                        self.metrics.increment("sqlite.access_tracking.dropped", len(batches))
                        break
                    # Back off outside the engine lock, so other readers can proceed.
                    time.sleep(min(delay, left))
                    delay = min(delay * 2, 1.0)
            batches.clear()
            if barrier is not None:
                barrier.set()

    def flush_access_tracking(self, timeout: float = 5.0) -> None:
        """Wait up to timeout seconds for previously queued access updates."""
        with self._async_access_lock:
            if self._async_access_queue is None:
                return
            fence = threading.Event()
            self._async_access_queue.put(fence)
        if not fence.wait(timeout):
            self.metrics.increment("sqlite.access_tracking.flush_timeout")

    def _record_retrieval_access(self, hits: list[Hit]) -> dict[str, int]:
        """Record now when possible, or queue only IDs from this read."""
        refs = retrieval_access_refs(hits)
        if not refs:
            return {"assertions": 0, "evidence": 0}
        if os.environ.get("MNEMOSYNE_ASYNC_ACCESS_TRACKING") != "1":
            try:
                return self._write_access_batches([refs])
            except sqlite3.OperationalError as exc:
                if not _is_busy_error(exc):
                    raise
                self.metrics.increment("sqlite.access_tracking.deferred")
        with self._async_access_lock:
            if self._async_access_queue is None:
                q = _AccessQueue()
                thread = threading.Thread(target=self._async_access_worker_loop, args=(q,),
                                          name="mnemosyne-async-access", daemon=True)
                thread.start()
                self._async_access_queue = q
                self._async_access_thread = thread
            self._async_access_queue.put(refs)
        return {"assertions": sum(a.total() for a, _ in refs.values()),
                "evidence": sum(len(c) for _, c in refs.values())}

    def _write_access_batches(
        self, batches: list[AccessRefs], q: _AccessQueue | None = None
    ) -> dict[str, int]:
        """Resolve live sources once per assertion, count each source once per read."""
        grouped = defaultdict(list)
        for refs in batches:
            for scope, request in refs.items():
                grouped[scope].append(request)
        written, visits, touched = {}, 0, 0
        with self._lock, ExitStack() as txns:
            if q is not None and q.closed:
                self.metrics.increment("sqlite.access_tracking.dropped", len(batches))
                return {"assertions": 0, "evidence": 0}
            conns = [self._connect(tenant) for tenant in sorted({tenant for tenant, _ in grouped})]
            # Inside a caller's transaction, keep the blocking behaviour.
            nested = any(conn.in_transaction for conn in conns)
            for conn in conns:
                if not conn.in_transaction:
                    txns.enter_context(conn)
                    begin_immediate(conn, nowait=not nested)
            stamp = utc_now()
            for (tenant, branch), requests in grouped.items():
                conn = self._connect(tenant)
                changed, sources = {}, {}
                counts = Counter()
                for assertion_ids, _ in requests:
                    counts.update(assertion_ids)
                for batch in batched(counts, 500):
                    updates = []
                    for ident, raw, previous in conn.execute(
                        "SELECT id, source_evidence_cids, access_count FROM assertions "
                        f"WHERE tenant_id = ? AND branch = ? AND id IN ({','.join('?' * len(batch))})",
                        (tenant, branch, *batch),
                    ):
                        sources[ident] = [str(cid) for cid in json_value(raw) if cid]
                        count = counts[ident]
                        updates.append((count, dt_to_json(stamp), tenant, branch, ident))
                        visits += count
                        changed["assertions", ident] = (stamp, previous + count)
                    conn.executemany(
                        "UPDATE assertions SET access_count = access_count + ?, last_accessed = ? "
                        "WHERE tenant_id = ? AND branch = ? AND id = ?", updates,
                    )
                cids = Counter()
                for assertion_ids, direct in requests:
                    if assertion_ids:
                        direct = direct.union(*(sources.get(i, ()) for i in assertion_ids))
                    cids.update(direct)
                for batch in batched(cids, 500):
                    rows = sqlite_evidence_rows(conn, tenant, branch, batch, "cid, metadata", "AND erased = 0")
                    updates = []
                    for cid, raw in rows:
                        metadata = json_value(raw)
                        metadata["lifecycle"] = next_access_lifecycle(metadata, stamp, cids[cid])
                        updates.append((json_text(metadata), tenant, branch, cid))
                        changed["evidence", cid] = metadata["lifecycle"]
                    conn.executemany(
                        "UPDATE evidence SET metadata = ? WHERE tenant_id = ? AND branch = ? AND cid = ? AND erased = 0",
                        updates,
                    )
                    touched += len(updates)
                if changed:
                    written.setdefault(tenant, {})[branch] = changed
            if written:
                txns.close()  # Commit before publication, while the per-engine lock is still held.
                self._refresh_scan_oracles_after_access(written, drop=nested)
        return {"assertions": visits, "evidence": touched}

    def _refresh_scan_oracles_after_access(
        self, written: dict[str, dict[str, dict[tuple[str, str], Any]]], *, drop: bool
    ) -> None:
        """Lifecycle-only updates emit no source change rows (trigger WHEN), so patch
        this process's scan oracles from the written rows. Other processes keep
        slightly old access counters until a row really changes; nothing ranks on
        them. Inside a caller's transaction (which may roll back) drop instead."""
        with self._lock:
            memo = self._scan_oracle_memo
            for scope_key, entry in list(memo.items()):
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
                    access=relevant,
                ):
                    del memo[scope_key]

    def _finish_erasure(self, tenant_id):
        super()._finish_erasure(tenant_id)

        def truncate_wal():
            # A concurrent reader may retain pre-forget pages until the next checkpoint.
            try:
                self._connect(tenant_id).execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            except sqlite3.OperationalError:
                pass  # Already committed. A busy checkpoint must not undo the receipt.

        self._after_source_commit(truncate_wal)

    def _forget(
        self, tenant_id: str, cid: str, branch: str, requested_by: str, erasure_mode: ErasureMode | str,
        *, owner_id: str | None = None,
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
                    "SELECT cid, source_type, trust_tier, capability_tags, user_id "
                    "FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ?",
                    (tenant_id, branch, cid),
                ).fetchone()
                if target is None or (owner_id is not None and owner_id != target["user_id"]):
                    return self._forget_miss(tenant_id, cid, mode, absent=target is None)
                if self._journal_dir is not None:
                    CIDJournal(self._journal_dir / journal_filename(tenant_id)).validate_owner(tenant_id)
                candidates = conn.execute(
                    """SELECT cid, metadata, source_type FROM evidence e
                       WHERE tenant_id = ? AND branch = ? AND erased = 0 AND cid <> ?
                         AND EXISTS (SELECT 1 FROM json_each(e.metadata)
                                     WHERE key IN (SELECT value FROM json_each(?)))
                       ORDER BY rowid""",
                    (tenant_id, branch, cid, json.dumps(sorted(EVIDENCE_LINEAGE_KEYS))),
                )
                derived_cids, retained_metadata, cascade = prepare_evidence_erasure(
                    cid, ((key, json_value(meta), source) for key, meta, source in candidates), mode, requested_by,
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
                        sources = set(json_value(row["source_evidence_cids"] or "[]"))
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
                    evidence_ids = json_value(row["evidence_ids"] or "[]")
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
                    item = _working_from_row(row)
                    item.evidence_ids = surviving
                    self._working_sources(conn, tenant_id, (item,)).refresh(item)
                    working_trims.append((descriptor, working_values(item)))
                propagated["removed_working_items"] = working_removals
                propagated["trimmed_working_items"] = [
                    descriptor for descriptor, _ in working_trims
                ]
                propagated["retained_derived_evidence"] = sorted(retained_metadata)
                propagated["trimmed_derived_evidence"] = list(
                    propagated["retained_derived_evidence"]
                )
                propagated["standing_cascade"] = cascade
                affected_order = [cid, *derived_cids]
                # Capture original content/user before erasing (needed for the
                # tombstone journal salted-hash — the UPDATE nulls content).
                originals: dict[str, tuple[str, str]] = {}
                original_metadata: dict[str, str] = {}
                for row in sqlite_evidence_rows(conn, tenant_id, branch, affected_order, "cid, content, user_id, metadata"):
                    originals[row["cid"]] = (row["content"] or "", row["user_id"] or "")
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
                                json_text(erased_metadata(json_value(original_metadata.get(affected_cid, "{}")))),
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
                erase_pages_sql(conn.cursor(), tenant_id, branch, affected_cids, models=True)
                self._scrub_document_records(conn, tenant_id, branch, affected_cids)
                dependent_relations = set()
                for row in conn.execute(
                    "SELECT id, source_evidence_cids, calibration, subject, predicate, object FROM assertions "
                    "WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                    (tenant_id, branch),
                ).fetchall():
                    sources = json_value(row["source_evidence_cids"] or "[]")
                    if not affected_cids.intersection(sources):
                        continue
                    calibration = json_value(row["calibration"] or "{}")
                    conjunctive = calibration.get("source_dependency_mode") == "all" or bool(calibration.get("coreference"))
                    if conjunctive:
                        dependent_relations.add((row["subject"], row["predicate"], row["object"], frozenset(sources)))
                    surviving = [item for item in sources if item not in affected_cids]
                    if surviving and not conjunctive:
                        live = dict(sqlite_evidence_rows(conn, tenant_id, branch, surviving,
                                                         "cid, content", "AND erased = 0"))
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
                    pref = Preference.from_dict(json_value(row["record"]))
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
                propagated["retracted_observations"] = erase_observations_sql(
                    conn.cursor(), tenant_id, branch, affected_cids,
                )
                erase_pages_sql(conn.cursor(), tenant_id, branch, affected_cids, propagated)
                # Relations (branch-scoped).
                for row in conn.execute(
                    "SELECT id, source_evidence_cids, source, predicate, target FROM relations "
                    "WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                    (tenant_id, branch),
                ).fetchall():
                    sources = json_value(row["source_evidence_cids"] or "[]")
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
                    record = json_value(row["record"])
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
                    record = json_value(row["record"])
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
                log = ErasureLog(tenant_id, target["user_id"], cid, affected_cids, propagated, branch, mode)
                tables = ("audit_log", "deletion_log", "merge_log") if log.placeholders else ("audit_log",)
                keys = log.audit_keys()
                for table in tables:
                    updates = []
                    for row in conn.execute(f"SELECT seq, record FROM {table} WHERE tenant_id = ?", (tenant_id,)):
                        raw = row["record"]
                        if keys and isinstance(raw, str) and "\\" not in raw and '"observation_id"' not in raw:
                            compact = raw.lower().replace(" ", "")
                            if not any(key in compact for key in keys):
                                continue
                        record = json_value(raw)
                        cleaned = log.redact(record, audit=table == "audit_log")
                        if cleaned is not record:
                            updates.append((json_text(cleaned), row["seq"]))
                    if updates:
                        conn.executemany(f"UPDATE {table} SET record = ? WHERE seq = ?", updates)
                entry = log.entry(tenant_id, requested_by, mode)
                conn.execute(
                    "INSERT INTO deletion_log(tenant_id, record) VALUES (?, ?)",
                    (tenant_id, json_text(entry)),
                )
                self._audit_row(
                    conn,
                    tenant_id,
                    requested_by,
                    "forget",
                    log.target,
                    {
                        **log.propagated,
                        "erasure_mode": mode.value,
                        "source_type": target["source_type"],
                    },
                    source=target["source_type"],
                    trust_tier=target["trust_tier"],
                    capability_tags=json_value(target["capability_tags"] or "[]"),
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

    def _intention_provenance_rows(self, conn, intention: Intention) -> list[dict[str, Any]]:
        sources = self._main_sources(conn, intention.tenant_id, intention.evidence_ids, INTENTION_SOURCE_FIELDS)
        return intention_provenance(intention, sources, self.policy.max_trust_tier)

    @staticmethod
    def _intention_cutoff(instant: datetime) -> str:
        # Canonical UTC strings omit the fraction on whole seconds.
        # "00Z" sorts after "00.123Z". Read through the entire second,
        # then let the shared evaluator enforce the microsecond cutoff.
        return dt_to_json(instant.astimezone(UTC).replace(microsecond=0))

    @staticmethod
    def _intention_rows(rows: sqlite3.Cursor, tenant: str) -> dict[tuple[str, str], Intention]:
        items = {}
        for row in rows:
            item = Intention.from_dict(json_value(row["record"]))
            if item.tenant_id != tenant:
                raise ValueError("intention does not match the stored tenant")
            items[tenant, item.intention_id] = item
        return items

    def schedule_intention(
        self, intention: Intention, *, idempotent: bool = False
    ) -> str:
        """Store an intention after tenant, provenance, trust, and taint checks."""
        intention = canonicalize_intention(intention, require_scheduled=True)
        tenant, identifier = intention.tenant_id, intention.intention_id
        key = (tenant, identifier)
        with self._lock, self._connect(tenant) as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT 1 FROM intentions WHERE tenant_id = ? AND intention_id = ?", key,
            ).fetchone()
            if idempotent:
                history = self._intention_diffs(conn, tenant, identifier, "schedule_intention")
                if existing:
                    self._intention_provenance_rows(conn, intention)
                    validate_intention_retry(intention, history)
                    return identifier
                if history:
                    raise ValueError("cannot retry a removed intention")
            if conn.execute(
                "SELECT 1 FROM intention_fire_receipts WHERE tenant_id = ? AND intention_id = ?", key,
            ).fetchone():
                raise ValueError(f"intention {identifier!r} already has a durable firing receipt")
            if existing:
                raise ValueError(f"intention {identifier!r} already exists")
            if intention.dependencies:
                # Walk only this dependency graph. UNION bounds even corrupt cycles.
                rows = conn.execute("""
                    WITH RECURSIVE ancestors(id) AS (
                        SELECT value FROM json_each(?)
                        UNION
                        SELECT dep.value FROM ancestors a
                        JOIN intentions i ON i.tenant_id = ? AND i.intention_id = a.id
                        JOIN json_each(i.record, '$.dependencies') dep
                    )
                    SELECT i.record FROM ancestors a
                    JOIN intentions i ON i.tenant_id = ? AND i.intention_id = a.id
                """, (json_text(intention.dependencies), tenant, tenant))
                validate_intention_dependencies(intention, self._intention_rows(rows, tenant))
            provenance = self._intention_provenance_rows(conn, intention)
            trust_tier, tags = intention_audit_context(provenance)
            conn.execute(
                "INSERT INTO intentions(tenant_id, intention_id, status, due_at, record) VALUES (?, ?, ?, ?, ?)",
                (*key, intention.status, dt_to_json(intention.due_at), json_text(intention._fields())),
            )
            self._audit_row(
                conn, tenant, intention.agent_id, "schedule_intention", identifier,
                intention_audit_diff(intention, status=intention.status),
                source="prospective_memory", trust_tier=trust_tier, capability_tags=tags,
            )
            return identifier

    @staticmethod
    def _intention_diffs(conn, tenant: str, identifier: str, op: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT record FROM audit_log WHERE tenant_id = ? "
            "AND json_extract(record, '$.op') = ? AND json_extract(record, '$.target_id') = ?",
            (tenant, op, identifier),
        )
        return [json_value(row["record"])["diff"] for row in rows]

    def _change_intention(self, tenant_id: str, intention_id: str, change: IntentionChange) -> Intention:
        key = (tenant_id, intention_id)
        with self._lock, self._connect(tenant_id) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT record FROM intentions WHERE tenant_id = ? AND intention_id = ?", key,
            ).fetchone()
            if row is None:
                raise KeyError(intention_id)
            current = Intention.from_dict(json_value(row["record"]))
            history = self._intention_diffs(conn, *key, change.audit_op) if change.idempotency_key is not None else []
            updated, diff = change.prepare(current, history)
            provenance = self._intention_provenance_rows(conn, updated)
            if diff is None:
                return updated
            trust_tier, tags = intention_audit_context(provenance)
            cursor = conn.execute(
                "UPDATE intentions SET status = ?, due_at = ?, record = ? "
                "WHERE tenant_id = ? AND intention_id = ? AND status = ?",
                (updated.status, dt_to_json(updated.due_at), json_text(updated._fields()), *key, current.status),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("intention change lost its state transition")
            self._audit_row(
                conn, tenant_id, change.actor, change.audit_op, intention_id, diff,
                source="prospective_memory", trust_tier=trust_tier, capability_tags=tags,
            )
            return updated

    def evaluate_due_intentions(
        self,
        tenant_id: str,
        *,
        evaluated_at: datetime,
        trigger_context: TriggerEvaluationContext,
        operating_point: ProspectiveOperatingPoint,
    ) -> list[Intention]:
        """Fire satisfied intentions once in deterministic order."""
        evaluated_at_utc = validate_intention_evaluation_inputs(
            tenant_id,
            evaluated_at=evaluated_at,
            trigger_context=trigger_context,
            operating_point=operating_point,
        )
        with self._lock, self._connect(tenant_id) as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Keep future recurrence clocks and dependency checks. A pending
            # parent may itself be in the future or already terminal.
            rows = conn.execute("""
                SELECT record FROM intentions WHERE tenant_id = ? AND status = 'scheduled'
                AND (due_at <= ? OR json_extract(record, '$.trigger_type') = 'dependency_completion'
                     OR json_extract(record, '$.recurrence_state.last_evaluated_at') IS NOT NULL)
                ORDER BY intention_id
            """, (tenant_id, self._intention_cutoff(evaluated_at_utc)))
            tenant_intentions = self._intention_rows(rows, tenant_id)
            missing = {k for item in tenant_intentions.values() for k in item.dependencies
                       if (tenant_id, k) not in tenant_intentions}
            if missing:
                rows = conn.execute("""
                    SELECT record FROM intentions WHERE tenant_id = ?
                    AND intention_id IN (SELECT value FROM json_each(?))
                """, (tenant_id, json_text(sorted(missing))))
                tenant_intentions.update(self._intention_rows(rows, tenant_id))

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
                        json_text(stored._fields()),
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
                if not self._audit_row(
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
                ):
                    raise RuntimeError("intention firing has a conflicting audit receipt")
                return True

            return evaluate_due_intentions_core(
                tenant_id,
                evaluated_at_utc=evaluated_at_utc,
                trigger_context=trigger_context,
                operating_point=operating_point,
                tenant_intentions=tenant_intentions,
                load_sources=lambda ids: self._main_sources(conn, tenant_id, ids, INTENTION_SOURCE_FIELDS),
                max_trust_tier=self.policy.max_trust_tier,
                apply_fire=_apply_fire,
            )

    def list_intentions(
        self, tenant_id: str, *, _identifier: str | None = None,
        _user_id: str | None = None, _due_at: datetime | None = None,
    ) -> list[Intention]:
        # Join by the originating evidence keys in one statement, including non-first sources.
        where = "" if _identifier is None else "AND i.intention_id = ?"
        args = (tenant_id,) if _identifier is None else (tenant_id, _identifier)
        if _due_at is not None:
            where += " AND i.status = 'scheduled' AND i.due_at <= ?"
            args += (self._intention_cutoff(_due_at),)
        if _user_id is not None:
            where += " AND json_extract(i.record, '$.user_id') = ?"
            args += (_user_id,)
        with self._lock:
            rows = self._connect(tenant_id).execute(f"""
                SELECT record FROM intentions i WHERE i.tenant_id = ? {where}
                AND NOT EXISTS (
                    SELECT 1 FROM json_each(i.record, '$.evidence_ids') ids
                    JOIN evidence e ON e.tenant_id = i.tenant_id AND e.branch = 'main' AND e.cid = ids.value
                    WHERE e.retired_at IS NOT NULL OR (e.document_segment_id IS NOT NULL
                          AND (e.erased OR e.user_id <> json_extract(i.record, '$.user_id'))))
                ORDER BY intention_id
            """, args)
            return [Intention.from_dict(json_value(row["record"])) for row in rows]

    # --- observations & knowledge pages (Milestone 2) ------------------------

    def _store_observation(self, obs: Observation, *, reconcile=False, expected=None):
        tenant, branch = obs.tenant_id, obs.branch
        with self._lock:
            conn = self._connect(tenant)

            def sources(ids):
                rows = self._rows_by_key(conn, "evidence", "cid", tenant, branch, ids, columns=OBSERVATION_SOURCES)
                return {row["cid"]: observation_source(row, row["cid"]) for row in rows}

            with self._source_write(conn):
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                self._require_branch(conn, tenant, branch)
                return write_observations(
                    conn, tenant, obs, reconcile=reconcile, expected=expected, postgres=False, load_sources=sources,
                    decode=_observation_from_row, encode=json_text, audit=self._audit_row,
                )

    def _observation_records(self, tenant, branch, ids):
        with self._lock:
            return observation_records_sql(self._connect(tenant).cursor(), tenant, branch, ids)

    def _read_observation(self, tenant, key, branch):
        with self._lock:
            row = self._connect(tenant).execute(
                f"SELECT {OBSERVATION_SELECT} FROM observations WHERE tenant_id = ? AND branch = ? AND observation_id = ?",
                (tenant, branch, key),
            ).fetchone()
            return _observation_from_row(row) if row else None

    def _projection_window(self, query, after, size):
        with self._lock:
            conn = self._connect(query.tenant)
            rows = conn.execute(*query.sql(query.tenant, after, size))
            decode = _knowledge_page_from_row if query.pages else _observation_from_row
            return [decode(row) for row in rows]

    def observation_watermark(self, tenant_id: str, branch: str = "main") -> tuple[Any, ...] | None:
        return self._derived_watermark(tenant_id, "observation_view_revision")

    def _retract_observation(self, obs, actor, reason, *, custody):
        with self._lock:
            conn = self._connect(obs.tenant_id)
            with (conn if self._mental_model_guard_state is None else nullcontext()):
                return retract_observation_sql(conn.cursor(), obs.tenant_id, obs, actor, reason, custody,
                                               audit=self._audit_row)

    def knowledge_source_batch(self, tenant_id: str, branch: str = "main", *,
                               collection: str = "assertions", after: str = "",
                               limit: int = 256, ids: list[str] | None = None,
                               user_id: str | None = None, entity_bearing: bool = False,
                               citing: str | None = None, _predicate: str | None = None) -> list[dict[str, Any]]:
        """Bounded keyset scan; no whole-tenant export on a maintenance tick. Preferences are tenant-wide."""
        _check_knowledge_source_scan(collection, limit, entity_bearing, citing, user_id, _predicate)
        key = "cid" if collection == "evidence" else "id"
        tenant_wide = collection == "preferences"
        where = "tenant_id = ?" if tenant_wide else "tenant_id = ? AND branch = ?"
        args: list[Any] = [tenant_id] if tenant_wide else [tenant_id, branch]
        if citing is not None:
            where = _CITING[collection]  # Includes the tenant and branch predicates.
            args.append(sqlite_ids([citing]))
        where += f" AND {key} > ?"
        args.append(after)
        if ids is not None:
            if not ids:
                return []
            where += f" AND {key} IN (SELECT value FROM json_each(?))"
            args.append(sqlite_ids(ids))
        if user_id is not None:
            where += " AND json_extract(record, '$.user_id') = ?" if tenant_wide else " AND user_id = ?"
            args.append(user_id)
        if _predicate is not None:
            where += " AND predicate = ?"
            args.append(_predicate)
        if entity_bearing:
            # engine.entity_bearing_assertion; falsy JSON values mirror Python truthiness.
            where += f" AND {ENTITY_BEARING}"
        args.append(limit)
        columns = "record" if tenant_wide else ", ".join(_SOURCE_FIELDS[collection])
        with self._lock:
            rows = self._connect(tenant_id).execute(
                f"SELECT {columns} FROM {collection} WHERE {where} ORDER BY {key} LIMIT ?", args)
            if collection == "assertions":
                return [_assertion_data(row) for row in rows]
            decode = {"evidence": _evidence_from_row, "relations": _relation_from_row,
                      "preferences": lambda row: Preference.from_dict(json_value(row["record"]))}[collection]
            return [_store_row(decode(row)) for row in rows]

    _source_batch_orig = knowledge_source_batch

    def _page_parents(self, tenant, branch, observations, assertions):
        with self._lock:
            return read_page_parents(self._connect(tenant).cursor(), tenant, branch, observations, assertions)

    def _read_page(self, tenant, branch, key, path, user):
        with self._lock:
            row = read_page_sql(self._connect(tenant).cursor(), tenant, branch, key, path, user, postgres=False)
            return _knowledge_page_from_row(row) if row is not None else None

    def _store_page(self, page, action, expected=None, actor=None, reason=None):
        tenant = page.tenant_id
        with self._lock:
            conn = self._connect(tenant)
            self._require_branch(conn, tenant, page.branch)
            try:
                with (conn if self._mental_model_guard_state is None else nullcontext()):
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                    return write_page_sql(
                        self, conn.cursor(), tenant, page, action, expected, actor, reason, postgres=False,
                        decode=_knowledge_page_from_row, encode=json_text, audit=self._audit_row,
                        split_embedding=_split_kp_embedding,
                    )
            except sqlite3.IntegrityError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                    raise
                raise KnowledgePageConflict(f"KnowledgePage conflict at path {page.path!r}") from exc

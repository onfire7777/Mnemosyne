"""PostgreSQL-backed Mnemosyne engine adapter."""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import re
import threading
import time
from collections import defaultdict
from contextlib import contextmanager, nullcontext, suppress
from datetime import UTC, datetime
from functools import cache, lru_cache
from hashlib import md5, sha256
from itertools import batched
from typing import Any, Iterable, Mapping, Sequence
from uuid import NAMESPACE_URL, UUID, uuid5

from mnemosyne.assertion_semantics import (
    predicate_group_spellings, tenant_fact_holds,
)
from mnemosyne.access_policy import (
    ROLE_RANK,
    apply_statement_redactions,
    apply_text_redactions,
    evidence_expiry_deadline,
    may_embed_item,
    may_read_item,
    may_use_stored_embedding,
    merge_access_policies,
    role_for_context,
    validate_access_policy,
    vector_partition_for_item,
)
from mnemosyne.algorithms import (
    mmr_from_vectors,
    mmr_uses_query,
)
from mnemosyne.calibration import (
    CalibrationSet,
    IsotonicCalibrator,
)
from mnemosyne._temporal_anchors import (
    TEMPORAL_ANCHOR_VERSION,
    append_temporal_anchor_index_text,
    anchor_reference_time,
    extract_write_time_temporal_anchors,
    format_temporal_anchor_index_text,
    lexical_index_text_for_hit,
)
from mnemosyne._assertion_sources import AssertionSources, TEXT_EVIDENCE_FIELDS, pg_source
from mnemosyne.engine import (
    _candidate_memo_enabled, _candidate_time_metadata,
    _copy_evidence_metadata,
    _hit_annotations,
    _check_knowledge_source_scan, _SOURCE_FIELDS, _store_row,
    live_entity_sources,
    strip_erased_preference_sources,
    prepare_relation,
    strip_erased_relation_sources,
    trimmed_calibration,
)
from mnemosyne._engine_common import (
    mutation_scope_sql,
    audit_fields,
    EvidenceReview,
    hit_embedding_partition,
    hit_is_redacted,
    prepare_write, preference_audit,
    search_limits,
    retrieval_access_refs,
    remap_assertion_links,
    assertion_vector_partition,
    hold_assertion_closure,
    superseded_relations,
    upsert_assertion_transition,
    replay_assertions,
    metadata_field_values,
    metadata_update,
    MEDIA_LINEAGE_KEYS,
    _EngineCommonMixin,
    classify_source,
    independent_corroboration_report_from_evidence,
    assertion_epistemic_metadata,
    _to_utc_opt,
    dense_segment_metadata,
    evidence_hit_text,
    is_textless_media_without_vector,
    _GraphCacheMixin,
    reinstate_after_erasure,
    RelationGraph,
    relation_closed_with,
    writer_metadata,
)
from mnemosyne._engine_custody import (
    observation_records_sql,
    observation_window,
    EmbeddingTargets,
    format_unembedded_target,
    _EngineCustodyMixin,
    ProjectionEmbedding,
    _EvidenceVectors,
    projection_scans,
    projection_selection,
    ErasureLog,
    prepare_evidence_erasure,
    cid_bytes_or_none as _cid_bytes_or_none,
    erase_observations_sql,
    erase_pages_sql,
    erased_metadata,
    merge_relation_overlap_component as _merge_relation_overlap_component,
    metadata_source_cids as _shared_metadata_source_cids,
    read_page_parents,
    read_page_sql,
    write_page_sql,
    synthesized_candidate,
    OBSERVATION_SOURCES,
    OBSERVATION_SELECT,
    projection_from_row,
    observation_source,
    write_observations,
    retract_observation_sql,
)
from mnemosyne._engine_prospective import (
    IntentionChange,
    Intention,
    ProspectiveOperatingPoint,
    TriggerEvaluationContext,
    canonicalize_intention,
    evaluate_due_intentions_core,
    intention_audit_context,
    intention_audit_diff,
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
    working_receipt,
    working_replacements,
    working_values,
    working_audit_diff,
    working_touch,
    working_touch_receipt,
    working_datetime as _working_datetime,
    working_event_id as _working_event_id,  # noqa: F401
    working_payload as _working_payload,  # noqa: F401
    working_snapshot as _working_snapshot,  # noqa: F401
)
from mnemosyne.ids import REPLAY_PREFIX, erased_replay_cid
from mnemosyne.ids import stable_uuid as _stable_uuid, uuid_or_none as _uuid_or_none
from mnemosyne.document_storage import (
    DocumentConflict,
    document_key,
    document_records_equivalent,
    prepare_document_save,
    scrub_document_record,
    validate_document_sources,
)
from mnemosyne.mental_model_storage import (
    read_source_changes,
    MentalModelConflict,
    expected_version as validate_model_version,
    json_copy as copy_model_json,
    model_key,
    next_version as next_model_version,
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
    PERSONAL_SOURCE_TYPES,
    OPERATIONAL_SOURCE_TYPES_SQL,
    Preference,
    RELATION_COLUMNS,
    Relation,
    new_id,
    dt_to_json,
    iso_utc,
    is_passage,
    parse_dt,
    utc_now,
    visible_tie_break,
)
from mnemosyne.observations import (
    Observation,
)
from mnemosyne.knowledge_pages import (
    KnowledgePage,
    KnowledgePageConflict,
)
from mnemosyne.passages import SEGMENT_MIN_CHARS
from mnemosyne.policy import OperatingPolicy
from mnemosyne.postgres_security import (
    TENANT_POLICY_PRESENT,
    _bind_tenant_row,
    _PostgresConnectionPool as _PostgresConnectionPool,
    _PostgresConnections,
    bind_tenant,
    enforce_runtime_tenant_policy,
    env_flag,
    postgres_safe_role_required,
)
from mnemosyne.privacy import ErasureMode
from mnemosyne.retrieval_maintenance import (
    _embed_batch_size, _embed_chunk, _embed_text_for_partition, _provider_unavailable, embed_missing,
)
from mnemosyne.retrieval import (
    EVIDENCE_LINEAGE_KEYS,
    _citation_page,
    embedding_space_id,
    EmbeddingScope,
    source_embedding_partition,
    stored_vector_in_space,
    DENSE_BACKGROUND_ROWS,
    dense_background,
    is_hashing_embedding_provider,
    derived_evidence_readable, is_derived_evidence,
    projection_sources_readable,
    read_evidence_for_context,
    HashingEmbeddingProvider,
    LocalSimilarityReranker,
    RetrievalAdapters,
    embed_query,
    is_retired_summary_metadata,
)
from mnemosyne.text import (
    _CJK, _hashing_embedding_cached, _hashing_vector, bm25_lexical_scan, bm25_query_tokens, cosine, lexical_score, tokenize,
)


class PostgresUnavailableError(RuntimeError):
    """Raised when the optional psycopg dependency is not installed."""


_DB_USER_ID_UNSET = object()
_CJK_TOKEN = re.compile(f"[{_CJK}]")


_WORKING_COLUMNS = (*_WORKING_FIELDS, "external_session_id", "external_user_id")
_WORKING_INSERT = (
    f"INSERT INTO working_memory ({', '.join(_WORKING_COLUMNS)}) "
    f"VALUES ({', '.join('%(' + name + ')s' for name in _WORKING_COLUMNS)})"
)


def _working_insert_values(item: WorkingMemoryItem, db_tenant, session, jsonb) -> dict[str, Any]:
    values = working_values(item)
    values.update(tenant_id=db_tenant, session_id=session, external_session_id=item.session_id,
                  user_id=_stable_uuid("user", item.user_id), external_user_id=item.user_id,
                  evidence_ids=_cid_list_to_bytes(item.evidence_ids),
                  access_policy=jsonb(item.access_policy), metadata=jsonb(item.metadata))
    return values


_WORKING_ROWS = """
    SELECT w.*, t.name AS tenant_name FROM working_memory w JOIN tenants t ON t.id = w.tenant_id
    WHERE w.tenant_id = %s AND t.name = %s AND w.status = 'active'
"""
_WORKING_SESSION = _WORKING_ROWS + " AND w.session_id = %s AND w.external_session_id = %s"


def _working_audit_diff(
    values: dict[str, Any], *, status: str, sweep: datetime | None = None
) -> dict[str, Any]:
    return working_audit_diff(
        values,
        status=status,
        sweep=sweep,
        digest_key="working_item_digest",
        redact_evidence_ids=True,
        include_item_metadata=True,
    )


def _read_naive_datetimes_as_local_time(conn: Any) -> None:
    """Send a naive datetime as the process's local time, as dt_to_json and the other engines read it.

    psycopg otherwise sends it as ``timestamp`` and the server applies its own TimeZone, so a
    server and a process in different zones would store the same instant hours apart.
    """
    adapters = getattr(conn, "adapters", None)  # absent on the unit tests' fake connections
    if adapters is None:
        return
    from psycopg.types.datetime import DatetimeBinaryDumper, DatetimeDumper

    def local(base: type) -> type:
        class _LocalDumper(base):  # type: ignore[misc, valid-type]
            def get_key(self, obj: datetime, format: Any) -> Any:
                return self.cls

            def upgrade(self, obj: datetime, format: Any) -> Any:
                return self

            def dump(self, obj: datetime) -> Any:
                return super().dump(obj if obj.tzinfo else obj.astimezone())

        return _LocalDumper

    adapters.register_dumper(datetime, local(DatetimeDumper))
    adapters.register_dumper(datetime, local(DatetimeBinaryDumper))


def _require_psycopg() -> tuple[Any, Any]:
    try:
        import psycopg  # type: ignore[import-not-found]
        from psycopg.types.json import Jsonb  # type: ignore[import-not-found]
    except (
        ModuleNotFoundError
    ) as exc:  # pragma: no cover - exercised when optional dep absent.
        raise PostgresUnavailableError(
            "Install mnemosyne-memory[postgres] to use PostgresEngine."
        ) from exc
    return psycopg, Jsonb


logger = logging.getLogger(__name__)

# SQLSTATE 42501 == insufficient_privilege. In the hardened deployment the app
# connects as a NOSUPERUSER role that is NOT the table owner, so owner-only DDL
# (ALTER TABLE / CREATE INDEX / ADD CONSTRAINT / DROP INDEX) raises this class.
_INSUFFICIENT_PRIVILEGE_SQLSTATE = "42501"


def _is_insufficient_privilege(exc: BaseException) -> bool:
    """True for a psycopg insufficient-privilege / not-owner error.

    Detected structurally by SQLSTATE so the check needs no psycopg import at
    module load (the driver is an optional dependency). psycopg3 exposes the
    code on ``.sqlstate``; ``.pgcode`` is checked as a defensive fallback.
    """
    return (
        getattr(exc, "sqlstate", None) == _INSUFFICIENT_PRIVILEGE_SQLSTATE
        or getattr(exc, "pgcode", None) == _INSUFFICIENT_PRIVILEGE_SQLSTATE
    )


_NULL_EMBEDDING_FALLBACK_MIN_ROWS = 64
_NULL_EMBEDDING_FALLBACK_MULTIPLIER = 8
_NULL_EMBEDDING_FALLBACK_MAX_ROWS = 2048
_PGVECTOR_HNSW_EF_SEARCH_FAST = 40
_PGVECTOR_HNSW_EF_SEARCH_DEEP = 120
_PGVECTOR_HNSW_ITERATIVE_SCAN = "strict_order"

# Bump when sql/schema.sql changes in a way an older release could misread or drop
# (erasure, trust, history fields); older binaries then refuse the store.
POSTGRES_SCHEMA_VERSION = 1
# (dsn, tenant) pairs whose stale temporal anchors this process already re-derived.
_ANCHOR_BACKFILLED: set[tuple[str, str]] = set()


def _check_schema_version(conn: Any) -> None:
    """Refuse a store a newer release stamped; stamp older ones upward (best effort)."""
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('mnemosyne_meta') IS NOT NULL")
            stored = None
            if (cur.fetchone() or (False,))[0]:
                cur.execute("SELECT value FROM mnemosyne_meta WHERE key = 'schema_version'")
                row = cur.fetchone()
                stored = None if row is None else str(row[0])
    except Exception as exc:
        # A role without SELECT on an engine-created meta table (no grant until
        # sql/schema.sql is re-applied) keeps working, as before the gate existed.
        if not _is_insufficient_privilege(exc):
            raise
        conn.rollback()
        return
    if stored is not None and not (stored.isdigit() and int(stored) <= POSTGRES_SCHEMA_VERSION):
        conn.rollback()
        raise RuntimeError(
            f"postgres store was written by a newer Mnemosyne (schema {stored!r} > "
            f"{POSTGRES_SCHEMA_VERSION}); upgrade or restore a backup"
        )
    if stored is None or int(stored) < POSTGRES_SCHEMA_VERSION:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "CREATE TABLE IF NOT EXISTS mnemosyne_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
                )
                cur.execute(
                    "INSERT INTO mnemosyne_meta(key, value) VALUES ('schema_version', %s) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value "
                    "WHERE (CASE WHEN mnemosyne_meta.value ~ '^[0-9]+$' "
                    "THEN mnemosyne_meta.value::int END) < excluded.value::int",
                    (str(POSTGRES_SCHEMA_VERSION),),
                )
        except Exception:
            # A least-privilege role cannot stamp; applying sql/schema.sql does.
            conn.rollback()
            return
    conn.commit()


def _null_embedding_fallback_limit(k: int) -> int:
    return min(
        max(
            max(int(k), 1) * _NULL_EMBEDDING_FALLBACK_MULTIPLIER,
            _NULL_EMBEDDING_FALLBACK_MIN_ROWS,
        ),
        _NULL_EMBEDDING_FALLBACK_MAX_ROWS,
    )


def _pgvector_hnsw_ef_search(filt: dict[str, Any]) -> int:
    return (
        _PGVECTOR_HNSW_EF_SEARCH_DEEP
        if bool(filt.get("_retrieval_deep"))
        else _PGVECTOR_HNSW_EF_SEARCH_FAST
    )


def _vector_repair(table: str, inactive: str) -> tuple[str, str]:
    # Keep the partial index predicate and the UPDATE identical. Clean rows
    # never enter the index, so enforcing policy on each write stays cheap.
    blocked = f"""({inactive} OR sensitivity >= 4 OR access_policy ? 'unknown'
        OR access_policy->'restricted' = 'true'::jsonb OR access_policy->'hold' = 'true'::jsonb
        OR access_policy->'embed_ok' = 'false'::jsonb
        OR access_policy ? 'redact_fields' OR access_policy ? 'min_role_for_raw')"""
    private = "(sensitivity >= 2 OR COALESCE(access_policy->>'data_class', '') NOT IN ('', 'standard'))"
    stale = f"""embedding_partition IS NULL OR embedding_partition NOT IN ('public', 'private', 'none')
        OR (embedding_partition <> 'none' AND {blocked})
        OR (embedding_partition = 'public' AND {private})
        OR (embedding_partition = 'none' AND embedding IS NOT NULL)"""
    # Never re-enable a deliberately disabled row or promote a private row.
    disable = f"embedding_partition = 'none' OR {blocked}"
    return (
        f"{table} (tenant_id) WHERE {stale}",
        f"""UPDATE {table}
            SET embedding_partition = CASE WHEN {disable} THEN 'none'
                    WHEN {private} THEN 'private' ELSE 'public' END,
                embedding = CASE WHEN {disable} THEN NULL ELSE embedding END
            WHERE {stale}""",
    )


_VECTOR_REPAIRS = {
    "evidence": _vector_repair("evidence", "erased"),
    "assertions": _vector_repair("assertions", "status NOT IN ('active', 'candidate', 'contested')"),
}
_VECTOR_INDEXES = {
    **{
        f"{table}_embedding_{partition}_hnsw": (
            f"{table} USING hnsw (embedding vector_cosine_ops) WHERE embedding_partition = '{partition}'"
            + (f" AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL}" if table == "evidence" else "")
        )
        for table in _VECTOR_REPAIRS for partition in ("public", "private")
    },
    **{f"{table}_vector_repair_idx": ddl for table, (ddl, _) in _VECTOR_REPAIRS.items()},
    "evidence_embedding_none_btree":
        "evidence (tenant_id, branch, created_at DESC, cid) WHERE embedding_partition = 'none'",
    "assertions_embedding_none_btree":
        "assertions (tenant_id, branch, status, valid_from DESC, id) WHERE embedding_partition = 'none'",
    "evidence_null_embedding_fallback_idx": (
        "evidence (tenant_id, branch, created_at DESC, cid) "
        "WHERE embedding IS NULL AND embedding_partition <> 'none' AND erased = false"
    ),
}
_LEGACY_VECTOR_INDEXES = ("evidence_embedding_hnsw", "assertions_embedding_hnsw")


_DOCUMENT_COLUMNS = ("document_segment_id", "retired_at")
_ANCHOR_COLUMNS = ("temporal_lexeme", "anchor_version")
_PROJECTION_TABLES = ("observations", "knowledge_pages")
_EVIDENCE_COLUMNS = {
    "document_segment_id": "TEXT",
    "retired_at": "TIMESTAMPTZ",
    # Pin exactly the query-time fallback expression in the generated column.
    "lexeme": "TSVECTOR GENERATED ALWAYS AS (to_tsvector('english', left(coalesce(content, ''), 300000))) STORED",
    "temporal_lexeme": "TSVECTOR",
    "anchor_version": "INTEGER NOT NULL DEFAULT 0",
}
_EVIDENCE_INDEXES = {
    "lexeme": ("evidence_lexeme_gin", "USING gin (lexeme)"),
    "temporal_lexeme": ("evidence_temporal_lexeme_gin", "USING gin (temporal_lexeme)"),
    "anchor_version": ("evidence_anchor_version_idx", "(tenant_id, anchor_version)"),
}


_ASSERTION_FIELDS = """
    id, branch, subject, predicate, object, confidence, calibration, scope, status,
    source_evidence_cids, trust_tier, sensitivity, access_policy, last_accessed, access_count, transaction_time"""
_ASSERTION_RECORD = f"""{_ASSERTION_FIELDS}, tenant_id, user_id, valid_from, valid_to, expired_at,
    justification_id, version, superseded_by, embedding_partition"""


def _temporal_anchor_text(content, created_at, actor, metadata) -> str | None:
    if not content:
        return None
    dates = extract_write_time_temporal_anchors(
        content, created_at=anchor_reference_time(created_at, metadata), actor=actor, tz=metadata.get("source_timezone")
    )
    return format_temporal_anchor_index_text(dates) or None


def _owner_sql(alias: str, labelled: bool) -> str:
    """Prefer the recorded name. Infer a legacy name only from evidence belonging to the same UUID."""
    legacy = f"""(SELECT ev.metadata->>'_external_user_id' FROM evidence ev
        WHERE ev.tenant_id = {alias}.tenant_id AND ev.user_id = {alias}.user_id AND ev.metadata ? '_external_user_id'
        ORDER BY ev.created_at, ev.cid LIMIT 1)"""
    return f"COALESCE({alias}.external_user_id, {legacy})" if labelled else legacy


def _stored_columns(collection: str) -> str:
    # Stored vectors generated by the indexer do not belong to the evidence export.
    return ", ".join(
        "CASE WHEN s.metadata->'_mnemosyne_embedding_explicit' <> 'false'::jsonb THEN s.embedding END AS embedding"
        if name == "embedding" and collection == "evidence" else f"s.{name}"
        for name in _SOURCE_FIELDS[collection]
    )


_SOURCE_COLUMNS = {table: _stored_columns(table) for table in _SOURCE_FIELDS}


@cache
def _assertion_insert(stamped: bool, labelled: bool, copy_vector: bool = False) -> str:
    # Only schema constants form identifiers. The parameter tuple follows this order.
    columns = (
        "id tenant_id user_id branch subject predicate object scope confidence calibration valid_from valid_to "
        "transaction_time expired_at justification_id source_evidence_cids status version superseded_by trust_tier "
        "sensitivity access_policy embedding embedding_partition lexeme last_accessed access_count"
    ).split()
    if stamped:
        columns.append("embedding_space")
    if labelled:
        columns.append("external_user_id")
    expressions = {"embedding": "%s::vector", "lexeme": "to_tsvector('english', %s)"}
    if copy_vector:
        expressions["embedding"] = "(SELECT embedding FROM assertions WHERE tenant_id=%s AND branch=%s AND id=%s)"
    return _upsert_sql("assertions", columns, expressions)


@cache
def _preference_insert(available: frozenset[str], *, mirror: bool = False) -> str:
    columns = ("id tenant_id user_id category statement scope confidence explicit exceptions "
               "source_evidence_cids valid_from valid_to status").split()
    if not mirror:
        columns.append("access_policy")
    if "external_user_id" in available:
        columns.append("external_user_id")
    # A profile mirror never changes an existing access policy. Both writers drop
    # the vector and its stamp together on text, status or source changes.
    keep = """preferences.statement = EXCLUDED.statement
        AND preferences.status = 'active' AND EXCLUDED.status = 'active'
        AND preferences.source_evidence_cids @> EXCLUDED.source_evidence_cids
        AND preferences.source_evidence_cids <@ EXCLUDED.source_evidence_cids"""
    if not mirror:
        keep += " AND preferences.access_policy::text = EXCLUDED.access_policy::text"
    resets = {key: f"CASE WHEN {keep} THEN preferences.{key} END"
              for key in ("embedding", "embedding_space") if key in available}
    return _upsert_sql("preferences", columns, {}, resets)


def _insert_sql(table, columns, expressions):
    parameters = ", ".join(expressions.get(col, "%s") for col in columns)
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({parameters})"


def _upsert_sql(
    table: str, columns: list[str], expressions: dict[str, str], resets: dict[str, str] | None = None,
) -> str:
    """An ID conflict can revise a row only under its existing tenant, branch and owner."""
    fixed = ("id", "tenant_id", "branch", "user_id")
    updates = [f"{col} = EXCLUDED.{col}" for col in columns if col not in fixed]
    updates.extend(f"{col} = {value}" for col, value in (resets or {}).items())
    guard = [f"{table}.{col} IS NOT DISTINCT FROM EXCLUDED.{col}" for col in fixed[1:] if col in columns]
    if "external_user_id" in columns:
        # Assertion updates already locked and checked the previous owner by ID.
        owner = "assertions.external_user_id" if table == "assertions" else _owner_sql(table, True)
        guard.append(f"({owner} = EXCLUDED.external_user_id) IS NOT FALSE")
    return (_insert_sql(table, columns, expressions) + " " +
            f"ON CONFLICT (id) DO UPDATE SET {', '.join(updates)} WHERE {' AND '.join(guard)}")


_RELATION_TIME = {"recorded_at": "COALESCE(%s, now())"}
_RELATION_INSERT = _insert_sql("relations", RELATION_COLUMNS, _RELATION_TIME)
_RELATION_UPSERT = _upsert_sql("relations", RELATION_COLUMNS, _RELATION_TIME)


def _relation_values(rel, tenant, jsonb):
    return (tenant, rel.branch, rel.id, rel.source, rel.predicate, rel.target, rel.confidence,
            rel.valid_from, rel.valid_to, _cid_list_to_bytes(rel.source_evidence_cids), jsonb(rel.access_policy),
            rel.weight, rel.recorded_at, rel.expired_at, rel.justification_id, rel.status)


_ASSERTION_SEARCH = """
    tenant_id = %s AND branch = %s AND status IN ('active', 'contested')
    AND trust_tier <= %s AND sensitivity <= %s"""
_PASSAGE_LIMIT = 8192
_EVIDENCE_FIELDS = """
    cid, branch, content, metadata, trust_tier, sensitivity, access_policy, actor, source_type,
    document_segment_id, retired_at, created_at, metadata->>'_external_user_id' AS user_id"""
_EVIDENCE_SEARCH = f"""
    tenant_id = %s AND branch = %s AND erased = false AND retired_at IS NULL
    AND trust_tier <= %s AND sensitivity <= %s AND (%s OR NOT (metadata ? 'quarantine_reason'))
    AND (NOT %s OR source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL})
    AND NOT (metadata ? 'summary' AND (
        lower(coalesce(metadata->'summary'->>'status', '')) IN ('retired', 'superseded', 'stale')
        OR COALESCE((metadata->'summary') ? 'retired_at', false)
        OR COALESCE((metadata->'summary') ? 'superseded_by', false)
    ))"""


@cache
def _source_triggers(*tables):
    """Count tables with enabled AFTER triggers for all of INSERT, DELETE and UPDATE.

    Both the former combined trigger and separate statement triggers qualify.
    Only fixed table names from this module are interpolated.
    """
    relations = ", ".join(f"'{table}'::regclass" for table in tables)
    return f"""(SELECT count(*) FROM (
        SELECT tgrelid FROM pg_trigger WHERE tgrelid IN ({relations}) AND tgenabled IN ('O', 'A')
        AND tgname IN ('memory_source_change', 'memory_source_insert', 'memory_source_delete')
        AND tgfoid = to_regprocedure('mnemosyne_record_source_change()')
        AND tgqual IS NULL AND tgattr = ''::int2vector AND tgtype & 2 = 0
        GROUP BY tgrelid HAVING bit_or(tgtype::int) & 28 = 28
    ) complete)"""


def _lexical_pages(rows: str, score: str, key: str, cast: str) -> tuple[str, str]:
    """Build the initial and refill statements from one query over fixed schema columns."""
    # Match any query term. plainto_tsquery alone requires every word.
    # A generic prepared plan can otherwise reparse the question for every candidate.
    ranked = f"""WITH q AS MATERIALIZED (
        SELECT replace(plainto_tsquery('english', %s)::text, ' & ', ' | ')::tsquery AS query
    ), ranked AS ({rows}) SELECT * FROM ranked"""
    # Break ties before the database cutoff so the visible reranker has the
    # most trusted matches. The keyset cursor must use exactly the same order.
    clock = "created_at" if key == "cid" else "transaction_time"
    order = f" ORDER BY {score} DESC, (-trust_tier) DESC, {clock} DESC, {key} DESC LIMIT %s"
    after = f" WHERE ({score}, -trust_tier, {clock}, {key}) < (%s::float8, %s, %s, %s::{cast})"
    return ranked + order, ranked + after + order


_EVIDENCE_LEXEME = "coalesce(lexeme, to_tsvector('english', left(coalesce(content, ''), 300000)))"
_ASSERTION_LEXEME = "coalesce(lexeme, to_tsvector('english', concat_ws(' ', subject, predicate, object)))"
# The candidate query matches any term. Damp repeated words so one word in a
# long document cannot crowd out a complete match before visible BM25 scoring.
_EVIDENCE_PAGES = _lexical_pages(
    f"""SELECT {_EVIDENCE_FIELDS},
        ts_rank(CASE WHEN temporal_lexeme IS NULL OR length(temporal_lexeme) = 0 THEN {_EVIDENCE_LEXEME}
                     ELSE {_EVIDENCE_LEXEME} || temporal_lexeme END, q.query)::float8 AS score
        FROM evidence e, q WHERE {_EVIDENCE_SEARCH}
        AND ({_EVIDENCE_LEXEME} @@ q.query OR temporal_lexeme @@ q.query)""",
    "score", "cid", "bytea",
)
_ASSERTION_PAGES = _lexical_pages(
    f"""SELECT {_ASSERTION_FIELDS},
        ts_rank({_ASSERTION_LEXEME}, q.query)::float8 * confidence::float8 AS weighted_score
        FROM assertions a, q WHERE {_ASSERTION_SEARCH} AND {_ASSERTION_LEXEME} @@ q.query""",
    "weighted_score", "id", "uuid",
)
# One parse per term, even when a rare term requires scanning the full branch.
_TERM_ROWS = f"""WITH terms AS MATERIALIZED (
    SELECT plainto_tsquery('english', w) AS query FROM unnest(%s::text[]) AS w
) SELECT r.* FROM terms t CROSS JOIN LATERAL (
    SELECT {_EVIDENCE_FIELDS}, 0::float8 AS score FROM evidence e
    WHERE {_EVIDENCE_SEARCH} AND (lexeme @@ t.query OR temporal_lexeme @@ t.query)
    ORDER BY trust_tier, created_at DESC, source_identity COLLATE "C", cid
    LIMIT %s
) r WHERE numnode(t.query) > 0"""


def _lexical_order(hit: Hit) -> tuple:
    return -hit.score, visible_tie_break(hit)


def _rerank_lexical(query: str, hits: list[Hit], k: int) -> list[Hit]:
    """BM25 statistics must include only readable, post-redaction text."""
    scores = bm25_lexical_scan(query, [lexical_index_text_for_hit(hit) for hit in hits])
    for hit, score in zip(hits, scores, strict=True):
        hit.score = score
    return sorted((hit for hit in hits if hit.score > 0), key=_lexical_order)[:k]


class PostgresEngine(_GraphCacheMixin, _EngineCommonMixin, _EngineCustodyMixin, _PostgresConnections):
    """Production storage adapter for the canonical PostgreSQL schema.

    This adapter implements the core MemoryEngine operations against
    sql/schema.sql. It writes deterministic evidence/assertion embeddings and
    lexemes so fresh local deployments exercise the same Postgres full-text,
    pgvector, and graph contracts that production model providers can later
    replace.
    """

    _rrf_annotate_channel_scores: bool = True

    def __init__(
        self,
        dsn: str,
        policy: OperatingPolicy | None = None,
        adapters: RetrievalAdapters | None = None,
        require_safe_role: bool | None = None,
    ):
        self.dsn = dsn
        self._owner_tables: set[str] = set()
        self.policy = policy or OperatingPolicy()
        self.require_safe_role = (
            postgres_safe_role_required()
            if require_safe_role is None
            else bool(require_safe_role)
        )
        if adapters is None:
            embedding = HashingEmbeddingProvider(dims=1024)
            adapters = RetrievalAdapters(
                embedding=embedding,
                reranker=LocalSimilarityReranker(embedding_provider=embedding),
                lexical_backend="postgres-fts",
                graph_backend="postgres-recursive-ppr",
            )
        self.adapters = adapters
        self._psycopg: Any = None
        self._jsonb: Any = None
        self._init_pool(max_idle=8)
        # psycopg3 already auto-prepares repeated statements, but the retrieval
        # hot path benefits from preparing immediately on pooled connections.
        # Keep a kill-switch for PgBouncer transaction-pool or debugging lanes.
        self._prepare_hot_queries = env_flag(
            "MNEMOSYNE_PG_PREPARE_HOT_QUERIES", default=True
        )
        self._mental_model_guard_context = threading.local()
        self._source_transaction_context = threading.local()

    def connect(self) -> Any:
        state = self._source_transaction_state()
        if state is not None:
            state["failed"] = True
            raise RuntimeError(
                "source_transaction supports only source operations and document records"
            )
        if self._psycopg is None or self._jsonb is None:
            self._psycopg, self._jsonb = _require_psycopg()
        return self._session()

    def _new_connection(self) -> Any:
        conn = super()._new_connection()
        try:
            _read_naive_datetimes_as_local_time(conn)
            _check_schema_version(conn)
            return conn
        except BaseException:
            conn.close()
            raise

    @staticmethod
    def _set_tenant(cur: Any, db_tenant_id: str) -> None:
        cur.execute(
            "SELECT set_config('mnemosyne.tenant_id', %s, true)", (str(db_tenant_id),)
        )

    @contextmanager
    def _tenant_cursor(self, tenant_id: str, *, write: bool = False):
        """One transaction for existing-tenant maintenance, with the same guard as source writes."""
        with self.connect() as conn, conn.cursor() as cur:
            tenant = bind_tenant(cur, tenant_id)
            if write and tenant is not None:
                self._acquire_tenant_source_write_lock(cur, tenant)
            yield cur, tenant

    @staticmethod
    def _lock_working_tenant(cur: Any, tenant_id: str) -> None:
        """Serialize evidence validation and working-memory erasure per tenant."""
        cur.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (str(tenant_id),),
        )

    def _source_transaction_state(self) -> dict[str, Any] | None:
        return getattr(
            getattr(self, "_source_transaction_context", None), "state", None
        )

    @contextmanager
    def _source_operation(self, tenant_id: str, branch: str):
        """Reject mismatched scopes before an operation can acquire/write a row."""
        state = self._source_transaction_state()
        try:
            if state is not None:
                if (tenant_id, branch) != (state["tenant_id"], state["branch"]):
                    raise ValueError("source transaction tenant/branch scope mismatch")
                if state["failed"]:
                    raise RuntimeError("source transaction is aborted")
            yield
        except BaseException:
            if state is not None:
                state["failed"] = True
            raise

    @contextmanager
    def _source_connection(self, tenant_id: str, branch: str, *, read: bool = False):
        """Borrow the outer lease without committing or rolling it back."""
        state = self._source_transaction_state()
        if state is not None:
            with self._source_operation(tenant_id, branch):
                yield state["connection"]
        elif read:
            with self._mental_model_connection(tenant_id) as conn:
                yield conn
        else:
            with self.connect() as conn:
                yield conn

    @contextmanager
    def source_transaction(self, tenant_id: str, branch: str = "main"):
        """Atomically compose source operations and document records in one scope.

        Nested same-scope contexts join the transaction. Any nested operation
        failure aborts the outer transaction, even if its exception is caught.
        Other engine operations and mental-model publication guards cannot be
        mixed into this boundary. Prepare provider output before entering it.
        """
        with self._source_operation(tenant_id, branch):
            model_key(tenant_id, "source-transaction", branch)
            if self._source_transaction_state() is not None:
                yield
                return
            if self._active_mental_model_connection(tenant_id) is not None:
                raise RuntimeError(
                    "source transaction cannot join a mental model guard"
                )
            state = {
                "tenant_id": tenant_id,
                "branch": branch,
                "failed": False,
                "invalidate_passages": False,
                "after_commit": [],
            }
            with self.connect() as conn:
                # A safe-role probe may have begun a transaction on a fresh
                # non-pooled lease. This context owns that lease exclusively.
                conn.rollback()
                with conn.cursor() as cur:
                    cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                    cur.execute("SET LOCAL lock_timeout = '5s'")
                    # Match forget/working-memory lock order before source rows
                    # or schema migration locks are acquired. In particular, a
                    # source read must not hold an evidence SHARE lock while a
                    # privacy writer owns the source guard needed by our append.
                    self._lock_working_tenant(cur, tenant_id)
                    db_tenant_id = _stable_uuid("tenant", tenant_id)
                    bind_tenant(cur, tenant_id, db_tenant_id)
                    self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                state["connection"] = conn
                self._source_transaction_context.state = state
                try:
                    yield
                    if state["failed"]:
                        raise RuntimeError("source transaction is aborted")
                except BaseException:
                    state["failed"] = True
                    raise
                finally:
                    del self._source_transaction_context.state
            if state["invalidate_passages"]:
                self._passage_bm25_index = None
            first_error: BaseException | None = None
            for callback in state["after_commit"]:
                try:
                    callback()
                except BaseException as error:
                    if first_error is None:
                        first_error = error
            if first_error is not None:
                raise first_error

    def _after_source_commit(self, callback: Any) -> None:
        state = self._source_transaction_state()
        if state is None:
            callback()
        else:
            state["after_commit"].append(callback)

    @staticmethod
    def _set_pgvector_hnsw_query_settings(cur: Any, filt: dict[str, Any]) -> None:
        cur.execute(
            "SELECT set_config('hnsw.ef_search', %s, true), set_config('hnsw.iterative_scan', %s, true)",
            (str(_pgvector_hnsw_ef_search(filt)), _PGVECTOR_HNSW_ITERATIVE_SCAN),
        )

    def _execute_hot_query(self, cur: Any, sql: str, params: tuple[Any, ...]) -> None:
        if self._prepare_hot_queries:
            cur.execute(sql, params, prepare=True)
        else:
            cur.execute(sql, params)

    def vector_hygiene_snapshot(
        self, tenant_id: str, branch: str = "main"
    ) -> dict[str, Any]:
        """Read-only production hygiene probe for vector coverage.

        The dense fallback can keep legacy rows queryable, but production
        performance evidence should treat embeddable NULL vectors as backlog,
        not as a silent hot-path feature. This probe gives ops-report a cheap
        count without mutating rows or changing retrieval semantics.
        """

        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                db_tenant_id = bind_tenant(cur, tenant_id)
                cur.execute(
                    """
                    WITH evidence_hygiene AS (
                      SELECT
                        COUNT(*) FILTER (
                          WHERE erased = false AND retired_at IS NULL
                            AND embedding IS NULL
                            AND embedding_partition <> 'none'
                        ) AS embeddable_null_embeddings,
                        COUNT(*) FILTER (
                          WHERE embedding_partition = 'none'
                            AND embedding IS NOT NULL
                        ) AS none_partition_vectors,
                        COUNT(*) FILTER (
                          WHERE erased = false AND retired_at IS NULL
                            AND embedding IS NOT NULL
                            AND embedding_partition IN ('public', 'private')
                        ) AS stored_vectors,
                        COUNT(*) FILTER (
                          WHERE embedding_partition = 'none'
                        ) AS none_partition_rows,
                        COUNT(*) FILTER (
                          WHERE erased = false AND retired_at IS NULL
                        ) AS live_rows
                      FROM evidence
                      WHERE tenant_id = %s AND branch = %s
                    ),
                    assertion_hygiene AS (
                      SELECT
                        COUNT(*) FILTER (
                          WHERE embedding IS NULL
                            AND embedding_partition <> 'none'
                        ) AS embeddable_null_embeddings,
                        COUNT(*) FILTER (
                          WHERE embedding_partition = 'none'
                            AND embedding IS NOT NULL
                        ) AS none_partition_vectors,
                        COUNT(*) FILTER (
                          WHERE embedding IS NOT NULL
                            AND embedding_partition IN ('public', 'private')
                        ) AS stored_vectors,
                        COUNT(*) FILTER (
                          WHERE embedding_partition = 'none'
                        ) AS none_partition_rows,
                        COUNT(*) FILTER (
                          WHERE status IN ('active', 'candidate', 'contested')
                        ) AS live_rows
                      FROM assertions
                      WHERE tenant_id = %s AND branch = %s
                    )
                    SELECT
                      evidence_hygiene.embeddable_null_embeddings AS evidence_embeddable_null_embeddings,
                      assertion_hygiene.embeddable_null_embeddings AS assertion_embeddable_null_embeddings,
                      evidence_hygiene.none_partition_vectors AS evidence_none_partition_vectors,
                      assertion_hygiene.none_partition_vectors AS assertion_none_partition_vectors,
                      evidence_hygiene.stored_vectors AS evidence_stored_vectors,
                      assertion_hygiene.stored_vectors AS assertion_stored_vectors,
                      evidence_hygiene.none_partition_rows AS evidence_none_partition_rows,
                      assertion_hygiene.none_partition_rows AS assertion_none_partition_rows,
                      evidence_hygiene.live_rows AS live_evidence_rows,
                      assertion_hygiene.live_rows AS live_assertion_rows,
                      evidence_hygiene.embeddable_null_embeddings
                        + assertion_hygiene.embeddable_null_embeddings AS embeddable_null_embeddings,
                      evidence_hygiene.none_partition_vectors
                        + assertion_hygiene.none_partition_vectors AS none_partition_vectors,
                      evidence_hygiene.stored_vectors
                        + assertion_hygiene.stored_vectors AS stored_vectors,
                      evidence_hygiene.none_partition_rows
                        + assertion_hygiene.none_partition_rows AS none_partition_rows,
                      evidence_hygiene.live_rows
                        + assertion_hygiene.live_rows AS live_rows
                    FROM evidence_hygiene, assertion_hygiene
                    """,
                    (db_tenant_id, branch, db_tenant_id, branch),
                )
                row = dict(cur.fetchone() or {})
        embeddable_null = int(row.get("embeddable_null_embeddings") or 0)
        none_vectors = int(row.get("none_partition_vectors") or 0)
        return {
            "backend": "postgres",
            "tenant_id": tenant_id,
            "branch": branch,
            "ok": embeddable_null == 0 and none_vectors == 0,
            "embeddable_null_embeddings": embeddable_null,
            "none_partition_vectors": none_vectors,
            "stored_vectors": int(row.get("stored_vectors") or 0),
            "none_partition_rows": int(row.get("none_partition_rows") or 0),
            "evidence_embeddable_null_embeddings": int(
                row.get("evidence_embeddable_null_embeddings") or 0
            ),
            "assertion_embeddable_null_embeddings": int(
                row.get("assertion_embeddable_null_embeddings") or 0
            ),
            "evidence_none_partition_vectors": int(
                row.get("evidence_none_partition_vectors") or 0
            ),
            "assertion_none_partition_vectors": int(
                row.get("assertion_none_partition_vectors") or 0
            ),
            "evidence_stored_vectors": int(row.get("evidence_stored_vectors") or 0),
            "assertion_stored_vectors": int(row.get("assertion_stored_vectors") or 0),
            "evidence_none_partition_rows": int(
                row.get("evidence_none_partition_rows") or 0
            ),
            "assertion_none_partition_rows": int(
                row.get("assertion_none_partition_rows") or 0
            ),
            "live_evidence_rows": int(row.get("live_evidence_rows") or 0),
            "live_assertion_rows": int(row.get("live_assertion_rows") or 0),
            "live_rows": int(row.get("live_rows") or 0),
        }

    def _vector_backlog(self, tenant_id: str, branch: str, limit: int, *, apply: bool):
        """Select the same bounded, ordered rows for planning and execution."""
        if not limit:
            return []
        tenant = _stable_uuid("tenant", tenant_id)
        args = (tenant, branch, limit)
        with self.connect() as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            bind_tenant(cur, tenant_id, tenant)
            if apply:
                self._acquire_tenant_source_write_lock(cur, tenant)
                self._ensure_evidence_vector_schema(cur)
            cur.execute(
                """
                SELECT encode(cid, 'hex') AS row_id, content, source_type, metadata,
                       access_policy, trust_tier, sensitivity, embedding_partition
                FROM evidence
                WHERE tenant_id = %s AND branch = %s AND NOT erased AND retired_at IS NULL
                  AND embedding IS NULL AND embedding_partition <> 'none'
                ORDER BY created_at ASC, cid ASC LIMIT %s
                """, args,
            )
            rows = [("evidence", row) for row in cur.fetchall()]
            cur.execute(
                """
                SELECT id::text AS row_id, user_id, subject, predicate, object, scope, status,
                       source_evidence_cids, access_policy, trust_tier, sensitivity, embedding_partition
                FROM assertions
                WHERE tenant_id = %s AND branch = %s AND embedding IS NULL AND embedding_partition <> 'none'
                ORDER BY transaction_time ASC, id ASC LIMIT %s
                """, args,
            )
            rows.extend(("assertions", row) for row in cur.fetchall())
            if apply:
                for table, row in rows:
                    # The partition stored on an older row may predate a change
                    # in its dependencies. Check them before any provider sees text.
                    partition = row["embedding_partition"]
                    if table == "evidence":
                        partition = self._source_partition_pg(cur, tenant, branch, row=row, partition=partition)
                    else:
                        policy = row["access_policy"]
                        deadline = evidence_expiry_deadline(policy)
                        own = vector_partition_for_item(
                            sensitivity=row["sensitivity"], access_policy=policy, status=row["status"],
                        )
                        row["id"] = row["row_id"]
                        row["source_evidence_cids"] = _bytes_list_to_cids(row["source_evidence_cids"])
                        partition = self._source_partition_pg(
                            cur, tenant, branch, row["source_evidence_cids"],
                            partition=own if own != "public" else partition,
                        ) if deadline is None or deadline > utc_now() else "none"
                    row["embedding_partition"] = partition
        return rows

    @staticmethod
    def _backfill_sample(table, row, *, plan=False):
        """Preserve the operator report format without including source text."""
        sample = {"table": table, "row_id": str(row["row_id"]), "embedding_partition": row["embedding_partition"]}
        if table == "evidence":
            sample["content_hash_sha256"] = sha256((row["content"] or "").encode()).hexdigest()
            field = "source_type"
        else:
            identity = "\0".join(str(row.get(part) or "") for part in ("subject", "predicate", "object", "scope"))
            sample["statement_hash_sha256"] = sha256(identity.encode()).hexdigest()
            field = "status"
        if plan:
            sample.update(trust_tier=row["trust_tier"], sensitivity=int(row["sensitivity"] or 0))
            sample[field] = row[field]
        return sample

    def vector_backfill_plan(
        self, tenant_id: str, branch: str = "main", limit: int = 20
    ) -> dict[str, Any]:
        """Read-only, redacted sample of rows blocking clean vector hygiene."""

        sample_limit = max(0, int(limit))
        snapshot = self.vector_hygiene_snapshot(tenant_id, branch=branch)
        rows = self._vector_backlog(tenant_id, branch, sample_limit, apply=False)
        candidates = [self._backfill_sample(table, row, plan=True) for table, row in rows]
        evidence_backlog = int(snapshot.get("evidence_embeddable_null_embeddings") or 0)
        assertion_backlog = int(
            snapshot.get("assertion_embeddable_null_embeddings") or 0
        )
        return {
            "backend": "postgres",
            "tenant_id": tenant_id,
            "branch": branch,
            "ok": evidence_backlog == 0 and assertion_backlog == 0,
            "limit_per_table": sample_limit,
            "evidence_backlog": evidence_backlog,
            "assertion_backlog": assertion_backlog,
            "total_backlog": evidence_backlog + assertion_backlog,
            "sampled": len(candidates),
            "truncated": evidence_backlog + assertion_backlog > len(candidates),
            "candidates": candidates,
            "redaction": {
                "raw_content_omitted": True,
                "content_hash_sha256_reported": True,
                "statement_hash_sha256_reported": True,
            },
        }

    @staticmethod
    def _backfill_inputs(rows, provider):
        """Only public text can share a batch. Keep provider I/O outside transactions."""
        many = callable(getattr(provider, "embed_many", None))
        for chunk in batched(rows, _embed_batch_size()):
            texts = [
                (row["content"] or "") if table == "evidence" else f"{row['subject']} {row['predicate']} {row['object']}"
                for table, row in chunk
            ]
            public = [i for i, (_, row) in enumerate(chunk) if row["embedding_partition"] == "public"]
            vectors = {}
            if many and len(public) > 1:
                try:
                    vectors = dict(zip(public, _embed_chunk(provider, [texts[i] for i in public]), strict=True))
                except Exception as error:
                    # Isolate malformed inputs individually, but avoid a retry storm during outages.
                    if _provider_unavailable(error):
                        vectors = dict.fromkeys(public, error)
            for i, (table, row) in enumerate(chunk):
                yield table, row, texts[i], vectors.get(i)

    def vector_backfill_apply(
        self,
        tenant_id: str,
        branch: str = "main",
        limit: int = 100,
        *,
        actor: str = "operator",
        source: str = "vector_backfill_apply",
    ) -> dict[str, Any]:
        """Backfill a bounded batch of missing Postgres vectors with redacted output."""

        batch_limit = max(0, int(limit))
        if batch_limit <= 0:
            raise ValueError("vector backfill limit must be greater than 0")
        before = self.vector_hygiene_snapshot(tenant_id, branch=branch)
        rows = self._vector_backlog(tenant_id, branch, batch_limit, apply=True)
        provider = self.adapters.embedding
        space = embedding_space_id(provider)
        applied, failures = [], []
        for table, row, text, vector in self._backfill_inputs(rows, provider):
            row_id = row["row_id"]
            partition = row["embedding_partition"]
            if partition == "none" or isinstance(vector, Exception):
                reason = "embedding_not_allowed" if partition == "none" else type(vector).__name__
                failures.append({"table": table, "row_id": row_id, "reason": reason})
                continue
            try:
                # No tenant lock or transaction across provider I/O. Each write
                # revalidates the target and has its own rollback boundary.
                if vector is None:
                    vector = _partition_embed(provider, text, partition)
                if table == "evidence":
                    ok = self.set_evidence_embedding(
                        tenant_id, row_id, vector, branch=branch, actor=actor, source=source, space=space,
                        _expected_content=text,
                    )
                else:
                    ok = self._write_projection_embedding(ProjectionEmbedding(
                        table, tenant_id, branch, row_id, vector, actor, source, True, space,
                        format_unembedded_target("assertion", row),
                    ), backfill=True)
            except Exception as exc:
                failures.append({"table": table, "row_id": row_id, "reason": type(exc).__name__})
                continue
            applied.append({**self._backfill_sample(table, row), "applied": bool(ok)})
            if not ok:
                failures.append({"table": table, "row_id": row_id, "reason": "engine_update_failed"})

        after = self.vector_hygiene_snapshot(tenant_id, branch=branch)
        return {
            "backend": "postgres",
            "tenant_id": tenant_id,
            "branch": branch,
            "ok": not failures,
            "complete": bool(after.get("ok")),
            "limit_per_table": batch_limit,
            "applied_count": sum(item["applied"] for item in applied),
            "failed_count": len(failures),
            "failures": failures,
            "applied": applied,
            "before": before,
            "after": after,
            "redaction": {
                "raw_content_omitted": True,
                "content_hash_sha256_reported": True,
                "statement_hash_sha256_reported": True,
            },
        }

    @classmethod
    def _ensure_entity_registry_schema(cls, cur: Any) -> None:
        columns = {
            "source_evidence_cids": "BYTEA[] NOT NULL DEFAULT '{}'",
            "updated_at": "TIMESTAMPTZ NOT NULL DEFAULT now()",
        }
        unique = "entities_tenant_canonical_unique"
        installed = cls._catalog(cur, ["entities"], columns, [unique])
        for name, definition in columns.items():
            if f"entities.{name}" not in installed:
                cur.execute(f"ALTER TABLE entities ADD COLUMN IF NOT EXISTS {name} {definition}")
        if unique not in installed:
            cur.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {unique} ON entities (tenant_id, canonical)")

    # Fixed savepoint name for privilege-guarded DDL attempts. Each guarded
    # attempt is a matched SAVEPOINT ... RELEASE (or ROLLBACK TO ... + RELEASE)
    # pair, so reusing one name across the ensure step is safe and keeps a
    # caught failure from aborting the surrounding retrieval transaction.
    _ENSURE_DDL_SAVEPOINT = "mnemosyne_ensure_ddl"

    @staticmethod
    def _column_exists(cur: Any, table: str, column: str) -> bool:
        """Privilege-free probe: does ``table.column`` exist as the running
        query would resolve it? ``to_regclass`` mirrors the query's own
        search_path name resolution and returns NULL (no error) when the table
        is absent. Any role may read pg_attribute for visible relations."""
        if not hasattr(cur, "fetchone"):
            return True
        cur.execute(
            "SELECT 1 FROM pg_attribute"
            " WHERE attrelid = to_regclass(%s) AND attname = %s"
            " AND attnum > 0 AND NOT attisdropped",
            (table, column),
        )
        return cur.fetchone() is not None

    @staticmethod
    def _relation_exists(cur: Any, name: str) -> bool:
        """Resolve a table or index on the current search path without owner privileges."""
        if not hasattr(cur, "fetchone"):
            return True
        cur.execute("SELECT 1 WHERE to_regclass(%s) IS NOT NULL", (name,))
        return cur.fetchone() is not None

    @classmethod
    def _apply_optional_ddl(cls, cur: Any, statement: str, *, description: str) -> bool:
        """Run acceleration-only DDL, tolerating a least-privilege role.

        Wrapped in a SAVEPOINT so an insufficient-privilege failure rolls back
        just this statement and leaves the surrounding transaction usable for
        the subsequent query — which stays correct, only slower, without the
        object (indexes and CHECK constraints are not referenced by the query
        text). Returns True if applied, False if downgraded to a warning.
        A non-privilege error propagates unchanged (aborts the transaction).
        """
        sp = cls._ENSURE_DDL_SAVEPOINT
        cur.execute(f"SAVEPOINT {sp}")
        try:
            cur.execute(statement)
        except Exception as exc:
            if _is_insufficient_privilege(exc):
                cur.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                cur.execute(f"RELEASE SAVEPOINT {sp}")
                logger.warning(
                    "postgres_engine: connecting role lacks privilege to create %s; "
                    "the query path continues without it (degraded performance). Apply "
                    "sql/schema.sql via a privileged role to restore acceleration.",
                    description,
                )
                return False
            raise
        cur.execute(f"RELEASE SAVEPOINT {sp}")
        return True

    @classmethod
    def _ensure_required_column(
        cls,
        cur: Any,
        *,
        table: str,
        column: str,
        ddl: str,
    ) -> None:
        """Ensure a column the retrieval SQL references directly.

        Design note: unlike an index, this column is named verbatim in the
        query (e.g. ``coalesce(e.lexeme, ...)``, ``embedding <=> ...``), so
        ``coalesce`` cannot paper over its ABSENCE — a missing column is a plan
        error, not a NULL. Steady state (schema.sql / a privileged migration
        already applied) is a single catalog probe with no DDL. When the column
        is genuinely absent we try to create it; if the least-privilege role
        cannot, we RAISE a precise, actionable error rather than warn-and-limp,
        so a mis-provisioned deploy fails LOUD on the first query (pointing the
        operator at the privileged migration) instead of failing with a cryptic
        "column does not exist" mid-serve.
        """
        if cls._column_exists(cur, table, column):
            return
        sp = cls._ENSURE_DDL_SAVEPOINT
        cur.execute(f"SAVEPOINT {sp}")
        try:
            cur.execute(ddl)
        except Exception as exc:
            if _is_insufficient_privilege(exc):
                cur.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                cur.execute(f"RELEASE SAVEPOINT {sp}")
                raise RuntimeError(
                    f"Postgres column {table}.{column} is absent and the connecting role "
                    f"lacks privilege to create it (NOSUPERUSER / not table owner). Apply "
                    f"sql/schema.sql via a privileged role before serving queries: the "
                    f"retrieval path references this column directly and cannot proceed "
                    f"without it."
                ) from exc
            raise
        cur.execute(f"RELEASE SAVEPOINT {sp}")

    @staticmethod
    def _catalog(cur, tables, columns, relations, *, vector_checks=False):
        """Resolve names together on the active search path. No cache across connections or migrations."""
        sql = """
            SELECT a.attrelid::regclass::text || '.' || a.attname AS name
            FROM pg_attribute a
            WHERE a.attrelid = ANY(ARRAY(SELECT to_regclass(name) FROM unnest(%s::text[]) t(name)))
              AND a.attnum > 0 AND NOT a.attisdropped AND a.attname = ANY(%s::name[])
            UNION ALL
            SELECT name FROM unnest(%s::text[]) AS names(name) WHERE to_regclass(name) IS NOT NULL
        """
        if vector_checks:
            sql += """
                UNION ALL SELECT conname FROM pg_constraint
                WHERE (conrelid, conname) IN (
                    (to_regclass('evidence'), 'evidence_embedding_partition_check'),
                    (to_regclass('assertions'), 'assertions_embedding_partition_check'))
            """
        cur.execute(sql, (list(tables), list(columns), list(relations)))
        return {row["name"] if isinstance(row, dict) else row[0] for row in cur.fetchall()}

    @classmethod
    def _ensure_evidence_schema(cls, cur, columns, *, projections=False, vectors=False):
        # Columns referenced by SQL are required. Indexes only accelerate the same results.
        fields = list(columns)
        indexes = dict(_EVIDENCE_INDEXES[c] for c in columns if c in _EVIDENCE_INDEXES)
        objects = list(indexes)
        if projections:
            objects.extend(_PROJECTION_TABLES)
        if vectors:
            fields.extend(("embedding", "embedding_partition"))
            objects.extend(_VECTOR_INDEXES)
            objects.extend(_LEGACY_VECTOR_INDEXES)
        present = cls._catalog(cur, _VECTOR_REPAIRS if vectors else ("evidence",), fields, objects,
                               vector_checks=vectors)
        for col in columns:
            if f"evidence.{col}" not in present:
                cls._ensure_required_column(
                    cur, table="evidence", column=col,
                    ddl=f"ALTER TABLE evidence ADD COLUMN IF NOT EXISTS {col} {_EVIDENCE_COLUMNS[col]}",
                )
        for name, definition in indexes.items():
            if name not in present:
                cls._apply_optional_ddl(
                    cur, f"CREATE INDEX IF NOT EXISTS {name} ON evidence {definition}", description=f"index {name}",
                )
        return present

    @classmethod
    def _ensure_evidence_vector_schema(cls, cur: Any, *, write=False) -> None:
        columns = _DOCUMENT_COLUMNS + _ANCHOR_COLUMNS if write else ()
        present = cls._ensure_evidence_schema(cur, columns, vectors=True)
        for table, (_, repair) in _VECTOR_REPAIRS.items():
            for column, definition in (
                ("embedding", "VECTOR(1024)"),
                ("embedding_partition", "TEXT NOT NULL DEFAULT 'none'"),
            ):
                if f"{table}.{column}" not in present:
                    cls._ensure_required_column(
                        cur, table=table, column=column,
                        ddl=f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {definition}",
                    )
            check = f"{table}_embedding_partition_check"
            if check not in present:
                cls._apply_optional_ddl(
                    cur, f"ALTER TABLE {table} ADD CONSTRAINT {check}"
                    " CHECK (embedding_partition IN ('public', 'private', 'none'))",
                    description=f"constraint {check}",
                )
            cur.execute(repair)
        # These are optional. An app role can keep serving a database if its
        # owner has yet to install the latest indexes.
        for name in _LEGACY_VECTOR_INDEXES:
            if name in present:
                cls._apply_optional_ddl(cur, f"DROP INDEX IF EXISTS {name}", description=f"drop legacy index {name}")
        for name, definition in _VECTOR_INDEXES.items():
            if name not in present:
                cls._apply_optional_ddl(
                    cur, f"CREATE INDEX IF NOT EXISTS {name} ON {definition}", description=f"index {name}",
                )

    @classmethod
    def _ensure_preference_access_policy_schema(cls, cur: Any) -> None:
        if cls._column_exists(cur, "preferences", "access_policy"):
            return
        cur.execute(
            "ALTER TABLE preferences ADD COLUMN IF NOT EXISTS access_policy JSONB NOT NULL DEFAULT '{}'::jsonb"
        )

    @classmethod
    def _ensure_segment_vector_schema(cls, cur: Any) -> None:
        """Create the derived segment-vector table with its RLS and erasure trigger (schema.sql)."""
        if cls._relation_exists(cur, "evidence_segment_vectors"):
            return
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS evidence_segment_vectors (
              tenant_id UUID NOT NULL,
              branch TEXT NOT NULL,
              cid BYTEA NOT NULL,
              segment_index INTEGER NOT NULL CHECK (segment_index >= 0),
              char_start INTEGER NOT NULL CHECK (char_start >= 0),
              char_end INTEGER NOT NULL CHECK (char_end > char_start),
              embedding VECTOR(1024) NOT NULL,
              PRIMARY KEY (tenant_id, branch, cid, segment_index),
              FOREIGN KEY (tenant_id, branch, cid) REFERENCES evidence(tenant_id, branch, cid) ON DELETE CASCADE
            )
            """
        )
        enforce_runtime_tenant_policy(cur, "evidence_segment_vectors")
        cur.execute(
            """
            CREATE OR REPLACE FUNCTION mnemosyne_drop_evidence_segment_vectors()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $$
            BEGIN
              DELETE FROM evidence_segment_vectors
              WHERE tenant_id = OLD.tenant_id AND branch = OLD.branch AND cid = OLD.cid;
              RETURN NULL;
            END;
            $$
            """
        )
        cur.execute("DROP TRIGGER IF EXISTS evidence_segment_vectors_drop ON evidence")
        cur.execute(
            """
            CREATE TRIGGER evidence_segment_vectors_drop
              AFTER UPDATE OF embedding, content, erased, metadata ON evidence
              FOR EACH ROW
              WHEN (OLD.embedding IS DISTINCT FROM NEW.embedding OR OLD.content IS DISTINCT FROM NEW.content
                    OR OLD.metadata->>'embedding_space' IS DISTINCT FROM NEW.metadata->>'embedding_space' OR NEW.erased)
              EXECUTE FUNCTION mnemosyne_drop_evidence_segment_vectors()
            """
        )
        cls._apply_optional_ddl(
            cur,
            "CREATE INDEX IF NOT EXISTS evidence_segment_vectors_hnsw "
            "ON evidence_segment_vectors USING hnsw (embedding vector_cosine_ops)",
            description="index evidence_segment_vectors_hnsw (segment vector acceleration)",
        )

    @staticmethod
    def _ensure_graph_ppr_cache_schema(cur: Any) -> None:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS graph_ppr_cache (
              tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
              branch TEXT NOT NULL DEFAULT 'main',
              seed_hash TEXT NOT NULL,
              as_of_key TEXT NOT NULL,
              as_of TIMESTAMPTZ,
              relation_fingerprint TEXT NOT NULL,
              cache_depth INTEGER NOT NULL DEFAULT 0 CHECK (cache_depth >= 0),
              hits JSONB NOT NULL DEFAULT '[]'::jsonb,
              refreshed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              PRIMARY KEY (tenant_id, branch, seed_hash, as_of_key),
              FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name)
            )
            """
        )
        cur.execute(
            "ALTER TABLE graph_ppr_cache ADD COLUMN IF NOT EXISTS cache_depth INTEGER NOT NULL DEFAULT 0"
        )
        cur.execute(
            """
            DO $$
            BEGIN
              IF NOT EXISTS (
                SELECT 1
                FROM pg_constraint
                WHERE conname = 'graph_ppr_cache_cache_depth_check'
              ) THEN
                ALTER TABLE graph_ppr_cache
                  ADD CONSTRAINT graph_ppr_cache_cache_depth_check CHECK (cache_depth >= 0);
              END IF;
            END $$;
            """
        )
        enforce_runtime_tenant_policy(cur, "graph_ppr_cache")

    @classmethod
    def _ensure_isotonic_calibrators_schema(cls, cur: Any) -> None:
        if cls._relation_exists(cur, "isotonic_calibrators"):
            return
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS isotonic_calibrators (
              tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
              memory_type TEXT NOT NULL,
              knots_x DOUBLE PRECISION[] NOT NULL,
              knots_y DOUBLE PRECISION[] NOT NULL,
              updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              PRIMARY KEY (tenant_id, memory_type)
            )
            """
        )
        enforce_runtime_tenant_policy(cur, "isotonic_calibrators")
        cur.execute(
            """
            DO $$
            BEGIN
              IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mnemosyne_app') THEN
                BEGIN
                  GRANT SELECT, INSERT, UPDATE, DELETE ON isotonic_calibrators TO mnemosyne_app;
                EXCEPTION WHEN insufficient_privilege THEN NULL;
                END;
              END IF;
              IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mnemosyne_consolidator') THEN
                BEGIN
                  GRANT SELECT, INSERT, UPDATE, DELETE ON isotonic_calibrators TO mnemosyne_consolidator;
                EXCEPTION WHEN insufficient_privilege THEN NULL;
                END;
              END IF;
              IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mnemosyne_readonly') THEN
                BEGIN
                  GRANT SELECT ON isotonic_calibrators TO mnemosyne_readonly;
                EXCEPTION WHEN insufficient_privilege THEN NULL;
                END;
              END IF;
            END $$;
            """
        )

    _working_schema_ready = False

    @classmethod
    def _ensure_working_memory_schema(cls, cur: Any) -> None:
        columns = {"salience": "REAL NOT NULL DEFAULT 0.5", "access_count": "INTEGER NOT NULL DEFAULT 0",
                   "last_accessed_at": "TIMESTAMPTZ", "superseded_by": "TEXT"}
        index = "working_memory_eviction_idx"
        present = cls._catalog(cur, ("working_memory",), columns, (index,))
        for name, kind in columns.items():
            if f"working_memory.{name}" not in present:
                cls._ensure_required_column(cur, table="working_memory", column=name,
                    ddl=f"ALTER TABLE working_memory ADD COLUMN IF NOT EXISTS {name} {kind}")
        if index not in present:
            cls._apply_optional_ddl(
                cur, "CREATE INDEX IF NOT EXISTS working_memory_eviction_idx "
                "ON working_memory(tenant_id, session_id, status, salience, created_at) WHERE status = 'active'",
                description=index,
            )

    @contextmanager
    def _working_cursor(self, tenant: str, *, write: bool = False, create: bool = False):
        with self.connect() as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            # Use the same lock order as forget and source_transaction.
            if write:
                self._lock_working_tenant(cur, tenant)
            if create:
                tenant_id = self._ensure_tenant_and_branch_cursor(cur, tenant)
            else:
                tenant_id = _stable_uuid("tenant", tenant)
                self._set_tenant(cur, tenant_id)
            if not self._working_schema_ready:
                self._ensure_working_memory_schema(cur)
            yield cur, tenant_id
        # Migrations rolled back with a failed first write must be retried.
        self._working_schema_ready = True

    @staticmethod
    def _working_from_row(row: dict[str, Any]) -> WorkingMemoryItem:
        values = {name: row[name] for name in _WORKING_FIELDS if name in row}
        values.update(tenant_id=str(row.get("tenant_name") or row["tenant_id"]),
                      user_id=row["external_user_id"], session_id=row["external_session_id"],
                      evidence_ids=_bytes_list_to_cids(row.get("evidence_ids")))
        if values.get("salience") is None:
            values["salience"] = 0.5
        if values.get("access_count") is None:
            values["access_count"] = 0
        return WorkingMemoryItem(**values)

    def _working_sources(self, cur: Any, tenant: str, items: Iterable[WorkingMemoryItem]) -> WorkingSources:
        # Preserve each caller's spelling (including cidv1: prefixes) when joining back.
        ids = {cid: _cid_bytes_or_none(cid) for cid in {c for row in items for c in row.evidence_ids}}
        rows = {}
        if ids:
            cur.execute(
                f"SELECT cid, {', '.join(WORKING_SOURCE_FIELDS)}, "
                "metadata->>'_external_user_id' AS external_user_id, "
                "metadata->>'_external_session_id' AS external_session_id FROM evidence "
                "WHERE tenant_id = %s AND branch = 'main' AND cid = ANY(%s) "
                "AND EXISTS (SELECT 1 FROM tenants WHERE id = evidence.tenant_id AND name = %s)",
                (_stable_uuid("tenant", tenant), list(set(ids.values()) - {None}), tenant),
            )
            rows = {bytes(row["cid"]): row for row in cur.fetchall()}
        return WorkingSources({cid: rows[key] for cid, key in ids.items() if key in rows},
                              self.policy.max_trust_tier, "postgres")

    def _write_working(
        self, item: WorkingMemoryItem, effective_capacity: int | None, *,
        replacing: bool, supersedes_item_id: str | None, reader: WorkingReader | None,
    ) -> list[str]:
        tenant = item.tenant_id
        session = _stable_uuid("session", item.session_id)
        with self._working_cursor(tenant, write=True, create=True) as (cur, db_tenant):
            scope = (db_tenant, tenant, session, item.session_id)
            replaced = []
            if replacing:
                cur.execute("SELECT 1 FROM working_memory WHERE tenant_id = %s AND session_id = %s AND item_id = %s",
                            (db_tenant, session, item.item_id))
                if cur.fetchone() is not None:
                    raise WorkingItemExists(f"working item {item.item_id!r} already exists")
                field, value = ("kind", item.kind) if supersedes_item_id is None else ("item_id", supersedes_item_id)
                cur.execute(_WORKING_SESSION + f" AND w.{field} = %s FOR UPDATE OF w", (*scope, value))
                replaced = working_replacements(item, map(self._working_from_row, cur), supersedes_item_id)

            evicted = []
            if effective_capacity is not None and effective_capacity > 0:
                cur.execute("SELECT COUNT(*) AS count FROM working_memory WHERE tenant_id = %s "
                            "AND session_id = %s AND external_session_id = %s AND status = 'active'",
                            (db_tenant, session, item.session_id))
                deficit = cur.fetchone()["count"] + 1 - effective_capacity - len(replaced)
                if deficit > 0:
                    cur.execute(
                        _WORKING_SESSION + " AND w.kind NOT IN ('active_goal', 'active_constraint', 'current_plan') "
                        "ORDER BY w.salience, w.created_at, w.item_id LIMIT %s FOR UPDATE OF w",
                        (*scope, deficit + len(replaced)),
                    )
                    removed = {row.item_id for row in replaced}
                    evicted = [self._working_from_row(row) for row in cur if row["item_id"] not in removed][:deficit]

            sources = self._working_sources(cur, tenant, (item, *replaced, *evicted))
            superseded = sources.prepare(item, replaced, evicted, supersedes_item_id, reader)
            for batch, eviction in ((replaced, False), (evicted, True)):
                for old in batch:
                    cur.execute(
                        "UPDATE working_memory SET status = 'expired', expired_at = %s, superseded_by = %s, metadata = %s "
                        "WHERE tenant_id = %s AND session_id = %s AND item_id = %s AND status = 'active'",
                        (item.created_at, old.superseded_by, self._jsonb(old.metadata), db_tenant, session, old.item_id),
                    )
                    if cur.rowcount != 1:
                        raise RuntimeError("working-memory replacement lost its serialization claim")
                    receipt = working_receipt(old, "postgres", incoming=item, evicted=eviction)
                    if not self._audit(cur, db_tenant, **receipt):
                        raise ValueError(f"working item {old.item_id!r} has an existing audit lifecycle")

            try:
                cur.execute(_WORKING_INSERT, _working_insert_values(item, db_tenant, session, self._jsonb))
            except self._psycopg.errors.UniqueViolation as exc:
                raise WorkingItemExists(f"working item {item.item_id!r} already exists") from exc
            if not self._audit(cur, db_tenant, **working_receipt(item, "postgres", superseded=superseded)):
                raise ValueError(f"working item {item.item_id!r} has an existing audit lifecycle")
            return superseded

    def _touch_working(
        self, tenant_id, session_id, item_id, clock, salience, salience_delta, extend_ttl_seconds,
    ) -> WorkingMemoryItem | None:
        session = _stable_uuid("session", session_id)
        with self._working_cursor(tenant_id, write=True) as (cur, db_tenant):
            cur.execute(_WORKING_SESSION + " AND w.item_id = %s AND w.created_at <= %s FOR UPDATE OF w",
                        (db_tenant, tenant_id, session, session_id, item_id, clock))
            row = cur.fetchone()
            if row is None:
                return None
            item = self._working_from_row(row)
            if not working_touch(item, clock, salience, salience_delta, extend_ttl_seconds):
                return None
            sources = self._working_sources(cur, tenant_id, (item,))
            try:
                if not sources.refresh(item):
                    return None
            except (PermissionError, ValueError):
                return None
            cur.execute(
                "UPDATE working_memory SET access_count = %s, last_accessed_at = %s, salience = %s, expires_at = %s "
                "WHERE tenant_id = %s AND session_id = %s AND item_id = %s AND status = 'active'",
                (item.access_count, item.last_accessed_at, item.salience, item.expires_at, db_tenant, session, item_id),
            )
            if not self._audit(cur, db_tenant, **working_touch_receipt(item, clock, include_clock=True)):
                raise ValueError(f"working item {item_id!r} has an existing audit lifecycle")
            return item

    def _read_working(
        self, tenant_id: str, session_id: str, as_of: datetime, item_id: str | None = None,
    ) -> list[WorkingMemoryItem]:
        moment = _working_datetime(as_of, "as_of")
        with self._working_cursor(tenant_id) as (cur, db_tenant):
            query = _WORKING_SESSION + " AND w.created_at <= %s AND w.expires_at > %s"
            params = [db_tenant, tenant_id, _stable_uuid("session", session_id), session_id, moment, moment]
            if item_id is None:
                query += " ORDER BY w.created_at DESC, w.item_id ASC"
            else:
                query += " AND w.item_id = %s"
                params.append(item_id)
            cur.execute(query, params)
            rows = [self._working_from_row(row) for row in cur]
            sources = self._working_sources(cur, tenant_id, rows)
            items = []
            for item in rows:
                with suppress(PermissionError, ValueError):
                    if sources.refresh(item):
                        items.append(item)
            return items

    def get_working(
        self, tenant_id: str, session_id: str, item_id: str, *, as_of: datetime,
    ) -> WorkingMemoryItem | None:
        if item_id is None:
            return None
        items = self._read_working(tenant_id, session_id, as_of, item_id)
        return items[0] if items else None

    def list_working(self, tenant_id: str, session_id: str, *, as_of: datetime) -> list[WorkingMemoryItem]:
        return self._read_working(tenant_id, session_id, as_of)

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
        sweep = _working_datetime(expired_at, "expired_at")
        with self._working_cursor(tenant_id, write=True) as (cur, db_tenant):
            query = _WORKING_ROWS + " AND w.expires_at <= %s"
            params: list[Any] = [db_tenant, tenant_id, sweep]
            for column, value in (("external_session_id", session_id), ("external_user_id", user_id),
                                  ("agent_id", agent_id), ("task_id", task_id), ("metadata->>'branch'", branch)):
                if value is not None:
                    query += f" AND w.{column} = %s"
                    params.append(value)
            query += " ORDER BY w.expires_at, w.external_session_id, w.item_id FOR UPDATE OF w SKIP LOCKED"
            cur.execute(query, params)
            items = [self._working_from_row(row) for row in cur]
            sources = self._working_sources(cur, tenant_id, items)
            expired = [item for item in items if sources.refresh(item)]
            for item in items:
                item.status, item.expired_at = "expired", sweep
                # The receipt and detached result still use the pre-scrub projection.
                cur.execute(
                    """
                    UPDATE working_memory SET status = 'expired', expired_at = %s, content = '',
                        trust_tier = 0, capability_tags = '{}', sensitivity = 0, evidence_ids = '{}',
                        access_policy = '{}'::jsonb, metadata = '{}'::jsonb
                    WHERE tenant_id = %s AND session_id = %s AND item_id = %s AND status = 'active'
                    """,
                    (sweep, db_tenant, _stable_uuid("session", item.session_id), item.item_id),
                )
                if cur.rowcount != 1:
                    raise RuntimeError("working-memory expiry lost its serialization claim")
                if not self._audit(cur, db_tenant, **working_receipt(item, "postgres")):
                    raise ValueError(f"working item {item.item_id!r} has an existing audit lifecycle")
            return expired

    def ensure_tenant_and_branch(
        self, tenant_id: str, branch: str = "main", kind: str = "protected"
    ) -> None:
        with self.connect() as conn:
            with conn.cursor() as cur:
                self._ensure_tenant_and_branch_cursor(cur, tenant_id, branch, kind)

    @staticmethod
    def _acquire_tenant_source_write_lock(cur: Any, db_tenant_id: Any) -> None:
        """Coordinate tenant source writes against tenant-scoped mental_model_guard readers
        without blocking unrelated tenants via whole-table SHARE locks.
        """
        cur.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('mnemosyne.source_guard:' || %s::text, 0))",
            (str(db_tenant_id),),
        )

    def _ensure_tenant_and_branch_cursor(
        self, cur: Any, tenant_id: str, branch: str = "main", kind: str = "protected"
    ) -> str:
        """Hold the source guard from first tenant admission through the caller's commit."""
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        self._acquire_tenant_source_write_lock(cur, db_tenant_id)
        bind_tenant(cur, tenant_id, db_tenant_id, create=True)
        cur.execute(
            """
            INSERT INTO branches(tenant_id, name, kind)
            VALUES (%s, %s, %s)
            ON CONFLICT (tenant_id, name) DO NOTHING
            """,
            (db_tenant_id, branch, kind),
        )
        return db_tenant_id

    # (connection target, optional column set) this process's role was refused DDL for: tried and warned once.
    _optional_ddl_refused: set[tuple[str, str]] = set()

    @classmethod
    def _optional_ddl_once(cls, cur: Any, what: str, statements: tuple[tuple[str, str], ...]) -> bool:
        """Apply optional ``statements`` (DDL, description) unless this target already refused them."""
        target = getattr(getattr(getattr(cur, "connection", None), "info", None), "dsn", None)
        if (target, what) in cls._optional_ddl_refused:
            return False
        if all(cls._apply_optional_ddl(cur, ddl, description=description) for ddl, description in statements):
            return True
        if target is not None:  # the catalog probe still runs first on every call, so a later migration is seen
            cls._optional_ddl_refused.add((target, what))
        return False

    @classmethod
    def _ensure_branch_origin_schema(cls, cur: Any) -> bool:
        """Whether branch copies record their origin row (added on demand; without it merge derives md5 ids)."""
        if cls._column_exists(cur, "assertions", "branch_origin_id") and cls._column_exists(
                cur, "branches", "copy_origins_recorded"):
            return True
        if not cls._optional_ddl_once(cur, "branch_origin", (
                ("ALTER TABLE assertions ADD COLUMN IF NOT EXISTS branch_origin_id UUID",
                 "assertions.branch_origin_id column"),
                ("ALTER TABLE branches ADD COLUMN IF NOT EXISTS copy_origins_recorded BOOLEAN NOT NULL DEFAULT false",
                 "branches.copy_origins_recorded column"))):
            return False
        cls._apply_optional_ddl(
            cur, "CREATE INDEX IF NOT EXISTS assertions_branch_origin ON assertions (tenant_id, branch, "
            "branch_origin_id) WHERE branch_origin_id IS NOT NULL", description="index assertions_branch_origin")
        return True

    @classmethod
    def _ensure_relation_insert_order(cls, cur: Any) -> bool:
        """Whether relations carry ``insert_seq``, their insertion order (Local's), added on demand by a writer."""
        if cls._column_exists(cur, "relations", "insert_seq"):
            return True
        return cls._optional_ddl_once(cur, "relation_insert_seq", (
            ("ALTER TABLE relations ADD COLUMN IF NOT EXISTS insert_seq BIGINT GENERATED BY DEFAULT AS IDENTITY",
             "relations.insert_seq column"),))

    @classmethod
    def _relation_insertion_order(cls, cur: Any, *, ensure: bool = False) -> str:
        """ORDER BY terms for relations in insertion order, as Local and SQLite iterate them (one transaction's
        rows share ``recorded_at``; ``insert_seq`` orders them, ``id`` only where the column could not be added)."""
        present = cls._ensure_relation_insert_order(cur) if ensure else cls._column_exists(cur, "relations", "insert_seq")
        return "recorded_at, insert_seq, id" if present else "recorded_at, id"

    def _origin_chains(
        self, cur: Any, db_tenant_id: Any, ids: Iterable[str], has_origin: bool
    ) -> dict[str, list[str]]:
        """Each id, then the rows it was copied from, nearest first; the last is the id Local holds it under."""
        chains = {str(identifier): [str(identifier)] for identifier in ids}
        if has_origin and chains:
            cur.execute(
                "WITH RECURSIVE up(start, id, depth) AS (SELECT s, s, 0 FROM unnest(%s::uuid[]) AS s "
                "UNION ALL SELECT up.start, a.branch_origin_id, up.depth + 1 FROM up JOIN assertions a "
                "ON a.id = up.id AND a.tenant_id = %s WHERE a.branch_origin_id IS NOT NULL AND up.depth < 64) "
                "SELECT start, id FROM up WHERE depth > 0 ORDER BY start, depth",
                (sorted(chains), db_tenant_id),
            )
            for row in cur.fetchall():
                chain = chains[str(row["start"])]
                if str(row["id"]) not in chain:  # a malformed cycle ends the chain, never loops it
                    chain.append(str(row["id"]))
        return chains

    def _held_on(
        self, cur: Any, db_tenant_id: Any, branch: str, chains: dict[str, list[str]], has_origin: bool
    ) -> dict[str, str]:
        """{chain key: the row ``branch`` holds it under}, as Local holds one id on every branch: for the nearest
        link first, that row itself, else a copy recorded from it, else an older merge's clone of it."""
        links = {link for chain in chains.values() for link in chain}
        if not links:
            return {}
        clones = {link: _merge_clone_assertion_id(link, branch) for link in links}
        cur.execute(
            "SELECT id" + (", branch_origin_id" if has_origin else "")
            + " FROM assertions WHERE tenant_id = %s AND branch = %s AND (id = ANY(%s::uuid[])"
            + (" OR branch_origin_id = ANY(%s::uuid[])" if has_origin else "") + ") ORDER BY id",
            (db_tenant_id, branch, sorted({*links, *clones.values()}), *([sorted(links)] if has_origin else [])),
        )
        present: set[str] = set()
        copies: dict[str, str] = {}
        for row in cur.fetchall():
            present.add(str(row["id"]))
            if has_origin and row["branch_origin_id"] is not None:
                copies.setdefault(str(row["branch_origin_id"]), str(row["id"]))
        held: dict[str, str] = {}
        for key, chain in chains.items():
            for link in chain:
                if hit := link if link in present else copies.get(link) or (
                        clones[link] if clones[link] in present else None):
                    held[key] = hit
                    break
        return held

    def _merge_targets(
        self, cur: Any, db_tenant_id: Any, frm: str, into: str, rows: list[dict[str, Any]], has_origin: bool
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Where merge lands each ``frm`` row: ({row id: the ``into`` row Local would land it on}, {row id: the id
        Local holds the rest under, which names their new ``into`` rows}).

        Copies record their origin (``branch_origin_id``): branch()'s copies, and a row an upsert or merge made
        for another branch's id, whichever branch that was. A branch made before that is resolved once
        and recorded: md5 copy ids, then older random-id copies (inserted with the branch row, so
        ``recorded_time = created_at``) matched one-to-one on the content branch() copied verbatim.
        """
        if not rows:
            return {}, {}
        origins = {str(row["id"]): str(row["branch_origin_id"]) for row in rows if row.get("branch_origin_id")}
        cur.execute(
            "SELECT created_at" + (", copy_origins_recorded" if has_origin else "")
            + " FROM branches WHERE tenant_id = %s AND name = %s AND from_branch = %s",
            (db_tenant_id, frm, into),
        )
        branch_row = cur.fetchone()
        if branch_row is not None and not (has_origin and branch_row["copy_origins_recorded"]):
            found: dict[str, str] = {}
            if unresolved := [row["id"] for row in rows if str(row["id"]) not in origins]:
                cur.execute(
                    f"SELECT {_BRANCH_COPY_ID_SQL} AS copy_id, id FROM assertions "
                    f"WHERE tenant_id = %s AND branch = %s AND {_BRANCH_COPY_ID_SQL} = ANY(%s)",
                    (frm, db_tenant_id, into, frm, unresolved),
                )
                found = {str(row["copy_id"]): str(row["id"]) for row in cur.fetchall()}
            legacy = [row for row in rows if str(row["id"]) not in origins and str(row["id"]) not in found
                      and row.get("recorded_time") == branch_row["created_at"]]
            if legacy:
                cur.execute(
                    "SELECT id, user_id, subject, predicate, object, scope, valid_from FROM assertions "
                    "WHERE tenant_id = %s AND branch = %s AND recorded_time <= %s AND subject = ANY(%s)",
                    (db_tenant_id, into, branch_row["created_at"], sorted({row["subject"] for row in legacy})),
                )
                found.update(_match_legacy_copies(legacy, cur.fetchall(), taken={*origins.values(), *found.values()}))
            origins.update(found)
            if has_origin:
                cur.execute(
                    "UPDATE assertions a SET branch_origin_id = m.origin FROM unnest(%s::uuid[], %s::uuid[]) "
                    "AS m(id, origin) WHERE a.tenant_id = %s AND a.branch = %s AND a.id = m.id",
                    (list(found), list(found.values()), db_tenant_id, frm),
                )
                cur.execute(
                    "UPDATE branches SET copy_origins_recorded = true WHERE tenant_id = %s AND name = %s",
                    (db_tenant_id, frm),
                )
        above = self._origin_chains(cur, db_tenant_id, set(origins.values()), has_origin)
        chains = {str(row["id"]): [str(row["id"]), *above.get(origins.get(str(row["id"]), ""), [])] for row in rows}
        # A copy an older merge already cloned keeps its clone (its own id is the chain's first link).
        held = self._held_on(cur, db_tenant_id, into, chains, has_origin)
        return held, {key: chain[-1] for key, chain in chains.items() if key not in held}

    def _own_branch_assertion_id(
        self, cur: Any, db_tenant_id: Any, stored: dict[str, Any], branch: str
    ) -> tuple[str, str]:
        """The id ``branch`` holds another branch's row under (its copy of it, else a new one, never that row),
        and the id Local holds both under, which a new row records as its origin."""
        if str(stored["tenant_id"]) != str(db_tenant_id):
            raise ValueError(f"assertion id {stored['id']} belongs to another tenant")
        origin = str(stored["id"])
        has_origin = self._ensure_branch_origin_schema(cur)
        chain = self._origin_chains(cur, db_tenant_id, [origin], has_origin)[origin]
        own = self._held_on(cur, db_tenant_id, branch, {origin: chain}, has_origin).get(origin)
        # Local holds the id on every branch; Postgres names this branch's row as branch() names a copy.
        return own or _branch_copy_id(chain[-1], branch), chain[-1]

    def get_document_record(
        self,
        tenant_id: str,
        owner_id: str,
        document_id: str,
        branch: str = "main",
    ) -> dict[str, Any] | None:
        with self._source_operation(tenant_id, branch):
            document_key(tenant_id, owner_id, document_id, branch)
            with self._source_connection(tenant_id, branch, read=True) as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                    db_tenant_id = bind_tenant(cur, tenant_id)
                    cur.execute(
                        "SELECT record FROM documents WHERE tenant_id = %s AND branch = %s "
                        "AND owner_id = %s AND document_id = %s",
                        (
                            db_tenant_id,
                            branch,
                            owner_id,
                            document_id,
                        ),
                    )
                    row = cur.fetchone()
            return copy.deepcopy(row["record"]) if row else None

    def list_document_records(
        self, tenant_id: str, branch: str = "main"
    ) -> list[dict[str, Any]]:
        with self._source_operation(tenant_id, branch):
            document_key(tenant_id, "internal", "list", branch)
            with self._source_connection(tenant_id, branch, read=True) as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                    db_tenant_id = bind_tenant(cur, tenant_id)
                    return self._document_records(
                        cur, db_tenant_id, branch
                    )

    @staticmethod
    def _document_records(
        cur: Any, db_tenant_id: Any, branch: str
    ) -> list[dict[str, Any]]:
        cur.execute(
            "SELECT record FROM documents WHERE tenant_id = %s AND branch = %s "
            "ORDER BY owner_id, document_id",
            (db_tenant_id, branch),
        )
        return [
            copy.deepcopy(row["record"] if isinstance(row, dict) else row[0])
            for row in cur.fetchall()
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
            document_key(tenant_id, owner_id, document_id, branch)
            state = self._source_transaction_state()
            if state is None:
                raise RuntimeError("document saves require source_transaction")
            db_tenant_id = _stable_uuid("tenant", tenant_id)
            with self._source_connection(tenant_id, branch) as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                    self._ensure_evidence_schema(cur, _DOCUMENT_COLUMNS)
                    cur.execute(
                        "SELECT record FROM documents WHERE tenant_id = %s AND branch = %s "
                        "AND owner_id = %s AND document_id = %s FOR UPDATE",
                        (db_tenant_id, branch, owner_id, document_id),
                    )
                    row = cur.fetchone()
                    current = copy.deepcopy(row["record"]) if row else None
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
                        self._document_records(cur, db_tenant_id, branch),
                    )
                    self._ensure_tenant_and_branch_cursor(
                        cur, tenant_id, branch, "protected"
                    )
                    if removed:
                        cur.execute(
                            "UPDATE evidence SET retired_at = %s WHERE tenant_id = %s AND branch = %s "
                            "AND user_id = %s AND cid = ANY(%s) AND erased = false AND retired_at IS NULL",
                            (
                                saved["updated_at"],
                                db_tenant_id,
                                branch,
                                _stable_uuid("user", owner_id),
                                _cid_list_to_bytes(removed),
                            ),
                        )
                        if cur.rowcount != len(removed):
                            raise DocumentConflict(
                                "document source changed during retirement"
                            )
                    if current is None:
                        cur.execute(
                            "INSERT INTO documents(tenant_id, branch, owner_id, document_id, revision, record) "
                            "VALUES (%s, %s, %s, %s, %s, %s) "
                            "ON CONFLICT (tenant_id, branch, owner_id, document_id) DO NOTHING RETURNING revision",
                            (
                                db_tenant_id,
                                branch,
                                owner_id,
                                document_id,
                                saved["revision"],
                                self._jsonb(saved),
                            ),
                        )
                    else:
                        cur.execute(
                            "UPDATE documents SET revision = %s, record = %s WHERE tenant_id = %s AND branch = %s "
                            "AND owner_id = %s AND document_id = %s AND revision = %s RETURNING revision",
                            (
                                saved["revision"],
                                self._jsonb(saved),
                                db_tenant_id,
                                branch,
                                owner_id,
                                document_id,
                                expected_revision,
                            ),
                        )
                    if cur.fetchone() is None:
                        raise DocumentConflict("document revision conflict")
                    self._scrub_knowledge(cur, db_tenant_id, branch, set(removed), models=True)
                    cur.execute(
                        "UPDATE graph_ppr_cache SET relation_fingerprint = '', hits = '[]'::jsonb "
                        "WHERE tenant_id = %s AND branch = %s",
                        (db_tenant_id, branch),
                    )
                    self._audit(
                        cur,
                        db_tenant_id,
                        owner_id,
                        "save_document",
                        document_id,
                        {
                            "branch": branch,
                            "revision": saved["revision"],
                            "deleted": saved["deleted"],
                            "segment_count": len(saved["segments"]),
                        },
                        source="document",
                    )
                    state["invalidate_passages"] = True
            return copy.deepcopy(saved)

    def _scrub_document_records(
        self, cur: Any, db_tenant_id: Any, branch: str, erased_cids: set[str]
    ) -> None:
        for record in self._document_records(cur, db_tenant_id, branch):
            scrubbed = scrub_document_record(record, erased_cids)
            if scrubbed is not None:
                cur.execute(
                    "UPDATE documents SET revision = %s, record = %s WHERE tenant_id = %s AND branch = %s "
                    "AND owner_id = %s AND document_id = %s",
                    (
                        scrubbed["revision"],
                        self._jsonb(scrubbed),
                        db_tenant_id,
                        branch,
                        record["owner_id"],
                        record["document_id"],
                    ),
                )

    def _copy_document_records(
        self, cur: Any, db_tenant_id: Any, frm: str, into: str
    ) -> None:
        for record in self._document_records(cur, db_tenant_id, frm):
            copied = {**record, "branch": into}
            cur.execute(
                "INSERT INTO documents(tenant_id, branch, owner_id, document_id, revision, record) "
                "VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, branch, owner_id, document_id) DO NOTHING",
                (
                    db_tenant_id,
                    into,
                    copied["owner_id"],
                    copied["document_id"],
                    copied["revision"],
                    self._jsonb(copied),
                ),
            )

    def _check_document_merge(
        self, cur: Any, db_tenant_id: Any, frm: str, into: str
    ) -> None:
        target = {
            (row["owner_id"], row["document_id"]): row
            for row in self._document_records(cur, db_tenant_id, into)
        }
        for source in self._document_records(cur, db_tenant_id, frm):
            existing = target.get((source["owner_id"], source["document_id"]))
            if existing is not None and not document_records_equivalent(
                source, existing
            ):
                raise DocumentConflict("divergent document records cannot be merged")
            # An unrelated target tombstone or retirement must never become
            # the live source of an imported manifest merely because CIDs match.
            for retired, entries in (
                (False, source["segments"]),
                (True, source["retired_segments"]),
            ):
                for segment in entries:
                    cur.execute(
                        "SELECT user_id, document_segment_id, erased, retired_at FROM evidence "
                        "WHERE tenant_id = %s AND branch = %s AND cid = %s",
                        (db_tenant_id, into, _cid_to_bytes(segment["cid"])),
                    )
                    row = cur.fetchone()
                    if row is not None and (
                        str(row["user_id"])
                        != str(_stable_uuid("user", source["owner_id"]))
                        or row["document_segment_id"] != segment["segment_id"]
                        or row["erased"]
                        or (row["retired_at"] is not None) != retired
                    ):
                        raise DocumentConflict(
                            "target evidence conflicts with document custody"
                        )

    def _admit_evidence(self, ev: Evidence, branch: str, fresh_capture: bool) -> tuple[str, bool]:
        with self._source_operation(ev.tenant_id, branch):
            result = self._append_evidence(ev, branch, fresh_capture)
        done_key = (self.dsn, ev.tenant_id)
        if done_key not in _ANCHOR_BACKFILLED and self._source_transaction_state() is None:
            # Once per tenant and process (not per engine: stateless MCP builds one per call).
            try:
                self.backfill_temporal_anchors(ev.tenant_id)
                _ANCHOR_BACKFILLED.add(done_key)
            except Exception:  # the write already committed; maintenance retries
                logger.warning("postgres_engine: temporal anchor backfill failed", exc_info=True)
        return result

    def _append_evidence(self, ev: Evidence, branch: str, fresh_capture: bool) -> tuple[str, bool]:
        if ev.retired_at is not None:
            raise ValueError("append_evidence cannot set retired_at")
        access_policy = validate_access_policy(
            ev.access_policy, tenant_id=ev.tenant_id, location="evidence.access_policy"
        )
        db_user_id = _stable_uuid("user", ev.user_id)
        db_session_id = (
            _stable_uuid("session", ev.session_id) if ev.session_id else None
        )
        metadata = {
            **ev.metadata,
            "_external_tenant_id": ev.tenant_id,
            "_external_user_id": ev.user_id,
        }
        reality_class = self._classify_evidence_reality(ev)
        metadata.setdefault("reality_class", reality_class)
        if ev.session_id:
            metadata["_external_session_id"] = ev.session_id
        cid = ev.computed_cid()
        cid_bytes = _cid_to_bytes(cid)
        with self._source_connection(ev.tenant_id, branch) as conn:
            with conn.cursor() as cur:
                # The outer source transaction binds one tenant/branch and
                # holds its guard through commit. Keep replay checks per row.
                state = self._source_transaction_state()
                if state is not None and "append_tenant" in state:
                    db_tenant_id = state["append_tenant"]
                else:
                    db_tenant_id = self._ensure_tenant_and_branch_cursor(cur, ev.tenant_id, branch)
                    self._ensure_evidence_vector_schema(cur, write=True)
                    if state is not None:
                        state["append_tenant"] = db_tenant_id
                # A fresh user statement (see MemoryEngine.append_evidence) is fenced only by a tombstone at its own cid.
                replay_cid = None if fresh_capture else self._erased_replay_cid(
                    cur,
                    external_tenant_id=ev.tenant_id,
                    tenant_id=db_tenant_id,
                    branch=branch,
                    content=ev.content,
                    source_type=ev.source_type,
                    content_pointer=ev.content_pointer,
                    modality=ev.modality,
                    user_id=ev.user_id,
                    document_segment_id=ev.document_segment_id,
                )
                if replay_cid is not None:
                    cid = replay_cid
                    cid_bytes = _cid_to_bytes(cid)
                def audit(op, diff):
                    self._audit(cur, db_tenant_id, ev.actor, op, cid, diff, source=ev.source_type,
                                trust_tier=ev.trust_tier, capability_tags=ev.capability_tags)

                cur.execute(
                    "SELECT erased FROM evidence WHERE tenant_id = %s AND branch = %s AND cid = %s",
                    (db_tenant_id, branch, cid_bytes),
                )
                existing = cur.fetchone()
                if existing is not None:
                    # A replay may be erased. Do not send its body to any embedding provider.
                    audit("append_evidence.blocked_erased_replay" if existing[0] else "append_evidence.noop_dedup",
                          self._append_diff(ev, branch, erased=existing[0]))
                    return cid, False
                budget_report = self._generation_budget(ev, branch, reality_class, cur, tenant_id=db_tenant_id)
                if budget_report is not None:
                    if not budget_report["allowed"]:
                        audit("append_evidence.self_generation_budget_deferred",
                              self._deferred_generation_diff(ev, branch, reality_class, budget_report))
                        return cid, False
                    self._record_generation_budget(metadata, budget_report, ev, cid)
                embedding_partition = self._source_partition_pg(cur, db_tenant_id, branch, row=ev)
                metadata["embedding_partition"] = embedding_partition
                if embedding_partition == "none":
                    embedding = None
                elif ev.embedding is not None:
                    metadata["_mnemosyne_embedding_explicit"] = True
                    embedding = _vector_literal(ev.embedding)
                elif embedding_partition == "public":
                    if (
                        self._source_transaction_state() is not None
                        and ev.content
                        and type(self.adapters.embedding)
                        is not HashingEmbeddingProvider
                    ):
                        raise ValueError(
                            "source_transaction requires a supplied embedding or local "
                            "HashingEmbeddingProvider; prepare provider output before entering"
                        )
                    embedding = (
                        _vector_literal(self.adapters.embedding.embed(ev.content))
                        if ev.content
                        else None
                    )
                    if embedding is not None:
                        # Like the generated vector itself, its stamp is storage state.
                        metadata["_mnemosyne_embedding_explicit"] = False
                        metadata["embedding_space"] = embedding_space_id(self.adapters.embedding)
                else:
                    embedding = None
                temporal_anchor_text = None if ev.erased or ev.source_type in OPERATIONAL_SOURCE_TYPES else (
                    _temporal_anchor_text(ev.content, ev.created_at, ev.actor, ev.metadata)
                )
                cur.execute(
                    """
                    INSERT INTO evidence (
                      cid, branch, tenant_id, user_id, session_id, actor, source_type,
                      source_identity, document_segment_id, content, content_pointer, modality, metadata,
                      trust_tier, capability_tags, sensitivity, signed_provenance,
                      access_policy, embedding, embedding_partition, temporal_lexeme, anchor_version, erased, created_at
                    )
                    VALUES (
                      %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::vector, %s,
                      to_tsvector('english', NULLIF(%s, '')), %s, false, %s
                    )
                    ON CONFLICT (tenant_id, branch, cid) DO NOTHING
                    """,
                    (
                        cid_bytes,
                        branch,
                        db_tenant_id,
                        db_user_id,
                        db_session_id,
                        ev.actor,
                        ev.source_type,
                        ev.source_identity,
                        ev.document_segment_id,
                        ev.content,
                        ev.content_pointer,
                        ev.modality,
                        self._jsonb(metadata),
                        ev.trust_tier,
                        ev.capability_tags,
                        ev.sensitivity,
                        self._jsonb(ev.signed_provenance)
                        if ev.signed_provenance
                        else None,
                        self._jsonb(access_policy),
                        embedding,
                        embedding_partition,
                        temporal_anchor_text,
                        TEMPORAL_ANCHOR_VERSION,
                        ev.created_at,
                    ),
                )
                inserted = cur.rowcount == 1
                audit("append_evidence" if inserted else "append_evidence.noop_dedup", self._append_diff(ev, branch))
        return cid, inserted

    @staticmethod
    def _erased_on(cur: Any, db_tenant_id: UUID, branch: str, cids: Sequence[str]) -> set[str]:
        """The cids in ``cids`` whose evidence on ``branch`` is a tombstone."""
        if not cids:
            return set()
        keys = {cid: _cid_to_bytes(cid) for cid in cids}
        cur.execute(
            "SELECT cid FROM evidence WHERE tenant_id = %s AND branch = %s AND erased AND cid = ANY(%s)",
            (db_tenant_id, branch, list(keys.values())),
        )
        erased = {bytes(row["cid"] if isinstance(row, Mapping) else row[0]) for row in cur.fetchall()}
        return {cid for cid, key in keys.items() if key in erased}

    def backfill_temporal_anchors(
        self, tenant_id: str, *, budget_s: float = 0.5, batch: int = 500
    ) -> int:
        """Re-derive ``temporal_lexeme`` of rows an older resolver wrote; returns rows stamped.

        Freshness is per row (``anchor_version``), as on SQLite: rows a newer
        release stamped are never touched, each batch commits on its own, and
        busy rows are skipped so a concurrent forget always wins.
        """
        if self._source_transaction_state() is not None:
            return 0
        version = TEMPORAL_ANCHOR_VERSION
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        deadline = time.monotonic() + budget_s
        stamped = 0
        while True:
            try:
                with self.connect() as conn:
                    with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                        bind_tenant(cur, tenant_id, db_tenant_id)
                        self._ensure_evidence_schema(cur, _ANCHOR_COLUMNS)
                        # A source-change trigger from before anchor_version would log every
                        # stamped row as a source change; wait for sql/schema.sql instead.
                        cur.execute(
                            "SELECT count(*) AS stale FROM pg_proc WHERE proname = 'mnemosyne_record_source_change' "
                            "AND position('anchor_version' in prosrc) = 0"
                        )
                        if cur.fetchone()["stale"]:
                            return stamped
                        # Resolve the original writing day, even on a later import.
                        # Keep the source stable through the update and leave busy rows for the next pass.
                        cur.execute(
                            f"""SELECT cid, branch, created_at, actor,
                              CASE WHEN NOT erased AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL}
                                   THEN content END AS content,
                              jsonb_build_object('source_timezone', metadata->'source_timezone',
                                                 'mentioned_at', metadata->'mentioned_at') AS metadata
                            FROM evidence WHERE tenant_id = %s AND anchor_version < %s
                            LIMIT %s FOR UPDATE SKIP LOCKED""",
                            (db_tenant_id, version, batch),
                        )
                        rows = cur.fetchall()
                        if not rows:
                            return stamped
                        anchors = [
                            _temporal_anchor_text(row["content"], row["created_at"], row["actor"] or "user", row["metadata"])
                            for row in rows
                        ]
                        cur.execute(
                            """UPDATE evidence e SET anchor_version = %s,
                               temporal_lexeme = CASE WHEN NOT e.erased THEN to_tsvector('english', d.dates) END
                               FROM unnest(%s::text[], %s::bytea[], %s::text[]) AS d(branch, cid, dates)
                               WHERE e.tenant_id = %s AND e.anchor_version < %s
                               AND e.branch = d.branch AND e.cid = d.cid""",
                            (version, [row["branch"] for row in rows], [row["cid"] for row in rows],
                             anchors, db_tenant_id, version),
                        )
                        count = cur.rowcount
            except Exception as exc:
                # A read-only role keeps serving; a writer's next maintenance tick resumes.
                if _is_insufficient_privilege(exc) or getattr(exc, "sqlstate", None) == "25006":
                    return stamped
                raise
            stamped += count
            if len(rows) < batch or time.monotonic() >= deadline:
                return stamped

    def _erased_replay_cid(
        self,
        cur: Any,
        *,
        external_tenant_id: str,
        tenant_id: UUID,
        branch: str,
        content: str,
        source_type: str,
        content_pointer: str | None,
        modality: str,
        user_id: str | None = None,
        document_segment_id: str | None = None,
    ) -> str | None:
        cur.execute(
            f"""
            SELECT cid, sensitivity, metadata, document_segment_id
            FROM evidence
            WHERE tenant_id = %s
              AND branch = %s
              AND erased = true
              AND source_type = %s
              AND left(coalesce(document_segment_id, ''), {REPLAY_PREFIX}) IN ('', %s)
              AND content_pointer IS NOT DISTINCT FROM %s
              AND modality = %s
            """,
            (tenant_id, branch, source_type, (document_segment_id or "")[:REPLAY_PREFIX], content_pointer, modality),
        )
        return erased_replay_cid(
            ((_bytes_to_cid(cid), (metadata or {}).get("_external_user_id"), sensitivity, segment)
             for cid, sensitivity, metadata, segment in cur.fetchall()),
            content=content, tenant_id=external_tenant_id, source_type=source_type,
            content_pointer=content_pointer, modality=modality, user_id=user_id,
            document_segment_id=document_segment_id,
        )

    def _self_generation_budget_usage(self, cur, *, tenant_id: UUID, branch: str, incoming=()):
        def rows():
            with cur.connection.cursor(name="mnemosyne_generation_window") as stream:
                stream.itersize = 32
                stream.execute(
                    "SELECT actor, source_type, trust_tier, metadata, octet_length(content) "
                    "FROM evidence WHERE tenant_id = %s AND branch = %s AND erased = false "
                    "ORDER BY created_at DESC, cid", (tenant_id, branch),
                )
                yield from stream

        sources = AssertionSources(cur, tenant_id, branch, postgres=True)
        return self._generation_window(rows, sources.grounded, incoming)

    def _active_mental_model_connection(self, tenant_id: str) -> Any:
        context = getattr(self, "_mental_model_guard_context", None)
        state = getattr(context, "state", None)
        if state is None:
            return None
        if state[0] != tenant_id:
            raise ValueError("mental model guard tenant scope mismatch")
        return state[1]

    def _mental_model_marker(self, tenant_id: str, branch: str) -> list:
        with self._mental_model_connection(tenant_id) as conn, conn.cursor() as cur:
            db_tenant = bind_tenant(cur, tenant_id)
            cur.execute("SELECT model_id, version, xmin::text FROM mental_models "
                        "WHERE tenant_id = %s AND branch = %s ORDER BY model_id", (db_tenant, branch))
            return cur.fetchall()

    def mental_model_source_revision(self, tenant_id: str) -> int | None:
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor() as cur:
                db_tenant = bind_tenant(cur, tenant_id)
                # Old deployments remain usable through the uncached snapshot
                # path until the operator applies the additive schema migration.
                # Probe catalogs without issuing DDL or aborting a read lease.
                cur.execute(f"""
                    SELECT to_regclass('memory_source_revisions'), to_regclass('memory_source_changes'),
                           {_source_triggers('evidence', 'assertions', 'relations', 'preferences')}
                """)
                availability = cur.fetchone()
                if not availability[0] or not availability[1] or availability[2] != 4:
                    return None
                cur.execute("SELECT revision FROM memory_source_revisions WHERE tenant_id = %s", (db_tenant,))
                row = cur.fetchone()
                return int(row[0]) if row else 0

    def list_branches(self, tenant_id: str) -> list[str]:
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor() as cur:
                tenant = bind_tenant(cur, tenant_id)
                cur.execute("SELECT name FROM branches WHERE tenant_id = %s ORDER BY name", (tenant,))
                return [row[0] for row in cur.fetchall()]

    def _gate_branches(self, tenant_id, name):
        with self._tenant_cursor(tenant_id) as (cur, tenant):
            query = "SELECT name, kind, created_at FROM branches WHERE tenant_id=%s"
            if name is not None:
                query += " AND name=%s"
            cur.execute(query, (tenant,) if name is None else (tenant, name))
            return {key: {"kind": kind, "created_at": at} for key, kind, at in cur.fetchall()}

    def mental_model_source_changes(self, tenant_id: str, branch: str, after: int) -> list[tuple[str, str, str]]:
        if type(after) is not int or after < 0:
            raise ValueError("source revision must be a nonnegative integer")
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor() as cur:
                db_tenant = bind_tenant(cur, tenant_id)
                cur.execute("SELECT revision FROM memory_source_revisions WHERE tenant_id = %s", (db_tenant,))
                head = cur.fetchone()
                current = int(head[0]) if head else 0
                return read_source_changes(cur, db_tenant, branch, after, current, postgres=True)

    def prune_source_changes(self, tenant_id: str, keep: int = 4096) -> int:
        """Drop change rows older than the newest ``keep`` revisions; no reader looks further back."""
        with self.connect() as conn:
            with conn.cursor() as cur:
                db_tenant = bind_tenant(cur, tenant_id)
                cur.execute(
                    "DELETE FROM memory_source_changes WHERE tenant_id = %s AND revision < "
                    "(SELECT revision - %s FROM memory_source_revisions WHERE tenant_id = %s)",
                    (db_tenant, keep, db_tenant),
                )
                return int(cur.rowcount or 0)

    @contextmanager
    def _mental_model_connection(self, tenant_id: str):
        """Reuse only an explicitly pinned publication transaction."""
        pinned = self._active_mental_model_connection(tenant_id)
        if pinned is not None:
            yield pinned
        else:
            with self.connect() as conn:
                yield conn

    @contextmanager
    def mental_model_guard(self, tenant_id: str):
        """Atomically validate sources and publish a saved model.

        Acquires a tenant-scoped shared advisory lock
        (``mnemosyne.source_guard:<db_tenant_id>``) plus a row-level
        ``SELECT id FROM tenants WHERE id = %s FOR SHARE`` fence. This blocks
        concurrent source writes, corrections, policy changes, and deletions
        for the guarded tenant (including writes by other processes) without
        taking whole-table ``SHARE`` locks across other tenants. Source locks
        and the pinned connection live until the outer lease commits or rolls
        back; nested reads must not end that lease.
        """
        source_state = self._source_transaction_state()
        if source_state is not None:
            source_state["failed"] = True
            raise RuntimeError("mental model guard cannot join a source transaction")
        model_key(tenant_id, "guard", "main")
        pinned = self._active_mental_model_connection(tenant_id)
        if pinned is not None:
            yield
            return
        with self.connect() as conn:
            # This guard owns the new lease. In the non-pooled path the
            # safe-role probe may have opened a read transaction already.
            conn.rollback()
            with conn.cursor() as cur:
                # A deployment may default to repeatable read. After waiting
                # for writers, validation must observe their committed state,
                # not the snapshot created by the tenant-binding SELECT.
                db_guard_tenant = _stable_uuid("tenant", tenant_id)
                cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                cur.execute("SET LOCAL lock_timeout = '5s'")
                bind_tenant(cur, tenant_id, db_guard_tenant)
                # Tenant-scoped shared advisory lock + row-level tenant SHARE lock:
                # blocks concurrent source writes/erasure/privacy backfill in THIS tenant
                # while leaving all other tenants 100% unblocked (no whole-table SHARE lock).
                cur.execute(
                    "SELECT pg_advisory_xact_lock_shared(hashtextextended('mnemosyne.source_guard:' || %s::text, 0))",
                    (str(db_guard_tenant),),
                )
                cur.execute(
                    "SELECT id FROM tenants WHERE id = %s FOR SHARE",
                    (db_guard_tenant,),
                )
            self._mental_model_guard_context.state = (tenant_id, conn)
            try:
                yield
            finally:
                del self._mental_model_guard_context.state

    def get_mental_model_record(
        self, tenant_id: str, model_id: str, branch: str = "main"
    ) -> dict[str, Any] | None:
        model_key(tenant_id, model_id, branch)
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                db_tenant_id = bind_tenant(cur, tenant_id)
                cur.execute(
                    "SELECT record FROM mental_models WHERE tenant_id = %s AND branch = %s AND model_id = %s",
                    (db_tenant_id, branch, model_id),
                )
                row = cur.fetchone()
        return copy_model_json(row["record"]) if row is not None else None

    def list_mental_model_records(
        self, tenant_id: str, branch: str = "main", *, owner_id: str | None = None
    ) -> list[dict[str, Any]]:
        model_key(tenant_id, "list", branch)
        sql = "SELECT record FROM mental_models WHERE tenant_id = %s AND branch = %s"
        with self._mental_model_connection(tenant_id) as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            args = [bind_tenant(cur, tenant_id), branch]
            if owner_id is not None:
                # Older schemas can still read without requesting DDL privileges.
                owner = "model_owner" if self._column_exists(cur, "mental_models", "model_owner") else "record->>'owner_id'"
                sql += f" AND {owner} = %s"
                args.append(owner_id)
            cur.execute(sql + " ORDER BY model_id", args)
            return [copy_model_json(row["record"]) for row in cur]

    def save_mental_model_record(
        self,
        tenant_id: str,
        model_id: str,
        record: dict[str, Any],
        *,
        branch: str = "main",
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        record = validate_model_record(tenant_id, model_id, record, branch)
        validate_model_version(expected_version, allow_create=True)
        pinned = self._active_mental_model_connection(tenant_id)
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                db_tenant_id = (self._ensure_tenant_and_branch_cursor(cur, tenant_id) if pinned is None
                                else bind_tenant(cur, tenant_id))
                cur.execute(
                    "SELECT record FROM mental_models WHERE tenant_id = %s AND branch = %s AND model_id = %s FOR UPDATE",
                    (db_tenant_id, branch, model_id),
                )
                row = cur.fetchone()
                current = row["record"] if row is not None else None
                saved = record
                saved["version"] = next_model_version(saved, current, expected_version)
                saved = scrub_erased_model(saved, self._erased_on(cur, db_tenant_id, branch, cited_model_cids(saved)))
                if current is None:
                    cur.execute(
                        "INSERT INTO mental_models(tenant_id, branch, model_id, version, record) VALUES (%s, %s, %s, %s, %s) "
                        "ON CONFLICT (tenant_id, branch, model_id) DO NOTHING RETURNING version",
                        (
                            db_tenant_id,
                            branch,
                            model_id,
                            saved["version"],
                            self._jsonb(saved),
                        ),
                    )
                else:
                    cur.execute(
                        "UPDATE mental_models SET version = %s, record = %s "
                        "WHERE tenant_id = %s AND branch = %s AND model_id = %s AND version = %s RETURNING version",
                        (
                            saved["version"],
                            self._jsonb(saved),
                            db_tenant_id,
                            branch,
                            model_id,
                            expected_version,
                        ),
                    )
                if cur.fetchone() is None:
                    raise MentalModelConflict("mental model version conflict")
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
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                db_tenant_id = bind_tenant(cur, tenant_id)
                cur.execute(
                    "SELECT version FROM mental_models WHERE tenant_id = %s AND branch = %s AND model_id = %s FOR UPDATE",
                    (db_tenant_id, branch, model_id),
                )
                row = cur.fetchone()
                if row is None:
                    return False
                if row["version"] != expected_version:
                    raise MentalModelConflict("mental model version conflict")
                cur.execute(
                    "DELETE FROM mental_models WHERE tenant_id = %s AND branch = %s AND model_id = %s",
                    (db_tenant_id, branch, model_id),
                )
        return True

    def get_evidence_for_read(
        self,
        tenant_id: str,
        cid: str,
        branch: str = "main",
        *,
        access_context: Mapping[str, Any] | None = None,
    ) -> Evidence | None:
        return read_evidence_for_context(
            self, tenant_id, cid, branch, access_context=access_context
        )

    def get_evidence(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> Evidence | None:
        return self._evidence_page(tenant_id, branch, (cid,), vectors=True)[0]

    _get_evidence_orig = get_evidence

    def _evidence_page(self, tenant_id, branch, cids, *, vectors):
        """Preserve input order and CID spelling. Lock every source in a write transaction."""
        fields = "e.*" if vectors else TEXT_EVIDENCE_FIELDS + ", e.created_at"
        with self._source_operation(tenant_id, branch):
            keys = [_cid_bytes_or_none(cid) for cid in cids]
            if not any(keys):
                return [None] * len(keys)
            single = len(keys) == 1
            if not single and len(set(keys)) != len(keys):
                # A repeated CID must yield independent metadata and embeddings.
                return [self.get_evidence(tenant_id, cid, branch) for cid in cids]
            tenant = _stable_uuid("tenant", tenant_id)
            with self._source_connection(tenant_id, branch, read=True) as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                    bind_tenant(cur, tenant_id, tenant)
                    cur.execute(
                        f"""
                        SELECT {fields}, t.name AS tenant_name
                        FROM evidence e JOIN tenants t ON t.id = e.tenant_id
                        WHERE e.tenant_id = %s AND e.branch = %s AND e.erased = false
                          AND e.cid {"= %s" if single else "= ANY(%s::bytea[])"}
                        {"FOR SHARE OF e" if self._source_transaction_state() is not None else ""}
                        """,
                        (tenant, branch, keys[0] if single else keys),
                    )
                    if single:
                        row = cur.fetchone()
                        return [_row_to_evidence(row, cids[0]) if row else None]
                    rows = {bytes(row["cid"]): row for row in cur}
            return [_row_to_evidence(rows[k], cid) if k in rows else None for k, cid in zip(keys, cids)]

    def evidence_metadata_values(
        self, tenant_id: str, user_id: str, fields: Sequence[str], branch: str = "main"
    ) -> set[str]:
        """Values of metadata ``fields`` (list items flattened) over a user's unerased rows, retired included."""
        if not fields:
            return set()
        with self._source_operation(tenant_id, branch):
            with self._source_connection(tenant_id, branch, read=True) as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                    db_tenant_id = bind_tenant(cur, tenant_id)
                    cur.execute(
                        "SELECT metadata FROM evidence WHERE tenant_id = %s AND branch = %s "
                        "AND erased = false AND user_id = %s AND (metadata->>'_external_user_id' = %s) IS NOT FALSE "
                        "AND metadata ?| %s",
                        (db_tenant_id, branch, _stable_uuid("user", user_id), user_id, list(fields)),
                    )
                    return metadata_field_values((_evidence_metadata(row["metadata"]) for row in cur), fields)

    def _evidence_column(
        self, tenant_id: str, cids: Sequence[str], branch: str, field: str
    ) -> dict[str, Any]:
        """Fetch only the requested field, keeping each caller's spelling of the cid."""
        wanted = {cid: raw for cid in dict.fromkeys(cids) if (raw := _cid_bytes_or_none(cid)) is not None}
        if not wanted:
            return {}
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        projection = {
            "capture": "COALESCE(metadata->>'_external_user_id',user_id::text), actor, "
                       "CASE WHEN session_id IS NOT NULL THEN COALESCE(NULLIF(metadata->>'_external_session_id',''),"
                       "session_id::text) END, erased",
            "turn": "COALESCE(NULLIF(metadata->>'_external_user_id',''),user_id::text), "
                    "actor, content_pointer, source_type, modality",
            "metadata": "metadata", "created_at": "created_at", "experiment": "1",
        }[field]
        sql = f"SELECT cid, {projection} FROM evidence WHERE tenant_id = %s AND branch = %s AND cid = ANY(%s)"
        if field != "capture":
            sql += " AND erased = false"
        if field == "created_at":
            sql += " AND retired_at IS NULL"
        elif field == "experiment":
            sql += (" AND retired_at IS NULL AND actor <> 'assistant' "
                    "AND (strpos(content, 'python_expression') > 0 OR strpos(content, chr(92)||'u00') > 0)")
        elif field in {"turn", "capture"} and self._source_transaction_state() is not None:
            sql += " FOR SHARE"
        with self._source_connection(tenant_id, branch, read=True) as conn:
            with conn.cursor() as cur:
                bind_tenant(cur, tenant_id, db_tenant_id)
                cur.execute(sql, (db_tenant_id, branch, list(wanted.values())))
                values = {}
                for row in cur:
                    if field in {"turn", "capture"}:
                        values[bytes(row[0])] = row[1:]
                    elif field == "experiment":
                        values[bytes(row[0])] = True
                    elif field == "metadata":
                        values[bytes(row[0])] = _evidence_metadata(row[1])
                    elif (stamp := parse_dt(row[1])) is not None:
                        values[bytes(row[0])] = stamp
        return {cid: values[key] for cid, key in wanted.items() if key in values}

    def _citing(self, tenant_id, cids, branch, *, listing):
        wanted = [raw for raw in map(_cid_bytes_or_none, dict.fromkeys(cids)) if raw is not None]
        if not wanted:
            return []
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                db_tenant_id = bind_tenant(cur, tenant_id)
                # The adapter stores one-based bytea[] lists. Equality on their first two
                # positions can use btree indexes under RLS. Check all remaining sources too.
                fields = "id" if listing else f"{_ASSERTION_RECORD}, {self._owner_column(cur, 'assertions')}"
                cur.execute(
                    f"""SELECT {fields} FROM assertions s
                    CROSS JOIN (SELECT %s::bytea[] AS ids) wanted
                    WHERE tenant_id = %s AND branch = %s
                      AND status IN ('active', 'contested', %s)
                      AND (source_evidence_cids[1] = ANY(wanted.ids) OR source_evidence_cids[2] = ANY(wanted.ids)
                           OR (source_evidence_cids[3] IS NOT NULL AND source_evidence_cids && wanted.ids))""",
                    (wanted, db_tenant_id, branch, "candidate" if listing else "superseded"),
                    binary=True, prepare=self._prepare_hot_queries,
                )
                if listing:
                    return {str(row["id"]) for row in cur}
                return [
                    _row_to_assertion({**row, "tenant_name": tenant_id})
                    for row in cur.fetchall()
                ]

    def evidence_is_erased(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> bool:
        """Engine-neutral tombstone probe (see ``MemoryEngine.evidence_is_erased``).

        A tombstoned row is retained with ``erased = true`` as the replay
        blocklist; a legal hard-delete removes the row and returns False. This
        closes the pre-existing gap where the poison corpus reached into
        ``LocalMemoryEngine`` internals and so never ran against PostgresEngine.
        """
        with self.connect() as conn:
            with conn.cursor() as cur:
                db_tenant_id = bind_tenant(cur, tenant_id)
                cur.execute(
                    """
                    SELECT erased FROM evidence
                    WHERE tenant_id = %s AND branch = %s AND cid = %s
                    """,
                    (db_tenant_id, branch, _cid_to_bytes(cid)),
                )
                row = cur.fetchone()
        return bool(row) and bool(row[0])

    _erased_probe_orig = evidence_is_erased

    def has_live_pointer_reference(self, content_pointer: str) -> bool:
        """See ``MemoryEngine.has_live_pointer_reference``; RLS forces a per-tenant pass."""
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM tenants")
                for (db_tenant_id,) in list(cur.fetchall()):
                    self._set_tenant(cur, db_tenant_id)
                    cur.execute(
                        "SELECT 1 FROM evidence WHERE tenant_id = %s AND content_pointer = %s "
                        "AND erased = false LIMIT 1",
                        (db_tenant_id, content_pointer),
                    )
                    if cur.fetchone() is not None:
                        return True
        return False

    def _stores_owner_name(self, cur: Any, table: str) -> bool:
        # Older schemas only have the UUID. Cache positive probes so a live upgrade is detected.
        if table not in self._owner_tables and self._column_exists(cur, table, "external_user_id"):
            self._owner_tables.add(table)
        return table in self._owner_tables

    def _owner_column(self, cur: Any, table: str) -> str:
        return _owner_sql("s", self._stores_owner_name(cur, table)) + " AS external_user_id"

    def _source_columns(self, cur: Any, table: str) -> str:
        columns = _SOURCE_COLUMNS[table] + ", t.name AS tenant_name"
        if table in {"assertions", "preferences"}:
            columns += ", " + self._owner_column(cur, table)
        return columns

    def _embedding_space_column(self, cur: Any, table: str) -> bool:
        """Whether ``table`` records the vector space of its item vectors (added on demand)."""
        if self._column_exists(cur, table, "embedding_space"):
            return True
        return self._apply_optional_ddl(
            cur, f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS embedding_space TEXT",
            description=f"{table}.embedding_space column",
        ) and self._column_exists(cur, table, "embedding_space")

    def _write_evidence_vectors(self, tenant_id, update: _EvidenceVectors):
        branch = update.branch
        with self._locked_source(tenant_id, update.cid, branch) as (cur, key):
            tenant = key[0]
            guard, args = "", ()
            if update.segments is not None:
                self._ensure_segment_vector_schema(cur)
                guard = " AND modality = 'text'"
            elif update.expected_content is not None:
                guard, args = " AND embedding IS NULL AND content = %s", (update.expected_content,)
            else:
                self._ensure_evidence_vector_schema(cur)
            shape = ("vector_dims(embedding) AS width, length(content) AS chars"
                     if update.segments is not None else "embedding IS NOT NULL AS width")
            cur.execute(
                f"SELECT source_type, trust_tier, capability_tags, sensitivity, access_policy, metadata, retired_at, {shape} "
                f"FROM evidence WHERE tenant_id = %s AND branch = %s AND cid = %s AND erased = false{guard} FOR UPDATE",
                (*key, *args),
            )
            row = cur.fetchone()
            if row is None or not update.applies(row["metadata"], row["width"], row.get("chars")):
                return False
            partition = self._source_partition_pg(cur, tenant, branch, row=row)
            if update.segments is not None:
                if partition == "none":
                    return False
                cur.execute("DELETE FROM evidence_segment_vectors WHERE tenant_id = %s AND branch = %s AND cid = %s", key)
                cur.executemany(
                    "INSERT INTO evidence_segment_vectors "
                    "(tenant_id, branch, cid, segment_index, char_start, char_end, embedding) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s::vector)",
                    update.rows(key, _vector_literal),
                )
            elif partition != "none":
                if (row["width"] and row["metadata"].get("embedding_space") != update.space
                        and self._relation_exists(cur, "evidence_segment_vectors")):
                    cur.execute("DELETE FROM evidence_segment_vectors WHERE tenant_id = %s AND branch = %s AND cid = %s", key)
                stamp = update.stamped({"_mnemosyne_embedding_explicit": True}, partition)
                cur.execute(
                    "UPDATE evidence SET embedding = %s::vector, embedding_partition = %s, "
                    "metadata = (metadata - 'embedding_space') || %s::jsonb "
                    "WHERE tenant_id = %s AND branch = %s AND cid = %s AND erased = false",
                    (_vector_literal(update.embedding), partition, self._jsonb(stamp), *key),
                )
            update.audit(self._audit, cur, tenant, partition=partition, source_type=row["source_type"],
                         tier=row["trust_tier"], tags=row["capability_tags"] or [])
        return partition != "none"

    @staticmethod
    def _source_partition_pg(
        cur: Any, db_tenant_id: Any, branch: str, cids: Sequence[str] = (), *,
        row: Any = None, partition: str = "public",
    ) -> str:
        def fetch(ids):
            # Some callers use the driver's tuple cursor and others use dict_row.
            fields = ("cid", "sensitivity", "access_policy", "metadata", "source_type")
            cur.execute(
                f"SELECT {', '.join(fields)} FROM evidence WHERE tenant_id = %s AND branch = %s "
                "AND NOT erased AND retired_at IS NULL AND cid = ANY(%s)",
                (db_tenant_id, branch, [_cid_bytes_or_none(cid) for cid in ids]),
            )
            result = {}
            for record in cur.fetchall():
                item = record if isinstance(record, dict) else dict(zip(fields, record, strict=True))
                cid = _bytes_to_cid(item["cid"])
                result[cid] = {**item, "cid": cid}
            return result

        return source_embedding_partition(fetch, cids, row=row, partition=partition)

    def _write_projection_embedding(self, update: ProjectionEmbedding, *, backfill: bool = False) -> bool:
        tenant = _stable_uuid("tenant", update.tenant_id)
        table, branch = update.table, update.branch
        is_page = table == "knowledge_pages"

        def lookup(group, key, *, target=False):
            if group in {"assertions", "preferences"} and _uuid_or_none(key) is None:
                return None
            verify = target and update.expected is not None
            columns, where, params = projection_selection(group, tenant, branch, key, pg=True, with_text=verify)
            if target:
                columns += ", embedding IS NOT NULL AS embedded" if has_vector else ", false AS embedded"
                if has_space:
                    columns += ", embedding_space"
            cur.execute(f"SELECT {columns} FROM {group} WHERE {where} FOR UPDATE", params)
            row = cur.fetchone()
            if row is not None and group in {"assertions", "preferences"}:
                row["source_evidence_cids"] = _bytes_list_to_cids(row["source_evidence_cids"])
                if verify:
                    owner = update.expected["user_id"]
                    if str(row["user_id"] or "") != (_stable_uuid("user", owner) if owner else ""):
                        return None
                    row["user_id"] = owner
            return row

        def sources(cids, partition):
            return self._source_partition_pg(cur, tenant, branch, cids, partition=partition)

        with self.connect() as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            bind_tenant(cur, update.tenant_id, tenant)
            self._acquire_tenant_source_write_lock(cur, tenant)
            _, where, params = projection_selection(table, tenant, branch, update.item_id, pg=True)
            if table in {"observations", "knowledge_pages"} and not self._relation_exists(cur, table):
                return False
            has_vector = table == "assertions" or self._column_exists(cur, table, "embedding")
            if not has_vector:
                self._apply_optional_ddl(
                    cur, f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS embedding VECTOR",
                    description=f"{table}.embedding column",
                )
                has_vector = self._column_exists(cur, table, "embedding")
                if not (has_vector or is_page):
                    return False
            has_space = not is_page and self._embedding_space_column(cur, table)
            row = lookup(table, update.item_id, target=True)
            if row is None or (backfill and row["embedded"]):
                return False
            maint = dict(row.get("maintenance") or {})
            stamp = maint.get("embedding_space") if is_page else row.get("embedding_space")
            if not update.applies(row, row["embedded"], stamp):
                return False
            assignments, values = [], []
            vector, space = None, None
            if update.embedding is not None:
                partition = update.partition(row, lookup, sources)
                if partition == "none":
                    update.audit(self._audit, cur, tenant, tier=row.get("trust_tier"))
                    return False
                vector = [float(v) for v in update.embedding]
                space = update.space
                if table == "assertions":
                    assignments.append("embedding_partition = %s")
                    values.append(partition)
            if has_vector:
                assignments.append("embedding = %s::vector")
                values.append(None if vector is None else _vector_literal(vector))
            if has_space:
                assignments.append("embedding_space = %s")
                values.append(space)
            if is_page:
                # Older roles may write maintenance JSON but lack schema privileges.
                if space:
                    maint["embedding_space"] = space
                else:
                    maint.pop("embedding_space", None)
                if has_vector or vector is None:
                    maint.pop("embedding", None)
                else:
                    maint["embedding"] = vector
                assignments.append("maintenance = %s")
                values.append(self._jsonb(maint))
            cur.execute(f"UPDATE {table} SET {', '.join(assignments)} WHERE {where}", (*values, *params))
            if vector is not None:
                update.audit(self._audit, cur, tenant, tier=row.get("trust_tier"), partition=partition,
                             operation="backfill_assertion_embedding" if backfill else None)
            return True

    def _collect_embedding_targets(
        self, tenant_id: str, branch: str, targets: EmbeddingTargets, start: str, user_id: str | None
    ) -> None:
        space, restamp_unstamped = targets.space, targets.restamp

        db_tenant_id = _stable_uuid("tenant", tenant_id)
        db_user_id = _stable_uuid("user", user_id) if user_id is not None else None
        dict_row = self._psycopg.rows.dict_row
        with self.connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            bind_tenant(cur, tenant_id, db_tenant_id)
            self._ensure_segment_vector_schema(cur)
            # One catalog lookup for optional tables and vector columns in older stores.
            cur.execute("""
                SELECT t.name, a.attname FROM unnest(ARRAY[
                    'assertions', 'preferences', 'observations', 'knowledge_pages'
                ]) AS t(name) JOIN pg_attribute a ON a.attrelid = to_regclass(t.name)
                WHERE a.attname IN ('user_id', 'embedding', 'embedding_space', 'external_user_id')
                  AND a.attnum > 0 AND NOT a.attisdropped
            """)
            columns = {(row["name"], row["attname"]) for row in cur}

            def scan(group: str, key: str, fields: str, where: str, *args: Any) -> None:
                # Identifiers and predicates are fixed at the call sites. Bind every value.
                table = "evidence" if group == "evidence_segments" else group
                if table in {"observations", "knowledge_pages"} and (table, "user_id") not in columns:
                    return
                conditions = ["tenant_id = %s"]
                params: list[Any] = [db_tenant_id]
                if group != "preferences":
                    conditions.append("branch = %s")
                    params.append(branch)
                if user_id is not None:
                    conditions.append("user_id = %s")
                    if table in {"observations", "knowledge_pages"}:
                        params.append(user_id)
                    else:
                        name = ("e.metadata->>'_external_user_id'" if table == "evidence"
                                else _owner_sql("e", (table, "external_user_id") in columns))
                        conditions.append(f"({name} = %s) IS NOT FALSE")
                        params.extend((db_user_id, user_id))
                conditions.append(where)
                params.extend(args)
                if group == "evidence" or (table, "embedding") in columns:
                    due = "embedding IS NULL"
                    stamp = "embedding_space" if (table, "embedding_space") in columns else None
                    guard = ""
                    if group == "evidence":
                        stamp, guard = "metadata->>'embedding_space'", "NOT (metadata ? 'media_embedding') AND "
                    elif group == "knowledge_pages":
                        stamp = "maintenance->>'embedding_space'"
                    if space is not None and stamp:
                        missing = f"{stamp} IS NULL OR " if restamp_unstamped else ""
                        due += f" OR ({guard}({missing}{stamp} <> %s))"
                        params.append(space)
                    conditions.append(f"({due})")
                sort_key = "encode(cid, 'hex')" if key == "cid" else f"{key}::text"
                # A bounded first page normally fills the window in one query. When
                # policy excludes rows, continue after the exact rotation key.
                size = min(256, targets.limit + 16)
                sql = (f"SELECT {fields}, {sort_key} < %s AS wrapped "
                       f"FROM {table} e WHERE {' AND '.join(conditions)}")
                seek, after = "", ()
                while True:
                    cur.execute(f"{sql}{seek} ORDER BY wrapped, {key} LIMIT %s", (start, *params, *after, size))
                    for row in cur:
                        last = row["wrapped"], row[key]
                        if table == "evidence":
                            row["cid"] = _bytes_to_cid(row["cid"])
                        elif table in {"assertions", "preferences"}:
                            row["source_evidence_cids"] = _bytes_list_to_cids(row["source_evidence_cids"])
                            if user_id is not None:
                                # Both the UUID and any recorded external name matched the worker.
                                row["user_id"] = user_id
                        targets.add(group, row)
                        if targets.full(group):
                            return
                    if cur.rowcount < size:
                        return
                    seek = f" AND ({sort_key} < %s, {key}) > (%s, %s)"
                    after = (start, *last)

            live = f"NOT erased AND retired_at IS NULL AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL}"
            identity = "cid, metadata->>'_external_user_id' AS user_id, source_type, sensitivity, access_policy, metadata"
            scan("evidence", "cid", f"{identity}, content", live)
            # octet_length only needs the TOAST header. Avoid detoasting segmented rows.
            scan("evidence_segments", "cid", identity,
                 f"{live} AND embedding IS NOT NULL AND modality = 'text' AND octet_length(content) >= %s "
                 "AND CASE WHEN EXISTS (SELECT 1 FROM evidence_segment_vectors s WHERE s.tenant_id = e.tenant_id "
                 "AND s.branch = e.branch AND s.cid = e.cid) THEN false ELSE char_length(content) >= %s END",
                 SEGMENT_MIN_CHARS, SEGMENT_MIN_CHARS)
            for spec in projection_scans(pg=True):
                scan(*spec)

    def _update_source_metadata(self, tenant_id, cid, patch, branch, actor, source):
        if not _INTERNAL_EVIDENCE_METADATA_KEYS.isdisjoint(patch):
            raise ValueError("metadata_patch cannot modify reserved provenance metadata")
        with self._locked_source(tenant_id, cid, branch) as (cur, key):
            tenant = key[0]
            cur.execute(
                "SELECT metadata, source_type, trust_tier, capability_tags FROM evidence "
                "WHERE tenant_id = %s AND branch = %s AND cid = %s AND erased = false FOR UPDATE", key,
            )
            row = cur.fetchone()
            if row is None:
                return False
            updated, diff, scrub = metadata_update(
                row["metadata"], patch, branch, row["source_type"], visible=_public_evidence_metadata,
            )
            if (row["metadata"].get("embedding_space") != updated.get("embedding_space")
                    and self._relation_exists(cur, "evidence_segment_vectors")):
                cur.execute("DELETE FROM evidence_segment_vectors WHERE tenant_id = %s AND branch = %s AND cid = %s", key)
            cur.execute(
                "UPDATE evidence SET metadata = %s WHERE tenant_id = %s AND branch = %s AND cid = %s AND erased = false",
                (self._jsonb(updated), *key),
            )
            if scrub:
                self._scrub_knowledge(cur, tenant, branch, {cid})
            self._audit(cur, tenant, actor, "update_evidence_metadata", cid, diff, source=source,
                        trust_tier=row["trust_tier"], capability_tags=list(row["capability_tags"] or []))
        return True

    @contextmanager
    def _locked_source(self, tenant_id, cid, branch):
        with (
            self._source_connection(tenant_id, branch) as conn,
            conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur,
        ):
            tenant = bind_tenant(cur, tenant_id)
            self._acquire_tenant_source_write_lock(cur, tenant)
            yield cur, (tenant, branch, _cid_to_bytes(cid))

    def _change_source_status(self, tenant_id, cid, branch, change):
        with self._locked_source(tenant_id, cid, branch) as (cur, key):
            if change.retiring:
                assignment, guard, params = "retired_at = now()", "", key
            else:
                assignment, guard = "trust_tier = %s", " AND trust_tier = %s"
                params = change.target, *key, change.expected
            cur.execute(
                f"UPDATE evidence SET {assignment} WHERE tenant_id = %s AND branch = %s "
                f"AND cid = %s AND erased = false AND retired_at IS NULL{guard} RETURNING trust_tier, capability_tags",
                params,
            )
            row = cur.fetchone()
            if row is None:
                return False
            self._scrub_knowledge(cur, key[0], branch, {cid}, models=change.retiring)
            change.audit(self._audit, cur, key[0], cid=cid, tier=row["trust_tier"], tags=row["capability_tags"] or [])
        if change.retiring:
            self._passage_bm25_index = None
        return True

    def _backfill_source_privacy(self, tenant_id, cid, branch, actor, source, prepare):
        with self._locked_source(tenant_id, cid, branch) as (cur, key):
            self._ensure_evidence_vector_schema(cur)
            cur.execute(
                "SELECT metadata, source_type, trust_tier, capability_tags, sensitivity, access_policy "
                "FROM evidence WHERE tenant_id = %s AND branch = %s AND cid = %s AND erased = false FOR UPDATE", key,
            )
            row = cur.fetchone()
            if row is None:
                return False
            plan = prepare(row["sensitivity"], row["access_policy"], row["metadata"], row["source_type"])
            clear = ", embedding = NULL" if plan.clear_embedding else ""
            cur.execute(
                f"UPDATE evidence SET sensitivity = %s, access_policy = %s, metadata = %s, embedding_partition = %s{clear} "
                "WHERE tenant_id = %s AND branch = %s AND cid = %s AND erased = false",
                (plan.target_sensitivity, self._jsonb(plan.access_policy), self._jsonb(plan.metadata),
                 plan.embedding_partition, *key),
            )
            self._scrub_knowledge(cur, key[0], branch, {cid})
            self._audit(cur, key[0], actor, "backfill_evidence_privacy", cid, plan.audit_diff, source=source,
                        trust_tier=row["trust_tier"], capability_tags=row["capability_tags"] or [])
        return True

    def upsert_assertion(
        self,
        assertion: Assertion,
        branch: str = "main",
        *,
        reopen: bool = False,
        _cursor: Any | None = None,
        _db_user_id: Any = _DB_USER_ID_UNSET,
        _branch_ready: bool = False,
        _schema_ready: bool = False,
    ) -> str:
        """Replay/supersede/contest in SQL; ``reopen=True`` alone clears a stored row's end (as Local)."""
        with (self.connect() if _cursor is None else nullcontext()) as conn, (
            conn.cursor(row_factory=self._psycopg.rows.dict_row) if _cursor is None else nullcontext(_cursor)
        ) as cur:
            if _branch_ready:
                tenant = _stable_uuid("tenant", assertion.tenant_id)
                self._acquire_tenant_source_write_lock(cur, tenant)
                bind_tenant(cur, assertion.tenant_id, tenant)
            else:
                self._ensure_tenant_and_branch_cursor(cur, assertion.tenant_id, branch)
            if not _schema_ready:
                self._ensure_entity_registry_schema(cur)
                self._ensure_evidence_vector_schema(cur)
            return self._write_assertion(cur, assertion, branch, _db_user_id, reopen=reopen)

    def _write_assertion(self, cur, assertion, branch, _db_user_id, *, reopen=False, replay=None, source_space=None):
        incoming = prepare_write(assertion, "assertion", branch)
        # Compare citations in their stored form before testing tombstones or merging roots.
        incoming.source_evidence_cids = [_cid_to_bytes(cid).hex() for cid in incoming.source_evidence_cids]
        db_tenant_id = _stable_uuid("tenant", incoming.tenant_id)
        if _db_user_id is _DB_USER_ID_UNSET:
            db_user_id = (
                _stable_uuid("user", incoming.user_id) if incoming.user_id else None
            )
        else:
            db_user_id = _db_user_id
        labelled = self._stores_owner_name(cur, "assertions")
        owner = "external_user_id" if labelled else "NULL::text AS external_user_id"
        by_id = f"SELECT {_ASSERTION_RECORD}, {owner} FROM assertions WHERE id = %s FOR UPDATE"
        cur.execute(by_id, (incoming.id,))
        stored = cur.fetchone()
        origin_id = None
        if stored is not None and (str(stored["tenant_id"]) != str(db_tenant_id) or stored["branch"] != branch):
            # Ids are global here, so another branch's id names this branch's own row, never that one.
            # Its origin is the id Local holds it under, so a merge anywhere lands it as Local does.
            incoming.id, origin_id = self._own_branch_assertion_id(cur, db_tenant_id, stored, branch)
            cur.execute(by_id, (incoming.id,))
            stored = cur.fetchone()
            if stored is not None and (str(stored["tenant_id"]) != str(db_tenant_id) or stored["branch"] != branch):
                raise ValueError(f"assertion id {incoming.id} is held by another branch; refusing to rewrite it")
        if stored is not None:
            if stored.get("external_user_id") is None and stored["user_id"] is not None:
                # Only an unlabelled legacy row needs an evidence lookup.
                cur.execute(f"SELECT {_owner_sql('a', False)} AS name FROM assertions a WHERE id = %s",
                            (incoming.id,))
                stored["external_user_id"] = cur.fetchone()["name"] or incoming.user_id
            stored["tenant_name"] = incoming.tenant_id
            hold_assertion_closure(incoming, _row_to_assertion(stored), reopen=reopen, replay=replay)
        sources = AssertionSources(cur, db_tenant_id, branch, postgres=True)
        sources.guard(incoming)
        # Resolve Unicode spelling and polarity in the shared predicate code.
        # Fetch full records only for this slot, never unrelated pgvector or tsvector columns.
        where = """tenant_id = %s AND branch = %s AND subject = %s AND scope = %s
                   AND user_id IS NOT DISTINCT FROM %s AND status IN ('active', 'contested')"""
        args = (db_tenant_id, branch, incoming.subject, self._jsonb(incoming.scope), db_user_id)
        cur.execute(f"SELECT DISTINCT predicate FROM assertions WHERE {where}", args)
        spellings = predicate_group_spellings(incoming.predicate, (row["predicate"] for row in cur.fetchall()))
        records = {}
        if spellings:
            cur.execute(
                f"""SELECT {_ASSERTION_RECORD} FROM assertions a WHERE {where} AND predicate = ANY(%s)
                    AND ({_owner_sql("a", labelled)} = %s::text) IS NOT FALSE
                    ORDER BY trust_tier ASC, valid_from DESC FOR UPDATE""", (*args, spellings, incoming.user_id),
            )
            records = {str(row["id"]): row for row in cur.fetchall()}
        holders = [_row_to_assertion({**row, "tenant_name": incoming.tenant_id}) for row in records.values()]
        result_id, inserted, events = upsert_assertion_transition(
            incoming, branch, holders=holders, policy=self.policy, replay=replay,
            sync_relations=lambda subject, predicate, obj, end, cids: self._sync_relation_supersession(
                tenant_id=incoming.tenant_id, branch=branch, subject=subject, predicate=predicate,
                obj=obj, valid_to=end, source_evidence_cids=cids, cur=cur,
            ),
            apply_reality_monitoring=sources.monitor, corroborate=sources.corroborate,
            # PostgreSQL's reinforcement audit contains source IDs only.
            row_snapshot=lambda _: {},
        )

        def partition(item):
            return source_embedding_partition(sources.load, item.source_evidence_cids,
                                              partition=assertion_vector_partition(item))

        for item in holders:
            old = records[item.id]
            if inserted is None and item.id == result_id:
                part = partition(item)
                if old["embedding_partition"] == "none":
                    part = "none"
                elif part == "public" and old["embedding_partition"] == "private":
                    part = "private"
                if not events and part == old["embedding_partition"]:
                    continue
                touch = "" if replay and item.last_accessed == old["last_accessed"] else (
                    "last_accessed = now(), access_count = access_count + 1,"
                )
                clear = old["object"] != item.object or part == "none"
                reset = ", embedding = NULL" if clear else ""
                if clear and self._embedding_space_column(cur, "assertions"):
                    reset += ", embedding_space = NULL"
                cur.execute(
                    f"""UPDATE assertions
                        SET confidence = %s, calibration = %s, source_evidence_cids = %s, trust_tier = %s,
                            access_policy = %s, object = %s, {touch}
                            status = %s, sensitivity = %s, embedding_partition = %s,
                            lexeme = to_tsvector('english', %s){reset}
                        WHERE id = %s""",
                    (item.confidence, self._jsonb(item.calibration), _cid_list_to_bytes(item.source_evidence_cids),
                     item.trust_tier, self._jsonb(item.access_policy), item.object, item.status,
                     item.sensitivity, part, item.statement(), item.id),
                )
            elif item.status != old["status"] or item.calibration != old["calibration"]:
                cur.execute(
                    """UPDATE assertions SET status = %s, calibration = %s, superseded_by = %s, valid_to = %s
                       WHERE id = %s""",
                    (item.status, self._jsonb(item.calibration), item.superseded_by, item.valid_to, item.id),
                )
        if inserted is None:
            if not events:
                return result_id
            for op, target, diff, tier in events:
                if op == "upsert_assertion.contest_resolved":
                    self._audit(cur, db_tenant_id, "engine", op, target, diff, source="assertion", trust_tier=tier)
            self._audit(
                cur, db_tenant_id, "engine", "upsert_assertion.reinforce", result_id,
                {"source_evidence_cids": events[-1][2]["source_evidence_cids"]},
                source="assertion", trust_tier=incoming.trust_tier,
            )
            return result_id

        embedding_partition = partition(incoming)
        statement = incoming.statement()
        model = self.adapters.embedding
        stamp = embedding_space_id(model) if embedding_partition != "none" else None
        reuse = bool(stamp and source_space == stamp and replay and replay.same_fact(incoming))
        if reuse:
            vector_params = db_tenant_id, replay.source.branch, replay.source.id
        else:
            vector_params = (_vector_literal(_partition_embed(model, statement, embedding_partition)) if stamp else None,)
        stamped = self._embedding_space_column(cur, "assertions")
        cur.execute(
            _assertion_insert(stamped, labelled, reuse),
            (
                incoming.id,
                db_tenant_id,
                db_user_id,
                branch,
                incoming.subject,
                incoming.predicate,
                incoming.object,
                self._jsonb(incoming.scope),
                incoming.confidence,
                self._jsonb(incoming.calibration),
                incoming.valid_from,
                incoming.valid_to,
                incoming.transaction_time,
                incoming.expired_at,
                incoming.justification_id,
                _cid_list_to_bytes(incoming.source_evidence_cids),
                incoming.status,
                incoming.version,
                incoming.superseded_by,
                incoming.trust_tier,
                incoming.sensitivity,
                self._jsonb(incoming.access_policy),
                *vector_params,
                embedding_partition,
                statement,
                incoming.last_accessed,
                incoming.access_count,
                *((stamp,) if stamped else ()),
                *((incoming.user_id,) if labelled else ()),
            ),
        )
        if cur.rowcount == 0:
            raise ValueError("assertion id belongs to another owner")
        if origin_id not in (None, incoming.id) and self._ensure_branch_origin_schema(cur):
            cur.execute(
                "UPDATE assertions SET branch_origin_id = %s WHERE id = %s AND branch_origin_id IS NULL",
                (origin_id, incoming.id),
            )
        self._audit(
            cur,
            db_tenant_id,
            "engine",
            "upsert_assertion",
            incoming.id,
            {
                "branch": branch,
                "source_evidence_cids": incoming.source_evidence_cids,
            },
            source="assertion",
            trust_tier=incoming.trust_tier,
        )
        return incoming.id

    def add_relation(self, relation: Relation, branch: str = "main") -> str:
        item = prepare_relation(relation, branch)
        with self.connect() as conn, conn.cursor() as cur:
            tenant = self._ensure_tenant_and_branch_cursor(cur, item.tenant_id, branch)
            self._ensure_relation_insert_order(cur)
            cur.execute(f"SELECT {', '.join(RELATION_COLUMNS)} FROM relations "
                        "WHERE tenant_id=%s AND branch=%s AND id=%s FOR UPDATE", (tenant, branch, item.id))
            row = cur.fetchone()
            stored = _row_to_relation(dict(zip(RELATION_COLUMNS, row, strict=True)), item.tenant_id) if row else None
            strip_erased_relation_sources(item, self._erased_on(cur, tenant, branch, item.source_evidence_cids), stored)
            if stored is not None:
                # Stored confidence and weight are PostgreSQL REALs.
                for name in ("confidence", "weight"):
                    if math.isclose(getattr(stored, name), getattr(item, name), rel_tol=1e-6, abs_tol=1e-6):
                        setattr(stored, name, getattr(item, name))
                item.source_evidence_cids = _bytes_list_to_cids(_cid_list_to_bytes(item.source_evidence_cids))
                if stored == item:
                    return item.id
            cur.execute(_RELATION_UPSERT, _relation_values(item, tenant, self._jsonb))
            if cur.rowcount != 1:
                raise ValueError("relation id already belongs to a different tenant or branch")
            self._audit(cur, tenant, "engine", "add_relation", item.id, {
                "branch": branch, "source_evidence_cids": item.source_evidence_cids,
            }, source="relation")
        return item.id

    def _sync_relation_supersession(
        self,
        tenant_id: str,
        branch: str,
        subject: str,
        predicate: str,
        obj: str,
        valid_to: datetime | None,
        *,
        cur: Any | None = None,
        source_evidence_cids: Sequence[str] | None = None,
    ) -> None:
        """Synchronize relation supersession in PostgreSQL storage."""
        if valid_to is None:
            return
        tenant = _stable_uuid("tenant", tenant_id)
        if cur is None:
            with self.connect() as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cursor:
                bind_tenant(cursor, tenant_id, tenant)
                self._acquire_tenant_source_write_lock(cursor, tenant)
                self._sync_relation_supersession(
                    tenant_id, branch, subject, predicate, obj, valid_to,
                    cur=cursor, source_evidence_cids=source_evidence_cids,
                )
            return

        sources = None if source_evidence_cids is None else _cid_list_to_bytes(source_evidence_cids)
        cur.execute(
            """SELECT * FROM relations WHERE tenant_id = %s AND branch = %s
               AND valid_from < %s AND (valid_to IS NULL OR valid_to > %s)
               AND (%s::bytea[] IS NULL OR source_evidence_cids && %s::bytea[])""",
            (tenant, branch, valid_to, valid_to, sources, sources),
        )
        rows = (_row_to_relation(row, tenant_id) for row in cur.fetchall())
        ids = [rel.id for rel in superseded_relations(rows, subject, predicate, obj, valid_to, source_evidence_cids)]
        if ids:
            cur.execute("UPDATE relations SET valid_to = %s WHERE tenant_id = %s AND branch = %s AND id = ANY(%s::uuid[])",
                        (valid_to, tenant, branch, ids))

    def _store_belief_link(self, item: Justification | Contradiction, kind: str, diff: dict) -> str:
        # Every link requires an existing assertion. Scope that reference in
        # the INSERT itself, since PostgreSQL foreign keys check global IDs.
        with self._tenant_cursor(item.tenant_id, write=True) as (cur, tenant):
            if isinstance(item, Contradiction):
                # The source guard serializes both orientations of the same pair.
                cur.execute(
                    """SELECT id FROM contradictions WHERE tenant_id = %s AND status = 'open'
                       AND ((a = %s AND b = %s) OR (a = %s AND b = %s)) LIMIT 1""",
                    (tenant, item.a, item.b, item.b, item.a),
                )
                if existing := cur.fetchone():
                    return str(existing[0])
                cur.execute(
                    """INSERT INTO contradictions(id, tenant_id, a, b, detected_at, status, resolution)
                       SELECT %s, %s, a.id, b.id, %s, %s, %s FROM assertions a JOIN assertions b
                       ON a.tenant_id = b.tenant_id WHERE a.tenant_id = %s AND a.id = %s AND b.id = %s""",
                    (item.id, tenant, item.detected_at, item.status, item.resolution, tenant, item.a, item.b),
                )
            else:
                cur.execute(
                    """INSERT INTO justifications (id, tenant_id, assertion_id, evidence_cids, rule,
                           dependency_ids, kind, label, hypothesis_prob)
                       SELECT %s, tenant_id, id, %s::bytea[], %s, %s::uuid[], %s, %s, %s FROM assertions
                       WHERE tenant_id = %s AND id = %s
                       ON CONFLICT (id) DO UPDATE SET assertion_id = EXCLUDED.assertion_id,
                           evidence_cids = EXCLUDED.evidence_cids, rule = EXCLUDED.rule,
                           dependency_ids = EXCLUDED.dependency_ids, kind = EXCLUDED.kind,
                           label = EXCLUDED.label, hypothesis_prob = EXCLUDED.hypothesis_prob
                       WHERE justifications.tenant_id = EXCLUDED.tenant_id""",
                    (item.id, _cid_list_to_bytes(item.evidence_cids), item.rule, list(item.dependency_ids),
                     item.kind, self._jsonb(item.label), item.hypothesis_prob, tenant, item.assertion_id),
                )
            if not cur.rowcount:
                raise ValueError(f"{kind} requires assertions in the same tenant")
            self._audit(cur, tenant, "engine", f"add_{kind}", item.id, diff, source=kind)
        return item.id

    @staticmethod
    def _preference_columns(cur) -> frozenset[str]:
        cur.execute("""SELECT attname FROM pg_attribute WHERE attrelid = to_regclass('preferences')
                       AND attname IN ('embedding', 'embedding_space', 'external_user_id', 'statement_prefix')
                       AND attnum > 0 AND NOT attisdropped""")
        return frozenset(row["attname"] if isinstance(row, dict) else row[0] for row in cur)

    def _active_preference_ids(self, tenant: str, user: str, norm: str) -> list[str]:
        with self.connect() as conn, conn.cursor() as cur:
            args = [bind_tenant(cur, tenant), _stable_uuid("user", user), user]
            columns = self._preference_columns(cur)
            owner = _owner_sql("s", "external_user_id" in columns)
            where = ""
            if "statement_prefix" in columns:
                where = " AND statement_prefix IN (%s, '')"
                args.append(norm[:32])
            cur.execute(
                f"""SELECT id, statement FROM preferences s WHERE tenant_id = %s AND user_id = %s
                    AND status = 'active' AND ({owner} = %s) IS NOT FALSE{where}""", args,
            )
            return [str(key) for key, text in cur if text.strip().casefold() == norm]

    def add_preference(self, preference: Preference) -> str:
        pref = prepare_write(preference, "preference")
        db_user_id = _stable_uuid("user", pref.user_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                db_tenant_id = self._ensure_tenant_and_branch_cursor(cur, pref.tenant_id)
                # Serialize the replay probe with its insert across connections.
                self._lock_working_tenant(
                    cur, "preference|" + "|".join([db_tenant_id, db_user_id, pref.category])
                )
                strip_erased_preference_sources(
                    pref, self._erased_on(cur, db_tenant_id, "main", pref.source_evidence_cids))
                evidence = _cid_list_to_bytes(pref.source_evidence_cids)
                columns = self._preference_columns(cur)
                if pref.status == "active":
                    # Replays require the same custody, even if the citations changed order.
                    owner = _owner_sql("s", "external_user_id" in columns)
                    cur.execute(
                        f"""SELECT id, explicit, valid_from FROM preferences s
                        WHERE tenant_id = %s AND user_id = %s AND category = %s
                          AND scope = %s AND status = 'active' AND statement = %s
                          AND exceptions = %s AND access_policy::text = %s::jsonb::text AND id <> %s
                          AND ({owner} = %s) IS NOT FALSE
                          AND NOT EXISTS (SELECT 1 FROM preferences s WHERE id = %s
                                          AND (user_id <> %s OR {owner} <> %s))
                          AND source_evidence_cids @> %s::bytea[] AND source_evidence_cids <@ %s::bytea[]
                        ORDER BY valid_from, id LIMIT 1""",
                        (db_tenant_id, db_user_id, pref.category, self._jsonb(pref.scope), pref.statement,
                         self._jsonb(pref.exceptions), self._jsonb(pref.access_policy), pref.id,
                         pref.user_id, pref.id, db_user_id, pref.user_id, evidence, evidence),
                    )
                    if replay := cur.fetchone():
                        pref.id, pref.valid_from = str(replay["id"]), replay["valid_from"]
                        pref.explicit = pref.explicit or bool(replay["explicit"])
                cur.execute(
                    _preference_insert(columns),
                    (
                        pref.id,
                        db_tenant_id,
                        db_user_id,
                        pref.category,
                        pref.statement,
                        self._jsonb(pref.scope),
                        pref.confidence,
                        pref.explicit,
                        self._jsonb(pref.exceptions),
                        evidence,
                        pref.valid_from,
                        pref.valid_to,
                        pref.status,
                        self._jsonb(pref.access_policy),
                        *((pref.user_id,) if "external_user_id" in columns else ()),
                    ),
                )
                if cur.rowcount == 0:
                    raise ValueError("preference id belongs to another owner")
                self._audit(
                    cur, db_tenant_id, "engine", "add_preference", pref.id, preference_audit(pref),
                    source="preference",
                    trust_tier=0 if pref.explicit else None,
                )
        return pref.id

    def passage_candidates(self, filt: dict[str, Any]) -> list[Hit]:
        """Read independent, authorized records. Only internal ranking shares read-only hits."""
        return self._passage_rows(filt, reuse=False)

    def _unchanged_passages(self, cur, sql, args, cached, context):
        """Recheck visibility on every scan. Reuse an authorization only within this request."""
        cur.execute(f"SELECT cid, stamp, access_policy::text FROM ({sql}) s LIMIT {_PASSAGE_LIMIT + 1}",
                    args, binary=True)
        if cur.rowcount > _PASSAGE_LIMIT:
            return {}, None  # the branch grew, read it in full

        @lru_cache(32)
        def readable(acl, level):
            return may_read_item(
                item_tenant_id=context["tenant_id"], sensitivity=level, access_policy=json.loads(acl or "null") or {},
                context=context, policy_max_sensitivity=self.policy.max_sensitivity,
            ).allowed

        fresh, needed = {}, []
        for cid, stamp, acl in cur:
            hit = cached.get(stamp)
            if hit is None:
                needed.append(cid)
            elif readable(acl, hit.sensitivity):
                fresh[stamp] = hit
        return fresh, needed

    def _passage_rows(self, filt, *, reuse=True):
        tenant, branch = str(filt["tenant_id"]), str(filt.get("branch", "main"))
        context = {**filt, "tenant_id": tenant, "branch": branch}
        db_tenant = _stable_uuid("tenant", tenant)
        quarantine, trust, sensitivity = search_limits(context, self.policy)
        args = (db_tenant, branch, trust, sensitivity, quarantine, bool(context.get("_exclude_operational_evidence")))
        sql = f"SELECT {_EVIDENCE_FIELDS}, embedding_partition FROM evidence WHERE {_EVIDENCE_SEARCH}"
        epoch, scope = self._passage_epoch, (tenant, branch, context.get("user_id"))
        prior, cached = getattr(self, "_passage_projections", (None, {}))
        reuse = reuse and _candidate_memo_enabled()
        if reuse and (prior != scope or cached is not None):
            # Include every projected field and the access policy. A CID alone
            # does not identify a visible version. Leave large rows uncached.
            sql = f"""SELECT p.*, CASE WHEN octet_length(sig.bytes) <= 6144
                       THEN sha256(sig.bytes) END AS stamp FROM ({sql}) p
                       CROSS JOIN LATERAL (SELECT CASE WHEN octet_length(content) <= 6144
                           THEN record_send(p) END AS bytes OFFSET 0) sig"""
        warm = reuse and cached and prior == scope
        fresh, needed = {}, None
        with self.connect() as conn, conn.cursor() as cursor:
            if warm:
                conn.rollback()  # The role probe can start a transaction.
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            bind_tenant(cursor, tenant, db_tenant)
            if warm:
                # Check versions and load changed rows from one RLS-filtered snapshot.
                fresh, needed = self._unchanged_passages(cursor, sql, args, cached, context)
            hits = list(fresh.values())
            if needed is None or needed:
                if fresh:
                    sql += " WHERE cid = ANY(%s::bytea[])"
                    args += (needed,)
                cursor.row_factory = self._psycopg.rows.dict_row
                size = 256 if self._psycopg.capabilities.has_stream_chunked() else 1
                for row in cursor.stream(sql, args, size=size, binary=True):
                    hit = self._search_evidence_hit(row, context, "candidate")
                    if hit is None or not is_passage(hit):
                        continue
                    hits.append(hit)
                    policy = row["access_policy"] or {}
                    # Always recheck redaction, expiry and transitive custody from storage.
                    if (row.get("stamp") and len(hits) <= _PASSAGE_LIMIT and "min_role_for_raw" not in policy
                            and not is_derived_evidence(row)
                            and evidence_expiry_deadline(policy, row["metadata"]) is None):
                        fresh[row["stamp"]] = hit
        if reuse:
            with self._passage_cache_lock:
                if epoch == self._passage_epoch:
                    self._passage_projections = scope, fresh if len(hits) <= _PASSAGE_LIMIT else None
        hits.sort(key=lambda hit: hit.id)
        return hits

    def _get_projection_for_adapter(
        self,
        tenant_id: str,
        branch: str,
        kind: str,
        item_id: str,
    ) -> Assertion | Preference | None:
        if _uuid_or_none(item_id) is None or kind not in {"assertion", "preference"}:
            return None
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                db_tenant_id = bind_tenant(cur, tenant_id)
                assertion = kind == "assertion"
                table = "assertions" if assertion else "preferences"
                scope = " AND s.branch = %s" if assertion else ""
                cur.execute(
                    f"SELECT {_SOURCE_COLUMNS[table]}, {self._owner_column(cur, table)} FROM {table} s "
                    f"WHERE s.tenant_id = %s AND s.id = %s{scope}",
                    (db_tenant_id, item_id, branch) if assertion else (db_tenant_id, item_id),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                if assertion:
                    return _row_to_assertion({**row, "tenant_name": tenant_id})
                return _row_to_preference(row, tenant_id)

    def _search_evidence_access(self, row, filt):
        """Apply the same custody and caller checks to ranked rows and background scores."""
        tenant, branch = filt["tenant_id"], filt.get("branch", "main")
        cid, metadata = _bytes_to_cid(row["cid"]), row["metadata"]
        if not isinstance(metadata, dict):
            return None
        policy = row["access_policy"] or {}
        sensitivity = int(row["sensitivity"])
        if is_retired_summary_metadata(metadata):
            return None
        decision = may_read_item(
            item_tenant_id=tenant, sensitivity=sensitivity, access_policy=policy,
            context=filt, policy_max_sensitivity=self.policy.max_sensitivity,
        )
        if not decision.allowed:
            return None
        scope = EmbeddingScope(row.get("embedding_partition") or metadata.get("embedding_partition") or "public")
        if not derived_evidence_readable(
            self, {**row, "cid": cid, "tenant_id": tenant, "branch": branch},
            tenant_id=tenant, branch=branch, filt=filt, policy=self.policy, embedding=scope,
        ):
            return None
        return cid, decision, scope.for_item(sensitivity, policy)

    def _search_evidence_hit(
        self, row: dict[str, Any], filt: dict[str, Any], channel: str, *,
        query: str | None = None, redaction_mode: bool = False,
    ) -> Hit | None:
        """Authorize, redact and project one row for both database and fallback searches."""
        stored = channel == "postgres_pgvector"
        score = float(row.get("score") or 0.0)
        segment_score = float(row.get("segment_score") or 0.0)
        if stored and max(score, segment_score) <= 0:
            return None
        access = self._search_evidence_access(row, filt)
        if access is None:
            return None
        cid, decision, partition = access
        tenant, metadata = filt["tenant_id"], row["metadata"] or {}
        policy, sensitivity = row["access_policy"] or {}, int(row["sensitivity"])
        raw = row["content"] or ""
        extra: dict[str, Any] = {}
        if query is None and channel != "candidate":
            if partition == "none" or is_textless_media_without_vector(raw, row["modality"], metadata):
                return None
            raw = evidence_hit_text(row["content"], row["content_pointer"], row["modality"], metadata)
            provider = self.adapters.embedding
            extra.update(
                backend=provider.name, embedding_dims=provider.dims, stored_embedding=stored,
                embedding_partition=partition, source_table="evidence",
            )
            if not decision.redacted:
                extra.update({key: metadata[key] for key in MEDIA_LINEAGE_KEYS if key in metadata})
            if stored:
                if not may_use_stored_embedding(
                    decision=decision, sensitivity=sensitivity, access_policy=policy, embedding_partition=partition,
                ):
                    return None
                if row.get("segment_index") is not None and segment_score > 0 and not decision.redacted:
                    extra["dense_segment"] = dense_segment_metadata(
                        row["segment_index"], row["segment_char_start"], row["segment_char_end"], segment_score,
                    )
                    score = max(score, segment_score)
                if score <= 0:
                    return None
                media = metadata.get("media_embedding")
                extra.update(
                    stored_media_embedding=bool(media and row["modality"] != "text"),
                    modality=row["modality"], content_pointer=row["content_pointer"],
                )
                if isinstance(media, dict):
                    extra["media_embedding"] = media

        text, privacy = apply_text_redactions(raw, policy, decision)
        visible_metadata = _hit_annotations(metadata, privacy)
        if visible_metadata is None:
            return None
        time_meta = _candidate_time_metadata(
            row.get("created_at"), metadata, redacted=decision.redacted, text=text,
            actor=str(row["actor"] or "user"), source_type=str(row["source_type"] or ""),
        )
        if query is not None:
            if partition != "public":
                extra["embedding_partition"] = partition
            fts = channel == "postgres_fts"
            if fts:
                extra["backend"] = self.adapters.lexical_backend
            if not fts or decision.redacted or redaction_mode:
                visible = lexical_score(query, append_temporal_anchor_index_text(
                    text, time_meta.get("temporal_anchors") or (),
                ))
                if visible > 0:
                    score = visible
                elif not fts or decision.redacted:
                    return None
        if channel == "candidate":
            if metadata.get("summary") or metadata.get("reality_class") in ("self_generated", "simulated"):
                return None
            attributes = _public_evidence_metadata(visible_metadata)
            for key in _CANDIDATE_TIME_KEYS:
                attributes.pop(key, None)
        else:
            attributes = {
                "reality_class": self._classify_evidence_row_reality(row, metadata),
                "privacy": privacy, **extra, **writer_metadata(visible_metadata),
            }
            _copy_evidence_metadata(visible_metadata, attributes)
        attributes.pop("shared_turn", None)
        if ((reader := filt.get("user_id")) and (author := metadata.get("_external_user_id"))
                and author != reader and row["source_type"] in PERSONAL_SOURCE_TYPES):
            attributes["shared_turn"] = True
        attributes.update(source_type=row["source_type"], actor=row["actor"])
        attributes.update(time_meta)
        return Hit(
            id=cid, kind="evidence", tenant_id=tenant, branch=row["branch"], text=text, score=score,
            channel=channel, provenance=[cid], trust_tier=row["trust_tier"], sensitivity=sensitivity,
            metadata=attributes,
        )

    def _citation_rows(self, tenant: str, branch: str, ids, *, cur=None, dialogue=False, host_turns=False, dated=False):
        """Read access controls and lineage. Only turn readers request text."""
        if cur is None:
            with self._source_connection(tenant, branch, read=True) as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cursor:
                    bind_tenant(cursor, tenant)
                    return self._citation_rows(tenant, branch, ids, cur=cursor,
                                               dialogue=dialogue, host_turns=host_turns, dated=dated)
        turns = """ , e.actor, CASE WHEN e.actor IN ('user','assistant') THEN e.content END AS content,
                     CASE WHEN e.session_id IS NOT NULL THEN
                       COALESCE(NULLIF(e.metadata->>'_external_session_id',''), e.session_id::text) END AS session_id"""
        if dialogue == "user":
            turns = ", e.actor, CASE WHEN e.actor = 'user' THEN e.content END AS content"
        wanted = {cid: key for cid in ids if (key := _cid_bytes_or_none(cid)) is not None}
        cur.execute(
            f"""
            SELECT e.cid, t.name AS tenant_id, e.branch, e.trust_tier, e.sensitivity, e.capability_tags,
                   e.access_policy, e.source_type, e.metadata, e.document_segment_id,
                   COALESCE(NULLIF(e.metadata->>'_external_user_id',''), e.user_id::text) AS user_id
                   {", e.created_at" if dialogue is True or dated else ""}
                   {turns if dialogue else ", e.actor, e.content" if host_turns else ""}
            FROM evidence e JOIN tenants t ON t.id = e.tenant_id
            WHERE e.tenant_id = %s AND e.branch = %s AND e.cid = ANY(%s)
              AND NOT e.erased AND e.retired_at IS NULL
              {"AND e.actor = 'user' AND e.source_type = 'learning_turn'" if host_turns else ""}
            {"FOR SHARE OF e" if self._source_transaction_state() is not None else ""}
            """,
            (_stable_uuid("tenant", tenant), branch, list(wanted.values())),
        )
        found = {bytes(row["cid"]): row for row in cur}
        return {cid: {**found[key], "cid": cid} for cid, key in wanted.items() if key in found}

    def _assertion_hits(self, cur, rows, filt, channel, **kwargs):
        sources = _citation_page(self, filt["tenant_id"], filt.get("branch", "main"),
                                 (_bytes_list_to_cids(row["source_evidence_cids"]) for row in rows), cur=cur)
        for row in rows:
            hit = self._search_assertion_hit(row, filt, channel, sources, **kwargs)
            if hit is not None:
                yield hit

    def _search_assertion_hit(
        self, row: dict[str, Any], filt: dict[str, Any], channel: str, sources: Any, *,
        query: str | None = None, redaction_mode: bool = False,
    ) -> Hit | None:
        """Score only visible assertions whose current sources permit the requested use."""
        stored = channel == "postgres_pgvector"
        score = float(row.get("score") or 0.0)
        if stored and score <= 0:
            return None
        tenant, branch = filt["tenant_id"], filt.get("branch", "main")
        policy, sensitivity = row["access_policy"] or {}, int(row["sensitivity"])
        decision = may_read_item(
            item_tenant_id=tenant, sensitivity=sensitivity, access_policy=policy,
            context=filt, policy_max_sensitivity=self.policy.max_sensitivity, status=str(row["status"]),
        )
        if not decision.allowed:
            return None
        cids = _bytes_list_to_cids(row["source_evidence_cids"])
        scope = EmbeddingScope(row.get("embedding_partition") or "public")
        if not projection_sources_readable(
            sources, cids, tenant_id=tenant, branch=branch, filt=filt, policy=self.policy, embedding=scope,
        ):
            return None
        extra: dict[str, Any] = scope.restrictions(sensitivity, policy)
        if query is None:
            partition = scope.for_item(sensitivity, policy)
            if partition == "none" or (stored and not may_use_stored_embedding(
                decision=decision, sensitivity=sensitivity, access_policy=policy, embedding_partition=partition,
            )):
                return None
            extra.update(backend=self.adapters.embedding.name, embedding_dims=self.adapters.embedding.dims)
        elif channel == "postgres_fts":
            extra["backend"] = self.adapters.lexical_backend
        text, privacy = apply_statement_redactions(
            subject=str(row["subject"]), predicate=str(row["predicate"]), object_value=str(row["object"]),
            access_policy=policy, decision=decision,
        )
        confidence = float(row["confidence"])
        if query is None:
            score *= confidence
        elif channel != "postgres_fts":
            score = lexical_score(query, text) * confidence
            if not score > 0:
                return None
        else:
            score = float(row["weighted_score"] or 0.0)
            if decision.redacted or redaction_mode:
                visible = lexical_score(query, text)
                if visible > 0:
                    score = visible * confidence
                elif decision.redacted:
                    return None
        reality = self._projection_reality_monitoring_from_calibration(row["calibration"] or {})
        return Hit(
            id=str(row["id"]), kind="assertion", tenant_id=tenant, branch=row["branch"], text=text,
            score=score, channel=channel, provenance=cids, trust_tier=row["trust_tier"], sensitivity=sensitivity,
            metadata={
                "status": str(row["status"]), "confidence": confidence,
                "reality_class": reality["reality_class"], "reality_monitoring": reality,
                **assertion_epistemic_metadata(row.get("scope"), row["calibration"]),
                "created_at": iso_utc(row.get("transaction_time")), **extra,
                "last_accessed": row["last_accessed"].isoformat() if row["last_accessed"] else None,
                "access_count": row["access_count"], "privacy": privacy,
            },
        )

    def lexical_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]:
        tenant_id = str(filt.get("tenant_id") or "")
        if not tenant_id:
            return []
        branch = str(filt.get("branch", "main"))
        if (
            filt.get("query_mode") == "passages"
            and self.adapters.lexical_retriever is None
        ):
            return self._rank_passages(query, k, lambda: self._passage_rows(filt))
        if self.adapters.lexical_retriever is not None:
            return self._lexical_adapter_hits(query, k, filt, tenant_id, branch)
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        include_quarantined, max_trust, max_sensitivity = search_limits(filt, self.policy)
        caller_role = role_for_context(filt)
        if caller_role not in ROLE_RANK:
            return []
        if k <= 0:
            return []
        if any(_CJK_TOKEN.match(token) for token in tokenize(query)):
            # The 'english' tsvector keeps a CJK clause as one lexeme, so @@ never matches a
            # CJK token; scan in Python as the no-hit fallback already does.
            # shortcut: Python scan cost grows with the tenant; upgrade to a CJK-segmented tsvector if needed.
            return self._local_rank(query, k, filt, channel="postgres_lexical_fallback")
        redaction_mode = False
        higher_roles = [
            role_name
            for role_name, rank in ROLE_RANK.items()
            if rank > ROLE_RANK[caller_role]
        ]
        hits: list[Hit] = []
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                bind_tenant(cur, tenant_id, db_tenant_id)
                schema = self._ensure_evidence_schema(
                    cur, ("lexeme", *_ANCHOR_COLUMNS), projections=filt.get("include_synthesized"),
                )
                if higher_roles:
                    cur.execute(
                        """
                        SELECT
                          EXISTS(
                            SELECT 1 FROM evidence
                            WHERE tenant_id = %s AND branch = %s AND erased = false AND retired_at IS NULL
                              AND access_policy ? 'redact_fields'
                              AND lower(btrim(coalesce(access_policy->>'min_role_for_raw', ''))) = ANY(%s)
                          ) AS has_ev_redact,
                          EXISTS(
                            SELECT 1 FROM assertions
                            WHERE tenant_id = %s AND branch = %s AND status IN ('active', 'contested')
                              AND access_policy ? 'redact_fields'
                              AND lower(btrim(coalesce(access_policy->>'min_role_for_raw', ''))) = ANY(%s)
                          ) AS has_as_redact
                        """,
                        (db_tenant_id, branch, higher_roles) * 2,
                    )
                    redaction_mode = any((cur.fetchone() or {}).values())

                scope = (db_tenant_id, branch, max_trust, max_sensitivity)
                for key, score, pages, args, initial in (
                    ("cid", "score", _EVIDENCE_PAGES, (*scope, include_quarantined, bool(filt.get("_exclude_operational_evidence"))), max(4 * k, 128)),
                    ("id", "weighted_score", _ASSERTION_PAGES, scope, k),
                ):
                    start = len(hits)
                    limit = 2048 if redaction_mode else initial
                    cursor = ()
                    seen = set()
                    while True:
                        self._execute_hot_query(cur, pages[1 if cursor else 0], (query, *args, *cursor, limit))
                        rows = cur.fetchall()
                        more = len(rows) == limit
                        last = rows[-1] if more else None
                        if key == "cid":
                            # A complete page includes every simple query word. Add rare terms
                            # beyond the cutoff and sub-terms such as components of a file path.
                            if not cursor and not redaction_mode and (more or not re.fullmatch(r"[a-zA-Z0-9 ]+", query)):
                                terms = list(dict.fromkeys(bm25_query_tokens(query)))[:32]
                                self._execute_hot_query(cur, _TERM_ROWS, (terms, *args, max(k, 64)))
                                rows.extend(cur.fetchall())
                            for row in rows:
                                cid = row["cid"]
                                if cid in seen:
                                    continue
                                seen.add(cid)
                                hit = self._search_evidence_hit(
                                    row, filt, "postgres_fts", query=query, redaction_mode=redaction_mode,
                                )
                                if hit is not None:
                                    hits.append(hit)
                        else:
                            hits.extend(self._assertion_hits(
                                cur, rows, filt, "postgres_fts", query=query, redaction_mode=redaction_mode,
                            ))
                        if last is None or (not redaction_mode and len(hits) - start >= k):
                            break
                        clock = "created_at" if key == "cid" else "transaction_time"
                        cursor = (float(last[score] or 0.0), -last["trust_tier"], last[clock], last[key])
                        if not redaction_mode:
                            limit = min(max(limit * 4, 32), 2048)

                if bool(filt.get("include_synthesized", False)):
                    hits.extend(
                        self._synthesized_hits(
                            cur,
                            query=query,
                            db_tenant_id=db_tenant_id,
                            branch=branch,
                            max_trust=max_trust,
                            max_sensitivity=max_sensitivity,
                            filt=filt,
                            channel="postgres_fts", schema=schema,
                        )
                    )
        if not hits:
            return self._local_rank(query, k, filt, channel="postgres_lexical_fallback")
        return self._mark_retrieved_text_as_data(_rerank_lexical(query, hits, k))

    def vector_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]:
        tenant_id = str(filt.get("tenant_id") or "")
        adapters = self.adapters
        if k <= 0 or not tenant_id or not (adapters.reuse_stored_embeddings or adapters.embed_missing_on_read):
            return []
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        branch = filt.get("branch", "main")
        quarantine, trust, sensitivity = search_limits(filt, self.policy)
        args = (db_tenant_id, branch, trust, sensitivity)
        provider = adapters.embedding
        query_vec = embed_query(provider, query)
        # The schema stores VECTOR(1024). Other widths can still score readable text locally.
        reuse = adapters.reuse_stored_embeddings and len(query_vec) == 1024
        query_literal = _vector_literal(query_vec) if reuse else ""
        exclude_operational = bool(filt.get("_exclude_operational_evidence"))
        space = embedding_space_id(provider)
        hits, pending, bg = [], [], {}
        with self.connect() as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            bind_tenant(cur, tenant_id, db_tenant_id)
            if reuse:
                self._set_pgvector_hnsw_query_settings(cur, filt)
            tables = _PROJECTION_TABLES if filt.get("include_synthesized") else ()
            schema = self._catalog(
                cur, ("assertions", *tables), ("embedding", "embedding_space"), ("evidence_segment_vectors", *tables),
            ) if reuse or tables else set()
            stamp = "embedding_space" if reuse and "assertions.embedding_space" in schema else None
            for table, key, fields, condition, scope, model, created in (
                ("assertions", "id", _ASSERTION_FIELDS, _ASSERTION_SEARCH, args, stamp, "transaction_time"),
                ("evidence", "cid", _EVIDENCE_FIELDS + ", content_pointer, modality", _EVIDENCE_SEARCH,
                 (*args, quarantine, exclude_operational), "metadata->>'embedding_space'", "created_at"),
            ):
                compatible = f"({model} IS NULL OR {model} = %s)" if model else "TRUE"
                params = (*scope, space) if model else scope
                select = f"SELECT {fields}, embedding_partition"
                eligible = f"WHERE {condition} AND embedding_partition <> 'none'"
                if reuse:
                    sql = f"""{select}, embedding <=> q.vec AS distance
                        FROM {table} CROSS JOIN (SELECT %s::vector AS vec) q {eligible}
                        AND embedding IS NOT NULL AND {compatible}
                        ORDER BY embedding <=> q.vec, {key} LIMIT %s OFFSET %s"""
                    # A denied row must not use up a result slot. Read more only
                    # when the preceding page could still have positive matches.
                    found = {}
                    offset, size = 0, k
                    while True:
                        self._execute_hot_query(cur, sql, (query_literal, *params, size, offset))
                        rows = cur.fetchall()
                        for row in rows:
                            row["score"] = 1.0 - row["distance"] if row["distance"] is not None else 0.0
                        more = len(rows) == size and rows[-1]["score"] > 0
                        if key == "cid" and not offset and "evidence_segment_vectors" in schema:
                            rows = self._with_segment_rows(
                                cur, rows, query_literal, space=space, db_tenant_id=db_tenant_id, branch=branch,
                                max_trust=trust, max_sensitivity=sensitivity, include_quarantined=quarantine, k=k,
                                exclude_operational=exclude_operational,
                            )
                        for hit in self._dense_hits(cur, rows, filt, key, "postgres_pgvector"):
                            found.setdefault(hit.id, hit)
                        if not more or len(found) >= k:
                            break
                        offset += size
                        size = min(max(size * 4, 32), 2048)
                    hits.extend(found.values())
                if adapters.embed_missing_on_read:
                    # Never mix same-width vectors from different models. The
                    # fallback has a hard bound even during a model migration.
                    limit = _null_embedding_fallback_limit(k)
                    missing = f" AND (embedding IS NULL OR NOT {compatible})" if reuse else ""
                    cur.execute(
                        f"{select} FROM {table} {eligible}{missing} ORDER BY {created} DESC, {key} LIMIT %s",
                        (*(params if reuse else scope), limit + 1),
                    )
                    rows = cur.fetchall()
                    if len(rows) > limit:
                        logger.warning(
                            "postgres dense fallback capped: tenant=%s branch=%s observed_candidates=%s limit=%s",
                            tenant_id, branch, len(rows), limit,
                        )
                    for hit in self._dense_hits(cur, rows[:limit], filt, key, "postgres_dense_fallback"):
                        hit.metadata.update(
                            stored_embedding=False, stored_embedding_used=False,
                            null_embedding_candidates_observed=len(rows),
                            null_embedding_fallback_limit=limit, null_embedding_fallback_truncated=len(rows) > limit,
                        )
                        pending.append(hit)
                if key == "cid" and reuse and not is_hashing_embedding_provider(provider):
                    cur.execute(
                        f"""SELECT cid, source_type, metadata, sensitivity, access_policy, embedding_partition,
                            document_segment_id, metadata->>'_external_user_id' AS user_id,
                            1.0 - (embedding <=> %s::vector) AS score
                            FROM evidence {eligible} AND embedding IS NOT NULL AND {compatible} ORDER BY cid LIMIT %s""",
                        (query_literal, *params, DENSE_BACKGROUND_ROWS),
                    )
                    bg = dense_background(self._visible_background(cur.fetchall(), filt))
            if filt.get("include_synthesized"):
                hits.extend(self._synthesized_hits(
                    cur, query=query_vec, db_tenant_id=db_tenant_id, branch=branch, max_trust=trust,
                    max_sensitivity=sensitivity, filt=filt, schema=schema,
                ))
        if pending:
            vectors = embed_missing(provider, [(hit.text, hit.metadata.get("embedding_partition", "public"))
                                               for hit in pending])
            for hit, vector in zip(pending, vectors, strict=True):
                if vector is not None and (score := cosine(query_vec, vector)) > 0:
                    hit.score = score * hit.metadata.get("confidence", 1.0)
                    hits.append(hit)
        kept = sorted(hits, key=lambda item: item.score, reverse=True)[:k]
        for hit in kept:
            hit.metadata.update(bg)
        return self._mark_retrieved_text_as_data(kept)

    def _dense_hits(self, cur, rows, filt, key, channel):
        if key == "id":
            return self._assertion_hits(cur, rows, filt, channel)
        return filter(None, (self._search_evidence_hit(row, filt, channel) for row in rows))

    def _visible_background(self, rows, filt):
        for row in rows:
            access = self._search_evidence_access(row, filt)
            if access is not None and row["score"] is not None:
                cid, decision, partition = access
                if may_use_stored_embedding(
                    decision=decision, sensitivity=row["sensitivity"], access_policy=row["access_policy"],
                    embedding_partition=partition,
                ):
                    yield cid, float(row["score"])

    def _with_segment_rows(
        self,
        cur: Any,
        rows: list[dict[str, Any]],
        query_literal: str,
        *,
        space: str,
        db_tenant_id: Any,
        branch: str,
        max_trust: int,
        max_sensitivity: int,
        include_quarantined: bool,
        k: int,
        exclude_operational: bool = False,
    ) -> list[dict[str, Any]]:
        """Add each dense evidence row's best segment, plus rows found only through a segment.

        The segment's parent passes the same row filters as the query above; the caller
        applies the same custody checks, so a segment can only rank a row it may rank.
        """
        self._execute_hot_query(
            cur,
            f"""
            SELECT e.cid, e.branch, e.content, e.content_pointer, e.modality, e.metadata,
              e.trust_tier, e.sensitivity, e.access_policy, e.actor, e.source_type,
              e.document_segment_id, e.retired_at, e.created_at, e.metadata->>'_external_user_id' AS user_id,
              e.embedding_partition, 1.0 - (e.embedding <=> %s::vector) AS score,
              s.segment_index, s.char_start AS segment_char_start, s.char_end AS segment_char_end,
              s.segment_score
            FROM (
              SELECT DISTINCT ON (cid) cid, segment_index, char_start, char_end, segment_score
              FROM (
                SELECT v.cid, v.segment_index, v.char_start, v.char_end,
                  1.0 - (v.embedding <=> %s::vector) AS segment_score
                FROM evidence_segment_vectors v
                JOIN evidence p USING (tenant_id, branch, cid)
                WHERE v.tenant_id = %s AND v.branch = %s
                  AND (NOT %s OR p.source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL})
                  AND (NOT (p.metadata ? 'embedding_space') OR p.metadata->>'embedding_space' = %s)
                ORDER BY v.embedding <=> %s::vector
                LIMIT %s
              ) nearest
              ORDER BY cid, segment_score DESC, segment_index
            ) s
            JOIN evidence e ON e.tenant_id = %s AND e.branch = %s AND e.cid = s.cid
            WHERE e.erased = false AND e.retired_at IS NULL
              AND e.trust_tier <= %s AND e.sensitivity <= %s
              AND (%s OR NOT (e.metadata ? 'quarantine_reason'))
              AND NOT (
                e.metadata ? 'summary'
                AND (
                  lower(coalesce(e.metadata->'summary'->>'status', '')) IN ('retired', 'superseded', 'stale')
                  OR COALESCE((e.metadata->'summary') ? 'retired_at', false)
                  OR COALESCE((e.metadata->'summary') ? 'superseded_by', false)
                )
              )
              AND e.embedding IS NOT NULL
              AND e.embedding_partition <> 'none'
            """,
            (
                query_literal,
                query_literal,
                db_tenant_id,
                branch,
                exclude_operational,
                space,
                query_literal,
                max(1, k) * 4,
                db_tenant_id,
                branch,
                max_trust,
                max_sensitivity,
                include_quarantined,
            ),
        )
        merged = {bytes(row["cid"]): dict(row) for row in rows}
        for row in cur.fetchall():
            current = merged.setdefault(bytes(row["cid"]), dict(row))
            current.update(
                {key: row[key] for key in ("segment_index", "segment_char_start", "segment_char_end", "segment_score")}
            )
        return list(merged.values())

    def _synthesized_hits(
        self,
        cur: Any,
        *,
        query: str | list[float],
        db_tenant_id: str,
        branch: str,
        max_trust: int,
        max_sensitivity: int,
        filt: dict[str, Any],
        channel: str = "postgres_fts",
        schema: set[str] | None = None,
    ) -> list[Hit]:
        """Hydrate active projections with the same custody checks for both channels."""
        hits: list[Hit] = []
        pending: list[tuple[Hit, str]] = []
        vector = not isinstance(query, str)
        if schema is None:
            schema = self._catalog(cur, _PROJECTION_TABLES, ("embedding", "embedding_space"), _PROJECTION_TABLES)
        # Only fixed column lists and table names go into SQL. Keep vectors off the lexical path.
        for table, kind, fields in (
            ("observations", "observation",
             "observation_id, subject, topic, content, proof_quotes, standing, salience, contradiction_history"),
            ("knowledge_pages", "knowledge_page",
             "page_id, path, title, content_markdown, source_observation_ids, source_assertion_ids, tags, version"),
        ):
            if table not in schema:
                continue
            if vector:
                if f"{table}.embedding" in schema:
                    fields += ", embedding::text AS embedding_literal"
                if kind == "knowledge_page":
                    fields += ", maintenance"
                elif f"{table}.embedding_space" in schema:
                    fields += ", embedding_space"
            cur.execute(
                f"""
                SELECT {fields}, user_id, source_evidence_cids, status, trust_tier, sensitivity,
                       access_policy, created_at, updated_at
                FROM {table}
                WHERE tenant_id = %s AND branch = %s AND status = 'active'
                  AND trust_tier <= %s AND sensitivity <= %s
                """,
                (db_tenant_id, branch, max_trust, max_sensitivity),
            )
            rows = cur.fetchall()
            for row in rows:
                for field in ("proof_quotes", "contradiction_history", "tags", "maintenance"):
                    if isinstance(row.get(field), str):
                        row[field] = json.loads(row[field])
            if kind == "observation":
                rows, reader = observation_window(self, rows, filt, branch, cur=cur, db_tenant=db_tenant_id)
            else:
                reader = _citation_page(self, filt["tenant_id"], branch, (r["source_evidence_cids"] for r in rows), cur=cur)
            for row in rows:
                candidate = synthesized_candidate(self, row, kind, filt, branch, max_trust, max_sensitivity, reader=reader)
                if candidate is None:
                    continue
                hit, decision = candidate
                if isinstance(query, str):
                    hit.score = lexical_score(query, hit.text)
                    if hit.score > 0:
                        hit.channel = channel
                        hit.metadata["backend"] = self.adapters.lexical_backend
                        hits.append(hit)
                    continue

                partition = hit.metadata["embedding_partition"]
                if partition == "none":
                    continue
                policy = row.get("access_policy") or {}
                vec = _vector_from_literal(row.get("embedding_literal"))
                space = row.get("embedding_space")
                if kind == "knowledge_page":
                    maintenance = row.get("maintenance") or {}
                    if isinstance(maintenance, dict):
                        space = maintenance.get("embedding_space")
                        if vec is None and isinstance(maintenance.get("embedding"), list):
                            try:
                                vec = [float(v) for v in maintenance["embedding"]]
                            except (TypeError, ValueError):
                                vec = None
                stored = (
                    self.adapters.reuse_stored_embeddings and vec is not None and len(vec) == len(query)
                    and stored_vector_in_space(space, embedding_space_id(self.adapters.embedding))
                    and may_use_stored_embedding(
                        decision=decision, sensitivity=hit.sensitivity, access_policy=policy,
                        embedding_partition=partition,
                    )
                )
                if stored:
                    hit.score = cosine(query, vec)
                    if hit.score <= 0:
                        continue
                elif self.adapters.embed_missing_on_read and may_embed_item(
                    sensitivity=hit.sensitivity, access_policy=policy, status="active",
                ):
                    pending.append((hit, partition))
                else:
                    continue
                hit.channel = "postgres_pgvector" if stored else "postgres_dense_fallback"
                hit.metadata.update(
                    stored_embedding=stored, backend=self.adapters.embedding.name,
                    embedding_dims=self.adapters.embedding.dims,
                )
                hits.append(hit)
        if pending:
            vectors = embed_missing(self.adapters.embedding, [(hit.text, part) for hit, part in pending])
            for (hit, _), vec in zip(pending, vectors, strict=True):
                hit.score = cosine(query, vec) if vec is not None else 0.0
            hits = [hit for hit in hits if hit.score > 0]
        return hits

    def _compute_graph_ppr(self, seeds, k, *, as_of, tenant_id, branch, filt, limit=None):
        graph_filter = filt
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        moment = parse_dt(as_of) or utc_now()
        if self.adapters.graph_retriever is not None and tenant_id:
            return self._graph_adapter_hits(seeds, k, moment, graph_filter)
        seed_set = {seed.lower() for seed in seeds}
        include_quarantined, max_trust, max_sensitivity = search_limits(graph_filter, self.policy)
        with self.connect() as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            if bind_tenant(cur, tenant_id, db_tenant_id) is None:
                return []
            cur.execute(f"""
                SELECT id, branch, source, predicate, target, confidence, valid_from, valid_to,
                       source_evidence_cids, access_policy
                FROM relations WHERE tenant_id = %s AND branch = %s AND status = 'active'
                  AND valid_from <= %s AND (valid_to IS NULL OR valid_to > %s)
                  AND (expired_at IS NULL OR expired_at > %s)
                ORDER BY {self._relation_insertion_order(cur)}
            """, (db_tenant_id, branch, moment, moment, moment))
            rows = cur.fetchall()
            source_ids = {cid for row in rows for cid in row["source_evidence_cids"] or () if cid}
            if not source_ids:
                return []
            evidence = self._graph_evidence(cur, db_tenant_id, branch, source_ids)

        graph = RelationGraph()
        # Many edges on one document cite exactly the same inputs. Share one
        # access verdict per ordered group and request, never between readers.
        checked = {}
        for row in rows:
            cids = tuple(row["source_evidence_cids"] or ())
            if not cids or not all(cids):
                continue
            if cids not in checked:
                checked[cids] = self._relation_hit_security_from_rows(
                    _bytes_list_to_cids(cids), evidence, include_quarantined=include_quarantined, max_trust=max_trust,
                    max_sensitivity=max_sensitivity, access_context=graph_filter, corroborate=False,
                )
            security = checked[cids]
            if security is None:
                continue
            decision = may_read_item(
                item_tenant_id=tenant_id, sensitivity=security["sensitivity"], access_policy=row["access_policy"],
                context=graph_filter, policy_max_sensitivity=self.policy.max_sensitivity, status="active",
            )
            if decision.allowed:
                graph.add(_row_to_relation(row, tenant_id), branch, decision, security)
        hits, _ = graph.search(seed_set, k, backend=self.adapters.graph_backend, limit=limit)
        return self._mark_retrieved_text_as_data(hits)

    _graph_live_key = "current"

    @classmethod
    def _graph_schema(cls, cur, *, create=False):
        # Old stores without the source change triggers always use a live traversal.
        cur.execute(f"""
            SELECT to_regclass('memory_source_revisions') IS NOT NULL AND
                {_source_triggers('evidence', 'relations')} = 2,
                EXISTS (SELECT FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
                        WHERE c.oid = to_regclass('graph_ppr_cache') AND c.relrowsecurity AND c.relforcerowsecurity
                          AND a.attname = 'cache_depth' AND NOT a.attisdropped)
        """)
        revisions, ready = cur.fetchone()
        if revisions and not ready and create:
            cls._ensure_graph_ppr_cache_schema(cur)
            ready = True
        return revisions and ready

    @staticmethod
    def _graph_revision(cur, tenant):
        cur.execute("SELECT revision FROM memory_source_revisions WHERE tenant_id = %s", (tenant,))
        row = cur.fetchone()
        return row[0] if row else 0

    def _relations_fingerprint(self, tenant_id, branch):
        self.ensure_tenant_and_branch(tenant_id, branch)
        with self._tenant_cursor(tenant_id) as (cur, tenant):
            if tenant is None or not self._graph_schema(cur, create=True):
                return None
            revision = self._graph_revision(cur, tenant)
            # Include the clocks of indirect sources. Project only time boundaries.
            cur.execute("""
                SELECT valid_from, LEAST(valid_to, expired_at), access_policy->>'expires_at', NULL, NULL
                FROM relations WHERE tenant_id = %s AND branch = %s
                UNION ALL
                SELECT NULL, NULL, access_policy->>'expires_at', metadata->>'expires_at', metadata->>'valid_until'
                FROM evidence WHERE tenant_id = %s AND branch = %s
                  AND (access_policy ? 'expires_at' OR metadata ?| ARRAY['expires_at','valid_until'])
            """, (tenant, branch, tenant, branch))
            return self._graph_stamp(revision, cur)

    def _graph_payload(self, tenant_id, branch, seed_hash, key):
        with self._tenant_cursor(tenant_id) as (cur, tenant):
            if tenant is None or not self._graph_schema(cur):
                return None
            cur.execute("""
                SELECT c.relation_fingerprint, c.cache_depth, c.hits, coalesce(r.revision, 0)
                FROM graph_ppr_cache c LEFT JOIN memory_source_revisions r USING (tenant_id)
                WHERE c.tenant_id = %s AND c.branch = %s AND c.seed_hash = %s AND c.as_of_key = %s
            """, (tenant, branch, seed_hash, key))
            return cur.fetchone()

    def _publish_graph(self, tenant, branch, seed_hash, key, stamp, k, seeds, as_of, hits):
        with self._tenant_cursor(tenant, write=True) as (cur, db_id):
            if db_id is None or not self._graph_current(stamp, self._graph_revision(cur, db_id)):
                return False
            cur.execute("""
                INSERT INTO graph_ppr_cache (tenant_id, branch, seed_hash, as_of_key, as_of,
                    relation_fingerprint, cache_depth, hits, refreshed_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
                ON CONFLICT (tenant_id, branch, seed_hash, as_of_key)
                DO UPDATE SET as_of = EXCLUDED.as_of, relation_fingerprint = EXCLUDED.relation_fingerprint,
                    cache_depth = EXCLUDED.cache_depth, hits = EXCLUDED.hits, refreshed_at = now()
            """, (db_id, branch, seed_hash, key, parse_dt(as_of), stamp, k, self._jsonb(hits)))
            return True

    def as_of(
        self,
        subject: str,
        predicate: str,
        t: datetime,
        tenant_id: str | None = None,
        branch: str = "main",
    ) -> list[Assertion]:
        moment = t.astimezone(UTC) if t.tzinfo else t.replace(tzinfo=UTC)
        if not tenant_id:
            raise ValueError("PostgresEngine.as_of requires tenant_id")
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                db_tenant_id = bind_tenant(cur, tenant_id)
                cur.execute(
                    """
                    SELECT a.*, t.name AS tenant_name
                    FROM assertions a
                    JOIN tenants t ON t.id = a.tenant_id
                    WHERE a.tenant_id = %s AND a.branch = %s AND a.subject = %s AND a.predicate = %s
                      AND a.valid_from <= %s AND (a.valid_to IS NULL OR a.valid_to > %s)
                      AND a.status IN ('active', 'superseded', 'contested')
                    ORDER BY a.valid_from ASC, a.id ASC
                    """,
                    (db_tenant_id, branch, subject, predicate, moment, moment),
                )
                return [_row_to_assertion(row) for row in cur.fetchall()]

    def tenant_fact_is_current(self, tenant_id: str, branch: str, subject: str, predicate: str,
                               obj: str | None = None) -> bool:
        """Local's keyed read: a current unowned, unscoped fact in the whole predicate group."""
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        current = ("FROM assertions a JOIN tenants t ON t.id = a.tenant_id "
                   "WHERE a.tenant_id = %s AND a.branch = %s AND a.subject = %s AND a.user_id IS NULL "
                   "AND a.status IN ('active', 'contested')")
        params = (db_tenant_id, branch, subject)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                bind_tenant(cur, tenant_id, db_tenant_id)
                cur.execute(f"SELECT DISTINCT a.predicate {current}", params)
                spellings = predicate_group_spellings(predicate, (row["predicate"] for row in cur.fetchall()))
                if not spellings:
                    return False
                cur.execute(f"SELECT a.*, t.name AS tenant_name {current} AND a.predicate = ANY(%s)",
                            (*params, spellings))
                return any(tenant_fact_holds(_row_to_assertion(row), predicate, obj) for row in cur.fetchall())

    #: explain["channels"] key names consumed by the shared pipeline.
    retrieval_explain_channel_keys: tuple[str, str, str] = (
        "postgres_dense",
        "postgres_lexical",
        "postgres_graph_ppr",
    )

    def stored_embedding_dims(self) -> int | None:
        widths: dict[int, int] = {}
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                cur.execute("SELECT id FROM tenants ORDER BY name")
                tenant_rows = list(cur.fetchall())
                for tenant_row in tenant_rows:
                    self._set_tenant(cur, tenant_row["id"])
                    cur.execute(
                        """
                        SELECT vector_dims(embedding) AS dims, COUNT(*) AS cnt
                        FROM (
                            SELECT embedding
                            FROM evidence
                            WHERE tenant_id = %s
                              AND embedding IS NOT NULL
                              AND COALESCE(metadata->>'media_embedding', '') IN ('', 'false', 'null')
                            ORDER BY created_at DESC
                            LIMIT 256
                        ) AS recent
                        GROUP BY 1
                        """,
                        (tenant_row["id"],),
                    )
                    for row in cur.fetchall():
                        if row["dims"] is not None:
                            d = int(row["dims"])
                            widths[d] = widths.get(d, 0) + int(row["cnt"])
        if not widths:
            return None
        return max(widths.items(), key=lambda item: item[1])[0]

    def _review_evidence(self, tenant_id, review: EvidenceReview):
        if review.cid is not None and _cid_bytes_or_none(review.cid) is None:
            return
        tenant = _stable_uuid("tenant", tenant_id)
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                bind_tenant(cur, tenant_id, tenant)
                cur.execute(*review.select(tenant, postgres=True))
                for row in cur:
                    row["user_id"] = _projection_owner(row)
                    row.pop("external_user_id")
                    row["content"] = row["content"] or ""
                    if "cid" in row:
                        row["cid"] = _bytes_to_cid(row["cid"])
                        row["created_at"] = dt_to_json(row["created_at"])
                    if "metadata" in row:
                        row["tenant_id"] = tenant_id
                        row["metadata"] = _public_evidence_metadata(_evidence_metadata(row["metadata"]))
                    yield row

    def main_evidence(self, tenant_id: str) -> list[Evidence]:
        return self._read_main_evidence(tenant_id)

    def _read_main_evidence(self, tenant_id, *, witnesses=False):
        fields = TEXT_EVIDENCE_FIELDS + ", e.created_at" if witnesses else "e.*"
        scope = f"AND e.source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL} " if witnesses else ""
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                cur.execute(
                    f"SELECT {fields}, t.name AS tenant_name FROM evidence e JOIN tenants t ON t.id = e.tenant_id "
                    "WHERE e.tenant_id = %s AND e.branch = 'main' AND NOT e.erased AND e.retired_at IS NULL "
                    f"{scope}ORDER BY e.created_at, e.cid", (bind_tenant(cur, tenant_id),),
                )
                return [_row_to_evidence(row, _bytes_to_cid(row["cid"])) for row in cur]

    def set_calibration(self, calibration: CalibrationSet) -> None:
        db_tenant_id = _stable_uuid("tenant", calibration.tenant_id)
        with self.connect() as conn:
            with conn.cursor() as cur:
                self._ensure_tenant_and_branch_cursor(cur, calibration.tenant_id, "main", "protected")
                cur.execute(
                    """
                    INSERT INTO conformal_calibration(tenant_id, memory_type, scores, target_coverage, updated_at)
                    VALUES (%s, %s, %s, %s, now())
                    ON CONFLICT (tenant_id, memory_type)
                    DO UPDATE SET scores = EXCLUDED.scores,
                                  target_coverage = EXCLUDED.target_coverage,
                                  updated_at = now()
                    """,
                    (
                        db_tenant_id,
                        calibration.memory_type,
                        list(calibration.scores),
                        calibration.target_coverage,
                    ),
                )
                self._audit(
                    cur,
                    db_tenant_id,
                    "engine",
                    "set_calibration",
                    None,
                    {
                        "memory_type": calibration.memory_type,
                        "scores": len(calibration.scores),
                    },
                )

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
        canonical = canonical.strip() or "unknown-entity"
        incoming_access_policy = validate_access_policy(
            access_policy if access_policy is not None else {"tenant": tenant_id},
            tenant_id=tenant_id,
            location="entity.access_policy",
        )
        aliases = sorted(
            {canonical, *([" ".join(alias.split())] if alias and alias.strip() else [])}
        )
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                db_tenant_id = self._ensure_tenant_and_branch_cursor(cur, tenant_id)
                self._ensure_entity_registry_schema(cur)
                # Serialize the policy read with its merge-upsert across connections.
                self._lock_working_tenant(cur, "entity|" + "|".join([db_tenant_id, canonical]))
                erased = self._erased_on(cur, db_tenant_id, "main", source_evidence_cids or [])
                if (source_evidence_cids := live_entity_sources(source_evidence_cids, erased)) is None:
                    return {}  # every source is erased: forget removed what this stale write would bring back
                cur.execute(
                    """
                    SELECT access_policy
                    FROM entities
                    WHERE tenant_id = %s AND canonical = %s
                    """,
                    (db_tenant_id, canonical),
                )
                existing = cur.fetchone()
                if existing is None:
                    effective_access_policy = incoming_access_policy
                else:
                    current_access_policy = validate_access_policy(
                        dict(existing["access_policy"] or {}),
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
                cur.execute(
                    """
                    INSERT INTO entities(
                      tenant_id, canonical, type, summary, source_evidence_cids,
                      access_policy, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, now())
                    ON CONFLICT (tenant_id, canonical)
                    DO UPDATE SET
                      type = COALESCE(NULLIF(entities.type, ''), EXCLUDED.type),
                      summary = COALESCE(EXCLUDED.summary, entities.summary),
                      source_evidence_cids = COALESCE((
                        SELECT array_agg(DISTINCT cid)
                        FROM unnest(entities.source_evidence_cids || EXCLUDED.source_evidence_cids) AS cid
                      ), '{}'::bytea[]),
                      access_policy = EXCLUDED.access_policy,
                      updated_at = now()
                    RETURNING id, canonical, type, summary, salience, source_evidence_cids, access_policy, updated_at
                    """,
                    (
                        db_tenant_id,
                        canonical,
                        entity_type,
                        summary,
                        _cid_list_to_bytes(source_evidence_cids or []),
                        self._jsonb(effective_access_policy),
                    ),
                )
                row = cur.fetchone()
                for alias_value in aliases:
                    cur.execute(
                        """
                        INSERT INTO entity_aliases(tenant_id, alias, entity_id)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (tenant_id, alias) DO UPDATE SET entity_id = EXCLUDED.entity_id
                        """,
                        (db_tenant_id, alias_value, row["id"]),
                    )
                self._audit(
                    cur,
                    db_tenant_id,
                    "engine",
                    "register_entity",
                    str(row["id"]),
                    {"canonical": canonical},
                )
        return {
            "id": str(row["id"]),
            "tenant_id": tenant_id,
            "canonical": row["canonical"],
            "type": row["type"],
            "summary": row["summary"],
            "salience": float(row["salience"]),
            "aliases": aliases,
            "source_evidence_cids": _bytes_list_to_cids(row["source_evidence_cids"]),
            "access_policy": dict(row["access_policy"] or {}),
            "updated_at": dt_to_json(row["updated_at"]),
        }

    def _calibration_for(
        self, tenant_id: str, memory_type: str
    ) -> CalibrationSet | None:
        # Another client can recalibrate or clear the tenant between reads.
        with self.connect() as conn, conn.cursor() as cur:
            db_tenant_id = bind_tenant(cur, tenant_id)
            cur.execute(
                # Keep the result types stable for prepared statements across the REAL upgrade.
                """SELECT CASE WHEN pg_typeof(scores) = 'real[]'::regtype THEN scores::text::float8[]
                               ELSE scores::float8[] END,
                          CASE WHEN pg_typeof(target_coverage) = 'real'::regtype THEN target_coverage::text::float8
                               ELSE target_coverage::float8 END
                   FROM conformal_calibration WHERE tenant_id = %s AND memory_type = %s""",
                (db_tenant_id, memory_type), binary=True, prepare=self._prepare_hot_queries,
            )
            row = cur.fetchone()
        return CalibrationSet(tenant_id, memory_type, *row) if row else None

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
        db_tenant_id = _stable_uuid("tenant", tid)
        with self.connect() as conn:
            with conn.cursor() as cur:
                self._ensure_tenant_and_branch_cursor(cur, tid, "main", "protected")
                self._ensure_isotonic_calibrators_schema(cur)
                cur.execute(
                    """
                    INSERT INTO isotonic_calibrators(tenant_id, memory_type, knots_x, knots_y, updated_at)
                    VALUES (%s, %s, %s, %s, now())
                    ON CONFLICT (tenant_id, memory_type)
                    DO UPDATE SET knots_x = EXCLUDED.knots_x,
                                  knots_y = EXCLUDED.knots_y,
                                  updated_at = now()
                    """,
                    (
                        db_tenant_id,
                        mt,
                        list(calibrator.knots_x),
                        list(calibrator.knots_y),
                    ),
                )
                self._audit(
                    cur,
                    db_tenant_id,
                    "engine",
                    "set_isotonic_calibrator",
                    None,
                    {
                        "memory_type": mt,
                        "knots": len(calibrator.knots_x),
                    },
                )

    def _isotonic_for(
        self, tenant_id: str, memory_type: str = "fact"
    ) -> IsotonicCalibrator | None:
        db_tenant_id = _stable_uuid("tenant", str(tenant_id))
        with self.connect() as conn, conn.cursor() as cur:
            if not self._relation_exists(cur, "isotonic_calibrators"):
                return None
            bind_tenant(cur, str(tenant_id), db_tenant_id)
            cur.execute(
                "SELECT knots_x, knots_y FROM isotonic_calibrators WHERE tenant_id = %s AND memory_type = %s",
                (db_tenant_id, str(memory_type or "fact")), binary=True, prepare=self._prepare_hot_queries,
            )
            row = cur.fetchone()
        return IsotonicCalibrator(*row) if row else None

    def _record_retrieval_access(self, hits: list[Hit]) -> dict[str, int]:
        scoped = []
        for (tenant, branch), (counts, cids) in retrieval_access_refs(hits).items():
            ids = [uid for item in counts.elements() if (uid := _uuid_or_none(item)) is not None]
            evidence = {key for cid in cids if (key := _cid_bytes_or_none(cid)) is not None}
            if ids or evidence:
                scoped.append((_stable_uuid("tenant", tenant), branch, ids, evidence))
        if not scoped:
            return {"assertions": 0, "evidence": 0}
        touched_assertions = touched_evidence = 0
        with self.connect() as conn:
            with conn.cursor() as cur:
                for db_tenant_id, branch, ids, evidence_cids in scoped:
                    bind_tenant(cur, tenant, db_tenant_id)
                    if ids:
                        cur.execute(
                            """
                            WITH visits AS (
                              SELECT id, count(*) AS n FROM unnest(%s::uuid[]) AS refs(id) GROUP BY id
                            )
                            UPDATE assertions AS a
                            SET last_accessed = now(), access_count = a.access_count + visits.n
                            FROM visits WHERE a.tenant_id = %s AND a.branch = %s AND a.id = visits.id
                            RETURNING visits.n, a.source_evidence_cids
                            """,
                            (ids, db_tenant_id, branch),
                        )
                        for count, sources in cur:
                            touched_assertions += count
                            evidence_cids.update(bytes(cid) for cid in sources or () if cid)
                    if not evidence_cids:
                        continue
                    # One in-database patch of the two counters: a read-modify-write
                    # of the whole document reverts concurrent metadata patches.
                    cur.execute(
                        """
                        UPDATE evidence
                        SET metadata = jsonb_set(
                            metadata, '{lifecycle}',
                            CASE WHEN jsonb_typeof(metadata->'lifecycle') = 'object'
                                 THEN metadata->'lifecycle' ELSE '{}'::jsonb END
                            || jsonb_build_object(
                                'access_count',
                                CASE WHEN jsonb_typeof(metadata->'lifecycle'->'access_count') = 'number'
                                     THEN trunc((metadata->'lifecycle'->>'access_count')::numeric)
                                     ELSE 0 END + 1,
                                'last_accessed', %s::text))
                        WHERE tenant_id = %s AND branch = %s AND NOT erased AND cid = ANY(%s::bytea[])
                        """,
                        (utc_now().isoformat(), db_tenant_id, branch, list(evidence_cids)),
                    )
                    touched_evidence += max(cur.rowcount or 0, 0)
        return {"assertions": touched_assertions, "evidence": touched_evidence}

    @classmethod
    def _classify_evidence_row_reality(
        cls, row: dict[str, Any], metadata: dict[str, Any]
    ) -> str:
        return classify_source(
            str(row.get("actor") or ""), str(row.get("source_type") or ""),
            int(row.get("trust_tier") or 0), metadata,
        )

    @staticmethod
    def _graph_evidence(cur, tenant, branch, ids, *, adapter=False):
        extra = ", source_identity, content_pointer, capability_tags" if adapter else ""
        cur.execute(f"""
            SELECT cid, metadata, trust_tier, sensitivity, access_policy, erased, actor, source_type,
                   document_segment_id, retired_at, metadata->>'_external_user_id' AS user_id {extra}
            FROM evidence WHERE tenant_id = %s AND branch = %s AND cid = ANY(%s::bytea[])
        """, (tenant, branch, list(ids)))
        return {_bytes_to_cid(row["cid"]): row for row in cur}

    def _graph_adapter_security(self, groups, context):
        quarantine, trust, sensitivity = search_limits(context, self.policy)
        ids = {raw for group in groups for cid in group if (raw := _cid_bytes_or_none(cid)) is not None}
        if not ids:
            return {}
        try:
            with self.connect() as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                tenant = bind_tenant(cur, context["tenant_id"])
                if tenant is None:
                    return {}
                evidence = self._graph_evidence(cur, tenant, context["branch"], ids, adapter=True)
        except (PostgresUnavailableError, self._psycopg.Error):
            return {}
        for cids in groups:
            groups[cids] = self._relation_hit_security_from_rows(
                cids, evidence, include_quarantined=quarantine, max_trust=trust,
                max_sensitivity=sensitivity, access_context=context,
            )
        return groups

    def _relation_hit_security_from_rows(
        self,
        source_cids: Sequence[str],
        evidence_by_cid: dict[str, dict[str, Any]],
        *,
        include_quarantined: bool,
        max_trust: int,
        max_sensitivity: int,
        access_context: dict[str, Any],
        corroborate: bool = True,
    ) -> dict[str, Any] | None:
        if not source_cids:
            return None

        source_rows: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        for cid in source_cids:
            row = evidence_by_cid.get(cid)
            if row is None or bool(row.get("erased")):
                return None
            metadata = row.get("metadata", {})
            if not isinstance(metadata, dict):
                return None
            if not include_quarantined and metadata.get("quarantine_reason"):
                return None
            if is_retired_summary_metadata(metadata):
                return None
            context = dict(access_context or {})
            tenant_id = str(context.get("tenant_id") or "")
            branch = str(context.get("branch") or "main")
            if not derived_evidence_readable(
                self,
                {**row, "cid": cid, "tenant_id": tenant_id, "branch": branch},
                tenant_id=tenant_id,
                branch=branch,
                filt={
                    **context,
                    "include_quarantined": include_quarantined,
                    "max_trust_tier": max_trust,
                    "max_sensitivity": max_sensitivity,
                },
                policy=self.policy,
            ):
                return None
            decision = may_read_item(
                item_tenant_id=str(
                    access_context.get("tenant_id") if access_context else ""
                ),
                sensitivity=int(row.get("sensitivity") or 0),
                access_policy=dict(row.get("access_policy") or {}),
                context=access_context or {},
                policy_max_sensitivity=self.policy.max_sensitivity,
                erased=bool(row.get("erased")),
            )
            if not decision.allowed or decision.redacted:
                return None
            source_rows.append((cid, row, metadata))

        trust_tier = max(int(row.get("trust_tier") or 0) for _, row, _ in source_rows)
        sensitivity = max(int(row.get("sensitivity") or 0) for _, row, _ in source_rows)
        if trust_tier > max_trust or sensitivity > max_sensitivity:
            return None

        reality_classes = [
            self._classify_evidence_row_reality(row, metadata)
            for _, row, metadata in source_rows
        ]
        corroboration = independent_corroboration_report_from_evidence(
            [pg_source(row, cid) for cid, row, _ in source_rows]
        ) if corroborate else None
        return {
            "trust_tier": trust_tier,
            "sensitivity": sensitivity,
            "reality_class": self._aggregate_reality_classes(reality_classes),
            "source_evidence_status": "source_evidence_visible",
            "independent_corroboration": corroboration,
            "source_evidence_security": [
                {
                    "cid": cid,
                    "trust_tier": int(row.get("trust_tier") or 0),
                    "sensitivity": int(row.get("sensitivity") or 0),
                    "reality_class": reality,
                    "access_policy_enforced": True,
                }
                for (cid, row, _), reality in zip(source_rows, reality_classes, strict=True)
            ],
        }

    def _standing_reports(self, tenant_id, branch, groups):
        if any(groups):
            try:
                with self.connect() as conn:
                    with conn.cursor() as cur:
                        tenant = bind_tenant(cur, tenant_id)
                        return AssertionSources(cur, tenant, branch, postgres=True).standing_reports(groups)
            except Exception:
                # A read or policy failure must never grant the adapter's claimed authority.
                logger.warning("Standing source read failed, withholding corroboration")
        return (self._independent_corroboration_report_from_evidence([]) for _ in groups)

    def explain(
        self, query: str, tenant_id: str, branch: str = "main"
    ) -> dict[str, Any]:
        return self.deep_search(query, tenant_id, branch=branch).to_dict()

    def _forget(
        self, tenant_id: str, cid: str, branch: str, requested_by: str, erasure_mode: ErasureMode | str,
        *, owner_id: str | None = None,
    ) -> dict[str, Any]:
        mode = ErasureMode(erasure_mode)
        cid_bytes = _cid_bytes_or_none(cid)
        if cid_bytes is None:
            # A hit ID can be a UUID. Let the facade resolve its source evidence.
            return {"erased": False, "reason": "evidence_not_found", "cid": cid, "erasure_mode": mode.value}
        cid = cid_bytes.hex()
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        propagated: dict[str, Any] = {
            "retracted_assertions": [],
            "trimmed_assertions": [],
            "retracted_preferences": [],
            "trimmed_preferences": [],
            "expired_relations": [],
            "trimmed_relations": [],
            "removed_entities": [],
            "trimmed_entities": [],
            "expired_working_memory": [],
            "removed_working_memory": [],
            "removed_intentions": [],
            "erased_derived_evidence": [],
            "retained_derived_evidence": [],
            "trimmed_derived_evidence": [],
            "retracted_observations": [],
            "erased_knowledge_pages": [],
        }
        with self._source_connection(tenant_id, branch) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                bind_tenant(cur, tenant_id, db_tenant_id)
                self._lock_working_tenant(cur, tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                cur.execute(
                    """
                    SELECT cid, source_type, trust_tier, capability_tags, user_id,
                           metadata->>'_external_user_id' AS external_user_id
                    FROM evidence
                    WHERE tenant_id = %s AND branch = %s AND cid = %s
                    """,
                    (db_tenant_id, branch, cid_bytes),
                )
                evidence_row = cur.fetchone()
                if not evidence_row or (owner_id is not None and owner_id != _projection_owner(evidence_row)):
                    return self._forget_miss(tenant_id, cid, mode, absent=evidence_row is None)
                cur.execute(
                    """
                    SELECT cid, metadata, source_type FROM evidence
                    WHERE tenant_id = %s AND branch = %s AND NOT erased AND cid <> %s AND metadata ?| %s
                    """,
                    (db_tenant_id, branch, cid_bytes, sorted(EVIDENCE_LINEAGE_KEYS)),
                )
                derived_cids, retained_metadata, cascade = prepare_evidence_erasure(
                    cid, ((_bytes_to_cid(r["cid"]), r["metadata"], r["source_type"]) for r in cur),
                    mode, requested_by, byte_keys=True,
                )
                affected_cids = {cid, *derived_cids}
                affected_cid_bytes = [cid_bytes, *map(_cid_to_bytes, derived_cids)]
                propagated["erased_derived_evidence"] = derived_cids
                propagated["retained_derived_evidence"] = sorted(retained_metadata)
                propagated["trimmed_derived_evidence"] = list(
                    propagated["retained_derived_evidence"]
                )
                cur.execute(
                    """
                    SELECT item_id
                    FROM working_memory
                    WHERE tenant_id = %s AND evidence_ids && %s
                    ORDER BY item_id
                    """,
                    (db_tenant_id, affected_cid_bytes),
                )
                working_item_ids = [str(row["item_id"]) for row in cur.fetchall()]
                propagated["standing_cascade"] = cascade
                if mode is ErasureMode.HARD_DELETE_LEGAL and requested_by != "legal":
                    minimum = self.policy.min_corroboration_for_delete
                    cur.execute(
                        """
                        SELECT id, source_evidence_cids
                        FROM assertions
                        WHERE tenant_id = %s
                          AND branch = %s
                          AND status = 'active'
                          AND source_evidence_cids && %s
                        """,
                        (db_tenant_id, branch, affected_cid_bytes),
                    )
                    blocking: list[str] = []
                    for row in cur.fetchall():
                        sources = set(_bytes_list_to_cids(row["source_evidence_cids"]))
                        if (
                            sources
                            and sources <= affected_cids
                            and len(sources) < minimum
                        ):
                            blocking.append(str(row["id"]))
                    if blocking:
                        return {
                            "erased": False,
                            "reason": "min_corroboration_for_delete",
                            "cid": cid,
                            "erasure_mode": mode.value,
                            "min_corroboration_for_delete": minimum,
                            "blocking_assertions": blocking,
                        }
                if mode is ErasureMode.HARD_DELETE_LEGAL:
                    cur.execute(
                        """
                        DELETE FROM working_memory
                        WHERE tenant_id = %s AND evidence_ids && %s
                        """,
                        (db_tenant_id, affected_cid_bytes),
                    )
                    propagated["removed_working_memory"] = working_item_ids
                else:
                    cur.execute(
                        """
                        UPDATE working_memory
                        SET content = '', status = 'expired',
                            trust_tier = 0, capability_tags = '{}', sensitivity = 0,
                            evidence_ids = '{}', access_policy = '{}'::jsonb,
                            metadata = '{}'::jsonb,
                            expired_at = COALESCE(expired_at, clock_timestamp())
                        WHERE tenant_id = %s AND evidence_ids && %s
                        """,
                        (db_tenant_id, affected_cid_bytes),
                    )
                    propagated["expired_working_memory"] = working_item_ids
                if mode is ErasureMode.HARD_DELETE_LEGAL:
                    cur.execute(
                        """
                        DELETE FROM evidence
                        WHERE tenant_id = %s AND branch = %s AND cid = ANY(%s)
                        RETURNING cid
                        """,
                        (db_tenant_id, branch, affected_cid_bytes),
                    )
                else:
                    self._ensure_evidence_schema(cur, _ANCHOR_COLUMNS)
                    cur.execute(
                        """
                        UPDATE evidence
                        SET content = '', erased = true, embedding = NULL, temporal_lexeme = NULL
                        WHERE tenant_id = %s AND branch = %s AND cid = ANY(%s)
                        RETURNING cid, metadata
                        """,
                        (db_tenant_id, branch, affected_cid_bytes),
                    )
                    for erased_row in list(cur.fetchall()):
                        cur.execute(
                            "UPDATE evidence SET metadata = %s WHERE tenant_id = %s AND branch = %s AND cid = %s",
                            (
                                self._jsonb(erased_metadata(erased_row["metadata"])),
                                db_tenant_id,
                                branch,
                                erased_row["cid"],
                            ),
                        )
                self._scrub_knowledge(cur, db_tenant_id, branch, affected_cids, models=True)
                self._scrub_document_records(cur, db_tenant_id, branch, affected_cids)
                # Observations (any status) citing an affected source: retract and blank.
                self._ensure_observations_schema(cur)
                propagated["retracted_observations"] = erase_observations_sql(
                    cur, db_tenant_id, branch, affected_cids, postgres=True, clear=self._clear_observation_vector(cur),
                )
                for retained_cid, metadata in retained_metadata.items():
                    cur.execute(
                        """
                        UPDATE evidence
                        SET metadata = %s
                        WHERE tenant_id = %s AND branch = %s AND cid = %s
                        """,
                        (self._jsonb(metadata), db_tenant_id, branch, _cid_to_bytes(retained_cid)),
                    )
                dependent_relations = set()
                cur.execute(
                    """
                    SELECT id, source_evidence_cids, calibration, subject, predicate, object
                    FROM assertions
                    WHERE tenant_id = %s AND branch = %s AND source_evidence_cids && %s
                    """,
                    (db_tenant_id, branch, affected_cid_bytes),
                )
                for row in cur.fetchall():
                    original_sources = _bytes_list_to_cids(row["source_evidence_cids"])
                    calibration = row["calibration"] or {}
                    conjunctive = calibration.get("source_dependency_mode") == "all" or bool(calibration.get("coreference"))
                    if conjunctive:
                        dependent_relations.add((row["subject"], row["predicate"], row["object"], frozenset(original_sources)))
                    sources = [
                        item
                        for item in original_sources
                        if item not in affected_cids
                    ]
                    if sources and not conjunctive:
                        cur.execute(
                            "SELECT cid, content FROM evidence WHERE tenant_id = %s AND branch = %s "
                            "AND erased = false AND cid = ANY(%s)",
                            (db_tenant_id, branch, _cid_list_to_bytes(sources)),
                        )
                        live = {_bytes_to_cid(item["cid"]): item["content"] for item in cur.fetchall()}
                        cur.execute(
                            "UPDATE assertions SET source_evidence_cids = %s, calibration = %s WHERE id = %s",
                            (_cid_list_to_bytes(sources), self._jsonb(trimmed_calibration(calibration, sources, live)), row["id"]),
                        )
                        propagated["trimmed_assertions"].append(str(row["id"]))
                    else:
                        # A belief with no source left must not keep the erased text (object, quote, lexeme, vector).
                        cur.execute(
                            "UPDATE assertions SET status = 'retracted', expired_at = now(), source_evidence_cids = %s, "
                            "subject = '[erased]', predicate = 'erased', object = '[erased]', scope = '{}'::jsonb, "
                            "calibration = %s, lexeme = NULL, embedding = NULL, embedding_partition = 'none' WHERE id = %s",
                            (_cid_list_to_bytes([]), self._jsonb({"dependency_erased": True}), row["id"]),
                        )
                        propagated["retracted_assertions"].append(str(row["id"]))
                self._scrub_knowledge(cur, db_tenant_id, branch, affected_cids, propagated)
                cur.execute(
                    """
                    SELECT id, source_evidence_cids
                    FROM preferences
                    WHERE tenant_id = %s AND source_evidence_cids && %s
                    """,
                    (db_tenant_id, affected_cid_bytes),
                )
                for row in cur.fetchall():
                    sources = [
                        item
                        for item in _bytes_list_to_cids(row["source_evidence_cids"])
                        if item not in affected_cids
                    ]
                    if sources:
                        cur.execute(
                            "UPDATE preferences SET source_evidence_cids = %s WHERE id = %s",
                            (_cid_list_to_bytes(sources), row["id"]),
                        )
                        propagated["trimmed_preferences"].append(str(row["id"]))
                    else:
                        cur.execute(
                            "UPDATE preferences SET status = 'retracted', valid_to = now(), source_evidence_cids = %s, "
                            "statement = '[erased]', scope = '{}'::jsonb, exceptions = '{}'::jsonb WHERE id = %s",
                            (_cid_list_to_bytes([]), row["id"]),
                        )
                        propagated["retracted_preferences"].append(str(row["id"]))
                cur.execute(
                    """
                    SELECT id, source_evidence_cids, source, predicate, target
                    FROM relations
                    WHERE tenant_id = %s AND branch = %s AND source_evidence_cids && %s
                    """,
                    (db_tenant_id, branch, affected_cid_bytes),
                )
                for row in cur.fetchall():
                    original_sources = _bytes_list_to_cids(row["source_evidence_cids"])
                    conjunctive = (row["source"], row["predicate"], row["target"], frozenset(original_sources)) in dependent_relations
                    sources = [
                        item
                        for item in original_sources
                        if item not in affected_cids
                    ]
                    if sources and not conjunctive:
                        cur.execute(
                            "UPDATE relations SET source_evidence_cids = %s WHERE id = %s",
                            (_cid_list_to_bytes(sources), row["id"]),
                        )
                        propagated["trimmed_relations"].append(str(row["id"]))
                    else:
                        cur.execute(
                            """
                            UPDATE relations
                            SET valid_to = GREATEST(clock_timestamp(), valid_from + interval '1 microsecond'),
                                source_evidence_cids = %s,
                                source = '[erased]', predicate = 'erased', target = '[erased]'
                            WHERE id = %s
                            """,
                            (_cid_list_to_bytes([]), row["id"]),
                        )
                        propagated["expired_relations"].append(str(row["id"]))
                propagated["reinstated_assertions"] = []
                retracted_ids = set(propagated["retracted_assertions"])
                if retracted_ids:  # only an erased update can leave a predecessor to reopen
                    cur.execute("SELECT * FROM assertions WHERE tenant_id = %s AND branch = %s", (db_tenant_id, branch))
                branch_assertions = [_row_to_assertion(row) for row in cur.fetchall()] if retracted_ids else []
                for assertion in reinstate_after_erasure(retracted_ids, branch_assertions):
                    closed_at = assertion.valid_to
                    cur.execute(
                        "UPDATE assertions SET status = 'active', valid_to = NULL, superseded_by = NULL WHERE id = %s",
                        (assertion.id,),
                    )
                    cur.execute(
                        "SELECT * FROM relations WHERE tenant_id = %s AND branch = %s AND valid_to IS NOT NULL",
                        (db_tenant_id, branch),
                    )
                    for row in cur.fetchall():
                        if relation_closed_with(assertion, closed_at, _row_to_relation(row, tenant_id)):
                            cur.execute("UPDATE relations SET valid_to = NULL WHERE id = %s", (row["id"],))
                    propagated["reinstated_assertions"].append(assertion.id)
                    self._audit(cur, db_tenant_id, "engine", "upsert_assertion.reinstated_after_erasure", assertion.id,
                                {"source_evidence_cids": list(assertion.source_evidence_cids)},
                                source="assertion", trust_tier=assertion.trust_tier)
                self._ensure_entity_registry_schema(cur)
                cur.execute(
                    """
                    SELECT id, canonical, source_evidence_cids
                    FROM entities
                    WHERE tenant_id = %s AND source_evidence_cids && %s
                    """,
                    (db_tenant_id, affected_cid_bytes),
                )
                for row in cur.fetchall():
                    sources = [
                        item
                        for item in _bytes_list_to_cids(row["source_evidence_cids"])
                        if item not in affected_cids
                    ]
                    if sources:
                        cur.execute(
                            "UPDATE entities SET source_evidence_cids = %s, updated_at = now() WHERE id = %s",
                            (_cid_list_to_bytes(sources), row["id"]),
                        )
                        propagated["trimmed_entities"].append(row["canonical"])
                    else:
                        cur.execute("DELETE FROM entities WHERE id = %s", (row["id"],))
                        propagated["removed_entities"].append(row["canonical"])
                # Any provenance overlap invalidates the immutable intention
                # snapshot. Remove it entirely, matching LocalMemoryEngine,
                # rather than silently preserving a write the user erased.
                cur.execute(
                    """
                    SELECT intention_id, evidence_ids FROM intentions
                    WHERE tenant_id = %s AND evidence_ids && %s
                    """,
                    (db_tenant_id, affected_cid_bytes),
                )
                for row in cur.fetchall():
                    cur.execute(
                        "DELETE FROM intentions WHERE tenant_id = %s AND intention_id = %s",
                        (db_tenant_id, row["intention_id"]),
                    )
                    propagated["removed_intentions"].append(row["intention_id"])
                log = ErasureLog(tenant_id, evidence_row["user_id"], cid, affected_cids, propagated, branch, mode)
                self._redact_custody_logs(cur, db_tenant_id, log)
                cur.execute(
                    """
                    INSERT INTO deletion_log(tenant_id, evidence_cid, requested_by, propagated)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (
                        db_tenant_id,
                        bytes.fromhex(log.record_cid),
                        requested_by,
                        self._jsonb({**log.propagated, "erasure_mode": mode.value}),
                    ),
                )
                self._audit(
                    cur,
                    db_tenant_id,
                    requested_by,
                    "forget",
                    log.target,
                    {
                        **log.propagated,
                        "erasure_mode": mode.value,
                        "source_type": evidence_row["source_type"],
                    },
                    source=evidence_row["source_type"],
                    trust_tier=evidence_row["trust_tier"],
                    capability_tags=list(evidence_row["capability_tags"] or []),
                )
        return {
            "erased": True,
            "cid": cid,
            "erasure_mode": mode.value,
            "propagated": propagated,
        }

    def _redact_custody_logs(self, cur, tenant, log):
        # The append-only trigger allows just this sentinel. Never rewrite the audit envelope.
        keys = log.audit_keys()
        sql = "SELECT id, op, target_id, diff FROM audit_log WHERE tenant_id = %s"
        if keys:
            sql += """ AND (target_id IS NOT NULL OR strpos(diff::text, chr(92)) > 0
                            OR replace(lower(diff::text), ' ', '') LIKE ANY(%s))"""
        cur.execute(sql, (tenant, [f"%{key}%" for key in keys]) if keys else (tenant,))
        changed = [row["id"] for row in cur if log.redact(row, audit=True) is not row]
        if changed:
            cur.execute("UPDATE audit_log SET diff = %s WHERE tenant_id = %s AND id = ANY(%s)",
                        (self._jsonb({"source_payload_erased": True}), tenant, changed))
        if not log.placeholders:
            return
        # A tombstone can be upgraded to a hard delete. Earlier reports may still name the source.
        cur.execute("SELECT id, evidence_cid, propagated FROM deletion_log WHERE tenant_id = %s", (tenant,))
        updates = []
        for row in cur:
            cid = _bytes_to_cid(row["evidence_cid"])
            propagation = log.redact(row["propagated"])
            if cid in log.placeholders or propagation is not row["propagated"]:
                updates.append((bytes.fromhex(log.placeholders.get(cid, cid)), self._jsonb(propagation), row["id"]))
        if updates:
            cur.executemany("UPDATE deletion_log SET evidence_cid = %s, propagated = %s WHERE id = %s", updates)
        cur.execute("SELECT id, report FROM merges WHERE tenant_id = %s", (tenant,))
        updates = [(self._jsonb(clean), row["id"]) for row in cur
                   if (clean := log.redact(row["report"])) is not row["report"]]
        if updates:
            cur.executemany("UPDATE merges SET report = %s WHERE id = %s", updates)

    def _source_evidence(self, tenant_id, branch, source_type, identity=None):
        with self._source_connection(tenant_id, branch, read=True) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                args = (bind_tenant(cur, tenant_id), branch, source_type)
                query = ("SELECT e.*, t.name AS tenant_name FROM evidence e JOIN tenants t ON t.id=e.tenant_id "
                         "WHERE e.tenant_id=%s AND e.branch=%s AND NOT e.erased AND e.source_type=%s")
                if identity is not None:
                    query += " AND e.source_identity=%s"
                    args += (identity,)
                cur.execute(query, args)
                return [_row_to_evidence(row, _bytes_to_cid(row["cid"])) for row in cur]

    def _branch_assertions(self, tenant_id, branch, cids=None):
        with self._source_connection(tenant_id, branch, read=True) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                args = (bind_tenant(cur, tenant_id), branch)
                query = (f"SELECT {self._source_columns(cur, 'assertions')} FROM assertions s "
                         "JOIN tenants t ON t.id=s.tenant_id WHERE s.tenant_id=%s AND s.branch=%s")
                if cids is not None:
                    query += " AND s.source_evidence_cids && %s::bytea[]"
                    args += ([raw for cid in cids if (raw := _cid_bytes_or_none(cid)) is not None],)
                cur.execute(query, args)
                return [_store_row(_row_to_assertion(row)) for row in cur]

    def _mutation_scope(self, tenant_id, branch):
        with self._tenant_cursor(tenant_id) as (cur, tenant):
            return mutation_scope_sql(cur, tenant, branch, postgres=True)

    def superseded_fact_ids_on_branch(self, tenant_id, branch, fact_ids):
        with self._tenant_cursor(tenant_id) as (cur, tenant):
            # Match the direct fork even on schemas without branch_origin_id or when
            # that column records an older ancestor from a previous merge.
            cur.execute(f"WITH budget AS (SELECT id, {_BRANCH_COPY_ID_SQL} AS copy FROM unnest(%s::uuid[]) AS b(id)) "
                        "SELECT b.id FROM budget b JOIN assertions a ON a.id IN (b.id, b.copy) "
                        "WHERE a.tenant_id=%s AND a.branch=%s AND a.status='superseded'",
                        (branch, list(fact_ids), tenant, branch))
            return {str(row[0]) for row in cur}

    def export_tenant(self, tenant_id: str, ids: set[str] | None = None) -> dict[str, Any]:
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        # ids: keyed read for get/supersede - the named rows plus the evidence they cite.
        by_cid = "" if ids is None else " AND e.cid = ANY(%s::bytea[])"
        by_id = "" if ids is None else " AND {}id = ANY(%s::uuid[])"
        id_args = () if ids is None else ([u for u in map(_uuid_or_none, ids) if u],)
        cid_args = () if ids is None else ([b for b in map(_cid_bytes_or_none, ids) if b],)
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                bind_tenant(cur, tenant_id, db_tenant_id)
                cur.execute(
                    """
                    SELECT e.*, t.name AS tenant_name
                    FROM evidence e
                    JOIN tenants t ON t.id = e.tenant_id
                    WHERE e.tenant_id = %s AND e.erased = false
                    """
                    + by_cid,
                    (db_tenant_id, *cid_args),
                )
                evidence = [
                    _row_to_evidence(row, _bytes_to_cid(row["cid"])).to_dict()
                    for row in cur.fetchall()
                ]
                cur.execute(
                    f"""SELECT {self._source_columns(cur, "assertions")} FROM assertions s
                    JOIN tenants t ON t.id = s.tenant_id
                    WHERE s.tenant_id = %s""" + by_id.format("s."),
                    (db_tenant_id, *id_args),
                )
                assertions = [_store_row(_row_to_assertion(row)) for row in cur]
                cur.execute(
                    "SELECT * FROM relations WHERE tenant_id = %s" + by_id.format(""),
                    (db_tenant_id, *id_args),
                )
                relations = [
                    _row_to_relation(row, tenant_id).to_dict() for row in cur.fetchall()
                ]
                cur.execute(
                    f"""SELECT {self._source_columns(cur, "preferences")} FROM preferences s
                    JOIN tenants t ON t.id = s.tenant_id
                    WHERE s.tenant_id = %s""" + by_id.format("s."),
                    (db_tenant_id, *id_args),
                )
                preferences = [
                    _row_to_preference(row, tenant_id).to_dict()
                    for row in cur.fetchall()
                ]
                if ids is not None:
                    cited = {
                        cid
                        for row in (*assertions, *relations, *preferences)
                        for cid in row.get("source_evidence_cids") or []
                    } - {row["cid"] for row in evidence}
                    cur.execute(
                        "SELECT e.*, t.name AS tenant_name FROM evidence e JOIN tenants t ON t.id = e.tenant_id"
                        " WHERE e.tenant_id = %s AND e.erased = false" + by_cid,
                        (db_tenant_id, _cid_list_to_bytes(sorted(cited))),
                    )
                    evidence += [
                        _row_to_evidence(row, _bytes_to_cid(row["cid"])).to_dict()
                        for row in cur.fetchall()
                    ]
                    return {
                        "tenant_id": tenant_id,
                        "evidence": evidence,
                        "assertions": assertions,
                        "relations": relations,
                        "preferences": preferences,
                    }
                cur.execute(
                    "SELECT * FROM justifications WHERE tenant_id = %s ORDER BY id",
                    (db_tenant_id,),
                )
                justifications = [
                    {
                        "tenant_id": tenant_id,
                        "assertion_id": str(row["assertion_id"])
                        if row["assertion_id"]
                        else None,
                        "evidence_cids": _bytes_list_to_cids(row["evidence_cids"]),
                        "rule": row["rule"],
                        "dependency_ids": [str(item) for item in row["dependency_ids"]],
                        "kind": row["kind"],
                        "label": dict(row["label"] or {}),
                        "hypothesis_prob": row["hypothesis_prob"],
                        "id": str(row["id"]),
                    }
                    for row in cur.fetchall()
                ]
                cur.execute(
                    "SELECT * FROM contradictions WHERE tenant_id = %s ORDER BY detected_at, id",
                    (db_tenant_id,),
                )
                contradictions = [
                    {
                        "tenant_id": tenant_id,
                        "a": str(row["a"]),
                        "b": str(row["b"]),
                        "status": row["status"],
                        "resolution": row["resolution"],
                        "detected_at": dt_to_json(row["detected_at"]),
                        "id": str(row["id"]),
                    }
                    for row in cur.fetchall()
                ]
                cur.execute(AUDIT_EXPORT_SQL, (db_tenant_id,))
                audit = [_row_to_audit_log(row) for row in cur.fetchall()]
                cur.execute(
                    "SELECT * FROM deletion_log WHERE tenant_id = %s", (db_tenant_id,)
                )
                deletion = [
                    copy.deepcopy(row["propagated"][MIGRATED_RECORD_KEY])
                    if MIGRATED_RECORD_KEY in (row["propagated"] or {})
                    else _json_safe(dict(row))
                    for row in cur.fetchall()
                ]
                cur.execute(
                    "SELECT frm, into_, report, at FROM merges WHERE tenant_id = %s ORDER BY at",
                    (db_tenant_id,),
                )
                merge_log = [
                    {
                        **dict(row["report"] or {}),
                        "from_branch": row["frm"],
                        "into_branch": row["into_"],
                        "merged_at": dt_to_json(row["at"]),
                    }
                    for row in cur.fetchall()
                ]
                cur.execute(
                    "SELECT * FROM conformal_calibration WHERE tenant_id = %s",
                    (db_tenant_id,),
                )
                calibrations = [
                    {
                        "tenant_id": tenant_id,
                        "memory_type": row["memory_type"],
                        "scores": [float(score) for score in row["scores"]],
                        "target_coverage": float(row["target_coverage"]),
                    }
                    for row in cur.fetchall()
                ]
                cur.execute(
                    """
                    SELECT e.*, COALESCE(array_agg(a.alias ORDER BY a.alias) FILTER (WHERE a.alias IS NOT NULL), '{}') AS aliases
                    FROM entities e
                    LEFT JOIN entity_aliases a ON a.tenant_id = e.tenant_id AND a.entity_id = e.id
                    WHERE e.tenant_id = %s
                    GROUP BY e.id
                    ORDER BY e.canonical
                    """,
                    (db_tenant_id,),
                )
                entities = [
                    {
                        "id": str(row["id"]),
                        "tenant_id": tenant_id,
                        "canonical": row["canonical"],
                        "type": row["type"],
                        "summary": row["summary"],
                        "salience": float(row["salience"]),
                        "aliases": sorted(row["aliases"]),
                        "source_evidence_cids": _bytes_list_to_cids(
                            row["source_evidence_cids"]
                        ),
                        "access_policy": dict(row["access_policy"] or {}),
                        "updated_at": dt_to_json(row["updated_at"]),
                    }
                    for row in cur.fetchall()
                ]
                intentions = [
                    item.to_dict() for item in self.list_intentions(tenant_id)
                ]
                cur.execute(
                    "SELECT record FROM mental_models WHERE tenant_id = %s ORDER BY branch, model_id",
                    (db_tenant_id,),
                )
                mental_models = [
                    copy_model_json(row["record"]) for row in cur.fetchall()
                ]
                cur.execute(
                    "SELECT record FROM documents WHERE tenant_id = %s ORDER BY branch, owner_id, document_id",
                    (db_tenant_id,),
                )
                documents = [copy.deepcopy(row["record"]) for row in cur.fetchall()]
                # Publication reads already hold source locks and must remain
                # read-only; schema readiness belongs before entering that guard.
                if self._active_mental_model_connection(tenant_id) is None:
                    self._ensure_observations_schema(cur)
                    self._ensure_knowledge_pages_schema(cur)
                cur.execute(
                    """
                    SELECT o.*, t.name AS tenant_name
                    FROM observations o
                    JOIN tenants t ON t.id = o.tenant_id
                    WHERE o.tenant_id = %s
                    ORDER BY o.created_at, o.observation_id
                    """,
                    (db_tenant_id,),
                )
                observations = [
                    _row_to_observation(row, tenant_id).to_dict()
                    for row in cur.fetchall()
                ]
                cur.execute(
                    """
                    SELECT kp.*, t.name AS tenant_name
                    FROM knowledge_pages kp
                    JOIN tenants t ON t.id = kp.tenant_id
                    WHERE kp.tenant_id = %s
                    ORDER BY kp.path
                    """,
                    (db_tenant_id,),
                )
                knowledge_pages = [
                    _row_to_knowledge_page(row, tenant_id).to_dict()
                    for row in cur.fetchall()
                ]
                cur.execute(
                    """
                    SELECT w.*, t.name AS tenant_name
                    FROM working_memory w
                    JOIN tenants t ON t.id = w.tenant_id
                    WHERE w.tenant_id = %s
                      AND cardinality(w.evidence_ids) > 0
                    ORDER BY w.created_at, w.item_id
                    """,
                    (db_tenant_id,),
                )
                working_memory = [
                    self._working_from_row(row).to_dict() for row in cur.fetchall()
                ]
        result = {
            "tenant_id": tenant_id,
            "evidence": evidence,
            "assertions": assertions,
            "relations": relations,
            "preferences": preferences,
            "calibrations": calibrations,
            "entities": entities,
            "justifications": justifications,
            "contradictions": contradictions,
            "intentions": intentions,
            "mental_models": mental_models,
            "documents": documents,
            "observations": observations,
            "knowledge_pages": knowledge_pages,
            "working_memory": working_memory,
            "audit_log": audit,
            "deletion_log": deletion,
            "merge_log": merge_log,
        }
        return result

    def export_all(self) -> dict[str, Any]:
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                cur.execute("SELECT id, name FROM tenants ORDER BY name")
                tenant_rows = list(cur.fetchall())
                branches: list[dict[str, Any]] = []
                for tenant_row in tenant_rows:
                    self._set_tenant(cur, tenant_row["id"])
                    cur.execute(
                        """
                        SELECT name, from_branch, kind, head, created_at
                        FROM branches
                        WHERE tenant_id = %s
                        ORDER BY name
                        """,
                        (tenant_row["id"],),
                    )
                    branches.extend(
                        {
                            "tenant_id": tenant_row["name"],
                            "name": row["name"],
                            "from_branch": row["from_branch"],
                            "kind": row["kind"],
                            "head": _bytes_to_cid(row["head"]) if row["head"] else None,
                            "created_at": dt_to_json(row["created_at"]),
                        }
                        for row in cur.fetchall()
                    )
                merge_log: list[dict[str, Any]] = []
                for tenant_row in tenant_rows:
                    self._set_tenant(cur, tenant_row["id"])
                    cur.execute(
                        """
                        SELECT report
                        FROM merges
                        WHERE tenant_id = %s
                        ORDER BY id
                        """,
                        (tenant_row["id"],),
                    )
                    for row in cur.fetchall():
                        merge_log.append(dict(row["report"]))
        tenant_exports = [self.export_tenant(row["name"]) for row in tenant_rows]
        return self._combine_exports(
            tenant_exports, branches, merge_log, optional=("documents", "working_memory"),
        )

    @classmethod
    def _copy_evidence(cls, cur, tenant, frm, into, *, merge=False):
        """Copy segments only for the actual inserted parents, even under a conflicting insert."""
        columns = """cid, tenant_id, user_id, session_id, actor, source_type, source_identity,
                     document_segment_id, content, content_pointer, modality, metadata, trust_tier, capability_tags,
                     sensitivity, signed_provenance, access_policy, embedding, embedding_partition,
                     temporal_lexeme, anchor_version, erased, created_at, retired_at"""
        args = into, tenant, frm
        source = "FROM evidence e WHERE e.tenant_id=%s AND e.branch=%s"
        if merge:
            # A scalar lookup on the unique key stays indexed even on a fresh fork.
            # A join can scan the entire destination per row before ANALYZE runs.
            source += """ AND NOT e.erased AND (SELECT 1 FROM evidence d
                WHERE d.tenant_id=e.tenant_id AND d.branch=%s AND d.cid=e.cid) IS NULL"""
        params = (*args, into) if merge else args
        insert = f"""INSERT INTO evidence (branch, {columns}) SELECT %s, {columns} {source}
                     ON CONFLICT (tenant_id, branch, cid) DO NOTHING"""
        if not cls._relation_exists(cur, "evidence_segment_vectors"):
            cur.execute(insert, params)
            return cur.rowcount
        cur.execute(f"""
            WITH copied AS ({insert} RETURNING cid), spans AS (
                INSERT INTO evidence_segment_vectors
                    (tenant_id, branch, cid, segment_index, char_start, char_end, embedding)
                SELECT s.tenant_id, %s, s.cid, s.segment_index, s.char_start, s.char_end, s.embedding
                FROM evidence_segment_vectors s JOIN copied c ON s.cid=c.cid
                WHERE s.tenant_id=%s AND s.branch=%s
            ) SELECT count(*) AS added FROM copied
        """, params + args)
        added = cur.fetchone()
        return added["added"] if merge else added[0]

    def branch(
        self, name: str, frm: str = "main", kind: str = "scratch", tenant_id: str | None = None,
    ) -> None:
        if name == frm:
            return
        if not tenant_id:
            raise ValueError("PostgresEngine.branch requires tenant_id")
        with self.connect() as conn, conn.cursor() as cur:
            self._lock_working_tenant(cur, tenant_id)
            if frm == "main":
                tenant = self._ensure_tenant_and_branch_cursor(cur, tenant_id)
            else:
                tenant = _stable_uuid("tenant", tenant_id)
                self._acquire_tenant_source_write_lock(cur, tenant)
                if bind_tenant(cur, tenant_id, tenant) is None:
                    raise ValueError(f"unknown branch: {frm}")
                cur.execute("SELECT 1 FROM branches WHERE tenant_id=%s AND name=%s", (tenant, frm))
                if cur.fetchone() is None:
                    raise ValueError(f"unknown branch: {frm}")
            self._ensure_evidence_vector_schema(cur, write=True)
            has_origin = self._ensure_branch_origin_schema(cur)
            # Use the same clock as reopened_at. Repeated forks never refresh a changed target.
            cur.execute(
                "INSERT INTO branches(tenant_id, name, from_branch, kind, created_at"
                + (", copy_origins_recorded" if has_origin else "")
                + ") VALUES (%s, %s, %s, %s, %s" + (", true" if has_origin else "")
                + ") ON CONFLICT (tenant_id, name) DO NOTHING RETURNING name",
                (tenant, name, frm, kind, utc_now()),
            )
            if not cur.fetchone():
                return
            self._copy_evidence(cur, tenant, frm, name)
            self._copy_document_records(cur, tenant, frm, name)
            columns = """tenant_id, user_id, subject, predicate, object, scope, confidence,
                         valid_from, valid_to, transaction_time, expired_at, justification_id,
                         source_evidence_cids, status, version, trust_tier, sensitivity, access_policy,
                         embedding, embedding_partition, lexeme, last_accessed, access_count"""
            if self._column_exists(cur, "assertions", "embedding_space"):
                columns += ", embedding_space"
            if self._stores_owner_name(cur, "assertions"):
                columns += ", external_user_id"
            # Identity changes on a fork. Rewrite only references with a matching source row.
            cur.execute(f"""
                WITH ids AS (
                    SELECT id AS old_id, {_BRANCH_COPY_ID_SQL} AS new_id
                    FROM assertions WHERE tenant_id=%s AND branch=%s
                )
                INSERT INTO assertions (id, branch, superseded_by, calibration, {columns}
                                         {", branch_origin_id" if has_origin else ""})
                SELECT own.new_id, %s, COALESCE(successor.new_id, superseded_by),
                       CASE WHEN reopened.new_id IS NULL THEN corrected
                            ELSE jsonb_set(corrected, '{{reopened_closure,superseded_by}}',
                                           to_jsonb(reopened.new_id)) END, {columns}
                       {", COALESCE(branch_origin_id, a.id)" if has_origin else ""}
                FROM assertions a JOIN ids own ON own.old_id=a.id
                LEFT JOIN ids successor ON successor.old_id=a.superseded_by
                LEFT JOIN ids previous ON previous.old_id::text=a.calibration->>'replaces_assertion_id'
                LEFT JOIN ids reopened ON reopened.old_id::text=a.calibration#>>'{{reopened_closure,superseded_by}}'
                CROSS JOIN LATERAL (SELECT CASE WHEN previous.new_id IS NULL THEN calibration
                    ELSE jsonb_set(calibration, '{{replaces_assertion_id}}', to_jsonb(previous.new_id)) END AS corrected) q
                WHERE a.tenant_id=%s AND a.branch=%s
            """, (name, tenant, frm, name, tenant, frm))
            fields = """tenant_id, source, predicate, target, confidence, weight, valid_from, valid_to,
                        recorded_at, expired_at, justification_id, status, source_evidence_cids, access_policy"""
            cur.execute(f"""
                INSERT INTO relations (branch, {fields})
                SELECT %s, {fields} FROM relations WHERE tenant_id=%s AND branch=%s
                ORDER BY {self._relation_insertion_order(cur, ensure=True)}
            """, (name, tenant, frm))

    def merge(
        self, frm: str, into: str = "main", tenant_id: str | None = None
    ) -> MergeReport:
        if not tenant_id:
            raise ValueError("PostgresEngine.merge requires tenant_id")
        report = MergeReport(frm, into, 0, 0, 0, 0, [])
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            self._lock_working_tenant(cur, tenant_id)
            self._acquire_tenant_source_write_lock(cur, db_tenant_id)
            if bind_tenant(cur, tenant_id, db_tenant_id) is None:
                raise ValueError(f"unknown branch: {frm}")
            cur.execute("SELECT created_at FROM branches WHERE tenant_id=%s AND name=%s", (db_tenant_id, frm))
            if (parent := cur.fetchone()) is None:
                raise ValueError(f"unknown branch: {frm}")
            self._check_document_merge(cur, db_tenant_id, frm, into)
            self._ensure_entity_registry_schema(cur)
            self._ensure_evidence_vector_schema(cur, write=True)
            cur.execute(
                "INSERT INTO branches(tenant_id, name, from_branch, kind) VALUES (%s, %s, %s, 'protected') "
                "ON CONFLICT (tenant_id, name) DO NOTHING", (db_tenant_id, into, frm),
            )
            report.evidence_added = self._copy_evidence(cur, db_tenant_id, frm, into, merge=True)
            self._copy_document_records(cur, db_tenant_id, frm, into)
            has_origin = self._ensure_branch_origin_schema(cur)
            owner = _owner_sql("a", self._stores_owner_name(cur, "assertions"))
            vector = (", CASE WHEN embedding IS NOT NULL AND embedding_partition<>'none' THEN embedding_space END AS space"
                      if self._column_exists(cur, "assertions", "embedding_space") else "")
            cur.execute(
                f"SELECT {_ASSERTION_RECORD}, recorded_time, {owner} AS external_user_id{vector}"
                + (", branch_origin_id" if has_origin else "")
                + " FROM assertions a WHERE tenant_id=%s AND branch=%s ORDER BY transaction_time, id",
                (db_tenant_id, frm),
            )
            source = cur.fetchall()
            origins, roots = self._merge_targets(cur, db_tenant_id, frm, into, source, has_origin)
            planned = {**origins, **{key: _merge_clone_assertion_id(root, into) for key, root in roots.items()}}
            rows = [_row_to_assertion({**row, "tenant_name": tenant_id}) for row in source]
            originals = {str(row["id"]): row for row in source}
            absorbed = replay_assertions(
                report, rows, planned, parent["created_at"],
                lambda row, replay: self._write_assertion(
                    cur, row, into, originals[replay.source.id]["user_id"], replay=replay,
                    source_space=originals[replay.source.id].get("space"),
                ),
            )
            actual = report.assertion_id_map
            if has_origin and (new := [key for key in roots if actual[key] == planned[key]]):
                cur.execute(
                    "UPDATE assertions a SET branch_origin_id=m.origin FROM unnest(%s::uuid[], %s::uuid[]) "
                    "AS m(id, origin) WHERE a.tenant_id=%s AND a.branch=%s AND a.id=m.id AND a.branch_origin_id IS NULL",
                    ([planned[key] for key in new], [roots[key] for key in new], db_tenant_id, into),
                )
            if absorbed:
                cur.execute(
                    f"SELECT {_ASSERTION_RECORD} FROM assertions WHERE tenant_id=%s AND branch=%s AND id=ANY(%s::uuid[]) "
                    "AND (superseded_by IS NOT NULL OR calibration ?| ARRAY['replaces_assertion_id','reopened_closure'])",
                    (db_tenant_id, into, list(set(actual.values()))),
                )
                for row in cur.fetchall():
                    item = _row_to_assertion(row)
                    remap_assertion_links(item, absorbed)
                    if item.calibration != row["calibration"] or item.superseded_by != (
                        str(row["superseded_by"]) if row["superseded_by"] else None
                    ):
                        cur.execute("UPDATE assertions SET superseded_by=%s, calibration=%s WHERE id=%s",
                                    (item.superseded_by, self._jsonb(item.calibration), row["id"]))
            cur.execute(  # replayed in insertion order, as Local and SQLite replay them
                "SELECT * FROM relations WHERE tenant_id = %s AND branch = %s AND status='active' "
                f"ORDER BY {self._relation_insertion_order(cur, ensure=True)}",
                (db_tenant_id, frm),
            )
            source_relations = [
                _row_to_relation(row, tenant_id) for row in cur.fetchall()
            ]
            erased_on_into = self._erased_on(cur, db_tenant_id, into, [
                cid for relation in source_relations for cid in relation.source_evidence_cids])
            for relation in source_relations:
                if strip_erased_relation_sources(relation, erased_on_into):
                    continue  # every source it cites is erased on ``into``: nothing of it lands
                cur.execute(
                    "SELECT * FROM relations WHERE tenant_id = %s AND branch = %s AND status='active' "
                    "AND source = %s AND predicate = %s AND target = %s "
                    "ORDER BY valid_from, id",
                    (
                        db_tenant_id,
                        into,
                        relation.source,
                        relation.predicate,
                        relation.target,
                    ),
                )
                peers = [
                    _row_to_relation(row, tenant_id) for row in cur.fetchall()
                ]
                target, redundant = _merge_relation_overlap_component(
                    relation,
                    peers,
                )
                if target is not None:
                    cur.execute(
                        """
                        UPDATE relations
                        SET confidence = %s, valid_from = %s, valid_to = %s,
                            source_evidence_cids = %s, access_policy = %s
                        WHERE tenant_id = %s AND branch = %s AND id = %s
                        """,
                        (
                            target.confidence,
                            target.valid_from,
                            target.valid_to,
                            _cid_list_to_bytes(target.source_evidence_cids),
                            self._jsonb(target.access_policy),
                            db_tenant_id,
                            into,
                            target.id,
                        ),
                    )
                    for peer in redundant:
                        cur.execute(
                            "DELETE FROM relations "
                            "WHERE tenant_id = %s AND branch = %s AND id = %s",
                            (db_tenant_id, into, peer.id),
                        )
                    continue
                relation.id, relation.branch = new_id(), into
                cur.execute(_RELATION_INSERT, _relation_values(relation, db_tenant_id, self._jsonb))
                report.relations_added += cur.rowcount
            cur.execute(
                """
                INSERT INTO merges(tenant_id, frm, into_, report)
                VALUES (%s, %s, %s, %s)
                """,
                (db_tenant_id, frm, into, self._jsonb(report.to_dict())),
            )
        return report

    def discard(self, branch: str, tenant_id: str | None = None) -> None:
        if branch == "main":
            raise ValueError("main branch cannot be discarded")
        if not tenant_id:
            raise ValueError("PostgresEngine.discard requires tenant_id")
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor() as cur:
                self._lock_working_tenant(cur, tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                bind_tenant(cur, tenant_id, db_tenant_id)
                cur.execute(
                    "DELETE FROM documents WHERE tenant_id = %s AND branch = %s",
                    (db_tenant_id, branch),
                )
                cur.execute(
                    "DELETE FROM relations WHERE tenant_id = %s AND branch = %s",
                    (db_tenant_id, branch),
                )
                cur.execute(
                    "DELETE FROM mental_models WHERE tenant_id = %s AND branch = %s",
                    (db_tenant_id, branch),
                )
                self._ensure_observations_schema(cur)
                self._ensure_knowledge_pages_schema(cur)
                # Both tables are zero-DELETE (trigger, and no DELETE grant for runtime
                # roles), and Postgres checks the grant even when no row matches: only
                # a branch that actually holds such rows needs, and is refused, a delete.
                for table in ("observations", "knowledge_pages"):
                    cur.execute(
                        f"SELECT EXISTS (SELECT 1 FROM {table} WHERE tenant_id = %s AND branch = %s)",
                        (db_tenant_id, branch),
                    )
                    if (cur.fetchone() or (False,))[0]:
                        raise ValueError(
                            f"branch {branch!r} holds {table.replace('_', ' ')}, which Postgres never "
                            "deletes, so it cannot be discarded"
                        )
                cur.execute(
                    "DELETE FROM assertions WHERE tenant_id = %s AND branch = %s",
                    (db_tenant_id, branch),
                )
                cur.execute(
                    """
                    DELETE FROM justifications j
                    WHERE j.tenant_id = %s
                      AND (
                        NOT EXISTS (
                          SELECT 1 FROM assertions a
                          WHERE a.tenant_id = j.tenant_id AND a.id = j.assertion_id
                        )
                        OR EXISTS (
                          SELECT 1
                          FROM unnest(j.dependency_ids) AS dep(id)
                          WHERE NOT EXISTS (
                            SELECT 1 FROM assertions a
                            WHERE a.tenant_id = j.tenant_id AND a.id = dep.id
                          )
                        )
                      )
                    """,
                    (db_tenant_id,),
                )
                cur.execute(
                    """
                    DELETE FROM contradictions c
                    WHERE c.tenant_id = %s
                      AND (
                        NOT EXISTS (
                          SELECT 1 FROM assertions a
                          WHERE a.tenant_id = c.tenant_id AND a.id = c.a
                        )
                        OR NOT EXISTS (
                          SELECT 1 FROM assertions a
                          WHERE a.tenant_id = c.tenant_id AND a.id = c.b
                        )
                      )
                    """,
                    (db_tenant_id,),
                )
                cur.execute(
                    "DELETE FROM evidence WHERE tenant_id = %s AND branch = %s",
                    (db_tenant_id, branch),
                )
                cur.execute(
                    "DELETE FROM branches WHERE tenant_id = %s AND name = %s",
                    (db_tenant_id, branch),
                )

    def _local_rank(
        self, query: str, k: int, filt: dict[str, Any], channel: str
    ) -> list[Hit]:
        tenant_id = filt["tenant_id"]
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        branch = filt.get("branch", "main")
        include_quarantined, max_trust, max_sensitivity = search_limits(filt, self.policy)
        candidates: list[Hit] = []
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                bind_tenant(cur, tenant_id, db_tenant_id)
                args = (db_tenant_id, branch, max_trust, max_sensitivity)
                cur.execute(f"SELECT {_EVIDENCE_FIELDS} FROM evidence WHERE {_EVIDENCE_SEARCH}",
                            (*args, include_quarantined, bool(filt.get("_exclude_operational_evidence"))))
                for row in cur.fetchall():
                    hit = self._search_evidence_hit(row, filt, channel, query=query)
                    if hit is not None:
                        candidates.append(hit)
                cur.execute(f"SELECT {_ASSERTION_FIELDS} FROM assertions WHERE {_ASSERTION_SEARCH}", args)
                candidates.extend(self._assertion_hits(cur, cur.fetchall(), filt, channel, query=query))
                if bool(filt.get("include_synthesized", False)):
                    candidates.extend(
                        self._synthesized_hits(
                            cur,
                            query=query,
                            db_tenant_id=db_tenant_id,
                            branch=branch,
                            max_trust=max_trust,
                            max_sensitivity=max_sensitivity,
                            filt=filt,
                            channel=channel,
                        )
                    )
        candidates.sort(key=_lexical_order)
        return self._mark_retrieved_text_as_data(candidates[:max(0, k)])

    def _audit(
        self,
        cur: Any,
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
        normalized_tags, audit_diff, event_time = audit_fields(
            actor, source, trust_tier, capability_tags, diff, occurred_at or utc_now(),
        )
        target_uuid = _uuid_or_none(target_id)
        # Only `mneme store migrate` may write a source record: a caller's diff must not replace its own export.
        audit_diff.pop(MIGRATED_RECORD_KEY, None)
        if target_id and not target_uuid:
            audit_diff.setdefault("target_id", target_id)
        cur.execute(
            """
            INSERT INTO audit_log(
              tenant_id, actor, op, target_id, trust_tier, capability_tags, diff, at, event_id
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            (
                tenant_id,
                actor,
                op,
                target_uuid,
                trust_tier,
                normalized_tags,
                self._jsonb(audit_diff),
                event_time,
                event_id,
            ),
        )
        return cur.rowcount == 1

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
        with self.connect() as conn, conn.cursor() as cur:
            tenant = bind_tenant(cur, tenant_id, create=True) if tenant_id else None
            self._audit(cur, tenant, actor, op, target_id, diff, source=source,
                        trust_tier=trust_tier, capability_tags=capability_tags)

    # ------------------------------------------------------------------
    # Prospective-memory: schedule / cancel / list / evaluate (W3 Phase 2).
    # Exact parity with the frozen Local contract. All SQL is parameterized;
    # audit append and state transition share one transaction; idempotency is
    # enforced by the legacy and occurrence-aware firing-receipt ledgers.
    # ------------------------------------------------------------------

    @staticmethod
    def _intention_sources(cur, tenant: str, cids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Lock each live or retired source once in stable order, never its body or vector."""
        ids = {cid: key for cid in dict.fromkeys(cids) if (key := _cid_bytes_or_none(cid)) is not None}
        if not ids:
            return {}
        cur.execute(
            """
            SELECT cid, COALESCE(metadata->>'_external_user_id', user_id::text) AS user_id,
                   metadata ? '_external_user_id' AS explicit_owner, document_segment_id,
                   trust_tier, capability_tags, erased, retired_at
            FROM evidence
            WHERE tenant_id = %s AND branch = 'main' AND cid = ANY(%s)
            ORDER BY cid FOR SHARE
            """,
            (tenant, list(set(ids.values()))),
        )
        rows = {bytes(row["cid"]): row for row in cur.fetchall()}
        return {cid: rows[key] for cid, key in ids.items() if key in rows}

    def _intention_provenance_rows(
        self, cur: Any, *, db_tenant_id: str, intention: Intention,
    ) -> list[dict[str, Any]]:
        sources = self._intention_sources(cur, db_tenant_id, intention.evidence_ids)
        return intention_provenance(intention, sources, self.policy.max_trust_tier)

    @staticmethod
    def _row_to_intention(row: dict[str, Any], tenant_id: str) -> Intention:
        """Convert an intentions table row through canonical deserialization."""

        stamp = row["due_at"]
        return Intention.from_dict({
            **row,
            "tenant_id": tenant_id,
            "user_id": str(row.get("external_user_id") or row["user_id"]),
            "due_at": stamp.isoformat() if hasattr(stamp, "isoformat") else str(stamp),
            "trigger_expression": row["trigger_expression"] or {},
            "action": row["action"] or {},
            "dependencies": list(row["dependencies"] or ()),
            "reschedule_history": list(row["reschedule_history"] or ()),
            "cancellation_state": row.get("cancellation_state") or None,
            "evidence_ids": _bytes_list_to_cids(row["evidence_ids"] or []),
            "recurrence_policy": row.get("recurrence_policy") or {"type": "none"},
            "recurrence_state": row.get("recurrence_state") or {"occurrence": 0},
        })

    def _retry_scheduled_intention(
        self, cur: Any, db_tenant_id: Any, intention: Intention
    ) -> bool:
        # One snapshot binds row existence to creation history. The row lock
        # protects it while provenance is checked; non-UUID legacy IDs live in diff.
        cur.execute(
            "SELECT a.diff FROM intentions i LEFT JOIN audit_log a "
            "ON a.tenant_id = i.tenant_id AND a.op = 'schedule_intention' "
            "AND (a.target_id = %s OR a.diff->>'target_id' = %s) "
            "WHERE i.tenant_id = %s AND i.intention_id = %s FOR UPDATE OF i",
            (
                _uuid_or_none(intention.intention_id),
                intention.intention_id,
                db_tenant_id,
                intention.intention_id,
            ),
        )
        rows = cur.fetchall()
        if rows:
            self._intention_provenance_rows(
                cur, db_tenant_id=db_tenant_id, intention=intention
            )
            validate_intention_retry(
                intention, [row["diff"] for row in rows if row["diff"] is not None]
            )
            return True
        return False

    def schedule_intention(
        self, intention: Intention, *, idempotent: bool = False
    ) -> str:
        """Store an intention after tenant, provenance, trust, and taint checks.

        Validates all five trigger types, rejects cycles at schedule time for
        dependency_completion, and atomically persists + audits. Duplicates
        raise ValueError unless an explicit idempotent retry matches creation.
        """

        intention = canonicalize_intention(intention, require_scheduled=True)
        db_user_id = _stable_uuid("user", intention.user_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                db_tenant_id = self._ensure_tenant_and_branch_cursor(cur, intention.tenant_id)
                if idempotent and self._retry_scheduled_intention(
                    cur, db_tenant_id, intention
                ):
                    return intention.intention_id
                cur.execute(
                    """
                    SELECT 1 FROM (
                      SELECT intention_id FROM intention_firing_receipts
                      WHERE tenant_id = %s AND intention_id = %s
                      UNION ALL
                      SELECT intention_id FROM intention_firing_receipts_v2
                      WHERE tenant_id = %s AND intention_id = %s
                    ) AS durable_receipts
                    LIMIT 1
                    """,
                    (
                        db_tenant_id,
                        intention.intention_id,
                        db_tenant_id,
                        intention.intention_id,
                    ),
                )
                if cur.fetchone() is not None:
                    raise ValueError(
                        f"intention {intention.intention_id!r} already has a durable firing receipt"
                    )
                # Cycle rejection for dependency_completion: verify every
                # dependency already exists in the same tenant (a dependency
                # on a not-yet-scheduled intention is rejected so cycles can
                # never form incrementally).
                if intention.trigger_type == "dependency_completion":
                    cur.execute(
                        """
                        SELECT intention_id
                        FROM intentions
                        WHERE tenant_id = %s AND intention_id = ANY(%s)
                        ORDER BY intention_id
                        FOR SHARE
                        """,
                        (db_tenant_id, list(intention.dependencies)),
                    )
                    existing_dependencies = {
                        row["intention_id"] for row in cur.fetchall()
                    }
                    missing_dependencies = sorted(
                        set(intention.dependencies) - existing_dependencies
                    )
                    if missing_dependencies:
                        raise ValueError(
                            f"dependency {missing_dependencies[0]!r} does not exist in the same tenant"
                        )
                provenance = self._intention_provenance_rows(
                    cur, db_tenant_id=db_tenant_id, intention=intention
                )
                trust_tier, capability_tags = intention_audit_context(provenance)
                cur.execute(
                    """
                    INSERT INTO intentions (
                      tenant_id, intention_id, user_id, external_user_id, agent_id, trigger_type,
                      trigger_expression, action, due_at, status, priority,
                      dependencies, reschedule_history, cancellation_state,
                      evidence_ids, session_id, recurrence_policy, recurrence_state
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'scheduled', %s, %s, %s, NULL, %s, %s, %s, %s)
                    ON CONFLICT (tenant_id, intention_id) DO NOTHING
                    RETURNING intention_id
                    """,
                    (
                        db_tenant_id,
                        intention.intention_id,
                        db_user_id,
                        intention.user_id,
                        intention.agent_id,
                        intention.trigger_type,
                        self._jsonb(intention.trigger_expression),
                        self._jsonb(intention.action),
                        intention.due_at.astimezone(UTC),
                        intention.priority,
                        list(intention.dependencies),
                        self._jsonb(intention.reschedule_history),
                        _cid_list_to_bytes(intention.evidence_ids),
                        intention.session_id,
                        self._jsonb(intention.recurrence_policy),
                        self._jsonb(intention.recurrence_state),
                    ),
                )
                if cur.fetchone() is None:
                    if idempotent and self._retry_scheduled_intention(
                        cur, db_tenant_id, intention
                    ):
                        return intention.intention_id
                    raise ValueError(
                        f"intention {intention.intention_id!r} already exists"
                    )
                if idempotent:
                    cur.execute(
                        "SELECT 1 FROM audit_log WHERE tenant_id = %s "
                        "AND op = 'schedule_intention' "
                        "AND (target_id = %s OR diff->>'target_id' = %s)",
                        (
                            db_tenant_id,
                            _uuid_or_none(intention.intention_id),
                            intention.intention_id,
                        ),
                    )
                    if cur.fetchone() is not None:
                        raise ValueError("cannot retry a removed intention")
                # Recheck after the conflict-aware insert. Under READ COMMITTED,
                # this closes a fire -> forget race where the first receipt read
                # preceded the firing commit but the insert waited for deletion.
                cur.execute(
                    """
                    SELECT 1 FROM (
                      SELECT intention_id FROM intention_firing_receipts
                      WHERE tenant_id = %s AND intention_id = %s
                      UNION ALL
                      SELECT intention_id FROM intention_firing_receipts_v2
                      WHERE tenant_id = %s AND intention_id = %s
                    ) AS durable_receipts
                    LIMIT 1
                    """,
                    (
                        db_tenant_id,
                        intention.intention_id,
                        db_tenant_id,
                        intention.intention_id,
                    ),
                )
                if cur.fetchone() is not None:
                    raise ValueError(
                        f"intention {intention.intention_id!r} already has a durable firing receipt"
                    )
                self._audit(
                    cur,
                    db_tenant_id,
                    intention.agent_id,
                    "schedule_intention",
                    intention.intention_id,
                    intention_audit_diff(intention, status="scheduled"),
                    source="prospective_memory",
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                )
        return intention.intention_id

    def _change_intention(self, tenant_id: str, intention_id: str, change: IntentionChange) -> Intention:
        tenant = _stable_uuid("tenant", tenant_id)
        key = tenant, intention_id
        with self.connect() as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            bind_tenant(cur, tenant_id, tenant)
            cur.execute("SELECT * FROM intentions WHERE tenant_id = %s AND intention_id = %s FOR UPDATE", key)
            row = cur.fetchone()
            if row is None:
                raise KeyError(intention_id)
            current = self._row_to_intention(row, tenant_id)
            history = []
            if change.idempotency_key is not None:
                cur.execute(
                    "SELECT diff FROM audit_log WHERE tenant_id = %s AND op = %s "
                    "AND (target_id = %s OR diff->>'target_id' = %s)",
                    (tenant, change.audit_op, _uuid_or_none(intention_id), intention_id),
                )
                history = [item["diff"] for item in cur.fetchall()]
            # A real external ID may itself be a UUID. Only rows whose sources
            # also predate external IDs may use the legacy owner mapping.
            provenance = self._intention_provenance_rows(cur, db_tenant_id=tenant, intention=current)
            legacy = current.user_id == str(row["user_id"]) and not any(p["explicit_owner"] for p in provenance)
            updated, diff = change.prepare(current, history, legacy_owner=legacy)
            if diff is None:
                return updated
            trust_tier, tags = intention_audit_context(provenance)
            if change.operation == "cancel":
                cur.execute(
                    "UPDATE intentions SET status = %s, cancellation_state = %s, session_id = %s "
                    "WHERE tenant_id = %s AND intention_id = %s AND status = %s RETURNING intention_id",
                    (updated.status, self._jsonb(updated.cancellation_state), updated.session_id, *key, current.status),
                )
            else:
                cur.execute(
                    """
                    UPDATE intentions
                    SET trigger_expression = %s, action = %s, due_at = %s, reschedule_history = %s,
                        session_id = %s, recurrence_policy = %s, recurrence_state = %s
                    WHERE tenant_id = %s AND intention_id = %s AND status = 'scheduled'
                    RETURNING intention_id
                    """,
                    (
                        self._jsonb(updated.trigger_expression), self._jsonb(updated.action), updated.due_at,
                        self._jsonb(updated.reschedule_history), updated.session_id,
                        self._jsonb(updated.recurrence_policy), self._jsonb(updated.recurrence_state), *key,
                    ),
                )
            if cur.fetchone() is None:
                raise RuntimeError("intention change lost its state transition")
            self._audit(
                cur, tenant, change.actor, change.audit_op, intention_id, diff,
                source="prospective_memory", trust_tier=trust_tier, capability_tags=tags,
            )
            return updated

    def list_intentions(
        self, tenant_id: str, *, _identifier: str | None = None,
        _user_id: str | None = None, _due_at: datetime | None = None,
    ) -> list[Intention]:
        """Withhold retired or foreign document sources in the same snapshot as the reminder."""
        tenant = _stable_uuid("tenant", tenant_id)
        where = "" if _identifier is None else "AND i.intention_id = %s"
        args = (tenant,) if _identifier is None else (tenant, _identifier)
        if _due_at is not None:
            where += " AND i.status = 'scheduled' AND i.due_at <= %s"
            args += (_due_at,)
        if _user_id is not None:
            where += " AND COALESCE(NULLIF(i.external_user_id, ''), i.user_id::text) = %s"
            args += (_user_id,)
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                bind_tenant(cur, tenant_id, tenant)
                cur.execute(f"""
                    SELECT i.* FROM intentions i WHERE i.tenant_id = %s {where}
                    AND NOT EXISTS (
                        SELECT 1 FROM evidence e
                        WHERE e.tenant_id = i.tenant_id AND e.branch = 'main' AND e.cid = ANY(i.evidence_ids)
                          AND (e.retired_at IS NOT NULL OR (e.document_segment_id IS NOT NULL
                               AND (e.erased OR e.user_id <> i.user_id))))
                    ORDER BY intention_id
                """, args)
                return [self._row_to_intention(row, tenant_id) for row in cur]

    def evaluate_due_intentions(
        self,
        tenant_id: str,
        *,
        evaluated_at: datetime,
        trigger_context: TriggerEvaluationContext,
        operating_point: ProspectiveOperatingPoint,
    ) -> list[Intention]:
        """Fire due intentions once, ordered by (due_at UTC, intention_id)."""

        evaluated_at_utc = validate_intention_evaluation_inputs(
            tenant_id,
            evaluated_at=evaluated_at,
            trigger_context=trigger_context,
            operating_point=operating_point,
            infrastructure_error="infrastructure is not available for intention evaluation",
        )
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                db_tenant_id = bind_tenant(cur, tenant_id)
                # Lock candidates and their dependencies in one order. Retain
                # future recurrence clocks for replay and rollback detection.
                cur.execute(
                    """
                    SELECT intention_id, user_id, external_user_id, agent_id, trigger_type,
                           trigger_expression, action, due_at, status, priority,
                           dependencies, reschedule_history, cancellation_state,
                           evidence_ids, session_id, recurrence_policy, recurrence_state
                    FROM intentions
                    WHERE tenant_id = %s AND (
                        (status = 'scheduled' AND (
                            due_at <= %s OR trigger_type = 'dependency_completion'
                            OR recurrence_state ->> 'last_evaluated_at' IS NOT NULL
                        )) OR intention_id IN (
                            SELECT unnest(dependencies) FROM intentions
                            WHERE tenant_id = %s AND status = 'scheduled'
                              AND trigger_type = 'dependency_completion'
                        )
                    )
                    ORDER BY due_at, intention_id
                    FOR UPDATE
                    """,
                    (db_tenant_id, evaluated_at_utc, db_tenant_id),
                )
                tenant_intentions = {
                    (tenant_id, row["intention_id"]): self._row_to_intention(row, tenant_id)
                    for row in cur
                }

                def _apply_fire(
                    fired_occurrence: Intention,
                    stored: Intention,
                    occurrence: int,
                    fire_audit_diff: dict[str, Any],
                    canonical_event_id: str,
                    trust_tier: int | None,
                    capability_tags: list[str],
                ) -> bool:
                    cur.execute(
                        """
                        INSERT INTO intention_firing_receipts_v2(
                            tenant_id, intention_id, operation, occurrence, canonical_event_id
                        )
                        VALUES (%s, %s, 'fire', %s, %s)
                        ON CONFLICT (tenant_id, intention_id, operation, occurrence) DO NOTHING
                        RETURNING intention_id
                        """,
                        (
                            db_tenant_id,
                            fired_occurrence.intention_id,
                            occurrence,
                            canonical_event_id,
                        ),
                    )
                    if cur.fetchone() is None:
                        return False
                    cur.execute(
                        """
                        UPDATE intentions
                        SET status = %s, trigger_expression = %s, due_at = %s,
                            reschedule_history = %s, recurrence_state = %s
                        WHERE tenant_id = %s AND intention_id = %s
                          AND status = 'scheduled'
                        RETURNING intention_id
                        """,
                        (
                            stored.status,
                            self._jsonb(stored.trigger_expression),
                            stored.due_at,
                            self._jsonb(stored.reschedule_history),
                            self._jsonb(stored.recurrence_state),
                            db_tenant_id,
                            fired_occurrence.intention_id,
                        ),
                    )
                    if cur.fetchone() is None:
                        raise RuntimeError(
                            "firing receipt claimed without a scheduled intention"
                        )
                    if not self._audit(
                        cur,
                        db_tenant_id,
                        fired_occurrence.agent_id,
                        "fire_intention",
                        fired_occurrence.intention_id,
                        fire_audit_diff,
                        source="prospective_memory",
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                        event_id=canonical_event_id,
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
                    load_sources=lambda ids: self._intention_sources(cur, db_tenant_id, ids),
                    max_trust_tier=self.policy.max_trust_tier,
                    apply_fire=_apply_fire,
                    canonical_event_id_in_diff=True,
                )

    def _mmr(
        self,
        query: str,
        hits: list[Hit],
        k: int,
        filt: dict[str, Any] | None = None,
    ) -> list[Hit]:
        if not hits or k <= 0:
            return []
        if os.environ.get("MNEMOSYNE_PG_MMR_SPACE") == "stored":
            if not self.adapters.reuse_stored_embeddings:
                return super()._mmr(query, hits, k, filt)
            vectors = self._stored_hit_vectors(hits)
            query_vec = embed_query(self.adapters.embedding, query) if mmr_uses_query() else []
        else:
            # The default space is always local 256-dimensional hashing.
            # Hash a private projection once without retaining its text.
            vectors = []
            for hit in hits:
                partition = hit_embedding_partition(hit)
                if partition == "none":
                    vectors.append(None)
                else:
                    embed = _hashing_embedding_cached if partition == "public" else _hashing_vector
                    vectors.append(embed(hit.text, 256))
            query_vec = _hashing_embedding_cached(query, 256) if mmr_uses_query() else []
        return mmr_from_vectors(hits, k, query_vec, vectors, self.policy.mmr_lambda)

    def _stored_hit_vectors(self, hits: list[Hit]) -> list[list[float] | None]:
        """Batch by storage key, then authorize each projection independently."""
        groups = defaultdict(lambda: defaultdict(list))
        vectors: list[list[float] | None] = [None] * len(hits)
        for i, hit in enumerate(hits):
            if hit.kind not in ("evidence", "assertion") or hit.metadata.get("embedding_partition") == "none":
                continue
            key = _cid_bytes_or_none(hit.id) if hit.kind == "evidence" else hit.id
            if key is not None:
                groups[hit.tenant_id, hit.branch, hit.kind][key].append(i)
        if not groups:
            return vectors

        space = embedding_space_id(self.adapters.embedding)
        with self.connect() as conn, conn.cursor() as cur:
            for (tenant, branch, kind), by_id in groups.items():
                tenant_id = bind_tenant(cur, tenant)
                if kind == "evidence":
                    columns, stamp = "cid", "metadata->>'embedding_space'"
                    source = "evidence WHERE NOT erased AND retired_at IS NULL AND cid = ANY(%s)"
                else:
                    columns = "id::text"
                    stamp = "embedding_space" if self._column_exists(cur, "assertions", "embedding_space") else "NULL"
                    source = "assertions WHERE status IN ('active','contested') AND id = ANY(%s::uuid[])"
                cur.execute(
                    f"SELECT {columns}, embedding::text, sensitivity, access_policy, embedding_partition, {stamp}"
                    f" FROM {source} AND tenant_id = %s AND branch = %s"
                    " AND embedding_partition <> 'none' AND embedding IS NOT NULL",
                    (list(by_id), tenant_id, branch),
                )
                for key, literal, level, policy, label, model in cur.fetchall():
                    positions = by_id.get(bytes(key) if kind == "evidence" else key)
                    if not positions or not stored_vector_in_space(model, space):
                        continue
                    if label not in (None, "public", "private") or not may_embed_item(
                        sensitivity=int(level or 0), access_policy=policy,
                    ):
                        continue
                    vector = None
                    for i in positions:
                        hit = hits[i]
                        if hit_is_redacted(hit, missing=True):
                            vectors[i] = _hashing_vector(hit.text, 256)
                        else:
                            if vector is None:
                                vector = _vector_from_literal(literal)
                            vectors[i] = vector
        return vectors

    # --- observations & knowledge pages (Milestone 2) ------------------------

    @staticmethod
    def _projection_schema(cur, tenant, table, checks):
        """Read policy and indexes with the tenant binding, or on an already bound cursor."""
        columns = f"{TENANT_POLICY_PRESENT} AS secured, {checks}"
        params = (table, table + "_tenant_isolation")
        if tenant is None:
            cur.execute("SELECT " + columns, params)
            row = cur.fetchone()
            return (None, *(row.values() if isinstance(row, dict) else row))
        db_tenant, row = _bind_tenant_row(cur, tenant, columns=", " + columns, params=params)
        # The first two columns are set_config and the registered name.
        return (db_tenant, *(tuple(row.values()) if isinstance(row, dict) else row)[2:])

    @classmethod
    def _ensure_observations_schema(cls, cur, tenant=None):
        db_tenant, secured, indexed = cls._projection_schema(
            cur, tenant, "observations", "to_regclass('observations_tenant_topic_idx') IS NOT NULL AS indexed"
        )
        if not indexed:
            cls._create_observations(cur)
        if not secured:
            enforce_runtime_tenant_policy(cur, "observations")
        return db_tenant

    @staticmethod
    def _create_observations(cur: Any) -> None:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS observations (
              id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
              observation_id TEXT NOT NULL,
              tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
              branch TEXT NOT NULL DEFAULT 'main',
              user_id TEXT NOT NULL,
              subject TEXT NOT NULL,
              topic TEXT NOT NULL,
              content TEXT NOT NULL,
              proof_quotes JSONB NOT NULL DEFAULT '[]'::jsonb,
              source_evidence_cids TEXT[] NOT NULL DEFAULT '{}',
              independent_source_count INT NOT NULL DEFAULT 1 CHECK (independent_source_count >= 0),
              corroboration_velocity REAL NOT NULL DEFAULT 0.0,
              contradiction_history JSONB NOT NULL DEFAULT '[]'::jsonb,
              freshness_watermark TIMESTAMPTZ,
              standing REAL NOT NULL DEFAULT 0.51 CHECK (standing >= 0.0 AND standing <= 1.0),
              salience REAL NOT NULL DEFAULT 0.5 CHECK (salience >= 0.0 AND salience <= 1.0),
              access_velocity REAL NOT NULL DEFAULT 0.0,
              access_count INT NOT NULL DEFAULT 0 CHECK (access_count >= 0),
              last_accessed_at TIMESTAMPTZ,
              status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'superseded', 'retracted', 'quarantined', 'contested')),
              superseded_by TEXT,
              version INT NOT NULL DEFAULT 1 CHECK (version > 0),
              trust_tier SMALLINT NOT NULL DEFAULT 0,
              sensitivity SMALLINT NOT NULL DEFAULT 0,
              access_policy JSONB NOT NULL DEFAULT '{}'::jsonb,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name)
            )
            """
        )
        cur.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS observations_tenant_branch_obs_id_unique
              ON observations (tenant_id, branch, observation_id)
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS observations_tenant_subject_idx
              ON observations (tenant_id, branch, subject, status)
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS observations_tenant_topic_idx
              ON observations (tenant_id, branch, topic, status)
            """
        )

    @classmethod
    def _ensure_knowledge_pages_schema(cls, cur, tenant=None):
        new, old = "knowledge_pages_tenant_branch_user_path_unique", "knowledge_pages_tenant_branch_path_unique"
        db_tenant, secured, ready, per_owner, tenant_wide = cls._projection_schema(cur, tenant, "knowledge_pages", f"""
            EXISTS (SELECT FROM pg_attribute WHERE attrelid=to_regclass('knowledge_pages')
                    AND attname='maintenance' AND NOT attisdropped)
            AND to_regclass('knowledge_pages_tenant_branch_page_id_unique') IS NOT NULL AS ready,
            to_regclass('{new}') IS NOT NULL AS per_owner, to_regclass('{old}') IS NOT NULL AS tenant_wide
        """)
        if not ready:
            cls._create_knowledge_pages(cur)
        if not secured:
            enforce_runtime_tenant_policy(cur, "knowledge_pages")
        # Replace the tenant-wide path key only once the per-owner key exists.
        if not per_owner:
            cls._apply_optional_ddl(
                cur, f"CREATE UNIQUE INDEX IF NOT EXISTS {new} ON knowledge_pages (tenant_id, branch, user_id, path) "
                "WHERE status != 'retired' AND status != 'archived'",
                description=f"index {new} (per-owner knowledge page paths)",
            )
        if tenant_wide and (per_owner or cls._relation_exists(cur, new)):
            cls._apply_optional_ddl(
                cur, f"DROP INDEX IF EXISTS {old}", description=f"drop index {old} (tenant-wide page paths)"
            )
        return db_tenant

    @staticmethod
    def _create_knowledge_pages(cur: Any) -> None:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS knowledge_pages (
              id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
              page_id TEXT NOT NULL,
              tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
              branch TEXT NOT NULL DEFAULT 'main',
              user_id TEXT NOT NULL DEFAULT '',
              path TEXT NOT NULL,
              title TEXT NOT NULL,
              content_markdown TEXT NOT NULL,
              source_observation_ids TEXT[] NOT NULL DEFAULT '{}',
              source_assertion_ids TEXT[] NOT NULL DEFAULT '{}',
              source_evidence_cids TEXT[] NOT NULL DEFAULT '{}',
              tags JSONB NOT NULL DEFAULT '[]'::jsonb,
              version INT NOT NULL DEFAULT 1 CHECK (version > 0),
              status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'stale', 'retired', 'archived', 'draft')),
              trust_tier SMALLINT NOT NULL DEFAULT 0,
              sensitivity SMALLINT NOT NULL DEFAULT 0,
              access_policy JSONB NOT NULL DEFAULT '{}'::jsonb,
              maintenance JSONB NOT NULL DEFAULT '{}'::jsonb,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name)
            )
            """
        )
        cur.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS knowledge_pages_tenant_branch_page_id_unique
              ON knowledge_pages (tenant_id, branch, page_id)
            """
        )

        cur.execute("ALTER TABLE knowledge_pages ADD COLUMN IF NOT EXISTS maintenance JSONB NOT NULL DEFAULT '{}'::jsonb")

    def _store_observation(self, obs: Observation, *, reconcile=False, expected=None):
        tenant, branch = obs.tenant_id, obs.branch
        db_tenant = _stable_uuid("tenant", tenant)
        with self.connect() as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            self._ensure_tenant_and_branch_cursor(cur, tenant, branch, "protected")
            self._ensure_observations_schema(cur)

            def sources(ids):
                wanted = {cid: _cid_to_bytes(cid) for cid in ids}
                cur.execute(f"SELECT {OBSERVATION_SOURCES} FROM evidence "
                            "WHERE tenant_id = %s AND branch = %s AND cid = ANY(%s)",
                            (db_tenant, branch, list(wanted.values())))
                rows = {bytes(row["cid"]): row for row in cur}
                return {cid: observation_source(rows[key], cid, postgres=True)
                        for cid, key in wanted.items() if key in rows}

            return write_observations(
                cur, db_tenant, obs, reconcile=reconcile, expected=expected, postgres=True, load_sources=sources,
                decode=lambda row: _row_to_observation(row, tenant), encode=self._jsonb, audit=self._audit,
            )

    def _observation_records(self, tenant, branch, ids):
        with self._mental_model_connection(tenant) as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            db_tenant = bind_tenant(cur, tenant)
            return observation_records_sql(cur, db_tenant, branch, ids, postgres=True, external=tenant)

    def _read_observation(self, tenant, key, branch):
        with self._mental_model_connection(tenant) as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            bind = bind_tenant if self._active_mental_model_connection(tenant) is not None else self._ensure_observations_schema
            db_tenant = bind(cur, tenant)
            cur.execute(f"SELECT {OBSERVATION_SELECT} FROM observations "
                        "WHERE tenant_id = %s AND branch = %s AND observation_id = %s", (db_tenant, branch, key))
            row = cur.fetchone()
            return _row_to_observation(row, tenant) if row else None

    def _projection_window(self, query, after, size):
        guarded = query.pages and self._active_mental_model_connection(query.tenant) is not None
        cm = self._mental_model_connection(query.tenant) if query.pages else self.connect()
        with cm as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            bind = self._ensure_knowledge_pages_schema if query.pages else self._ensure_observations_schema
            tenant = (bind_tenant if guarded else bind)(cur, query.tenant)
            cur.execute(*query.sql(tenant, after, size, postgres=True))
            decode = _row_to_knowledge_page if query.pages else _row_to_observation
            return [decode(row, query.tenant) for row in cur]

    def observation_watermark(self, tenant_id: str, branch: str = "main") -> tuple[Any, ...]:
        """Moves whenever an observation of the branch is added, changed or removed."""
        with self.connect() as conn:
            with conn.cursor() as cur:
                db_tenant_id = self._ensure_observations_schema(cur, tenant_id)
                cur.execute(
                    # External edits can leave both the application version and timestamp intact.
                    "SELECT COUNT(*), SUM(version), MAX(updated_at), SUM(xmin::text::bigint) "
                    "FROM observations WHERE tenant_id = %s AND branch = %s",
                    (db_tenant_id, branch),
                )
                return tuple(cur.fetchone())

    def _retract_observation(self, obs, actor, reason, *, custody):
        tenant = _stable_uuid("tenant", obs.tenant_id)
        with self._mental_model_connection(obs.tenant_id) as conn, conn.cursor() as cur:
            bind_tenant(cur, obs.tenant_id, tenant)
            clear = self._clear_observation_vector(cur)
            return retract_observation_sql(cur, tenant, obs, actor, reason, custody, postgres=True,
                                           clear=clear, audit=self._audit)

    @classmethod
    def _clear_observation_vector(cls, cur):
        return "".join(f", {name} = NULL" for name in ("embedding", "embedding_space")
                       if cls._column_exists(cur, "observations", name))

    def _scrub_knowledge(self, cur, db_tenant_id, branch, affected_cids, propagated=None, *, models=False):
        self._ensure_knowledge_pages_schema(cur)
        clear = ", embedding = NULL" if self._column_exists(cur, "knowledge_pages", "embedding") else ""
        erase_pages_sql(cur, db_tenant_id, branch, affected_cids, propagated, postgres=True, clear=clear, models=models)

    def knowledge_source_batch(self, tenant_id: str, branch: str = "main", *,
                               collection: str = "assertions", after: str = "",
                               limit: int = 256, ids: list[str] | None = None,
                               user_id: str | None = None, entity_bearing: bool = False,
                               citing: str | None = None, _predicate: str | None = None) -> list[dict[str, Any]]:
        """Bounded keyset scan with the same source representation as export. Preferences are tenant-wide."""
        _check_knowledge_source_scan(collection, limit, entity_bearing, citing, user_id, _predicate)
        evidence = collection == "evidence"
        key = "s.cid" if evidence else "s.id"

        def native_key(identifier: str) -> bytes | str | None:
            if evidence:
                raw = _cid_bytes_or_none(identifier)
                return raw if raw is not None and raw.hex() == identifier else None
            return identifier if isinstance(identifier, str) and _uuid_or_none(identifier) == identifier else None

        tenant_wide = collection == "preferences"
        args: list[Any] = [_stable_uuid("tenant", tenant_id), *([] if tenant_wide else [branch])]
        where = ""
        if after:
            # A partial cursor still admits the old lexical comparison.
            cursor = native_key(after)
            column = key if cursor is not None else ("encode(s.cid, 'hex')" if evidence else "s.id::text")
            where = f" AND {column} > %s"
            args.append(after if cursor is None else cursor)
        if ids is not None:
            keys = [v for i in ids if (v := native_key(i)) is not None]
            if not keys:
                return []
            where += f" AND {key} = ANY(%s::{'bytea' if evidence else 'uuid'}[])"
            args.append(keys)
        if _predicate is not None:
            where += " AND s.predicate = %s"
            args.append(_predicate)
        if user_id is not None:
            where += " AND s.user_id = %s"
            args.append(_stable_uuid("user", user_id))
        if citing is not None:
            cited = _cid_bytes_or_none(citing)
            if cited is None:
                return []
            where += " AND %s = ANY(s.source_evidence_cids)"
            args.append(cited)
        if entity_bearing:
            # engine.entity_bearing_assertion; falsy JSON values mirror Python truthiness.
            where += (" AND s.status IN ('active', 'superseded')"
                      " AND s.calibration->>'epistemic_class' = 'direct_user'"
                      " AND (s.predicate = 'entity_alias' OR s.calibration ? 'entity_mentions')"
                      " AND (s.predicate = 'entity_alias' OR COALESCE(s.calibration->'entity_mentions', 'null'::jsonb)"
                      " NOT IN ('null'::jsonb, '[]'::jsonb, '{}'::jsonb, '\"\"'::jsonb, '0'::jsonb, 'false'::jsonb))")
        parser = {"assertions": _row_to_assertion, "evidence": lambda row: _row_to_evidence(row, bytes(row["cid"]).hex()),
                  "relations": lambda row: _row_to_relation(row, tenant_id),
                  "preferences": lambda row: _row_to_preference(row, tenant_id)}[collection]
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                args[0] = bind_tenant(cur, tenant_id, args[0])
                if user_id is not None:
                    name = ("s.metadata->>'_external_user_id'" if evidence
                            else _owner_sql("s", self._stores_owner_name(cur, collection)))
                    where += f" AND ({name} = %s) IS NOT FALSE"
                    args.append(user_id)
                args.append(limit)
                cur.execute(f"SELECT {self._source_columns(cur, collection)} FROM {collection} s "
                            f"JOIN tenants t ON t.id = s.tenant_id WHERE s.tenant_id = %s "
                            f"{'' if tenant_wide else 'AND s.branch = %s'}{where} ORDER BY {key} LIMIT %s",
                            args)
                return [_store_row(parser(row)) for row in cur]

    _source_batch_orig = knowledge_source_batch

    def scoped_relation_ids(self, tenant_id: str, branch: str) -> set[str]:
        """Branch relation ids for capture-time formation, without a tenant export."""
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor() as cur:
                db_tenant_id = bind_tenant(cur, tenant_id)
                cur.execute(
                    "SELECT id::text FROM relations WHERE tenant_id = %s AND branch = %s",
                    (db_tenant_id, branch),
                )
                return {row[0] for row in cur.fetchall()}

    @staticmethod
    def _user_turn_filter(cur, tenant, branch, user, session_only, session_id, actor="user", *, prefix=None):
        where = ("e.tenant_id = %s AND e.branch = %s AND e.user_id = %s "
                 "AND (e.metadata->>'_external_user_id' = %s) IS NOT FALSE "
                 "AND e.actor = %s AND e.erased = false")
        # Probe the generated column only for template detection, in the tenant binding round trip.
        probe = "" if prefix is None else """, EXISTS (
            SELECT FROM pg_attribute WHERE attrelid = 'evidence'::regclass AND attname = 'learning_prefix'
            AND attgenerated = 's' AND NOT attisdropped) AS indexed"""
        db_tenant, row = _bind_tenant_row(cur, tenant, columns=probe)
        args = [db_tenant, branch, _stable_uuid("user", user), user, actor]
        if prefix is not None:
            indexed = row["indexed"] if isinstance(row, dict) else row[2]
            where += (" AND e.learning_prefix = %s" if indexed else
                      " AND length(e.metadata->>'prefix_hash')=64 AND e.metadata->>'prefix_hash'=%s")
            args.append(prefix)
        if session_only:
            where += (" AND e.session_id = %s::uuid" if session_id else " AND e.session_id IS NOT DISTINCT FROM %s::uuid")
            where += " AND (e.metadata->>'_external_session_id' = %s) IS NOT FALSE"
            args.extend((_stable_uuid("session", session_id) if session_id else None, session_id))
        return where, args

    def _statement_candidates(self, source, previous, lookup):
        with self._mental_model_connection(source.tenant_id) as conn, conn.cursor() as cur:
            where, args = self._user_turn_filter(cur, source.tenant_id, source.branch, source.user_id, False, None)
            cur.execute(
                f"SELECT e.cid, e.content FROM evidence e WHERE {where} AND e.lexeme @@ %s::tsquery "
                "AND e.content<>%s AND e.created_at>%s AND e.created_at<%s ORDER BY e.created_at DESC, e.cid DESC",
                [*args, " | ".join(t + ":*" for t in lookup.prefixes()), source.content, previous.created_at, source.created_at],
            )
            return [(_bytes_to_cid(cid), text) for cid, text in cur]

    def _matching_turn_ids(self, tenant, user, session, actor, tier, text):
        with self._mental_model_connection(tenant) as conn, conn.cursor() as cur:
            where, args = self._user_turn_filter(cur, tenant, "main", user, True, session, actor)
            cur.execute(
                f"SELECT e.cid FROM evidence e WHERE {where} AND e.source_type='learning_turn' "
                "AND e.retired_at IS NULL AND e.trust_tier=%s AND e.content=%s ORDER BY e.created_at DESC, e.cid DESC",
                [*args, tier, text],
            )
            return [_bytes_to_cid(cid) for cid, in cur]

    def _repeated_template(self, tenant, user, session, prefix):
        if not prefix:
            return False
        with self._mental_model_connection(tenant) as conn, conn.cursor() as cur:
            where, args = self._user_turn_filter(cur, tenant, "main", user, False, None, prefix=prefix)
            sid = "COALESCE(NULLIF(e.metadata->>'_external_session_id',''),e.session_id::text)"
            cur.execute(
                f"SELECT DISTINCT {sid} FROM evidence e WHERE {where} AND e.source_type='learning_turn' "
                f"AND e.retired_at IS NULL AND e.session_id IS NOT NULL AND {sid} <> %s LIMIT 2",
                [*args, session],
            )
            return len(cur.fetchall()) == 2

    def _prior_user_turns(self, source, *, session_only):
        with self._mental_model_connection(source.tenant_id) as conn, conn.cursor() as cur:
            where, args = self._user_turn_filter(
                cur, source.tenant_id, source.branch, source.user_id, session_only, source.session_id,
            )
            with conn.cursor(name="mnemosyne_user_turns", row_factory=self._psycopg.rows.dict_row) as rows:
                rows.itersize = 16
                rows.execute(
                    "SELECT e.cid, e.session_id, e.metadata, e.created_at, e.content FROM evidence e "
                    f"WHERE {where} AND e.created_at < %s ORDER BY e.created_at DESC, e.cid DESC",
                    [*args, source.created_at],
                )
                for row in rows:
                    meta = _evidence_metadata(row["metadata"])
                    sid = row["session_id"]
                    yield {**row, "cid": _bytes_to_cid(row["cid"]), "user_id": source.user_id, "branch": source.branch,
                           "actor": "user", "content": row["content"] or "", "metadata": _public_evidence_metadata(meta),
                           "session_id": str(meta.get("_external_session_id") or sid) if sid else None}

    def scoped_user_evidence(self, tenant_id: str, branch: str, user_id: str, *,
                             session_only: bool = False, session_id: str | None = None) -> list[dict[str, Any]]:
        """Unerased user-actor evidence of one user (of one session with ``session_only``),
        same row shape as the export."""
        with self._mental_model_connection(tenant_id) as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            where, args = self._user_turn_filter(cur, tenant_id, branch, user_id, session_only, session_id)
            cur.execute(
                "SELECT e.*, t.name AS tenant_name FROM evidence e JOIN tenants t ON t.id = e.tenant_id "
                f"WHERE {where}", args,
            )
            return [_row_to_evidence(row, _bytes_to_cid(row["cid"])).to_dict() for row in cur]

    def _page_parents(self, tenant, branch, observations, assertions):
        with self._mental_model_connection(tenant) as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            db_tenant = bind_tenant(cur, tenant)
            return read_page_parents(cur, db_tenant, branch, observations, assertions, postgres=True)

    def _read_page(self, tenant, branch, key, path, user):
        with self._mental_model_connection(tenant) as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            db_tenant = bind_tenant(cur, tenant)
            if self._active_mental_model_connection(tenant) is None:
                self._ensure_knowledge_pages_schema(cur)
            row = read_page_sql(cur, db_tenant, branch, key, path, user, postgres=True)
            return _row_to_knowledge_page(row, tenant) if row else None

    def _store_page(self, page, action, expected=None, actor=None, reason=None):
        tenant = page.tenant_id
        db_tenant = _stable_uuid("tenant", tenant)
        with self._mental_model_connection(tenant) as conn, conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
            if self._active_mental_model_connection(tenant) is None:
                self._ensure_tenant_and_branch_cursor(cur, tenant, page.branch, "protected")
                self._ensure_knowledge_pages_schema(cur)
            else:
                bind_tenant(cur, tenant, db_tenant)
            try:
                return write_page_sql(
                    self, cur, db_tenant, page, action, expected, actor, reason, postgres=True,
                    decode=lambda row: _row_to_knowledge_page(row, tenant), encode=self._jsonb, audit=self._audit,
                )
            except self._psycopg.errors.UniqueViolation as exc:
                raise KnowledgePageConflict(f"KnowledgePage conflict at path {page.path!r}") from exc


def _cid_to_bytes(cid: str) -> bytes:
    return bytes.fromhex(cid.removeprefix("cidv1:"))


def _partition_embed(provider: Any, text: str, partition: str) -> list[float]:
    """Embed text with cache admission matched to its vector partition.

    Non-public partitions mirror the SqliteEngine A1 cache-admission rule:
    sensitivity-tiered text never enters the shared HTTP embedding caches.
    Providers without a cache-bypassing path fall back to plain embed.
    """
    if partition == "none":
        raise ValueError("embedding not allowed")
    vector = _embed_text_for_partition(provider, text, partition)
    # Preserve the legacy interface for custom plain providers.
    return vector if vector is not None else list(provider.embed(text))


def _vector_literal(vector: list[float]) -> str:
    # Hashing vectors share one zero object. Identity keeps +0 and -0 distinct.
    if isinstance(vector, list) and len(vector) > 1 and vector[0] is vector[1] and type(vector[0]) is float:
        repeated = vector[0]
        literal = f"{repeated:.8g}"
        return "[" + ",".join([literal if v is repeated else f"{v:.8g}" for v in vector]) + "]"
    return "[" + ",".join([f"{v:.8g}" for v in vector]) + "]"


def _vector_from_literal(literal: Any) -> list[float] | None:
    """Parse a pgvector text literal ('[1,2,...]') back into floats."""
    if literal is None:
        return None
    text_value = str(literal).strip()
    if not (text_value.startswith("[") and text_value.endswith("]")):
        return None
    body = text_value[1:-1].strip()
    if not body:
        return None
    try:
        return [float(part) for part in body.split(",")]
    except ValueError:
        return None


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return dt_to_json(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, memoryview):
        return value.tobytes().hex()
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    if isinstance(value, tuple):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    return value


def _erased_audit_source(data: Mapping[str, Any]) -> str:
    op = str(data.get("op") or "")
    if op in {"upsert_assertion", "upsert_assertion.reinforce"}:
        return "assertion"
    if op == "add_preference":
        return "preference"
    if op == "add_relation":
        return "relation"
    if op.endswith("_working") or op == "expire_working":
        return "working_memory"
    if op == "save_document":
        return "document"
    if op == "add_justification":
        return "justification"
    if op == "add_contradiction":
        return "contradiction"
    if op.endswith("_intention"):
        return "prospective"
    actor = data.get("actor")
    return str(actor) if actor else "erased"


# Non-UUID intention ids lived in diff, which erasure scrubs. Recover only an existing erased firing
# event's identity from its durable receipt, never its removed payload or a new event. UNION collapses
# legacy/v2 duplicates; conflicting ids fail closed. Shared with ``mneme store migrate``.
AUDIT_EXPORT_SQL = """
SELECT a.*,
       CASE WHEN a.op = 'fire_intention' AND a.target_id IS NULL
         AND a.diff->'source_payload_erased' = 'true'::jsonb
       THEN (
         SELECT min(receipts.intention_id)
         FROM (
           SELECT intention_id FROM intention_firing_receipts_v2
           WHERE tenant_id = a.tenant_id
             AND canonical_event_id = a.event_id AND operation = 'fire'
           UNION
           SELECT intention_id FROM intention_firing_receipts
           WHERE tenant_id = a.tenant_id
             AND canonical_event_id = a.event_id AND operation = 'fire'
         ) receipts
         HAVING count(*) = 1
       ) END AS firing_intention_id
FROM audit_log a WHERE a.tenant_id = %s
ORDER BY a.id
"""


# A row copied in by ``mneme store migrate`` keeps its source record here, so the export (and an
# audit chain built over it) is byte-identical to the source; erasure blanks it with the rest of the diff.
MIGRATED_RECORD_KEY = "_migrated_record"


def _row_to_audit_log(row: Any) -> dict[str, Any]:
    if isinstance(row.get("diff"), dict) and MIGRATED_RECORD_KEY in row["diff"]:
        return copy.deepcopy(row["diff"][MIGRATED_RECORD_KEY])
    data = _json_safe(dict(row))
    firing_intention_id = data.pop("firing_intention_id", None)
    event_id = data.pop("event_id", None)
    if event_id is not None:
        data["id"] = event_id
    diff = data.get("diff")
    if isinstance(diff, dict):
        if not data.get("target_id") and diff.get("target_id"):
            data["target_id"] = diff["target_id"]
        if (
            not data.get("target_id")
            and data.get("op") == "fire_intention"
            and diff.get("source_payload_erased") is True
            and firing_intention_id is not None
        ):
            data["target_id"] = firing_intention_id
        data["diff"] = {key: value for key, value in diff.items() if key != "target_id"}
        if "source" in diff:
            data.setdefault("source", diff["source"])
        elif diff.get("source_payload_erased") is True:
            data.setdefault("source", _erased_audit_source(data))
    return data


def _bytes_to_cid(value: bytes | memoryview) -> str:
    return value.hex()


def _cid_list_to_bytes(cids: list[str]) -> list[bytes]:
    return [_cid_to_bytes(cid) for cid in cids]


def _bytes_list_to_cids(values: list[bytes] | None) -> list[str]:
    if not values:
        return []
    return [_bytes_to_cid(value) for value in values]


def _metadata_source_cids(metadata: dict[str, Any]) -> set[str]:
    return _shared_metadata_source_cids(metadata)


# The id branch() gives its copy of an assertion (bound to the branch name), so merge can find the original.
_BRANCH_COPY_ID_SQL = "md5(id::text || '/' || %s)::uuid"


def _branch_copy_id(origin_id: str, branch: str) -> str:
    """``_BRANCH_COPY_ID_SQL`` in Python."""
    return str(UUID(md5(f"{origin_id}/{branch}".encode()).hexdigest()))


def _match_legacy_copies(
    copies: list[dict[str, Any]], originals: list[dict[str, Any]], *, taken: set[str]
) -> dict[str, str]:
    """Pair random-id branch copies with their originals on what branch() copied verbatim, one-to-one only."""
    def key(row: dict[str, Any]) -> tuple[Any, ...]:
        return (str(row["user_id"]), row["subject"], row["predicate"], row["object"],
                json.dumps(row["scope"] or {}, sort_keys=True), _to_utc_opt(parse_dt(row["valid_from"])))

    by_key: dict[tuple[Any, ...], list[str]] = {}
    for row in originals:
        if str(row["id"]) not in taken:
            by_key.setdefault(key(row), []).append(str(row["id"]))
    copy_keys: dict[tuple[Any, ...], list[str]] = {}
    for row in copies:
        copy_keys.setdefault(key(row), []).append(str(row["id"]))
    return {ids[0]: by_key[k][0] for k, ids in copy_keys.items() if len(ids) == 1 and len(by_key.get(k, ())) == 1}


def _merge_clone_assertion_id(source_assertion_id: str, into_branch: str) -> str:
    """Deterministic per-(source row, target branch) clone id.

    Replaying the same branch merge must converge on the same clone rows via
    the assertion upsert's ON CONFLICT (id) path instead of minting duplicates.
    """
    return str(
        uuid5(
            NAMESPACE_URL,
            f"mnemosyne:merge-assertion-clone:{source_assertion_id}:{into_branch}",
        )
    )


def _vector_from_db(value: Any) -> list[float] | None:
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or stripped == "[]":
            return None
        if stripped.startswith("[") and stripped.endswith("]"):
            stripped = stripped[1:-1]
        return [float(part) for part in stripped.split(",") if part]
    if isinstance(value, (list, tuple)):
        return [float(part) for part in value]
    return None


_CANDIDATE_TIME_KEYS = (
    "event_start", "event_end", "occurred_start", "occurred_end", "_candidate_created_at", "mentioned_at",
    "_candidate_event_calendar", "_candidate_source_timezone", "temporal_anchors", "temporal_intervals",
)
_INTERNAL_EVIDENCE_METADATA_KEYS = {
    "_external_tenant_id",
    "_external_user_id",
    "_external_session_id",
    "_mnemosyne_embedding_explicit",
    "_temporal_anchors",
}


def _public_evidence_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in metadata.items()
        if key not in _INTERNAL_EVIDENCE_METADATA_KEYS
        and not (key == "embedding_space" and metadata.get("_mnemosyne_embedding_explicit") is False)
    }


def _evidence_metadata(value):
    # Never interpret a malformed JSON array of pairs as trusted owner or lineage fields.
    return value if isinstance(value, dict) else {"quarantine_reason": "invalid_metadata", "reality_class": "unknown"}


def _row_to_evidence(row: dict[str, Any], cid: str) -> Evidence:
    metadata = _evidence_metadata(row["metadata"])
    explicit_embedding = bool(metadata.get("_mnemosyne_embedding_explicit"))
    public_metadata = _public_evidence_metadata(metadata)
    return Evidence(
        tenant_id=str(
            row.get("tenant_name")
            or metadata.get("_external_tenant_id")
            or row["tenant_id"]
        ),
        user_id=str(metadata.get("_external_user_id") or row["user_id"]),
        actor=row["actor"],
        source_type=row["source_type"],
        source_identity=row["source_identity"],
        document_segment_id=row.get("document_segment_id"),
        session_id=str(metadata.get("_external_session_id") or row["session_id"])
        if row["session_id"]
        else None,
        content=row["content"] or "",
        metadata=public_metadata,
        content_pointer=row["content_pointer"],
        modality=row["modality"],
        embedding=_vector_from_db(row.get("embedding")) if explicit_embedding else None,
        signed_provenance=dict(row["signed_provenance"])
        if row["signed_provenance"]
        else None,
        trust_tier=row["trust_tier"],
        capability_tags=list(row["capability_tags"] or []),
        sensitivity=row["sensitivity"],
        access_policy=dict(row["access_policy"] or {}),
        branch=row["branch"],
        cid=cid,
        created_at=parse_dt(row["created_at"]) or utc_now(),
        erased=row["erased"],
        retired_at=parse_dt(row.get("retired_at")),
    )


def _projection_owner(row: dict[str, Any]) -> str:
    owner = str(row["user_id"])
    name = row.get("external_user_id")
    return name if name and _stable_uuid("user", name) == owner else owner


def _row_to_assertion(row: dict[str, Any]) -> Assertion:
    return Assertion(
        id=str(row["id"]),
        tenant_id=str(row.get("tenant_name") or row["tenant_id"]),
        user_id=_projection_owner(row) if row["user_id"] else None,
        branch=row["branch"],
        subject=row["subject"],
        predicate=row["predicate"],
        object=row["object"],
        scope=dict(row["scope"] or {}),
        confidence=float(row["confidence"]),
        calibration=dict(row["calibration"] or {}),
        valid_from=parse_dt(row["valid_from"]) or utc_now(),
        valid_to=parse_dt(row["valid_to"]),
        transaction_time=parse_dt(row["transaction_time"]) or utc_now(),
        expired_at=parse_dt(row["expired_at"]),
        justification_id=str(row["justification_id"])
        if row["justification_id"]
        else None,
        source_evidence_cids=_bytes_list_to_cids(row["source_evidence_cids"]),
        status=row["status"],
        version=row["version"],
        superseded_by=str(row["superseded_by"]) if row["superseded_by"] else None,
        trust_tier=row["trust_tier"],
        sensitivity=row["sensitivity"],
        access_policy=dict(row["access_policy"] or {}),
        last_accessed=parse_dt(row["last_accessed"]),
        access_count=row["access_count"],
    )


def _row_to_relation(row: dict[str, Any], tenant_id: str) -> Relation:
    return Relation(
        status=row.get("status", "active"), weight=row.get("weight", 1.0),
        recorded_at=parse_dt(row.get("recorded_at")), expired_at=parse_dt(row.get("expired_at")),
        justification_id=str(row["justification_id"]) if row.get("justification_id") else None,
        id=str(row["id"]),
        tenant_id=tenant_id,
        branch=row["branch"],
        source=row["source"],
        predicate=row["predicate"],
        target=row["target"],
        confidence=float(row["confidence"]),
        valid_from=parse_dt(row["valid_from"]) or utc_now(),
        valid_to=parse_dt(row["valid_to"]),
        source_evidence_cids=_bytes_list_to_cids(row["source_evidence_cids"]),
        access_policy=dict(row["access_policy"] or {}),
    )


def _row_to_preference(row: dict[str, Any], tenant_id: str) -> Preference:
    return Preference(
        id=str(row["id"]),
        tenant_id=tenant_id,
        user_id=_projection_owner(row),
        category=row["category"],
        statement=row["statement"],
        scope=dict(row["scope"] or {}),
        confidence=float(row["confidence"]),
        explicit=bool(row["explicit"]),
        exceptions=row["exceptions"] if row["exceptions"] is not None else {},
        source_evidence_cids=_bytes_list_to_cids(row["source_evidence_cids"]),
        access_policy=dict(row.get("access_policy") or {}),
        valid_from=parse_dt(row["valid_from"]) or utc_now(),
        valid_to=parse_dt(row["valid_to"]),
        status=row["status"],
    )


def _row_to_observation(
    row: dict[str, Any], tenant_id: str | None = None
) -> Observation:
    return projection_from_row(row, Observation, tenant_id)


def _row_to_knowledge_page(
    row: dict[str, Any], tenant_id: str | None = None
) -> KnowledgePage:
    return projection_from_row(row, KnowledgePage, tenant_id)

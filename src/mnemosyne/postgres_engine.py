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
import weakref
from collections import defaultdict
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from hashlib import md5, sha256
from types import SimpleNamespace
from typing import Any, Iterable, Mapping, Sequence
from uuid import NAMESPACE_URL, UUID, uuid5

from mnemosyne.assertion_semantics import (
    assertion_predicate_key, assertion_replacement_id, assertions_same_value, assertions_conflict,
    predicate_group_spellings, tenant_fact_holds,
)
from mnemosyne.access_policy import (
    ROLE_RANK,
    AccessDecision,
    apply_relation_redactions,
    apply_record_redactions,
    apply_statement_redactions,
    apply_text_redactions,
    effective_max_sensitivity,
    filter_export_for_context,
    may_embed_item,
    may_read_item,
    may_use_stored_embedding,
    merge_access_policies,
    role_for_context,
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
    TEMPORAL_ANCHOR_VERSION,
    append_temporal_anchor_index_text,
    anchor_reference_time,
    extract_write_time_temporal_anchors,
    format_temporal_anchor_index_text,
    lexical_index_text_for_hit,
)
from mnemosyne.engine import (
    _candidate_time_metadata,
    _check_knowledge_source_scan,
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
    MEDIA_LINEAGE_KEYS,
    _EngineCommonMixin,
    assertion_epistemic_metadata,
    _to_utc_opt,
    dense_segment_metadata,
    evidence_hit_text,
    evidence_segments_storable,
    is_textless_media_without_vector,
    graph_ppr_as_of_key as _shared_graph_ppr_as_of_key,
    graph_ppr_seed_hash as _shared_graph_ppr_seed_hash,
    fold_restated_relation_hit,
    reinstate_after_erasure,
    restated_relation_fold_key,
    relation_closed_with,
    writer_metadata,
)
from mnemosyne._engine_custody import (
    _EngineCustodyMixin,
    derived_evidence_forget_plan_bytes,
    drop_lost_custody_observations,
    erase_manual_knowledge_pages,
    erase_observation_for_sources,
    erased_metadata,
    filter_knowledge_pages,
    merge_relation_overlap_component as _merge_relation_overlap_component,
    metadata_source_cids as _shared_metadata_source_cids,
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
    trim_metadata_source_cids as _shared_trim_metadata_source_cids,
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
    working_event_id as _working_event_id,
    working_from_values as _working_from_values,
    working_payload as _working_payload,
    working_snapshot as _working_snapshot,  # noqa: F401
)
from mnemosyne.erasure_ids import (
    build_erasure_placeholder_map,
    erasure_deletion_record_id,
    redact_erased_cids,
)
from mnemosyne.ids import content_cid, evidence_cid, evidence_unscoped_cid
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
    OPERATIONAL_SOURCE_TYPES_SQL,
    Preference,
    Relation,
    dt_to_json,
    iso_utc,
    parse_dt,
    utc_now,
)
from mnemosyne.observations import (
    ContradictionSnapshot,
    Observation,
    ProofQuote,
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
from mnemosyne.postgres_security import (
    assert_postgres_safe_role,
    env_flag,
    postgres_safe_role_required,
)
from mnemosyne.privacy import ErasureMode
from mnemosyne.retrieval_maintenance import embed_missing
from mnemosyne.retrieval import (
    stored_vector_stale,
    embedding_space_id,
    stored_vector_in_space,
    DENSE_BACKGROUND_ROWS,
    dense_background,
    is_hashing_embedding_provider,
    derived_evidence_readable,
    projection_sources_readable,
    filter_derived_adapter_hits,
    read_evidence_for_context,
    HashingEmbeddingProvider,
    LocalSimilarityReranker,
    RetrievalAdapters,
    embed_query,
    is_raptor_summary_item,
    is_retired_summary_metadata,
    validate_adapter_hit_scope,
)
from mnemosyne.security import (
    TrustTier,
    is_write_tainted,
    revision_rank,
    trust_weight,
)
from mnemosyne.standing import (
    standing_erasure_cascade_report,
)
from mnemosyne.text import _CJK, bm25_lexical_scan, bm25_query_tokens, cosine, hashing_embedding, lexical_score, tokenize
from mnemosyne.standing import self_generation_budget_report, source_backed_summary


class PostgresUnavailableError(RuntimeError):
    """Raised when the optional psycopg dependency is not installed."""


_DB_USER_ID_UNSET = object()
_CJK_TOKEN = re.compile(f"[{_CJK}]")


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


class _ExistingCursorConnection:
    """Adapt an outer transaction cursor to the connection/cursor protocol."""

    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor

    def cursor(self, *_args: Any, **_kwargs: Any) -> Any:
        return nullcontext(self._cursor)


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


# Bounded idle-connection count per engine: enough for the 2-3 channels of a
# retrieve plus queue/audit traffic without hoarding server slots.
_POOL_MAX_IDLE = 8
_NULL_EMBEDDING_FALLBACK_MIN_ROWS = 64
_NULL_EMBEDDING_FALLBACK_MULTIPLIER = 8
_NULL_EMBEDDING_FALLBACK_MAX_ROWS = 2048
_PGVECTOR_HNSW_EF_SEARCH_FAST = 40
_PGVECTOR_HNSW_EF_SEARCH_DEEP = 120
_PGVECTOR_HNSW_ITERATIVE_SCAN = "strict_order"

# Session-level clear of the RLS tenant GUC. '' maps to NULL through
# mnemosyne_current_tenant()'s nullif(), i.e. the deny-all posture a fresh
# connection starts with. Doubles as the acquire-time health check.
_TENANT_CLEAR_SQL = "SELECT set_config('mnemosyne.tenant_id', '', false)"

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


class _PooledConnection:
    """Context-managed lease on a pooled psycopg connection.

    Mirrors psycopg's own connection-context semantics (commit on clean exit,
    rollback on exception) except the physical connection returns to the pool
    instead of closing, so existing ``with engine.connect() as conn`` call
    sites keep working unchanged. All other attribute access proxies to the
    underlying psycopg connection.
    """

    def __init__(self, pool: _PostgresConnectionPool, conn: Any):
        self._pool = pool
        self._conn = conn

    def __enter__(self) -> _PooledConnection:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        conn, self._conn = self._conn, None
        try:
            if exc_type is None:
                conn.commit()
            else:
                conn.rollback()
        except Exception:
            self._pool.discard(conn)
            raise
        self._pool.release(conn)
        return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


class _PostgresConnectionPool:
    """Bounded, thread-safe reuse of psycopg connections (stdlib threading only).

    Tenant-RLS invariant: row visibility binds to
    ``set_config('mnemosyne.tenant_id', ..., true)`` issued per transaction by
    the call sites (``PostgresEngine._set_tenant``), exactly as on a fresh
    connection — that transaction-local setting reverts at the commit/rollback
    performed when the lease exits. Defense in depth on top of that: EVERY
    acquire (fresh or reused) first clears any session-level tenant residue via
    ``_TENANT_CLEAR_SQL`` before the caller can run a statement, so a
    connection previously used for tenant A can never present A's tenant
    binding to the next acquirer. The clear statement is also the health check:
    a pooled connection that cannot run it is closed and replaced.

    The safe-role assertion (``assert_postgres_safe_role``) runs once per
    physical connection inside the factory; the session role cannot change
    afterwards because no engine code path issues SET ROLE / SET SESSION
    AUTHORIZATION.
    """

    def __init__(
        self,
        factory: Any,
        max_idle: int = _POOL_MAX_IDLE,
        require_safe_role: bool = False,
    ):
        self._factory = factory
        self._max_idle = max_idle
        self._require_safe_role = require_safe_role
        self._lock = threading.Lock()
        self._idle: list[Any] = []

    def acquire(self) -> _PooledConnection:
        while True:
            with self._lock:
                conn = self._idle.pop() if self._idle else None
            if conn is None:
                conn = self._factory()
                try:
                    self._clear_tenant(conn)
                except BaseException:
                    self.discard(conn)
                    raise
                return _PooledConnection(self, conn)
            if self._reset_for_reuse(conn):
                return _PooledConnection(self, conn)
            self.discard(conn)

    @staticmethod
    def _clear_tenant(conn: Any) -> None:
        with conn.cursor() as cur:
            cur.execute("RESET ALL")
            cur.execute("RESET ROLE")
            cur.execute(_TENANT_CLEAR_SQL)
        conn.commit()

    def _reset_for_reuse(self, conn: Any) -> bool:
        try:
            if getattr(conn, "closed", False):
                return False
            conn.rollback()  # drop any aborted-transaction state before reuse
            self._clear_tenant(conn)
            if self._require_safe_role:
                assert_postgres_safe_role(conn, surface="PostgresEngine")
        except Exception:
            return False
        return True

    def release(self, conn: Any) -> None:
        if getattr(conn, "closed", False):
            return
        with self._lock:
            if len(self._idle) < self._max_idle:
                self._idle.append(conn)
                return
        self.discard(conn)

    def discard(self, conn: Any) -> None:
        try:
            conn.close()
        except Exception:  # pragma: no cover - a failing close is already terminal
            pass

    def close_all(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for conn in idle:
            self.discard(conn)


class PostgresEngine(_EngineCommonMixin, _EngineCustodyMixin):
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
        # Connection reuse is a byte-parity speed decision: tenant RLS stays
        # bound per transaction via _set_tenant and the pool clears session
        # residue on every acquire. MNEMOSYNE_PG_CONN_REUSE=0 is the
        # kill-switch back to one fresh connection per connect().
        self._conn_reuse = env_flag("MNEMOSYNE_PG_CONN_REUSE", default=True)
        # psycopg3 already auto-prepares repeated statements, but the retrieval
        # hot path benefits from preparing immediately on pooled connections.
        # Keep a kill-switch for PgBouncer transaction-pool or debugging lanes.
        self._prepare_hot_queries = env_flag(
            "MNEMOSYNE_PG_PREPARE_HOT_QUERIES", default=True
        )
        self._pool: _PostgresConnectionPool | None = None
        self._pool_lock = threading.Lock()
        self._calibration_cache: dict[tuple[str, str], CalibrationSet] = {}
        self._calibration_cache_lock = threading.Lock()
        self._isotonic_cache: dict[tuple[str, str], IsotonicCalibrator] = {}
        self._isotonic_cache_lock = threading.Lock()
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
        if not self._conn_reuse:
            return self._new_connection()
        pool = self._pool
        if pool is None:
            with self._pool_lock:
                pool = self._pool
                if pool is None:
                    # The pool must never hold a strong reference back to the
                    # engine (a bound self._new_connection would): deployed
                    # stateless MCP mode builds a throwaway engine per tool
                    # call and close_connections() is not on that path, so
                    # idle sockets would otherwise linger until cyclic GC.
                    # Routing the factory through a weakref keeps the engine
                    # refcount-collectable, and weakref.finalize closes the
                    # pool's idle connections deterministically the moment
                    # the engine goes away.
                    engine_ref = weakref.ref(self)

                    def _pool_factory() -> Any:
                        engine = engine_ref()
                        if engine is None:  # pragma: no cover - defensive
                            raise RuntimeError(
                                "PostgresEngine was collected; pool factory unavailable"
                            )
                        return engine._new_connection()

                    pool = self._pool = _PostgresConnectionPool(
                        _pool_factory,
                        require_safe_role=self.require_safe_role,
                    )
                    weakref.finalize(self, pool.close_all)
        return pool.acquire()

    def _new_connection(self) -> Any:
        conn = self._psycopg.connect(self.dsn)
        _read_naive_datetimes_as_local_time(conn)
        if self.require_safe_role:
            assert_postgres_safe_role(conn, surface="PostgresEngine")
        try:
            _check_schema_version(conn)
        except Exception:
            conn.close()
            raise
        return conn

    def close_connections(self) -> None:
        """Close idle pooled connections; the pool refills lazily on demand."""
        if self._pool is not None:
            self._pool.close_all()

    def close(self) -> None:
        """Close idle pooled connections (engine protocol lifecycle hook)."""
        self.close_connections()

    @staticmethod
    def _set_tenant(cur: Any, db_tenant_id: str) -> None:
        cur.execute(
            "SELECT set_config('mnemosyne.tenant_id', %s, true)", (str(db_tenant_id),)
        )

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
    def _source_operation_scope(self, tenant_id: str, branch: str):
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
            with self._source_operation_scope(tenant_id, branch):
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
        with self._source_operation_scope(tenant_id, branch):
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
                    self._set_tenant(cur, db_tenant_id)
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
            "SELECT set_config('hnsw.ef_search', %s, true)",
            (str(_pgvector_hnsw_ef_search(filt)),),
        )
        cur.execute(
            "SELECT set_config('hnsw.iterative_scan', %s, true)",
            (_PGVECTOR_HNSW_ITERATIVE_SCAN,),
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

        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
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

    def vector_backfill_plan(
        self, tenant_id: str, branch: str = "main", limit: int = 20
    ) -> dict[str, Any]:
        """Read-only, redacted sample of rows blocking clean vector hygiene."""

        sample_limit = max(0, int(limit))
        snapshot = self.vector_hygiene_snapshot(tenant_id, branch=branch)
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        evidence_rows: list[dict[str, Any]] = []
        assertion_rows: list[dict[str, Any]] = []
        if sample_limit:
            with self.connect() as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                    self._set_tenant(cur, db_tenant_id)
                    cur.execute(
                        """
                        SELECT encode(cid, 'hex') AS row_id, content, source_type,
                               trust_tier, sensitivity, embedding_partition
                        FROM evidence
                        WHERE tenant_id = %s
                          AND branch = %s
                          AND erased = false AND retired_at IS NULL
                          AND embedding IS NULL
                          AND embedding_partition <> 'none'
                        ORDER BY transaction_time ASC, cid ASC
                        LIMIT %s
                        """,
                        (db_tenant_id, branch, sample_limit),
                    )
                    evidence_rows = list(cur.fetchall())
                    cur.execute(
                        """
                        SELECT id::text AS row_id, subject, predicate, object, scope,
                               status, trust_tier, sensitivity, embedding_partition
                        FROM assertions
                        WHERE tenant_id = %s
                          AND branch = %s
                          AND embedding IS NULL
                          AND embedding_partition <> 'none'
                        ORDER BY transaction_time ASC, id ASC
                        LIMIT %s
                        """,
                        (db_tenant_id, branch, sample_limit),
                    )
                    assertion_rows = list(cur.fetchall())
        evidence_candidates = [
            {
                "table": "evidence",
                "row_id": str(row.get("row_id") or ""),
                "content_hash_sha256": sha256(
                    str(row.get("content") or "").encode()
                ).hexdigest(),
                "source_type": row.get("source_type"),
                "trust_tier": row.get("trust_tier"),
                "sensitivity": int(row.get("sensitivity") or 0),
                "embedding_partition": row.get("embedding_partition"),
            }
            for row in evidence_rows
        ]
        assertion_candidates = [
            {
                "table": "assertions",
                "row_id": str(row.get("row_id") or ""),
                "statement_hash_sha256": sha256(
                    "\0".join(
                        str(row.get(part) or "")
                        for part in ("subject", "predicate", "object", "scope")
                    ).encode()
                ).hexdigest(),
                "status": row.get("status"),
                "trust_tier": row.get("trust_tier"),
                "sensitivity": int(row.get("sensitivity") or 0),
                "embedding_partition": row.get("embedding_partition"),
            }
            for row in assertion_rows
        ]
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
            "sampled": len(evidence_candidates) + len(assertion_candidates),
            "truncated": evidence_backlog > len(evidence_candidates)
            or assertion_backlog > len(assertion_candidates),
            "candidates": evidence_candidates + assertion_candidates,
            "redaction": {
                "raw_content_omitted": True,
                "content_hash_sha256_reported": True,
                "statement_hash_sha256_reported": True,
            },
        }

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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                self._ensure_evidence_vector_schema(cur)
                cur.execute(
                    """
                    SELECT encode(cid, 'hex') AS row_id, content, source_type,
                           trust_tier, sensitivity, embedding_partition
                    FROM evidence
                    WHERE tenant_id = %s
                      AND branch = %s
                      AND erased = false AND retired_at IS NULL
                      AND embedding IS NULL
                      AND embedding_partition <> 'none'
                    ORDER BY transaction_time ASC, cid ASC
                    LIMIT %s
                    """,
                    (db_tenant_id, branch, batch_limit),
                )
                evidence_rows = list(cur.fetchall())
                cur.execute(
                    """
                    SELECT id::text AS row_id, subject, predicate, object, scope,
                           status, trust_tier, sensitivity, embedding_partition
                    FROM assertions
                    WHERE tenant_id = %s
                      AND branch = %s
                      AND embedding IS NULL
                      AND embedding_partition <> 'none'
                    ORDER BY transaction_time ASC, id ASC
                    LIMIT %s
                    """,
                    (db_tenant_id, branch, batch_limit),
                )
                assertion_rows = list(cur.fetchall())

        applied: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        for row in evidence_rows:
            row_id = str(row.get("row_id") or "")
            content = str(row.get("content") or "")
            try:
                ok = self.set_evidence_embedding(
                    tenant_id,
                    row_id,
                    _partition_embed(
                        self.adapters.embedding,
                        content,
                        str(row.get("embedding_partition") or ""),
                    ),
                    branch=branch,
                    actor=actor,
                    source=source,
                    space=embedding_space_id(self.adapters.embedding),
                )
            except (
                Exception
            ) as exc:  # pragma: no cover - defensive for live provider failures.
                failures.append(
                    {
                        "table": "evidence",
                        "row_id": row_id,
                        "reason": type(exc).__name__,
                    }
                )
                continue
            applied.append(
                {
                    "table": "evidence",
                    "row_id": row_id,
                    "content_hash_sha256": sha256(content.encode()).hexdigest(),
                    "embedding_partition": row.get("embedding_partition"),
                    "applied": bool(ok),
                }
            )
            if not ok:
                failures.append(
                    {
                        "table": "evidence",
                        "row_id": row_id,
                        "reason": "engine_update_failed",
                    }
                )

        if assertion_rows:
            with self.connect() as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                    self._set_tenant(cur, db_tenant_id)
                    self._ensure_evidence_vector_schema(cur)
                    for row in assertion_rows:
                        row_id = str(row.get("row_id") or "")
                        statement = f"{row.get('subject') or ''} {row.get('predicate') or ''} {row.get('object') or ''}"
                        try:
                            embedding = _partition_embed(
                                self.adapters.embedding,
                                statement,
                                str(row.get("embedding_partition") or ""),
                            )
                            cur.execute(
                                """
                                UPDATE assertions
                                SET embedding = %s::vector
                                WHERE tenant_id = %s
                                  AND branch = %s
                                  AND id = %s::uuid
                                  AND embedding IS NULL
                                  AND embedding_partition <> 'none'
                                """,
                                (
                                    _vector_literal(embedding),
                                    db_tenant_id,
                                    branch,
                                    row_id,
                                ),
                            )
                            updated = getattr(cur, "rowcount", None)
                            ok = updated is None or int(updated) > 0
                            if ok and updated is not None:
                                self._stamp_item_space(
                                    cur, "assertions", self._embedding_space_column(cur, "assertions"),
                                    embedding_space_id(self.adapters.embedding),
                                    "tenant_id = %s AND branch = %s AND id = %s::uuid",
                                    (db_tenant_id, branch, row_id),
                                )
                            if ok:
                                self._audit(
                                    cur,
                                    db_tenant_id,
                                    actor,
                                    "backfill_assertion_embedding",
                                    row_id,
                                    {
                                        "branch": branch,
                                        "embedding_dims": len(embedding),
                                        "embedding_partition": row.get(
                                            "embedding_partition"
                                        ),
                                    },
                                    source=source,
                                    trust_tier=row.get("trust_tier"),
                                )
                        except Exception as exc:  # pragma: no cover - defensive for live provider failures.
                            failures.append(
                                {
                                    "table": "assertions",
                                    "row_id": row_id,
                                    "reason": type(exc).__name__,
                                }
                            )
                            continue
                        applied.append(
                            {
                                "table": "assertions",
                                "row_id": row_id,
                                "statement_hash_sha256": sha256(
                                    "\0".join(
                                        str(row.get(part) or "")
                                        for part in (
                                            "subject",
                                            "predicate",
                                            "object",
                                            "scope",
                                        )
                                    ).encode()
                                ).hexdigest(),
                                "embedding_partition": row.get("embedding_partition"),
                                "applied": ok,
                            }
                        )
                        if not ok:
                            failures.append(
                                {
                                    "table": "assertions",
                                    "row_id": row_id,
                                    "reason": "engine_update_failed",
                                }
                            )

        after = self.vector_hygiene_snapshot(tenant_id, branch=branch)
        return {
            "backend": "postgres",
            "tenant_id": tenant_id,
            "branch": branch,
            "ok": not failures,
            "complete": bool(after.get("ok")),
            "limit_per_table": batch_limit,
            "applied_count": len([item for item in applied if item["applied"]]),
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
        # steady state is two catalog probes: ALTER TABLE takes ACCESS EXCLUSIVE even as a no-op
        if cls._column_exists(cur, "entities", "updated_at") and cls._index_exists(
            cur, "entities_tenant_canonical_unique"
        ):
            return
        cur.execute(
            "ALTER TABLE entities ADD COLUMN IF NOT EXISTS source_evidence_cids BYTEA[] NOT NULL DEFAULT '{}'"
        )
        cur.execute(
            "ALTER TABLE entities ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now()"
        )
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS entities_tenant_canonical_unique ON entities (tenant_id, canonical)"
        )

    # Fixed savepoint name for privilege-guarded DDL attempts. Each guarded
    # attempt is a matched SAVEPOINT ... RELEASE (or ROLLBACK TO ... + RELEASE)
    # pair, so reusing one name across the ensure step is safe and keeps a
    # caught failure from aborting the surrounding retrieval transaction.
    _ENSURE_DDL_SAVEPOINT = "mnemosyne_ensure_ddl"
    _verified_working_memory_schemas: set[str] = set()
    _verified_working_memory_lock: threading.Lock = threading.Lock()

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
    def _index_exists(cur: Any, index_name: str) -> bool:
        """Privilege-free probe for an index by name (search_path-resolved)."""
        if not hasattr(cur, "fetchone"):
            return True
        cur.execute("SELECT 1 WHERE to_regclass(%s) IS NOT NULL", (index_name,))
        return cur.fetchone() is not None

    @staticmethod
    def _table_exists(cur: Any, table_name: str) -> bool:
        """Privilege-free probe for a table by name (search_path-resolved)."""
        if not hasattr(cur, "fetchone"):
            return True
        cur.execute("SELECT 1 WHERE to_regclass(%s) IS NOT NULL", (table_name,))
        return cur.fetchone() is not None

    @staticmethod
    def _constraint_exists(cur: Any, conname: str) -> bool:
        """Privilege-free probe for a named constraint."""
        if not hasattr(cur, "fetchone"):
            return True
        cur.execute("SELECT 1 FROM pg_constraint WHERE conname = %s", (conname,))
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
        extra_ddl: tuple[str, ...] = (),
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
            for stmt in extra_ddl:
                cur.execute(stmt)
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

    @classmethod
    def _ensure_evidence_vector_schema(cls, cur: Any) -> None:
        # Hot-path DDL elimination: the vector SQL references `embedding` and
        # `embedding_partition` verbatim, so those are ensured as REQUIRED
        # columns (existence-probed; created-or-raise). Everything else here is
        # either DML the least-privilege role may run (the partition backfills,
        # unchanged below) or acceleration/integrity DDL (CHECK constraints,
        # partitioned HNSW indexes) that is probe-gated and privilege-tolerant.
        # A correctly-provisioned deployment therefore issues ZERO owner-only
        # DDL on the query path — only cheap catalog probes plus the backfills.
        cls._ensure_required_column(
            cur,
            table="evidence",
            column="embedding",
            ddl="ALTER TABLE evidence ADD COLUMN IF NOT EXISTS embedding VECTOR(1024)",
        )
        cls._ensure_required_column(
            cur,
            table="evidence",
            column="embedding_partition",
            ddl="ALTER TABLE evidence ADD COLUMN IF NOT EXISTS embedding_partition TEXT NOT NULL DEFAULT 'none'",
            extra_ddl=(
                "ALTER TABLE evidence ALTER COLUMN embedding_partition SET DEFAULT 'none'",
            ),
        )
        cls._ensure_required_column(
            cur,
            table="assertions",
            column="embedding_partition",
            ddl="ALTER TABLE assertions ADD COLUMN IF NOT EXISTS embedding_partition TEXT NOT NULL DEFAULT 'none'",
            extra_ddl=(
                "ALTER TABLE assertions ALTER COLUMN embedding_partition SET DEFAULT 'none'",
            ),
        )
        if not cls._constraint_exists(cur, "evidence_embedding_partition_check"):
            cls._apply_optional_ddl(
                cur,
                "ALTER TABLE evidence ADD CONSTRAINT evidence_embedding_partition_check"
                " CHECK (embedding_partition IN ('public', 'private', 'none'))",
                description="constraint evidence_embedding_partition_check",
            )
        if not cls._constraint_exists(cur, "assertions_embedding_partition_check"):
            cls._apply_optional_ddl(
                cur,
                "ALTER TABLE assertions ADD CONSTRAINT assertions_embedding_partition_check"
                " CHECK (embedding_partition IN ('public', 'private', 'none'))",
                description="constraint assertions_embedding_partition_check",
            )
        cur.execute(
            """
            UPDATE evidence
            SET embedding_partition = CASE
                  WHEN erased
                    OR sensitivity >= 4
                    OR COALESCE(access_policy ? 'unknown', false)
                    OR access_policy->'restricted' = 'true'::jsonb
                    OR access_policy->'hold' = 'true'::jsonb
                    OR access_policy->'embed_ok' = 'false'::jsonb
                    OR access_policy ? 'redact_fields'
                    OR access_policy ? 'min_role_for_raw'
                    THEN 'none'
                  WHEN sensitivity >= 2
                    OR COALESCE(access_policy->>'data_class', '') <> ''
                       AND COALESCE(access_policy->>'data_class', '') <> 'standard'
                    THEN 'private'
                  ELSE 'public'
                END
            WHERE embedding_partition IS NULL
               OR embedding_partition NOT IN ('public', 'private', 'none')
               OR (
                    embedding_partition <> 'none'
                    AND (
                      erased
                      OR sensitivity >= 4
                      OR COALESCE(access_policy ? 'unknown', false)
                      OR access_policy->'restricted' = 'true'::jsonb
                      OR access_policy->'hold' = 'true'::jsonb
                      OR access_policy->'embed_ok' = 'false'::jsonb
                      OR access_policy ? 'redact_fields'
                      OR access_policy ? 'min_role_for_raw'
                    )
                  )
               OR (
                    embedding_partition = 'public'
                    AND (
                      sensitivity >= 2
                      OR COALESCE(access_policy->>'data_class', '') <> ''
                         AND COALESCE(access_policy->>'data_class', '') <> 'standard'
                    )
                  )
            """
        )
        cur.execute(
            "UPDATE evidence SET embedding = NULL WHERE embedding_partition = 'none' AND embedding IS NOT NULL"
        )
        cur.execute(
            """
            UPDATE assertions
            SET embedding_partition = CASE
                  WHEN status NOT IN ('active', 'candidate', 'contested')
                    OR sensitivity >= 4
                    OR COALESCE(access_policy ? 'unknown', false)
                    OR access_policy->'restricted' = 'true'::jsonb
                    OR access_policy->'hold' = 'true'::jsonb
                    OR access_policy->'embed_ok' = 'false'::jsonb
                    OR access_policy ? 'redact_fields'
                    OR access_policy ? 'min_role_for_raw'
                    THEN 'none'
                  WHEN sensitivity >= 2
                    OR COALESCE(access_policy->>'data_class', '') <> ''
                       AND COALESCE(access_policy->>'data_class', '') <> 'standard'
                    THEN 'private'
                  ELSE 'public'
                END
            WHERE embedding_partition IS NULL
               OR embedding_partition NOT IN ('public', 'private', 'none')
               OR (
                    embedding_partition <> 'none'
                    AND (
                      status NOT IN ('active', 'candidate', 'contested')
                      OR sensitivity >= 4
                      OR COALESCE(access_policy ? 'unknown', false)
                      OR access_policy->'restricted' = 'true'::jsonb
                      OR access_policy->'hold' = 'true'::jsonb
                      OR access_policy->'embed_ok' = 'false'::jsonb
                      OR access_policy ? 'redact_fields'
                      OR access_policy ? 'min_role_for_raw'
                    )
                  )
               OR (
                    embedding_partition = 'public'
                    AND (
                      sensitivity >= 2
                      OR COALESCE(access_policy->>'data_class', '') <> ''
                         AND COALESCE(access_policy->>'data_class', '') <> 'standard'
                    )
                  )
            """
        )
        cur.execute(
            "UPDATE assertions SET embedding = NULL WHERE embedding_partition = 'none' AND embedding IS NOT NULL"
        )
        # Legacy single-partition indexes: drop only if actually present, so the
        # owner-only DROP never fires on the steady-state hot path.
        for legacy_index in ("evidence_embedding_hnsw", "assertions_embedding_hnsw"):
            if cls._index_exists(cur, legacy_index):
                cls._apply_optional_ddl(
                    cur,
                    f"DROP INDEX IF EXISTS {legacy_index}",
                    description=f"drop legacy index {legacy_index}",
                )
        # Partitioned HNSW indexes: acceleration only — probe, then create if
        # missing; a least-privilege role degrades to a warning + seq scan.
        for index_name, table, partition in (
            ("evidence_embedding_public_hnsw", "evidence", "public"),
            ("assertions_embedding_public_hnsw", "assertions", "public"),
            ("evidence_embedding_private_hnsw", "evidence", "private"),
            ("assertions_embedding_private_hnsw", "assertions", "private"),
        ):
            if not cls._index_exists(cur, index_name):
                cls._apply_optional_ddl(
                    cur,
                    f"CREATE INDEX IF NOT EXISTS {index_name} ON {table} USING hnsw "
                    f"(embedding vector_cosine_ops) WHERE embedding_partition = '{partition}'",
                    description=f"index {index_name} (vector acceleration)",
                )
        # Rows in the `none` partition are intentionally non-embeddable and
        # have NULL vectors. Cover them with ordinary btree indexes for
        # lifecycle/audit scans; do not build dead HNSW indexes over them.
        for index_name, ddl in (
            (
                "evidence_embedding_none_btree",
                "CREATE INDEX IF NOT EXISTS evidence_embedding_none_btree ON evidence "
                "(tenant_id, branch, created_at DESC, cid) WHERE embedding_partition = 'none'",
            ),
            (
                "assertions_embedding_none_btree",
                "CREATE INDEX IF NOT EXISTS assertions_embedding_none_btree ON assertions "
                "(tenant_id, branch, status, valid_from DESC, id) WHERE embedding_partition = 'none'",
            ),
            (
                "evidence_null_embedding_fallback_idx",
                "CREATE INDEX IF NOT EXISTS evidence_null_embedding_fallback_idx ON evidence "
                "(tenant_id, branch, created_at DESC, cid) "
                "WHERE embedding IS NULL AND embedding_partition <> 'none' AND erased = false",
            ),
        ):
            if not cls._index_exists(cur, index_name):
                cls._apply_optional_ddl(cur, ddl, description=f"index {index_name}")

    @classmethod
    def _ensure_evidence_lexeme_schema(cls, cur: Any) -> None:
        # Stored generated tsvector mirrors the assertions.lexeme pattern so
        # evidence lexical search stops recomputing to_tsvector per row at
        # query time. GENERATED ALWAYS pins the column to exactly the prior
        # query-time expression, so ranking-function inputs stay byte-identical.
        # Steady state = two catalog probes, no DDL: the column is REQUIRED (the
        # query names `e.lexeme` under coalesce) so a missing-and-uncreatable
        # column fails loud; the GIN index is pure acceleration and degrades to
        # a warning under a least-privilege role.
        cls._ensure_required_column(
            cur,
            table="evidence",
            column="lexeme",
            ddl=(
                "ALTER TABLE evidence ADD COLUMN IF NOT EXISTS lexeme TSVECTOR"
                " GENERATED ALWAYS AS (to_tsvector('english', left(coalesce(content, ''), 300000))) STORED"
            ),
        )
        if not cls._index_exists(cur, "evidence_lexeme_gin"):
            cls._apply_optional_ddl(
                cur,
                "CREATE INDEX IF NOT EXISTS evidence_lexeme_gin ON evidence USING gin (lexeme)",
                description="index evidence_lexeme_gin (evidence lexical acceleration)",
            )

    @classmethod
    def _ensure_evidence_temporal_lexeme_schema(cls, cur: Any) -> None:
        cls._ensure_required_column(
            cur,
            table="evidence",
            column="temporal_lexeme",
            ddl="ALTER TABLE evidence ADD COLUMN IF NOT EXISTS temporal_lexeme TSVECTOR",
        )
        if not cls._index_exists(cur, "evidence_temporal_lexeme_gin"):
            cls._apply_optional_ddl(
                cur,
                "CREATE INDEX IF NOT EXISTS evidence_temporal_lexeme_gin ON evidence USING gin (temporal_lexeme)",
                description="index evidence_temporal_lexeme_gin (write-time temporal anchor acceleration)",
            )
        # Per-row resolver version: rows an older release wrote stay 0 and are re-derived.
        cls._ensure_required_column(
            cur,
            table="evidence",
            column="anchor_version",
            ddl="ALTER TABLE evidence ADD COLUMN IF NOT EXISTS anchor_version INTEGER NOT NULL DEFAULT 0",
        )
        if not cls._index_exists(cur, "evidence_anchor_version_idx"):
            cls._apply_optional_ddl(
                cur,
                "CREATE INDEX IF NOT EXISTS evidence_anchor_version_idx ON evidence (tenant_id, anchor_version)",
                description="index evidence_anchor_version_idx (stale temporal anchor probe)",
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
        if cls._table_exists(cur, "evidence_segment_vectors"):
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
        cur.execute("ALTER TABLE evidence_segment_vectors ENABLE ROW LEVEL SECURITY")
        cur.execute("ALTER TABLE evidence_segment_vectors FORCE ROW LEVEL SECURITY")
        cur.execute(
            "DROP POLICY IF EXISTS evidence_segment_vectors_tenant_isolation ON evidence_segment_vectors"
        )
        cur.execute(
            """
            CREATE POLICY evidence_segment_vectors_tenant_isolation ON evidence_segment_vectors
              USING (tenant_id = mnemosyne_current_tenant())
              WITH CHECK (tenant_id = mnemosyne_current_tenant())
            """
        )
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
              AFTER UPDATE OF embedding, content, erased ON evidence
              FOR EACH ROW
              WHEN (OLD.embedding IS DISTINCT FROM NEW.embedding OR OLD.content IS DISTINCT FROM NEW.content OR NEW.erased)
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
        cur.execute("ALTER TABLE graph_ppr_cache ENABLE ROW LEVEL SECURITY")
        cur.execute("ALTER TABLE graph_ppr_cache FORCE ROW LEVEL SECURITY")
        cur.execute(
            "DROP POLICY IF EXISTS graph_ppr_cache_tenant_isolation ON graph_ppr_cache"
        )
        cur.execute(
            """
            CREATE POLICY graph_ppr_cache_tenant_isolation ON graph_ppr_cache
              USING (tenant_id = mnemosyne_current_tenant())
              WITH CHECK (tenant_id = mnemosyne_current_tenant())
            """
        )

    @classmethod
    def _ensure_isotonic_calibrators_schema(cls, cur: Any) -> None:
        if cls._table_exists(cur, "isotonic_calibrators"):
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
        cur.execute("ALTER TABLE isotonic_calibrators ENABLE ROW LEVEL SECURITY")
        cur.execute("ALTER TABLE isotonic_calibrators FORCE ROW LEVEL SECURITY")
        cur.execute(
            "DROP POLICY IF EXISTS isotonic_calibrators_tenant_isolation ON isotonic_calibrators"
        )
        cur.execute(
            """
            CREATE POLICY isotonic_calibrators_tenant_isolation ON isotonic_calibrators
              USING (tenant_id = mnemosyne_current_tenant())
              WITH CHECK (tenant_id = mnemosyne_current_tenant())
            """
        )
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

    @classmethod
    def _ensure_working_memory_schema(cls, cur: Any, dsn: str | None = None) -> None:
        if not hasattr(cur, "fetchone"):
            return
        conn = getattr(cur, "connection", getattr(cur, "_conn", None))
        conn_dsn = getattr(getattr(conn, "info", None), "dsn", None)
        key = dsn or conn_dsn
        if key and key in cls._verified_working_memory_schemas:
            return

        with cls._verified_working_memory_lock:
            if key and key in cls._verified_working_memory_schemas:
                return
            cls._ensure_required_column(
                cur,
                table="working_memory",
                column="salience",
                ddl="ALTER TABLE working_memory ADD COLUMN IF NOT EXISTS salience REAL NOT NULL DEFAULT 0.5",
            )
            cls._ensure_required_column(
                cur,
                table="working_memory",
                column="access_count",
                ddl="ALTER TABLE working_memory ADD COLUMN IF NOT EXISTS access_count INTEGER NOT NULL DEFAULT 0",
            )
            cls._ensure_required_column(
                cur,
                table="working_memory",
                column="last_accessed_at",
                ddl="ALTER TABLE working_memory ADD COLUMN IF NOT EXISTS last_accessed_at TIMESTAMPTZ",
            )
            cls._ensure_required_column(
                cur,
                table="working_memory",
                column="superseded_by",
                ddl="ALTER TABLE working_memory ADD COLUMN IF NOT EXISTS superseded_by TEXT",
            )
            if not cls._index_exists(cur, "working_memory_eviction_idx"):
                cls._apply_optional_ddl(
                    cur,
                    "CREATE INDEX IF NOT EXISTS working_memory_eviction_idx "
                    "ON working_memory(tenant_id, session_id, status, salience, created_at) "
                    "WHERE status = 'active'",
                    description="working_memory_eviction_idx",
                )
            if key:
                cls._verified_working_memory_schemas.add(key)

    @staticmethod
    def _working_from_row(row: dict[str, Any]) -> WorkingMemoryItem:
        return _working_from_values(
            _working_payload(
                WorkingMemoryItem(
                    item_id=str(row["item_id"]),
                    tenant_id=str(row.get("tenant_name") or row["tenant_id"]),
                    session_id=str(row["external_session_id"]),
                    user_id=str(row["external_user_id"]),
                    agent_id=str(row["agent_id"]),
                    kind=str(row["kind"]),
                    task_id=str(row["task_id"]),
                    content=str(row["content"]),
                    created_at=row["created_at"],
                    expires_at=row["expires_at"],
                    evidence_ids=_bytes_list_to_cids(row.get("evidence_ids")),
                    trust_tier=int(row["trust_tier"]),
                    access_policy=dict(row.get("access_policy") or {}),
                    metadata=dict(row.get("metadata") or {}),
                    capability_tags=list(row.get("capability_tags") or []),
                    sensitivity=int(row["sensitivity"]),
                    salience=float(
                        row.get("salience", 0.5)
                        if row.get("salience") is not None
                        else 0.5
                    ),
                    access_count=int(
                        row.get("access_count", 0)
                        if row.get("access_count") is not None
                        else 0
                    ),
                    last_accessed_at=row.get("last_accessed_at"),
                    status=str(row["status"]),
                    expired_at=row.get("expired_at"),
                    superseded_by=row.get("superseded_by"),
                )
            )
        )

    def _working_provenance(
        self, cur: Any, values: dict[str, Any]
    ) -> tuple[int, list[str], int, dict[str, Any]]:
        """Validate source ownership and derive the effective security envelope."""

        trust_tiers = [values["trust_tier"]]
        capability_tags = {tag.strip().lower() for tag in values["capability_tags"]}
        if values["trust_tier"] > self.policy.max_trust_tier:
            raise PermissionError(
                "working item exceeds the working write trust ceiling"
            )
        sensitivities = [values["sensitivity"]]
        access_policies = [
            validate_access_policy(
                values["access_policy"],
                tenant_id=values["tenant_id"],
                location="working_memory.access_policy",
            )
        ]
        db_tenant_id = _stable_uuid("tenant", values["tenant_id"])
        db_user_id = _stable_uuid("user", values["user_id"])
        db_session_id = _stable_uuid("session", values["session_id"])
        for cid in values["evidence_ids"]:
            try:
                cid_bytes = _cid_to_bytes(cid)
            except ValueError as exc:
                raise ValueError(
                    f"evidence {cid!r} is missing or outside the working tenant"
                ) from exc
            cur.execute(
                """
                SELECT user_id, session_id, erased, retired_at, trust_tier, capability_tags,
                       sensitivity, access_policy
                FROM evidence
                WHERE tenant_id = %s AND branch = 'main' AND cid = %s
                """,
                (db_tenant_id, cid_bytes),
            )
            row = cur.fetchone()
            if row is None:
                raise ValueError(
                    f"evidence {cid!r} is missing or outside the working tenant"
                )
            if bool(row["erased"]) or row.get("retired_at") is not None:
                raise ValueError(f"evidence {cid!r} is erased or retired")
            if str(row["user_id"]) != db_user_id:
                raise ValueError("working item user must match originating evidence")
            if row["session_id"] is None or str(row["session_id"]) != db_session_id:
                raise ValueError("working item session must match originating evidence")
            trust_tier = row["trust_tier"]
            if type(trust_tier) is not int or not int(
                TrustTier.DIRECT_USER
            ) <= trust_tier <= int(TrustTier.UNTRUSTED_EXTERNAL):
                raise ValueError("originating evidence trust tier is invalid")
            if trust_tier > int(self.policy.max_trust_tier):
                raise PermissionError(
                    "originating evidence exceeds the working write trust ceiling"
                )
            trust_tiers.append(trust_tier)
            source_tags = list(row["capability_tags"] or [])
            if type(source_tags) is not list or any(
                type(tag) is not str or not tag.strip() for tag in source_tags
            ):
                raise ValueError("originating evidence capability tags are invalid")
            normalized_source_tags = [tag.strip().lower() for tag in source_tags]
            capability_tags.update(normalized_source_tags)
            sensitivity = row["sensitivity"]
            if (
                type(sensitivity) is not int
                or isinstance(sensitivity, bool)
                or sensitivity < 0
            ):
                raise ValueError("originating evidence sensitivity is invalid")
            sensitivities.append(sensitivity)
            access_policies.append(
                validate_access_policy(
                    dict(row["access_policy"] or {}),
                    tenant_id=values["tenant_id"],
                    location="evidence.access_policy",
                )
            )
        effective_policy = merge_access_policies(
            access_policies, tenant_id=values["tenant_id"]
        )
        values["capability_tags"] = sorted(capability_tags)
        values["sensitivity"] = max(sensitivities)
        values["access_policy"] = effective_policy
        return (
            max(trust_tiers),
            values["capability_tags"],
            values["sensitivity"],
            effective_policy,
        )

    def _working_read_values(
        self, values: dict[str, Any], *, context: Mapping[str, Any] | None
    ) -> dict[str, Any] | None:
        """Apply caller-scoped policy before returning working-memory data."""

        if context is None:
            return copy.deepcopy(values)
        context_tenant = str(context.get("tenant_id") or context.get("tenant") or "")
        if context_tenant != values["tenant_id"]:
            return None
        context_user = str(context.get("user_id") or context.get("subject") or "")
        if context_user != values["user_id"]:
            return None
        decision = may_read_item(
            item_tenant_id=values["tenant_id"],
            sensitivity=int(values["sensitivity"]),
            access_policy=values["access_policy"],
            context=context,
            policy_max_sensitivity=self.policy.max_sensitivity,
            status=values["status"],
        )
        if not decision.allowed:
            return None
        redacted_values = copy.deepcopy(values)
        redacted_values["content"] = apply_text_redactions(
            str(redacted_values["content"]), redacted_values["access_policy"], decision
        )[0]
        redacted_values["metadata"], _ = apply_record_redactions(
            redacted_values["metadata"], redacted_values["access_policy"], decision
        )
        return redacted_values

    @staticmethod
    def _working_insert_values(
        values: dict[str, Any],
        db_tenant_id: str,
        db_session_id: str,
        db_user_id: str,
        jsonb: Any,
    ) -> tuple[Any, ...]:
        return (
            db_tenant_id,
            db_session_id,
            values["session_id"],
            values["item_id"],
            db_user_id,
            values["user_id"],
            values["agent_id"],
            values["kind"],
            values["task_id"],
            values["content"],
            values["created_at"],
            values["expires_at"],
            values["trust_tier"],
            values["capability_tags"],
            values["sensitivity"],
            values["status"],
            values["expired_at"],
            _cid_list_to_bytes(values["evidence_ids"]),
            jsonb(values["access_policy"]),
            jsonb(values["metadata"]),
            values["salience"],
            values["access_count"],
            values["last_accessed_at"],
            values["superseded_by"],
        )

    def _evict_working_session_capacity(
        self,
        cur: Any,
        db_tenant_id: str,
        db_session_id: str,
        tenant_name: str,
        incoming_created_at: datetime,
        capacity: int | None,
        actor: str,
    ) -> None:
        if capacity is None or capacity <= 0:
            return
        cur.execute(
            """
            SELECT COUNT(*) AS count
            FROM working_memory
            WHERE tenant_id = %s AND session_id = %s AND status = 'active'
            """,
            (db_tenant_id, db_session_id),
        )
        row = cur.fetchone()
        active_count = row["count"] if row else 0
        if active_count + 1 <= capacity:
            return
        deficit = (active_count + 1) - capacity
        cur.execute(
            """
            SELECT w.*, t.name AS tenant_name
            FROM working_memory w
            JOIN tenants t ON t.id = w.tenant_id
            WHERE w.tenant_id = %s AND w.session_id = %s AND w.status = 'active'
              AND w.kind NOT IN ('active_goal', 'active_constraint', 'current_plan')
            ORDER BY w.salience ASC, w.created_at ASC, w.item_id ASC
            LIMIT %s
            FOR UPDATE
            """,
            (db_tenant_id, db_session_id, deficit),
        )
        candidates = list(cur.fetchall())
        for cand_row in candidates:
            cand_item = self._working_from_row(cand_row)
            cand_values = _working_payload(cand_item)
            try:
                trust_tier, capability_tags, sensitivity, access_policy = (
                    self._working_provenance(cur, cand_values)
                )
            except (PermissionError, ValueError):
                trust_tier = cand_values["trust_tier"]
                capability_tags = cand_values["capability_tags"]
                sensitivity = cand_values["sensitivity"]
                access_policy = cand_values["access_policy"]
            cand_values.update(
                trust_tier=trust_tier,
                capability_tags=capability_tags,
                sensitivity=sensitivity,
                access_policy=access_policy,
                status="expired",
                expired_at=incoming_created_at,
            )
            cand_values["metadata"] = dict(cand_values["metadata"] or {})
            cand_values["metadata"]["evicted"] = True
            cand_values["metadata"]["eviction_reason"] = "capacity"
            cur.execute(
                """
                UPDATE working_memory
                SET status = 'expired', expired_at = %s, metadata = %s
                WHERE tenant_id = %s AND session_id = %s AND item_id = %s AND status = 'active'
                """,
                (
                    incoming_created_at,
                    self._jsonb(cand_values["metadata"]),
                    db_tenant_id,
                    db_session_id,
                    cand_values["item_id"],
                ),
            )
            audit_diff = _working_audit_diff(
                cand_values, status="expired", sweep=incoming_created_at
            )
            audit_diff["reason"] = "capacity_eviction"
            self._audit(
                cur,
                db_tenant_id,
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
                        "tenant_id": tenant_name,
                        "session_id": cand_values["session_id"],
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
        """Persist one working item and its audit receipt in one transaction."""

        if not isinstance(item, WorkingMemoryItem):
            raise TypeError("item must be a WorkingMemoryItem")
        values = _working_payload(item)
        if values["status"] != "active":
            raise ValueError("put_working accepts only active working items")
        self.ensure_tenant_and_branch(values["tenant_id"])
        db_tenant_id = _stable_uuid("tenant", values["tenant_id"])
        db_session_id = _stable_uuid("session", values["session_id"])
        db_user_id = _stable_uuid("user", values["user_id"])
        try:
            with self.connect() as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                    self._set_tenant(cur, db_tenant_id)
                    self._lock_working_tenant(cur, values["tenant_id"])
                    self._ensure_working_memory_schema(cur, self.dsn)
                    effective_capacity = (
                        max_working_items_per_session
                        if max_working_items_per_session is not None
                        else getattr(self.policy, "max_working_items_per_session", None)
                    )
                    self._evict_working_session_capacity(
                        cur,
                        db_tenant_id,
                        db_session_id,
                        values["tenant_id"],
                        values["created_at"],
                        effective_capacity,
                        actor=values["agent_id"],
                    )
                    trust_tier, capability_tags, sensitivity, access_policy = (
                        self._working_provenance(cur, values)
                    )
                    values.update(
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                        sensitivity=sensitivity,
                        access_policy=access_policy,
                    )
                    cur.execute(
                        """
                        INSERT INTO working_memory(
                          tenant_id, session_id, external_session_id, item_id,
                          user_id, external_user_id, agent_id, kind, task_id, content,
                          created_at, expires_at, trust_tier, capability_tags, sensitivity,
                          status, expired_at, evidence_ids, access_policy, metadata,
                          salience, access_count, last_accessed_at, superseded_by
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                                  %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                                  %s, %s, %s, %s)
                        """,
                        self._working_insert_values(
                            values, db_tenant_id, db_session_id, db_user_id, self._jsonb
                        ),
                    )
                    audit_inserted = self._audit(
                        cur,
                        db_tenant_id,
                        values["agent_id"],
                        "put_working",
                        values["item_id"],
                        _working_audit_diff(values, status="active"),
                        source="working_memory",
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                        event_id=_working_event_id(values, "put_working"),
                        occurred_at=values["created_at"],
                    )
                    if not audit_inserted:
                        raise ValueError(
                            f"working item {values['item_id']!r} has an existing audit lifecycle"
                        )
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "23505":
                raise ValueError(
                    f"working item {values['item_id']!r} already exists"
                ) from exc
            raise
        item.trust_tier = trust_tier
        item.capability_tags = list(capability_tags)
        item.sensitivity = sensitivity
        item.access_policy = copy.deepcopy(access_policy)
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
        self.ensure_tenant_and_branch(values["tenant_id"])
        db_tenant_id = _stable_uuid("tenant", values["tenant_id"])
        db_session_id = _stable_uuid("session", values["session_id"])
        db_user_id = _stable_uuid("user", values["user_id"])

        try:
            with self.connect() as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                    self._set_tenant(cur, db_tenant_id)
                    self._lock_working_tenant(cur, values["tenant_id"])
                    self._ensure_working_memory_schema(cur, self.dsn)

                    cur.execute(
                        "SELECT 1 FROM working_memory WHERE tenant_id = %s AND session_id = %s AND item_id = %s",
                        (db_tenant_id, db_session_id, values["item_id"]),
                    )
                    if cur.fetchone() is not None:
                        raise ValueError(
                            f"working item {values['item_id']!r} already exists"
                        )

                    items_to_supersede: list[dict[str, Any]] = []
                    if supersedes_item_id is not None:
                        cur.execute(
                            """
                            SELECT w.*, t.name AS tenant_name
                            FROM working_memory w
                            JOIN tenants t ON t.id = w.tenant_id
                            WHERE w.tenant_id = %s AND w.session_id = %s AND w.item_id = %s AND w.status = 'active'
                            FOR UPDATE
                            """,
                            (db_tenant_id, db_session_id, supersedes_item_id),
                        )
                        row = cur.fetchone()
                        if row is None:
                            raise KeyError(
                                f"working item to supersede {supersedes_item_id!r} not found in session"
                            )
                        items_to_supersede.append(
                            _working_payload(self._working_from_row(row))
                        )
                    elif singleton_kind or values["kind"] in {
                        "active_goal",
                        "current_plan",
                    }:
                        cur.execute(
                            """
                            SELECT w.*, t.name AS tenant_name
                            FROM working_memory w
                            JOIN tenants t ON t.id = w.tenant_id
                            WHERE w.tenant_id = %s AND w.session_id = %s AND w.status = 'active' AND w.kind = %s
                            FOR UPDATE
                            """,
                            (db_tenant_id, db_session_id, values["kind"]),
                        )
                        rows = cur.fetchall()
                        items_to_supersede.extend(
                            _working_payload(self._working_from_row(r)) for r in rows
                        )
                    else:
                        raise ValueError(
                            "supersedes_item_id is required when singleton_kind is not enabled"
                        )

                    superseded_ids = []
                    for old_val in items_to_supersede:
                        try:
                            old_tt, old_ct, old_sens, old_ap = self._working_provenance(
                                cur, old_val
                            )
                        except (PermissionError, ValueError):
                            old_tt = old_val["trust_tier"]
                            old_ct = old_val["capability_tags"]
                            old_sens = old_val["sensitivity"]
                            old_ap = old_val["access_policy"]
                        old_val.update(
                            trust_tier=old_tt,
                            capability_tags=old_ct,
                            sensitivity=old_sens,
                            access_policy=old_ap,
                            status="expired",
                            expired_at=values["created_at"],
                            superseded_by=values["item_id"],
                        )
                        old_val["metadata"] = dict(old_val["metadata"] or {})
                        old_val["metadata"]["superseded_by"] = values["item_id"]
                        superseded_ids.append(old_val["item_id"])

                        cur.execute(
                            """
                            UPDATE working_memory
                            SET status = 'expired', expired_at = %s, superseded_by = %s, metadata = %s
                            WHERE tenant_id = %s AND session_id = %s AND item_id = %s AND status = 'active'
                            """,
                            (
                                values["created_at"],
                                values["item_id"],
                                self._jsonb(old_val["metadata"]),
                                db_tenant_id,
                                db_session_id,
                                old_val["item_id"],
                            ),
                        )
                        old_diff = _working_audit_diff(
                            old_val, status="expired", sweep=values["created_at"]
                        )
                        old_diff["superseded_by"] = values["item_id"]
                        self._audit(
                            cur,
                            db_tenant_id,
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
                                    "tenant_id": values["tenant_id"],
                                    "session_id": values["session_id"],
                                    "item_id": old_val["item_id"],
                                    "op": "replace_working_supersede",
                                    "superseded_by": values["item_id"],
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
                        cur,
                        db_tenant_id,
                        db_session_id,
                        values["tenant_id"],
                        values["created_at"],
                        effective_capacity,
                        actor=values["agent_id"],
                    )

                    trust_tier, capability_tags, sensitivity, access_policy = (
                        self._working_provenance(cur, values)
                    )
                    values.update(
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                        sensitivity=sensitivity,
                        access_policy=access_policy,
                    )
                    cur.execute(
                        """
                        INSERT INTO working_memory(
                          tenant_id, session_id, external_session_id, item_id,
                          user_id, external_user_id, agent_id, kind, task_id, content,
                          created_at, expires_at, trust_tier, capability_tags, sensitivity,
                          status, expired_at, evidence_ids, access_policy, metadata,
                          salience, access_count, last_accessed_at, superseded_by
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                                  %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                                  %s, %s, %s, %s)
                        """,
                        self._working_insert_values(
                            values, db_tenant_id, db_session_id, db_user_id, self._jsonb
                        ),
                    )
                    put_diff = _working_audit_diff(values, status="active")
                    if superseded_ids:
                        put_diff["supersedes"] = list(superseded_ids)
                    self._audit(
                        cur,
                        db_tenant_id,
                        values["agent_id"],
                        "put_working",
                        values["item_id"],
                        put_diff,
                        source="working_memory",
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                        event_id=_working_event_id(values, "put_working"),
                        occurred_at=values["created_at"],
                    )
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "23505":
                raise ValueError(
                    f"working item {values['item_id']!r} already exists"
                ) from exc
            raise

        item.trust_tier = trust_tier
        item.capability_tags = list(capability_tags)
        item.sensitivity = sensitivity
        item.access_policy = copy.deepcopy(access_policy)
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
    ) -> WorkingMemoryItem | None:
        """Rehearse an active working item, incrementing access_count and updating last_accessed_at."""
        clock_arg = accessed_at if accessed_at is not None else touched_at
        clock = (
            _working_datetime(clock_arg, "accessed_at")
            if clock_arg is not None
            else utc_now()
        )
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        db_session_id = _stable_uuid("session", session_id)

        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._lock_working_tenant(cur, tenant_id)
                self._ensure_working_memory_schema(cur, self.dsn)
                cur.execute(
                    """
                    SELECT w.*, t.name AS tenant_name
                    FROM working_memory w
                    JOIN tenants t ON t.id = w.tenant_id
                    WHERE w.tenant_id = %s AND w.session_id = %s AND w.item_id = %s
                      AND w.status = 'active' AND w.created_at <= %s
                    FOR UPDATE
                    """,
                    (db_tenant_id, db_session_id, item_id, clock),
                )
                row = cur.fetchone()
                if row is None:
                    return None

                item = self._working_from_row(row)
                values = _working_payload(item)
                hard_ceiling = values["created_at"] + timedelta(hours=24)
                if clock > hard_ceiling:
                    return None
                try:
                    trust_tier, capability_tags, sensitivity, access_policy = (
                        self._working_provenance(cur, values)
                    )
                except (PermissionError, ValueError):
                    return None
                values.update(
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                    sensitivity=sensitivity,
                    access_policy=access_policy,
                )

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

                cur.execute(
                    """
                    UPDATE working_memory
                    SET access_count = %s, last_accessed_at = %s, salience = %s, expires_at = %s
                    WHERE tenant_id = %s AND session_id = %s AND item_id = %s AND status = 'active'
                    """,
                    (
                        values["access_count"],
                        values["last_accessed_at"],
                        values["salience"],
                        values["expires_at"],
                        db_tenant_id,
                        db_session_id,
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
                self._audit(
                    cur,
                    db_tenant_id,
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
                            "clock": clock.isoformat(),
                        },
                    ),
                    occurred_at=clock,
                )

                readable = self._working_read_values(values, context=None)
                return _working_from_values(readable) if readable is not None else None

    def get_working(
        self,
        tenant_id: str,
        session_id: str,
        item_id: str,
        *,
        as_of: datetime,
    ) -> WorkingMemoryItem | None:
        moment = _working_datetime(as_of, "as_of")
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        db_session_id = _stable_uuid("session", session_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._ensure_working_memory_schema(cur, self.dsn)
                cur.execute(
                    """
                    SELECT w.*, t.name AS tenant_name
                    FROM working_memory w
                    JOIN tenants t ON t.id = w.tenant_id
                    WHERE w.tenant_id = %s AND w.session_id = %s AND w.item_id = %s
                      AND w.status = 'active' AND w.created_at <= %s AND w.expires_at > %s
                    """,
                    (db_tenant_id, db_session_id, item_id, moment, moment),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                item = self._working_from_row(row)
                values = _working_payload(item)
                try:
                    trust_tier, capability_tags, sensitivity, access_policy = (
                        self._working_provenance(cur, values)
                    )
                except (PermissionError, ValueError):
                    return None
                values.update(
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                    sensitivity=sensitivity,
                    access_policy=access_policy,
                )
                readable = self._working_read_values(values, context=None)
                return _working_from_values(readable) if readable is not None else None

    def list_working(
        self,
        tenant_id: str,
        session_id: str,
        *,
        as_of: datetime,
    ) -> list[WorkingMemoryItem]:
        moment = _working_datetime(as_of, "as_of")
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        db_session_id = _stable_uuid("session", session_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._ensure_working_memory_schema(cur, self.dsn)
                cur.execute(
                    """
                    SELECT w.*, t.name AS tenant_name
                    FROM working_memory w
                    JOIN tenants t ON t.id = w.tenant_id
                    WHERE w.tenant_id = %s AND w.session_id = %s AND w.status = 'active'
                      AND w.created_at <= %s AND w.expires_at > %s
                    ORDER BY w.created_at DESC, w.item_id ASC
                    """,
                    (db_tenant_id, db_session_id, moment, moment),
                )
                items: list[WorkingMemoryItem] = []
                for row in cur.fetchall():
                    item = self._working_from_row(row)
                    values = _working_payload(item)
                    try:
                        trust_tier, capability_tags, sensitivity, access_policy = (
                            self._working_provenance(cur, values)
                        )
                    except (PermissionError, ValueError):
                        continue
                    values.update(
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                        sensitivity=sensitivity,
                        access_policy=access_policy,
                    )
                    readable = self._working_read_values(values, context=None)
                    if readable is not None:
                        items.append(_working_from_values(readable))
                return items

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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._lock_working_tenant(cur, tenant_id)
                self._ensure_working_memory_schema(cur, self.dsn)
                query = """
                    SELECT w.*, t.name AS tenant_name
                    FROM working_memory w
                    JOIN tenants t ON t.id = w.tenant_id
                    WHERE w.tenant_id = %s AND w.status = 'active' AND w.expires_at <= %s
                """
                params: list[Any] = [db_tenant_id, sweep]
                if session_id is not None:
                    query += " AND w.external_session_id = %s"
                    params.append(session_id)
                for column, value in (
                    ("external_user_id", user_id),
                    ("agent_id", agent_id),
                    ("task_id", task_id),
                ):
                    if value is not None:
                        query += f" AND w.{column} = %s"
                        params.append(value)
                if branch is not None:
                    query += " AND w.metadata->>'branch' = %s"
                    params.append(branch)
                query += " ORDER BY w.expires_at ASC, w.external_session_id ASC, w.item_id ASC FOR UPDATE SKIP LOCKED"
                cur.execute(query, tuple(params))
                rows = list(cur.fetchall())
                due_values: list[dict[str, Any]] = []
                audit_context: list[tuple[int, list[str], int, dict[str, Any]]] = []
                for row in rows:
                    values = _working_payload(self._working_from_row(row))
                    provenance = self._working_provenance(cur, values)
                    due_values.append(values)
                    audit_context.append(provenance)
                expired_values: list[dict[str, Any]] = []
                for values, (
                    trust_tier,
                    capability_tags,
                    sensitivity,
                    access_policy,
                ) in zip(due_values, audit_context, strict=True):
                    values.update(
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                        sensitivity=sensitivity,
                        access_policy=access_policy,
                        status="expired",
                        expired_at=sweep,
                    )
                    cur.execute(
                        """
                        UPDATE working_memory
                        SET trust_tier = %s, capability_tags = %s, sensitivity = %s,
                            access_policy = %s, status = 'expired', expired_at = %s
                        WHERE tenant_id = %s AND session_id = %s AND item_id = %s
                          AND status = 'active' AND expires_at <= %s
                        """,
                        (
                            trust_tier,
                            capability_tags,
                            sensitivity,
                            self._jsonb(access_policy),
                            sweep,
                            db_tenant_id,
                            _stable_uuid("session", values["session_id"]),
                            values["item_id"],
                            sweep,
                        ),
                    )
                    if cur.rowcount != 1:
                        raise RuntimeError(
                            "working-memory expiry lost its serialization claim"
                        )
                    self._audit(
                        cur,
                        db_tenant_id,
                        "working_memory_sweeper",
                        "expire_working",
                        values["item_id"],
                        _working_audit_diff(values, status="expired", sweep=sweep),
                        source="working_memory",
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                        event_id=_working_event_id(values, "expire_working"),
                        occurred_at=sweep,
                    )
                    cur.execute(
                        """
                        UPDATE working_memory
                        SET content = '', trust_tier = 0, capability_tags = '{}',
                            sensitivity = 0, evidence_ids = '{}',
                            access_policy = '{}'::jsonb, metadata = '{}'::jsonb
                        WHERE tenant_id = %s AND session_id = %s AND item_id = %s
                          AND status = 'expired' AND expired_at = %s
                        """,
                        (
                            db_tenant_id,
                            _stable_uuid("session", values["session_id"]),
                            values["item_id"],
                            sweep,
                        ),
                    )
                    if cur.rowcount != 1:
                        raise RuntimeError(
                            "working-memory expiry scrub lost its serialization claim"
                        )
                    expired_values.append(copy.deepcopy(values))
                return [_working_from_values(values) for values in expired_values]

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
        self, cur: Any, tenant_id: str, branch: str, kind: str
    ) -> None:
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        self._acquire_tenant_source_write_lock(cur, db_tenant_id)
        cur.execute(
            "INSERT INTO tenants(id, name) VALUES (%s, %s) ON CONFLICT (id) DO NOTHING",
            (db_tenant_id, tenant_id),
        )
        self._set_tenant(cur, db_tenant_id)
        cur.execute(
            """
            INSERT INTO branches(tenant_id, name, kind)
            VALUES (%s, %s, %s)
            ON CONFLICT (tenant_id, name) DO NOTHING
            """,
            (db_tenant_id, branch, kind),
        )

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
        self, cur: Any, db_tenant_id: Any, frm: str, into: str, rows: list[dict[str, Any]]
    ) -> tuple[dict[str, str], dict[str, str], bool]:
        """Where merge lands each ``frm`` row: ({row id: the ``into`` row Local would land it on}, {row id: the id
        Local holds the rest under, which names their new ``into`` rows}, whether origins are recorded).

        Copies record their origin (``branch_origin_id``): branch()'s copies, and a row an upsert or merge made
        for another branch's id, whichever branch that was. A branch made before that is resolved once
        and recorded: md5 copy ids, then older random-id copies (inserted with the branch row, so
        ``recorded_time = created_at``) matched one-to-one on the content branch() copied verbatim.
        """
        has_origin = self._ensure_branch_origin_schema(cur)
        if not rows:
            return {}, {}, has_origin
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
        return held, {key: chain[-1] for key, chain in chains.items() if key not in held}, has_origin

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

    @classmethod
    def _ensure_evidence_document_schema(cls, cur: Any) -> None:
        cls._ensure_required_column(
            cur,
            table="evidence",
            column="document_segment_id",
            ddl="ALTER TABLE evidence ADD COLUMN IF NOT EXISTS document_segment_id TEXT",
        )
        cls._ensure_required_column(
            cur,
            table="evidence",
            column="retired_at",
            ddl="ALTER TABLE evidence ADD COLUMN IF NOT EXISTS retired_at TIMESTAMPTZ",
        )

    def get_document_record(
        self,
        tenant_id: str,
        owner_id: str,
        document_id: str,
        branch: str = "main",
    ) -> dict[str, Any] | None:
        with self._source_operation_scope(tenant_id, branch):
            document_key(tenant_id, owner_id, document_id, branch)
            with self._source_connection(tenant_id, branch, read=True) as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                    self._set_tenant(cur, _stable_uuid("tenant", tenant_id))
                    cur.execute(
                        "SELECT record FROM documents WHERE tenant_id = %s AND branch = %s "
                        "AND owner_id = %s AND document_id = %s",
                        (
                            _stable_uuid("tenant", tenant_id),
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
        with self._source_operation_scope(tenant_id, branch):
            document_key(tenant_id, "internal", "list", branch)
            with self._source_connection(tenant_id, branch, read=True) as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                    self._set_tenant(cur, _stable_uuid("tenant", tenant_id))
                    return self._document_records(
                        cur, _stable_uuid("tenant", tenant_id), branch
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
        with self._source_operation_scope(tenant_id, branch):
            document_key(tenant_id, owner_id, document_id, branch)
            state = self._source_transaction_state()
            if state is None:
                raise RuntimeError("document saves require source_transaction")
            db_tenant_id = _stable_uuid("tenant", tenant_id)
            with self._source_connection(tenant_id, branch) as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                    self._ensure_evidence_document_schema(cur)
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
                    self._invalidate_mental_models(cur, db_tenant_id, branch, set(removed))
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

    def append_evidence(self, ev: Evidence, branch: str = "main", *, fresh_capture: bool = False) -> str:
        with self._source_operation_scope(ev.tenant_id, branch):
            cid = self._append_evidence(ev, branch, fresh_capture)
        done_key = (self.dsn, ev.tenant_id)
        if done_key not in _ANCHOR_BACKFILLED and self._source_transaction_state() is None:
            # Once per tenant and process (not per engine: stateless MCP builds one per call).
            try:
                self.backfill_temporal_anchors(ev.tenant_id)
                _ANCHOR_BACKFILLED.add(done_key)
            except Exception:  # the write already committed; maintenance retries
                logger.warning("postgres_engine: temporal anchor backfill failed", exc_info=True)
        return cid

    def _append_evidence(self, ev: Evidence, branch: str, fresh_capture: bool = False) -> str:
        if ev.retired_at is not None:
            raise ValueError("append_evidence cannot set retired_at")
        access_policy = validate_access_policy(
            ev.access_policy, tenant_id=ev.tenant_id, location="evidence.access_policy"
        )
        if self._source_transaction_state() is None:
            self.ensure_tenant_and_branch(ev.tenant_id, branch)
        db_tenant_id = _stable_uuid("tenant", ev.tenant_id)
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
        cid_bytes = _cid_to_bytes(cid)
        with self._source_connection(ev.tenant_id, branch) as conn:
            with conn.cursor() as cur:
                # Standalone tenant setup committed its lock already. Guard the
                # actual source transaction before schema checks or source reads;
                # a composed source_transaction already owns this same lock.
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                if self._source_transaction_state() is not None:
                    self._ensure_tenant_and_branch_cursor(
                        cur, ev.tenant_id, branch, "protected"
                    )
                self._set_tenant(cur, db_tenant_id)
                self._ensure_evidence_vector_schema(cur)
                self._ensure_evidence_document_schema(cur)
                self._ensure_evidence_temporal_lexeme_schema(cur)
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
                duplicate_noop = self._evidence_row_exists(
                    cur,
                    tenant_id=db_tenant_id,
                    branch=branch,
                    cid_bytes=cid_bytes,
                )
                budget_report: dict[str, Any] | None = None
                if reality_class in {
                    "self_generated",
                    "simulated",
                } and not source_backed_summary(
                    ev,
                    lambda source_cid: self.get_evidence(
                        ev.tenant_id, source_cid, branch
                    ),
                    self._classify_budget_evidence,
                    branch=branch,
                ):
                    current_events, current_bytes = self._self_generation_budget_usage(
                        cur,
                        tenant_id=db_tenant_id,
                        branch=branch,
                    )
                    budget_report = self_generation_budget_report(
                        current_events=current_events,
                        incoming_events=1,
                        current_bytes=current_bytes,
                        incoming_bytes=len(ev.content),
                        max_events=self.policy.self_generation_budget_max_events,
                        window_ticks=self.policy.self_generation_budget_window_ticks,
                        duplicate_noop=duplicate_noop,
                    )
                    if not budget_report["allowed"]:
                        self._audit(
                            cur,
                            db_tenant_id,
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
                    if not duplicate_noop:
                        metadata["self_generation_budget"] = budget_report
                        metadata["self_generation_lifecycle"] = {
                            "status": "budgeted_low_groundedness",
                            "demotable": True,
                            "gc_after_idle_ticks": self.policy.self_generation_gc_after_idle_ticks,
                            "pointer_preserved": bool(ev.content_pointer or cid),
                            "critical_path_allowed": False,
                        }
                embedding_partition = vector_partition_for_item(
                    sensitivity=int(ev.sensitivity),
                    access_policy=access_policy,
                )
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
                else:
                    embedding = None
                temporal_anchor_text: str | None = None
                if (
                    ev.source_type not in OPERATIONAL_SOURCE_TYPES
                    and not ev.erased
                    and ev.content
                ):
                    temporal_anchors = extract_write_time_temporal_anchors(
                        ev.content,
                        created_at=anchor_reference_time(ev.created_at, ev.metadata),
                        actor=ev.actor,
                        tz=ev.metadata.get("source_timezone"),
                    )
                    temporal_anchor_text = (
                        format_temporal_anchor_index_text(temporal_anchors) or None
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
                self._audit(
                    cur,
                    db_tenant_id,
                    ev.actor,
                    "append_evidence",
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

    @staticmethod
    def _erased_on(cur: Any, db_tenant_id: UUID, branch: str, cids: Sequence[str]) -> set[str]:
        """The cids in ``cids`` whose evidence on ``branch`` is a tombstone."""
        if not cids:
            return set()
        cur.execute(
            "SELECT cid FROM evidence WHERE tenant_id = %s AND branch = %s AND erased AND cid = ANY(%s)",
            (db_tenant_id, branch, _cid_list_to_bytes(list(dict.fromkeys(cids)))),
        )
        return {_bytes_to_cid(row["cid"] if isinstance(row, Mapping) else row[0]) for row in cur.fetchall()}

    def _evidence_row_exists(
        self, cur: Any, *, tenant_id: UUID, branch: str, cid_bytes: bytes
    ) -> bool:
        cur.execute(
            "SELECT 1 FROM evidence WHERE tenant_id = %s AND branch = %s AND cid = %s LIMIT 1",
            (tenant_id, branch, cid_bytes),
        )
        return cur.fetchone() is not None

    def backfill_temporal_anchors(
        self, tenant_id: str, *, budget_s: float = 0.5, batch: int = 500
    ) -> int:
        """Re-derive ``temporal_lexeme`` of rows an older resolver wrote; returns rows stamped.

        Freshness is per row (``anchor_version``), as on SQLite: rows a newer
        release stamped are never touched, each batch commits on its own, and
        the UPDATE re-checks ``NOT erased`` so a concurrent forget always wins.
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
                        self._set_tenant(cur, db_tenant_id)
                        self._ensure_evidence_temporal_lexeme_schema(cur)
                        # A source-change trigger from before anchor_version would log every
                        # stamped row as a source change; wait for sql/schema.sql instead.
                        cur.execute(
                            "SELECT count(*) AS stale FROM pg_proc WHERE proname = 'mnemosyne_record_source_change' "
                            "AND position('anchor_version' in prosrc) = 0"
                        )
                        if cur.fetchone()["stale"]:
                            return stamped
                        cur.execute(
                            "SELECT cid, branch, content, created_at, actor, source_type, erased, "
                            "metadata->>'source_timezone' AS source_timezone FROM evidence "
                            "WHERE tenant_id = %s AND anchor_version < %s LIMIT %s",
                            (db_tenant_id, version, batch),
                        )
                        rows = cur.fetchall()
                        updates = [
                            (
                                format_temporal_anchor_index_text(
                                    extract_write_time_temporal_anchors(
                                        row["content"],
                                        created_at=row["created_at"],
                                        actor=row["actor"] or "user",
                                        tz=row["source_timezone"],
                                    )
                                ),
                                version, db_tenant_id, row["branch"], row["cid"], version,
                            )
                            for row in rows
                            if not row["erased"] and row["content"]
                            and row["source_type"] not in OPERATIONAL_SOURCE_TYPES
                        ]
                        if updates:
                            cur.executemany(
                                "UPDATE evidence SET temporal_lexeme = to_tsvector('english', NULLIF(%s, '')), "
                                "anchor_version = %s WHERE tenant_id = %s AND branch = %s AND cid = %s "
                                "AND NOT erased AND anchor_version < %s",
                                updates,
                            )
                        # Erased, operational and empty rows only get the stamp.
                        cur.executemany(
                            "UPDATE evidence SET anchor_version = %s "
                            "WHERE tenant_id = %s AND branch = %s AND cid = %s AND anchor_version < %s",
                            [(version, db_tenant_id, row["branch"], row["cid"], version) for row in rows],
                        )
            except Exception as exc:
                # A read-only role keeps serving; a writer's next maintenance tick resumes.
                if _is_insufficient_privilege(exc):
                    return stamped
                raise
            stamped += len(rows)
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
        # A tombstone written before NUL normalisation addresses the raw NUL bytes.
        replay_contents = {content, content.replace("\ufffd", "\x00")}
        unscoped_cids = {
            evidence_unscoped_cid(
                text,
                tenant_id=external_tenant_id,
                source_type=source_type,
                content_pointer=content_pointer,
                modality=modality,
            )
            for text in replay_contents
        }
        cur.execute(
            """
            SELECT cid, sensitivity, metadata, document_segment_id
            FROM evidence
            WHERE tenant_id = %s
              AND branch = %s
              AND erased = true
              AND source_type = %s
              AND content_pointer IS NOT DISTINCT FROM %s
              AND modality = %s
            """,
            (tenant_id, branch, source_type, content_pointer, modality),
        )
        for row in cur.fetchall():
            row_cid = _bytes_to_cid(row[0])
            metadata = dict(row[2] or {})
            row_user_id = metadata.get("_external_user_id")
            row_segment_id = row[3]
            # A legacy tombstone fences every unsegmented replay of the old bytes and
            # its owner's own segments; another owner's segment is that owner's
            # independent custody. A segment tombstone fences only that owner's segment.
            if row_segment_id is not None and (
                row_segment_id != document_segment_id or row_user_id != user_id
            ):
                continue
            if (
                row_segment_id is None
                and document_segment_id is not None
                and isinstance(row_user_id, str)
                and row_user_id
                and row_user_id != user_id
            ):
                continue
            if row_segment_id is None and row_cid in unscoped_cids:
                return row_cid
            if not isinstance(row_user_id, str) or not row_user_id:
                continue
            scoped_cids = {
                evidence_cid(
                    text,
                    tenant_id=external_tenant_id,
                    user_id=row_user_id,
                    source_type=source_type,
                    content_pointer=content_pointer,
                    modality=modality,
                    sensitivity=int(row[1]),
                    document_segment_id=row_segment_id,
                )
                for text in replay_contents
            }
            if row_cid in scoped_cids:
                return row_cid
        return None

    @classmethod
    def _classify_budget_evidence(cls, item: Evidence) -> str:
        return cls._classify_evidence_row_reality(
            {
                "actor": item.actor,
                "source_type": item.source_type,
                "trust_tier": item.trust_tier,
            },
            item.metadata,
        )

    def _self_generation_budget_usage(
        self, cur: Any, *, tenant_id: UUID, branch: str
    ) -> tuple[int, int]:
        cur.execute(
            """
            SELECT cid, actor, source_type, content, metadata, trust_tier
            FROM evidence
            WHERE tenant_id = %s
              AND branch = %s
              AND erased = false
            ORDER BY created_at DESC, cid
            """,
            (tenant_id, branch),
        )
        # shortcut: still loads every evidence row, upgrade to a streamed query with per-cid source lookup when tenants grow
        records = {
            _bytes_to_cid(row[0]): Evidence(
                tenant_id=str(tenant_id),
                user_id="",
                actor=str(row[1]),
                source_type=row[2],
                content=row[3] or "",
                metadata=dict(row[4] or {}),
                trust_tier=row[5],
                branch=branch,
                cid=_bytes_to_cid(row[0]),
            )
            for row in cur.fetchall()
        }
        budgeted = []
        ticks = 0
        for item in records.values():
            if self._classify_budget_evidence(item) not in {"self_generated", "simulated"}:
                # A window tick is one non-self-generated row; older rows are outside the window.
                ticks += 1
                if ticks >= self.policy.self_generation_budget_window_ticks:
                    break
            elif not source_backed_summary(
                item, records.get, self._classify_budget_evidence
            ):
                budgeted.append(item)
        return len(budgeted), sum(len(item.content) for item in budgeted)

    def _active_mental_model_connection(self, tenant_id: str) -> Any:
        context = getattr(self, "_mental_model_guard_context", None)
        state = getattr(context, "state", None)
        if state is None:
            return None
        if state[0] != tenant_id:
            raise ValueError("mental model guard tenant scope mismatch")
        return state[1]

    def mental_model_source_revision(self, tenant_id: str) -> int | None:
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor() as cur:
                db_tenant = _stable_uuid("tenant", tenant_id)
                self._set_tenant(cur, db_tenant)
                # Old deployments remain usable through the uncached snapshot
                # path until the operator applies the additive schema migration.
                # Probe catalogs without issuing DDL or aborting a read lease.
                cur.execute("""
                    SELECT to_regclass('memory_source_revisions'), to_regclass('memory_source_changes'),
                           (SELECT count(*) FROM pg_trigger
                            WHERE tgname = 'memory_source_change' AND tgenabled IN ('O', 'A')
                              AND tgrelid IN ('evidence'::regclass, 'assertions'::regclass,
                                             'relations'::regclass, 'preferences'::regclass))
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
                tenant = _stable_uuid("tenant", tenant_id)
                self._set_tenant(cur, tenant)
                cur.execute("SELECT name FROM branches WHERE tenant_id = %s ORDER BY name", (tenant,))
                return [row[0] for row in cur.fetchall()]

    def mental_model_source_changes(self, tenant_id: str, branch: str, after: int) -> list[tuple[str, str, str]]:
        if type(after) is not int or after < 0:
            raise ValueError("source revision must be a nonnegative integer")
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor() as cur:
                db_tenant = _stable_uuid("tenant", tenant_id)
                self._set_tenant(cur, db_tenant)
                cur.execute("SELECT revision FROM memory_source_revisions WHERE tenant_id = %s", (db_tenant,))
                head = cur.fetchone()
                current = int(head[0]) if head else 0
                cur.execute(
                    "SELECT collection, branch, item_id FROM memory_source_changes "
                    "WHERE tenant_id = %s AND revision > %s AND revision <= %s ORDER BY revision LIMIT 4097",
                    (db_tenant, after, current),
                )
                rows = cur.fetchall()
                if len(rows) != current - after or len(rows) > 4096:
                    return [("*", "*", "*")]
                return list(dict.fromkeys(tuple(row) for row in rows if row[1] in {branch, "*"}))

    def prune_source_changes(self, tenant_id: str, keep: int = 4096) -> int:
        """Drop change rows older than the newest ``keep`` revisions; no reader looks further back."""
        with self.connect() as conn:
            with conn.cursor() as cur:
                db_tenant = _stable_uuid("tenant", tenant_id)
                self._set_tenant(cur, db_tenant)
                cur.execute(
                    "DELETE FROM memory_source_changes WHERE tenant_id = %s AND revision < "
                    "(SELECT revision - %s FROM memory_source_revisions WHERE tenant_id = %s)",
                    (db_tenant, keep, db_tenant),
                )
                return int(cur.rowcount or 0)

    def mental_model_source_rows(self, tenant_id: str, changes: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
        result = []
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                db_tenant = _stable_uuid("tenant", tenant_id)
                self._set_tenant(cur, db_tenant)
                for collection, branch, item_id in changes:
                    if collection not in {"evidence", "assertions", "relations", "preferences"}:
                        raise ValueError("unknown source collection")
                    column = "cid" if collection == "evidence" else "id"
                    key = _cid_to_bytes(item_id) if collection == "evidence" else item_id
                    branch_filter = "" if collection == "preferences" else " AND s.branch = %s"
                    params = (db_tenant, key) if collection == "preferences" else (db_tenant, key, branch)
                    if collection == "assertions":
                        select_cols = (
                            "s.*, t.name AS tenant_name, "
                            "COALESCE("
                            "(SELECT ev.metadata->>'_external_user_id' FROM evidence ev "
                            "WHERE ev.tenant_id = s.tenant_id AND ev.branch = s.branch "
                            "AND ev.cid = ANY(s.source_evidence_cids) AND ev.metadata ? '_external_user_id' "
                            "ORDER BY ev.created_at, ev.cid LIMIT 1), "
                            "(SELECT ev.metadata->>'_external_user_id' FROM evidence ev "
                            "WHERE ev.tenant_id = s.tenant_id AND ev.user_id = s.user_id "
                            "AND ev.metadata ? '_external_user_id' "
                            "ORDER BY ev.created_at, ev.cid LIMIT 1)"
                            ") AS external_user_id"
                        )
                    elif collection == "preferences":
                        select_cols = (
                            "s.*, t.name AS tenant_name, "
                            "COALESCE("
                            "(SELECT ev.metadata->>'_external_user_id' FROM evidence ev "
                            "WHERE ev.tenant_id = s.tenant_id "
                            "AND ev.cid = ANY(s.source_evidence_cids) AND ev.metadata ? '_external_user_id' "
                            "ORDER BY ev.created_at, ev.cid LIMIT 1), "
                            "(SELECT ev.metadata->>'_external_user_id' FROM evidence ev "
                            "WHERE ev.tenant_id = s.tenant_id AND ev.user_id = s.user_id "
                            "AND ev.metadata ? '_external_user_id' "
                            "ORDER BY ev.created_at, ev.cid LIMIT 1)"
                            ") AS external_user_id"
                        )
                    else:
                        select_cols = "s.*, t.name AS tenant_name"
                    cur.execute(
                        f"SELECT {select_cols} FROM {collection} s JOIN tenants t ON t.id = s.tenant_id "
                        f"WHERE s.tenant_id = %s AND s.{column} = %s{branch_filter}", params,
                    )
                    row = cur.fetchone()
                    record = None
                    if row is not None:
                        if collection == "evidence" and not row["erased"]:
                            record = _row_to_evidence(row, item_id).to_dict()
                        elif collection == "assertions":
                            record = _row_to_assertion(row).to_dict()
                        elif collection == "relations":
                            record = _row_to_relation(row, tenant_id).to_dict()
                        elif collection == "preferences":
                            record = _row_to_preference(row, tenant_id).to_dict()
                    result.append({"key": (collection, branch, item_id), "record": record})
        return result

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
                self._set_tenant(cur, db_guard_tenant)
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    "SELECT record FROM mental_models WHERE tenant_id = %s AND branch = %s AND model_id = %s",
                    (db_tenant_id, branch, model_id),
                )
                row = cur.fetchone()
        return copy_model_json(row["record"]) if row is not None else None

    def list_mental_model_records(
        self, tenant_id: str, branch: str = "main"
    ) -> list[dict[str, Any]]:
        model_key(tenant_id, "list", branch)
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    "SELECT record FROM mental_models WHERE tenant_id = %s AND branch = %s ORDER BY model_id",
                    (db_tenant_id, branch),
                )
                return [copy_model_json(row["record"]) for row in cur.fetchall()]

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
        if self._active_mental_model_connection(tenant_id) is None:
            self.ensure_tenant_and_branch(tenant_id)
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    "SELECT record FROM mental_models WHERE tenant_id = %s AND branch = %s AND model_id = %s FOR UPDATE",
                    (db_tenant_id, branch, model_id),
                )
                row = cur.fetchone()
                current = row["record"] if row is not None else None
                saved = prepare_model_save(
                    tenant_id, model_id, record, branch, current, expected_version
                )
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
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

    def _invalidate_mental_models(
        self, cur: Any, db_tenant_id: Any, branch: str, affected_cids: set[str] | None = None
    ) -> None:
        cur.execute(
            "SELECT record FROM mental_models WHERE tenant_id = %s AND branch = %s FOR UPDATE",
            (db_tenant_id, branch),
        )
        for row in cur.fetchall():
            if not record_affected_model(row["record"], affected_cids):
                continue
            saved = invalidate_model_record(row["record"])
            cur.execute(
                "UPDATE mental_models SET version = %s, record = %s WHERE tenant_id = %s AND branch = %s AND model_id = %s",
                (
                    saved["version"],
                    self._jsonb(saved),
                    db_tenant_id,
                    branch,
                    saved["model_id"],
                ),
            )
        self._scrub_automatic_knowledge(cur, db_tenant_id, branch, affected_cids)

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
        with self._source_operation_scope(tenant_id, branch):
            return self._get_evidence(tenant_id, cid, branch)

    def _get_evidence(self, tenant_id: str, cid: str, branch: str) -> Evidence | None:
        cid_bytes = _cid_bytes_or_none(cid)
        if cid_bytes is None:
            return None
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self._source_connection(tenant_id, branch, read=True) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                return self._get_evidence_with_cursor(
                    cur, tenant_id, cid, branch, db_tenant_id=db_tenant_id, cid_bytes=cid_bytes
                )

    def _get_evidence_with_cursor(
        self,
        cur: Any,
        tenant_id: str,
        cid: str,
        branch: str = "main",
        *,
        db_tenant_id: UUID | None = None,
        cid_bytes: bytes | None = None,
    ) -> Evidence | None:
        if cid_bytes is None:
            cid_bytes = _cid_bytes_or_none(cid)
            if cid_bytes is None:
                return None
        if db_tenant_id is None:
            db_tenant_id = _stable_uuid("tenant", tenant_id)
        cur.execute(
            f"""
            SELECT e.*, t.name AS tenant_name
            FROM evidence e
            JOIN tenants t ON t.id = e.tenant_id
            WHERE e.tenant_id = %s AND e.branch = %s AND e.cid = %s AND e.erased = false
            {"FOR SHARE OF e" if self._source_transaction_state() is not None else ""}
            """,
            (db_tenant_id, branch, cid_bytes),
        )
        row = cur.fetchone()
        return _row_to_evidence(row, cid) if row else None

    def evidence_metadata_values(
        self, tenant_id: str, user_id: str, fields: Sequence[str], branch: str = "main"
    ) -> set[str]:
        """Values of metadata ``fields`` (list items flattened) over a user's unerased rows, retired included."""
        if not fields:
            return set()
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self._source_operation_scope(tenant_id, branch):
            with self._source_connection(tenant_id, branch, read=True) as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                    self._set_tenant(cur, db_tenant_id)
                    cur.execute(
                        "SELECT metadata FROM evidence WHERE tenant_id = %s AND branch = %s "
                        "AND erased = false AND user_id = %s AND metadata ?| %s",
                        (db_tenant_id, branch, _stable_uuid("user", user_id), list(fields)),
                    )
                    return metadata_field_values((dict(row["metadata"] or {}) for row in cur.fetchall()), fields)

    def evidence_metadata_many(
        self, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> dict[str, dict[str, Any]]:
        """Metadata of live evidence rows in one query, like SqliteEngine.evidence_metadata_many."""
        wanted: dict[bytes, str] = {}
        for cid in dict.fromkeys(cids):
            cid_bytes = _cid_bytes_or_none(cid)
            if cid_bytes is not None:
                wanted[cid_bytes] = cid
        if not wanted:
            return {}
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self._source_operation_scope(tenant_id, branch):
            with self._source_connection(tenant_id, branch, read=True) as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                    self._set_tenant(cur, db_tenant_id)
                    cur.execute(
                        "SELECT cid, metadata FROM evidence "
                        "WHERE tenant_id = %s AND branch = %s AND erased = false AND cid = ANY(%s)",
                        (db_tenant_id, branch, list(wanted)),
                    )
                    return {
                        wanted[bytes(row["cid"])]: dict(row["metadata"] or {})
                        for row in cur.fetchall()
                    }

    def evidence_created_at(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> datetime | None:
        """The row's own time, without the access-policy snapshot ``get_evidence`` returns.

        Retrieval dates hits from this read. Grounded answering fingerprints
        ``access_policy`` across ``get_evidence`` calls, so a timestamp lookup
        must not be one of those observations.
        """

        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor() as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    """
                    SELECT created_at FROM evidence
                    WHERE tenant_id = %s AND branch = %s AND cid = %s AND erased = false AND retired_at IS NULL
                    """,
                    (db_tenant_id, branch, _cid_to_bytes(cid)),
                )
                row = cur.fetchone()
        if not row or row[0] is None:
            return None
        return parse_dt(row[0])

    def evidence_created_at_many(
        self, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> dict[str, datetime]:
        """Times of several rows in ONE query and one connection.

        Dating a result would otherwise check a connection out of the pool per
        cid - eight on an ordinary search, twenty-four on a deep one. A cid
        with no live row is absent from the mapping, never ``None``.
        """

        wanted = [cid for cid in dict.fromkeys(cids) if cid]
        if not wanted:
            return {}
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        found: dict[str, datetime] = {}
        with self.connect() as conn:
            with conn.cursor() as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    """
                    SELECT cid, created_at FROM evidence
                    WHERE tenant_id = %s AND branch = %s AND erased = false AND retired_at IS NULL AND cid = ANY(%s)
                    """,
                    (db_tenant_id, branch, [_cid_to_bytes(cid) for cid in wanted]),
                )
                rows = cur.fetchall()
        by_bytes = {_cid_to_bytes(cid): cid for cid in wanted}
        for row in rows:
            created = parse_dt(row[1]) if row[1] is not None else None
            if created is None:
                continue
            cid = by_bytes.get(bytes(row[0])) if row[0] is not None else None
            if cid is not None:
                found[cid] = created
        return found

    def assertions_citing(
        self, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> list[Assertion]:
        """Live and superseded assertions that cite any of ``cids``, in one query."""

        wanted = [raw for raw in map(_cid_bytes_or_none, dict.fromkeys(cids)) if raw is not None]
        if not wanted:
            return []
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                # shortcut: sequential scan (no GIN index on source_evidence_cids); add one if search latency needs it
                cur.execute(
                    """
                    SELECT * FROM assertions
                    WHERE tenant_id = %s AND branch = %s
                      AND status IN ('active', 'contested', 'superseded')
                      AND source_evidence_cids && %s
                    """,
                    (db_tenant_id, branch, wanted),
                )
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor() as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    """
                    SELECT erased FROM evidence
                    WHERE tenant_id = %s AND branch = %s AND cid = %s
                    """,
                    (db_tenant_id, branch, _cid_to_bytes(cid)),
                )
                row = cur.fetchone()
        return bool(row) and bool(row[0])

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

    def _embedding_space_column(self, cur: Any, table: str) -> bool:
        """Whether ``table`` records the vector space of its item vectors (added on demand)."""
        if self._column_exists(cur, table, "embedding_space"):
            return True
        return self._apply_optional_ddl(
            cur, f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS embedding_space TEXT",
            description=f"{table}.embedding_space column",
        ) and self._column_exists(cur, table, "embedding_space")

    @staticmethod
    def _stamp_item_space(cur: Any, table: str, has_space: bool, space: str | None, where: str, args: tuple) -> None:
        if has_space:
            cur.execute(f"UPDATE {table} SET embedding_space = %s WHERE {where}", (space, *args))

    def _item_space_sql(self, cur: Any, table: str) -> tuple[str, tuple[Any, ...]]:
        """A WHERE guard leaving out item vectors stamped with another vector space."""
        if not self._column_exists(cur, table, "embedding_space"):
            return "", ()
        return " AND (embedding_space IS NULL OR embedding_space = %s)", (embedding_space_id(self.adapters.embedding),)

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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                self._ensure_evidence_vector_schema(cur)
                cur.execute(
                    """
                    SELECT source_type, trust_tier, capability_tags, sensitivity, access_policy, embedding,
                           metadata->>'embedding_space' AS embedding_space
                    FROM evidence
                    WHERE tenant_id = %s AND branch = %s AND cid = %s AND erased = false
                    FOR UPDATE
                    """,
                    (db_tenant_id, branch, _cid_to_bytes(cid)),
                )
                row = cur.fetchone()
                if row is None or (only_if_missing and row["embedding"] is not None and (
                    space is None or row["embedding_space"] == space
                )):
                    return False
                embedding_partition = vector_partition_for_item(
                    sensitivity=int(row["sensitivity"]),
                    access_policy=dict(row["access_policy"] or {}),
                )
                if embedding_partition == "none":
                    self._audit(
                        cur,
                        db_tenant_id,
                        actor,
                        "set_evidence_embedding.blocked_policy",
                        cid,
                        {
                            "branch": branch,
                            "source_type": row["source_type"],
                            "reason": "embedding_not_allowed",
                        },
                        source=source,
                        trust_tier=row["trust_tier"],
                        capability_tags=list(row["capability_tags"] or []),
                    )
                    return False
                cur.execute(
                    """
                    UPDATE evidence
                    SET embedding = %s::vector,
                        embedding_partition = %s,
                        metadata = (COALESCE(metadata, '{}'::jsonb) - 'embedding_space') || %s::jsonb
                    WHERE tenant_id = %s AND branch = %s AND cid = %s AND erased = false
                    """,
                    (
                        _vector_literal(embedding),
                        embedding_partition,
                        self._jsonb(
                            {
                                "_mnemosyne_embedding_explicit": True,
                                "embedding_partition": embedding_partition,
                                **({"embedding_space": space} if space else {}),
                            }
                        ),
                        db_tenant_id,
                        branch,
                        _cid_to_bytes(cid),
                    ),
                )
                self._audit(
                    cur,
                    db_tenant_id,
                    actor,
                    "set_evidence_embedding",
                    cid,
                    {
                        "branch": branch,
                        "embedding_dims": len(embedding),
                        "source_type": row["source_type"],
                    },
                    source=source,
                    trust_tier=row["trust_tier"],
                    capability_tags=list(row["capability_tags"] or []),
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                self._ensure_segment_vector_schema(cur)
                cur.execute(
                    """
                    SELECT source_type, trust_tier, capability_tags, sensitivity, access_policy,
                      content, modality, erased, embedding::text AS embedding
                    FROM evidence
                    WHERE tenant_id = %s AND branch = %s AND cid = %s
                    FOR UPDATE
                    """,
                    (db_tenant_id, branch, _cid_to_bytes(cid)),
                )
                row = cur.fetchone()
                parent = (
                    SimpleNamespace(**{**row, "embedding": _vector_from_literal(row["embedding"])})
                    if row is not None
                    else None
                )
                if not evidence_segments_storable(parent, segments):
                    return False
                cur.execute(
                    "DELETE FROM evidence_segment_vectors WHERE tenant_id = %s AND branch = %s AND cid = %s",
                    (db_tenant_id, branch, _cid_to_bytes(cid)),
                )
                cur.executemany(
                    """
                    INSERT INTO evidence_segment_vectors
                      (tenant_id, branch, cid, segment_index, char_start, char_end, embedding)
                    VALUES (%s, %s, %s, %s, %s, %s, %s::vector)
                    """,
                    [
                        (db_tenant_id, branch, _cid_to_bytes(cid), index, int(start), int(end), _vector_literal(vector))
                        for index, (start, end, vector) in enumerate(segments)
                    ],
                )
                self._audit(
                    cur,
                    db_tenant_id,
                    actor,
                    "set_evidence_segment_vectors",
                    cid,
                    {"branch": branch, "segments": len(segments), "embedding_dims": len(parent.embedding)},
                    source=source,
                    trust_tier=row["trust_tier"],
                    capability_tags=list(row["capability_tags"] or []),
                )
        return True

    def _sources_allow_embedding_pg(
        self,
        cur: Any,
        db_tenant_id: str,
        branch: str,
        source_cids: Sequence[str],
    ) -> bool:
        """Return True iff every declared source evidence row exists and may be embedded."""
        unique_cids = list(dict.fromkeys(cid for cid in source_cids if cid))
        if not unique_cids:
            return True
        cid_bytes: list[bytes] = []
        for cid in unique_cids:
            raw = _cid_bytes_or_none(cid)
            if raw is None:
                return False
            cid_bytes.append(raw)
        cur.execute(
            """
            SELECT cid, sensitivity, access_policy, erased
            FROM evidence
            WHERE tenant_id = %s AND branch = %s AND cid = ANY(%s)
            """,
            (db_tenant_id, branch, cid_bytes),
        )
        rows = list(cur.fetchall())
        if len(rows) != len(cid_bytes):
            return False
        for row in rows:
            if not may_embed_item(
                sensitivity=int(row["sensitivity"]),
                access_policy=dict(row["access_policy"] or {}),
                erased=bool(row["erased"]),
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                has_space = self._embedding_space_column(cur, "assertions")
                cur.execute(
                    f"""
                    SELECT status, sensitivity, access_policy, trust_tier,
                           source_evidence_cids, embedding{", embedding_space" if has_space else ""}
                    FROM assertions
                    WHERE tenant_id = %s AND branch = %s AND id = %s::uuid
                    FOR UPDATE
                    """,
                    (db_tenant_id, branch, assertion_id),
                )
                row = cur.fetchone()
                if row is None:
                    return False
                if embedding is None:
                    cur.execute(
                        """
                        UPDATE assertions
                        SET embedding = NULL
                        WHERE tenant_id = %s AND branch = %s AND id = %s::uuid
                        """,
                        (db_tenant_id, branch, assertion_id),
                    )
                    self._stamp_item_space(cur, "assertions", has_space, None, "tenant_id = %s AND branch = %s AND id = %s::uuid", (db_tenant_id, branch, assertion_id))
                    return True
                status = str(row["status"])
                if status not in {"active", "contested"}:
                    return False
                if only_if_missing and row["embedding"] is not None and (
                    space is None or row.get("embedding_space") == space
                ):
                    return False
                sensitivity = int(row["sensitivity"])
                access_policy = dict(row["access_policy"] or {})
                source_cids = _bytes_list_to_cids(row["source_evidence_cids"])
                embedding_partition = vector_partition_for_item(
                    sensitivity=sensitivity,
                    access_policy=access_policy,
                    status=status,
                )
                if (
                    embedding_partition == "none"
                    or not may_embed_item(
                        sensitivity=sensitivity,
                        access_policy=access_policy,
                        status=status,
                    )
                    or not self._sources_allow_embedding_pg(
                        cur, db_tenant_id, branch, source_cids
                    )
                ):
                    self._audit(
                        cur,
                        db_tenant_id,
                        actor,
                        "set_assertion_embedding.blocked_policy",
                        assertion_id,
                        {"branch": branch, "reason": "embedding_not_allowed"},
                        source=source,
                        trust_tier=row["trust_tier"],
                    )
                    return False
                cur.execute(
                    """
                    UPDATE assertions
                    SET embedding = %s::vector, embedding_partition = %s
                    WHERE tenant_id = %s AND branch = %s AND id = %s::uuid
                    """,
                    (
                        _vector_literal([float(v) for v in embedding]),
                        embedding_partition,
                        db_tenant_id,
                        branch,
                        assertion_id,
                    ),
                )
                self._stamp_item_space(cur, "assertions", has_space, space, "tenant_id = %s AND branch = %s AND id = %s::uuid", (db_tenant_id, branch, assertion_id))
                self._audit(
                    cur,
                    db_tenant_id,
                    actor,
                    "set_assertion_embedding",
                    assertion_id,
                    {
                        "branch": branch,
                        "embedding_dims": len(embedding),
                        "embedding_partition": embedding_partition,
                    },
                    source=source,
                    trust_tier=row["trust_tier"],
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                if not self._table_exists(cur, "observations"):
                    return False
                if not self._column_exists(cur, "observations", "embedding"):
                    self._apply_optional_ddl(
                        cur,
                        "ALTER TABLE observations ADD COLUMN IF NOT EXISTS embedding VECTOR",
                        description="observations.embedding column",
                    )
                    if not self._column_exists(cur, "observations", "embedding"):
                        return False
                has_space = self._embedding_space_column(cur, "observations")
                cur.execute(
                    f"""
                    SELECT status, sensitivity, access_policy, trust_tier,
                           source_evidence_cids, embedding{", embedding_space" if has_space else ""}
                    FROM observations
                    WHERE tenant_id = %s AND branch = %s AND observation_id = %s
                    FOR UPDATE
                    """,
                    (db_tenant_id, branch, observation_id),
                )
                row = cur.fetchone()
                if row is None:
                    return False
                if embedding is None:
                    cur.execute(
                        """
                        UPDATE observations
                        SET embedding = NULL
                        WHERE tenant_id = %s AND branch = %s AND observation_id = %s
                        """,
                        (db_tenant_id, branch, observation_id),
                    )
                    self._stamp_item_space(cur, "observations", has_space, None, "tenant_id = %s AND branch = %s AND observation_id = %s", (db_tenant_id, branch, observation_id))
                    return True
                status = str(row["status"])
                if status != "active":
                    return False
                if only_if_missing and row["embedding"] is not None and (
                    space is None or row.get("embedding_space") == space
                ):
                    return False
                sensitivity = int(row["sensitivity"])
                access_policy = dict(row["access_policy"] or {})
                source_cids = list(row["source_evidence_cids"] or [])
                if not may_embed_item(
                    sensitivity=sensitivity,
                    access_policy=access_policy,
                    status=status,
                ) or not self._sources_allow_embedding_pg(
                    cur, db_tenant_id, branch, source_cids
                ):
                    self._audit(
                        cur,
                        db_tenant_id,
                        actor,
                        "set_observation_embedding.blocked_policy",
                        observation_id,
                        {"branch": branch, "reason": "embedding_not_allowed"},
                        source=source,
                        trust_tier=row["trust_tier"],
                    )
                    return False
                cur.execute(
                    """
                    UPDATE observations
                    SET embedding = %s::vector
                    WHERE tenant_id = %s AND branch = %s AND observation_id = %s
                    """,
                    (
                        _vector_literal([float(v) for v in embedding]),
                        db_tenant_id,
                        branch,
                        observation_id,
                    ),
                )
                self._stamp_item_space(cur, "observations", has_space, space, "tenant_id = %s AND branch = %s AND observation_id = %s", (db_tenant_id, branch, observation_id))
                self._audit(
                    cur,
                    db_tenant_id,
                    actor,
                    "set_observation_embedding",
                    observation_id,
                    {"branch": branch, "embedding_dims": len(embedding)},
                    source=source,
                    trust_tier=row["trust_tier"],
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                if not self._column_exists(cur, "preferences", "embedding"):
                    self._apply_optional_ddl(
                        cur,
                        "ALTER TABLE preferences ADD COLUMN IF NOT EXISTS embedding VECTOR",
                        description="preferences.embedding column",
                    )
                    if not self._column_exists(cur, "preferences", "embedding"):
                        return False
                has_space = self._embedding_space_column(cur, "preferences")
                cur.execute(
                    f"""
                    SELECT status, access_policy, source_evidence_cids, embedding{", embedding_space" if has_space else ""}
                    FROM preferences
                    WHERE tenant_id = %s AND id = %s::uuid
                    FOR UPDATE
                    """,
                    (db_tenant_id, pref_id),
                )
                row = cur.fetchone()
                if row is None:
                    return False
                if embedding is None:
                    cur.execute(
                        "UPDATE preferences SET embedding = NULL WHERE tenant_id = %s AND id = %s::uuid",
                        (db_tenant_id, pref_id),
                    )
                    self._stamp_item_space(cur, "preferences", has_space, None, "tenant_id = %s AND id = %s::uuid", (db_tenant_id, pref_id))
                    return True
                status = str(row["status"])
                if status != "active":
                    return False
                if only_if_missing and row["embedding"] is not None and (
                    space is None or row.get("embedding_space") == space
                ):
                    return False
                access_policy = dict(row["access_policy"] or {})
                source_cids = _bytes_list_to_cids(row["source_evidence_cids"])
                if not may_embed_item(
                    sensitivity=0,
                    access_policy=access_policy,
                    status=status,
                ) or not self._sources_allow_embedding_pg(
                    cur, db_tenant_id, "main", source_cids
                ):
                    self._audit(
                        cur,
                        db_tenant_id,
                        actor,
                        "set_preference_embedding.blocked_policy",
                        pref_id,
                        {"reason": "embedding_not_allowed"},
                        source=source,
                    )
                    return False
                cur.execute(
                    """
                    UPDATE preferences
                    SET embedding = %s::vector
                    WHERE tenant_id = %s AND id = %s::uuid
                    """,
                    (
                        _vector_literal([float(v) for v in embedding]),
                        db_tenant_id,
                        pref_id,
                    ),
                )
                self._stamp_item_space(cur, "preferences", has_space, space, "tenant_id = %s AND id = %s::uuid", (db_tenant_id, pref_id))
                self._audit(
                    cur,
                    db_tenant_id,
                    actor,
                    "set_preference_embedding",
                    pref_id,
                    {"embedding_dims": len(embedding)},
                    source=source,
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                if not self._table_exists(cur, "knowledge_pages"):
                    return False
                has_emb_col = self._column_exists(cur, "knowledge_pages", "embedding")
                if not has_emb_col:
                    has_emb_col = self._apply_optional_ddl(
                        cur,
                        "ALTER TABLE knowledge_pages ADD COLUMN IF NOT EXISTS embedding VECTOR",
                        description="knowledge_pages.embedding column",
                    ) and self._column_exists(cur, "knowledge_pages", "embedding")
                emb_select = "embedding" if has_emb_col else "NULL AS embedding"
                cur.execute(
                    f"""
                    SELECT status, sensitivity, access_policy, trust_tier,
                           source_evidence_cids, maintenance, {emb_select}
                    FROM knowledge_pages
                    WHERE tenant_id = %s AND branch = %s AND page_id = %s
                    FOR UPDATE
                    """,
                    (db_tenant_id, branch, page_id),
                )
                row = cur.fetchone()
                if row is None:
                    return False
                maint = dict(row["maintenance"] or {})
                if embedding is None:
                    maint.pop("embedding", None)
                    maint.pop("embedding_space", None)
                    if has_emb_col:
                        cur.execute(
                            """
                            UPDATE knowledge_pages
                            SET embedding = NULL, maintenance = %s
                            WHERE tenant_id = %s AND branch = %s AND page_id = %s
                            """,
                            (self._jsonb(maint), db_tenant_id, branch, page_id),
                        )
                    else:
                        cur.execute(
                            """
                            UPDATE knowledge_pages
                            SET maintenance = %s
                            WHERE tenant_id = %s AND branch = %s AND page_id = %s
                            """,
                            (self._jsonb(maint), db_tenant_id, branch, page_id),
                        )
                    return True
                status = str(row["status"])
                if status in {"archived", "retired"}:
                    return False
                has_existing = row["embedding"] is not None or (
                    isinstance(maint.get("embedding"), list) and bool(maint["embedding"])
                )
                if only_if_missing and has_existing and (space is None or maint.get("embedding_space") == space):
                    return False
                sensitivity = int(row["sensitivity"])
                access_policy = dict(row["access_policy"] or {})
                source_cids = list(row["source_evidence_cids"] or [])
                if not may_embed_item(
                    sensitivity=sensitivity,
                    access_policy=access_policy,
                    status=status,
                ) or not self._sources_allow_embedding_pg(
                    cur, db_tenant_id, branch, source_cids
                ):
                    self._audit(
                        cur,
                        db_tenant_id,
                        actor,
                        "set_knowledge_page_embedding.blocked_policy",
                        page_id,
                        {"branch": branch, "reason": "embedding_not_allowed"},
                        source=source,
                        trust_tier=row["trust_tier"],
                    )
                    return False
                floats = [float(v) for v in embedding]
                if space:
                    maint["embedding_space"] = space
                else:
                    maint.pop("embedding_space", None)
                if has_emb_col:
                    maint.pop("embedding", None)
                    cur.execute(
                        """
                        UPDATE knowledge_pages
                        SET embedding = %s::vector, maintenance = %s
                        WHERE tenant_id = %s AND branch = %s AND page_id = %s
                        """,
                        (
                            _vector_literal(floats),
                            self._jsonb(maint),
                            db_tenant_id,
                            branch,
                            page_id,
                        ),
                    )
                else:
                    maint["embedding"] = floats
                    cur.execute(
                        """
                        UPDATE knowledge_pages
                        SET maintenance = %s
                        WHERE tenant_id = %s AND branch = %s AND page_id = %s
                        """,
                        (self._jsonb(maint), db_tenant_id, branch, page_id),
                    )
                self._audit(
                    cur,
                    db_tenant_id,
                    actor,
                    "set_knowledge_page_embedding",
                    page_id,
                    {"branch": branch, "embedding_dims": len(floats)},
                    source=source,
                    trust_tier=row["trust_tier"],
                )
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
        # Rows keyed >= start come first, then the scan wraps around: a rotating start lets
        # every row reach the window even behind rows the worker keeps skipping.
        # shortcut: prefixed ids (kp-...) all sort after a hex start, so pages do not rotate.
        cap = max(0, int(limit))
        empty: dict[str, list[dict[str, Any]]] = {
            "evidence": [],
            "evidence_segments": [],
            "assertions": [],
            "observations": [],
            "preferences": [],
            "knowledge_pages": [],
        }
        if cap == 0:
            return empty
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        space_args = (space,) if space is not None else ()

        def due(stamp: str | None, guard: str = "") -> str:
            """Rows with no vector, or (indexing into ``space``) a vector stamped with another space."""
            if space is None or stamp is None:
                return "embedding IS NULL"
            stale = f"{stamp + ' IS NULL OR ' if restamp_unstamped else ''}{stamp} <> %s"
            return f"(embedding IS NULL OR ({guard}({stale})))"

        ev_targets: list[dict[str, Any]] = []
        as_targets: list[dict[str, Any]] = []
        obs_targets: list[dict[str, Any]] = []
        pref_targets: list[dict[str, Any]] = []
        kp_targets: list[dict[str, Any]] = []
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                ev_stamp = "metadata->>'embedding_space'"
                cur.execute(
                    f"""
                    SELECT cid, metadata->>'_external_user_id' AS user_id, content,
                           source_type, sensitivity, access_policy, metadata
                    FROM evidence
                    WHERE tenant_id = %s AND branch = %s AND erased = false
                      AND retired_at IS NULL
                      AND {due(ev_stamp, "NOT (metadata ? 'media_embedding') AND ")}
                      AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL}
                    ORDER BY encode(cid, 'hex') < %s, cid ASC
                    LIMIT %s
                    """,
                    (db_tenant_id, branch, *space_args, start, cap * 2),
                )
                for row in cur.fetchall():
                    if len(ev_targets) >= cap:
                        break
                    meta = dict(row["metadata"] or {})
                    if is_retired_summary_metadata(meta):
                        continue
                    policy_dict = dict(row["access_policy"] or {})
                    sens = int(row["sensitivity"])
                    if not may_embed_item(
                        sensitivity=sens, access_policy=policy_dict, erased=False
                    ):
                        continue
                    cid = _bytes_to_cid(row["cid"])
                    content = str(row["content"] or "")
                    ev_targets.append(
                        {
                            "cid": cid,
                            "user_id": str(row.get("user_id") or ""),
                            "content": content,
                            "text": content,
                            "source_type": str(row["source_type"]),
                            "sensitivity": sens,
                            "access_policy": policy_dict,
                        }
                    )

                seg_targets: list[dict[str, Any]] = []
                self._ensure_segment_vector_schema(cur)
                cur.execute(
                    f"""
                    SELECT cid, metadata->>'_external_user_id' AS user_id, source_type,
                           sensitivity, access_policy, metadata
                    FROM evidence e
                    WHERE tenant_id = %s AND branch = %s AND erased = false
                      AND retired_at IS NULL AND embedding IS NOT NULL AND modality = 'text'
                      AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL}
                      -- octet_length reads the TOAST header only; CASE keeps char_length (a
                      -- detoast) off rows already segmented, so a tick does not reread them.
                      AND octet_length(content) >= %s
                      AND CASE WHEN EXISTS (
                        SELECT 1 FROM evidence_segment_vectors s
                        WHERE s.tenant_id = e.tenant_id AND s.branch = e.branch AND s.cid = e.cid
                      ) THEN false ELSE char_length(content) >= %s END
                    ORDER BY encode(cid, 'hex') < %s, cid ASC
                    LIMIT %s
                    """,
                    (db_tenant_id, branch, SEGMENT_MIN_CHARS, SEGMENT_MIN_CHARS, start, cap * 2),
                )
                for row in cur.fetchall():
                    if len(seg_targets) >= cap:
                        break
                    if is_retired_summary_metadata(dict(row["metadata"] or {})) or not may_embed_item(
                        sensitivity=int(row["sensitivity"]),
                        access_policy=dict(row["access_policy"] or {}),
                        erased=False,
                    ):
                        continue
                    seg_targets.append(
                        {
                            "cid": _bytes_to_cid(row["cid"]),
                            "user_id": str(row.get("user_id") or ""),
                            "source_type": str(row["source_type"]),
                        }
                    )

                a_stamp = "embedding_space" if self._column_exists(cur, "assertions", "embedding_space") else None
                cur.execute(
                    f"""
                    SELECT id::text AS id, user_id::text AS user_id, subject, predicate,
                           object, status, sensitivity, access_policy, source_evidence_cids
                    FROM assertions
                    WHERE tenant_id = %s AND branch = %s
                      AND status IN ('active', 'contested')
                      AND {due(a_stamp)}
                    ORDER BY id::text < %s, id ASC
                    LIMIT %s
                    """,
                    (db_tenant_id, branch, *(space_args if a_stamp else ()), start, cap * 2),
                )
                for row in cur.fetchall():
                    if len(as_targets) >= cap:
                        break
                    policy_dict = dict(row["access_policy"] or {})
                    sens = int(row["sensitivity"])
                    status = str(row["status"])
                    if not may_embed_item(
                        sensitivity=sens, access_policy=policy_dict, status=status
                    ):
                        continue
                    as_targets.append(
                        {
                            "id": str(row["id"]),
                            "user_id": str(row.get("user_id") or ""),
                            "subject": str(row["subject"]),
                            "predicate": str(row["predicate"]),
                            "object": str(row["object"]),
                            "text": f"{row['subject']} {row['predicate']} {row['object']}".strip(),
                            "source_evidence_cids": _bytes_list_to_cids(
                                row["source_evidence_cids"]
                            ),
                            "sensitivity": sens,
                            "access_policy": policy_dict,
                        }
                    )

                if self._table_exists(cur, "observations"):
                    o_stamp = "embedding_space" if self._column_exists(cur, "observations", "embedding_space") else None
                    obs_emb_cond = (
                        f"AND {due(o_stamp)}"
                        if self._column_exists(cur, "observations", "embedding")
                        else ""
                    )
                    cur.execute(
                        f"""
                        SELECT observation_id, user_id, subject, topic, content, status,
                               sensitivity, access_policy, source_evidence_cids
                        FROM observations
                        WHERE tenant_id = %s AND branch = %s AND status = 'active'
                          {obs_emb_cond}
                        ORDER BY observation_id::text < %s, observation_id ASC
                        LIMIT %s
                        """,
                        (db_tenant_id, branch, *(space_args if o_stamp and obs_emb_cond else ()), start, cap * 2),
                    )
                    for row in cur.fetchall():
                        if len(obs_targets) >= cap:
                            break
                        policy_dict = dict(row["access_policy"] or {})
                        sens = int(row["sensitivity"])
                        if not may_embed_item(
                            sensitivity=sens, access_policy=policy_dict, status="active"
                        ):
                            continue
                        content = str(row["content"] or "")
                        obs_targets.append(
                            {
                                "observation_id": str(row["observation_id"]),
                                "user_id": str(row.get("user_id") or ""),
                                "subject": str(row.get("subject") or ""),
                                "topic": str(row.get("topic") or ""),
                                "statement": content,
                                "content": content,
                                "text": content,
                                "source_evidence_cids": list(
                                    row.get("source_evidence_cids") or []
                                ),
                                "status": str(row.get("status") or "active"),
                            }
                        )

                p_stamp = "embedding_space" if self._column_exists(cur, "preferences", "embedding_space") else None
                pref_emb_cond = (
                    f"AND {due(p_stamp)}"
                    if self._column_exists(cur, "preferences", "embedding")
                    else ""
                )
                cur.execute(
                    f"""
                    SELECT id::text AS id, user_id::text AS user_id, category, statement,
                           status, source_evidence_cids, access_policy
                    FROM preferences
                    WHERE tenant_id = %s AND status = 'active' {pref_emb_cond}
                    ORDER BY id::text < %s, id ASC
                    LIMIT %s
                    """,
                    (db_tenant_id, *(space_args if p_stamp and pref_emb_cond else ()), start, cap * 2),
                )
                for row in cur.fetchall():
                    if len(pref_targets) >= cap:
                        break
                    policy_dict = dict(row["access_policy"] or {})
                    if not may_embed_item(
                        sensitivity=0, access_policy=policy_dict, status="active"
                    ):
                        continue
                    statement = str(row["statement"] or "")
                    pref_targets.append(
                        {
                            "id": str(row["id"]),
                            "user_id": str(row.get("user_id") or ""),
                            "category": str(row["category"] or ""),
                            "statement": statement,
                            "text": statement,
                            "source_evidence_cids": _bytes_list_to_cids(
                                row["source_evidence_cids"]
                            ),
                            "access_policy": policy_dict,
                        }
                    )

                if self._table_exists(cur, "knowledge_pages"):
                    kp_stamp = "maintenance->>'embedding_space'"
                    kp_emb_cond = (
                        f"AND {due(kp_stamp)}"
                        if self._column_exists(cur, "knowledge_pages", "embedding")
                        else ""
                    )
                    cur.execute(
                        f"""
                        SELECT page_id, user_id, path, title, content_markdown, status,
                               sensitivity, access_policy, source_evidence_cids, maintenance
                        FROM knowledge_pages
                        WHERE tenant_id = %s AND branch = %s AND status = 'active'
                          {kp_emb_cond}
                        ORDER BY page_id::text < %s, page_id ASC
                        LIMIT %s
                        """,
                        (db_tenant_id, branch, *(space_args if kp_emb_cond else ()), start, cap * 2),
                    )
                    for row in cur.fetchall():
                        if len(kp_targets) >= cap:
                            break
                        policy_dict = dict(row["access_policy"] or {})
                        sens = int(row["sensitivity"])
                        if not may_embed_item(
                            sensitivity=sens, access_policy=policy_dict, status="active"
                        ):
                            continue
                        maint = dict(row["maintenance"] or {})
                        if isinstance(maint.get("embedding"), list) and maint["embedding"] and not stored_vector_stale(
                            maint.get("embedding_space"), space, restamp_unstamped
                        ):
                            continue
                        title = str(row["title"] or "")
                        body = str(row["content_markdown"] or "")
                        page_text = (
                            f"{title}\n{body}".strip() if title and body else (title or body)
                        )
                        kp_targets.append(
                            {
                                "page_id": str(row["page_id"]),
                                "user_id": str(row.get("user_id") or ""),
                                "path": str(row["path"] or ""),
                                "title": title,
                                "summary": str(maint.get("summary") or title),
                                "body": body,
                                "content_markdown": body,
                                "text": page_text,
                                "source_evidence_cids": list(
                                    row["source_evidence_cids"] or []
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
        with self._source_operation_scope(tenant_id, branch):
            return self._update_evidence_metadata(
                tenant_id,
                cid,
                metadata_patch,
                branch,
                actor=actor,
                source=source,
            )

    def _update_evidence_metadata(
        self,
        tenant_id: str,
        cid: str,
        metadata_patch: dict[str, Any],
        branch: str,
        *,
        actor: str,
        source: str,
    ) -> bool:
        if "access_policy" in metadata_patch:
            raise ValueError(
                "metadata_patch.access_policy cannot shadow evidence.access_policy"
            )
        reserved_provenance_keys = {
            "_external_tenant_id",
            "_external_user_id",
            "_external_session_id",
        }
        if reserved_provenance_keys.intersection(metadata_patch):
            raise ValueError(
                "metadata_patch cannot modify reserved provenance metadata"
            )
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self._source_connection(tenant_id, branch) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                # Serialize the read/merge/write with other evidence mutations.
                # In READ COMMITTED, locking this read also refreshes a row that
                # changed while waiting, so a concurrent privacy backfill is
                # retained rather than overwritten by the caller's small patch.
                cur.execute(
                    """
                    SELECT metadata, source_type, trust_tier, capability_tags
                    FROM evidence
                    WHERE tenant_id = %s AND branch = %s AND cid = %s AND erased = false
                    FOR UPDATE
                    """,
                    (db_tenant_id, branch, _cid_to_bytes(cid)),
                )
                row = cur.fetchone()
                if row is None:
                    return False
                metadata = dict(row["metadata"] or {})
                before_keys = sorted(_public_evidence_metadata(metadata).keys())
                metadata.update(metadata_patch)
                cur.execute(
                    """
                    UPDATE evidence
                    SET metadata = %s
                    WHERE tenant_id = %s AND branch = %s AND cid = %s AND erased = false
                    """,
                    (self._jsonb(metadata), db_tenant_id, branch, _cid_to_bytes(cid)),
                )
                if metadata_patch_affects_custody(metadata_patch):
                    self._scrub_automatic_knowledge(cur, db_tenant_id, branch, {cid})
                self._audit(
                    cur,
                    db_tenant_id,
                    actor,
                    "update_evidence_metadata",
                    cid,
                    {
                        "branch": branch,
                        "patch": metadata_patch,
                        "before_keys": before_keys,
                        "after_keys": sorted(
                            _public_evidence_metadata(metadata).keys()
                        ),
                        "source_type": row["source_type"],
                    },
                    source=source,
                    trust_tier=row["trust_tier"],
                    capability_tags=list(row["capability_tags"] or []),
                )
        return True

    def retire_evidence(
        self, tenant_id: str, cid: str, branch: str = "main", *, actor: str = "agent"
    ) -> bool:
        """Close a live source's transaction time; its text stays readable as history."""
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self._source_operation_scope(tenant_id, branch), self._source_connection(tenant_id, branch) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                cur.execute(
                    "UPDATE evidence SET retired_at = now() WHERE tenant_id = %s AND branch = %s "
                    "AND cid = %s AND erased = false AND retired_at IS NULL "
                    "RETURNING trust_tier, capability_tags",
                    (db_tenant_id, branch, _cid_to_bytes(cid)),
                )
                row = cur.fetchone()
                if row is None:
                    return False
                self._scrub_automatic_knowledge(cur, db_tenant_id, branch, {cid})
                self._invalidate_mental_models(cur, db_tenant_id, branch)
                self._audit(cur, db_tenant_id, actor, "retire_evidence", cid, {"branch": branch},
                            source="evidence_revision", trust_tier=row["trust_tier"],
                            capability_tags=list(row["capability_tags"] or []))
        self._passage_bm25_index = None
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                self._ensure_evidence_vector_schema(cur)
                cur.execute(
                    """
                    SELECT metadata, source_type, trust_tier, capability_tags,
                           sensitivity, access_policy, embedding_partition
                    FROM evidence
                    WHERE tenant_id = %s AND branch = %s AND cid = %s AND erased = false
                    FOR UPDATE
                    """,
                    (db_tenant_id, branch, _cid_to_bytes(cid)),
                )
                row = cur.fetchone()
                if row is None:
                    return False
                plan = prepare_privacy_backfill_plan(
                    tenant_id=tenant_id,
                    branch=branch,
                    source_type=row["source_type"],
                    current_sensitivity=int(row["sensitivity"]),
                    current_access_policy=dict(row["access_policy"] or {}),
                    current_metadata=dict(row["metadata"] or {}),
                    tags=tags,
                    pii_sensitivity=int(pii_sensitivity),
                    owner_principal=owner_principal,
                )
                target_sensitivity = plan.target_sensitivity
                access_policy = plan.access_policy
                embedding_partition = plan.embedding_partition
                metadata = plan.metadata
                cur.execute(
                    """
                    UPDATE evidence
                    SET sensitivity = %s,
                        access_policy = %s,
                        metadata = %s,
                        embedding_partition = %s,
                        embedding = CASE WHEN %s = 'none' THEN NULL ELSE embedding END
                    WHERE tenant_id = %s AND branch = %s AND cid = %s AND erased = false
                    """,
                    (
                        target_sensitivity,
                        self._jsonb(access_policy),
                        self._jsonb(metadata),
                        embedding_partition,
                        embedding_partition,
                        db_tenant_id,
                        branch,
                        _cid_to_bytes(cid),
                    ),
                )
                self._scrub_automatic_knowledge(cur, db_tenant_id, branch, {cid})
                self._audit(
                    cur,
                    db_tenant_id,
                    actor,
                    "backfill_evidence_privacy",
                    cid,
                    plan.audit_diff,
                    source=source,
                    trust_tier=row["trust_tier"],
                    capability_tags=list(row["capability_tags"] or []),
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                cur.execute(
                    """
                    UPDATE evidence SET trust_tier = %s
                    WHERE tenant_id = %s AND branch = %s AND cid = %s AND erased = false
                      AND retired_at IS NULL AND trust_tier = %s
                    RETURNING capability_tags
                    """,
                    (target, db_tenant_id, branch, _cid_to_bytes(cid), int(expected_trust_tier)),
                )
                row = cur.fetchone()
                if row is None:
                    return False
                self._scrub_automatic_knowledge(cur, db_tenant_id, branch, {cid})
                self._audit(cur, db_tenant_id, actor, "retier_evidence_trust", cid,
                            retier_audit_diff(branch, expected_trust_tier, target, reason),
                            source=source, trust_tier=target,
                            capability_tags=list(row["capability_tags"] or []))
        self._passage_bm25_index = None
        from mnemosyne.mental_model_sources import purge_source_snapshot_caches
        self._after_source_commit(lambda: purge_source_snapshot_caches(self, tenant_id))
        return True

    def _apply_schema_fast_path_projection_status(
        self,
        incoming: Assertion,
        *,
        requested_status: str,
        cur: Any | None = None,
        db_tenant_id: str | None = None,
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
        if cur is not None and db_tenant_id is not None:
            corroboration_report = self._independent_corroboration_report(
                cur,
                tenant_id=incoming.tenant_id,
                branch=incoming.branch,
                db_tenant_id=db_tenant_id,
                source_evidence_cids=incoming.source_evidence_cids,
            )
        else:
            raw_count = len({cid for cid in incoming.source_evidence_cids if cid})
            corroboration_report = {
                "independent_corroboration_count": raw_count,
                "independent_corroboration_weight": min(raw_count, 5) / 5.0,
                "rejected_corroboration_count": 0,
                "rejected_corroborators": [],
            }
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

    def _apply_projection_reality_monitoring(
        self, cur: Any, incoming: Assertion, db_tenant_id: str
    ) -> None:
        calibration = dict(incoming.calibration)
        monitoring = self._projection_reality_monitoring_for_sources(
            cur,
            tenant_id=incoming.tenant_id,
            branch=incoming.branch,
            db_tenant_id=db_tenant_id,
            source_evidence_cids=incoming.source_evidence_cids,
        )
        calibration["reality_monitoring"] = monitoring
        calibration["reality_class"] = monitoring["reality_class"]
        incoming.calibration = calibration

    def _projection_reality_monitoring_for_sources(
        self,
        cur: Any,
        *,
        tenant_id: str,
        branch: str,
        db_tenant_id: str,
        source_evidence_cids: list[str],
    ) -> dict[str, Any]:
        classes: dict[str, int] = {}
        source_classes: dict[str, str] = {}
        source_cids = sorted({str(item) for item in source_evidence_cids if item})
        if source_cids:
            cur.execute(
                """
                SELECT cid, actor, source_type, metadata, trust_tier
                FROM evidence
                WHERE tenant_id = %s AND branch = %s AND cid = ANY(%s) AND erased = false
                """,
                (db_tenant_id, branch, _cid_list_to_bytes(source_cids)),
            )
            rows = list(cur.fetchall())
        else:
            rows = []
        for row in rows:
            metadata = dict(row["metadata"] or {})
            reality_class = self._classify_evidence_row_reality(row, metadata)
            cid = _bytes_to_cid(row["cid"])
            classes[reality_class] = classes.get(reality_class, 0) + 1
            source_classes[cid] = reality_class
        for missing_cid in source_cids:
            if missing_cid not in source_classes:
                classes["unknown"] = classes.get("unknown", 0) + 1
                source_classes[missing_cid] = "unknown"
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
        access_policy = validate_access_policy(
            assertion.access_policy,
            tenant_id=assertion.tenant_id,
            location="assertion.access_policy",
        )
        if not _branch_ready:
            self.ensure_tenant_and_branch(assertion.tenant_id, branch)
        incoming = Assertion.from_dict(assertion.to_dict())
        incoming.access_policy = access_policy
        incoming.branch = branch
        requested_status = incoming.status
        incoming.status = (
            "active" if incoming.status == "candidate" else incoming.status
        )
        incoming.transaction_time = utc_now()
        db_tenant_id = _stable_uuid("tenant", incoming.tenant_id)
        if _db_user_id is _DB_USER_ID_UNSET:
            db_user_id = (
                _stable_uuid("user", incoming.user_id) if incoming.user_id else None
            )
        else:
            db_user_id = _db_user_id
        connection = (
            self.connect()
            if _cursor is None
            else nullcontext(_ExistingCursorConnection(_cursor))
        )
        with connection as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                # Tenant setup committed its own lock; guard this write transaction
                # too (re-entrant when composed into a transaction that holds it).
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                if not _schema_ready:
                    self._ensure_entity_registry_schema(cur)
                    self._ensure_evidence_vector_schema(cur)
                self._set_tenant(cur, db_tenant_id)
                # The row ON CONFLICT (id) would overwrite: a stale copy keeps its end and closed status.
                cur.execute("SELECT * FROM assertions WHERE id = %s FOR UPDATE", (incoming.id,))
                stored = cur.fetchone()
                origin_id = None
                if stored is not None and (str(stored["tenant_id"]) != str(db_tenant_id) or stored["branch"] != branch):
                    # Ids are global here, so another branch's id names this branch's own row, never that one.
                    # Its origin is the id Local holds it under, so a merge anywhere lands it as Local does.
                    incoming.id, origin_id = self._own_branch_assertion_id(cur, db_tenant_id, stored, branch)
                    cur.execute("SELECT * FROM assertions WHERE id = %s FOR UPDATE", (incoming.id,))
                    stored = cur.fetchone()
                    if stored is not None and (str(stored["tenant_id"]) != str(db_tenant_id) or stored["branch"] != branch):
                        raise ValueError(f"assertion id {incoming.id} is held by another branch; refusing to rewrite it")
                status = incoming.status
                if stored is not None:
                    hold_assertion_closure(incoming, _row_to_assertion(stored), reopen=reopen)
                cited: dict[str, Any] = {}
                if incoming.source_evidence_cids:
                    cur.execute(
                        "SELECT cid, content, erased FROM evidence WHERE tenant_id = %s AND branch = %s AND cid = ANY(%s)",
                        (db_tenant_id, branch, _cid_list_to_bytes(list(dict.fromkeys(incoming.source_evidence_cids)))),
                    )
                    cited = {_bytes_to_cid(row["cid"]): row for row in cur.fetchall()}
                strip_erased_citations(incoming, {cid for cid, row in cited.items() if row["erased"]},
                                       {cid: row["content"] for cid, row in cited.items() if not row["erased"]})
                requested_status = requested_status if incoming.status == status else incoming.status
                self._apply_projection_reality_monitoring(cur, incoming, db_tenant_id)
                self._apply_schema_fast_path_projection_status(
                    incoming,
                    requested_status=requested_status,
                    cur=cur,
                    db_tenant_id=db_tenant_id,
                )
                cur.execute(
                    """
                    SELECT * FROM assertions
                    WHERE tenant_id = %s AND branch = %s AND subject = %s
                      AND scope = %s
                      AND user_id IS NOT DISTINCT FROM %s
                      AND status IN ('active', 'contested')
                    ORDER BY trust_tier ASC, valid_from DESC
                    FOR UPDATE
                    """,
                    (
                        db_tenant_id,
                        branch,
                        incoming.subject,
                        self._jsonb(incoming.scope),
                        db_user_id,
                    ),
                )
                holders = [row for row in cur.fetchall()
                           if assertion_predicate_key(row["predicate"])[0]
                           == assertion_predicate_key(incoming.predicate)[0]]
                peers = holders if incoming.status in {"active", "contested"} else []
                replacement_id = assertion_replacement_id(
                    incoming.calibration, {str(row["id"]) for row in peers},
                    replayed_calibration=next(
                        (dict(row["calibration"] or {}) for row in peers if str(row["id"]) == incoming.id), None
                    ),
                )
                same = [row for row in peers if assertions_same_value(row, incoming)]

                conflicts = [
                    row for row in peers
                    if not assertions_same_value(row, incoming) and (replacement_id is not None or not same)
                    and (str(row["id"]) == replacement_id if replacement_id is not None
                         else assertions_conflict(row, incoming))
                ]
                successor_id = str(same[0]["id"]) if same else incoming.id
                if conflicts:
                    current = min(conflicts, key=lambda row: (
                        revision_rank(int(row["trust_tier"])),
                        -(parse_dt(row["valid_from"]) or utc_now()).timestamp(),
                    ))
                    current_valid_from = parse_dt(current["valid_from"]) or utc_now()
                    current_trust_tier = revision_rank(int(current["trust_tier"]))
                    inc_vf = _to_utc_opt(incoming.valid_from) or datetime.min.replace(
                        tzinfo=UTC
                    )
                    cur_vf = _to_utc_opt(current_valid_from) or datetime.min.replace(
                        tzinfo=UTC
                    )
                    if revision_rank(incoming.trust_tier) < current_trust_tier or (
                        revision_rank(incoming.trust_tier) == current_trust_tier and inc_vf > cur_vf
                    ):
                        incoming.version = int(current["version"]) + 1
                        incoming.status = "active"
                        # `current` is the strongest conflict, so beating it beats every other one.
                        for loser in conflicts:
                            loser_valid_from = parse_dt(loser["valid_from"]) or utc_now()
                            loser_valid_to = (
                                incoming.valid_from
                                if inc_vf > _to_utc_opt(loser_valid_from)
                                else loser_valid_from + timedelta(microseconds=1)
                            )
                            cur.execute(
                                "UPDATE assertions SET valid_to = %s, status = 'superseded', superseded_by = %s WHERE id = %s",
                                (loser_valid_to, successor_id, loser["id"]),
                            )
                            self._sync_relation_supersession(
                                tenant_id=incoming.tenant_id,
                                branch=branch,
                                subject=str(loser["subject"]),
                                predicate=str(loser["predicate"]),
                                obj=str(loser["object"]),
                                valid_to=loser_valid_to,
                                source_evidence_cids=_bytes_list_to_cids(loser["source_evidence_cids"]) if db_user_id is not None else None,
                                cur=cur,
                            )
                    elif revision_rank(incoming.trust_tier) > current_trust_tier:
                        incoming.status = "superseded"
                        incoming.superseded_by = str(current["id"])
                    elif inc_vf == cur_vf:
                        incoming.status = "contested"
                        cur.execute(
                            "UPDATE assertions SET status = 'contested' WHERE id = %s",
                            (current["id"],),
                        )
                    else:
                        incoming.status = "superseded"
                        incoming.valid_to = current_valid_from
                        self._sync_relation_supersession(
                            tenant_id=incoming.tenant_id,
                            branch=branch,
                            subject=incoming.subject,
                            predicate=incoming.predicate,
                            obj=incoming.object,
                            valid_to=current_valid_from,
                            source_evidence_cids=incoming.source_evidence_cids if db_user_id is not None else None,
                            cur=cur,
                        )

                # Mirrors upsert_assertion_transition: an explicitly superseded row closes its edge.
                if (requested_status == "superseded" and incoming.valid_to is not None
                        and not any(str(row["id"]) != incoming.id and assertions_same_value(row, incoming)
                                    for row in holders)):
                    self._sync_relation_supersession(
                        tenant_id=incoming.tenant_id,
                        branch=branch,
                        subject=incoming.subject,
                        predicate=incoming.predicate,
                        obj=incoming.object,
                        valid_to=incoming.valid_to,
                        source_evidence_cids=incoming.source_evidence_cids if db_user_id is not None else None,
                        cur=cur,
                    )

                if same and (replacement_id is None or incoming.status != "superseded"):
                    winner = same[0]
                    merged_access_policy = merge_access_policies(
                        [dict(winner["access_policy"] or {}), incoming.access_policy],
                        tenant_id=incoming.tenant_id,
                    )
                    merged_confidence = max(
                        float(winner["confidence"]), incoming.confidence
                    )
                    confirms = bool(set(incoming.source_evidence_cids)
                                    - set(_bytes_list_to_cids(winner["source_evidence_cids"])))
                    merged_sources = sorted(
                        set(
                            _bytes_list_to_cids(winner["source_evidence_cids"])
                            + incoming.source_evidence_cids
                        )
                    )
                    merged_calibration = dict(winner["calibration"] or {})
                    merged_monitoring = self._projection_reality_monitoring_for_sources(
                        cur,
                        tenant_id=incoming.tenant_id,
                        branch=branch,
                        db_tenant_id=db_tenant_id,
                        source_evidence_cids=merged_sources,
                    )
                    merged_calibration["reality_monitoring"] = merged_monitoring
                    merged_calibration["reality_class"] = merged_monitoring[
                        "reality_class"
                    ]
                    # Mirrors the reinforce branch of _engine_common.upsert_assertion_transition.
                    winner_status = str(winner["status"])
                    fast_path = merged_calibration.get("schema_fast_path")
                    if (winner_status == "contested" and isinstance(fast_path, dict)
                            and fast_path.get("reason") == "uncorroborated_but_congruent"):
                        probe = Assertion.from_dict({**incoming.to_dict(), "status": "active",
                                                     "calibration": merged_calibration,
                                                     "source_evidence_cids": merged_sources})
                        self._apply_schema_fast_path_projection_status(
                            probe, requested_status="active", cur=cur, db_tenant_id=db_tenant_id,
                        )
                        winner_status, merged_calibration = probe.status, dict(probe.calibration)
                    inc_vf = _to_utc_opt(incoming.valid_from) or datetime.min.replace(tzinfo=UTC)
                    if confirms:
                        last = _to_utc_opt(parse_dt(merged_calibration.get("last_confirmed_at")))
                        merged_calibration["last_confirmed_at"] = max(inc_vf, last or inc_vf).isoformat()
                    rivals = [row for row in peers if row["status"] == "contested" and row["id"] != winner["id"]
                              and not assertions_same_value(row, winner) and assertions_conflict(row, winner)]
                    if (rivals and confirms and incoming.status != "contested"
                            and revision_rank(incoming.trust_tier)
                            <= min(revision_rank(int(row["trust_tier"])) for row in rivals)
                            and all(inc_vf > (_to_utc_opt(row["valid_from"]) or inc_vf) for row in rivals)):
                        winner_status = "active"
                        merged_calibration.pop("hypothesis_prob", None)
                        for rival in rivals:
                            cur.execute(
                                "UPDATE assertions SET status = 'superseded', superseded_by = %s, valid_to = %s WHERE id = %s",
                                (str(winner["id"]), incoming.valid_from, rival["id"]),
                            )
                            self._sync_relation_supersession(
                                tenant_id=incoming.tenant_id,
                                branch=branch,
                                subject=str(rival["subject"]),
                                predicate=str(rival["predicate"]),
                                obj=str(rival["object"]),
                                valid_to=incoming.valid_from,
                                source_evidence_cids=_bytes_list_to_cids(rival["source_evidence_cids"]) if db_user_id is not None else None,
                                cur=cur,
                            )
                        self._audit(
                            cur,
                            db_tenant_id,
                            "engine",
                            "upsert_assertion.contest_resolved",
                            str(winner["id"]),
                            {"resolved_by": incoming.id, "superseded": [str(row["id"]) for row in rivals],
                             "source_evidence_cids": incoming.source_evidence_cids},
                            source="assertion",
                            trust_tier=incoming.trust_tier,
                        )
                    # A newer, equally trusted restatement keeps the user's latest spelling.
                    winner_from = _to_utc_opt(winner["valid_from"]) or datetime.min.replace(tzinfo=UTC)
                    adopted_object = (
                        incoming.object
                        if incoming.trust_tier <= int(winner["trust_tier"])
                        and (_to_utc_opt(incoming.valid_from) or datetime.min.replace(tzinfo=UTC)) >= winner_from
                        else str(winner["object"])
                    )
                    cur.execute(
                        """
                        UPDATE assertions
                        SET confidence = %s, calibration = %s, source_evidence_cids = %s, trust_tier = LEAST(trust_tier, %s),
                            access_policy = %s, object = %s, last_accessed = now(), access_count = access_count + 1,
                            status = %s
                        WHERE id = %s
                        """,
                        (
                            merged_confidence,
                            self._jsonb(merged_calibration),
                            _cid_list_to_bytes(merged_sources),
                            incoming.trust_tier,
                            self._jsonb(merged_access_policy),
                            adopted_object,
                            winner_status,
                            winner["id"],
                        ),
                    )
                    self._audit(
                        cur,
                        db_tenant_id,
                        "engine",
                        "upsert_assertion.reinforce",
                        str(winner["id"]),
                        {"source_evidence_cids": merged_sources},
                        source="assertion",
                        trust_tier=incoming.trust_tier,
                    )
                    return str(winner["id"])


                embedding_partition = vector_partition_for_item(
                    sensitivity=int(incoming.sensitivity),
                    access_policy=incoming.access_policy,
                    status=incoming.status,
                )
                assertion_embedding = (
                    _vector_literal(
                        _partition_embed(
                            self.adapters.embedding,
                            incoming.statement(),
                            embedding_partition,
                        )
                    )
                    if embedding_partition != "none"
                    else None
                )
                cur.execute(
                    """
                    INSERT INTO assertions (
                      id, tenant_id, user_id, branch, subject, predicate, object, scope,
                      confidence, calibration, valid_from, valid_to, transaction_time,
                      expired_at, justification_id, source_evidence_cids, status, version,
                      superseded_by, trust_tier, sensitivity, access_policy, embedding,
                      embedding_partition, lexeme, last_accessed, access_count
                    )
                    VALUES (
                      %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                      %s, %s, %s, %s, %s, %s, %s::vector, %s,
                      to_tsvector('english', %s), %s, %s
                    )
                    ON CONFLICT (id) DO UPDATE
                    SET user_id = EXCLUDED.user_id,
                        subject = EXCLUDED.subject,
                        predicate = EXCLUDED.predicate,
                        object = EXCLUDED.object,
                        scope = EXCLUDED.scope,
                        valid_from = EXCLUDED.valid_from,
                        transaction_time = EXCLUDED.transaction_time,
                        justification_id = EXCLUDED.justification_id,
                        version = EXCLUDED.version,
                        last_accessed = EXCLUDED.last_accessed,
                        access_count = EXCLUDED.access_count,
                        confidence = EXCLUDED.confidence,
                        calibration = EXCLUDED.calibration,
                        source_evidence_cids = EXCLUDED.source_evidence_cids,
                        status = EXCLUDED.status,
                        valid_to = EXCLUDED.valid_to,
                        superseded_by = EXCLUDED.superseded_by,
                        expired_at = EXCLUDED.expired_at,
                        trust_tier = EXCLUDED.trust_tier,
                        sensitivity = EXCLUDED.sensitivity,
                        access_policy = EXCLUDED.access_policy,
                        embedding = EXCLUDED.embedding,
                        embedding_partition = EXCLUDED.embedding_partition,
                        lexeme = EXCLUDED.lexeme
                    """,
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
                        assertion_embedding,
                        embedding_partition,
                        incoming.statement(),
                        incoming.last_accessed,
                        incoming.access_count,
                    ),
                )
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

    def _upsert_assertion_with_cursor(
        self,
        assertion: Assertion,
        branch: str,
        cursor: Any,
        *,
        db_user_id: Any,
        reopen: bool = False,
    ) -> str:
        """Replay one assertion inside an existing merge transaction."""
        return self.upsert_assertion(
            assertion,
            branch=branch,
            reopen=reopen,
            _cursor=cursor,
            _db_user_id=db_user_id,
            _branch_ready=True,
            _schema_ready=True,
        )

    def add_relation(self, relation: Relation, branch: str = "main") -> str:
        access_policy = validate_access_policy(
            relation.access_policy,
            tenant_id=relation.tenant_id,
            location="relation.access_policy",
        )
        self.ensure_tenant_and_branch(relation.tenant_id, branch)
        db_tenant_id = _stable_uuid("tenant", relation.tenant_id)
        relation = copy.deepcopy(relation)  # erased sources are dropped from the stored copy, not the caller's
        expected_policy = dict(access_policy or {})
        with self.connect() as conn:
            with conn.cursor() as cur:
                self._set_tenant(cur, db_tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                self._ensure_relation_insert_order(cur)
                cur.execute(
                    """
                    SELECT source, predicate, target, confidence, valid_from, valid_to,
                           source_evidence_cids, access_policy
                    FROM relations
                    WHERE tenant_id = %s AND branch = %s AND id = %s
                    FOR UPDATE
                    """,
                    (db_tenant_id, branch, relation.id),
                )
                existing = cur.fetchone() if hasattr(cur, "fetchone") else None
                stored = None
                if existing is not None:
                    if isinstance(existing, Mapping):
                        ex_src = existing.get("source")
                        ex_pred = existing.get("predicate")
                        ex_tgt = existing.get("target")
                        ex_conf = existing.get("confidence")
                        ex_vf = existing.get("valid_from")
                        ex_vt = existing.get("valid_to")
                        ex_cids = existing.get("source_evidence_cids")
                        ex_ap = existing.get("access_policy")
                    else:
                        (
                            ex_src,
                            ex_pred,
                            ex_tgt,
                            ex_conf,
                            ex_vf,
                            ex_vt,
                            ex_cids,
                            ex_ap,
                        ) = existing
                    if isinstance(ex_ap, str):
                        ex_ap = json.loads(ex_ap)
                    stored = Relation(relation.tenant_id, ex_src, ex_pred, ex_tgt, valid_to=parse_dt(ex_vt),
                                      source_evidence_cids=_bytes_list_to_cids(ex_cids))
                strip_erased_relation_sources(
                    relation, self._erased_on(cur, db_tenant_id, branch, relation.source_evidence_cids), stored)
                expected_cids = _bytes_list_to_cids(_cid_list_to_bytes(relation.source_evidence_cids))
                expected_vf = _to_utc_opt(relation.valid_from)
                expected_vt = _to_utc_opt(relation.valid_to)
                if existing is not None:
                    if (
                        ex_src == relation.source
                        and ex_pred == relation.predicate
                        and ex_tgt == relation.target
                        and ex_conf is not None
                        and math.isclose(
                            float(ex_conf),
                            float(relation.confidence),
                            rel_tol=1e-6,
                            abs_tol=1e-6,
                        )
                        and _to_utc_opt(parse_dt(ex_vf)) == expected_vf
                        and _to_utc_opt(parse_dt(ex_vt)) == expected_vt
                        and _bytes_list_to_cids(ex_cids) == expected_cids
                        and dict(ex_ap or {}) == expected_policy
                    ):
                        return relation.id
                cur.execute(
                    """
                    INSERT INTO relations (
                      id, tenant_id, branch, source, predicate, target, confidence,
                      valid_from, valid_to, source_evidence_cids, access_policy
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE
                    SET source = EXCLUDED.source,
                        predicate = EXCLUDED.predicate,
                        target = EXCLUDED.target,
                        confidence = EXCLUDED.confidence,
                        valid_from = EXCLUDED.valid_from,
                        valid_to = EXCLUDED.valid_to,
                        source_evidence_cids = EXCLUDED.source_evidence_cids,
                        access_policy = EXCLUDED.access_policy
                    """,
                    (
                        relation.id,
                        db_tenant_id,
                        branch,
                        relation.source,
                        relation.predicate,
                        relation.target,
                        relation.confidence,
                        relation.valid_from,
                        relation.valid_to,
                        _cid_list_to_bytes(relation.source_evidence_cids),
                        self._jsonb(access_policy),
                    ),
                )
                self._audit(
                    cur,
                    db_tenant_id,
                    "engine",
                    "add_relation",
                    relation.id,
                    {
                        "branch": branch,
                        "source_evidence_cids": relation.source_evidence_cids,
                    },
                    source="relation",
                )
        return relation.id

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

        db_tenant_id = _stable_uuid("tenant", tenant_id)

        def _do_sync(c: Any) -> None:
            c.execute(
                """
                SELECT * FROM relations
                WHERE tenant_id = %s AND branch = %s
                """,
                (db_tenant_id, branch),
            )
            rows = c.fetchall()
            for row in rows:
                rel = _row_to_relation(row, tenant_id)
                if source_evidence_cids is not None and not set(source_evidence_cids).intersection(rel.source_evidence_cids):
                    continue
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
                    c.execute(
                        "UPDATE relations SET valid_to = %s WHERE id = %s",
                        (valid_to, row["id"]),
                    )

        if cur is not None:
            _do_sync(cur)
        else:
            with self.connect() as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as c:
                    self._set_tenant(c, db_tenant_id)
                    _do_sync(c)

    def add_justification(self, justification: Justification) -> str:
        self.ensure_tenant_and_branch(justification.tenant_id)
        db_tenant_id = _stable_uuid("tenant", justification.tenant_id)
        with self.connect() as conn:
            with conn.cursor() as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    """
                    INSERT INTO justifications (
                      id, tenant_id, assertion_id, evidence_cids, rule,
                      dependency_ids, kind, label, hypothesis_prob
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE
                    SET evidence_cids = EXCLUDED.evidence_cids,
                        rule = EXCLUDED.rule,
                        dependency_ids = EXCLUDED.dependency_ids,
                        kind = EXCLUDED.kind,
                        label = EXCLUDED.label,
                        hypothesis_prob = EXCLUDED.hypothesis_prob
                    """,
                    (
                        justification.id,
                        db_tenant_id,
                        justification.assertion_id,
                        _cid_list_to_bytes(justification.evidence_cids),
                        justification.rule,
                        list(justification.dependency_ids),
                        justification.kind,
                        self._jsonb(justification.label),
                        justification.hypothesis_prob,
                    ),
                )
                self._audit(
                    cur,
                    db_tenant_id,
                    "engine",
                    "add_justification",
                    justification.id,
                    {
                        "assertion_id": justification.assertion_id,
                        "evidence_cids": justification.evidence_cids,
                        "dependencies": justification.dependency_ids,
                    },
                    source="justification",
                )
        return justification.id

    def add_contradiction(self, contradiction: Contradiction) -> str:
        self.ensure_tenant_and_branch(contradiction.tenant_id)
        db_tenant_id = _stable_uuid("tenant", contradiction.tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._ensure_preference_access_policy_schema(cur)
                # Serialize the open-pair probe with its insert across connections.
                self._lock_working_tenant(
                    cur, "contradiction|" + "|".join([db_tenant_id, *sorted([contradiction.a, contradiction.b])])
                )
                cur.execute(
                    """
                    SELECT id
                    FROM contradictions
                    WHERE tenant_id = %s AND status = 'open'
                      AND ((a = %s AND b = %s) OR (a = %s AND b = %s))
                    LIMIT 1
                    """,
                    (
                        db_tenant_id,
                        contradiction.a,
                        contradiction.b,
                        contradiction.b,
                        contradiction.a,
                    ),
                )
                existing = cur.fetchone()
                if existing:
                    return str(existing["id"])
                cur.execute(
                    """
                    INSERT INTO contradictions(id, tenant_id, a, b, detected_at, status, resolution)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        contradiction.id,
                        db_tenant_id,
                        contradiction.a,
                        contradiction.b,
                        contradiction.detected_at,
                        contradiction.status,
                        contradiction.resolution,
                    ),
                )
                self._audit(
                    cur,
                    db_tenant_id,
                    "engine",
                    "add_contradiction",
                    contradiction.id,
                    {"a": contradiction.a, "b": contradiction.b},
                    source="contradiction",
                )
        return contradiction.id

    def add_preference(self, preference: Preference) -> str:
        access_policy = validate_access_policy(
            preference.access_policy,
            tenant_id=preference.tenant_id,
            location="preference.access_policy",
        )
        self.ensure_tenant_and_branch(preference.tenant_id)
        pref = Preference.from_dict(preference.to_dict())
        pref.access_policy = access_policy
        db_tenant_id = _stable_uuid("tenant", pref.tenant_id)
        db_user_id = _stable_uuid("user", pref.user_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                # Serialize the replay probe with its insert across connections.
                self._lock_working_tenant(
                    cur, "preference|" + "|".join([db_tenant_id, db_user_id, pref.category])
                )
                strip_erased_preference_sources(
                    pref, self._erased_on(cur, db_tenant_id, "main", pref.source_evidence_cids))
                cur.execute(
                    """
                    SELECT id, explicit, source_evidence_cids
                    FROM preferences
                    WHERE tenant_id = %s AND user_id = %s AND category = %s
                      AND scope = %s AND status = 'active' AND statement = %s
                      AND exceptions = %s AND access_policy = %s AND id <> %s
                    ORDER BY valid_from, id
                    """,
                    (
                        db_tenant_id,
                        db_user_id,
                        pref.category,
                        self._jsonb(pref.scope),
                        pref.statement,
                        self._jsonb(pref.exceptions),
                        self._jsonb(pref.access_policy),
                        pref.id,
                    ),
                )
                # Preferences coexist: a category holds many unrelated statements. Only an exact
                # replay (same evidence, so same custody and erasure) reuses the stored row.
                evidence = set(_cid_list_to_bytes(pref.source_evidence_cids))
                for row in cur.fetchall() if pref.status == "active" else ():
                    if {bytes(cid) for cid in row["source_evidence_cids"]} == evidence:
                        pref.id = str(row["id"])
                        pref.explicit = pref.explicit or bool(row["explicit"])
                        break
                if self._column_exists(cur, "preferences", "embedding"):
                    # An in-place statement rewrite must not keep the old statement's vector.
                    cur.execute(
                        "UPDATE preferences SET embedding = NULL WHERE tenant_id = %s AND id = %s::uuid "
                        "AND embedding IS NOT NULL AND statement IS DISTINCT FROM %s",
                        (db_tenant_id, pref.id, pref.statement),
                    )
                cur.execute(
                    """
                    INSERT INTO preferences (
                      id, tenant_id, user_id, category, statement, scope, confidence,
                      explicit, exceptions, source_evidence_cids, valid_from, valid_to,
                      status, access_policy
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE
                    SET statement = EXCLUDED.statement,
                        confidence = EXCLUDED.confidence,
                        explicit = EXCLUDED.explicit,
                        exceptions = EXCLUDED.exceptions,
                        source_evidence_cids = EXCLUDED.source_evidence_cids,
                        valid_to = EXCLUDED.valid_to,
                        status = EXCLUDED.status,
                        access_policy = EXCLUDED.access_policy
                    """,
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
                        _cid_list_to_bytes(pref.source_evidence_cids),
                        pref.valid_from,
                        pref.valid_to,
                        pref.status,
                        self._jsonb(pref.access_policy),
                    ),
                )
                self._audit(
                    cur,
                    db_tenant_id,
                    "engine",
                    "add_preference",
                    pref.id,
                    {
                        "category": pref.category,
                        "explicit": pref.explicit,
                        "source_evidence_cids": pref.source_evidence_cids,
                        "access_policy": pref.access_policy,
                    },
                    source="preference",
                    trust_tier=0 if pref.explicit else None,
                )
        return pref.id

    def passage_candidates(self, filt: dict[str, Any]) -> list[Hit]:
        """Every source passage ``filt`` may read, from the authorized filtered export."""
        from mnemosyne.passages import is_passage

        tenant_id = str(filt["tenant_id"])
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
        # Evidence-only keyset scan of this branch: the filter's evidence pass reads
        # nothing else, so exporting assertions, relations and logs was pure cost.
        rows: list[dict[str, Any]] = []
        after = ""
        while True:
            chunk = self.knowledge_source_batch(
                tenant_id, branch, collection="evidence", after=after, limit=4096
            )
            rows.extend(row for row in chunk if not row.get("erased"))
            if len(chunk) < 4096:
                break
            after = chunk[-1]["cid"]
        context = {**dict(filt or {}), "tenant_id": tenant_id}
        snapshot = filter_export_for_context(
            {"tenant_id": tenant_id, "evidence": rows},
            context,
            policy_max_sensitivity=self.policy.max_sensitivity,
            evidence_gate=lambda row: derived_evidence_readable(
                self,
                row,
                tenant_id=tenant_id,
                branch=str(row.get("branch") or "main"),
                filt=context,
                policy=self.policy,
            ),
        )
        candidates = [
            Hit(
                id=row["cid"],
                kind="evidence",
                tenant_id=tenant_id,
                branch=branch,
                text=row.get("content") or "",
                score=0.0,
                channel="candidate",
                provenance=[row["cid"]],
                trust_tier=int(row.get("trust_tier", 0)),
                sensitivity=int(row.get("sensitivity", 0)),
                metadata={
                    **{
                        key: value
                        for key, value in (row.get("metadata") or {}).items()
                        if key
                        not in {
                            "event_start",
                            "event_end",
                            "occurred_start",
                            "occurred_end",
                            "_candidate_created_at",
                            "mentioned_at",
                            "_candidate_event_calendar",
                            "_candidate_source_timezone",
                            "temporal_anchors",
                            "_temporal_anchors",
                            "temporal_intervals",
                        }
                    },
                    "source_type": row.get("source_type"),
                    "actor": row.get("actor"),
                    **_candidate_time_metadata(
                        row.get("created_at"),
                        row.get("metadata") or {},
                        redacted=bool((row.get("privacy") or {}).get("redacted")),
                        text=row.get("content") or "",
                        actor=str(row.get("actor") or "user"),
                        source_type=str(row.get("source_type") or ""),
                    ),
                },
            )
            for row in snapshot.get("evidence", [])
            if row.get("branch", "main") == branch
            and not row.get("erased")
            and int(row.get("trust_tier", 0)) <= max_trust
            and int(row.get("sensitivity", 0)) <= max_sensitivity
            and (
                include_quarantined
                or not (row.get("metadata") or {}).get("quarantine_reason")
            )
        ]
        return [hit for hit in candidates if is_passage(hit)]

    def _get_projection_for_adapter(
        self,
        tenant_id: str,
        branch: str,
        kind: str,
        item_id: str,
    ) -> Assertion | Preference | None:
        if _uuid_or_none(item_id) is None or kind not in {"assertion", "preference"}:
            return None
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                if kind == "assertion":
                    cur.execute(
                        "SELECT s.*, "
                        "COALESCE("
                        "(SELECT ev.metadata->>'_external_user_id' FROM evidence ev "
                        "WHERE ev.tenant_id = s.tenant_id AND ev.branch = s.branch "
                        "AND ev.cid = ANY(s.source_evidence_cids) AND ev.metadata ? '_external_user_id' "
                        "ORDER BY ev.created_at, ev.cid LIMIT 1), "
                        "(SELECT ev.metadata->>'_external_user_id' FROM evidence ev "
                        "WHERE ev.tenant_id = s.tenant_id AND ev.user_id = s.user_id "
                        "AND ev.metadata ? '_external_user_id' "
                        "ORDER BY ev.created_at, ev.cid LIMIT 1)"
                        ") AS external_user_id "
                        "FROM assertions s WHERE s.tenant_id = %s AND s.branch = %s AND s.id = %s",
                        (db_tenant_id, branch, item_id),
                    )
                    row = cur.fetchone()
                    return (
                        _row_to_assertion({**row, "tenant_name": tenant_id})
                        if row is not None
                        else None
                    )
                cur.execute(
                    "SELECT s.*, "
                    "COALESCE("
                    "(SELECT ev.metadata->>'_external_user_id' FROM evidence ev "
                    "WHERE ev.tenant_id = s.tenant_id "
                    "AND ev.cid = ANY(s.source_evidence_cids) AND ev.metadata ? '_external_user_id' "
                    "ORDER BY ev.created_at, ev.cid LIMIT 1), "
                    "(SELECT ev.metadata->>'_external_user_id' FROM evidence ev "
                    "WHERE ev.tenant_id = s.tenant_id AND ev.user_id = s.user_id "
                    "AND ev.metadata ? '_external_user_id' "
                    "ORDER BY ev.created_at, ev.cid LIMIT 1)"
                    ") AS external_user_id "
                    "FROM preferences s WHERE s.tenant_id = %s AND s.id = %s",
                    (db_tenant_id, item_id),
                )
                row = cur.fetchone()
                return _row_to_preference(row, tenant_id) if row is not None else None

    def lexical_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]:
        tenant_id = str(filt.get("tenant_id") or "")
        if not tenant_id:
            return []
        branch = str(filt.get("branch", "main"))
        if (
            filt.get("query_mode") == "passages"
            and self.adapters.lexical_retriever is None
        ):
            from mnemosyne.passages import rank_passages

            return self._mark_retrieved_text_as_data(
                rank_passages(self, query, self.passage_candidates(filt), k)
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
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
        ev_first_sql = """
                    WITH q AS (SELECT replace(plainto_tsquery('english', %s)::text, ' & ', ' | ')::tsquery AS query)
                    SELECT e.cid, e.branch, e.content, e.metadata, e.trust_tier, e.sensitivity, e.access_policy,
                      e.actor, e.source_type, e.document_segment_id, e.retired_at, e.created_at,
                      e.metadata->>'_external_user_id' AS user_id,
                      ts_rank_cd(
                        coalesce(e.lexeme, to_tsvector('english', left(coalesce(e.content, ''), 300000)))
                        || coalesce(e.temporal_lexeme, ''::tsvector),
                        q.query
                      )::float8 AS score
                    FROM evidence e, q
                    WHERE e.tenant_id = %s AND e.branch = %s AND e.erased = false AND e.retired_at IS NULL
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
                      AND (
                        coalesce(e.lexeme, to_tsvector('english', left(coalesce(e.content, ''), 300000))) @@ q.query
                        OR (e.temporal_lexeme IS NOT NULL AND e.temporal_lexeme @@ q.query)
                      )
                    ORDER BY score DESC, e.cid DESC
                    LIMIT %s
                    """
        ev_next_sql = """
                    WITH q AS (SELECT replace(plainto_tsquery('english', %s)::text, ' & ', ' | ')::tsquery AS query),
                    ranked AS (
                      SELECT e.cid, e.branch, e.content, e.metadata, e.trust_tier, e.sensitivity, e.access_policy,
                        e.actor, e.source_type, e.document_segment_id, e.retired_at, e.created_at,
                        e.metadata->>'_external_user_id' AS user_id,
                        ts_rank_cd(
                          coalesce(e.lexeme, to_tsvector('english', left(coalesce(e.content, ''), 300000)))
                          || coalesce(e.temporal_lexeme, ''::tsvector),
                          q.query
                        )::float8 AS score
                      FROM evidence e, q
                      WHERE e.tenant_id = %s AND e.branch = %s AND e.erased = false AND e.retired_at IS NULL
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
                        AND (
                          coalesce(e.lexeme, to_tsvector('english', left(coalesce(e.content, ''), 300000))) @@ q.query
                          OR (e.temporal_lexeme IS NOT NULL AND e.temporal_lexeme @@ q.query)
                        )
                    )
                    SELECT * FROM ranked
                    WHERE (score, cid) < (%s::float8, %s::bytea)
                    ORDER BY score DESC, cid DESC
                    LIMIT %s
                    """
        # Rarity-aware recall: up to M rows per query term, unordered, so a row
        # holding the one rare term is a candidate even when common terms flood
        # the ts_rank_cd page above. Shared BM25 ranks the union afterwards.
        ev_term_sql = """
                    WITH t AS (
                      SELECT q.query FROM unnest(%s::text[]) AS w,
                        LATERAL (SELECT plainto_tsquery('english', w) AS query) q
                      WHERE numnode(q.query) > 0
                    )
                    SELECT r.* FROM t CROSS JOIN LATERAL (
                      SELECT e.cid, e.branch, e.content, e.metadata, e.trust_tier, e.sensitivity, e.access_policy,
                        e.actor, e.source_type, e.document_segment_id, e.retired_at, e.created_at,
                        e.metadata->>'_external_user_id' AS user_id,
                        0::float8 AS score
                      FROM evidence e
                      WHERE e.tenant_id = %s AND e.branch = %s AND e.erased = false AND e.retired_at IS NULL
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
                        AND (
                          e.lexeme @@ t.query
                          OR (e.temporal_lexeme IS NOT NULL AND e.temporal_lexeme @@ t.query)
                        )
                      LIMIT %s
                    ) r
                    """
        as_first_sql = """
                    WITH q AS (SELECT replace(plainto_tsquery('english', %s)::text, ' & ', ' | ')::tsquery AS query)
                    SELECT a.id, a.branch, a.subject, a.predicate, a.object, a.confidence, a.calibration, a.scope, a.status,
                      a.source_evidence_cids, a.trust_tier, a.sensitivity, a.access_policy, a.last_accessed, a.access_count,
                      a.transaction_time,
                      ts_rank_cd(coalesce(a.lexeme, to_tsvector('english', concat_ws(' ', a.subject, a.predicate, a.object))), q.query)::float8 AS score,
                      (
                        ts_rank_cd(coalesce(a.lexeme, to_tsvector('english', concat_ws(' ', a.subject, a.predicate, a.object))), q.query)::float8
                        * a.confidence::float8
                      ) AS weighted_score
                    FROM assertions a, q
                    WHERE a.tenant_id = %s AND a.branch = %s AND a.status IN ('active', 'contested')
                      AND a.trust_tier <= %s AND a.sensitivity <= %s
                      AND coalesce(a.lexeme, to_tsvector('english', concat_ws(' ', a.subject, a.predicate, a.object))) @@ q.query
                    ORDER BY weighted_score DESC, a.id DESC
                    LIMIT %s
                    """
        as_next_sql = """
                    WITH q AS (SELECT replace(plainto_tsquery('english', %s)::text, ' & ', ' | ')::tsquery AS query),
                    ranked AS (
                      SELECT a.id, a.branch, a.subject, a.predicate, a.object, a.confidence, a.calibration, a.scope, a.status,
                        a.source_evidence_cids, a.trust_tier, a.sensitivity, a.access_policy, a.last_accessed, a.access_count,
                        a.transaction_time,
                        ts_rank_cd(coalesce(a.lexeme, to_tsvector('english', concat_ws(' ', a.subject, a.predicate, a.object))), q.query)::float8 AS score,
                        (
                          ts_rank_cd(coalesce(a.lexeme, to_tsvector('english', concat_ws(' ', a.subject, a.predicate, a.object))), q.query)::float8
                          * a.confidence::float8
                        ) AS weighted_score
                      FROM assertions a, q
                      WHERE a.tenant_id = %s AND a.branch = %s AND a.status IN ('active', 'contested')
                        AND a.trust_tier <= %s AND a.sensitivity <= %s
                        AND coalesce(a.lexeme, to_tsvector('english', concat_ws(' ', a.subject, a.predicate, a.object))) @@ q.query
                    )
                    SELECT * FROM ranked
                    WHERE (weighted_score, id) < (%s::float8, %s::uuid)
                    ORDER BY weighted_score DESC, id DESC
                    LIMIT %s
                    """
        hits: list[Hit] = []
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._ensure_evidence_lexeme_schema(cur)
                self._ensure_evidence_temporal_lexeme_schema(cur)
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
                        (
                            db_tenant_id,
                            branch,
                            higher_roles,
                            db_tenant_id,
                            branch,
                            higher_roles,
                        ),
                    )
                    redact_flags = cur.fetchone() or {}
                    redaction_mode = bool(
                        redact_flags.get("has_ev_redact")
                        or redact_flags.get("has_as_redact")
                    )
                # ANY query term matches (as on SQLite and Local): plainto_tsquery
                # alone ANDs the terms and drops rows that miss one word.
                ev_hits: list[Hit] = []
                ev_batch_limit = 2048 if redaction_mode else max(4 * k, 128)
                ev_cursor: tuple[float, bytes] | None = None
                ev_seen: set[str] = set()
                while True:
                    if ev_cursor is None:
                        self._execute_hot_query(
                            cur,
                            ev_first_sql,
                            (
                                query,
                                db_tenant_id,
                                branch,
                                max_trust,
                                max_sensitivity,
                                include_quarantined,
                                ev_batch_limit,
                            ),
                        )
                    else:
                        self._execute_hot_query(
                            cur,
                            ev_next_sql,
                            (
                                query,
                                db_tenant_id,
                                branch,
                                max_trust,
                                max_sensitivity,
                                include_quarantined,
                                ev_cursor[0],
                                ev_cursor[1],
                                ev_batch_limit,
                            ),
                        )
                    ev_rows = cur.fetchall()
                    page_rows = list(ev_rows)
                    # redaction_mode already enumerates every match exhaustively.
                    if ev_cursor is None and not redaction_mode:
                        self._execute_hot_query(
                            cur,
                            ev_term_sql,
                            (
                                # Cap distinct terms so a long query cannot fan out to
                                # terms x M rows per call on the hot path.
                                list(dict.fromkeys(bm25_query_tokens(query)))[:32],
                                db_tenant_id,
                                branch,
                                max_trust,
                                max_sensitivity,
                                include_quarantined,
                                max(k, 64),
                            ),
                        )
                        page_rows.extend(cur.fetchall())
                    for row in page_rows:
                        cid = _bytes_to_cid(row["cid"])
                        if cid in ev_seen:
                            continue
                        ev_seen.add(cid)
                        metadata = dict(row["metadata"] or {})
                        if is_retired_summary_metadata(metadata):
                            continue
                        if not derived_evidence_readable(
                            self,
                            {
                                **dict(row),
                                "cid": cid,
                                "tenant_id": tenant_id,
                                "branch": branch,
                            },
                            tenant_id=tenant_id,
                            branch=branch,
                            filt=filt,
                            policy=self.policy,
                        ):
                            continue
                        decision = may_read_item(
                            item_tenant_id=tenant_id,
                            sensitivity=int(row["sensitivity"]),
                            access_policy=dict(row["access_policy"] or {}),
                            context=filt,
                            policy_max_sensitivity=self.policy.max_sensitivity,
                        )
                        if not decision.allowed:
                            continue
                        text, privacy_metadata = apply_text_redactions(
                            row["content"] or "", dict(row["access_policy"] or {}), decision
                        )
                        time_meta = _candidate_time_metadata(
                            row.get("created_at"),
                            metadata,
                            redacted=decision.redacted,
                            text=text,
                            actor=str(row["actor"] or "user"),
                            source_type=str(row["source_type"] or ""),
                        )
                        post_redact_score = lexical_score(
                            query,
                            append_temporal_anchor_index_text(
                                text, time_meta.get("temporal_anchors") or ()
                            ),
                        )
                        if decision.redacted and post_redact_score <= 0:
                            continue
                        hit_score = (
                            post_redact_score
                            if decision.redacted or (redaction_mode and post_redact_score > 0)
                            else float(row["score"] or 0.0)
                        )
                        hit_metadata = {
                            "source_type": row["source_type"],
                            "actor": row["actor"],
                            "backend": self.adapters.lexical_backend,
                            "reality_class": self._classify_evidence_row_reality(
                                row, metadata
                            ),
                            "privacy": privacy_metadata,
                            **writer_metadata(metadata),
                            **time_meta,
                        }
                        if isinstance(metadata.get("summary"), dict):
                            hit_metadata["summary"] = metadata["summary"]
                        if isinstance(metadata.get("lifecycle"), dict):
                            hit_metadata["lifecycle"] = metadata["lifecycle"]
                        copy_confidence_metadata(metadata, hit_metadata)
                        if isinstance(metadata.get("earned_autonomy"), dict):
                            hit_metadata["earned_autonomy"] = metadata["earned_autonomy"]
                        if "birth_groundedness" in metadata:
                            hit_metadata["birth_groundedness"] = metadata[
                                "birth_groundedness"
                            ]
                        if "document_id" in metadata:
                            hit_metadata["document_id"] = metadata["document_id"]
                        ev_hits.append(
                            Hit(
                                id=cid,
                                kind="evidence",
                                tenant_id=tenant_id,
                                branch=row["branch"],
                                text=text,
                                score=hit_score,
                                channel="postgres_fts",
                                provenance=[cid],
                                trust_tier=row["trust_tier"],
                                sensitivity=row["sensitivity"],
                                metadata=hit_metadata,
                            )
                        )
                    if len(ev_rows) < ev_batch_limit:
                        break
                    if not redaction_mode and len(ev_hits) >= k:
                        break
                    last_row = ev_rows[-1]
                    last_cid = (
                        last_row["cid"].tobytes()
                        if isinstance(last_row["cid"], memoryview)
                        else bytes(last_row["cid"])
                    )
                    ev_cursor = (float(last_row["score"] or 0.0), last_cid)
                    if not redaction_mode:
                        ev_batch_limit = min(max(ev_batch_limit * 4, 32), 2048)
                hits.extend(ev_hits)

                as_hits: list[Hit] = []
                as_batch_limit = 2048 if redaction_mode else k
                as_cursor: tuple[float, str] | None = None
                while True:
                    if as_cursor is None:
                        self._execute_hot_query(
                            cur,
                            as_first_sql,
                            (
                                query,
                                db_tenant_id,
                                branch,
                                max_trust,
                                max_sensitivity,
                                as_batch_limit,
                            ),
                        )
                    else:
                        self._execute_hot_query(
                            cur,
                            as_next_sql,
                            (
                                query,
                                db_tenant_id,
                                branch,
                                max_trust,
                                max_sensitivity,
                                as_cursor[0],
                                as_cursor[1],
                                as_batch_limit,
                            ),
                        )
                    as_rows = cur.fetchall()
                    for row in as_rows:
                        decision = may_read_item(
                            item_tenant_id=tenant_id,
                            sensitivity=int(row["sensitivity"]),
                            access_policy=dict(row["access_policy"] or {}),
                            context=filt,
                            policy_max_sensitivity=self.policy.max_sensitivity,
                            status=str(row["status"]),
                        )
                        if not decision.allowed:
                            continue
                        if not projection_sources_readable(
                            self,
                            _bytes_list_to_cids(row["source_evidence_cids"]),
                            tenant_id=tenant_id,
                            branch=branch,
                            filt=filt,
                            policy=self.policy,
                        ):
                            continue
                        text, privacy_metadata = apply_statement_redactions(
                            subject=str(row["subject"]),
                            predicate=str(row["predicate"]),
                            object_value=str(row["object"]),
                            access_policy=dict(row["access_policy"] or {}),
                            decision=decision,
                        )
                        post_redact_score = lexical_score(query, text)
                        if decision.redacted and post_redact_score <= 0:
                            continue
                        hit_score = (
                            post_redact_score * float(row["confidence"])
                            if decision.redacted or (redaction_mode and post_redact_score > 0)
                            else float(row["weighted_score"] or 0.0)
                        )
                        reality_monitoring = (
                            self._projection_reality_monitoring_from_calibration(
                                dict(row["calibration"] or {})
                            )
                        )
                        as_hits.append(
                            Hit(
                                id=str(row["id"]),
                                kind="assertion",
                                tenant_id=tenant_id,
                                branch=row["branch"],
                                text=text,
                                score=hit_score,
                                channel="postgres_fts",
                                provenance=_bytes_list_to_cids(row["source_evidence_cids"]),
                                trust_tier=row["trust_tier"],
                                sensitivity=row["sensitivity"],
                                metadata={
                                    "status": str(row["status"]),
                                    "confidence": float(row["confidence"]),
                                    "reality_class": reality_monitoring["reality_class"],
                                    "reality_monitoring": reality_monitoring,
                                    **assertion_epistemic_metadata(row.get("scope"), row["calibration"]),
                                    "created_at": iso_utc(row.get("transaction_time")),
                                    "backend": self.adapters.lexical_backend,
                                    "last_accessed": row["last_accessed"].isoformat()
                                    if row["last_accessed"]
                                    else None,
                                    "access_count": row["access_count"],
                                    "privacy": privacy_metadata,
                                },
                            )
                        )
                    if len(as_rows) < as_batch_limit:
                        break
                    if not redaction_mode and len(as_hits) >= k:
                        break
                    last_row = as_rows[-1]
                    as_cursor = (
                        float(last_row["weighted_score"] or 0.0),
                        str(last_row["id"]),
                    )
                    if not redaction_mode:
                        as_batch_limit = min(max(as_batch_limit * 4, 32), 2048)
                hits.extend(as_hits)

                if bool(filt.get("include_synthesized", False)):
                    hits.extend(
                        self._synthesized_lexical_hits(
                            cur,
                            query=query,
                            tenant_id=tenant_id,
                            db_tenant_id=db_tenant_id,
                            branch=branch,
                            max_trust=max_trust,
                            max_sensitivity=max_sensitivity,
                            filt=filt,
                            channel="postgres_fts",
                        )
                    )
        if not hits:
            return self._local_rank(query, k, filt, channel="postgres_lexical_fallback")
        # One ranking function across engines: the shared BM25 that SQLite and
        # Local use, with corpus statistics from the readable, post-redaction
        # candidates only (hidden rows must not shift the order of visible ones).
        bm25_scores = bm25_lexical_scan(
            query, [lexical_index_text_for_hit(hit) for hit in hits]
        )
        scored_hits: list[Hit] = []
        for hit, score in zip(hits, bm25_scores, strict=True):
            if score > 0:
                hit.score = score
                scored_hits.append(hit)
        hits = scored_hits
        if redaction_mode:
            ranked = sorted(hits, key=lambda item: (-item.score, item.id))
        else:
            ranked = sorted(hits, key=lambda item: item.score, reverse=True)
        return self._mark_retrieved_text_as_data(ranked[: max(0, k)])

    def vector_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]:
        tenant_id = str(filt.get("tenant_id") or "")
        if not tenant_id:
            return []
        db_tenant_id = _stable_uuid("tenant", tenant_id)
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
        query_vec = embed_query(self.adapters.embedding, query)
        query_literal = _vector_literal(query_vec)
        hits: list[Hit] = []
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._set_pgvector_hnsw_query_settings(cur, filt)
                space = embedding_space_id(self.adapters.embedding)
                a_space, a_space_args = self._item_space_sql(cur, "assertions")
                self._execute_hot_query(
                    cur,
                    f"""
                    SELECT id, branch, subject, predicate, object, confidence, calibration, scope, status,
                      source_evidence_cids, trust_tier, sensitivity, access_policy, last_accessed, access_count,
                      transaction_time, embedding_partition, 1.0 - (embedding <=> %s::vector) AS score
                    FROM assertions
                    WHERE tenant_id = %s AND branch = %s AND status IN ('active', 'contested')
                      AND trust_tier <= %s AND sensitivity <= %s
                      AND embedding IS NOT NULL
                      AND embedding_partition <> 'none'{a_space}
                    ORDER BY embedding <=> %s::vector
                    LIMIT %s
                    """,
                    (
                        query_literal,
                        db_tenant_id,
                        branch,
                        max_trust,
                        max_sensitivity,
                        *a_space_args,
                        query_literal,
                        k,
                    ),
                )
                for row in cur.fetchall():
                    score = float(row["score"] or 0.0)
                    if score <= 0:
                        continue
                    decision = may_read_item(
                        item_tenant_id=tenant_id,
                        sensitivity=int(row["sensitivity"]),
                        access_policy=dict(row["access_policy"] or {}),
                        context=filt,
                        policy_max_sensitivity=self.policy.max_sensitivity,
                        status=str(row["status"]),
                    )
                    if not decision.allowed:
                        continue
                    if not may_use_stored_embedding(
                        decision=decision,
                        sensitivity=int(row["sensitivity"]),
                        access_policy=dict(row["access_policy"] or {}),
                        embedding_partition=str(row["embedding_partition"] or ""),
                    ):
                        continue
                    if not projection_sources_readable(
                        self,
                        _bytes_list_to_cids(row["source_evidence_cids"]),
                        tenant_id=tenant_id,
                        branch=branch,
                        filt=filt,
                        policy=self.policy,
                    ):
                        continue
                    text, privacy_metadata = apply_statement_redactions(
                        subject=str(row["subject"]),
                        predicate=str(row["predicate"]),
                        object_value=str(row["object"]),
                        access_policy=dict(row["access_policy"] or {}),
                        decision=decision,
                    )
                    reality_monitoring = (
                        self._projection_reality_monitoring_from_calibration(
                            dict(row["calibration"] or {})
                        )
                    )
                    hits.append(
                        Hit(
                            id=str(row["id"]),
                            kind="assertion",
                            tenant_id=tenant_id,
                            branch=row["branch"],
                            text=text,
                            score=score * float(row["confidence"]),
                            channel="postgres_pgvector",
                            provenance=_bytes_list_to_cids(row["source_evidence_cids"]),
                            trust_tier=row["trust_tier"],
                            sensitivity=row["sensitivity"],
                            metadata={
                                "status": str(row["status"]),
                                "confidence": float(row["confidence"]),
                                "reality_class": reality_monitoring["reality_class"],
                                "reality_monitoring": reality_monitoring,
                                **assertion_epistemic_metadata(row.get("scope"), row["calibration"]),
                                "created_at": iso_utc(row.get("transaction_time")),
                                "backend": self.adapters.embedding.name,
                                "embedding_dims": self.adapters.embedding.dims,
                                "last_accessed": row["last_accessed"].isoformat()
                                if row["last_accessed"]
                                else None,
                                "access_count": row["access_count"],
                                "privacy": privacy_metadata,
                            },
                        )
                    )
                self._execute_hot_query(
                    cur,
                    """
                    SELECT cid, branch, content, content_pointer, modality, metadata,
                      trust_tier, sensitivity, access_policy, actor, source_type,
                      document_segment_id, retired_at, created_at, metadata->>'_external_user_id' AS user_id,
                      embedding_partition, 1.0 - (embedding <=> %s::vector) AS score
                    FROM evidence
                    WHERE tenant_id = %s AND branch = %s AND erased = false AND retired_at IS NULL
                      AND trust_tier <= %s AND sensitivity <= %s
                      AND (%s OR NOT (metadata ? 'quarantine_reason'))
                      AND NOT (
                        metadata ? 'summary'
                        AND (
                          lower(coalesce(metadata->'summary'->>'status', '')) IN ('retired', 'superseded', 'stale')
                          OR COALESCE((metadata->'summary') ? 'retired_at', false)
                          OR COALESCE((metadata->'summary') ? 'superseded_by', false)
                        )
                      )
                      AND embedding IS NOT NULL
                      AND embedding_partition <> 'none'
                      AND (NOT (metadata ? 'embedding_space') OR metadata->>'embedding_space' = %s)
                    ORDER BY embedding <=> %s::vector
                    LIMIT %s
                    """,
                    (
                        query_literal,
                        db_tenant_id,
                        branch,
                        max_trust,
                        max_sensitivity,
                        include_quarantined,
                        space,
                        query_literal,
                        k,
                    ),
                )
                evidence_rows = self._with_segment_rows(
                    cur,
                    list(cur.fetchall()),
                    query_literal,
                    db_tenant_id=db_tenant_id,
                    branch=branch,
                    max_trust=max_trust,
                    max_sensitivity=max_sensitivity,
                    include_quarantined=include_quarantined,
                    k=k,
                )
                for row in evidence_rows:
                    text = evidence_hit_text(
                        row["content"], row["content_pointer"], row["modality"], row["metadata"] or {}
                    )
                    score = float(row["score"] or 0.0)
                    segment_score = float(row.get("segment_score") or 0.0)
                    if max(score, segment_score) <= 0:
                        continue
                    cid = _bytes_to_cid(row["cid"])
                    metadata = dict(row["metadata"] or {})
                    if is_retired_summary_metadata(metadata):
                        continue
                    if is_textless_media_without_vector(row["content"], row["modality"], metadata):
                        continue
                    if not derived_evidence_readable(
                        self,
                        {
                            **dict(row),
                            "cid": cid,
                            "tenant_id": tenant_id,
                            "branch": branch,
                        },
                        tenant_id=tenant_id,
                        branch=branch,
                        filt=filt,
                        policy=self.policy,
                    ):
                        continue
                    decision = may_read_item(
                        item_tenant_id=tenant_id,
                        sensitivity=int(row["sensitivity"]),
                        access_policy=dict(row["access_policy"] or {}),
                        context=filt,
                        policy_max_sensitivity=self.policy.max_sensitivity,
                    )
                    if not decision.allowed:
                        continue
                    if not may_use_stored_embedding(
                        decision=decision,
                        sensitivity=int(row["sensitivity"]),
                        access_policy=dict(row["access_policy"] or {}),
                        embedding_partition=str(row["embedding_partition"] or ""),
                    ):
                        continue
                    # Like Local: a segment never ranks a row its reader sees redacted.
                    segment = (
                        dense_segment_metadata(
                            row["segment_index"], row["segment_char_start"], row["segment_char_end"], segment_score
                        )
                        if row.get("segment_index") is not None and segment_score > 0 and not decision.redacted
                        else None
                    )
                    if segment is not None:
                        score = max(score, segment_score)
                    if score <= 0:
                        continue
                    text, privacy_metadata = apply_text_redactions(
                        text, dict(row["access_policy"] or {}), decision
                    )
                    media_embedding = metadata.get("media_embedding")
                    hit_metadata = {
                        "source_type": row["source_type"],
                        "actor": row["actor"],
                        "backend": self.adapters.embedding.name,
                        "embedding_dims": self.adapters.embedding.dims,
                        "stored_embedding": True,
                        "embedding_partition": str(row["embedding_partition"] or ""),
                        "stored_media_embedding": bool(
                            media_embedding and row["modality"] != "text"
                        ),
                        "source_table": "evidence",
                        "modality": row["modality"],
                        "content_pointer": row["content_pointer"],
                        "reality_class": self._classify_evidence_row_reality(
                            row, metadata
                        ),
                        "privacy": privacy_metadata,
                        **writer_metadata(metadata),
                        **_candidate_time_metadata(
                            row.get("created_at"),
                            metadata,
                            redacted=decision.redacted,
                            text=text,
                            actor=str(row["actor"] or "user"),
                            source_type=str(row["source_type"] or ""),
                        ),
                    }
                    if isinstance(media_embedding, dict):
                        hit_metadata["media_embedding"] = media_embedding
                    hit_metadata.update({key: metadata[key] for key in MEDIA_LINEAGE_KEYS if key in metadata})
                    if isinstance(metadata.get("summary"), dict):
                        hit_metadata["summary"] = metadata["summary"]
                    if isinstance(metadata.get("lifecycle"), dict):
                        hit_metadata["lifecycle"] = metadata["lifecycle"]
                    copy_confidence_metadata(metadata, hit_metadata)
                    if isinstance(metadata.get("earned_autonomy"), dict):
                        hit_metadata["earned_autonomy"] = metadata["earned_autonomy"]
                    if "birth_groundedness" in metadata:
                        hit_metadata["birth_groundedness"] = metadata[
                            "birth_groundedness"
                        ]
                    if "document_id" in metadata:
                        hit_metadata["document_id"] = metadata["document_id"]
                    if segment is not None:
                        hit_metadata["dense_segment"] = segment
                    hits.append(
                        Hit(
                            id=cid,
                            kind="evidence",
                            tenant_id=tenant_id,
                            branch=row["branch"],
                            text=text,
                            score=score,
                            channel="postgres_pgvector",
                            provenance=[cid],
                            trust_tier=row["trust_tier"],
                            sensitivity=row["sensitivity"],
                            metadata=hit_metadata,
                        )
                    )
                null_embedding_fallback_limit = _null_embedding_fallback_limit(k)
                null_embedding_fallback_fetch_limit = null_embedding_fallback_limit + 1
                null_embedding_params = (
                    db_tenant_id,
                    branch,
                    max_trust,
                    max_sensitivity,
                    include_quarantined,
                )
                cur.execute(
                    """
                    SELECT cid, branch, content, content_pointer, modality, metadata,
                      trust_tier, sensitivity, access_policy, actor, source_type, embedding_partition,
                      document_segment_id, retired_at, created_at, metadata->>'_external_user_id' AS user_id
                    FROM evidence
                    WHERE tenant_id = %s AND branch = %s AND erased = false AND retired_at IS NULL
                      AND trust_tier <= %s AND sensitivity <= %s
                      AND (%s OR NOT (metadata ? 'quarantine_reason'))
                      AND NOT (
                        metadata ? 'summary'
                        AND (
                          lower(coalesce(metadata->'summary'->>'status', '')) IN ('retired', 'superseded', 'stale')
                          OR COALESCE((metadata->'summary') ? 'retired_at', false)
                          OR COALESCE((metadata->'summary') ? 'superseded_by', false)
                        )
                      )
                      AND embedding IS NULL
                      AND embedding_partition <> 'none'
                    ORDER BY created_at DESC, cid
                    LIMIT %s
                    """,
                    (*null_embedding_params, null_embedding_fallback_fetch_limit),
                )
                null_embedding_rows = cur.fetchall()
                null_embedding_candidates_observed = len(null_embedding_rows)
                null_embedding_fallback_truncated = (
                    null_embedding_candidates_observed > null_embedding_fallback_limit
                )
                if null_embedding_fallback_truncated:
                    logger.warning(
                        "postgres dense fallback capped: tenant=%s branch=%s observed_candidates=%s limit=%s",
                        tenant_id,
                        branch,
                        null_embedding_candidates_observed,
                        null_embedding_fallback_limit,
                    )
                    null_embedding_rows = null_embedding_rows[
                        :null_embedding_fallback_limit
                    ]
                # On-read misses are scored after ONE batched embed (embed_missing).
                pending: list[tuple[Hit, str, str]] = []
                for row in null_embedding_rows:
                    text = evidence_hit_text(
                        row["content"], row["content_pointer"], row["modality"], row["metadata"] or {}
                    )
                    cid = _bytes_to_cid(row["cid"])
                    metadata = dict(row["metadata"] or {})
                    if is_retired_summary_metadata(metadata):
                        continue
                    if is_textless_media_without_vector(row["content"], row["modality"], metadata):
                        continue
                    if not derived_evidence_readable(
                        self,
                        {
                            **dict(row),
                            "cid": cid,
                            "tenant_id": tenant_id,
                            "branch": branch,
                        },
                        tenant_id=tenant_id,
                        branch=branch,
                        filt=filt,
                        policy=self.policy,
                    ):
                        continue
                    decision = may_read_item(
                        item_tenant_id=tenant_id,
                        sensitivity=int(row["sensitivity"]),
                        access_policy=dict(row["access_policy"] or {}),
                        context=filt,
                        policy_max_sensitivity=self.policy.max_sensitivity,
                    )
                    if not decision.allowed:
                        continue
                    text, privacy_metadata = apply_text_redactions(
                        text, dict(row["access_policy"] or {}), decision
                    )
                    if not may_embed_item(
                        sensitivity=int(row["sensitivity"]),
                        access_policy=dict(row["access_policy"] or {}),
                    ):
                        continue
                    if str(
                        row["embedding_partition"] or ""
                    ) == "private" and not may_use_stored_embedding(
                        decision=decision,
                        sensitivity=int(row["sensitivity"]),
                        access_policy=dict(row["access_policy"] or {}),
                        embedding_partition=str(row["embedding_partition"] or ""),
                    ):
                        # Use the redacted projection for dense fallback; never
                        # the raw text loaded from the database.
                        fallback_text = text
                    else:
                        fallback_text = text
                    hit_metadata = {
                        "source_type": row["source_type"],
                        "actor": row["actor"],
                        "backend": self.adapters.embedding.name,
                        "embedding_dims": self.adapters.embedding.dims,
                        "stored_embedding": False,
                        "embedding_partition": str(row["embedding_partition"] or ""),
                        "null_embedding_candidates_observed": null_embedding_candidates_observed,
                        "null_embedding_fallback_limit": null_embedding_fallback_limit,
                        "null_embedding_fallback_truncated": null_embedding_fallback_truncated,
                        **{key: metadata[key] for key in MEDIA_LINEAGE_KEYS if key in metadata},
                        "source_table": "evidence",
                        "reality_class": self._classify_evidence_row_reality(
                            row, metadata
                        ),
                        "privacy": privacy_metadata,
                        **writer_metadata(metadata),
                        **_candidate_time_metadata(
                            row.get("created_at"),
                            metadata,
                            redacted=decision.redacted,
                            text=text,
                            actor=str(row["actor"] or "user"),
                            source_type=str(row["source_type"] or ""),
                        ),
                    }
                    if isinstance(metadata.get("summary"), dict):
                        hit_metadata["summary"] = metadata["summary"]
                    if isinstance(metadata.get("lifecycle"), dict):
                        hit_metadata["lifecycle"] = metadata["lifecycle"]
                    copy_confidence_metadata(metadata, hit_metadata)
                    if isinstance(metadata.get("earned_autonomy"), dict):
                        hit_metadata["earned_autonomy"] = metadata["earned_autonomy"]
                    if "birth_groundedness" in metadata:
                        hit_metadata["birth_groundedness"] = metadata[
                            "birth_groundedness"
                        ]
                    if "document_id" in metadata:
                        hit_metadata["document_id"] = metadata["document_id"]
                    hits.append(
                        Hit(
                            id=cid,
                            kind="evidence",
                            tenant_id=tenant_id,
                            branch=row["branch"],
                            text=text,
                            score=0.0,
                            channel="postgres_dense_fallback",
                            provenance=[cid],
                            trust_tier=row["trust_tier"],
                            sensitivity=row["sensitivity"],
                            metadata=hit_metadata,
                        )
                    )
                    pending.append((hits[-1], fallback_text, str(row["embedding_partition"] or "")))
                if pending:
                    vectors = embed_missing(
                        self.adapters.embedding, [(text, part) for _, text, part in pending]
                    )
                    unscored = set()
                    for (hit, _, _), vec in zip(pending, vectors, strict=True):
                        hit.score = cosine(query_vec, vec) if vec is not None else 0.0
                        if hit.score <= 0:
                            unscored.add(id(hit))
                    hits = [hit for hit in hits if id(hit) not in unscored]
                if bool(filt.get("include_synthesized", False)):
                    hits.extend(
                        self._synthesized_vector_hits(
                            cur,
                            query_vec=query_vec,
                            tenant_id=tenant_id,
                            db_tenant_id=db_tenant_id,
                            branch=branch,
                            max_trust=max_trust,
                            max_sensitivity=max_sensitivity,
                            filt=filt,
                        )
                    )
                bg: dict[str, Any] = {}
                if not is_hashing_embedding_provider(self.adapters.embedding):
                    # The query's background: the smallest-cid readable passages, Local's and SQLite's sample.
                    cur.execute(
                        """
                        SELECT cid, 1.0 - (embedding <=> %s::vector) AS score
                        FROM evidence
                        WHERE tenant_id = %s AND branch = %s AND erased = false AND retired_at IS NULL
                          AND trust_tier <= %s AND sensitivity <= %s
                          AND (%s OR NOT (metadata ? 'quarantine_reason'))
                          AND embedding IS NOT NULL
                          AND embedding_partition <> 'none'
                          AND (NOT (metadata ? 'embedding_space') OR metadata->>'embedding_space' = %s)
                        ORDER BY cid
                        LIMIT %s
                        """,
                        (query_literal, db_tenant_id, branch, max_trust, max_sensitivity,
                         include_quarantined, space, DENSE_BACKGROUND_ROWS),
                    )
                    bg = dense_background(
                        (_bytes_to_cid(row["cid"]), float(row["score"])) for row in cur.fetchall()
                        if row["score"] is not None
                    )
        kept = sorted(hits, key=lambda item: item.score, reverse=True)[:k]
        for hit in kept:
            hit.metadata.update(bg)
        return self._mark_retrieved_text_as_data(kept)

    def _with_segment_rows(
        self,
        cur: Any,
        rows: list[dict[str, Any]],
        query_literal: str,
        *,
        db_tenant_id: Any,
        branch: str,
        max_trust: int,
        max_sensitivity: int,
        include_quarantined: bool,
        k: int,
    ) -> list[dict[str, Any]]:
        """Add each dense evidence row's best segment, plus rows found only through a segment.

        The segment's parent passes the same row filters as the query above; the caller
        applies the same custody checks, so a segment can only rank a row it may rank.
        """
        if not self._table_exists(cur, "evidence_segment_vectors"):
            return rows
        self._execute_hot_query(
            cur,
            """
            SELECT e.cid, e.branch, e.content, e.content_pointer, e.modality, e.metadata,
              e.trust_tier, e.sensitivity, e.access_policy, e.actor, e.source_type,
              e.document_segment_id, e.retired_at, e.created_at, e.metadata->>'_external_user_id' AS user_id,
              e.embedding_partition, 1.0 - (e.embedding <=> %s::vector) AS score,
              s.segment_index, s.char_start AS segment_char_start, s.char_end AS segment_char_end,
              s.segment_score
            FROM (
              SELECT DISTINCT ON (cid) cid, segment_index, char_start, char_end, segment_score
              FROM (
                SELECT cid, segment_index, char_start, char_end,
                  1.0 - (embedding <=> %s::vector) AS segment_score
                FROM evidence_segment_vectors
                WHERE tenant_id = %s AND branch = %s
                ORDER BY embedding <=> %s::vector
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

    def _synthesized_lexical_hits(
        self,
        cur: Any,
        *,
        query: str,
        tenant_id: str,
        db_tenant_id: str,
        branch: str,
        max_trust: int,
        max_sensitivity: int,
        filt: dict[str, Any],
        channel: str,
    ) -> list[Hit]:
        hits: list[Hit] = []
        if self._table_exists(cur, "observations"):
            cur.execute(
                """
                SELECT observation_id, branch, subject, topic, content,
                       source_evidence_cids, standing, salience, contradiction_history,
                       status, trust_tier, sensitivity, access_policy, created_at, updated_at
                FROM observations
                WHERE tenant_id = %s AND branch = %s AND status = 'active'
                  AND trust_tier <= %s AND sensitivity <= %s
                """,
                (db_tenant_id, branch, max_trust, max_sensitivity),
            )
            for row in cur.fetchall():
                status = str(row.get("status") or "active")
                obs_trust = int(row.get("trust_tier") or 0)
                obs_sens = int(row.get("sensitivity") or 0)
                obs_policy = dict(row.get("access_policy") or {})
                obs_cids = list(row.get("source_evidence_cids") or [])
                decision = may_read_item(
                    item_tenant_id=tenant_id,
                    sensitivity=obs_sens,
                    access_policy=obs_policy,
                    context=filt,
                    policy_max_sensitivity=self.policy.max_sensitivity,
                    status=status,
                    erased=False,
                )
                if not decision.allowed:
                    continue
                if not projection_sources_readable(
                    self,
                    obs_cids,
                    tenant_id=tenant_id,
                    branch=branch,
                    filt=filt,
                    policy=self.policy,
                ):
                    continue
                raw_text = str(
                    row.get("content")
                    or f"{row.get('subject', '')} {row.get('topic', '')}".strip()
                )
                text, privacy_metadata = apply_text_redactions(
                    raw_text, obs_policy, decision
                )
                score = lexical_score(query, text)
                if score <= 0:
                    continue
                contradiction_history = row.get("contradiction_history") or []
                if isinstance(contradiction_history, str):
                    contradiction_history = json.loads(contradiction_history)
                hits.append(
                    Hit(
                        id=str(row["observation_id"]),
                        kind="observation",
                        tenant_id=tenant_id,
                        branch=str(row.get("branch") or branch),
                        text=text,
                        score=score,
                        channel=channel,
                        provenance=obs_cids,
                        trust_tier=obs_trust,
                        sensitivity=obs_sens,
                        metadata={
                            "subject": str(row.get("subject") or ""),
                            "topic": str(row.get("topic") or ""),
                            "status": status,
                            "standing": float(row.get("standing") or 0.51),
                            "salience": float(row.get("salience") or 0.5),
                            "memory_type": "observation",
                            "contradiction_history": list(contradiction_history),
                            "created_at": iso_utc(row.get("created_at")),
                            "updated_at": iso_utc(row.get("updated_at")),
                            "embedding_partition": vector_partition_for_item(
                                sensitivity=obs_sens,
                                access_policy=obs_policy,
                                status=status,
                            ),
                            "backend": self.adapters.lexical_backend,
                            "privacy": privacy_metadata,
                        },
                    )
                )
        if self._table_exists(cur, "knowledge_pages"):
            cur.execute(
                """
                SELECT page_id, branch, path, title, content_markdown,
                       source_evidence_cids, tags, version, status,
                       trust_tier, sensitivity, access_policy, created_at, updated_at, user_id
                FROM knowledge_pages
                WHERE tenant_id = %s AND branch = %s AND status = 'active'
                  AND trust_tier <= %s AND sensitivity <= %s
                """,
                (db_tenant_id, branch, max_trust, max_sensitivity),
            )
            for row in cur.fetchall():
                if not page_visible_to(row.get("user_id"), filt.get("user_id")):
                    continue  # another owner's page, as knowledge_page_get reads it
                status = str(row.get("status") or "active")
                kp_trust = int(row.get("trust_tier") or 0)
                kp_sens = int(row.get("sensitivity") or 0)
                kp_policy = dict(row.get("access_policy") or {})
                kp_cids = list(row.get("source_evidence_cids") or [])
                decision = may_read_item(
                    item_tenant_id=tenant_id,
                    sensitivity=kp_sens,
                    access_policy=kp_policy,
                    context=filt,
                    policy_max_sensitivity=self.policy.max_sensitivity,
                    status=status,
                    erased=False,
                )
                if not decision.allowed:
                    continue
                if not projection_sources_readable(
                    self,
                    kp_cids,
                    tenant_id=tenant_id,
                    branch=branch,
                    filt=filt,
                    policy=self.policy,
                ):
                    continue
                title = str(row.get("title") or "")
                body = str(row.get("content_markdown") or "")
                raw_text = (
                    f"{title}\n{body}".strip() if title and body else (title or body)
                )
                text, privacy_metadata = apply_text_redactions(
                    raw_text, kp_policy, decision
                )
                score = lexical_score(query, text)
                if score <= 0:
                    continue
                tags = row.get("tags") or []
                if isinstance(tags, str):
                    tags = json.loads(tags)
                hits.append(
                    Hit(
                        id=str(row["page_id"]),
                        kind="knowledge_page",
                        tenant_id=tenant_id,
                        branch=str(row.get("branch") or branch),
                        text=text,
                        score=score,
                        channel=channel,
                        provenance=kp_cids,
                        trust_tier=kp_trust,
                        sensitivity=kp_sens,
                        metadata={
                            "page_id": str(row["page_id"]),
                            "path": str(row.get("path") or ""),
                            "title": title,
                            "version": int(row.get("version") or 1),
                            "status": status,
                            "memory_type": "knowledge_page",
                            "tags": list(tags),
                            "created_at": iso_utc(row.get("created_at")),
                            "updated_at": iso_utc(row.get("updated_at")),
                            "embedding_partition": vector_partition_for_item(
                                sensitivity=kp_sens,
                                access_policy=kp_policy,
                                status=status,
                            ),
                            "backend": self.adapters.lexical_backend,
                            "privacy": privacy_metadata,
                        },
                    )
                )
        return hits

    def _synthesized_vector_hits(
        self,
        cur: Any,
        *,
        query_vec: list[float],
        tenant_id: str,
        db_tenant_id: str,
        branch: str,
        max_trust: int,
        max_sensitivity: int,
        filt: dict[str, Any],
    ) -> list[Hit]:
        hits: list[Hit] = []
        # On-read misses are scored after ONE batched embed (embed_missing).
        pending: list[tuple[Hit, str, str]] = []
        if self._table_exists(cur, "observations"):
            has_obs_emb = self._column_exists(cur, "observations", "embedding")
            emb_expr = (
                "embedding::text AS embedding_literal"
                if has_obs_emb
                else "NULL AS embedding_literal"
            )
            if self._column_exists(cur, "observations", "embedding_space"):
                emb_expr += ", embedding_space"
            cur.execute(
                f"""
                SELECT observation_id, branch, subject, topic, content,
                       source_evidence_cids, standing, salience, contradiction_history,
                       status, trust_tier, sensitivity, access_policy, created_at, updated_at,
                       {emb_expr}
                FROM observations
                WHERE tenant_id = %s AND branch = %s AND status = 'active'
                  AND trust_tier <= %s AND sensitivity <= %s
                """,
                (db_tenant_id, branch, max_trust, max_sensitivity),
            )
            for row in cur.fetchall():
                status = str(row.get("status") or "active")
                obs_trust = int(row.get("trust_tier") or 0)
                obs_sens = int(row.get("sensitivity") or 0)
                obs_policy = dict(row.get("access_policy") or {})
                obs_cids = list(row.get("source_evidence_cids") or [])
                decision = may_read_item(
                    item_tenant_id=tenant_id,
                    sensitivity=obs_sens,
                    access_policy=obs_policy,
                    context=filt,
                    policy_max_sensitivity=self.policy.max_sensitivity,
                    status=status,
                    erased=False,
                )
                if not decision.allowed:
                    continue
                if not projection_sources_readable(
                    self,
                    obs_cids,
                    tenant_id=tenant_id,
                    branch=branch,
                    filt=filt,
                    policy=self.policy,
                ):
                    continue
                partition = vector_partition_for_item(
                    sensitivity=obs_sens, access_policy=obs_policy, status=status
                )
                if partition == "none":
                    continue
                raw_text = str(
                    row.get("content")
                    or f"{row.get('subject', '')} {row.get('topic', '')}".strip()
                )
                text, privacy_metadata = apply_text_redactions(
                    raw_text, obs_policy, decision
                )
                stored_vec = _vector_from_literal(row.get("embedding_literal"))
                if not stored_vector_in_space(row.get("embedding_space"), embedding_space_id(self.adapters.embedding)):
                    stored_vec = None  # another model's vector space
                used_stored = False
                vec: list[float] | None = None
                if (
                    stored_vec is not None
                    and len(stored_vec) == len(query_vec)
                    and may_use_stored_embedding(
                        decision=decision,
                        sensitivity=obs_sens,
                        access_policy=obs_policy,
                        embedding_partition=partition,
                    )
                ):
                    vec = stored_vec
                    used_stored = True
                deferred = bool(self.adapters.embed_missing_on_read) and may_embed_item(
                    sensitivity=obs_sens, access_policy=obs_policy, status=status
                ) and not used_stored
                if vec is None and not deferred:
                    continue
                score = cosine(query_vec, vec) if vec is not None else 0.0
                if score <= 0 and not deferred:
                    continue
                contradiction_history = row.get("contradiction_history") or []
                if isinstance(contradiction_history, str):
                    contradiction_history = json.loads(contradiction_history)
                hits.append(
                    Hit(
                        id=str(row["observation_id"]),
                        kind="observation",
                        tenant_id=tenant_id,
                        branch=str(row.get("branch") or branch),
                        text=text,
                        score=score,
                        channel=(
                            "postgres_pgvector"
                            if used_stored
                            else "postgres_dense_fallback"
                        ),
                        provenance=obs_cids,
                        trust_tier=obs_trust,
                        sensitivity=obs_sens,
                        metadata={
                            "subject": str(row.get("subject") or ""),
                            "topic": str(row.get("topic") or ""),
                            "status": status,
                            "standing": float(row.get("standing") or 0.51),
                            "salience": float(row.get("salience") or 0.5),
                            "memory_type": "observation",
                            "contradiction_history": list(contradiction_history),
                            "created_at": iso_utc(row.get("created_at")),
                            "updated_at": iso_utc(row.get("updated_at")),
                            "embedding_partition": partition,
                            "stored_embedding": used_stored,
                            "backend": self.adapters.embedding.name,
                            "embedding_dims": self.adapters.embedding.dims,
                            "privacy": privacy_metadata,
                        },
                    )
                )
                if deferred:
                    pending.append((hits[-1], text, partition))
        if self._table_exists(cur, "knowledge_pages"):
            has_kp_emb = self._column_exists(cur, "knowledge_pages", "embedding")
            emb_expr = (
                "embedding::text AS embedding_literal"
                if has_kp_emb
                else "NULL AS embedding_literal"
            )
            cur.execute(
                f"""
                SELECT page_id, branch, path, title, content_markdown,
                       source_evidence_cids, tags, version, status,
                       trust_tier, sensitivity, access_policy, maintenance,
                       created_at, updated_at, user_id, {emb_expr}
                FROM knowledge_pages
                WHERE tenant_id = %s AND branch = %s AND status = 'active'
                  AND trust_tier <= %s AND sensitivity <= %s
                """,
                (db_tenant_id, branch, max_trust, max_sensitivity),
            )
            for row in cur.fetchall():
                if not page_visible_to(row.get("user_id"), filt.get("user_id")):
                    continue  # another owner's page, as knowledge_page_get reads it
                status = str(row.get("status") or "active")
                kp_trust = int(row.get("trust_tier") or 0)
                kp_sens = int(row.get("sensitivity") or 0)
                kp_policy = dict(row.get("access_policy") or {})
                kp_cids = list(row.get("source_evidence_cids") or [])
                decision = may_read_item(
                    item_tenant_id=tenant_id,
                    sensitivity=kp_sens,
                    access_policy=kp_policy,
                    context=filt,
                    policy_max_sensitivity=self.policy.max_sensitivity,
                    status=status,
                    erased=False,
                )
                if not decision.allowed:
                    continue
                if not projection_sources_readable(
                    self,
                    kp_cids,
                    tenant_id=tenant_id,
                    branch=branch,
                    filt=filt,
                    policy=self.policy,
                ):
                    continue
                partition = vector_partition_for_item(
                    sensitivity=kp_sens, access_policy=kp_policy, status=status
                )
                if partition == "none":
                    continue
                title = str(row.get("title") or "")
                body = str(row.get("content_markdown") or "")
                raw_text = (
                    f"{title}\n{body}".strip() if title and body else (title or body)
                )
                text, privacy_metadata = apply_text_redactions(
                    raw_text, kp_policy, decision
                )
                stored_vec = _vector_from_literal(row.get("embedding_literal"))
                maint = row.get("maintenance") or {}
                if isinstance(maint, str):
                    maint = json.loads(maint)
                if stored_vec is None:
                    if isinstance(maint, dict) and isinstance(maint.get("embedding"), list):
                        try:
                            stored_vec = [float(v) for v in maint["embedding"]]
                        except (TypeError, ValueError):
                            stored_vec = None
                if isinstance(maint, dict) and not stored_vector_in_space(
                    maint.get("embedding_space"), embedding_space_id(self.adapters.embedding)
                ):
                    stored_vec = None  # another model's vector space
                used_stored = False
                vec = None
                if (
                    stored_vec is not None
                    and len(stored_vec) == len(query_vec)
                    and may_use_stored_embedding(
                        decision=decision,
                        sensitivity=kp_sens,
                        access_policy=kp_policy,
                        embedding_partition=partition,
                    )
                ):
                    vec = stored_vec
                    used_stored = True
                deferred = bool(self.adapters.embed_missing_on_read) and may_embed_item(
                    sensitivity=kp_sens, access_policy=kp_policy, status=status
                ) and not used_stored
                if vec is None and not deferred:
                    continue
                score = cosine(query_vec, vec) if vec is not None else 0.0
                if score <= 0 and not deferred:
                    continue
                tags = row.get("tags") or []
                if isinstance(tags, str):
                    tags = json.loads(tags)
                hits.append(
                    Hit(
                        id=str(row["page_id"]),
                        kind="knowledge_page",
                        tenant_id=tenant_id,
                        branch=str(row.get("branch") or branch),
                        text=text,
                        score=score,
                        channel=(
                            "postgres_pgvector"
                            if used_stored
                            else "postgres_dense_fallback"
                        ),
                        provenance=kp_cids,
                        trust_tier=kp_trust,
                        sensitivity=kp_sens,
                        metadata={
                            "page_id": str(row["page_id"]),
                            "path": str(row.get("path") or ""),
                            "title": title,
                            "version": int(row.get("version") or 1),
                            "status": status,
                            "memory_type": "knowledge_page",
                            "tags": list(tags),
                            "created_at": iso_utc(row.get("created_at")),
                            "updated_at": iso_utc(row.get("updated_at")),
                            "embedding_partition": partition,
                            "stored_embedding": used_stored,
                            "backend": self.adapters.embedding.name,
                            "embedding_dims": self.adapters.embedding.dims,
                            "privacy": privacy_metadata,
                        },
                    )
                )
                if deferred:
                    pending.append((hits[-1], text, partition))
        if pending:
            vectors = embed_missing(self.adapters.embedding, [(text, part) for _, text, part in pending])
            unscored = set()
            for (hit, _, _), vec in zip(pending, vectors, strict=True):
                hit.score = cosine(query_vec, vec) if vec is not None else 0.0
                if hit.score <= 0:
                    unscored.add(id(hit))
            hits = [hit for hit in hits if id(hit) not in unscored]
        return hits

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
        graph_filter = dict(filt or {})
        tenant_id = str(tenant_id or graph_filter.get("tenant_id") or "")
        if not seed_set or not tenant_id:
            return []

        def matches_seed(node: str) -> bool:
            node_lower = node.lower()
            return node_lower in seed_set or bool(set(tokenize(node_lower)) & seed_set)

        branch = str(branch or graph_filter.get("branch") or "main")
        moment = as_of or utc_now()
        moment = moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)
        graph_filter.setdefault("tenant_id", tenant_id)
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        if self.adapters.graph_retriever is not None:
            hits = self.adapters.graph_retriever.search(
                seeds,
                tenant_id=tenant_id,
                branch=branch,
                k=k,
                as_of=moment,
                filt=graph_filter,
            )
            hits = validate_adapter_hit_scope(
                hits,
                tenant_id=tenant_id,
                branch=branch,
                k=k,
                adapter_name="graph",
            )
            hits = self._filter_graph_adapter_hits(
                hits,
                db_tenant_id=db_tenant_id,
                branch=branch,
                include_quarantined=include_quarantined,
                max_trust=max_trust,
                max_sensitivity=max_sensitivity,
                access_context=graph_filter,
            )
            return self._mark_retrieved_text_as_data(hits)
        if use_cache:
            cached_hits = self._read_graph_ppr_cache(
                seed_set=seed_set,
                k=k,
                db_tenant_id=db_tenant_id,
                tenant_id=tenant_id,
                branch=branch,
                moment=moment,
                as_of=as_of,
                include_quarantined=include_quarantined,
                max_trust=max_trust,
                max_sensitivity=max_sensitivity,
                access_context=graph_filter,
            )
            if cached_hits is not None:
                return self._mark_retrieved_text_as_data(cached_hits)
        adjacency: dict[str, set[str]] = defaultdict(set)
        relation_by_pair: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    f"""
                    SELECT *
                    FROM relations
                    WHERE tenant_id = %s AND branch = %s
                      AND valid_from <= %s AND (valid_to IS NULL OR valid_to > %s)
                    ORDER BY {self._relation_insertion_order(cur)}
                    """,
                    (db_tenant_id, branch, moment, moment),
                )
                # Insertion order, as Local and SQLite iterate: equal PPR scores tie-break on it, not on heap layout.
                relation_rows = [dict(row) for row in cur.fetchall()]
                relation_source_cids: set[bytes] = set()
                for row in relation_rows:
                    for cid_value in row.get("source_evidence_cids") or []:
                        raw = (
                            cid_value.tobytes()
                            if isinstance(cid_value, memoryview)
                            else cid_value
                        )
                        if raw:
                            relation_source_cids.add(bytes(raw))
                evidence_by_cid: dict[str, dict[str, Any]] = {}
                if relation_source_cids:
                    cur.execute(
                        """
                        SELECT cid, metadata, trust_tier, sensitivity, access_policy, erased, actor, source_type,
                          document_segment_id, retired_at, metadata->>'_external_user_id' AS user_id
                        FROM evidence
                        WHERE tenant_id = %s AND branch = %s AND cid = ANY(%s::bytea[])
                        """,
                        (db_tenant_id, branch, list(relation_source_cids)),
                    )
                    evidence_by_cid = {
                        _bytes_to_cid(row["cid"]): dict(row) for row in cur.fetchall()
                    }
                for row in relation_rows:
                    security = self._relation_hit_security_from_rows(
                        row,
                        evidence_by_cid,
                        include_quarantined=include_quarantined,
                        max_trust=max_trust,
                        max_sensitivity=max_sensitivity,
                        access_context=graph_filter,
                    )
                    if security is None:
                        continue
                    relation_policy = dict(row.get("access_policy") or {})
                    relation_decision = may_read_item(
                        item_tenant_id=tenant_id,
                        sensitivity=int(security["sensitivity"]),
                        access_policy=relation_policy,
                        context=graph_filter,
                        policy_max_sensitivity=self.policy.max_sensitivity,
                        status="active",
                    )
                    if not relation_decision.allowed:
                        continue
                    source = row["source"].lower()
                    target = row["target"].lower()
                    adjacency[source].add(target)
                    adjacency[target].add(source)
                    row["hit_security"] = security
                    row["hit_access_decision"] = relation_decision
                    row["hit_access_policy"] = relation_policy
                    # Every row of a pair, as the local engine keeps them: distinct
                    # predicates and restatements on one pair are all graph facts.
                    relation_by_pair[(source, target)].append(row)
                    if source != target:
                        relation_by_pair[(target, source)].append(row)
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

        def cannot_fold(rel: dict[str, Any]) -> bool:
            # Cheap pre-check once full: only a copy of an emitted triple can still change hits.
            return len(hits) >= k and (
                str(rel["branch"]), *(str(rel[f]).casefold() for f in ("source", "predicate", "target"))
            ) not in folded_triples

        seen_relation_ids: set[str] = set()
        for rel in {
            str(row["id"]): row for rows in relation_by_pair.values() for row in rows
        }.values():
            if not (
                matches_seed(str(rel["source"])) and matches_seed(str(rel["target"]))
            ) or cannot_fold(rel):
                continue
            relation_id = str(rel["id"])
            security = rel["hit_security"]
            relation_policy = dict(rel.get("hit_access_policy") or {})
            relation_decision = rel["hit_access_decision"]
            text, privacy_metadata = apply_relation_redactions(
                source=str(rel["source"]),
                predicate=str(rel["predicate"]),
                target=str(rel["target"]),
                access_policy=relation_policy,
                decision=relation_decision,
            )
            relation_fields = privacy_metadata.get("redacted_record")
            if not isinstance(relation_fields, dict):
                relation_fields = {
                    "source": str(rel["source"]),
                    "predicate": str(rel["predicate"]),
                    "target": str(rel["target"]),
                }
            seen_relation_ids.add(relation_id)
            emit(
                Hit(
                    id=relation_id,
                    kind="relation",
                    tenant_id=tenant_id,
                    branch=rel["branch"],
                    text=text,
                    score=float(rel["confidence"]),
                    channel="postgres_graph_ppr",
                    provenance=_bytes_list_to_cids(rel["source_evidence_cids"]),
                    trust_tier=security["trust_tier"],
                    sensitivity=security["sensitivity"],
                    metadata={
                        "source": relation_fields["source"],
                        "predicate": relation_fields["predicate"],
                        "target": relation_fields["target"],
                        "confidence": float(rel["confidence"]),
                        "created_at": iso_utc(rel.get("valid_from")),
                        "source_evidence_cids": _bytes_list_to_cids(
                            rel["source_evidence_cids"]
                        ),
                        "backend": self.adapters.graph_backend,
                        "reality_class": security["reality_class"],
                        "source_evidence_status": security["source_evidence_status"],
                        "source_evidence_security": security[
                            "source_evidence_security"
                        ],
                        "direct_seed_relation": True,
                        "privacy": privacy_metadata,
                    },
                ),
                relation_policy,
            )
        if len(hits) >= k:
            return self._mark_retrieved_text_as_data(hits)
        for seed in seed_set:
            adjacency.setdefault(seed, [])
        ranks = ppr_power_iteration(adjacency, matches_seed)
        # node -> relation rows, built once: the node's edges to a seed (the fact
        # asked about), else the first edge that mentions it.
        relation_by_node: dict[str, list[dict[str, Any]]] = {}
        for (pair_node, other), rows in relation_by_pair.items():
            if matches_seed(other):
                relation_by_node.setdefault(pair_node, []).extend(rows)
        for pair, rows in relation_by_pair.items():
            for pair_node in pair:
                if pair_node not in relation_by_node:
                    relation_by_node[pair_node] = list(rows)
        for score, rel in (
            (score, rel)
            for node, score in sorted(
                ranks.items(), key=lambda item: item[1], reverse=True
            )
            if not matches_seed(node) and score > 0
            for rel in relation_by_node.get(node, ())
        ):
            relation_id = str(rel["id"])
            if relation_id in seen_relation_ids or cannot_fold(rel):
                continue
            security = rel["hit_security"]
            relation_policy = dict(rel.get("hit_access_policy") or {})
            relation_decision = rel["hit_access_decision"]
            text, privacy_metadata = apply_relation_redactions(
                source=str(rel["source"]),
                predicate=str(rel["predicate"]),
                target=str(rel["target"]),
                access_policy=relation_policy,
                decision=relation_decision,
            )
            relation_fields = privacy_metadata.get("redacted_record")
            if not isinstance(relation_fields, dict):
                relation_fields = {
                    "source": str(rel["source"]),
                    "predicate": str(rel["predicate"]),
                    "target": str(rel["target"]),
                }
            seen_relation_ids.add(relation_id)
            emit(
                Hit(
                    id=relation_id,
                    kind="relation",
                    tenant_id=tenant_id,
                    branch=rel["branch"],
                    text=text,
                    score=float(score) * float(rel["confidence"]),
                    channel="postgres_graph_ppr",
                    provenance=_bytes_list_to_cids(rel["source_evidence_cids"]),
                    trust_tier=security["trust_tier"],
                    sensitivity=security["sensitivity"],
                    metadata={
                        "source": relation_fields["source"],
                        "predicate": relation_fields["predicate"],
                        "target": relation_fields["target"],
                        "confidence": float(rel["confidence"]),
                        "created_at": iso_utc(rel.get("valid_from")),
                        "source_evidence_cids": _bytes_list_to_cids(
                            rel["source_evidence_cids"]
                        ),
                        "backend": self.adapters.graph_backend,
                        "reality_class": security["reality_class"],
                        "source_evidence_status": security["source_evidence_status"],
                        "source_evidence_security": security[
                            "source_evidence_security"
                        ],
                        "privacy": privacy_metadata,
                    },
                ),
                relation_policy,
            )
        return self._mark_retrieved_text_as_data(hits)

    def refresh_graph_ppr_cache(
        self,
        seeds: list[str],
        k: int,
        as_of: datetime | None = None,
        tenant_id: str | None = None,
        branch: str = "main",
    ) -> dict[str, Any]:
        seed_set = {seed.lower() for seed in seeds}
        if not seed_set or not tenant_id:
            return {
                "refreshed": False,
                "reason": "missing_seed_or_tenant",
                "hit_count": 0,
            }
        tenant_id = str(tenant_id)
        branch = str(branch or "main")
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        moment = as_of or utc_now()
        moment = moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)
        self.ensure_tenant_and_branch(tenant_id, branch)
        hits = self.graph_ppr(
            seeds, k, as_of=as_of, tenant_id=tenant_id, branch=branch, use_cache=False
        )
        relation_fingerprint = self._graph_ppr_relation_fingerprint(
            db_tenant_id, branch, moment
        )
        seed_hash = _graph_ppr_seed_hash(seed_set)
        as_of_key = _graph_ppr_as_of_key(as_of, moment)
        with self.connect() as conn:
            with conn.cursor() as cur:
                self._ensure_graph_ppr_cache_schema(cur)
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    """
                    INSERT INTO graph_ppr_cache (
                      tenant_id, branch, seed_hash, as_of_key, as_of,
                      relation_fingerprint, cache_depth, hits, refreshed_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
                    ON CONFLICT (tenant_id, branch, seed_hash, as_of_key)
                    DO UPDATE SET
                      as_of = EXCLUDED.as_of,
                      relation_fingerprint = EXCLUDED.relation_fingerprint,
                      cache_depth = EXCLUDED.cache_depth,
                      hits = EXCLUDED.hits,
                      refreshed_at = now()
                    """,
                    (
                        db_tenant_id,
                        branch,
                        seed_hash,
                        as_of_key,
                        moment if as_of is not None else None,
                        relation_fingerprint,
                        k,
                        self._jsonb([hit.to_dict() for hit in hits]),
                    ),
                )
        return {
            "refreshed": True,
            "hit_count": len(hits),
            "seed_hash": seed_hash,
            "as_of_key": as_of_key,
            "relation_fingerprint": relation_fingerprint,
        }

    def _read_graph_ppr_cache(
        self,
        *,
        seed_set: set[str],
        k: int,
        db_tenant_id: str,
        tenant_id: str,
        branch: str,
        moment: datetime,
        as_of: datetime | None,
        include_quarantined: bool,
        max_trust: int,
        max_sensitivity: int,
        access_context: dict[str, Any] | None = None,
    ) -> list[Hit] | None:
        cache_context = dict(access_context or {})
        role = str(
            cache_context.get("role") or cache_context.get("mnemosyne_role") or "reader"
        ).lower()
        extra_context = set(cache_context) - {
            "tenant_id",
            "tenant",
            "branch",
            "role",
            "mnemosyne_role",
        }
        default_reader_sensitivity = effective_max_sensitivity(
            {"role": "reader"}, self.policy.max_sensitivity
        )
        if (
            include_quarantined
            or max_trust != int(self.policy.max_trust_tier)
            or max_sensitivity != default_reader_sensitivity
            or role != "reader"
            or extra_context
        ):
            return None
        seed_hash = _graph_ppr_seed_hash(seed_set)
        as_of_key = _graph_ppr_as_of_key(as_of, moment)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                # reads only need the table to exist; refresh keeps the full DDL
                if not self._column_exists(cur, "graph_ppr_cache", "cache_depth"):
                    self._ensure_graph_ppr_cache_schema(cur)
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    """
                    SELECT relation_fingerprint, cache_depth, hits
                    FROM graph_ppr_cache
                    WHERE tenant_id = %s AND branch = %s AND seed_hash = %s AND as_of_key = %s
                    """,
                    (db_tenant_id, branch, seed_hash, as_of_key),
                )
                row = cur.fetchone()
        # the fingerprint reads every relation of the tenant: only on a cache row
        if row is None or row["relation_fingerprint"] != self._graph_ppr_relation_fingerprint(
            db_tenant_id, branch, moment
        ):
            return None
        if int(row["cache_depth"] or 0) < k or len(row["hits"] or []) < k:
            return None
        hits: list[Hit] = []
        for item in list(row["hits"] or [])[:k]:
            data = dict(item)
            data["tenant_id"] = tenant_id
            data["branch"] = branch
            hits.append(Hit(**data))
        return hits

    def _graph_ppr_relation_fingerprint(
        self, db_tenant_id: str, branch: str, moment: datetime
    ) -> str:
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    """
                    SELECT id, source, predicate, target, confidence, weight,
                           valid_from, valid_to, source_evidence_cids, access_policy
                    FROM relations
                    WHERE tenant_id = %s AND branch = %s
                      AND valid_from <= %s AND (valid_to IS NULL OR valid_to > %s)
                    ORDER BY id
                    """,
                    (db_tenant_id, branch, moment, moment),
                )
                rows = cur.fetchall()
                source_cid_bytes: set[bytes] = set()
                for row in rows:
                    for cid_value in row.get("source_evidence_cids") or []:
                        raw = (
                            cid_value.tobytes()
                            if isinstance(cid_value, memoryview)
                            else cid_value
                        )
                        if raw:
                            source_cid_bytes.add(bytes(raw))
                evidence_by_cid: dict[str, dict[str, Any]] = {}
                if source_cid_bytes:
                    cur.execute(
                        """
                        SELECT cid, trust_tier, sensitivity, metadata, erased, source_type, actor, access_policy,
                          document_segment_id, retired_at, metadata->>'_external_user_id' AS user_id
                        FROM evidence
                        WHERE tenant_id = %s AND branch = %s AND cid = ANY(%s::bytea[])
                        ORDER BY cid
                        """,
                        (db_tenant_id, branch, sorted(source_cid_bytes)),
                    )
                    evidence_by_cid = {
                        _bytes_to_cid(row["cid"]): dict(row) for row in cur.fetchall()
                    }
        payload = [
            {
                "id": str(row["id"]),
                "source": row["source"],
                "predicate": row["predicate"],
                "target": row["target"],
                "confidence": float(row["confidence"]),
                "weight": float(row["weight"]),
                "valid_from": dt_to_json(row["valid_from"]),
                "valid_to": dt_to_json(row["valid_to"]),
                "source_evidence_cids": _bytes_list_to_cids(
                    row["source_evidence_cids"]
                ),
                "access_policy": dict(row.get("access_policy") or {}),
                "source_evidence_custody": [
                    {
                        "cid": cid,
                        "present": cid in evidence_by_cid,
                        "trust_tier": int(evidence_by_cid[cid].get("trust_tier") or 0)
                        if cid in evidence_by_cid
                        else None,
                        "sensitivity": int(evidence_by_cid[cid].get("sensitivity") or 0)
                        if cid in evidence_by_cid
                        else None,
                        "metadata": dict(evidence_by_cid[cid].get("metadata") or {})
                        if cid in evidence_by_cid
                        else None,
                        "erased": bool(evidence_by_cid[cid].get("erased"))
                        if cid in evidence_by_cid
                        else None,
                        "retired_at": iso_utc(evidence_by_cid[cid].get("retired_at"))
                        if cid in evidence_by_cid
                        else None,
                        "document_segment_id": evidence_by_cid[cid].get(
                            "document_segment_id"
                        )
                        if cid in evidence_by_cid
                        else None,
                        "user_id": evidence_by_cid[cid].get("user_id")
                        if cid in evidence_by_cid
                        else None,
                        "source_type": str(
                            evidence_by_cid[cid].get("source_type") or ""
                        )
                        if cid in evidence_by_cid
                        else None,
                        "actor": str(evidence_by_cid[cid].get("actor") or "")
                        if cid in evidence_by_cid
                        else None,
                        "access_policy": dict(
                            evidence_by_cid[cid].get("access_policy") or {}
                        )
                        if cid in evidence_by_cid
                        else None,
                    }
                    for cid in _bytes_list_to_cids(row["source_evidence_cids"])
                ],
            }
            for row in rows
        ]
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        return sha256(encoded).hexdigest()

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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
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
                self._set_tenant(cur, db_tenant_id)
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

    def main_evidence(self, tenant_id: str) -> list[Evidence]:
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    """
                    SELECT e.*, t.name AS tenant_name
                    FROM evidence e
                    JOIN tenants t ON t.id = e.tenant_id
                    WHERE e.tenant_id = %s AND e.branch = 'main' AND e.erased = false AND e.retired_at IS NULL
                    ORDER BY e.created_at, e.cid
                    """,
                    (db_tenant_id,),
                )
                return [
                    _row_to_evidence(row, _bytes_to_cid(row["cid"]))
                    for row in cur.fetchall()
                ]

    def set_calibration(self, calibration: CalibrationSet) -> None:
        db_tenant_id = _stable_uuid("tenant", calibration.tenant_id)
        self.ensure_tenant_and_branch(calibration.tenant_id, "main")
        with self.connect() as conn:
            with conn.cursor() as cur:
                self._set_tenant(cur, db_tenant_id)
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
        with self._calibration_cache_lock:
            self._calibration_cache[
                (calibration.tenant_id, calibration.memory_type)
            ] = copy.deepcopy(calibration)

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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        self.ensure_tenant_and_branch(tenant_id, "main")
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._ensure_entity_registry_schema(cur)
                self._set_tenant(cur, db_tenant_id)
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
        cache_key = (tenant_id, memory_type)
        with self._calibration_cache_lock:
            cached = self._calibration_cache.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)

        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    """
                    SELECT memory_type, scores, target_coverage
                    FROM conformal_calibration
                    WHERE tenant_id = %s AND memory_type = %s
                    """,
                    (db_tenant_id, memory_type),
                )
                row = cur.fetchone()
        if not row:
            return None
        calibration = CalibrationSet(
            tenant_id=tenant_id,
            memory_type=str(row["memory_type"]),
            scores=[float(score) for score in row["scores"]],
            target_coverage=float(row["target_coverage"]),
        )
        with self._calibration_cache_lock:
            self._calibration_cache[cache_key] = copy.deepcopy(calibration)
        return calibration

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
        self.ensure_tenant_and_branch(tid, "main")
        with self.connect() as conn:
            with conn.cursor() as cur:
                self._ensure_isotonic_calibrators_schema(cur)
                self._set_tenant(cur, db_tenant_id)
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
        with self._isotonic_cache_lock:
            self._isotonic_cache[(tid, mt)] = copy.deepcopy(calibrator)

    def _isotonic_for(
        self, tenant_id: str, memory_type: str = "fact"
    ) -> IsotonicCalibrator | None:
        tid = str(tenant_id)
        mt = str(memory_type or "fact")
        cache_key = (tid, mt)
        with self._isotonic_cache_lock:
            cached = self._isotonic_cache.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)

        db_tenant_id = _stable_uuid("tenant", tid)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                if not self._table_exists(cur, "isotonic_calibrators"):
                    return None
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    """
                    SELECT knots_x, knots_y
                    FROM isotonic_calibrators
                    WHERE tenant_id = %s AND memory_type = %s
                    """,
                    (db_tenant_id, mt),
                )
                row = cur.fetchone()
        if not row:
            return None
        calibrator = IsotonicCalibrator(
            knots_x=tuple(float(x) for x in row["knots_x"]),
            knots_y=tuple(float(y) for y in row["knots_y"]),
        )
        with self._isotonic_cache_lock:
            self._isotonic_cache[cache_key] = copy.deepcopy(calibrator)
        return calibrator

    def _record_retrieval_access(self, hits: list[Hit]) -> dict[str, int]:
        ids_by_scope: dict[tuple[str, str], list[UUID]] = defaultdict(list)
        evidence_by_scope: dict[tuple[str, str], set[bytes]] = defaultdict(set)
        for hit in hits:
            if hit.kind == "working":
                continue
            if hit.kind == "evidence" and hit.id:
                cid_bytes = _cid_bytes_or_none(hit.id)
                if cid_bytes is not None:
                    evidence_by_scope[(hit.tenant_id, hit.branch)].add(cid_bytes)
            for cid in hit.provenance:
                cid_bytes = _cid_bytes_or_none(str(cid)) if cid else None
                if cid_bytes is not None:
                    evidence_by_scope[(hit.tenant_id, hit.branch)].add(cid_bytes)
            if hit.kind == "assertion":
                assertion_id = _uuid_or_none(hit.id)
                if assertion_id:
                    ids_by_scope[(hit.tenant_id, hit.branch)].append(assertion_id)
        if not ids_by_scope and not evidence_by_scope:
            return {"assertions": 0, "evidence": 0}
        touched_assertions = 0
        touched_evidence = 0
        with self.connect() as conn:
            with conn.cursor() as cur:
                for (tenant_id, branch), assertion_ids in ids_by_scope.items():
                    db_tenant_id = _stable_uuid("tenant", tenant_id)
                    self._set_tenant(cur, db_tenant_id)
                    cur.execute(
                        """
                        UPDATE assertions
                        SET last_accessed = now(), access_count = access_count + 1
                        WHERE tenant_id = %s AND branch = %s AND id = ANY(%s::uuid[])
                        """,
                        (db_tenant_id, branch, [str(item) for item in assertion_ids]),
                    )
                    touched_assertions += max(cur.rowcount or 0, 0)
                for (tenant_id, branch), evidence_cids in evidence_by_scope.items():
                    if not evidence_cids:
                        continue
                    db_tenant_id = _stable_uuid("tenant", tenant_id)
                    self._set_tenant(cur, db_tenant_id)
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
                        WHERE tenant_id = %s AND branch = %s AND cid = ANY(%s::bytea[])
                        """,
                        (utc_now().isoformat(), db_tenant_id, branch, list(evidence_cids)),
                    )
                    touched_evidence += max(cur.rowcount or 0, 0)
        return {"assertions": touched_assertions, "evidence": touched_evidence}

    @classmethod
    def _classify_evidence_row_reality(
        cls, row: dict[str, Any], metadata: dict[str, Any]
    ) -> str:
        explicit = cls._normalise_reality_class(metadata.get("reality_class"))
        source_type = str(row.get("source_type") or "").lower()
        actor = str(row.get("actor") or "").lower()
        trust_tier = int(row.get("trust_tier") or 0)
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
        elif actor == "external" or trust_tier >= int(TrustTier.LOW):
            base_class = "externally_suggested"
        else:
            base_class = "grounded"
        if explicit == "grounded" and base_class != "grounded":
            return "unknown"
        return explicit or base_class

    @staticmethod
    def _hit_source_evidence_cids(hit: Hit) -> list[str]:
        raw = hit.metadata.get("source_evidence_cids")
        if isinstance(raw, list | tuple):
            return [str(cid) for cid in raw if str(cid)]
        if isinstance(raw, str) and raw:
            return [raw]
        return [str(cid) for cid in hit.provenance if str(cid)]

    def _filter_graph_adapter_hits(
        self,
        hits: list[Hit],
        *,
        db_tenant_id: str,
        branch: str,
        include_quarantined: bool,
        max_trust: int,
        max_sensitivity: int,
        access_context: dict[str, Any] | None,
    ) -> list[Hit]:
        relation_source_cids: set[str] = set()
        source_cids_by_hit: dict[str, list[str]] = {}
        for hit in hits:
            if hit.kind != "relation":
                continue
            source_cids = self._hit_source_evidence_cids(hit)
            source_cids_by_hit[hit.id] = source_cids
            relation_source_cids.update(source_cids)

        evidence_by_cid: dict[str, dict[str, Any]] = {}
        if relation_source_cids:
            source_cid_bytes = [
                cid_bytes
                for cid in sorted(relation_source_cids)
                if (cid_bytes := _cid_bytes_or_none(cid)) is not None
            ]
            try:
                with self.connect() as conn:
                    with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                        self._set_tenant(cur, db_tenant_id)
                        cur.execute(
                            """
                            SELECT cid, trust_tier, sensitivity, access_policy, metadata, erased, source_type, actor,
                          document_segment_id, retired_at, metadata->>'_external_user_id' AS user_id
                            FROM evidence
                            WHERE tenant_id = %s AND branch = %s AND cid = ANY(%s::bytea[])
                            """,
                            (db_tenant_id, branch, source_cid_bytes),
                        )
                        evidence_by_cid = {
                            _bytes_to_cid(row["cid"]): dict(row)
                            for row in cur.fetchall()
                        }
            except PostgresUnavailableError:
                evidence_by_cid = {}
            except self._psycopg.Error:
                evidence_by_cid = {}

        filtered: list[Hit] = []
        for hit in hits:
            if hit.kind != "relation":
                continue
            source_cids = source_cids_by_hit.get(hit.id, [])
            source_cid_bytes = [
                cid_bytes
                for cid in source_cids
                if (cid_bytes := _cid_bytes_or_none(cid)) is not None
            ]
            security = self._relation_hit_security_from_rows(
                {"source_evidence_cids": source_cid_bytes},
                evidence_by_cid,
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

    def _relation_hit_security_from_rows(
        self,
        relation: dict[str, Any],
        evidence_by_cid: dict[str, dict[str, Any]],
        *,
        include_quarantined: bool,
        max_trust: int,
        max_sensitivity: int,
        access_context: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        source_cids = _bytes_list_to_cids(relation.get("source_evidence_cids"))
        if not source_cids:
            return None

        source_rows: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        for cid in source_cids:
            row = evidence_by_cid.get(cid)
            if row is None or bool(row.get("erased")):
                return None
            metadata = dict(row.get("metadata") or {})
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
            if not decision.allowed:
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
        corroboration = self._independent_corroboration_report_from_rows(
            [row for _, row, _ in source_rows],
            missing_cids=[],
        )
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
                    "reality_class": self._classify_evidence_row_reality(row, metadata),
                    "access_policy_enforced": True,
                }
                for cid, row, metadata in source_rows
            ],
        }

    def _corroboration_for_hit_sources(
        self,
        *,
        tenant_id: str,
        branch: str,
        source_evidence_cids: Sequence[str],
    ) -> dict[str, Any]:
        # Always compute server-side corroboration for standing/fuse — never trust
        # client/adapter-supplied independent_corroboration as authoritative.
        try:
            with self.connect() as conn:
                with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                    db_tenant_id = _stable_uuid("tenant", tenant_id)
                    self._set_tenant(cur, db_tenant_id)
                    return self._independent_corroboration_report(
                        cur,
                        tenant_id=tenant_id,
                        branch=branch,
                        db_tenant_id=db_tenant_id,
                        source_evidence_cids=list(source_evidence_cids),
                    )
        except Exception:
            # Fail closed: DB/RLS failure must not synthesize plausible provenance.
            return {
                "independent_corroboration_count": 0,
                "independent_corroboration_weight": 0.0,
                "self_generated_corroboration_count": 0,
                "rejected_corroboration_count": 0,
            }

    def _independent_corroboration_report(
        self,
        cur: Any,
        *,
        tenant_id: str,
        branch: str,
        db_tenant_id: str,
        source_evidence_cids: list[str],
    ) -> dict[str, Any]:
        _ = tenant_id
        source_cids = sorted({str(item) for item in source_evidence_cids if item})
        if source_cids:
            cur.execute(
                """
                SELECT cid, actor, source_type, source_identity, content_pointer,
                  metadata, trust_tier, erased, retired_at, capability_tags
                FROM evidence
                WHERE tenant_id = %s AND branch = %s AND cid = ANY(%s)
                """,
                (db_tenant_id, branch, _cid_list_to_bytes(source_cids)),
            )
            rows = list(cur.fetchall())
        else:
            rows = []
        found = {_bytes_to_cid(row["cid"]) for row in rows}
        missing = [cid for cid in source_cids if cid not in found]
        return self._independent_corroboration_report_from_rows(
            rows, missing_cids=missing
        )

    def _independent_corroboration_report_from_rows(
        self,
        rows: list[dict[str, Any]],
        *,
        missing_cids: list[str],
    ) -> dict[str, Any]:
        roots: set[str] = set()
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        self_generated_count = 0
        trust_sum = 0.0
        for row in rows:
            cid = _bytes_to_cid(row["cid"]) if row.get("cid") is not None else ""
            metadata = dict(row.get("metadata") or {})
            reason = None
            if bool(row.get("erased")):
                reason = "erased"
            elif metadata.get("quarantine_reason"):
                reason = "quarantined"
            elif row.get("retired_at") is not None or is_retired_summary_metadata(
                metadata
            ):
                reason = "retired"
            elif is_write_tainted(list(row.get("capability_tags") or [])):
                reason = "sanitized_data_only"
            reality_class = self._classify_evidence_row_reality(row, metadata)
            if reason is None and reality_class != "grounded":
                reason = f"not_grounded:{reality_class}"
                if reality_class in {"self_generated", "simulated"}:
                    self_generated_count += 1
            if reason is None and self._has_self_generated_ancestor(metadata):
                reason = "shares_self_generated_ancestor"
            root = self._independent_source_key(row, cid)
            if reason is None and root in roots:
                reason = "duplicate_source_root"
            if reason is not None:
                rejected.append(
                    {"cid": cid, "reason": reason, "reality_class": reality_class}
                )
                continue
            roots.add(root)
            trust_tier = int(row.get("trust_tier") or 0)
            weight = trust_weight(trust_tier)
            trust_sum += weight
            accepted.append(
                {
                    "cid": cid,
                    "root": root,
                    "trust_tier": trust_tier,
                    "weight": round(weight, 6),
                }
            )
        for cid in missing_cids:
            rejected.append(
                {"cid": cid, "reason": "missing", "reality_class": "unknown"}
            )
        return {
            "independent_corroboration_count": len(accepted),
            "independent_corroboration_weight": round(min(trust_sum, 5.0) / 5.0, 6),
            "self_generated_corroboration_count": self_generated_count,
            "rejected_corroboration_count": len(rejected),
            "accepted_corroborators": accepted,
            "rejected_corroborators": rejected,
        }

    @staticmethod
    def _independent_source_key(row: dict[str, Any], cid: str) -> str:
        identity = row.get("source_identity") or row.get("content_pointer") or cid
        return f"{row.get('source_type') or 'evidence'}:{identity}"

    def explain(
        self, query: str, tenant_id: str, branch: str = "main"
    ) -> dict[str, Any]:
        return self.deep_search(query, tenant_id, branch=branch).to_dict()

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
        with self._source_operation_scope(tenant_id, branch):
            result = self._forget(tenant_id, cid, branch, requested_by, erasure_mode)
            if result.get("erased") and branch == "main":
                from mnemosyne.experience.runtime import LearningRuntime
                LearningRuntime(self).erase(tenant_id, cid)
            state = self._source_transaction_state()
            if state is not None:
                state["invalidate_passages"] = True
            else:
                self._passage_bm25_index = None
            if result.get("erased"):
                self._after_source_commit(self._purge_erased_embedding_cache)
            if result.get("erased"):
                from mnemosyne.mental_model_sources import purge_source_snapshot_caches
                self._after_source_commit(lambda: purge_source_snapshot_caches(self, tenant_id))
            return result

    def _forget(
        self,
        tenant_id: str,
        cid: str,
        branch: str,
        requested_by: str,
        erasure_mode: ErasureMode | str,
    ) -> dict[str, Any]:
        mode = ErasureMode(erasure_mode)
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        cid_bytes = _cid_to_bytes(cid)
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
                self._set_tenant(cur, db_tenant_id)
                self._lock_working_tenant(cur, tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                cur.execute(
                    """
                    SELECT cid, source_type, trust_tier, capability_tags, metadata, user_id
                    FROM evidence
                    WHERE tenant_id = %s AND branch = %s AND cid = %s
                    """,
                    (db_tenant_id, branch, cid_bytes),
                )
                evidence_row = cur.fetchone()
                if not evidence_row:
                    return {
                        "erased": False,
                        "reason": "evidence_not_found",
                        "cid": cid,
                        "erasure_mode": mode.value,
                    }
                cur.execute(
                    """
                    SELECT cid, metadata, source_type
                    FROM evidence
                    WHERE tenant_id = %s AND branch = %s
                      AND erased = false
                      AND cid <> %s
                    """,
                    (db_tenant_id, branch, cid_bytes),
                )
                candidate_rows = list(cur.fetchall())
                candidates = [
                    (bytes(row["cid"]), dict(row["metadata"] or {}))
                    for row in candidate_rows
                ]
                cascade_metadata: dict[str, dict[str, Any]] = {
                    cid: {
                        **dict(evidence_row.get("metadata") or {}),
                        "source_type": evidence_row["source_type"],
                    }
                }
                for row in candidate_rows:
                    row_cid = _bytes_to_cid(row["cid"])
                    cascade_metadata[row_cid] = {
                        **dict(row.get("metadata") or {}),
                        "source_type": row.get("source_type") or "",
                    }
                legal_blind = (
                    mode is ErasureMode.HARD_DELETE_LEGAL and requested_by == "legal"
                )
                if legal_blind:
                    derived_cid_bytes, derived_cids, retained_metadata = (
                        _derived_evidence_forget_plan(
                            cid,
                            candidates,
                            legal_blind=True,
                        )
                    )
                else:
                    derived_cid_bytes, derived_cids, retained_metadata = (
                        _derived_evidence_forget_plan(
                            cid,
                            candidates,
                            source_types={
                                key: str(value.get("source_type") or "")
                                for key, value in cascade_metadata.items()
                            },
                        )
                    )
                affected_cids = {cid, *derived_cids}
                affected_cid_bytes = [cid_bytes, *derived_cid_bytes]
                propagated["erased_derived_evidence"] = derived_cids
                propagated["retained_derived_evidence"] = sorted(
                    _bytes_to_cid(item) for item in retained_metadata
                )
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
                retained_cascade_metadata = {
                    _bytes_to_cid(retained_bytes): {
                        **dict(metadata),
                        "source_type": cascade_metadata.get(
                            _bytes_to_cid(retained_bytes), {}
                        ).get("source_type", ""),
                    }
                    for retained_bytes, metadata in retained_metadata.items()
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
                    self._ensure_evidence_temporal_lexeme_schema(cur)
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
                self._invalidate_mental_models(cur, db_tenant_id, branch, affected_cids)
                self._scrub_document_records(cur, db_tenant_id, branch, affected_cids)
                # Observations (any status) citing an affected source: retract and blank.
                self._ensure_observations_schema(cur)
                cur.execute(
                    "SELECT * FROM observations WHERE tenant_id = %s AND branch = %s FOR UPDATE",
                    (db_tenant_id, branch),
                )
                obs_embedding = ", embedding = NULL" if self._column_exists(cur, "observations", "embedding") else ""
                for row in cur.fetchall():
                    obs = _row_to_observation(row, tenant_id)
                    if not erase_observation_for_sources(obs, affected_cids):
                        continue
                    cur.execute(
                        "UPDATE observations SET status = 'retracted', standing = 0.0, content = %s, "
                        "subject = '[erased]', topic = 'erased', independent_source_count = 0, "
                        "proof_quotes = '[]'::jsonb, contradiction_history = '[]'::jsonb, "
                        f"source_evidence_cids = '{{}}', version = %s, updated_at = now(){obs_embedding} "
                        "WHERE tenant_id = %s AND branch = %s AND observation_id = %s",
                        (obs.content, obs.version, db_tenant_id, branch, obs.observation_id),
                    )
                    propagated["retracted_observations"].append(obs.observation_id)
                # Hand-made knowledge pages citing an affected source or retracted observation.
                self._ensure_knowledge_pages_schema(cur)
                cur.execute(
                    "SELECT * FROM knowledge_pages WHERE tenant_id = %s AND branch = %s FOR UPDATE",
                    (db_tenant_id, branch),
                )
                page_embedding = ", embedding = NULL" if self._column_exists(cur, "knowledge_pages", "embedding") else ""
                for page in erase_manual_knowledge_pages(
                    [_row_to_knowledge_page(row, tenant_id).to_dict() for row in cur.fetchall()],
                    affected_cids, set(propagated["retracted_observations"]),
                ):
                    cur.execute(
                        "UPDATE knowledge_pages SET title = %s, content_markdown = '', maintenance = '{}'::jsonb, "
                        "source_evidence_cids = %s, source_observation_ids = %s, version = %s, status = %s, "
                        f"updated_at = now(){page_embedding} WHERE tenant_id = %s AND branch = %s AND page_id = %s",
                        (page["title"], page["source_evidence_cids"], page["source_observation_ids"],
                         page["version"], page["status"], db_tenant_id, branch, page["page_id"]),
                    )
                    propagated["erased_knowledge_pages"].append(page["page_id"])
                for retained_bytes, metadata in retained_metadata.items():
                    cur.execute(
                        """
                        UPDATE evidence
                        SET metadata = %s
                        WHERE tenant_id = %s AND branch = %s AND cid = %s
                        """,
                        (self._jsonb(metadata), db_tenant_id, branch, retained_bytes),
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
                from mnemosyne.erasure_ids import redact_source_audit_payload
                audit_targets = {identifier for name in (
                    "retracted_assertions", "trimmed_assertions", "expired_relations", "trimmed_relations",
                    "retracted_preferences", "trimmed_preferences",
                    "retracted_observations", "erased_knowledge_pages",
                ) for identifier in propagated[name]}
                # An erasure's own record is its custody report (ids, never
                # source text); a forget on another branch must not wipe it.
                cur.execute("SELECT id, target_id, diff FROM audit_log WHERE tenant_id = %s AND op <> 'forget'",
                            (db_tenant_id,))
                for audit_row in cur.fetchall():
                    original_diff = dict(audit_row["diff"] or {})
                    diff = redact_source_audit_payload(
                        original_diff, affected_cids,
                        target_affected=str(audit_row["target_id"]) in audit_targets, branch=branch,
                    )
                    if diff != original_diff:
                        cur.execute("UPDATE audit_log SET diff = %s WHERE id = %s",
                                    (self._jsonb(diff), audit_row["id"]))
                # Spec §7 privacy invariant 13: NO retained record for a hard delete
                # may carry the erased cid (a salted sha256 of the content, so
                # sha256(guess) could confirm it) — not the deletion_log evidence_cid,
                # not the provenance/standing-cascade refs inside `propagated`, and not
                # the audit target_id. Redact every retained copy with one per-erasure
                # placeholder map (stable within the record, non-recomputable). The
                # dict RETURNED to the caller keeps the real cids. tombstone_recompute
                # keeps the cid (the tombstone row lives in the ledger).
                if mode is ErasureMode.HARD_DELETE_LEGAL:
                    placeholder_map = build_erasure_placeholder_map(
                        {cid, *derived_cids}, tenant_id
                    )
                    stored_propagated = redact_erased_cids(propagated, placeholder_map)
                    deletion_cid_value = bytes.fromhex(
                        erasure_deletion_record_id(
                            cid, tenant_id, evidence_row.get("user_id") or ""
                        )
                    )
                    audit_target_id = placeholder_map[cid]
                else:
                    stored_propagated = propagated
                    deletion_cid_value = cid_bytes
                    audit_target_id = cid
                cur.execute(
                    """
                    INSERT INTO deletion_log(tenant_id, evidence_cid, requested_by, propagated)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (
                        db_tenant_id,
                        deletion_cid_value,
                        requested_by,
                        self._jsonb({**stored_propagated, "erasure_mode": mode.value}),
                    ),
                )
                self._audit(
                    cur,
                    db_tenant_id,
                    requested_by,
                    "forget",
                    audit_target_id,
                    {
                        **stored_propagated,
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

    def list_raptor_summaries(
        self, tenant_id: str, branch: str = "main"
    ) -> list[Evidence]:
        """Return RAPTOR rows without materializing the tenant export."""

        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    """
                    SELECT e.*, t.name AS tenant_name
                    FROM evidence e
                    JOIN tenants t ON t.id = e.tenant_id
                    WHERE e.tenant_id = %s AND e.branch = %s AND e.erased = false AND e.retired_at IS NULL
                      AND e.source_type = 'consolidation-summary'
                    ORDER BY e.cid
                    """,
                    (db_tenant_id, branch),
                )
                rows = [
                    _row_to_evidence(row, _bytes_to_cid(row["cid"]))
                    for row in cur.fetchall()
                ]
        return [row for row in rows if is_raptor_summary_item(row)]

    def export_tenant(self, tenant_id: str, ids: set[str] | None = None) -> dict[str, Any]:
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        # ids: keyed read for get/supersede - the named rows plus the evidence they cite.
        by_cid = "" if ids is None else " AND e.cid = ANY(%s::bytea[])"
        by_id = "" if ids is None else " AND {}id = ANY(%s::uuid[])"
        id_args = () if ids is None else ([u for u in map(_uuid_or_none, ids) if u],)
        cid_args = () if ids is None else ([b for b in map(_cid_bytes_or_none, ids) if b],)
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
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
                    """
                    SELECT a.*, t.name AS tenant_name,
                           (
                             SELECT ev.metadata->>'_external_user_id'
                             FROM evidence ev
                             WHERE ev.tenant_id = a.tenant_id
                               AND ev.branch = a.branch
                               AND ev.cid = ANY(a.source_evidence_cids)
                             ORDER BY ev.created_at, ev.cid
                             LIMIT 1
                           ) AS external_user_id
                    FROM assertions a
                    JOIN tenants t ON t.id = a.tenant_id
                    WHERE a.tenant_id = %s
                    """
                    + by_id.format("a."),
                    (db_tenant_id, *id_args),
                )
                assertions = [
                    _row_to_assertion(row).to_dict() for row in cur.fetchall()
                ]
                cur.execute(
                    "SELECT * FROM relations WHERE tenant_id = %s" + by_id.format(""),
                    (db_tenant_id, *id_args),
                )
                relations = [
                    _row_to_relation(row, tenant_id).to_dict() for row in cur.fetchall()
                ]
                cur.execute(
                    """
                    SELECT p.*, t.name AS tenant_name,
                           (
                             SELECT ev.metadata->>'_external_user_id'
                             FROM evidence ev
                             WHERE ev.tenant_id = p.tenant_id
                               AND ev.cid = ANY(p.source_evidence_cids)
                             ORDER BY ev.created_at, ev.cid
                             LIMIT 1
                           ) AS external_user_id
                    FROM preferences p
                    JOIN tenants t ON t.id = p.tenant_id
                    WHERE p.tenant_id = %s
                    """
                    + by_id.format("p."),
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
        return {
            "policy": self.policy.to_dict(),
            "branches": branches,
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
                item
                for exported in tenant_exports
                for item in exported.get("documents", [])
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
                item for t in tenant_exports for item in t.get("working_memory", [])
            ],
        }

    def branch(
        self,
        name: str,
        frm: str = "main",
        kind: str = "scratch",
        tenant_id: str | None = None,
    ) -> None:
        if name == frm:
            return
        if not tenant_id:
            raise ValueError("PostgresEngine.branch requires tenant_id")
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor() as cur:
                self._lock_working_tenant(cur, tenant_id)
                self._ensure_tenant_and_branch_cursor(cur, tenant_id, frm, "protected")
                self._set_tenant(cur, db_tenant_id)
                self._ensure_evidence_vector_schema(cur)
                self._ensure_evidence_document_schema(cur)
                self._ensure_evidence_temporal_lexeme_schema(cur)
                has_origin = self._ensure_branch_origin_schema(cur)
                for db_tenant_id in [db_tenant_id]:
                    # The fork time is the app clock's, as a reopen's ``reopened_at`` is (merge compares them).
                    cur.execute(
                        "INSERT INTO branches(tenant_id, name, from_branch, kind, created_at"
                        + (", copy_origins_recorded" if has_origin else "")
                        + ") VALUES (%s, %s, %s, %s, %s" + (", true" if has_origin else "")
                        + ") ON CONFLICT (tenant_id, name) DO NOTHING RETURNING name",
                        (db_tenant_id, name, frm, kind, utc_now()),
                    )
                    if not cur.fetchone():
                        continue
                    cur.execute(
                        """
                        INSERT INTO evidence (
                          cid, branch, tenant_id, user_id, session_id, actor, source_type,
                          source_identity, document_segment_id, content, content_pointer, modality, metadata,
                          trust_tier, capability_tags, sensitivity, signed_provenance,
                          access_policy, embedding, embedding_partition, temporal_lexeme, anchor_version, erased, created_at, retired_at
                        )
                        SELECT cid, %s, tenant_id, user_id, session_id, actor, source_type,
                          source_identity, document_segment_id, content, content_pointer, modality, metadata,
                          trust_tier, capability_tags, sensitivity, signed_provenance,
                          access_policy, embedding, embedding_partition, temporal_lexeme, anchor_version, erased, created_at, retired_at
                        FROM evidence
                        WHERE tenant_id = %s AND branch = %s
                        ON CONFLICT (tenant_id, branch, cid) DO NOTHING
                        """,
                        (name, db_tenant_id, frm),
                    )
                    self._copy_document_records(cur, db_tenant_id, frm, name)
                    # The copy keeps its vector's space stamp, as Local and SQLite branch copies do.
                    a_space = (
                        ", embedding_space" if self._column_exists(cur, "assertions", "embedding_space") else ""
                    )
                    # A copy records the id Local holds it under: its row's own origin, else that row's id.
                    a_origin, origin_of = (
                        (", branch_origin_id", ", COALESCE(branch_origin_id, id)") if has_origin else ("", ""))
                    cur.execute(
                        f"""
                        INSERT INTO assertions (
                          id, tenant_id, user_id, branch, subject, predicate, object, scope,
                          confidence, calibration, valid_from, valid_to, transaction_time,
                          expired_at, justification_id, source_evidence_cids, status, version,
                          superseded_by, trust_tier, sensitivity, access_policy, embedding,
                          embedding_partition, lexeme, last_accessed, access_count{a_space}{a_origin}
                        )
                        SELECT {_BRANCH_COPY_ID_SQL}, tenant_id, user_id, %s, subject, predicate,
                          object, scope, confidence, calibration, valid_from, valid_to,
                          transaction_time, expired_at, justification_id, source_evidence_cids,
                          status, version, superseded_by, trust_tier, sensitivity,
                          access_policy, embedding, embedding_partition, lexeme, last_accessed,
                          access_count{a_space}{origin_of}
                        FROM assertions
                        WHERE tenant_id = %s AND branch = %s
                        """,
                        (name, name, db_tenant_id, frm),
                    )
                    # Copied in the source's insertion order, so the copies' order is Local's too.
                    cur.execute(
                        f"""
                        INSERT INTO relations (
                          id, tenant_id, branch, source, predicate, target, confidence,
                          valid_from, valid_to, source_evidence_cids, access_policy
                        )
                        SELECT gen_random_uuid(), tenant_id, %s, source, predicate, target,
                          confidence, valid_from, valid_to, source_evidence_cids, access_policy
                        FROM relations
                        WHERE tenant_id = %s AND branch = %s
                        ORDER BY {self._relation_insertion_order(cur, ensure=True)}
                        """,
                        (name, db_tenant_id, frm),
                    )

    def merge(
        self, frm: str, into: str = "main", tenant_id: str | None = None
    ) -> MergeReport:
        if not tenant_id:
            raise ValueError("PostgresEngine.merge requires tenant_id")
        report = MergeReport(frm, into, 0, 0, 0, 0, [])
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._lock_working_tenant(cur, tenant_id)
                self._acquire_tenant_source_write_lock(cur, db_tenant_id)
                self._set_tenant(cur, db_tenant_id)
                self._check_document_merge(cur, db_tenant_id, frm, into)
                # Run the schema-ensure DDL once for the whole merge so the
                # per-row replay below does not reacquire ACCESS EXCLUSIVE
                # locks or rerun table-wide backfills inside the transaction.
                self._ensure_entity_registry_schema(cur)
                self._ensure_evidence_vector_schema(cur)
                self._ensure_evidence_document_schema(cur)
                self._ensure_evidence_temporal_lexeme_schema(cur)
                for db_tenant_id in [db_tenant_id]:
                    cur.execute(
                        """
                        INSERT INTO branches(tenant_id, name, from_branch, kind)
                        VALUES (%s, %s, %s, 'protected')
                        ON CONFLICT (tenant_id, name) DO NOTHING
                        """,
                        (db_tenant_id, into, frm),
                    )
                    cur.execute(
                        """
                        INSERT INTO evidence (
                          cid, branch, tenant_id, user_id, session_id, actor, source_type,
                          source_identity, document_segment_id, content, content_pointer, modality, metadata,
                          trust_tier, capability_tags, sensitivity, signed_provenance,
                          access_policy, embedding, embedding_partition, temporal_lexeme, anchor_version, erased, created_at, retired_at
                        )
                        SELECT cid, %s, tenant_id, user_id, session_id, actor, source_type,
                          source_identity, document_segment_id, content, content_pointer, modality, metadata,
                          trust_tier, capability_tags, sensitivity, signed_provenance,
                          access_policy, embedding, embedding_partition, temporal_lexeme, anchor_version, erased, created_at, retired_at
                        FROM evidence
                        WHERE tenant_id = %s AND branch = %s
                        ON CONFLICT (tenant_id, branch, cid) DO NOTHING
                        """,
                        (into, db_tenant_id, frm),
                    )
                    report.evidence_added += cur.rowcount
                    self._copy_document_records(cur, db_tenant_id, frm, into)
                    cur.execute(
                        """
                        SELECT a.*, t.name AS tenant_name
                        FROM assertions a
                        JOIN tenants t ON t.id = a.tenant_id
                        WHERE a.tenant_id = %s AND a.branch = %s
                        ORDER BY a.transaction_time, a.id
                        """,
                        (db_tenant_id, frm),
                    )
                    source_assertion_rows = list(cur.fetchall())
                    # A row holding an id ``into`` holds too (a copy of an ``into`` row, or of a row a sibling
                    # merged) replays onto that row, as on Local and SQLite, so its closure holds and only an
                    # explicit reopen clears it; the rest land on new rows named after the id Local holds them under.
                    origins, roots, has_origin = self._merge_targets(
                        cur, db_tenant_id, frm, into, source_assertion_rows)
                    cur.execute("SELECT created_at FROM branches WHERE tenant_id = %s AND name = %s",
                                (db_tenant_id, frm))
                    forked_at = (cur.fetchone() or {}).get("created_at")
                    assertion_id_map = {
                        str(row["id"]): origins.get(str(row["id"])) or _merge_clone_assertion_id(roots[str(row["id"])], into)
                        for row in source_assertion_rows
                    }
                    actual_assertion_ids: dict[str, str] = {}
                    for row in source_assertion_rows:
                        cloned = _row_to_assertion(row)
                        cloned.id = assertion_id_map[str(row["id"])]
                        if cloned.superseded_by in assertion_id_map:
                            cloned.superseded_by = assertion_id_map[
                                cloned.superseded_by
                            ]
                        replaced = cloned.calibration.get("replaces_assertion_id")
                        if isinstance(replaced, str) and replaced in origins:
                            cloned.calibration = {**cloned.calibration, "replaces_assertion_id": origins[replaced]}
                        cloned.branch = into
                        inserted_id = cloned.id
                        stored = None
                        if cloned.calibration.get("reopened_closure") or assertion_closure(cloned):
                            cur.execute("SELECT * FROM assertions WHERE id = %s AND branch = %s", (cloned.id, into))
                            stored = cur.fetchone()
                            stored = None if stored is None else _row_to_assertion(stored)
                        keep_target_reopen(cloned, stored, forked_at)
                        merged_id = self._upsert_assertion_with_cursor(
                            cloned,
                            into,
                            cur,
                            db_user_id=row["user_id"],
                            reopen=merge_carries_reopen(cloned, stored),
                        )
                        actual_assertion_ids[str(row["id"])] = merged_id
                        if merged_id == inserted_id and str(row["id"]) not in origins:
                            report.assertions_added += 1
                        else:
                            report.assertions_merged += 1
                    if has_origin and (new_rows := [(planned_id, roots[source_id]) for source_id, planned_id
                                                    in assertion_id_map.items() if source_id in roots
                                                    and actual_assertion_ids[source_id] == planned_id]):
                        cur.execute(  # a later merge or upsert of the same id, from any branch, finds this row
                            "UPDATE assertions a SET branch_origin_id = m.origin FROM unnest(%s::uuid[], %s::uuid[]) "
                            "AS m(id, origin) WHERE a.tenant_id = %s AND a.branch = %s AND a.id = m.id "
                            "AND a.branch_origin_id IS NULL",
                            ([row_id for row_id, _ in new_rows], [origin for _, origin in new_rows], db_tenant_id, into),
                        )
                    for source_id, planned_id in assertion_id_map.items():
                        actual_id = actual_assertion_ids[source_id]
                        if actual_id == planned_id:
                            continue
                        # The planned clone id was absorbed by an existing peer
                        # and never inserted; repoint supersession references
                        # that were remapped to it.
                        cur.execute(
                            "UPDATE assertions SET superseded_by = %s "
                            "WHERE tenant_id = %s AND branch = %s AND superseded_by = %s",
                            (actual_id, db_tenant_id, into, planned_id),
                        )
                    # Publish the complete source -> actual-destination map. On
                    # PostgreSQL the destination is a deterministic clone id
                    # (source != dest) unless an existing peer absorbed it, in
                    # which case it is that peer's id.
                    report.assertion_id_map = dict(actual_assertion_ids)
                    cur.execute(  # replayed in insertion order, as Local and SQLite replay them
                        "SELECT * FROM relations WHERE tenant_id = %s AND branch = %s "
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
                            "SELECT * FROM relations WHERE tenant_id = %s AND branch = %s "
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
                        cur.execute(
                            """
                            INSERT INTO relations (
                              id, tenant_id, branch, source, predicate, target,
                              confidence, valid_from, valid_to,
                              source_evidence_cids, access_policy
                            )
                            VALUES (
                              gen_random_uuid(), %s, %s, %s, %s, %s,
                              %s, %s, %s, %s, %s
                            )
                            """,
                            (
                                db_tenant_id,
                                into,
                                relation.source,
                                relation.predicate,
                                relation.target,
                                relation.confidence,
                                relation.valid_from,
                                relation.valid_to,
                                _cid_list_to_bytes(relation.source_evidence_cids),
                                self._jsonb(relation.access_policy),
                            ),
                        )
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
                self._set_tenant(cur, db_tenant_id)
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
        candidates: list[Hit] = []
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    """
                    SELECT cid, tenant_id, branch, content, metadata, trust_tier, sensitivity, access_policy, actor, source_type,
                          document_segment_id, retired_at, created_at, metadata->>'_external_user_id' AS user_id
                    FROM evidence
                    WHERE tenant_id = %s AND branch = %s AND erased = false AND retired_at IS NULL
                      AND trust_tier <= %s AND sensitivity <= %s
                      AND (%s OR NOT (metadata ? 'quarantine_reason'))
                      AND NOT (
                        metadata ? 'summary'
                        AND (
                          lower(coalesce(metadata->'summary'->>'status', '')) IN ('retired', 'superseded', 'stale')
                          OR COALESCE((metadata->'summary') ? 'retired_at', false)
                          OR COALESCE((metadata->'summary') ? 'superseded_by', false)
                        )
                      )
                    """,
                    (
                        db_tenant_id,
                        branch,
                        max_trust,
                        max_sensitivity,
                        include_quarantined,
                    ),
                )
                for row in cur.fetchall():
                    cid = _bytes_to_cid(row["cid"])
                    metadata = dict(row["metadata"] or {})
                    if is_retired_summary_metadata(metadata):
                        continue
                    if not derived_evidence_readable(
                        self,
                        {
                            **dict(row),
                            "cid": cid,
                            "tenant_id": tenant_id,
                            "branch": branch,
                        },
                        tenant_id=tenant_id,
                        branch=branch,
                        filt=filt,
                        policy=self.policy,
                    ):
                        continue
                    decision = may_read_item(
                        item_tenant_id=tenant_id,
                        sensitivity=int(row["sensitivity"]),
                        access_policy=dict(row["access_policy"] or {}),
                        context=filt,
                        policy_max_sensitivity=self.policy.max_sensitivity,
                    )
                    if not decision.allowed:
                        continue
                    text, privacy_metadata = apply_text_redactions(
                        row["content"] or "", dict(row["access_policy"] or {}), decision
                    )
                    time_meta = _candidate_time_metadata(
                        row.get("created_at"),
                        metadata,
                        redacted=decision.redacted,
                        text=text,
                        actor=str(row["actor"] or "user"),
                        source_type=str(row["source_type"] or ""),
                    )
                    index_text = append_temporal_anchor_index_text(
                        text, time_meta.get("temporal_anchors") or ()
                    )
                    score = lexical_score(query, index_text)
                    if score > 0:
                        hit_metadata = {
                            "source_type": row["source_type"],
                            "actor": row["actor"],
                            "reality_class": self._classify_evidence_row_reality(
                                row, metadata
                            ),
                            "privacy": privacy_metadata,
                            **writer_metadata(metadata),
                            **time_meta,
                        }
                        if isinstance(metadata.get("summary"), dict):
                            hit_metadata["summary"] = metadata["summary"]
                        if isinstance(metadata.get("lifecycle"), dict):
                            hit_metadata["lifecycle"] = metadata["lifecycle"]
                        copy_confidence_metadata(metadata, hit_metadata)
                        if isinstance(metadata.get("earned_autonomy"), dict):
                            hit_metadata["earned_autonomy"] = metadata[
                                "earned_autonomy"
                            ]
                        if "birth_groundedness" in metadata:
                            hit_metadata["birth_groundedness"] = metadata[
                                "birth_groundedness"
                            ]
                        if "document_id" in metadata:
                            hit_metadata["document_id"] = metadata["document_id"]
                        candidates.append(
                            Hit(
                                id=cid,
                                kind="evidence",
                                tenant_id=tenant_id,
                                branch=row["branch"],
                                text=text,
                                score=score,
                                channel=channel,
                                provenance=[cid],
                                trust_tier=row["trust_tier"],
                                sensitivity=row["sensitivity"],
                                metadata=hit_metadata,
                            )
                        )
                cur.execute(
                    """
                    SELECT id, tenant_id, branch, subject, predicate, object, confidence, calibration, scope, status,
                      source_evidence_cids, trust_tier, sensitivity, access_policy, last_accessed, access_count,
                      transaction_time
                    FROM assertions
                    WHERE tenant_id = %s AND branch = %s AND status IN ('active', 'contested')
                      AND trust_tier <= %s AND sensitivity <= %s
                    """,
                    (db_tenant_id, branch, max_trust, max_sensitivity),
                )
                for row in cur.fetchall():
                    decision = may_read_item(
                        item_tenant_id=tenant_id,
                        sensitivity=int(row["sensitivity"]),
                        access_policy=dict(row["access_policy"] or {}),
                        context=filt,
                        policy_max_sensitivity=self.policy.max_sensitivity,
                        status=str(row["status"]),
                    )
                    if not decision.allowed:
                        continue
                    if not projection_sources_readable(
                        self,
                        _bytes_list_to_cids(row["source_evidence_cids"]),
                        tenant_id=tenant_id,
                        branch=branch,
                        filt=filt,
                        policy=self.policy,
                    ):
                        continue
                    text, privacy_metadata = apply_statement_redactions(
                        subject=str(row["subject"]),
                        predicate=str(row["predicate"]),
                        object_value=str(row["object"]),
                        access_policy=dict(row["access_policy"] or {}),
                        decision=decision,
                    )
                    post_redact_score = lexical_score(query, text)
                    if decision.redacted and post_redact_score <= 0.0:
                        continue
                    score = post_redact_score * float(row["confidence"])
                    if score > 0.0:
                        reality_monitoring = (
                            self._projection_reality_monitoring_from_calibration(
                                dict(row["calibration"] or {})
                            )
                        )
                        candidates.append(
                            Hit(
                                id=str(row["id"]),
                                kind="assertion",
                                tenant_id=tenant_id,
                                branch=row["branch"],
                                text=text,
                                score=score,
                                channel=channel,
                                provenance=_bytes_list_to_cids(
                                    row["source_evidence_cids"]
                                ),
                                trust_tier=row["trust_tier"],
                                sensitivity=row["sensitivity"],
                                metadata={
                                    "status": str(row["status"]),
                                    "confidence": float(row["confidence"]),
                                    "reality_class": reality_monitoring[
                                        "reality_class"
                                    ],
                                    "reality_monitoring": reality_monitoring,
                                    **assertion_epistemic_metadata(row.get("scope"), row["calibration"]),
                                    "created_at": iso_utc(row.get("transaction_time")),
                                    "last_accessed": row["last_accessed"].isoformat()
                                    if row["last_accessed"]
                                    else None,
                                    "access_count": row["access_count"],
                                    "privacy": privacy_metadata,
                                },
                            )
                        )
                if bool(filt.get("include_synthesized", False)):
                    candidates.extend(
                        self._synthesized_lexical_hits(
                            cur,
                            query=query,
                            tenant_id=tenant_id,
                            db_tenant_id=db_tenant_id,
                            branch=branch,
                            max_trust=max_trust,
                            max_sensitivity=max_sensitivity,
                            filt=filt,
                            channel=channel,
                        )
                    )
        if any((item.metadata.get("privacy") or {}).get("redacted") for item in candidates):
            ranked = sorted(candidates, key=lambda item: (-item.score, item.id))
        else:
            ranked = sorted(candidates, key=lambda item: item.score, reverse=True)
        return self._mark_retrieved_text_as_data(ranked[: max(0, k)])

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
        event_time = occurred_at or utc_now()
        if event_time.tzinfo is None:
            raise ValueError("audit event time must be timezone-aware")
        target_uuid = _uuid_or_none(target_id)
        audit_diff = dict(diff)
        # Only `mneme store migrate` may write a source record: a caller's diff must not replace its own export.
        audit_diff.pop(MIGRATED_RECORD_KEY, None)
        if target_id and not target_uuid:
            audit_diff.setdefault("target_id", target_id)
        normalized_tags = sorted(set(capability_tags or []))
        audit_diff.setdefault("source", source or actor)
        if trust_tier is not None:
            audit_diff.setdefault("trust_tier", trust_tier)
        if normalized_tags:
            audit_diff.setdefault("capability_tags", normalized_tags)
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
                event_time.astimezone(UTC),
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
        db_tenant_id = _stable_uuid("tenant", tenant_id) if tenant_id else None
        with self.connect() as conn:
            with conn.cursor() as cur:
                if db_tenant_id is not None:
                    self._set_tenant(cur, db_tenant_id)
                self._audit(
                    cur,
                    db_tenant_id,
                    actor,
                    op,
                    target_id,
                    diff,
                    source=source,
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                )

    # ------------------------------------------------------------------
    # Prospective-memory: schedule / cancel / list / evaluate (W3 Phase 2).
    # Exact parity with the frozen Local contract. All SQL is parameterized;
    # audit append and state transition share one transaction; idempotency is
    # enforced by the legacy and occurrence-aware firing-receipt ledgers.
    # ------------------------------------------------------------------

    def _intention_provenance_rows(
        self,
        cur: Any,
        *,
        db_tenant_id: str,
        intention: Intention,
    ) -> list[dict[str, Any]]:
        """Fetch and validate evidence provenance for an intention.

        Every evidence_id must resolve to a live (non-erased) same-tenant,
        same-user evidence row within the trust ceiling and not write-tainted.
        Fails closed with ValueError/PermissionError before any mutation.
        """

        cid_bytes_list: list[bytes] = []
        for cid in intention.evidence_ids:
            try:
                cid_bytes_list.append(_cid_to_bytes(cid))
            except ValueError:
                raise ValueError(
                    f"evidence {cid!r} is missing or outside the intention tenant"
                )
        cur.execute(
            """
            SELECT cid, user_id,
                   COALESCE(metadata->>'_external_user_id', user_id::text)
                     AS external_user_id,
                   trust_tier, capability_tags, erased, retired_at
            FROM evidence
            WHERE tenant_id = %s AND branch = 'main' AND cid = ANY(%s)
            ORDER BY cid
            FOR SHARE
            """,
            (db_tenant_id, cid_bytes_list),
        )
        rows = [dict(row) for row in cur.fetchall()]
        by_cid: dict[str, dict[str, Any]] = {}
        for row in rows:
            by_cid[_bytes_to_cid(row["cid"])] = row
        provenance: list[dict[str, Any]] = []
        for cid in intention.evidence_ids:
            row = by_cid.get(cid)
            if row is None or row["erased"] or row.get("retired_at") is not None:
                raise ValueError(
                    f"evidence {cid!r} is missing or outside the intention tenant, erased, or retired"
                )
            validate_intention_provenance_claim(
                intention,
                evidence_id=cid,
                user_id=str(row["external_user_id"]),
                erased=bool(row["erased"]),
                trust_tier=int(row["trust_tier"]),
                capability_tags=list(row["capability_tags"] or []),
                max_trust_tier=self.policy.max_trust_tier,
            )
            provenance.append(row)
        return provenance

    @staticmethod
    def _row_to_intention(row: dict[str, Any], tenant_id: str) -> Intention:
        """Convert an intentions table row through canonical deserialization."""

        due_at_val = row["due_at"]
        if hasattr(due_at_val, "isoformat"):
            due_at_str = due_at_val.isoformat()
        else:
            due_at_str = str(due_at_val)
        return Intention.from_dict(
            {
                "intention_id": row["intention_id"],
                "tenant_id": tenant_id,
                "user_id": str(row.get("external_user_id") or row["user_id"]),
                "agent_id": row["agent_id"],
                "trigger_type": row["trigger_type"],
                "trigger_expression": dict(row["trigger_expression"] or {}),
                "action": dict(row["action"] or {}),
                "due_at": due_at_str,
                "status": row["status"],
                "priority": row["priority"],
                "dependencies": list(row["dependencies"] or []),
                "reschedule_history": list(row["reschedule_history"] or []),
                "cancellation_state": (
                    dict(row["cancellation_state"])
                    if row.get("cancellation_state")
                    else None
                ),
                "evidence_ids": _bytes_list_to_cids(list(row["evidence_ids"] or [])),
                "session_id": row.get("session_id"),
                "recurrence_policy": dict(
                    row.get("recurrence_policy") or {"type": "none"}
                ),
                "recurrence_state": dict(
                    row.get("recurrence_state") or {"occurrence": 0}
                ),
            }
        )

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
        self.ensure_tenant_and_branch(intention.tenant_id)
        db_tenant_id = _stable_uuid("tenant", intention.tenant_id)
        db_user_id = _stable_uuid("user", intention.user_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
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
        """Cancel an intention. Missing/cross-tenant -> KeyError; non-owner or
        wrong bound session -> PermissionError; fired -> ValueError; repeating
        a cancellation from its bound session is an idempotent no-op with no
        second audit."""

        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    """
                    SELECT intention_id, user_id, external_user_id, agent_id, status, trigger_type,
                           trigger_expression, action, due_at, priority,
                           dependencies, reschedule_history, cancellation_state,
                           evidence_ids, session_id, recurrence_policy, recurrence_state
                    FROM intentions
                    WHERE tenant_id = %s AND intention_id = %s
                    FOR UPDATE
                    """,
                    (db_tenant_id, intention_id),
                )
                row = cur.fetchone()
                if row is None:
                    raise KeyError(intention_id)
                current = self._row_to_intention(row, tenant_id)
                principal = cancelled_by
                if (
                    isinstance(cancelled_by, str)
                    and cancelled_by.strip()
                    and principal not in {current.user_id, current.agent_id}
                    and str(_stable_uuid("user", cancelled_by)) == str(row["user_id"])
                ):
                    # Pre-backfill rows expose the internal user UUID as their
                    # external user id; keep accepting the owner's real
                    # external principal by mapping it through the stable UUID.
                    principal = current.user_id
                previous_diffs = []
                if idempotency_key is not None:
                    cur.execute(
                        "SELECT diff FROM audit_log WHERE tenant_id = %s AND op = 'cancel_intention' "
                        "AND (target_id = %s OR diff->>'target_id' = %s)",
                        (db_tenant_id, _uuid_or_none(intention_id), intention_id),
                    )
                    previous_diffs = [item["diff"] for item in cur.fetchall()]
                intention, receipt, replay = prepare_intention_cancel(
                    current,
                    cancelled_by=principal,
                    session_id=session_id,
                    expected_revision=expected_revision,
                    idempotency_key=idempotency_key,
                    previous_diffs=previous_diffs,
                )
                if replay:
                    self._intention_provenance_rows(
                        cur, db_tenant_id=db_tenant_id, intention=current
                    )
                    return
                if intention == current and receipt is None:
                    return
                was_scheduled = current.status == "scheduled"
                provenance = self._intention_provenance_rows(
                    cur, db_tenant_id=db_tenant_id, intention=intention
                )
                trust_tier, capability_tags = intention_audit_context(provenance)
                cur.execute(
                    """
                    UPDATE intentions
                    SET status = %s, cancellation_state = %s, session_id = %s
                    WHERE tenant_id = %s AND intention_id = %s AND status = %s
                    RETURNING intention_id
                    """,
                    (
                        intention.status,
                        self._jsonb(intention.cancellation_state),
                        intention.session_id,
                        db_tenant_id,
                        intention_id,
                        current.status,
                    ),
                )
                if cur.fetchone() is None:
                    raise RuntimeError(
                        "intention cancellation lost its state transition"
                    )
                if was_scheduled or receipt is not None:
                    self._audit(
                        cur,
                        db_tenant_id,
                        cancelled_by,
                        "cancel_intention",
                        intention_id,
                        build_cancel_audit_diff(intention, receipt),
                        source="prospective_memory",
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                    )

    def list_intentions(self, tenant_id: str) -> list[Intention]:
        """Return tenant copies, withholding retired or foreign document sources."""

        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    """
                    SELECT intention_id, user_id, external_user_id, agent_id, trigger_type,
                           trigger_expression, action, due_at, status, priority,
                           dependencies, reschedule_history, cancellation_state, evidence_ids,
                           session_id, recurrence_policy, recurrence_state
                    FROM intentions
                    WHERE tenant_id = %s
                    ORDER BY intention_id
                    """,
                    (db_tenant_id,),
                )
                rows = list(cur.fetchall())
                current: list[Intention] = []
                for row in rows:
                    intention = self._row_to_intention(row, tenant_id)
                    cur.execute(
                        "SELECT user_id, document_segment_id, erased, retired_at FROM evidence "
                        "WHERE tenant_id = %s AND branch = 'main' AND cid = ANY(%s)",
                        (db_tenant_id, _cid_list_to_bytes(intention.evidence_ids)),
                    )
                    sources = list(cur.fetchall())
                    if any(
                        source["retired_at"] is not None
                        or (
                            source["document_segment_id"] is not None
                            and (
                                source["erased"]
                                or str(source["user_id"])
                                != _stable_uuid("user", intention.user_id)
                            )
                        )
                        for source in sources
                    ):
                        continue
                    current.append(intention)
                return current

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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    "SELECT * FROM intentions WHERE tenant_id = %s AND intention_id = %s FOR UPDATE",
                    (db_tenant_id, intention_id),
                )
                row = cur.fetchone()
                if row is None:
                    raise KeyError(intention_id)
                current = self._row_to_intention(row, tenant_id)
                principal_user_id = user_id
                if (
                    isinstance(user_id, str)
                    and user_id.strip()
                    and principal_user_id != current.user_id
                    and str(_stable_uuid("user", user_id)) == str(row["user_id"])
                ):
                    # Pre-backfill rows expose the internal user UUID as their
                    # external user id; keep accepting the owner's real
                    # external principal by mapping it through the stable UUID.
                    principal_user_id = current.user_id
                previous_diffs = []
                if idempotency_key is not None:
                    cur.execute(
                        "SELECT diff FROM audit_log WHERE tenant_id = %s AND op = 'update_intention' "
                        "AND (target_id = %s OR diff->>'target_id' = %s)",
                        (db_tenant_id, _uuid_or_none(intention_id), intention_id),
                    )
                    previous_diffs = [item["diff"] for item in cur.fetchall()]
                updated, receipt, replay = prepare_intention_update(
                    current,
                    user_id=principal_user_id,
                    agent_id=agent_id,
                    session_id=session_id,
                    due_at=due_at,
                    action=action,
                    recurrence_policy=recurrence_policy,
                    expected_revision=expected_revision,
                    idempotency_key=idempotency_key,
                    previous_diffs=previous_diffs,
                )
                provenance = self._intention_provenance_rows(
                    cur, db_tenant_id=db_tenant_id, intention=updated
                )
                if replay or (updated == current and receipt is None):
                    return copy.deepcopy(current)
                trust_tier, capability_tags = intention_audit_context(provenance)
                cur.execute(
                    """
                    UPDATE intentions
                    SET trigger_expression = %s, action = %s, due_at = %s, reschedule_history = %s,
                        session_id = %s, recurrence_policy = %s, recurrence_state = %s
                    WHERE tenant_id = %s AND intention_id = %s AND status = 'scheduled'
                    RETURNING intention_id
                    """,
                    (
                        self._jsonb(updated.trigger_expression),
                        self._jsonb(updated.action),
                        updated.due_at,
                        self._jsonb(updated.reschedule_history),
                        updated.session_id,
                        self._jsonb(updated.recurrence_policy),
                        self._jsonb(updated.recurrence_state),
                        db_tenant_id,
                        intention_id,
                    ),
                )
                if cur.fetchone() is None:
                    raise RuntimeError("intention update lost its scheduled transition")
                self._audit(
                    cur,
                    db_tenant_id,
                    user_id,
                    "update_intention",
                    intention_id,
                    build_update_audit_diff(updated, receipt),
                    source="prospective_memory",
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                )
                return copy.deepcopy(updated)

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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    """
                    SELECT intention_id, user_id, external_user_id, agent_id, trigger_type,
                           trigger_expression, action, due_at, status, priority,
                           dependencies, reschedule_history, cancellation_state,
                           evidence_ids, session_id, recurrence_policy, recurrence_state
                    FROM intentions
                    WHERE tenant_id = %s AND status = 'scheduled'
                    ORDER BY due_at, intention_id
                    FOR UPDATE
                    """,
                    (db_tenant_id,),
                )
                candidates = [
                    self._row_to_intention(row, tenant_id) for row in cur.fetchall()
                ]
                tenant_intentions = {
                    (tenant_id, intention.intention_id): intention
                    for intention in candidates
                }
                dependency_ids = sorted(
                    {
                        dependency_id
                        for intention in candidates
                        for dependency_id in intention.dependencies
                    }
                )
                if dependency_ids:
                    cur.execute(
                        """
                        SELECT intention_id, user_id, external_user_id, agent_id, trigger_type,
                               trigger_expression, action, due_at, status, priority,
                               dependencies, reschedule_history, cancellation_state,
                               evidence_ids, session_id, recurrence_policy, recurrence_state
                        FROM intentions
                        WHERE tenant_id = %s AND intention_id = ANY(%s)
                        ORDER BY intention_id
                        FOR SHARE
                        """,
                        (db_tenant_id, dependency_ids),
                    )
                    for row in cur.fetchall():
                        dependency = self._row_to_intention(row, tenant_id)
                        tenant_intentions[(tenant_id, dependency.intention_id)] = (
                            dependency
                        )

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
                    self._audit(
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
                    )
                    return True

                return evaluate_due_intentions_core(
                    tenant_id,
                    evaluated_at_utc=evaluated_at_utc,
                    trigger_context=trigger_context,
                    operating_point=operating_point,
                    candidates=candidates,
                    tenant_intentions=tenant_intentions,
                    load_provenance=lambda intention: self._intention_provenance_rows(
                        cur, db_tenant_id=db_tenant_id, intention=intention
                    ),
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
        del filt  # PostgresEngine MMR uses per-hit privacy metadata / hashing space.
        if os.environ.get("MNEMOSYNE_PG_MMR_SPACE", "hashing") == "stored":
            # Opt-in (MNEMOSYNE_PG_MMR_SPACE=stored): run MMR diversity in the
            # engine's real embedding space by reusing the stored pgvector
            # rows instead of re-hashing hit text. Hits without a stored
            # vector (partition 'none', erased rows, non-row kinds) hit
            # mmr_select's missing-vector guards: relevance 0, no penalty.
            # _stored_hit_vectors applies the same may_use_stored_embedding
            # gate as the vector channel: a private-partition row whose
            # caller decision was redacted falls back to the hashing
            # embedding of its (already redacted) hit text.
            vectors = self._stored_hit_vectors(hits)
            return mmr_select(
                hits,
                k,
                query_vec=embed_query(self.adapters.embedding, query),
                embed_hit=lambda hit: vectors.get((hit.kind, hit.id)),
                mmr_lambda=self.policy.mmr_lambda,
            )
        # Default: embedding sourcing stays hardcoded to hashing_embedding for
        # BOTH query and hits (deliberately divergent from LocalMemoryEngine's
        # security-gated path, spec §4.0). hashing_embedding never returns
        # None and is pure/memoized, so mmr_select's missing-vector guards
        # are no-ops here and per-candidate recomputation is byte-identical.
        return mmr_select(
            hits,
            k,
            query_vec=hashing_embedding(query),
            embed_hit=lambda hit: hashing_embedding(hit.text),
            mmr_lambda=self.policy.mmr_lambda,
        )

    def _stored_hit_vectors(
        self, hits: list[Hit]
    ) -> dict[tuple[str, str], list[float]]:
        """Fetch stored pgvector embeddings for evidence/assertion hits.

        Policy gating is layered. Rows restricted to ``embedding_partition =
        'none'`` (and erased rows) store NULL embeddings, so they simply
        produce no vector here. On top of that, the same
        ``may_use_stored_embedding`` gate the dense/vector channels apply
        (see vector_search) runs per returned row: a private-partition raw
        vector must never influence ranking for a caller whose access
        decision was redacted — those hits fall back to the hashing
        embedding of their (already redacted) hit text instead.
        """
        evidence_scope: dict[tuple[str, str], dict[bytes, str]] = defaultdict(dict)
        assertion_scope: dict[tuple[str, str], set[str]] = defaultdict(set)
        hit_by_key: dict[tuple[str, str], Hit] = {}
        for hit in hits:
            scope = (hit.tenant_id, hit.branch)
            if hit.kind == "evidence":
                cid_bytes = _cid_bytes_or_none(hit.id)
                if cid_bytes is not None:
                    evidence_scope[scope][cid_bytes] = hit.id
                    hit_by_key[("evidence", hit.id)] = hit
            elif hit.kind == "assertion":
                assertion_scope[scope].add(hit.id)
                hit_by_key[("assertion", hit.id)] = hit
        if not evidence_scope and not assertion_scope:
            return {}

        def gated_vector(
            key: tuple[str, str],
            vector: list[float],
            sensitivity: Any,
            access_policy: Any,
            embedding_partition: Any,
        ) -> list[float]:
            hit = hit_by_key[key]
            privacy = (
                hit.metadata.get("privacy") if isinstance(hit.metadata, dict) else None
            )
            if not isinstance(privacy, dict):
                privacy = {}
            # Reconstruct the caller's per-hit access decision recorded by the
            # retrieval channel (_redaction_metadata): every hit reaching MMR
            # already passed may_read_item (allowed=True); the redaction bit
            # is what may_use_stored_embedding keys on for the private
            # partition. Missing privacy metadata is treated as redacted.
            decision = AccessDecision(
                allowed=True,
                reason=str(privacy.get("access_decision", "mmr_stored_space")),
                role=str(privacy.get("role", "")),
                ceiling=int(privacy.get("effective_max_sensitivity", 0) or 0),
                redacted=bool(privacy.get("redacted", True)),
            )
            if may_use_stored_embedding(
                decision=decision,
                sensitivity=int(sensitivity or 0),
                access_policy=dict(access_policy or {}),
                embedding_partition=str(embedding_partition or ""),
            ):
                return vector
            return hashing_embedding(hit.text)

        vectors: dict[tuple[str, str], list[float]] = {}
        space = embedding_space_id(self.adapters.embedding)
        with self.connect() as conn:
            with conn.cursor() as cur:
                for scope in sorted(set(evidence_scope) | set(assertion_scope)):
                    tenant_id, branch = scope
                    db_tenant_id = _stable_uuid("tenant", tenant_id)
                    self._set_tenant(cur, db_tenant_id)
                    cid_map = evidence_scope.get(scope, {})
                    if cid_map:
                        cur.execute(
                            "SELECT cid, embedding::text, sensitivity, access_policy, embedding_partition,"
                            " metadata->>'embedding_space'"
                            " FROM evidence WHERE tenant_id = %s AND branch = %s AND cid = ANY(%s)",
                            (db_tenant_id, branch, list(cid_map)),
                        )
                        for (
                            cid_value,
                            literal,
                            sensitivity,
                            access_policy,
                            partition,
                            stamp,
                        ) in cur.fetchall():
                            # Another model's vector space is no vector here (no diversity penalty).
                            vector = _vector_from_literal(literal) if stored_vector_in_space(stamp, space) else None
                            raw = (
                                cid_value.tobytes()
                                if isinstance(cid_value, memoryview)
                                else bytes(cid_value)
                            )
                            if vector is not None and raw in cid_map:
                                key = ("evidence", cid_map[raw])
                                vectors[key] = gated_vector(
                                    key, vector, sensitivity, access_policy, partition
                                )
                    assertion_ids = assertion_scope.get(scope, set())
                    if assertion_ids:
                        stamp_expr = (
                            "embedding_space" if self._column_exists(cur, "assertions", "embedding_space") else "NULL"
                        )
                        cur.execute(
                            "SELECT id::text, embedding::text, sensitivity, access_policy, embedding_partition,"
                            f" {stamp_expr}"
                            " FROM assertions WHERE tenant_id = %s AND branch = %s AND id = ANY(%s::uuid[])",
                            (db_tenant_id, branch, sorted(assertion_ids)),
                        )
                        for (
                            assertion_id,
                            literal,
                            sensitivity,
                            access_policy,
                            partition,
                            stamp,
                        ) in cur.fetchall():
                            vector = _vector_from_literal(literal) if stored_vector_in_space(stamp, space) else None
                            if vector is not None and assertion_id in assertion_ids:
                                key = ("assertion", assertion_id)
                                vectors[key] = gated_vector(
                                    key, vector, sensitivity, access_policy, partition
                                )
        return vectors

    # --- observations & knowledge pages (Milestone 2) ------------------------

    @classmethod
    def _ensure_observations_schema(cls, cur: Any) -> None:
        # last object this helper creates; CREATE INDEX takes SHARE even as a no-op
        if cls._index_exists(cur, "observations_tenant_topic_idx"):
            return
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
    def _ensure_knowledge_pages_schema(cls, cur: Any) -> None:
        if cls._column_exists(cur, "knowledge_pages", "maintenance") and cls._index_exists(
            cur, "knowledge_pages_tenant_branch_page_id_unique"
        ):
            cls._ensure_knowledge_page_owner_paths(cur)
            return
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
        cls._ensure_knowledge_page_owner_paths(cur)

    @classmethod
    def _ensure_knowledge_page_owner_paths(cls, cur: Any) -> None:
        """Hand-made page paths are unique per owner, not tenant-wide.

        The new key is looser, so building it cannot fail on existing rows; the
        tenant-wide index goes only once the per-owner one exists.
        """
        new, old = "knowledge_pages_tenant_branch_user_path_unique", "knowledge_pages_tenant_branch_path_unique"
        if not cls._index_exists(cur, new):
            cls._apply_optional_ddl(
                cur,
                f"CREATE UNIQUE INDEX IF NOT EXISTS {new} ON knowledge_pages (tenant_id, branch, user_id, path) "
                "WHERE status != 'retired' AND status != 'archived'",
                description=f"index {new} (per-owner knowledge page paths)",
            )
        if cls._index_exists(cur, old) and cls._index_exists(cur, new):
            cls._apply_optional_ddl(
                cur, f"DROP INDEX IF EXISTS {old}", description=f"drop index {old} (tenant-wide page paths)"
            )

    def _observation_upsert_with_cursor(
        self,
        cur: Any,
        tenant_id: str,
        obs: Observation,
        branch: str = "main",
        *,
        db_tenant_id: UUID | None = None,
    ) -> str:
        if db_tenant_id is None:
            db_tenant_id = _stable_uuid("tenant", tenant_id)
        prepare_observation_for_upsert(
            obs,
            get_evidence=lambda cid: self._get_evidence_with_cursor(
                cur, tenant_id, cid, branch, db_tenant_id=db_tenant_id
            ),
            erased=self._erased_on(cur, db_tenant_id, branch, observation_cited_cids(obs)),
        )
        cur.execute(
            "SELECT * FROM observations WHERE tenant_id = %s AND branch = %s AND observation_id = %s",
            (db_tenant_id, branch, obs.observation_id),
        )
        row = cur.fetchone()
        if row is not None:
            version = row["version"] + 1
            # A vector of the old text (or of a less restricted row) must not survive the edit.
            if row.get("embedding") is not None and (
                row["content"] != obs.content
                or obs.sensitivity > int(row["sensitivity"] or 0)
                or dict(row["access_policy"] or {}) != obs.access_policy
            ):
                cur.execute(
                    "UPDATE observations SET embedding = NULL "
                    "WHERE tenant_id = %s AND branch = %s AND observation_id = %s",
                    (db_tenant_id, branch, obs.observation_id),
                )
            cur.execute(
                """
                UPDATE observations SET
                    user_id = %s, subject = %s, topic = %s, content = %s,
                    proof_quotes = %s, source_evidence_cids = %s, independent_source_count = %s,
                    corroboration_velocity = %s, contradiction_history = %s, freshness_watermark = %s,
                    standing = %s, salience = %s, access_velocity = %s, access_count = %s,
                    last_accessed_at = %s, status = %s, superseded_by = %s, version = %s,
                    trust_tier = %s, sensitivity = %s, access_policy = %s, updated_at = now()
                WHERE tenant_id = %s AND branch = %s AND observation_id = %s
                RETURNING *
                """,
                (
                    obs.user_id,
                    obs.subject,
                    obs.topic,
                    obs.content,
                    self._jsonb([q.to_dict() for q in obs.proof_quotes]),
                    list(obs.source_evidence_cids),
                    obs.independent_source_count,
                    obs.corroboration_velocity,
                    self._jsonb([c.to_dict() for c in obs.contradiction_history]),
                    parse_dt(obs.freshness_watermark)
                    if obs.freshness_watermark
                    else None,
                    obs.standing,
                    obs.salience,
                    obs.access_velocity,
                    obs.access_count,
                    parse_dt(obs.last_accessed_at) if obs.last_accessed_at else None,
                    obs.status,
                    obs.superseded_by,
                    version,
                    obs.trust_tier,
                    obs.sensitivity,
                    self._jsonb(obs.access_policy),
                    db_tenant_id,
                    branch,
                    obs.observation_id,
                ),
            )
            saved_row = cur.fetchone()
            self._audit(
                cur,
                db_tenant_id,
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
        else:
            version = obs.version or 1
            cur.execute(
                """
                INSERT INTO observations (
                    tenant_id, branch, observation_id, user_id, subject, topic, content,
                    proof_quotes, source_evidence_cids, independent_source_count,
                    corroboration_velocity, contradiction_history, freshness_watermark,
                    standing, salience, access_velocity, access_count, last_accessed_at,
                    status, superseded_by, version, trust_tier, sensitivity, access_policy
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    db_tenant_id,
                    branch,
                    obs.observation_id,
                    obs.user_id,
                    obs.subject,
                    obs.topic,
                    obs.content,
                    self._jsonb([q.to_dict() for q in obs.proof_quotes]),
                    list(obs.source_evidence_cids),
                    obs.independent_source_count,
                    obs.corroboration_velocity,
                    self._jsonb([c.to_dict() for c in obs.contradiction_history]),
                    parse_dt(obs.freshness_watermark)
                    if obs.freshness_watermark
                    else None,
                    obs.standing,
                    obs.salience,
                    obs.access_velocity,
                    obs.access_count,
                    parse_dt(obs.last_accessed_at) if obs.last_accessed_at else None,
                    obs.status,
                    obs.superseded_by,
                    version,
                    obs.trust_tier,
                    obs.sensitivity,
                    self._jsonb(obs.access_policy),
                ),
            )
            saved_row = cur.fetchone()
            self._audit(
                cur,
                db_tenant_id,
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
        saved_obs = _row_to_observation(saved_row, tenant_id)
        return saved_obs.observation_id

    def observation_upsert(
        self,
        observation_or_tenant: Observation | dict[str, Any] | str,
        observation: Observation | dict[str, Any] | None = None,
        branch: str = "main",
    ) -> str:
        tenant_id, obs, branch = normalize_observation_arg(
            observation_or_tenant, observation, branch=branch
        )
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._ensure_tenant_and_branch_cursor(
                    cur, tenant_id, branch, "protected"
                )
                self._ensure_observations_schema(cur)
                return self._observation_upsert_with_cursor(
                    cur, tenant_id, obs, branch, db_tenant_id=db_tenant_id
                )

    def observation_get(
        self,
        tenant_id: str,
        observation_id: str,
        branch: str = "main",
        *,
        validate_custody: bool = True,
    ) -> Observation | None:
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        inside_guard = self._active_mental_model_connection(tenant_id) is not None
        conn_ctx = (
            self._mental_model_connection(tenant_id)
            if not validate_custody
            else self.connect()
        )
        with conn_ctx as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                if not inside_guard:
                    self._ensure_observations_schema(cur)
                cur.execute(
                    "SELECT * FROM observations WHERE tenant_id = %s AND branch = %s AND observation_id = %s",
                    (db_tenant_id, branch, observation_id),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                obs = _row_to_observation(row, tenant_id)
                if validate_custody and obs.status == "active" and observation_lost_custody(
                    obs,
                    get_evidence=lambda cid: self._get_evidence_with_cursor(
                        cur, tenant_id, cid, branch, db_tenant_id=db_tenant_id
                    ),
                ):
                    retract_observation_for_custody(obs)
                    obs.updated_at = dt_to_json(utc_now())
                    cur.execute(
                        "UPDATE observations SET status = 'retracted', standing = %s, updated_at = now() "
                        "WHERE tenant_id = %s AND branch = %s AND observation_id = %s",
                        (obs.standing, db_tenant_id, branch, observation_id),
                    )
                    self._audit(
                        cur,
                        db_tenant_id,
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._ensure_observations_schema(cur)
                query = (
                    "SELECT * FROM observations WHERE tenant_id = %s AND branch = %s"
                )
                params: list[Any] = [db_tenant_id, branch]
                if subject is not None:
                    query += " AND subject = %s"
                    params.append(subject)
                if topic is not None:
                    query += " AND topic = %s"
                    params.append(topic)
                if user_id is not None:
                    query += " AND user_id = %s"
                    params.append(user_id)
                if status != "all":
                    query += " AND status = %s"
                    params.append(status)
                query += " ORDER BY created_at DESC LIMIT %s"
                params.append(limit)
                cur.execute(query, tuple(params))
                items = [_row_to_observation(r, tenant_id) for r in cur.fetchall()]
        return drop_lost_custody_observations(self, tenant_id, branch, items, status)

    def observation_watermark(self, tenant_id: str, branch: str = "main") -> tuple[Any, ...]:
        """Moves whenever an observation of the branch is added, changed or removed."""
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor() as cur:
                self._set_tenant(cur, db_tenant_id)
                self._ensure_observations_schema(cur)
                cur.execute(
                    "SELECT COUNT(*), COALESCE(SUM(version), 0), MAX(updated_at) "
                    "FROM observations WHERE tenant_id = %s AND branch = %s",
                    (db_tenant_id, branch),
                )
                return tuple(cur.fetchone())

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
        if branch == "main" and getattr(obs, "branch", None):
            branch = obs.branch
        else:
            obs.branch = branch
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._ensure_tenant_and_branch_cursor(
                    cur, tenant_id, branch, "protected"
                )
                self._ensure_observations_schema(cur)
                cur.execute(
                    "SELECT * FROM observations WHERE tenant_id = %s AND branch = %s AND subject = %s AND topic = %s "
                    "AND user_id = %s AND status = 'active' FOR UPDATE",
                    (db_tenant_id, branch, obs.subject, obs.topic, obs.user_id),
                )
                row = cur.fetchone()
                if row is not None:
                    existing_obs = _row_to_observation(row, tenant_id)
                    reconciled, is_contradiction = reconcile_observation(
                        existing_obs,
                        obs,
                        evidence_getter=lambda cid: self._get_evidence_with_cursor(
                            cur, tenant_id, cid, branch, db_tenant_id=db_tenant_id
                        ),
                    )
                    if is_contradiction:
                        existing_obs.status = "superseded"
                        existing_obs.superseded_by = reconciled.observation_id
                        self._observation_upsert_with_cursor(
                            cur, tenant_id, existing_obs, branch, db_tenant_id=db_tenant_id
                        )
                        self._observation_upsert_with_cursor(
                            cur, tenant_id, reconciled, branch, db_tenant_id=db_tenant_id
                        )
                    else:
                        self._observation_upsert_with_cursor(
                            cur, tenant_id, reconciled, branch, db_tenant_id=db_tenant_id
                        )
                    self._audit(
                        cur,
                        db_tenant_id,
                        obs.user_id or "system",
                        "observation_reconcile",
                        reconciled.observation_id,
                        {
                            "is_contradiction": is_contradiction,
                            "status": reconciled.status,
                        },
                        source="reconcile",
                    )
                    return reconciled, is_contradiction
                else:
                    self._observation_upsert_with_cursor(
                        cur, tenant_id, obs, branch, db_tenant_id=db_tenant_id
                    )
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._ensure_observations_schema(cur)
                cur.execute(
                    "SELECT * FROM observations WHERE tenant_id = %s AND branch = %s AND observation_id = %s",
                    (db_tenant_id, branch, observation_id),
                )
                row = cur.fetchone()
                if row is None:
                    return False
                version = row["version"] + 1
                # The vector is a derived copy of the retracted text; the column exists only with pgvector.
                emb = ", embedding = NULL" if self._column_exists(cur, "observations", "embedding") else ""
                cur.execute(
                    f"""
                    UPDATE observations SET status = 'retracted', standing = 0.0, version = %s, updated_at = now(){emb}
                    WHERE tenant_id = %s AND branch = %s AND observation_id = %s
                    """,
                    (version, db_tenant_id, branch, observation_id),
                )
                self._audit(
                    cur,
                    db_tenant_id,
                    actor,
                    "retract_observation",
                    observation_id,
                    {"reason": reason, "status": "retracted", "version": version},
                    source=actor,
                )
                return True

    def _scrub_automatic_knowledge(self, cur: Any, db_tenant_id: Any, branch: str,
                                   affected_cids: set[str] | None = None) -> None:
        from mnemosyne.knowledge_pages import scrub_automatic_pages
        self._ensure_knowledge_pages_schema(cur)
        cur.execute("SELECT * FROM knowledge_pages WHERE tenant_id = %s AND branch = %s FOR UPDATE",
                    (db_tenant_id, branch))
        records = [_row_to_knowledge_page(row).to_dict() for row in cur.fetchall()]
        emb = ", embedding = NULL" if self._column_exists(cur, "knowledge_pages", "embedding") else ""
        for row in scrub_automatic_pages(records, affected_cids):
            cur.execute("UPDATE knowledge_pages SET title = %s, path = %s, content_markdown = '', "
                        "source_evidence_cids = '{}', source_assertion_ids = '{}', source_observation_ids = '{}', "
                        f"maintenance = %s, version = %s, status = %s, updated_at = now(){emb} "
                        "WHERE tenant_id = %s AND branch = %s AND page_id = %s",
                        (row["title"], row["path"], self._jsonb(row["maintenance"]), row["version"],
                         row["status"], db_tenant_id, branch, row["page_id"]))

    def knowledge_source_batch(self, tenant_id: str, branch: str = "main", *,
                               collection: str = "assertions", after: str = "",
                               limit: int = 256, ids: list[str] | None = None,
                               user_id: str | None = None, entity_bearing: bool = False,
                               citing: str | None = None) -> list[dict[str, Any]]:
        """Bounded keyset scan with the same source representation as export. Preferences are tenant-wide."""
        _check_knowledge_source_scan(collection, limit, entity_bearing, citing)
        key = "encode(s.cid, 'hex')" if collection == "evidence" else "s.id::text"
        tenant_wide = collection == "preferences"
        args: list[Any] = [_stable_uuid("tenant", tenant_id), *([] if tenant_wide else [branch]), after]
        where = ""
        if ids is not None:
            if not ids:
                return []
            where = f" AND {key} = ANY(%s)"
            args.append(ids)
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
                      " AND (s.predicate = 'entity_alias' OR COALESCE(s.calibration->'entity_mentions', 'null'::jsonb)"
                      " NOT IN ('null'::jsonb, '[]'::jsonb, '{}'::jsonb, '\"\"'::jsonb, '0'::jsonb, 'false'::jsonb))")
        args.append(limit)
        select_cols = "s.*, t.name AS tenant_name"
        if collection == "assertions":
            select_cols = (
                "s.*, t.name AS tenant_name, "
                "COALESCE("
                "(SELECT ev.metadata->>'_external_user_id' FROM evidence ev "
                "WHERE ev.tenant_id = s.tenant_id AND ev.branch = s.branch "
                "AND ev.cid = ANY(s.source_evidence_cids) AND ev.metadata ? '_external_user_id' "
                "ORDER BY ev.created_at, ev.cid LIMIT 1), "
                "(SELECT ev.metadata->>'_external_user_id' FROM evidence ev "
                "WHERE ev.tenant_id = s.tenant_id AND ev.user_id = s.user_id "
                "AND ev.metadata ? '_external_user_id' "
                "ORDER BY ev.created_at, ev.cid LIMIT 1)"
                ") AS external_user_id"
            )
        elif tenant_wide:  # the same user lookup as export_tenant
            select_cols = (
                "s.*, t.name AS tenant_name, "
                "(SELECT ev.metadata->>'_external_user_id' FROM evidence ev "
                "WHERE ev.tenant_id = s.tenant_id AND ev.cid = ANY(s.source_evidence_cids) "
                "ORDER BY ev.created_at, ev.cid LIMIT 1) AS external_user_id"
            )
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, _stable_uuid("tenant", tenant_id))
                cur.execute(f"SELECT {select_cols} FROM {collection} s "
                            f"JOIN tenants t ON t.id = s.tenant_id WHERE s.tenant_id = %s "
                            f"{'' if tenant_wide else 'AND s.branch = %s '}AND {key} > %s{where} ORDER BY {key} LIMIT %s",
                            args)
                rows = cur.fetchall()
        parser = {"assertions": _row_to_assertion, "evidence": lambda row: _row_to_evidence(row, bytes(row["cid"]).hex()),
                  "relations": lambda row: _row_to_relation(row, tenant_id),
                  "preferences": lambda row: _row_to_preference(row, tenant_id)}[collection]
        return [parser(row).to_dict() for row in rows]

    def scoped_relation_ids(self, tenant_id: str, branch: str) -> set[str]:
        """Branch relation ids for capture-time formation, without a tenant export."""
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor() as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    "SELECT id::text FROM relations WHERE tenant_id = %s AND branch = %s",
                    (db_tenant_id, branch),
                )
                return {row[0] for row in cur.fetchall()}

    def scoped_user_evidence(self, tenant_id: str, branch: str, user_id: str, *,
                             session_only: bool = False, session_id: str | None = None) -> list[dict[str, Any]]:
        """Unerased user-actor evidence of one user (of one session with ``session_only``),
        same row shape as the export."""
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        session_clause, args = "", [db_tenant_id, branch, _stable_uuid("user", user_id)]
        if session_only:
            session_clause = " AND e.session_id IS NOT DISTINCT FROM %s::uuid"
            args.append(_stable_uuid("session", session_id) if session_id else None)
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                cur.execute(
                    "SELECT e.*, t.name AS tenant_name FROM evidence e "
                    "JOIN tenants t ON t.id = e.tenant_id WHERE e.tenant_id = %s AND e.branch = %s "
                    "AND e.user_id = %s AND e.actor = 'user' AND e.erased = false" + session_clause,
                    args,
                )
                rows = cur.fetchall()
        return [_row_to_evidence(row, _bytes_to_cid(row["cid"])).to_dict() for row in rows]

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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        inside_guard = self._active_mental_model_connection(tenant_id) is not None
        if not inside_guard:
            self.ensure_tenant_and_branch(tenant_id, branch, "protected")
        verify_knowledge_page_acyclic_custody(
            kp,
            get_observation=lambda oid: self.observation_get(
                tenant_id, oid, branch=branch, validate_custody=False
            ),
            get_evidence=lambda cid: self.get_evidence(tenant_id, cid, branch=branch),
        )
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                if not inside_guard:
                    self._ensure_knowledge_pages_schema(cur)
                cur.execute(
                    "SELECT page_id FROM knowledge_pages WHERE tenant_id = %s AND branch = %s AND path = %s "
                    "AND user_id = %s AND status NOT IN ('retired', 'archived')",
                    (db_tenant_id, branch, kp.path, kp.user_id),
                )
                if cur.fetchone() is not None:
                    raise KnowledgePageConflict(
                        f"KnowledgePage already exists at path '{kp.path}'"
                    )
                cur.execute(
                    "SELECT page_id FROM knowledge_pages WHERE tenant_id = %s AND branch = %s AND page_id = %s",
                    (db_tenant_id, branch, kp.page_id),
                )
                if cur.fetchone() is not None:
                    raise KnowledgePageConflict(
                        f"KnowledgePage already exists with page_id '{kp.page_id}'"
                    )
                cur.execute(
                    """
                    INSERT INTO knowledge_pages (
                        tenant_id, branch, page_id, user_id, path, title, content_markdown,
                        source_observation_ids, source_assertion_ids, source_evidence_cids,
                        tags, version, status, trust_tier, sensitivity, access_policy, maintenance
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        db_tenant_id,
                        branch,
                        kp.page_id,
                        kp.user_id,
                        kp.path,
                        kp.title,
                        kp.content_markdown,
                        list(kp.source_observation_ids),
                        list(kp.source_assertion_ids),
                        list(kp.source_evidence_cids),
                        self._jsonb(kp.tags),
                        kp.version,
                        kp.status,
                        kp.trust_tier,
                        kp.sensitivity,
                        self._jsonb(kp.access_policy),
                        self._jsonb(kp.maintenance),
                    ),
                )
                self._audit(
                    cur,
                    db_tenant_id,
                    kp.user_id or "system",
                    "create_knowledge_page",
                    kp.page_id,
                    {"path": kp.path, "title": kp.title, "version": kp.version},
                    source=kp.user_id or "system",
                    trust_tier=kp.trust_tier,
                )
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        inside_guard = self._active_mental_model_connection(tenant_id) is not None
        if not inside_guard:
            self.ensure_tenant_and_branch(tenant_id, branch, "protected")
        verify_knowledge_page_acyclic_custody(
            kp,
            get_observation=lambda oid: self.observation_get(
                tenant_id, oid, branch=branch, validate_custody=False
            ),
            get_evidence=lambda cid: self.get_evidence(tenant_id, cid, branch=branch),
        )
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                if not inside_guard:
                    self._ensure_knowledge_pages_schema(cur)
                cur.execute(
                    "SELECT * FROM knowledge_pages WHERE tenant_id = %s AND branch = %s AND page_id = %s FOR UPDATE",
                    (db_tenant_id, branch, kp.page_id),
                )
                row = cur.fetchone()
                if row is None:
                    raise CustodyNotFoundError(
                        f"KnowledgePage '{kp.page_id}' not found"
                    )
                current = _row_to_knowledge_page(row, tenant_id)
                if expected_version is not None and current.version != expected_version:
                    raise KnowledgePageConflict(
                        f"Version conflict: expected {expected_version}, got {current.version}"
                    )
                if (kp.path, kp.user_id) != (current.path, current.user_id):
                    cur.execute(
                        "SELECT page_id FROM knowledge_pages WHERE tenant_id = %s AND branch = %s AND path = %s "
                        "AND user_id = %s AND page_id != %s AND status NOT IN ('retired', 'archived')",
                        (db_tenant_id, branch, kp.path, kp.user_id, kp.page_id),
                    )
                    if cur.fetchone() is not None:
                        raise KnowledgePageConflict(
                            f"KnowledgePage already exists at path '{kp.path}'"
                        )
                new_version = current.version + 1
                if row.get("embedding") is not None and (kp.title, kp.content_markdown) != (
                    current.title, current.content_markdown
                ):
                    # The stored vector embeds the old title/content.
                    cur.execute(
                        "UPDATE knowledge_pages SET embedding = NULL "
                        "WHERE tenant_id = %s AND branch = %s AND page_id = %s",
                        (db_tenant_id, branch, kp.page_id),
                    )
                cur.execute(
                    """
                    UPDATE knowledge_pages SET
                        user_id = %s, path = %s, title = %s, content_markdown = %s,
                        source_observation_ids = %s, source_assertion_ids = %s, source_evidence_cids = %s,
                        tags = %s, version = %s, status = %s, trust_tier = %s, sensitivity = %s,
                        access_policy = %s, maintenance = %s, updated_at = now()
                    WHERE tenant_id = %s AND branch = %s AND page_id = %s
                    RETURNING *
                    """,
                    (
                        kp.user_id,
                        kp.path,
                        kp.title,
                        kp.content_markdown,
                        list(kp.source_observation_ids),
                        list(kp.source_assertion_ids),
                        list(kp.source_evidence_cids),
                        self._jsonb(kp.tags),
                        new_version,
                        kp.status,
                        kp.trust_tier,
                        kp.sensitivity,
                        self._jsonb(kp.access_policy),
                        self._jsonb(kp.maintenance),
                        db_tenant_id,
                        branch,
                        kp.page_id,
                    ),
                )
                updated_row = cur.fetchone()
                self._audit(
                    cur,
                    db_tenant_id,
                    kp.user_id or "system",
                    "update_knowledge_page",
                    kp.page_id,
                    {"path": kp.path, "title": kp.title, "version": new_version},
                    source=kp.user_id or "system",
                    trust_tier=kp.trust_tier,
                )
                return _row_to_knowledge_page(updated_row, tenant_id)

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

        db_tenant_id = _stable_uuid("tenant", tenant_id)
        inside_guard = self._active_mental_model_connection(tenant_id) is not None
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                if not inside_guard:
                    self._ensure_knowledge_pages_schema(cur)
                row = None
                if actual_page_id is not None:
                    # Another owner's page reads as missing; an unowned page is tenant-shared.
                    owner_sql, owner_args = ("", ()) if user_id is None else (" AND user_id IN (%s, '')", (user_id,))
                    cur.execute(
                        "SELECT * FROM knowledge_pages WHERE tenant_id = %s AND branch = %s AND page_id = %s"
                        + owner_sql,
                        (db_tenant_id, actual_branch, actual_page_id, *owner_args),
                    )
                    row = cur.fetchone()
                elif actual_path is not None:
                    norm = validate_knowledge_page_path(actual_path)
                    # With an owner: their own page first, else the tenant-shared one.
                    owner_sql, owner_args = (
                        ("", ()) if user_id is None
                        else (" AND user_id IN (%s, '') ORDER BY user_id = '' LIMIT 1", (user_id,))
                    )
                    cur.execute(
                        "SELECT * FROM knowledge_pages WHERE tenant_id = %s AND branch = %s AND path = %s "
                        "AND status NOT IN ('retired', 'archived')" + owner_sql,
                        (db_tenant_id, actual_branch, norm, *owner_args),
                    )
                    row = cur.fetchone()
                if row is None:
                    return None
                page = _row_to_knowledge_page(row, tenant_id)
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
                                tenant_id,
                                oid,
                                branch=actual_branch,
                                validate_custody=False,
                            ),
                            get_evidence=lambda cid: self.get_evidence(
                                tenant_id, cid, branch=actual_branch
                            ),
                        )
                    except Exception:
                        page.status = "stale"
                        cur.execute(
                            "UPDATE knowledge_pages SET status = 'stale', updated_at = now() WHERE tenant_id = %s AND branch = %s AND page_id = %s",
                            (db_tenant_id, actual_branch, page.page_id),
                        )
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        inside_guard = self._active_mental_model_connection(tenant_id) is not None
        with self._mental_model_connection(tenant_id) as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                if not inside_guard:
                    self._ensure_knowledge_pages_schema(cur)
                query = (
                    "SELECT * FROM knowledge_pages WHERE tenant_id = %s AND branch = %s"
                )
                params: list[Any] = [db_tenant_id, branch]
                if status != "all":
                    query += " AND status = %s"
                    params.append(status)
                if user_id is not None:
                    query += " AND user_id IN (%s, '')"
                    params.append(user_id)
                # Filter before LIMIT so other pages never take the slots (Local parity).
                if tags:
                    query += " AND tags @> %s::jsonb"
                    params.append(json.dumps(list(tags)))
                prefix = folder or path_prefix
                if prefix is not None and prefix.isascii():
                    exact = prefix.strip().lower()
                    like = (exact.rstrip("/") + "/").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    query += " AND (lower(path) LIKE %s ESCAPE '\\' OR lower(path) = %s)"
                    params += [like + "%", exact]
                query += " ORDER BY path ASC LIMIT %s"
                params.append(limit)
                cur.execute(query, tuple(params))
                pages = [_row_to_knowledge_page(r, tenant_id) for r in cur.fetchall()]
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
        db_tenant_id = _stable_uuid("tenant", tenant_id)
        with self.connect() as conn:
            with conn.cursor(row_factory=self._psycopg.rows.dict_row) as cur:
                self._set_tenant(cur, db_tenant_id)
                self._ensure_knowledge_pages_schema(cur)
                new_version = page.version + 1
                emb = ", embedding = NULL" if self._column_exists(cur, "knowledge_pages", "embedding") else ""
                cur.execute(
                    f"UPDATE knowledge_pages SET status = 'archived', version = %s, updated_at = now(){emb} "
                    "WHERE tenant_id = %s AND branch = %s AND page_id = %s",
                    (new_version, db_tenant_id, branch, page.page_id),
                )
                self._audit(
                    cur,
                    db_tenant_id,
                    actor,
                    "archive_knowledge_page",
                    page.page_id,
                    {"status": "archived", "version": new_version, "reason": reason},
                    source=actor,
                )
                return True


def _cid_to_bytes(cid: str) -> bytes:
    return bytes.fromhex(cid.removeprefix("cidv1:"))


def _cid_bytes_or_none(cid: str | None) -> bytes | None:
    if not cid or not isinstance(cid, str):
        return None
    value = cid.removeprefix("cidv1:")
    try:
        return bytes.fromhex(value)
    except ValueError:
        return None


def _partition_embed(provider: Any, text: str, partition: str) -> list[float]:
    """Embed text with cache admission matched to its vector partition.

    Non-public partitions mirror the SqliteEngine A1 cache-admission rule:
    sensitivity-tiered text never enters the shared HTTP embedding caches.
    Providers without a cache-bypassing path fall back to plain embed.
    """
    if partition != "public":
        sensitive = getattr(provider, "embed_sensitive", None)
        if sensitive is not None:
            return list(sensitive(text))
    return list(provider.embed(text))


def _vector_literal(vector: list[float]) -> str:
    return "[" + ",".join(f"{value:.8g}" for value in vector) + "]"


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
    raw = value.tobytes() if isinstance(value, memoryview) else value
    return raw.hex()


def _cid_list_to_bytes(cids: list[str]) -> list[bytes]:
    return [_cid_to_bytes(cid) for cid in cids]


def _bytes_list_to_cids(values: list[bytes] | None) -> list[str]:
    if not values:
        return []
    return [_bytes_to_cid(value) for value in values]


def _graph_ppr_seed_hash(seed_set: set[str]) -> str:
    return _shared_graph_ppr_seed_hash(seed_set)


def _graph_ppr_as_of_key(as_of: datetime | None, moment: datetime) -> str:
    return _shared_graph_ppr_as_of_key(
        as_of, moment, none_key="current", fixed_width=False
    )


def _metadata_source_cids(metadata: dict[str, Any]) -> set[str]:
    return _shared_metadata_source_cids(metadata)


def _derived_evidence_forget_plan(
    cid: str,
    candidates: list[tuple[bytes, dict[str, Any]]],
    *,
    legal_blind: bool = False,
    source_types: Mapping[str, str] | None = None,
) -> tuple[list[bytes], list[str], dict[bytes, dict[str, Any]]]:
    return derived_evidence_forget_plan_bytes(
        cid,
        candidates,
        legal_blind=legal_blind,
        source_types=source_types,
        bytes_to_cid=_bytes_to_cid,
    )


def _trim_metadata_source_cids(
    metadata: dict[str, Any],
    affected_cids: set[str],
    *,
    source_type: str = "",
) -> dict[str, Any]:
    return _shared_trim_metadata_source_cids(
        metadata, affected_cids, source_type=source_type
    )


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


def _dedupe_hits(hits: list[Hit]) -> list[Hit]:
    by_id: dict[tuple[str, str], Hit] = {}
    for hit in hits:
        key = (hit.kind, hit.id)
        if key not in by_id or hit.score > by_id[key].score:
            by_id[key] = hit
    return list(by_id.values())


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
    }


def _row_to_evidence(row: dict[str, Any], cid: str) -> Evidence:
    metadata = dict(row["metadata"] or {})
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


def _row_to_assertion(row: dict[str, Any]) -> Assertion:
    return Assertion(
        id=str(row["id"]),
        tenant_id=str(row.get("tenant_name") or row["tenant_id"]),
        user_id=str(row.get("external_user_id") or row["user_id"])
        if row["user_id"]
        else None,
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
        user_id=str(row.get("external_user_id") or row["user_id"]),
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
    tid = tenant_id or str(row.get("tenant_name") or row["tenant_id"])
    proof_quotes_raw = row.get("proof_quotes") or []
    if isinstance(proof_quotes_raw, str):
        proof_quotes_raw = json.loads(proof_quotes_raw)
    proof_quotes = [
        ProofQuote.from_dict(q) if isinstance(q, dict) else q for q in proof_quotes_raw
    ]

    contradiction_history_raw = row.get("contradiction_history") or []
    if isinstance(contradiction_history_raw, str):
        contradiction_history_raw = json.loads(contradiction_history_raw)
    contradiction_history = [
        ContradictionSnapshot.from_dict(c) if isinstance(c, dict) else c
        for c in contradiction_history_raw
    ]

    source_cids = list(row.get("source_evidence_cids") or [])
    policy = row.get("access_policy") or {}
    if isinstance(policy, str):
        policy = json.loads(policy)

    return Observation(
        tenant_id=tid,
        branch=row["branch"],
        observation_id=row["observation_id"],
        user_id=str(row["user_id"]),
        subject=row["subject"],
        topic=row["topic"],
        content=row["content"],
        proof_quotes=proof_quotes,
        source_evidence_cids=source_cids,
        independent_source_count=int(row["independent_source_count"]),
        corroboration_velocity=float(row["corroboration_velocity"]),
        contradiction_history=contradiction_history,
        freshness_watermark=dt_to_json(row["freshness_watermark"])
        if row.get("freshness_watermark")
        else None,
        standing=float(row["standing"]),
        salience=float(row["salience"]),
        access_velocity=float(row["access_velocity"]),
        access_count=int(row["access_count"]),
        last_accessed_at=parse_dt(row.get("last_accessed_at")),
        status=row["status"],
        superseded_by=row.get("superseded_by"),
        version=int(row["version"]),
        trust_tier=int(row["trust_tier"]),
        sensitivity=int(row["sensitivity"]),
        access_policy=dict(policy),
        created_at=parse_dt(row.get("created_at")) or utc_now(),
        updated_at=parse_dt(row.get("updated_at")) or utc_now(),
    )


def _row_to_knowledge_page(
    row: dict[str, Any], tenant_id: str | None = None
) -> KnowledgePage:
    tid = tenant_id or str(row.get("tenant_name") or row["tenant_id"])
    tags_raw = row.get("tags") or []
    if isinstance(tags_raw, str):
        tags_raw = json.loads(tags_raw)
    policy = row.get("access_policy") or {}
    if isinstance(policy, str):
        policy = json.loads(policy)

    return KnowledgePage(
        tenant_id=tid,
        branch=row["branch"],
        page_id=row["page_id"],
        user_id=str(row.get("user_id") or ""),
        path=row["path"],
        title=row["title"],
        content_markdown=row["content_markdown"],
        source_observation_ids=list(row.get("source_observation_ids") or []),
        source_assertion_ids=list(row.get("source_assertion_ids") or []),
        source_evidence_cids=list(row.get("source_evidence_cids") or []),
        tags=list(tags_raw),
        version=int(row["version"]),
        status=row["status"],
        trust_tier=int(row["trust_tier"]),
        sensitivity=int(row["sensitivity"]),
        access_policy=dict(policy),
        maintenance=dict(row.get("maintenance") or {}),
        created_at=parse_dt(row.get("created_at")) or utc_now(),
        updated_at=parse_dt(row.get("updated_at")) or utc_now(),
    )

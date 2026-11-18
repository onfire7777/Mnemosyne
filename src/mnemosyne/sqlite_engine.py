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
import math
import re
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping, Sequence


from mnemosyne import text as text_kernels
from mnemosyne.assertion_semantics import assertion_predicate_key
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
from mnemosyne.calibration import CalibrationSet
from mnemosyne.engine import (
    _CANDIDATE_MEMO_SIZE,
    _clone_candidate_hit,
    _to_utc_opt,
    _evaluate_trigger,
    Intention,
    LocalMemoryEngine,
    ProspectiveOperatingPoint,
    TriggerEvaluationContext,
    WorkingMemoryItem,
    _candidate_memo_enabled,
    _merge_relation_overlap_component,
    _normalise_privacy_tags,
    _privacy_backfill_access_policy,
    _privacy_backfill_controls,
    _privacy_backfill_metadata,
    _advance_intention_after_fire,
    prepare_intention_cancel,
    _is_replayed_evaluation,
    prepare_intention_update,
    canonicalize_intention,
    intention_audit_context,
    intention_audit_diff,
    validate_intention_retry,
    intention_fire_receipt_id,
    validate_intention_dependencies,
    validate_intention_evaluation_inputs,
    validate_intention_provenance_claim,
    trimmed_calibration,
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
    json_copy as copy_model_json,
    model_key,
    prepare_save as prepare_model_save,
)
from mnemosyne.models import (
    Assertion,
    Contradiction,
    Evidence,
    Hit,
    Justification,
    MergeReport,
    Preference,
    Relation,
    RetrievalResult,
    dt_to_json,
    parse_dt,
    utc_now,
)
from mnemosyne.observations import (
    Observation,
    compute_dynamic_standing,
    compute_independent_source_count,
    reconcile_observation,
    verify_observation_proof_quotes,
)
from mnemosyne.knowledge_pages import (
    CustodyNotFoundError,
    KnowledgePage,
    KnowledgePageConflict,
    render_knowledge_page_markdown,
    validate_knowledge_page_path,
    verify_knowledge_page_acyclic_custody,
)
from mnemosyne.observability import MetricsRegistry
from mnemosyne.pipeline import run_retrieval_pipeline
from mnemosyne.policy import OperatingPolicy
from mnemosyne.privacy import ErasureMode
from mnemosyne.projections import ProjectionRegistry, ProjectionSpec
from mnemosyne.retrieval import (
    derived_evidence_readable,
    filter_derived_adapter_hits,
    read_evidence_for_context,
    HashingEmbeddingProvider,
    LocalSimilarityReranker,
    RetrievalAdapters,
    embed_query,
    is_raptor_summary_item,
    validate_adapter_hit_scope,
)
from mnemosyne.security import TrustTier
from mnemosyne.sqlite_schema import (
    ENSURE_STATEMENTS,
    PRAGMA_STATEMENTS,
    SCHEMA_VERSION,
    json_text,
    pack_embedding,
    unpack_embedding,
)
from mnemosyne.standing import (
    SELF_GENERATED_CEILING,
    standing_erasure_cascade_report,
)
from mnemosyne.text import SparseCosine, cosine, lexical_score, tokenize
from mnemosyne.workspace import self_generation_budget_report, source_backed_summary


LEXICAL_BACKEND = "sqlite-fts5"
GRAPH_BACKEND = "sqlite-cached-ppr"

# A query token is FTS5-safe when it is a bare word under the unicode61
# tokenizer (which we configure with ``tokenchars '_'`` so ``_`` counts too).
_FTS_SAFE_TOKEN = re.compile(r"[a-z0-9_]+")
_WORKING_MEMORY_KINDS = {
    "active_goal",
    "current_plan",
    "active_constraint",
    "constraint",
    "unresolved_question",
    "tool_result",
    "recent_tool_result",
    "intermediate_conclusion",
    "conversation_turn",
}


def _normalize_working_json(value: Any, *, path: str) -> Any:
    """Return plain finite JSON data without invoking caller-defined hooks."""

    if value is None or type(value) in {bool, int, str}:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError(f"{path} must contain finite JSON numbers")
        return value
    if type(value) is list:
        return [
            _normalize_working_json(item, path=f"{path}[{index}]")
            for index, item in enumerate(value)
        ]
    if type(value) is dict:
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError(f"{path} keys must be strings")
            normalized[key] = _normalize_working_json(item, path=f"{path}.{key}")
        return normalized
    raise ValueError(f"{path} must contain JSON data only")


def fts_safe_query(tokens: list[str]) -> bool:
    """True IFF every query token is unicode61-safe (``[a-z0-9_]+`` after
    :func:`mnemosyne.text.tokenize`).

    Rationale (tokenizer-mismatch): the ``evidence_fts`` index tokenizes with
    unicode61 (``tokenchars '_'``), which splits on ``:+./-`` — characters the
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
    payload = json.dumps(sorted(seed_set), separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _graph_ppr_as_of_key(as_of: datetime | None, moment: datetime) -> str:
    """Cache partition key for the as-of dimension: ``"live"`` for a ``None``
    as_of (the common ``now()`` traversal) else the fixed-width ``dt_to_json``
    moment (never compared lexically as a window bound — the DATETIME HAZARD)."""
    return "live" if as_of is None else dt_to_json(moment)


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


_EVIDENCE_INSERT = """
INSERT INTO evidence (
    tenant_id, branch, cid, user_id, actor, source_type, content,
    source_identity, session_id, metadata, content_pointer, modality,
    embedding, signed_provenance, trust_tier, capability_tags, sensitivity,
    access_policy, created_at, erased, document_segment_id, retired_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

# Branch row-copy variant: evidence keeps its cid, so an INSERT OR IGNORE on the
# unique key (tenant_id, branch, cid) is the idempotent copy (T6 handoff).
_EVIDENCE_INSERT_OR_IGNORE = _EVIDENCE_INSERT.replace(
    "INSERT INTO", "INSERT OR IGNORE INTO", 1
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
        pack_embedding(ev.embedding),
        None if ev.signed_provenance is None else json_text(ev.signed_provenance),
        int(ev.trust_tier),
        json_text(ev.capability_tags),
        int(ev.sensitivity),
        json_text(ev.access_policy),
        dt_to_json(ev.created_at),
        int(bool(ev.erased)),
        ev.document_segment_id,
        dt_to_json(ev.retired_at),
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


class _EvidenceRowWithBlob:
    """A ``sqlite3.Row`` of evidence read without its ``embedding`` column, plus that BLOB."""
    __slots__ = ("_row", "_blob")

    def __init__(self, row: sqlite3.Row, blob: bytes | None):
        self._row = row
        self._blob = blob

    def __getitem__(self, key: str) -> Any:
        return self._blob if key == "embedding" else self._row[key]

    def keys(self) -> list[str]:
        return [*self._row.keys(), "embedding"]


def _evidence_from_row(row: sqlite3.Row) -> Evidence:
    """Rehydrate an evidence row through the exact model constructor."""
    signed_provenance = row["signed_provenance"]
    return Evidence.from_dict(
        {
            "tenant_id": row["tenant_id"],
            "user_id": row["user_id"],
            "actor": row["actor"],
            "source_type": row["source_type"],
            "content": row["content"],
            "source_identity": row["source_identity"],
            "document_segment_id": row["document_segment_id"]
            if "document_segment_id" in row.keys()
            else None,
            "retired_at": row["retired_at"] if "retired_at" in row.keys() else None,
            "session_id": row["session_id"],
            "metadata": json.loads(row["metadata"]),
            "content_pointer": row["content_pointer"],
            "modality": row["modality"],
            "embedding": unpack_embedding(row["embedding"]),
            "signed_provenance": None
            if signed_provenance is None
            else json.loads(signed_provenance),
            "trust_tier": row["trust_tier"],
            "capability_tags": json.loads(row["capability_tags"]),
            "sensitivity": row["sensitivity"],
            "access_policy": json.loads(row["access_policy"]),
            "branch": row["branch"],
            "cid": row["cid"],
            "created_at": row["created_at"],
            "erased": bool(row["erased"]),
        }
    )


def _assertion_from_row(row: sqlite3.Row) -> Assertion:
    """Rehydrate an assertion row through ``Assertion.from_dict`` (Task-5 writers
    populate these columns; Task-3 export reads them so exports stay complete)."""
    return Assertion.from_dict(
        {
            "tenant_id": row["tenant_id"],
            "branch": row["branch"],
            "id": row["id"],
            "user_id": row["user_id"],
            "subject": row["subject"],
            "predicate": row["predicate"],
            "object": row["object"],
            "scope": json.loads(row["scope"]),
            "confidence": row["confidence"],
            "calibration": json.loads(row["calibration"]),
            "valid_from": row["valid_from"],
            "valid_to": row["valid_to"],
            "transaction_time": row["transaction_time"],
            "expired_at": row["expired_at"],
            "justification_id": row["justification_id"],
            "source_evidence_cids": json.loads(row["source_evidence_cids"]),
            "status": row["status"],
            "version": row["version"],
            "superseded_by": row["superseded_by"],
            "trust_tier": row["trust_tier"],
            "sensitivity": row["sensitivity"],
            "access_policy": json.loads(row["access_policy"]),
            "last_accessed": row["last_accessed"],
            "access_count": row["access_count"],
        }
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


def _knowledge_page_from_row(row: sqlite3.Row) -> KnowledgePage:
    """Rehydrate a knowledge page row through ``KnowledgePage.from_dict``."""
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
            "maintenance": json.loads(row["maintenance"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
    )


_WORKING_FIELDS = (
    "item_id",
    "tenant_id",
    "session_id",
    "user_id",
    "agent_id",
    "kind",
    "task_id",
    "content",
    "created_at",
    "expires_at",
    "evidence_ids",
    "trust_tier",
    "access_policy",
    "metadata",
    "capability_tags",
    "sensitivity",
    "salience",
    "access_count",
    "last_accessed_at",
    "status",
    "expired_at",
    "superseded_by",
)


def _working_datetime(value: Any, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"working-memory {field_name} must be timezone-aware")
    return value.astimezone(UTC)


def _working_payload(item: Any) -> dict[str, Any]:
    """Extract and canonicalize a parent-lane WorkingMemoryItem for SQL."""
    values = {name: getattr(item, name, None) for name in _WORKING_FIELDS}
    required_strings = (
        "item_id",
        "tenant_id",
        "session_id",
        "user_id",
        "agent_id",
        "kind",
        "task_id",
        "content",
    )
    for name in required_strings:
        if type(values[name]) is not str or not values[name].strip():
            raise ValueError(f"working-memory {name} must be a non-empty string")
    if type(values["kind"]) is not str or values["kind"] not in _WORKING_MEMORY_KINDS:
        raise ValueError(f"unsupported working-memory kind: {values['kind']!r}")
    created_at = _working_datetime(values["created_at"], "created_at")
    expires_at = _working_datetime(values["expires_at"], "expires_at")
    if expires_at <= created_at:
        raise ValueError("working-memory expires_at must be after created_at")
    if expires_at - created_at > timedelta(hours=24):
        raise ValueError("working-memory TTL cannot exceed 24 hours")
    status = values["status"]
    if type(status) is not str:
        raise ValueError(f"unsupported working-memory status: {status!r}")
    if status not in {"active", "expired"}:
        raise ValueError(f"unsupported working-memory status: {status!r}")
    expired_at = values["expired_at"]
    if expired_at is not None:
        expired_at = _working_datetime(expired_at, "expired_at")
    if status == "active" and expired_at is not None:
        raise ValueError("active working items cannot have expired_at")
    evidence_ids = values["evidence_ids"]
    if type(evidence_ids) is not list or not evidence_ids:
        raise ValueError("working-memory evidence_ids must be a non-empty list")
    if any(type(cid) is not str or not cid.strip() for cid in evidence_ids):
        raise ValueError("working-memory evidence_ids must contain non-empty strings")
    if len(set(evidence_ids)) != len(evidence_ids):
        raise ValueError("working-memory evidence_ids must not contain duplicates")
    trust_tier = values["trust_tier"]
    if type(trust_tier) is not int or isinstance(trust_tier, bool):
        raise ValueError("working-memory trust_tier must be an integer")
    if (
        not int(TrustTier.DIRECT_USER)
        <= trust_tier
        <= int(TrustTier.UNTRUSTED_EXTERNAL)
    ):
        raise ValueError("working-memory trust_tier is out of range")
    access_policy = validate_access_policy(
        values["access_policy"],
        tenant_id=values["tenant_id"],
        location="working_memory.access_policy",
    )
    metadata = values["metadata"]
    capability_tags = values["capability_tags"] or []
    if type(capability_tags) is not list or any(
        type(tag) is not str or not tag.strip() for tag in capability_tags
    ):
        raise ValueError(
            "working-memory capability_tags must be a list of non-empty strings"
        )
    if len(set(capability_tags)) != len(capability_tags):
        raise ValueError("working-memory capability_tags must not contain duplicates")
    sensitivity = values["sensitivity"]
    if type(sensitivity) is not int or isinstance(sensitivity, bool) or sensitivity < 0:
        raise ValueError("working-memory sensitivity must be a non-negative integer")

    salience = values.get("salience", 0.5)
    if (
        type(salience) not in {int, float}
        or isinstance(salience, bool)
        or not math.isfinite(float(salience))
    ):
        raise ValueError("working-memory salience must be a finite float")
    if not (0.0 <= float(salience) <= 1.0):
        raise ValueError("working-memory salience must be between 0.0 and 1.0")
    salience = float(salience)

    access_count = values.get("access_count", 0)
    if (
        type(access_count) is not int
        or isinstance(access_count, bool)
        or access_count < 0
    ):
        raise ValueError("working-memory access_count must be a non-negative integer")

    last_accessed_at = values.get("last_accessed_at")
    if last_accessed_at is not None:
        last_accessed_at = _working_datetime(last_accessed_at, "last_accessed_at")
        if last_accessed_at < created_at:
            raise ValueError(
                "working-memory last_accessed_at cannot precede created_at"
            )
        if last_accessed_at > expires_at:
            raise ValueError("working-memory last_accessed_at cannot exceed expires_at")

    superseded_by = values.get("superseded_by")
    if superseded_by is not None:
        if type(superseded_by) is not str or not superseded_by.strip():
            raise ValueError("working-memory superseded_by must be a non-empty string")
    if status == "active" and superseded_by is not None:
        raise ValueError("active working items cannot have superseded_by")

    evidence_ids = _normalize_working_json(
        evidence_ids, path="working_memory.evidence_ids"
    )
    access_policy = _normalize_working_json(
        access_policy, path="working_memory.access_policy"
    )
    metadata = _normalize_working_json(metadata, path="working_memory.metadata")
    if type(evidence_ids) is not list or type(access_policy) is not dict:
        raise ValueError(
            "working-memory evidence_ids and access_policy have invalid JSON shapes"
        )
    if type(metadata) is not dict:
        raise ValueError("working-memory metadata must be a JSON object")
    return {
        "item_id": values["item_id"],
        "tenant_id": values["tenant_id"],
        "session_id": values["session_id"],
        "user_id": values["user_id"],
        "agent_id": values["agent_id"],
        "kind": values["kind"],
        "task_id": values["task_id"],
        "content": values["content"],
        "created_at": created_at,
        "expires_at": expires_at,
        "evidence_ids": evidence_ids,
        "trust_tier": trust_tier,
        "access_policy": access_policy,
        "metadata": metadata,
        "capability_tags": list(capability_tags),
        "sensitivity": sensitivity,
        "salience": salience,
        "access_count": access_count,
        "last_accessed_at": last_accessed_at,
        "status": status,
        "expired_at": expired_at,
        "superseded_by": superseded_by,
    }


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


def _working_from_payload(payload: dict[str, Any]) -> Any:
    return WorkingMemoryItem.from_dict(copy.deepcopy(payload))


def _working_from_values(values: dict[str, Any]) -> Any:
    return _working_from_payload(
        {
            **_working_snapshot(values),
            "status": values["status"],
            "expired_at": dt_to_json(values["expired_at"]),
            "superseded_by": values.get("superseded_by"),
        }
    )


def _working_snapshot(values: dict[str, Any]) -> dict[str, Any]:
    return {
        "item_id": values["item_id"],
        "tenant_id": values["tenant_id"],
        "session_id": values["session_id"],
        "user_id": values["user_id"],
        "agent_id": values["agent_id"],
        "kind": values["kind"],
        "task_id": values["task_id"],
        "content": values["content"],
        "created_at": values["created_at"].isoformat(),
        "expires_at": values["expires_at"].isoformat(),
        "evidence_ids": copy.deepcopy(values["evidence_ids"]),
        "trust_tier": values["trust_tier"],
        "access_policy": copy.deepcopy(values["access_policy"]),
        "metadata": copy.deepcopy(values["metadata"]),
        "capability_tags": list(values["capability_tags"]),
        "sensitivity": values["sensitivity"],
        "salience": float(values.get("salience", 0.5)),
        "access_count": int(values.get("access_count", 0)),
        "last_accessed_at": values["last_accessed_at"].isoformat()
        if values.get("last_accessed_at")
        else None,
    }


def _working_audit_diff(
    values: dict[str, Any], *, status: str, sweep: datetime | None = None
) -> dict[str, Any]:
    snapshot = _working_snapshot(values)
    diff: dict[str, Any] = {
        "tenant_id": values["tenant_id"],
        "item_id": values["item_id"],
        "session_id": values["session_id"],
        "deadline": values["expires_at"].isoformat(),
        "status": status,
        "evidence_ids": copy.deepcopy(values["evidence_ids"]),
        "working_digest": content_cid("working_memory", snapshot),
    }
    if sweep is not None:
        diff["sweep"] = sweep.isoformat()
    return diff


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


class SqliteEngine:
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
            tuple[Any, ...], tuple[LocalMemoryEngine, dict[str, bytes | None]]
        ] = OrderedDict()
        # Evidence embedding BLOBs by tenant -> (source revision, {(branch, cid): blob}).
        # Reading every BLOB dominated each hydration; the memory_source_changes log
        # names every evidence row changed since a revision, so only those are re-read
        # (see _evidence_rows). Same kill-switch as the scan-oracle memo.
        self._evidence_blob_cache: dict[str, tuple[int, dict[tuple[str, str], bytes | None]]] = {}
        self._source_log_ready: dict[str, bool] = {}
        # Graph-scope and scan-scope oracles, kept current from the same change log
        # (see _graph_oracle / _scan_oracle). Each refresh builds a new oracle.
        self._graph_oracle_memo: dict[tuple[Any, ...], dict[str, Any]] = {}
        self._scan_oracle_entries: dict[tuple[Any, ...], dict[str, Any]] = {}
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
                self._validate_tenant_file_owner(cached, tenant_id)
                return cached
            existed = path.exists()
            conn = sqlite3.connect(
                path, check_same_thread=False, factory=_SourceConnection
            )
            try:
                conn.row_factory = sqlite3.Row
                try:
                    self._validate_tenant_file_owner(conn, tenant_id)
                    for pragma in PRAGMA_STATEMENTS:
                        conn.execute(pragma)
                    if key not in self._integrity_checked:
                        self._run_integrity_check(conn, path)
                        self._integrity_checked.add(key)
                    self._ensure_schema(conn, tenant_id)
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
            return conn

    @staticmethod
    def _run_integrity_check(conn: sqlite3.Connection, path: Path) -> None:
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
        with conn:
            # Serialize first-owner admission across independently opened engines.
            conn.execute("BEGIN IMMEDIATE")
            SqliteEngine._validate_tenant_file_owner(conn, tenant_id)
            for statement in ENSURE_STATEMENTS:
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
            evidence_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(evidence)")
            }
            if "document_segment_id" not in evidence_columns:
                conn.execute("ALTER TABLE evidence ADD COLUMN document_segment_id TEXT")
            if "retired_at" not in evidence_columns:
                conn.execute("ALTER TABLE evidence ADD COLUMN retired_at TEXT")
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
                "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            conn.execute(
                "INSERT OR IGNORE INTO branches(tenant_id, name, from_branch, kind, created_at) "
                "VALUES (?, 'main', NULL, 'protected', ?)",
                (tenant_id, dt_to_json(utc_now())),
            )

    def close(self) -> None:
        """Close every cached tenant connection (tests / shutdown)."""
        with self._lock:
            for conn in self._connections.values():
                conn.close()
            self._connections.clear()
            self._scan_oracle_memo.clear()
            self._evidence_blob_cache.clear()
            self._source_log_ready.clear()
            self._graph_oracle_memo.clear()
            self._scan_oracle_entries.clear()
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
                pack_embedding(ev.embedding),
                int(ev.sensitivity),
                json_text(ev.access_policy),
                ev.tenant_id,
                ev.branch,
                ev.cid,
            ),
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
            if LocalMemoryEngine._classify_evidence_reality(item) not in {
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
                LocalMemoryEngine._classify_evidence_reality,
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
                self._evidence_blob_cache.clear()
                self._graph_oracle_memo.clear()
                self._scan_oracle_entries.clear()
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

    def append_evidence(self, ev: Evidence, branch: str = "main") -> str:
        with self._source_operation(ev.tenant_id, branch):
            if ev.retired_at is not None:
                raise ValueError("append_evidence cannot set retired_at")
            return self._append_evidence_impl(ev, branch)

    def _append_evidence_impl(self, ev: Evidence, branch: str = "main") -> str:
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
            unscoped_cid = evidence_unscoped_cid(
                ev.content,
                tenant_id=ev.tenant_id,
                source_type=ev.source_type,
                content_pointer=ev.content_pointer,
                modality=ev.modality,
            )
            for existing in self._erased_evidence_rows(conn, ev.tenant_id, branch):
                if (
                    existing.source_type == ev.source_type
                    and existing.content_pointer == ev.content_pointer
                    and existing.modality == ev.modality
                    and (
                        existing.document_segment_id is None
                        or (
                            existing.document_segment_id == ev.document_segment_id
                            and existing.user_id == ev.user_id
                        )
                    )
                    and existing.cid
                ):
                    replay_cid = evidence_cid(
                        ev.content,
                        tenant_id=ev.tenant_id,
                        user_id=existing.user_id,
                        source_type=ev.source_type,
                        content_pointer=ev.content_pointer,
                        modality=ev.modality,
                        sensitivity=int(existing.sensitivity),
                        document_segment_id=existing.document_segment_id,
                    )
                    if replay_cid == existing.cid or (
                        existing.document_segment_id is None
                        and unscoped_cid == existing.cid
                    ):
                        cid = existing.cid
                        break
            existing = self._fetch_evidence(ev.tenant_id, cid, branch)
            reality_class = LocalMemoryEngine._classify_evidence_reality(ev)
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
                LocalMemoryEngine._classify_evidence_reality,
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
                before = _privacy_backfill_controls(
                    ev.sensitivity, ev.access_policy, ev.metadata
                )
                target_sensitivity = max(
                    int(ev.sensitivity),
                    int(pii_sensitivity) if tags else int(ev.sensitivity),
                )
                access_policy = _privacy_backfill_access_policy(
                    ev.access_policy,
                    tenant_id=tenant_id,
                    pii_tags=tags,
                    target_sensitivity=target_sensitivity,
                )
                embedding_partition = vector_partition_for_item(
                    sensitivity=target_sensitivity,
                    access_policy=access_policy,
                )
                ev.sensitivity = target_sensitivity
                ev.access_policy = access_policy
                ev.metadata = _privacy_backfill_metadata(
                    ev.metadata,
                    access_policy=access_policy,
                    pii_tags=tags,
                    embedding_partition=embedding_partition,
                )
                if embedding_partition == "none":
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
                    {
                        "branch": branch,
                        "pii_tags": tags,
                        "before": before,
                        "after": _privacy_backfill_controls(
                            ev.sensitivity, ev.access_policy, ev.metadata
                        ),
                        "source_type": ev.source_type,
                    },
                    source=source,
                    trust_tier=ev.trust_tier,
                    capability_tags=ev.capability_tags,
                )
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
        expected_revision: int | None,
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
            self._invalidate_mental_models(conn, tenant_id, branch)
            conn.execute(
                "DELETE FROM graph_ppr_cache WHERE tenant_id = ? AND branch = ?",
                (tenant_id, branch),
            )
            self._scan_oracle_memo.clear()
            self._evidence_blob_cache.clear()
            self._graph_oracle_memo.clear()
            self._scan_oracle_entries.clear()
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
            saved = invalidate_model_record(json.loads(row["record"]))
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
    ) -> bool:
        # The missing check and policy snapshot must share the write lock
        # across independently opened engines, not only this instance's RLock.
        with self.source_transaction(tenant_id, branch), self._source_operation(tenant_id, branch):
            conn = self._connect(tenant_id)
            ev = self._fetch_evidence(tenant_id, cid, branch)
            if ev is None or ev.erased or (only_if_missing and ev.embedding):
                return False
            if not may_embed_item(
                sensitivity=int(ev.sensitivity),
                access_policy=ev.access_policy,
                erased=ev.erased,
            ):
                with self._source_write(conn):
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
            with self._source_write(conn):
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

    def _scan_oracle(
        self, filt: dict[str, Any], *, with_blobs: bool = False
    ) -> LocalMemoryEngine | tuple[LocalMemoryEngine, dict[str, bytes | None]]:
        """Memoizing front for :meth:`_hydrate_scan_oracle`.

        One hydration (and, via the oracle's own candidate memo, ONE
        may_read_item+redaction scan) serves both the dense and lexical
        channels of a retrieve. The cache key carries the indexable scope
        bounds plus two sqlite write fingerprints — ``conn.total_changes``
        (this engine's writes go through the one cached tenant connection) and
        ``PRAGMA data_version`` (commits by any other connection) — so any
        committed change re-hydrates; byte parity with an unmemoized hydration
        is proven in tests/test_engine_perf_lanes.py. Kill-switch:
        MNEMOSYNE_CANDIDATE_MEMO=0 (shared with the Local candidate memo).
        """
        if not _candidate_memo_enabled():
            oracle, raw_blobs = self._hydrate_scan_oracle(filt)
            return (oracle, raw_blobs) if with_blobs else oracle
        tenant_id, branch, max_trust, max_sensitivity = self._candidate_scope_bounds(
            filt
        )
        cached: tuple[LocalMemoryEngine, dict[str, bytes | None]]
        if tenant_id:
            refreshed = self._scan_oracle_from_log(filt, tenant_id, branch, max_trust, max_sensitivity)
            if refreshed is not None:
                oracle, raw_blobs = refreshed
                return (oracle, raw_blobs) if with_blobs else oracle
            with self._lock:
                key = (
                    tenant_id,
                    branch,
                    max_trust,
                    max_sensitivity,
                    *self.write_fingerprint(tenant_id),
                )
                cached = self._scan_oracle_memo.get(key)
                if cached is None:
                    cached = self._hydrate_scan_oracle(filt)
                    self._scan_oracle_memo[key] = cached
                    self._scan_oracle_memo.move_to_end(key)
                    while len(self._scan_oracle_memo) > _CANDIDATE_MEMO_SIZE:
                        self._scan_oracle_memo.popitem(last=False)
                else:
                    self._scan_oracle_memo.move_to_end(key)
        else:
            cached = self._hydrate_scan_oracle(filt)
        oracle, raw_blobs = cached
        return (oracle, raw_blobs) if with_blobs else oracle

    def _scan_oracle_from_log(
        self, filt: dict[str, Any], tenant_id: str, branch: str, max_trust: int, max_sensitivity: int,
    ) -> tuple[LocalMemoryEngine, dict[str, bytes | None]] | None:
        """Scan oracle kept current from memory_source_changes: the previous oracle's
        rows plus the changed evidence/assertion rows re-read under the same pushed-down
        WHERE (preferences, a handful, reload whole). Reads change access metadata on
        every retrieve, so the write-fingerprint memo alone re-hydrated every time.
        None when the log is unavailable (the fingerprint memo then applies)."""
        with self._lock:
            conn = self._connect(tenant_id)
            if not self._source_log_available(conn, tenant_id):
                return None
            key = (tenant_id, branch, max_trust, max_sensitivity)
            own_transaction = not conn.in_transaction
            if own_transaction:
                conn.execute("BEGIN")
            try:
                revision = self._source_revision(conn, tenant_id)
                entry = self._scan_oracle_entries.get(key)
                if entry is not None:
                    entry = self._refreshed_scan_entry(conn, key, entry, revision)
                if entry is None:
                    oracle, raw_blobs, max_rowids = self._hydrate_scan_oracle(filt, with_max_rowids=True)
                    entry = {"oracle": oracle, "raw_blobs": raw_blobs, "revision": revision,
                             "max_rowids": max_rowids}
                self._scan_oracle_entries[key] = entry
            finally:
                if own_transaction:
                    conn.execute("COMMIT")
            return entry["oracle"], entry["raw_blobs"]

    def _refreshed_scan_entry(
        self, conn: sqlite3.Connection, key: tuple[Any, ...], entry: dict[str, Any], revision: int,
    ) -> dict[str, Any] | None:
        tenant_id, branch, max_trust, max_sensitivity = key
        old = entry["oracle"]
        if revision == entry["revision"] and old.policy is self.policy and old.adapters is self.adapters:
            return entry
        changes = self._source_changes(conn, tenant_id, entry["revision"], revision)
        if changes is None:
            return None
        oracle = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
        max_ev, max_as = entry["max_rowids"]
        evidence, raw_blobs = dict(old.evidence), dict(entry["raw_blobs"])
        if changes.get("evidence"):
            patched = self._patched_evidence(
                conn, tenant_id,
                "tenant_id = ? AND branch = ? AND erased = 0 AND trust_tier <= ? AND sensitivity <= ?",
                (tenant_id, branch, max_trust, max_sensitivity),
                oracle, evidence, raw_blobs, changes["evidence"], max_ev)
            if patched is None:
                return None
            evidence, raw_blobs, max_ev = patched
        assertions = dict(old.assertions)
        if changes.get("assertions"):
            changed = changes["assertions"]
            where = ("tenant_id = ? AND branch = ? AND status IN ('active', 'contested') "
                     "AND trust_tier <= ? AND sensitivity <= ?")
            fresh = []
            for start in range(0, len(changed), 500):
                chunk = changed[start:start + 500]
                fresh.extend(conn.execute(
                    f"SELECT rowid AS _scan_rowid, * FROM assertions WHERE {where} AND id IN ({', '.join('?' * len(chunk))}) ",
                    (tenant_id, branch, max_trust, max_sensitivity, *chunk)).fetchall())
            fresh_ids = {}
            for row in sorted(fresh, key=lambda r: r["_scan_rowid"]):
                assertion = _assertion_from_row(row)
                fresh_ids[assertion.id] = (row["_scan_rowid"], assertion)
            for assertion_id in changed:
                if assertion_id in assertions and assertion_id not in fresh_ids:
                    del assertions[assertion_id]
            for assertion_id, (rowid, assertion) in fresh_ids.items():
                if assertion_id not in assertions:
                    if rowid <= max_as:
                        return None
                    max_as = rowid
                assertions[assertion_id] = assertion
        for evidence_key, ev in evidence.items():
            oracle.evidence[evidence_key] = ev
        for assertion_id, assertion in assertions.items():
            oracle.assertions[assertion_id] = assertion
        if changes.get("preferences"):
            for row in conn.execute(
                "SELECT record FROM preferences WHERE tenant_id = ? ORDER BY rowid", (tenant_id,)
            ):
                pref = Preference.from_dict(json.loads(row["record"]))
                oracle.preferences[pref.id] = pref
        else:
            for pref_id, pref in old.preferences.items():
                oracle.preferences[pref_id] = pref
        return {"oracle": oracle, "raw_blobs": raw_blobs, "revision": revision, "max_rowids": (max_ev, max_as)}

    def _hydrate_scan_oracle(
        self, filt: dict[str, Any], *, with_max_rowids: bool = False
    ) -> Any:
        """Hydrate a candidate-scope oracle by SQL-PREDICATE PUSHDOWN (Task 7,
        spec §4.2 binding scale requirement): rather than loading the whole
        (tenant, branch) — O(tenant-rows) — the WHERE pushes the cheap, indexable
        subset of ``_candidate_hits``'s filter (tenant, branch, NOT erased,
        ``trust_tier <= max_trust``, ``sensitivity <= max_sensitivity``, and for
        assertions ``status IN ('active','contested')``) so only the O(candidates)
        superset is read. The scoped oracle then runs Local's ACTUAL
        ``_candidate_hits`` app-side, applying ``may_read_item`` +
        quarantine/retired/redaction — a superset-preserving narrowing, so the
        result is BYTE-IDENTICAL to Local (the Python gate only removes MORE
        rows). ``ORDER BY rowid`` preserves Local's dict-insertion iteration
        order. Preferences stay tenant-scoped (few, tenant-bounded not
        evidence-bounded; their ``status='active'`` lives in the JSON record and
        is filtered app-side). The raw packed embedding BLOBs are always
        collected (cheap row-value references), keyed by evidence key for the
        dense seam; :meth:`_scan_oracle` hands them out on ``with_blobs``."""
        tenant_id, branch, max_trust, max_sensitivity = self._candidate_scope_bounds(
            filt
        )
        oracle = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
        raw_blobs: dict[str, bytes | None] = {}
        if tenant_id:
            conn = self._connect(tenant_id)
            with self._lock:
                # ORDER BY rowid == insertion order, matching LocalMemoryEngine's
                # dict-values iteration order (a bare WHERE would use the PK
                # index and return cid/id order, breaking equal-score tie parity).
                # The trust/sensitivity/erased predicates are the pushed-down
                # superset of _candidate_hits' per-row skips.
                ev_rows = self._evidence_rows(
                    conn, tenant_id,
                    "tenant_id = ? AND branch = ? AND erased = 0 AND trust_tier <= ? AND sensitivity <= ?",
                    (tenant_id, branch, max_trust, max_sensitivity),
                )
                a_rows = conn.execute(
                    "SELECT * FROM assertions WHERE tenant_id = ? AND branch = ? "
                    "AND status IN ('active', 'contested') "
                    "AND trust_tier <= ? AND sensitivity <= ? ORDER BY rowid",
                    (tenant_id, branch, max_trust, max_sensitivity),
                ).fetchall()
                p_rows = conn.execute(
                    "SELECT record FROM preferences WHERE tenant_id = ? ORDER BY rowid",
                    (tenant_id,),
                ).fetchall()
            for row in ev_rows:
                ev = _evidence_from_row(row)
                key = oracle._evidence_key(ev.tenant_id, ev.branch, ev.cid or "")
                oracle.evidence[key] = ev
                raw_blobs[key] = row["embedding"]
            for row in a_rows:
                assertion = _assertion_from_row(row)
                oracle.assertions[assertion.id] = assertion
            for row in p_rows:
                pref = Preference.from_dict(json.loads(row["record"]))
                oracle.preferences[pref.id] = pref
            if with_max_rowids:
                with self._lock:
                    max_rowids = (
                        conn.execute(
                            "SELECT COALESCE(MAX(rowid), 0) FROM evidence WHERE tenant_id = ? AND branch = ? "
                            "AND erased = 0 AND trust_tier <= ? AND sensitivity <= ?",
                            (tenant_id, branch, max_trust, max_sensitivity)).fetchone()[0],
                        conn.execute(
                            "SELECT COALESCE(MAX(rowid), 0) FROM assertions WHERE tenant_id = ? AND branch = ? "
                            "AND status IN ('active', 'contested') AND trust_tier <= ? AND sensitivity <= ?",
                            (tenant_id, branch, max_trust, max_sensitivity)).fetchone()[0],
                    )
                return oracle, raw_blobs, max_rowids
        return (oracle, raw_blobs, (0, 0)) if with_max_rowids else (oracle, raw_blobs)

    def _evidence_rows(
        self, conn: sqlite3.Connection, tenant_id: str, where: str, params: tuple[Any, ...]
    ) -> list[Any]:
        """``SELECT * FROM evidence WHERE <where> ORDER BY rowid`` with the embedding BLOBs
        served from a per-tenant cache. Same rows, same order, same bytes: every column
        but ``embedding`` is read fresh, and a cached BLOB is reused only while the
        memory_source_changes log proves its row unchanged (any gap, delete or
        rewind empties the cache). One read transaction covers the log, the rows and
        any re-read, so they share a snapshot exactly like the single SELECT.
        Caller holds ``self._lock``."""
        if not _candidate_memo_enabled() or not self._source_log_available(conn, tenant_id):
            return conn.execute(f"SELECT * FROM evidence WHERE {where} ORDER BY rowid", params).fetchall()
        columns = ", ".join(
            f'"{row[1]}"' for row in conn.execute("PRAGMA table_info(evidence)") if row[1] != "embedding"
        )
        own_transaction = not conn.in_transaction
        if own_transaction:
            conn.execute("BEGIN")
        try:
            blobs = self._synced_blob_cache(conn, tenant_id)
            rows = conn.execute(
                f"SELECT {columns} FROM evidence WHERE {where} ORDER BY rowid", params
            ).fetchall()
            missing = list(dict.fromkeys(
                row["cid"] for row in rows if (row["branch"], row["cid"]) not in blobs
            ))
            for start in range(0, len(missing), 500):
                chunk = missing[start:start + 500]
                for branch, cid, blob in conn.execute(
                    "SELECT branch, cid, embedding FROM evidence WHERE tenant_id = ? AND cid IN ("
                    + ", ".join("?" * len(chunk)) + ")",
                    (tenant_id, *chunk),
                ):
                    blobs[(branch, cid)] = blob
            return [_EvidenceRowWithBlob(row, blobs[(row["branch"], row["cid"])]) for row in rows]
        finally:
            if own_transaction:
                conn.execute("COMMIT")

    def _source_log_available(self, conn: sqlite3.Connection, tenant_id: str) -> bool:
        """The BLOB cache is exact only if every evidence write is logged by the triggers."""
        ready = self._source_log_ready.get(tenant_id)
        if ready is None:
            names = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name IN "
                "('memory_source_evidence_insert', 'memory_source_evidence_update', "
                "'memory_source_evidence_delete')"
            )}
            ready = len(names) == 3
            self._source_log_ready[tenant_id] = ready
        return ready

    def _synced_blob_cache(
        self, conn: sqlite3.Connection, tenant_id: str
    ) -> dict[tuple[str, str], bytes | None]:
        """Drop cached BLOBs of evidence changed since the cache's revision."""
        row = conn.execute(
            "SELECT revision FROM memory_source_revisions WHERE tenant_id = ?", (tenant_id,)
        ).fetchone()
        revision = int(row[0]) if row else 0
        state = self._evidence_blob_cache.get(tenant_id)
        if state is not None and state[0] != revision:
            cached_revision, blobs = state
            changes = conn.execute(
                "SELECT collection, item_id FROM memory_source_changes "
                "WHERE tenant_id = ? AND revision > ? AND revision <= ? LIMIT 4097",
                (tenant_id, cached_revision, revision),
            ).fetchall() if revision > cached_revision else []
            if (revision < cached_revision or len(changes) != revision - cached_revision
                    or len(changes) > 4096 or any(change[0] == "*" for change in changes)):
                state = None
            else:
                changed = {change[1] for change in changes if change[0] == "evidence"}
                if changed:
                    for key in [key for key in blobs if key[1] in changed]:
                        del blobs[key]
                state = (revision, blobs)
        if state is None:
            state = (revision, {})
        self._evidence_blob_cache[tenant_id] = state
        return state[1]

    def _graph_oracle(
        self,
        tenant_id: str | None,
        branch: str | None,
        filt: dict[str, Any] | None,
    ) -> LocalMemoryEngine:
        """Memoizing front for :meth:`_hydrate_graph_oracle`. Every read changes some
        evidence (access metadata), so rather than re-hydrating the whole graph scope,
        the next oracle is built from the previous one's rows plus the evidence rows the
        memory_source_changes log names, re-read from SQL (see _patched_oracle_rows).
        A new oracle each time: one already handed out is never modified."""
        target = tenant_id or dict(filt or {}).get("tenant_id")
        if not target or not _candidate_memo_enabled():
            return self._hydrate_graph_oracle(tenant_id, branch, filt)
        conn = self._connect(target)
        with self._lock:
            if not self._source_log_available(conn, target):
                return self._hydrate_graph_oracle(tenant_id, branch, filt)
            key = (target, branch, self.adapters.graph_retriever is not None)
            own_transaction = not conn.in_transaction
            if own_transaction:
                conn.execute("BEGIN")
            try:
                revision = self._source_revision(conn, target)
                entry = self._graph_oracle_memo.get(key)
                entry = self._refreshed_graph_entry(conn, target, branch, entry, revision) if entry else None
                if entry is None:
                    oracle, max_rowid = self._hydrate_graph_oracle(tenant_id, branch, filt, with_max_rowid=True)
                    entry = {"oracle": oracle, "revision": revision, "max_rowid": max_rowid}
                self._graph_oracle_memo[key] = entry
            finally:
                if own_transaction:
                    conn.execute("COMMIT")
            return entry["oracle"]

    def _refreshed_graph_entry(
        self, conn: sqlite3.Connection, target: str, branch: str | None,
        entry: dict[str, Any], revision: int,
    ) -> dict[str, Any] | None:
        old = entry["oracle"]
        # Hydrated rows do not depend on the adapters or policy (the key carries what the
        # SQL does), so a swap (e.g. a host's local-recall fallback) only needs a new oracle.
        if revision == entry["revision"] and old.policy is self.policy and old.adapters is self.adapters:
            return entry
        changes = self._source_changes(conn, target, entry["revision"], revision)
        if changes is None or "relations" in changes:
            return None
        oracle = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
        for rel_id, rel in old.relations.items():
            oracle.relations[rel_id] = rel
        evidence, max_rowid = dict(old.evidence), entry["max_rowid"]
        if changes.get("evidence") and (old.relations or self.adapters.graph_retriever is not None):
            where, params = ("tenant_id = ?", (target,)) if branch is None else (
                "tenant_id = ? AND branch = ?", (target, branch))
            patched = self._patched_evidence(conn, target, where, params, oracle, evidence,
                                             None, changes["evidence"], max_rowid)
            if patched is None:
                return None
            evidence, _blobs, max_rowid = patched
        for evidence_key, ev in evidence.items():
            oracle.evidence[evidence_key] = ev
        return {"oracle": oracle, "revision": revision, "max_rowid": max_rowid}

    def _source_revision(self, conn: sqlite3.Connection, tenant_id: str) -> int:
        row = conn.execute(
            "SELECT revision FROM memory_source_revisions WHERE tenant_id = ?", (tenant_id,)
        ).fetchone()
        return int(row[0]) if row else 0

    def _source_changes(
        self, conn: sqlite3.Connection, tenant_id: str, after: int, current: int
    ) -> dict[str, list[str]] | None:
        """Changed item ids by collection between two revisions, or None when the log
        cannot prove the full set (rewind, gap, overflow, or a delete, logged as "*")."""
        if current < after:
            return None
        changes = conn.execute(
            "SELECT collection, item_id FROM memory_source_changes "
            "WHERE tenant_id = ? AND revision > ? AND revision <= ? LIMIT 4097",
            (tenant_id, after, current),
        ).fetchall() if current > after else []
        if len(changes) != current - after or len(changes) > 4096:
            return None
        grouped: dict[str, dict[str, None]] = {}
        for collection, item_id in changes:
            if collection == "*":
                return None
            grouped.setdefault(collection, {})[item_id] = None
        return {collection: list(ids) for collection, ids in grouped.items()}

    def _patched_evidence(
        self, conn: sqlite3.Connection, tenant_id: str, where: str, params: tuple[Any, ...],
        oracle: LocalMemoryEngine, evidence: dict[str, Any], raw_blobs: dict[str, bytes | None] | None,
        changed: list[str], max_rowid: int,
    ) -> tuple[dict[str, Any], dict[str, bytes | None] | None, int] | None:
        """``evidence`` (a copy, in rowid order) brought up to date for the changed cids:
        re-read rows replace theirs in place, rows that left ``where`` are dropped, and a
        new row is appended only if its rowid follows every kept row (otherwise None:
        it would not sit where ORDER BY rowid puts it)."""
        fresh = []
        for start in range(0, len(changed), 500):
            chunk = changed[start:start + 500]
            marks = ", ".join("?" * len(chunk))
            rowids = {(r[0], r[1]): r[2] for r in conn.execute(
                f"SELECT branch, cid, rowid FROM evidence WHERE {where} AND cid IN ({marks})", (*params, *chunk))}
            for row in self._evidence_rows(conn, tenant_id, f"{where} AND cid IN ({marks})", (*params, *chunk)):
                fresh.append((rowids[(row["branch"], row["cid"])], row))
        changed_set = set(changed)
        fresh_keys = {}
        for rowid, row in sorted(fresh, key=lambda item: item[0]):
            ev = _evidence_from_row(row)
            fresh_keys[oracle._evidence_key(ev.tenant_id, ev.branch, ev.cid or "")] = (rowid, ev, row["embedding"])
        for evidence_key in [k for k, ev in evidence.items() if ev.cid in changed_set and k not in fresh_keys]:
            del evidence[evidence_key]
            if raw_blobs is not None:
                raw_blobs.pop(evidence_key, None)
        for evidence_key, (rowid, ev, blob) in fresh_keys.items():
            if evidence_key not in evidence:
                if rowid <= max_rowid:
                    return None
                max_rowid = rowid
            evidence[evidence_key] = ev
            if raw_blobs is not None:
                raw_blobs[evidence_key] = blob
        return evidence, raw_blobs, max_rowid

    def _hydrate_graph_oracle(
        self,
        tenant_id: str | None,
        branch: str | None,
        filt: dict[str, Any] | None,
        *,
        with_max_rowid: bool = False,
    ) -> Any:
        """Hydrate a graph-scope oracle: relations plus the evidence their
        source-CID security lookups read. Scoped to (tenant, branch) when a
        branch is given, else tenant-wide (Local considers all branches)."""
        target = tenant_id or dict(filt or {}).get("tenant_id")
        oracle = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
        if not target:
            return (oracle, 0) if with_max_rowid else oracle
        conn = self._connect(target)
        if branch is not None:
            rel_sql = "SELECT * FROM relations WHERE tenant_id = ? AND branch = ? ORDER BY rowid"
            ev_where = "tenant_id = ? AND branch = ?"
            params: tuple[str, ...] = (target, branch)
        else:
            rel_sql = "SELECT * FROM relations WHERE tenant_id = ? ORDER BY rowid"
            ev_where = "tenant_id = ?"
            params = (target,)
        with self._lock:
            rel_rows = conn.execute(rel_sql, params).fetchall()
            # Local graph_ppr builds hits only from relations: without any, evidence is never read.
            ev_rows = (
                self._evidence_rows(conn, target, ev_where, params)
                if rel_rows or self.adapters.graph_retriever is not None else []
            )
            max_rowid = conn.execute(
                f"SELECT COALESCE(MAX(rowid), 0) FROM evidence WHERE {ev_where}", params
            ).fetchone()[0] if with_max_rowid else 0
        for row in rel_rows:
            rel = _relation_from_row(row)
            oracle.relations[rel.id] = rel
        for row in ev_rows:
            ev = _evidence_from_row(row)
            oracle.evidence[
                oracle._evidence_key(ev.tenant_id, ev.branch, ev.cid or "")
            ] = ev
        return (oracle, max_rowid) if with_max_rowid else oracle

    def _packed_embedding_for_hit(
        self,
        hit: Hit,
        filt: dict[str, Any] | None,
        dims: int,
        *,
        oracle: LocalMemoryEngine,
        raw_blobs: dict[str, bytes | None],
    ) -> bytes | None:
        """Packed-BLOB analogue of ``LocalMemoryEngine._embedding_for_hit``
        (allow_fallback default): identical gating and identical metadata
        side-effects, but returns the RAW stored packed f64 BLOB (zero per-call
        conversion) when the gate passes, packs a fresh re-embed exactly once for
        the fallback branch, and returns ``None`` where Local returns ``None``.
        The uniform-dims guard in :meth:`vector_search` handles heterogeneous
        BLOB widths."""
        if hit.kind == "evidence":
            key = oracle._evidence_key(hit.tenant_id, hit.branch, hit.id)
            ev = oracle.evidence.get(key)
            if ev and ev.embedding:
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
                    hit.metadata["stored_embedding_used"] = True
                    return raw_blobs.get(key)
        partition = str(
            hit.metadata.get("embedding_partition") or VECTOR_PARTITION_PUBLIC
        )
        if partition == "none" or not self.adapters.embed_missing_on_read:
            return None
        hit.metadata["stored_embedding_used"] = False
        return array.array("d", self._embed_text(hit.text)).tobytes()

    @staticmethod
    def _apply_dense_channel(hit: Hit, score: float) -> None:
        hit.score = score
        stored_raw = bool(hit.metadata.get("stored_embedding_used"))
        hit.channel = (
            "dense_media"
            if stored_raw and hit.metadata.get("stored_media_embedding")
            else "dense_hash"
        )

    def _fts_candidate_cids(
        self, conn: sqlite3.Connection, tenant_id: str, branch: str, tokens: list[str]
    ) -> set[str]:
        """FTS5 MATCH recall set: evidence cids whose content matches ANY query
        token (OR-of-quoted-terms). Prefilter only — never ranking."""
        match_query = " OR ".join(f'"{token}"' for token in tokens)
        with self._lock:
            rows = conn.execute(
                "SELECT cid FROM evidence_fts "
                "WHERE evidence_fts MATCH ? AND tenant_id = ? AND branch = ?",
                (match_query, tenant_id, branch),
            ).fetchall()
        return {row[0] for row in rows}

    def vector_search(self, query: str, k: int, filt: dict[str, Any]) -> list[Hit]:
        """Dense scan over the PACKED-BLOB seam (spec §8 Phase-1 exit item).

        Candidates come from the hydrated-oracle ``_candidate_hits`` (byte
        identical to Local). The native path feeds the RAW stored packed f64
        BLOBs to ``dense_scan_packed`` with ZERO per-call float conversion
        (bit-parity-proven vs ``dense_scan`` over equal-dims inputs); the
        fallback re-embed is packed exactly once. GUARD: if any PRESENT stored
        BLOB length != ``dims*8`` (heterogeneous dims — e.g. a media embedding),
        the whole call falls back to the list ``dense_scan`` path (still native,
        byte-parity) so mixed-width corpora stay correct; a uniform-dims corpus
        hits the packed fast path. Pure mode uses the per-hit ``cosine`` loop.
        Channels: dense_hash / dense_media."""
        query_vec = embed_query(self.adapters.embedding, query)
        dims = len(query_vec)
        oracle, raw_blobs = self._scan_oracle(filt, with_blobs=True)
        hits: list[Hit] = []
        if (
            text_kernels.NATIVE is None
            and self.adapters.embed_missing_on_read
            and type(self.adapters.embedding) is HashingEmbeddingProvider
        ):
            # Local's exact sparse path (see LocalMemoryEngine.vector_search): score the memoized
            # candidates and clone only the hits kept; same scores, metadata and order as the loop below.
            sparse = SparseCosine(query_vec)
            templates = oracle._candidate_templates(filt)
            finish = getattr(templates, "finish", None)
            for template in templates:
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
                    hit = _clone_candidate_hit(template)
                    if finish is not None:
                        hit = finish(hit, template)
                    hit.metadata["stored_embedding_used"] = stored_vec is not None
                    self._apply_dense_channel(hit, score)
                    hits.append(hit)
            return LocalMemoryEngine._mark_retrieved_text_as_data(
                sorted(hits, key=lambda item: item.score, reverse=True)[:k]
            )
        candidates = oracle._candidate_hits(filt)
        if text_kernels.NATIVE is not None:
            chunks = [
                self._packed_embedding_for_hit(
                    hit, filt, dims, oracle=oracle, raw_blobs=raw_blobs
                )
                for hit in candidates
            ]
            heterogeneous = any(
                chunk is not None and len(chunk) != dims * 8 for chunk in chunks
            )
            if heterogeneous:
                # GUARD path: mixed embedding widths — reuse Local's exact list
                # dense_scan fast path (byte-parity), never the packed seam.
                vectors = [oracle._embedding_for_hit(hit, filt) for hit in candidates]
                scores = text_kernels.NATIVE.dense_scan(query_vec, vectors)
                for hit, hit_vec, score in zip(
                    candidates, vectors, scores, strict=True
                ):
                    if hit_vec is None:
                        continue
                    if score > 0:
                        self._apply_dense_channel(hit, score)
                        hits.append(hit)
            else:
                rows_bytes = b"".join(
                    chunk if chunk else b"\x00" * (dims * 8) for chunk in chunks
                )
                row_mask = bytes(1 if chunk else 0 for chunk in chunks)
                query_bytes = array.array("d", query_vec).tobytes()
                scores = text_kernels.NATIVE.dense_scan_packed(
                    query_bytes, rows_bytes, dims, row_mask
                )
                for hit, chunk, score in zip(candidates, chunks, scores, strict=True):
                    if chunk is None:
                        continue
                    if score > 0:
                        self._apply_dense_channel(hit, score)
                        hits.append(hit)
        else:
            for hit in candidates:
                hit_vec = oracle._embedding_for_hit(hit, filt)
                if hit_vec is None:
                    continue
                score = cosine(query_vec, hit_vec)
                if score > 0:
                    self._apply_dense_channel(hit, score)
                    hits.append(hit)
        if not self.adapters.embed_missing_on_read:
            from .dense_projection import expand_source_vectors
            hits = expand_source_vectors(self, query, hits, candidates, k, filt)
        return LocalMemoryEngine._mark_retrieved_text_as_data(
            sorted(hits, key=lambda item: item.score, reverse=True)[:k]
        )

    def passage_candidates(self, filt: dict[str, Any]) -> list[Hit]:
        """Every source passage ``filt`` may read (fresh rows from the scan oracle)."""
        from mnemosyne.passages import is_passage

        scoped = {**filt, "query_mode": "passages"}
        return [
            hit
            for hit in self._scan_oracle(scoped)._candidate_hits(scoped)
            if is_passage(hit)
        ]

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
        covers evidence content only). Channel: lexical."""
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
            return LocalMemoryEngine._mark_retrieved_text_as_data(hits)
        if filt.get("query_mode") == "passages":
            from mnemosyne.passages import rank_passages

            return LocalMemoryEngine._mark_retrieved_text_as_data(
                rank_passages(self, query, self.passage_candidates(filt), k)
            )
        oracle = self._scan_oracle(filt)
        candidates = oracle._candidate_hits(filt)
        allowed_evidence_cids: set[str] | None = None
        tokens = tokenize(query)
        if tenant_id and tokens and fts_safe_query(tokens):
            conn = self._connect(tenant_id)
            allowed_evidence_cids = self._fts_candidate_cids(
                conn, tenant_id, branch, tokens
            )
        scored = [
            hit
            for hit in candidates
            if not (
                allowed_evidence_cids is not None
                and hit.kind == "evidence"
                and hit.id not in allowed_evidence_cids
                # unicode61 and the app tokenizer only agree on ASCII rows
                and hit.text.isascii()
            )
        ]
        hits = []
        if text_kernels.NATIVE is not None:
            scores = text_kernels.lexical_scan(
                query, [hit.text for hit in scored]
            )
            for hit, score in zip(scored, scores, strict=True):
                if score > 0:
                    hit.score = score
                    hit.channel = "lexical"
                    hits.append(hit)
        else:
            for hit in scored:
                score = lexical_score(query, hit.text)
                if score > 0:
                    hit.score = score
                    hit.channel = "lexical"
                    hits.append(hit)
        return LocalMemoryEngine._mark_retrieved_text_as_data(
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
                    "SELECT dims, COUNT(*) FROM (SELECT length(embedding) / 8 AS dims FROM evidence "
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
                "SELECT branch, cid, content FROM evidence WHERE tenant_id = ? ORDER BY branch, cid",
                (tenant_id,),
            ).fetchall()
        encoded = json.dumps(
            [[row["branch"], row["cid"], row["content"]] for row in rows],
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _rebuild_evidence_fts(self, tenant_id: str) -> None:
        """Re-derive the FTS5 candidate-recall index from evidence rows (the
        triggers keep it in lockstep in steady state; this is the disaster/first-
        run rebuild path the ProjectionRegistry drives on a fingerprint miss)."""
        conn = self._connect(tenant_id)
        with self._lock, conn:
            conn.execute("DELETE FROM evidence_fts")
            conn.execute(
                "INSERT INTO evidence_fts(rowid, cid, tenant_id, branch, content) "
                "SELECT rowid, cid, tenant_id, branch, content FROM evidence WHERE tenant_id = ?",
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
                version=1,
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
    ) -> LocalMemoryEngine:
        """Hydrate an upsert-scope oracle: the tenant's branch registry (so
        Local's own ``_require_branch`` passes), the evidence read by
        projection-reality-monitoring + independent-corroboration, the
        assertions that form the supersede/contest peer set, and the relations a
        supersession closes. Keys match Local's internal keying exactly
        (``_evidence_key`` / ``_branch_key``).

        With ``incoming`` the oracle holds only what that one upsert can read or
        write, which is what Local itself reads: the current members of the
        incoming fact's group (same subject and semantic predicate) and any row
        already stored under its id; the evidence those facts cite, looked up by
        cid; and, only when there is a member to supersede, the relations whose
        source is that subject. Without it the whole (tenant, branch) is loaded,
        which costs every write the size of the store; that form is kept as the
        reference the scoped one is tested against."""
        oracle = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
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
                # A subject can carry thousands of attributes (a project's
                # configuration). Read its predicate spellings from the index,
                # keep those of the incoming attribute, and load only their rows.
                group = assertion_predicate_key(incoming.predicate)[0]
                spellings = [
                    row["predicate"] for row in conn.execute(
                        "SELECT DISTINCT predicate FROM assertions "
                        "WHERE tenant_id = ? AND branch = ? AND subject = ?",
                        (tenant_id, branch, incoming.subject),
                    )
                    if assertion_predicate_key(row["predicate"])[0] == group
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
                    # A supersession closes the relations named after the fact,
                    # and so does a fact that arrives already superseded.
                    # Local matches them by normalized source, so match the same
                    # way over the two columns it takes, then load the matches.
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
            oracle.branches[row["name"]] = {
                "from": row["from_branch"],
                "kind": row["kind"],
                "created_at": row["created_at"],
            }
        for row in ev_rows:
            ev = _evidence_from_row(row)
            oracle.evidence[
                oracle._evidence_key(ev.tenant_id, ev.branch, ev.cid or "")
            ] = ev
        for row in a_rows:
            assertion = _assertion_from_row(row)
            oracle.assertions[
                oracle._branch_key(assertion.tenant_id, assertion.branch, assertion.id)
            ] = assertion
        for row in rel_rows:
            rel = _relation_from_row(row)
            oracle.relations[oracle._branch_key(rel.tenant_id, rel.branch, rel.id)] = (
                rel
            )
        return oracle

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

    def _preference_oracle(
        self, conn: sqlite3.Connection, tenant_id: str
    ) -> LocalMemoryEngine:
        """Hydrate a preference-scope oracle: all of the tenant's preferences
        (replay dedup is tenant/user/category/scope-scoped, never branch-scoped)."""
        oracle = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
        with self._lock:
            rows = conn.execute(
                "SELECT record FROM preferences WHERE tenant_id = ? ORDER BY rowid",
                (tenant_id,),
            ).fetchall()
        for row in rows:
            pref = Preference.from_dict(json.loads(row["record"]))
            oracle.preferences[pref.id] = pref
        return oracle

    def _entity_oracle(
        self, conn: sqlite3.Connection, tenant_id: str
    ) -> LocalMemoryEngine:
        """Hydrate an entity-scope oracle: all of the tenant's entities keyed
        by (tenant_id, canonical) exactly as Local keys them."""
        oracle = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
        with self._lock:
            rows = conn.execute(
                "SELECT canonical, record FROM entities WHERE tenant_id = ? ORDER BY rowid",
                (tenant_id,),
            ).fetchall()
        for row in rows:
            oracle.entities[(tenant_id, row["canonical"])] = json.loads(row["record"])
        return oracle

    @staticmethod
    def _replay_audit(conn: sqlite3.Connection, records: list[dict[str, Any]]) -> None:
        """Persist the audit rows Local emitted (already in Local's exact shape)
        verbatim, riding the caller's transaction."""
        for record in records:
            conn.execute(
                "INSERT INTO audit_log(tenant_id, record) VALUES (?, ?)",
                (record.get("tenant_id"), json_text(record)),
            )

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
            (*values[3:], assertion.tenant_id, assertion.branch, assertion.id),
        )

    def upsert_assertion(self, assertion: Assertion, branch: str = "main") -> str:
        """Replay/supersede/contest over SQL, byte-parity with Local.

        ``validate_access_policy`` (fail-closed, Local-parity error text) →
        ``_require_branch`` (ValueError BEFORE the composite FK can fire) →
        run ``LocalMemoryEngine.upsert_assertion`` over a scoped oracle (so the
        projection-reality-monitoring + schema-fast-path calibration/status
        mutations and the trust/valid_from resolution are byte-identical) →
        write back the new/changed assertion rows and Local's emitted audit rows
        in one transaction. Returns the same id Local returns (winner.id on the
        reinforce path, incoming.id otherwise)."""
        validate_access_policy(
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
                oracle = self._assertion_oracle(conn, assertion.tenant_id, branch, assertion)
                before = {item.id: item.to_dict() for item in oracle.assertions.values()}
                before_relations = {
                    item.id: item.to_dict() for item in oracle.relations.values()
                }
                result_id = oracle.upsert_assertion(copy.deepcopy(assertion), branch=branch)
                for item in oracle.assertions.values():
                    if item.tenant_id != assertion.tenant_id or item.branch != branch:
                        continue
                    snapshot = before.get(item.id)
                    if snapshot is None:
                        self._insert_assertion_row(conn, item)
                    elif item.to_dict() != snapshot:
                        self._update_assertion_row(conn, item)
                for rel in oracle.relations.values():
                    if rel.tenant_id != assertion.tenant_id or rel.branch != branch:
                        continue
                    snapshot_rel = before_relations.get(rel.id)
                    if snapshot_rel is not None and rel.to_dict() != snapshot_rel:
                        conn.execute(_RELATION_UPSERT, _relation_insert_values(rel))
                self._replay_audit(conn, oracle.audit_log)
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
            with conn:
                conn.execute(_RELATION_UPSERT, _relation_insert_values(item))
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

    def to_json(self) -> str:
        """Full-store JSON export, byte-shape-identical to
        ``LocalMemoryEngine.to_json`` (``export_all`` + sorted-key indent)."""
        return json.dumps(self.export_all(), indent=2, sort_keys=True)

    def add_preference(self, preference: Preference) -> str:
        """Tenant-scoped preference write, byte-parity with Local.

        Runs ``LocalMemoryEngine.add_preference`` (preferences coexist; an
        exact replay reuses the stored row) over an oracle hydrated from every
        tenant preference, then persists the new or changed row (record JSON,
        rowid preserved) plus Local's audit rows in one transaction."""
        with self._lock:
            conn = self._connect(preference.tenant_id)
            with conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                oracle = self._preference_oracle(conn, preference.tenant_id)
                before = {pref.id: pref.to_dict() for pref in oracle.preferences.values()}
                result_id = oracle.add_preference(copy.deepcopy(preference))
                for pref in oracle.preferences.values():
                    if pref.tenant_id != preference.tenant_id:
                        continue
                    current = pref.to_dict()
                    snapshot = before.get(pref.id)
                    if snapshot is None:
                        conn.execute(
                            "INSERT INTO preferences(id, tenant_id, record) VALUES (?, ?, ?)",
                            (pref.id, pref.tenant_id, json_text(current)),
                        )
                    elif current != snapshot:
                        conn.execute(
                            "UPDATE preferences SET record = ? WHERE id = ?",
                            (json_text(current), pref.id),
                        )
                self._replay_audit(conn, oracle.audit_log)
            return result_id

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
        """Entity upsert at PK(tenant_id, canonical), byte-parity with Local.

        Runs ``LocalMemoryEngine.register_entity`` (canonical normalisation,
        alias/source-cid union, access-policy merge on repeat) over an
        entity-scope oracle, persists the resulting record (rowid preserved on
        update via ON CONFLICT DO UPDATE) plus Local's audit, and returns the
        same ``dict`` shape Local returns."""
        with self._lock:
            conn = self._connect(tenant_id)
            with conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                oracle = self._entity_oracle(conn, tenant_id)
                row = oracle.register_entity(
                    tenant_id,
                    canonical,
                    alias=alias,
                    entity_type=entity_type,
                    summary=summary,
                    source_evidence_cids=source_evidence_cids,
                    access_policy=access_policy,
                )
                key = (tenant_id, canonical.strip() or "unknown-entity")
                record = oracle.entities[key]
                conn.execute(
                    "INSERT INTO entities(tenant_id, canonical, record) VALUES (?, ?, ?) "
                    "ON CONFLICT(tenant_id, canonical) DO UPDATE SET record = excluded.record",
                    (key[0], key[1], json_text(record)),
                )
                self._replay_audit(conn, oracle.audit_log)
            return row

    def deep_search(
        self,
        query: str,
        tenant_id: str,
        branch: str = "main",
        filt: dict[str, Any] | None = None,
    ) -> RetrievalResult:
        """Thin delegator to :meth:`retrieve` (deep=True), identical to
        ``LocalMemoryEngine.deep_search``. Full behaviour arrives with the
        ``retrieve()`` pipeline in Phase-2 Task 7; until then this raises
        ``NotImplementedError`` transitively (never as a separate stub)."""
        return self.retrieve(
            query=query, tenant_id=tenant_id, branch=branch, deep=True, filt=filt
        )

    def explain(
        self, query: str, tenant_id: str, branch: str = "main"
    ) -> dict[str, Any]:
        """Thin delegator to :meth:`retrieve` (deep=True) → ``to_dict()``,
        identical to ``LocalMemoryEngine.explain``. Full behaviour arrives with
        the ``retrieve()`` pipeline in Phase-2 Task 7."""
        return self.retrieve(
            query=query, tenant_id=tenant_id, branch=branch, deep=True
        ).to_dict()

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
        """Append corrective evidence then upsert the corrected assertion —
        Local's exact body over the now-implemented ledger + assertion writes."""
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
                for row in conn.execute(
                    "SELECT * FROM evidence WHERE tenant_id = ? AND branch = ? ORDER BY rowid",
                    (tenant_id, frm),
                ).fetchall():
                    ev = _evidence_from_row(row)
                    ev.branch = name
                    conn.execute(
                        _EVIDENCE_INSERT_OR_IGNORE, _evidence_insert_values(ev)
                    )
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
                "SELECT from_branch FROM branches WHERE tenant_id = ? AND name = ?",
                (tenant_id, frm),
            ).fetchone()
            if parent is not None and parent["from_branch"] == into:
                for copied in conn.execute(
                    "SELECT kind, id, origin_id FROM branch_copies WHERE tenant_id = ? AND branch = ?",
                    (tenant_id, frm),
                ):
                    origins[copied["kind"]][copied["id"]] = copied["origin_id"]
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
                assertion_id_map[source_id] = self.upsert_assertion(cloned, branch=into)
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

        Guards ``main`` (``ValueError``). Deletes relations → assertions →
        evidence (child rows before the registry row, since foreign_keys=ON),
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

    # Pure pipeline helpers reused VERBATIM from LocalMemoryEngine (same code,
    # not a re-implementation): _rrf/_calibration_explain are plain methods whose
    # only ``self`` access is ``self.policy`` (present on SqliteEngine) / none;
    # the rest are staticmethods.
    _rrf = LocalMemoryEngine._rrf
    _calibration_explain = LocalMemoryEngine._calibration_explain
    _u_curve_order = staticmethod(LocalMemoryEngine._u_curve_order)
    _fit_budget = staticmethod(LocalMemoryEngine._fit_budget)
    _confidence = staticmethod(LocalMemoryEngine._confidence)
    _prediction_set_size = staticmethod(LocalMemoryEngine._prediction_set_size)
    _mark_retrieved_text_as_data = staticmethod(
        LocalMemoryEngine._mark_retrieved_text_as_data
    )
    _merge_schema_fast_path_reports = staticmethod(
        LocalMemoryEngine._merge_schema_fast_path_reports
    )

    def _hits_oracle(self, hits: list[Hit]) -> LocalMemoryEngine:
        """Hydrate a minimal oracle with ONLY the evidence rows the given hits
        reference (each hit's own cid when it is evidence, plus its provenance
        and metadata ``source_evidence_cids``) — the exact rows Local's
        ``_embedding_for_hit`` / ``_independent_corroboration_report`` read for
        these hits. O(hits), never O(tenant-rows). Fetched by cid WITHOUT the
        trust/erased prefilter (corroboration inspects erased/low-trust sources
        too), so the store-touching pipeline helpers delegate to Local's ACTUAL
        bodies with byte-identical inputs."""
        oracle = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
        wanted: dict[str, dict[str, set[str]]] = {}
        for hit in hits:
            cids: set[str] = set()
            if hit.kind == "evidence" and hit.id:
                cids.add(str(hit.id))
            for cid in hit.provenance:
                if cid:
                    cids.add(str(cid))
            raw = (
                hit.metadata.get("source_evidence_cids")
                if isinstance(hit.metadata, dict)
                else None
            )
            if isinstance(raw, list | tuple):
                cids.update(str(c) for c in raw if c)
            elif isinstance(raw, str) and raw:
                cids.add(raw)
            if cids and hit.tenant_id:
                wanted.setdefault(hit.tenant_id, {}).setdefault(
                    hit.branch, set()
                ).update(cids)
        for tenant_id, branches in wanted.items():
            conn = self._connect(tenant_id)
            with self._lock:
                for branch, cids in branches.items():
                    for cid in sorted(cids):
                        row = conn.execute(
                            "SELECT * FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ?",
                            (tenant_id, branch, cid),
                        ).fetchone()
                        if row is not None:
                            ev = _evidence_from_row(row)
                            oracle.evidence[
                                oracle._evidence_key(
                                    ev.tenant_id, ev.branch, ev.cid or ""
                                )
                            ] = ev
        return oracle

    def _mmr(self, query: str, hits: list[Hit], k: int) -> list[Hit]:
        """Security-gated MMR (spec §4.0): Local's ACTUAL ``_mmr`` over a hits-
        scoped oracle so the embedding sourcing (``_embedding_for_hit``,
        stored-embedding gating + metadata side-effects) is byte-identical."""
        return LocalMemoryEngine._mmr(self._hits_oracle(hits), query, hits, k)

    def _apply_standing_scores(self, hits: list[Hit]) -> list[Hit]:
        """Standing re-rank (spec §4.1): Local's ACTUAL body over a hits-scoped
        oracle (independent-corroboration reads only referenced evidence),
        byte-identical to Local."""
        return LocalMemoryEngine._apply_standing_scores(self._hits_oracle(hits), hits)

    def _reality_monitoring_report(self, hits: list[Hit]) -> dict[str, Any]:
        """Reality-monitoring + standing abstention report: Local's ACTUAL body
        over a hits-scoped oracle, byte-identical to Local."""
        return LocalMemoryEngine._reality_monitoring_report(
            self._hits_oracle(hits), hits
        )

    def _record_retrieval_access(self, hits: list[Hit]) -> dict[str, int]:
        """SYNCHRONOUS write-on-read, byte-parity with
        ``LocalMemoryEngine._record_retrieval_access`` (the async-telemetry
        optimization is DEFERRED — shipped-engine parity wins). Run Local's
        ACTUAL body over an oracle hydrated with ONLY the assertions and evidence
        the hits reference (O(hits), not O(tenant-rows)), then persist the touched
        assertion lifecycle fields + evidence lifecycle metadata back to SQLite
        and return Local's counts verbatim."""
        if not hits:
            return {"assertions": 0, "evidence": 0}
        oracle = LocalMemoryEngine(policy=self.policy, adapters=self.adapters)
        # 1. assertions referenced by assertion hits, keyed EXACTLY as Local keys
        #    them so oracle.assertions.get(_branch_key(...)) resolves.
        assertion_refs: dict[str, set[tuple[str, str]]] = {}
        for hit in hits:
            if hit.kind == "working":
                continue
            if hit.kind == "assertion" and hit.id:
                assertion_refs.setdefault(hit.tenant_id, set()).add(
                    (hit.branch, hit.id)
                )
        # 2. evidence refs from hits + hydrated assertions' source cids.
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
        # Take each tenant's write lock BEFORE the first read: a forget or correction
        # committed between the read and the write-back would be overwritten by it.
        with self._lock, ExitStack() as txns:
            for tenant_id in sorted({*assertion_refs, *ev_refs}):
                conn = self._connect(tenant_id)
                txns.enter_context(conn)
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
            for tenant_id, refs in assertion_refs.items():
                conn = self._connect(tenant_id)
                for branch, aid in refs:
                    row = conn.execute(
                        "SELECT * FROM assertions WHERE tenant_id = ? AND branch = ? AND id = ?",
                        (tenant_id, branch, aid),
                    ).fetchone()
                    if row is not None:
                        a = _assertion_from_row(row)
                        oracle.assertions[
                            oracle._branch_key(a.tenant_id, a.branch, a.id)
                        ] = a
            for a in oracle.assertions.values():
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
                        oracle.evidence[
                            oracle._evidence_key(ev.tenant_id, ev.branch, ev.cid or "")
                        ] = ev
            # 3. Local's exact body mutates the oracle dicts in place (its _persist is
            #    a no-op with no store_path); snapshot for the write-back delta.
            a_before = {key: item.to_dict() for key, item in oracle.assertions.items()}
            ev_before = {key: item.to_dict() for key, item in oracle.evidence.items()}
            result = LocalMemoryEngine._record_retrieval_access(oracle, hits)
            # 4. persist only the genuinely-changed rows; the open transactions commit on exit.
            for tenant_id in {*assertion_refs, *ev_refs}:
                conn = self._connect(tenant_id)
                for key, item in oracle.assertions.items():
                    if item.tenant_id == tenant_id and item.to_dict() != a_before.get(
                        key
                    ):
                        self._update_assertion_row(conn, item)
                for key, item in oracle.evidence.items():
                    if item.tenant_id == tenant_id and item.to_dict() != ev_before.get(
                        key
                    ):
                        self._write_evidence_mutable(conn, item)
        return result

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
        """Delegate to the engine-agnostic shared pipeline exactly as
        ``LocalMemoryEngine.retrieve`` does (spec §4.0). SqliteEngine implements
        ``RetrievalPipelineOps`` via the SQL-pushdown channel searches + the ops
        members above; the workspace strip, activation, u-curve, budget,
        calibration/abstention and explain assembly all live in the shared
        orchestrator."""
        return run_retrieval_pipeline(
            self,
            query=query,
            tenant_id=tenant_id,
            branch=branch,
            deep=deep,
            filt=filt,
            policy=self.policy,
            record_access=record_access,
        )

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
        the shared engine-independent ``postgres_engine._derived_evidence_forget_plan``
        — imported here, ``legal_blind=True`` on a legal shred):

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
        from mnemosyne.postgres_engine import (
            _bytes_to_cid,
            _cid_to_bytes,
            _derived_evidence_forget_plan,
        )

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
                    (_cid_to_bytes(row["cid"]), json.loads(row["metadata"] or "{}"))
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
                if legal_blind:
                    _derived_bytes, derived_cids, retained_metadata = (
                        _derived_evidence_forget_plan(
                            cid,
                            candidates,
                            legal_blind=True,
                            source_types={
                                key: str(value.get("source_type") or "")
                                for key, value in cascade_metadata.items()
                            },
                        )
                    )
                else:
                    _derived_bytes, derived_cids, retained_metadata = (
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
                propagated["retained_derived_evidence"] = sorted(
                    _bytes_to_cid(item) for item in retained_metadata
                )
                propagated["trimmed_derived_evidence"] = list(
                    propagated["retained_derived_evidence"]
                )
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
                affected_order = [cid, *derived_cids]
                # Capture original content/user before erasing (needed for the
                # tombstone journal salted-hash — the UPDATE nulls content).
                originals: dict[str, tuple[str, str]] = {}
                if affected_order:
                    placeholders = ",".join("?" for _ in affected_order)
                    for row in conn.execute(
                        f"SELECT cid, content, user_id FROM evidence "
                        f"WHERE tenant_id = ? AND branch = ? AND cid IN ({placeholders})",
                        (tenant_id, branch, *affected_order),
                    ).fetchall():
                        originals[row["cid"]] = (
                            row["content"] or "",
                            row["user_id"] or "",
                        )
                if mode is ErasureMode.HARD_DELETE_LEGAL:
                    for affected_cid in affected_order:
                        conn.execute(
                            "DELETE FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ?",
                            (tenant_id, branch, affected_cid),
                        )
                else:
                    for affected_cid in affected_order:
                        conn.execute(
                            "UPDATE evidence SET content = '', erased = 1, embedding = NULL "
                            "WHERE tenant_id = ? AND branch = ? AND cid = ?",
                            (tenant_id, branch, affected_cid),
                        )
                for retained_bytes, metadata in retained_metadata.items():
                    conn.execute(
                        "UPDATE evidence SET metadata = ? WHERE tenant_id = ? AND branch = ? AND cid = ?",
                        (
                            json_text(metadata),
                            tenant_id,
                            branch,
                            _bytes_to_cid(retained_bytes),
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
                            "subject = '[erased]', predicate = 'erased', object = '[erased]', scope = '{}', calibration = ? "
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
                    else:
                        pref.status = "retracted"
                        pref.valid_to = utc_now()
                        pref.source_evidence_cids = []
                        pref.statement = "[erased]"
                        pref.scope = {}
                        pref.exceptions = {}
                        propagated["retracted_preferences"].append(pref.id)
                    conn.execute(
                        "UPDATE preferences SET record = ? WHERE id = ?",
                        (json_text(pref.to_dict()), pref.id),
                    )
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
                        {
                            **intention_audit_diff(intention, status="cancelled"),
                            **(
                                {"cancel_request": receipt}
                                if receipt is not None
                                else {}
                            ),
                        },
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
                    {
                        **intention_audit_diff(updated, status="scheduled"),
                        **({"update_request": receipt} if receipt is not None else {}),
                    },
                    source="prospective_memory",
                    trust_tier=trust_tier,
                    capability_tags=capability_tags,
                )
                conn.commit()
                return copy.deepcopy(updated)
            except BaseException:
                conn.rollback()
                raise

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
                candidate_results: list[tuple[Intention, dict[str, Any]]] = []
                for intention in tenant_intentions.values():
                    if intention.status != "scheduled" or _is_replayed_evaluation(
                        intention, evaluated_at_utc
                    ):
                        continue
                    fires, signal = _evaluate_trigger(
                        intention,
                        evaluated_at=evaluated_at_utc,
                        context=trigger_context,
                        operating_point=operating_point,
                        tenant_intentions=tenant_intentions,
                    )
                    if fires:
                        candidate_results.append((intention, signal))
                candidate_results.sort(
                    key=lambda result: (result[0].due_at, result[0].intention_id)
                )
                audit_contexts = [
                    intention_audit_context(
                        self._intention_provenance_rows(conn, intention)
                    )
                    for intention, _signal in candidate_results
                ]
                fired: list[Intention] = []
                for (intention, signal), (trust_tier, capability_tags) in zip(
                    candidate_results, audit_contexts, strict=True
                ):
                    occurrence = intention.recurrence_state["occurrence"]
                    fired_occurrence, stored = _advance_intention_after_fire(
                        intention,
                        evaluated_at=evaluated_at_utc,
                        matched_signal=signal,
                    )
                    event_id = intention_fire_receipt_id(
                        tenant_id, intention.intention_id, occurrence
                    )
                    cursor = conn.execute(
                        "UPDATE intentions SET status = ?, due_at = ?, record = ? "
                        "WHERE tenant_id = ? AND intention_id = ? AND status = 'scheduled'",
                        (
                            stored.status,
                            dt_to_json(stored.due_at),
                            json_text(stored.to_dict()),
                            tenant_id,
                            intention.intention_id,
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
                            intention.intention_id,
                            dt_to_json(evaluated_at_utc),
                        ),
                    )
                    fire_diff = {
                        **intention_audit_diff(fired_occurrence, status="fired"),
                        "evaluated_at": evaluated_at_utc.isoformat(),
                        "operating_point": operating_point.to_dict(),
                        "occurrence": occurrence,
                    }
                    if "event_id" in signal:
                        fire_diff["matched_event_id"] = signal["event_id"]
                    if "condition_id" in signal:
                        fire_diff["matched_condition_id"] = signal["condition_id"]
                    self._audit_row(
                        conn,
                        tenant_id,
                        intention.agent_id,
                        "fire_intention",
                        intention.intention_id,
                        fire_diff,
                        source="prospective_memory",
                        trust_tier=trust_tier,
                        capability_tags=capability_tags,
                        event_id=event_id,
                        occurred_at=evaluated_at_utc,
                    )
                    fired.append(fired_occurrence)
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
            return [Intention.from_dict(json.loads(row["record"])) for row in rows]

    # --- observations & knowledge pages (Milestone 2) ------------------------

    def observation_upsert(
        self,
        observation_or_tenant: Observation | dict[str, Any] | str,
        observation: Observation | dict[str, Any] | None = None,
        branch: str = "main",
    ) -> str:
        if isinstance(observation_or_tenant, str) and observation is not None:
            tenant_id = observation_or_tenant
            obs = (
                Observation.from_dict(observation)
                if isinstance(observation, dict)
                else observation
            )
        else:
            obs = (
                Observation.from_dict(observation_or_tenant)
                if isinstance(observation_or_tenant, dict)
                else observation_or_tenant
            )
            tenant_id = obs.tenant_id
        if branch == "main" and getattr(obs, "branch", None):
            branch = obs.branch
        else:
            obs.branch = branch

        with self._lock:
            conn = self._connect(tenant_id)
            self._require_branch(conn, tenant_id, branch)
            verify_observation_proof_quotes(
                obs,
                lambda cid: self.get_evidence(tenant_id, cid, branch=branch),
            )
            ev_rows = [
                self.get_evidence(tenant_id, cid, branch=branch)
                for cid in obs.source_evidence_cids
            ]
            obs.independent_source_count = compute_independent_source_count(
                r for r in ev_rows if r is not None
            )
            obs.standing = compute_dynamic_standing(
                independent_source_count=obs.independent_source_count,
                corroboration_velocity=obs.corroboration_velocity,
                contradiction_count=len(obs.contradiction_history),
                access_velocity=obs.access_velocity,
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
                conn.execute(
                    """
                    UPDATE observations SET
                        user_id = ?, subject = ?, topic = ?, content = ?,
                        proof_quotes = ?, source_evidence_cids = ?, independent_source_count = ?,
                        corroboration_velocity = ?, contradiction_history = ?, freshness_watermark = ?,
                        standing = ?, salience = ?, access_velocity = ?, access_count = ?,
                        last_accessed_at = ?, status = ?, superseded_by = ?, version = ?,
                        trust_tier = ?, sensitivity = ?, access_policy = ?, updated_at = ?
                    WHERE tenant_id = ? AND branch = ? AND observation_id = ?
                    """,
                    (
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
            if validate_custody and obs.status == "active":
                erased_any = False
                for cid in obs.source_evidence_cids:
                    ev = self.get_evidence(tenant_id, cid, branch=branch)
                    if (
                        ev is None
                        or getattr(ev, "erased", False)
                        or getattr(ev, "retired_at", None) is not None
                    ):
                        erased_any = True
                        break
                if erased_any:
                    obs.status = "retracted"
                    obs.standing = min(SELF_GENERATED_CEILING, 0.20)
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
            return [_observation_from_row(r) for r in rows]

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
                "SELECT * FROM observations WHERE tenant_id = ? AND branch = ? AND subject = ? AND topic = ? AND status = 'active'",
                (tenant_id, branch, obs.subject, obs.topic),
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
                "UPDATE observations SET status = 'retracted', standing = 0.0, version = ?, updated_at = ? "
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

    def get_observation_record(
        self, tenant_id: str, observation_id: str, branch: str = "main"
    ) -> dict[str, Any] | None:
        obs = self.observation_get(tenant_id, observation_id, branch=branch)
        return obs.to_dict() if obs is not None else None

    def list_observation_records(
        self,
        tenant_id: str,
        branch: str = "main",
        *,
        subject: str | None = None,
        topic: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        return [
            obs.to_dict()
            for obs in self.observation_list(
                tenant_id,
                branch=branch,
                subject=subject,
                topic=topic,
                status=status or "all",
            )
        ]

    def save_observation_record(
        self,
        tenant_id: str,
        observation_id: str,
        record: dict[str, Any],
        *,
        branch: str = "main",
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            existing = self.observation_get(tenant_id, observation_id, branch=branch)
            if expected_version is not None:
                current_ver = existing.version if existing is not None else 0
                if current_ver != expected_version:
                    raise ValueError(
                        f"Version conflict: expected {expected_version}, got {current_ver}"
                    )
            data = dict(record)
            data["tenant_id"] = tenant_id
            data["branch"] = branch
            data["observation_id"] = observation_id
            obs = Observation.from_dict(data)
            self.observation_upsert(obs, branch=branch)
            saved = self.observation_get(tenant_id, observation_id, branch=branch)
            return saved.to_dict() if saved is not None else record

    @staticmethod
    def _scrub_automatic_knowledge(conn: sqlite3.Connection, tenant_id: str, branch: str,
                                   affected_cids: set[str] | None = None) -> None:
        from mnemosyne.knowledge_pages import scrub_automatic_pages
        records = [_knowledge_page_from_row(r).to_dict() for r in conn.execute(
            "SELECT * FROM knowledge_pages WHERE tenant_id = ? AND branch = ?", (tenant_id, branch))]
        for row in scrub_automatic_pages(records, affected_cids):
            conn.execute("UPDATE knowledge_pages SET title = ?, path = ?, content_markdown = '', "
                         "source_evidence_cids = '[]', source_assertion_ids = '[]', source_observation_ids = '[]', "
                         "maintenance = ?, version = ?, status = ?, updated_at = ? "
                         "WHERE tenant_id = ? AND branch = ? AND page_id = ?",
                         (row["title"], row["path"], json_text(row["maintenance"]), row["version"],
                          row["status"], row["updated_at"], tenant_id, branch, row["page_id"]))

    def knowledge_source_batch(self, tenant_id: str, branch: str = "main", *,
                               collection: str = "assertions", after: str = "",
                               limit: int = 256, ids: list[str] | None = None) -> list[dict[str, Any]]:
        """Bounded keyset scan; no whole-tenant export on a maintenance tick."""
        if collection not in {"assertions", "evidence"} or not 1 <= limit <= 4096:
            raise ValueError("invalid knowledge source scan")
        key = "id" if collection == "assertions" else "cid"
        where = ""
        args: list[Any] = [tenant_id, branch, after]
        if ids is not None:
            if not ids:
                return []
            where = f" AND {key} IN ({','.join('?' for _ in ids)})"
            args.extend(ids)
        args.append(limit)
        with self._lock:
            rows = self._connect(tenant_id).execute(
                f"SELECT * FROM {collection} WHERE tenant_id = ? AND branch = ? AND {key} > ?"
                f"{where} ORDER BY {key} LIMIT ?", args).fetchall()
        parser = _assertion_from_row if collection == "assertions" else _evidence_from_row
        return [parser(row).to_dict() for row in rows]

    def knowledge_page_create(
        self,
        page_or_tenant: KnowledgePage | dict[str, Any] | str,
        page: KnowledgePage | dict[str, Any] | None = None,
        branch: str = "main",
    ) -> str:
        if isinstance(page_or_tenant, str) and page is not None:
            tenant_id = page_or_tenant
            kp = KnowledgePage.from_dict(page) if isinstance(page, dict) else page
        else:
            kp = (
                KnowledgePage.from_dict(page_or_tenant)
                if isinstance(page_or_tenant, dict)
                else page_or_tenant
            )
            tenant_id = kp.tenant_id
        if branch == "main" and getattr(kp, "branch", None):
            branch = kp.branch
        else:
            kp.branch = branch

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
                "AND status NOT IN ('retired', 'archived')",
                (tenant_id, branch, kp.path),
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
            conn.execute(
                """
                INSERT INTO knowledge_pages (
                    tenant_id, branch, page_id, user_id, path, title, content_markdown,
                    source_observation_ids, source_assertion_ids, source_evidence_cids,
                    tags, version, status, trust_tier, sensitivity, access_policy, maintenance,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    json_text(kp.maintenance),
                    created_at,
                    updated_at,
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
        if isinstance(page_or_tenant, str) and page is not None:
            tenant_id = page_or_tenant
            kp = KnowledgePage.from_dict(page) if isinstance(page, dict) else page
        else:
            kp = (
                KnowledgePage.from_dict(page_or_tenant)
                if isinstance(page_or_tenant, dict)
                else page_or_tenant
            )
            tenant_id = kp.tenant_id
        if branch == "main" and getattr(kp, "branch", None):
            branch = kp.branch
        else:
            kp.branch = branch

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
            if kp.path != current.path:
                conflict_row = conn.execute(
                    "SELECT page_id FROM knowledge_pages WHERE tenant_id = ? AND branch = ? AND path = ? "
                    "AND page_id != ? AND status NOT IN ('retired', 'archived')",
                    (tenant_id, branch, kp.path, kp.page_id),
                ).fetchone()
                if conflict_row is not None:
                    raise KnowledgePageConflict(
                        f"KnowledgePage already exists at path '{kp.path}'"
                    )
            new_version = current.version + 1
            updated_at = dt_to_json(utc_now())
            changed = conn.execute(
                """
                UPDATE knowledge_pages SET
                    user_id = ?, path = ?, title = ?, content_markdown = ?,
                    source_observation_ids = ?, source_assertion_ids = ?, source_evidence_cids = ?,
                    tags = ?, version = ?, status = ?, trust_tier = ?, sensitivity = ?,
                    access_policy = ?, maintenance = ?, updated_at = ?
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
                    json_text(kp.maintenance),
                    updated_at,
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
    ) -> KnowledgePage | None:
        actual_branch = branch
        actual_page_id = page_id
        actual_path = path

        if page_id_or_path_or_branch is not None:
            if page_id is not None or path is not None:
                actual_branch = page_id_or_path_or_branch
            else:
                if "/" in page_id_or_path_or_branch:
                    actual_path = page_id_or_path_or_branch
                else:
                    actual_page_id = page_id_or_path_or_branch

        with self._lock:
            conn = self._connect(tenant_id)
            row = None
            if actual_page_id is not None:
                row = conn.execute(
                    "SELECT * FROM knowledge_pages WHERE tenant_id = ? AND branch = ? AND page_id = ?",
                    (tenant_id, actual_branch, actual_page_id),
                ).fetchone()
            elif actual_path is not None:
                norm = validate_knowledge_page_path(actual_path)
                row = conn.execute(
                    "SELECT * FROM knowledge_pages WHERE tenant_id = ? AND branch = ? AND path = ? "
                    "AND status NOT IN ('retired', 'archived')",
                    (tenant_id, actual_branch, norm),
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
    ) -> list[KnowledgePage]:
        with self._lock:
            conn = self._connect(tenant_id)
            query = "SELECT * FROM knowledge_pages WHERE tenant_id = ? AND branch = ?"
            params: list[Any] = [tenant_id, branch]
            if status != "all":
                query += " AND status = ?"
                params.append(status)
            query += " ORDER BY path ASC LIMIT ?"
            params.append(limit)
            rows = conn.execute(query, tuple(params)).fetchall()
            pages = [_knowledge_page_from_row(r) for r in rows]
            prefix = path_prefix or folder
            if prefix is not None:
                norm_prefix = prefix.strip().lower().rstrip("/") + "/"
                pages = [
                    p
                    for p in pages
                    if p.path.startswith(norm_prefix)
                    or p.path == prefix.strip().lower()
                ]
            if tags:
                tag_set = set(tags)
                pages = [p for p in pages if tag_set.issubset(set(p.tags))]
            if status == "active":
                from mnemosyne.knowledge_maintenance import automatic_page_current
                pages = [p for p in pages if automatic_page_current(self, p)]
            return pages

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
    ) -> str:
        page = self.knowledge_page_get(
            tenant_id,
            page_id_or_path_or_branch,
            branch=branch,
            page_id=page_id,
            path=path,
            validate_custody=False,
        )
        if page is None:
            ident = page_id or path or page_id_or_path_or_branch
            raise CustodyNotFoundError(f"KnowledgePage '{ident}' not found")
        return render_knowledge_page_markdown(
            page,
            get_observation=lambda oid: self.observation_get(
                tenant_id, oid, branch=branch, validate_custody=False
            ),
            get_evidence=lambda cid: self.get_evidence(tenant_id, cid, branch=branch),
            include_frontmatter=include_frontmatter,
            include_citations_ledger=include_citations_ledger,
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
    ) -> bool:
        page = self.knowledge_page_get(
            tenant_id,
            page_id_or_path_or_branch,
            branch=branch,
            page_id=page_id,
            path=path,
            validate_custody=False,
        )
        if page is None:
            return False
        with self._lock:
            conn = self._connect(tenant_id)
            new_version = page.version + 1
            updated_at = dt_to_json(utc_now())
            conn.execute(
                "UPDATE knowledge_pages SET status = 'archived', version = ?, updated_at = ? "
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

    def knowledge_page_refresh(
        self,
        tenant_id: str,
        page_id_or_path_or_branch: str | None = None,
        branch: str = "main",
        *,
        page_id: str | None = None,
        path: str | None = None,
    ) -> KnowledgePage | None:
        return self.knowledge_page_get(
            tenant_id,
            page_id_or_path_or_branch,
            branch=branch,
            page_id=page_id,
            path=path,
            validate_custody=True,
        )

    def get_knowledge_page_record(
        self, tenant_id: str, page_id_or_path: str, branch: str = "main"
    ) -> dict[str, Any] | None:
        page = self.knowledge_page_get(
            tenant_id, page_id_or_path, branch=branch, validate_custody=False
        )
        return page.to_dict() if page is not None else None

    def list_knowledge_page_records(
        self, tenant_id: str, branch: str = "main"
    ) -> list[dict[str, Any]]:
        return [
            p.to_dict()
            for p in self.knowledge_page_list(tenant_id, branch=branch, status="all")
        ]

    def save_knowledge_page_record(
        self,
        tenant_id: str,
        page_id: str,
        record: dict[str, Any],
        *,
        branch: str = "main",
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            existing = self.knowledge_page_get(
                tenant_id, page_id, branch=branch, validate_custody=False
            )
            data = dict(record)
            data["tenant_id"] = tenant_id
            data["branch"] = branch
            data["page_id"] = page_id
            page = KnowledgePage.from_dict(data)
            if existing is None:
                self.knowledge_page_create(page, branch=branch)
                saved = self.knowledge_page_get(
                    tenant_id, page_id, branch=branch, validate_custody=False
                )
                return saved.to_dict() if saved is not None else record
            else:
                saved = self.knowledge_page_update(
                    page, branch=branch, expected_version=expected_version
                )
                return saved.to_dict()

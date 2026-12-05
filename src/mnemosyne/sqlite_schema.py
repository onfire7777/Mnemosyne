"""SqliteEngine per-tenant schema — applied idempotently on open (Phase-2 Task 2).

Why this DDL lives in Python instead of ``sql/schema.sql``
----------------------------------------------------------
The Postgres convention does not transfer: Postgres base DDL is applied
EXTERNALLY (the compose ``docker-entrypoint-initdb.d`` mount) and Python only
runs incremental ``_ensure_*_schema`` statements inside operations. SQLite has
no external provisioning step, so SqliteEngine is the repo's first Python-side
base-DDL creator: every statement below is ``CREATE ... IF NOT EXISTS`` and the
engine applies the whole list on first open of each tenant file. Keeping the
DDL out of ``sql/schema.sql`` is also load-bearing — that file is doubly
pinned as Postgres-only by config-drift check G (``CREATE TABLE`` names are
regex-mirrored into ``config/drift-baseline.toml`` ``[schema].required_tables``)
and by ``tests/test_nfrs_and_schema.py``'s string pins.

Storage conventions (locked by the Phase-2 grounding, R7)
---------------------------------------------------------
* One SQLite file per tenant: ``tenant_id`` columns are constant within a
  file but kept so SQL stays portable with the Postgres shapes; Postgres RLS
  is replaced by file-per-tenant isolation.
* External tenant/user/session ids are stored VERBATIM (no uuid5 mapping).
* JSON values are TEXT via ``json.dumps(sort_keys=True)`` (:func:`json_text`).
* Timestamps are TEXT via ``models.dt_to_json`` (trailing ``"Z"``) — never
  ``datetime.isoformat()`` output, whose ``"+00:00"`` suffix sorts differently
  and would corrupt lexicographic window predicates.
* CIDs are TEXT hex (exports and ``Hit.id`` use hex strings).
* Embeddings are packed little-endian f64 BLOBs (:func:`pack_embedding`), the
  Phase-1 handoff consumed zero-copy by the Task-4 dense-scan seam.

The 13 ``LocalMemoryEngine._persist`` collections map to: ``meta['policy']``
(policy), the ``branches`` registry table, eight item tables (evidence,
assertions, relations, preferences, justifications, contradictions,
calibrations, entities) with exactly the uniqueness keys the Local dicts
encode, and three append-ordered log tables (audit_log, deletion_log,
merge_log). ``runtime_jobs`` mirrors PostgresQueue's DDL shape for the
durable queue lane (Task 6); ``meta`` carries ``schema_version`` and
projection watermarks (Task 8). Task 4 adds ``evidence_fts`` (an FTS5 virtual
table + INSERT/UPDATE/DELETE sync triggers) as the lexical candidate-recall
index; it is prefilter-only — the shared ``lexical_score`` rescore is the sole
ranking authority.
"""
from __future__ import annotations

import array
import os
import json
import sqlite3
import struct
import sys
import time
from typing import Any

from mnemosyne.models import OPERATIONAL_SOURCE_TYPES_SQL

SCHEMA_VERSION = 1

# Applied on every connect (spec §4.2): durable WAL writes, enforced FKs, and
# a bounded busy wait so concurrent per-tenant access degrades loudly.
BUSY_TIMEOUT_MS = 5000
PRAGMA_STATEMENTS: tuple[str, ...] = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA synchronous=FULL",
    "PRAGMA foreign_keys=ON",
    f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}",
    # Zero freed cells so forgotten text does not stay readable in free pages.
    "PRAGMA secure_delete=ON",
    # Truncate the WAL at the first commit after each reset so stale frames
    # (pre-forget page images) do not survive past the write position.
    "PRAGMA journal_size_limit=0",
    # Safe read/memory performance tuning (64 MiB page cache, 256 MiB mmap, RAM temps).
    "PRAGMA cache_size=-65536",
    "PRAGMA mmap_size=268435456",
    "PRAGMA temp_store=MEMORY",
)


def configure_connection(conn: sqlite3.Connection) -> None:
    """Enable WAL even when several clients open a new database at once."""
    # SQLite may return SQLITE_BUSY immediately during a journal-mode lock
    # upgrade, without invoking its built-in busy handler. Only retry busy
    # responses, within the same five-second budget as ordinary writes.
    deadline = time.monotonic() + 5.0
    for pragma in PRAGMA_STATEMENTS:
        while True:
            try:
                conn.execute(pragma)
                break
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", 0)
                if (code & 0xFF) != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                    raise
                time.sleep(0.025)


ENSURE_STATEMENTS: list[str] = [
    # branch registry (PG-shaped: sql/schema.sql branches table, head included
    # for portability); the engine seeds a protected 'main' row per tenant.
    """
    CREATE TABLE IF NOT EXISTS branches (
        tenant_id TEXT NOT NULL,
        name TEXT NOT NULL DEFAULT 'main',
        from_branch TEXT,
        kind TEXT NOT NULL DEFAULT 'scratch',
        head BLOB,
        created_at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, name)
    )
    """,
    # evidence — UNIQUE(tenant_id, branch, cid); columns mirror the Evidence
    # model field-for-field so rows rehydrate through Evidence.from_dict.
    """
    CREATE TABLE IF NOT EXISTS evidence (
        tenant_id TEXT NOT NULL,
        branch TEXT NOT NULL DEFAULT 'main',
        cid TEXT NOT NULL,
        user_id TEXT NOT NULL,
        actor TEXT NOT NULL,
        source_type TEXT NOT NULL,
        content TEXT NOT NULL,
        source_identity TEXT,
        document_segment_id TEXT,
        session_id TEXT,
        metadata TEXT NOT NULL DEFAULT '{}',
        content_pointer TEXT,
        modality TEXT NOT NULL DEFAULT 'text',
        embedding BLOB,
        signed_provenance TEXT,
        trust_tier INTEGER NOT NULL DEFAULT 0,
        capability_tags TEXT NOT NULL DEFAULT '[]',
        sensitivity INTEGER NOT NULL DEFAULT 0,
        access_policy TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        erased INTEGER NOT NULL DEFAULT 0,
        retired_at TEXT,
        temporal_anchors TEXT NOT NULL DEFAULT '',
        anchor_version INTEGER NOT NULL DEFAULT 0,
        temporal_intervals TEXT,
        PRIMARY KEY (tenant_id, branch, cid),
        FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name)
    )
    """,
    "CREATE INDEX IF NOT EXISTS evidence_erased_idx ON evidence(tenant_id, branch) WHERE erased = 1",
    "CREATE INDEX IF NOT EXISTS evidence_scope_source_idx ON evidence(tenant_id, branch, erased, source_type, trust_tier, sensitivity)",
    "CREATE INDEX IF NOT EXISTS evidence_scope_created_idx ON evidence(tenant_id, branch, erased, source_type, created_at)",
    # Cross-branch "any live copy of this cid" probe (journal publish and forget).
    "CREATE INDEX IF NOT EXISTS evidence_tenant_cid_live_idx ON evidence(tenant_id, cid) WHERE erased = 0",
    # assertions — UNIQUE(tenant_id, branch, id); columns mirror the Assertion
    # model (datetimes as dt_to_json TEXT for lexicographic as-of windows).
    """
    CREATE TABLE IF NOT EXISTS assertions (
        tenant_id TEXT NOT NULL,
        branch TEXT NOT NULL DEFAULT 'main',
        id TEXT NOT NULL,
        user_id TEXT,
        subject TEXT NOT NULL,
        predicate TEXT NOT NULL,
        object TEXT NOT NULL,
        scope TEXT NOT NULL DEFAULT '{}',
        confidence REAL NOT NULL DEFAULT 0.7,
        calibration TEXT NOT NULL DEFAULT '{}',
        valid_from TEXT NOT NULL,
        valid_to TEXT,
        transaction_time TEXT NOT NULL,
        expired_at TEXT,
        justification_id TEXT,
        source_evidence_cids TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'candidate' CHECK (
            status IN ('candidate', 'active', 'superseded', 'contested', 'quarantined', 'retracted')
        ),
        version INTEGER NOT NULL DEFAULT 1,
        superseded_by TEXT,
        trust_tier INTEGER NOT NULL DEFAULT 0,
        sensitivity INTEGER NOT NULL DEFAULT 0,
        access_policy TEXT NOT NULL DEFAULT '{}',
        last_accessed TEXT,
        access_count INTEGER NOT NULL DEFAULT 0,
        embedding BLOB,
        PRIMARY KEY (tenant_id, branch, id),
        FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name)
    )
    """,
    # branch() gives its assertion and relation copies fresh ids. This records
    # which row each copy came from, so a merge back replays a copy onto its
    # original instead of inserting it beside it. Ids only, no content.
    """
    CREATE TABLE IF NOT EXISTS branch_copies (
        tenant_id TEXT NOT NULL,
        branch TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('assertion', 'relation')),
        id TEXT NOT NULL,
        origin_id TEXT NOT NULL,
        PRIMARY KEY (tenant_id, branch, kind, id)
    )
    """,
    # An upsert given another branch's id finds this branch's copy of that row.
    """
    CREATE INDEX IF NOT EXISTS branch_copies_origin_idx
        ON branch_copies (tenant_id, branch, kind, origin_id)
    """,
    # An upsert reads one attribute of one subject, never the whole branch;
    # the predicate column lets it list a subject's spellings from the index.
    """
    CREATE INDEX IF NOT EXISTS assertions_tenant_branch_subject_predicate_idx
        ON assertions (tenant_id, branch, subject, predicate)
    """,
    # relations — UNIQUE(tenant_id, branch, id); mirrors the Relation model.
    """
    CREATE TABLE IF NOT EXISTS relations (
        tenant_id TEXT NOT NULL,
        branch TEXT NOT NULL DEFAULT 'main',
        id TEXT NOT NULL,
        source TEXT NOT NULL,
        predicate TEXT NOT NULL,
        target TEXT NOT NULL,
        confidence REAL NOT NULL DEFAULT 0.7,
        weight REAL NOT NULL DEFAULT 1.0,
        valid_from TEXT NOT NULL,
        valid_to TEXT,
        recorded_at TEXT,
        expired_at TEXT,
        justification_id TEXT,
        status TEXT NOT NULL DEFAULT 'active',
        source_evidence_cids TEXT NOT NULL DEFAULT '[]',
        access_policy TEXT NOT NULL DEFAULT '{}',
        PRIMARY KEY (tenant_id, branch, id),
        FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name)
    )
    """,
    # preferences / justifications / contradictions — PK(id); the record
    # column holds the full to_dict() JSON so rows rehydrate through the
    # exact model constructors (Preference.from_dict etc.), byte-identically
    # to LocalMemoryEngine's JSON store round-trip.
    """
    CREATE TABLE IF NOT EXISTS preferences (
        id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        record TEXT NOT NULL,
        embedding BLOB
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS justifications (
        id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        record TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS contradictions (
        id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        record TEXT NOT NULL
    )
    """,
    # calibrations — PK(tenant_id, memory_type); record rehydrates via
    # CalibrationSet(**json.loads(record)).
    """
    CREATE TABLE IF NOT EXISTS calibrations (
        tenant_id TEXT NOT NULL,
        memory_type TEXT NOT NULL,
        record TEXT NOT NULL,
        PRIMARY KEY (tenant_id, memory_type)
    )
    """,
    # isotonic_calibrators — PK(tenant_id, memory_type); record rehydrates via
    # IsotonicCalibrator.from_dict(json.loads(record)).
    """
    CREATE TABLE IF NOT EXISTS isotonic_calibrators (
        tenant_id TEXT NOT NULL,
        memory_type TEXT NOT NULL,
        record TEXT NOT NULL,
        PRIMARY KEY (tenant_id, memory_type)
    )
    """,
    # entities — PK(tenant_id, canonical); plain dict rows (dict(row) shape).
    """
    CREATE TABLE IF NOT EXISTS entities (
        tenant_id TEXT NOT NULL,
        canonical TEXT NOT NULL,
        record TEXT NOT NULL,
        PRIMARY KEY (tenant_id, canonical)
    )
    """,
    # Advisory models are deliberately separate from evidence/projections.
    """
    CREATE TABLE IF NOT EXISTS mental_models (
        tenant_id TEXT NOT NULL,
        branch TEXT NOT NULL,
        model_id TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version > 0),
        record TEXT NOT NULL,
        PRIMARY KEY (tenant_id, branch, model_id),
        FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name)
    )
    """,
    # Owner-scoped source manifests are committed with their evidence changes.
    """
    CREATE TABLE IF NOT EXISTS documents (
        tenant_id TEXT NOT NULL,
        branch TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        document_id TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK (revision > 0),
        record TEXT NOT NULL,
        PRIMARY KEY (tenant_id, branch, owner_id, document_id),
        FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name)
    )
    """,
    # intentions — PK(tenant_id, intention_id); the record column holds the
    # full Intention.to_dict() JSON so rows rehydrate through Intention.from_dict
    # exactly (same pattern as preferences/justifications/contradictions). The
    # status and due_at columns are denormalized from the record JSON so the
    # evaluate_due_intentions scan and the forget cascade can filter in SQL
    # without parsing every record. due_at is stored as the ISO-8601 string
    # Local's to_dict emits (``.isoformat()``); comparisons are lexicographic on
    # UTC-normalized instants, matching Local's (due_at, intention_id) order.
    """
    CREATE TABLE IF NOT EXISTS intentions (
        tenant_id TEXT NOT NULL,
        intention_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'scheduled'
            CHECK (status IN ('scheduled', 'cancelled', 'fired')),
        due_at TEXT NOT NULL,
        record TEXT NOT NULL,
        PRIMARY KEY (tenant_id, intention_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS intentions_tenant_status_due_idx
        ON intentions(tenant_id, status, due_at, intention_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS intention_fire_receipts (
        event_id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        intention_id TEXT NOT NULL,
        occurred_at TEXT NOT NULL
    )
    """,
    # audit/deletion/merge logs — append-ordered plain dict rows persisted
    # verbatim (seq preserves LocalMemoryEngine's list ordering).
    """
    CREATE TABLE IF NOT EXISTS audit_log (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        tenant_id TEXT,
        record TEXT NOT NULL
    )
    """,
    # json_valid: one malformed row must not make the index build, and so the open, fail.
    "CREATE INDEX IF NOT EXISTS audit_log_record_id_idx ON audit_log(json_extract(record, '$.id')) WHERE json_valid(record)",
    """
    CREATE TABLE IF NOT EXISTS deletion_log (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        tenant_id TEXT,
        record TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS merge_log (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        tenant_id TEXT,
        record TEXT NOT NULL
    )
    """,
    # runtime_jobs — PostgresQueue's runtime_jobs DDL adapted for SQLite
    # (UUID -> TEXT id, JSONB -> TEXT, timestamptz -> dt_to_json TEXT; the RLS
    # policy is replaced by file-per-tenant isolation). Consumed by Task 6's
    # SqliteQueue.
    """
    CREATE TABLE IF NOT EXISTS runtime_jobs (
        id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        payload TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'queued' CHECK (
            status IN ('queued', 'running', 'retry', 'complete', 'dead')
        ),
        attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
        last_error TEXT,
        result TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS runtime_jobs_tenant_status_kind_idx
        ON runtime_jobs(tenant_id, status, kind, created_at)
    """,
    # meta — schema_version, the serialized OperatingPolicy, and projection
    # watermarks (Task 8).
    """
    CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    # No longer written (nothing read it); kept so old rows are still purged on forget.
    # embedding_cache (Task 8, A1) — subject-scoped embedding cache. The
    # PRIMARY KEY is (cache_key, model_id); ``cache_key`` is the STORED evidence
    # row cid, which ``ids.evidence_cid`` already subject-salts (mixes user_id
    # into the content address) for sensitivity >= 2 or detected PII. Reusing
    # that cid as the key is what CLOSES the dedup-oracle rail: two subjects with
    # identical S2+/PII plaintext get different cids, so a cross-subject probe
    # can never confirm a hit (privacy class 10). ``tenant_id`` is redundant in a
    # one-file-per-tenant store but kept for SQL portability. Admission is gated
    # app-side by ``vector_partition_for_item`` (never S4/embed_ok:false/
    # restricted/held/unknown-policy; S3 only under a sensitive-embedding
    # deployment flag which does not exist today → S3 fails closed).
    """
    CREATE TABLE IF NOT EXISTS embedding_cache (
        tenant_id TEXT NOT NULL,
        cache_key TEXT NOT NULL,
        model_id TEXT NOT NULL,
        embedding BLOB NOT NULL,
        dims INTEGER NOT NULL,
        sensitivity INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, cache_key, model_id)
    )
    """,
    # graph_ppr_cache (Task 8) — materialized cached-PPR payloads read by
    # ``graph_ppr(use_cache=True)``. Keyed by (branch, seed_hash, as_of_key);
    # ``relation_fingerprint`` is the relations+source-custody watermark captured
    # BEFORE the live recompute (TOCTOU-safe), so a later read recomputes the
    # watermark and serves the payload only on an exact match (else falls through
    # to a live traversal). Freshness/versioning is tracked out-of-band in a
    # per-tenant ``ProjectionRegistry`` (projections.json).
    """
    CREATE TABLE IF NOT EXISTS graph_ppr_cache (
        tenant_id TEXT NOT NULL,
        branch TEXT NOT NULL DEFAULT 'main',
        seed_hash TEXT NOT NULL,
        as_of_key TEXT NOT NULL,
        relation_fingerprint TEXT NOT NULL,
        cache_depth INTEGER NOT NULL,
        seeds TEXT NOT NULL,
        hits TEXT NOT NULL,
        refreshed_at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, branch, seed_hash, as_of_key)
    )
    """,
    # working_memory — tenant/session/item composite identity. Working items
    # deliberately have no durable-memory foreign key: their provenance is
    # checked by the engine before every write and read, while this plane stays
    # short-lived and cannot be promoted implicitly.
    """
    CREATE TABLE IF NOT EXISTS working_memory (
        tenant_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        item_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        task_id TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        trust_tier INTEGER NOT NULL DEFAULT 0 CHECK (trust_tier BETWEEN 0 AND 4),
        capability_tags TEXT NOT NULL DEFAULT '[]',
        sensitivity INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'expired')),
        expired_at TEXT,
        evidence_ids TEXT NOT NULL DEFAULT '[]',
        access_policy TEXT NOT NULL DEFAULT '{}',
        metadata TEXT NOT NULL DEFAULT '{}',
        salience REAL NOT NULL DEFAULT 0.5 CHECK (salience >= 0.0 AND salience <= 1.0),
        access_count INTEGER NOT NULL DEFAULT 0 CHECK (access_count >= 0),
        last_accessed_at TEXT,
        superseded_by TEXT,
        PRIMARY KEY (tenant_id, session_id, item_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS working_memory_scope_expiry_idx
        ON working_memory(tenant_id, session_id, status, expires_at, item_id)
    """,
    # observations — First-class evolving observations with proof quotes
    """
    CREATE TABLE IF NOT EXISTS observations (
        tenant_id TEXT NOT NULL,
        branch TEXT NOT NULL DEFAULT 'main',
        observation_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        subject TEXT NOT NULL,
        topic TEXT NOT NULL,
        content TEXT NOT NULL,
        proof_quotes TEXT NOT NULL DEFAULT '[]',
        source_evidence_cids TEXT NOT NULL DEFAULT '[]',
        independent_source_count INTEGER NOT NULL DEFAULT 1 CHECK (independent_source_count >= 0),
        corroboration_velocity REAL NOT NULL DEFAULT 0.0,
        contradiction_history TEXT NOT NULL DEFAULT '[]',
        freshness_watermark TEXT,
        standing REAL NOT NULL DEFAULT 0.51 CHECK (standing >= 0.0 AND standing <= 1.0),
        salience REAL NOT NULL DEFAULT 0.5 CHECK (salience >= 0.0 AND salience <= 1.0),
        access_velocity REAL NOT NULL DEFAULT 0.0,
        access_count INTEGER NOT NULL DEFAULT 0 CHECK (access_count >= 0),
        last_accessed_at TEXT,
        status TEXT NOT NULL DEFAULT 'active' CHECK (
            status IN ('active', 'superseded', 'retracted', 'quarantined', 'contested')
        ),
        superseded_by TEXT,
        version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
        trust_tier INTEGER NOT NULL DEFAULT 0,
        sensitivity INTEGER NOT NULL DEFAULT 0,
        access_policy TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        embedding BLOB,
        PRIMARY KEY (tenant_id, branch, observation_id),
        FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS observations_tenant_branch_subject_idx
        ON observations(tenant_id, branch, subject, status)
    """,
    """
    CREATE INDEX IF NOT EXISTS observations_tenant_branch_topic_idx
        ON observations(tenant_id, branch, topic, status)
    """,
    # knowledge_pages — Living wiki-style projections with markdown and inline citations
    """
    CREATE TABLE IF NOT EXISTS knowledge_pages (
        tenant_id TEXT NOT NULL,
        branch TEXT NOT NULL DEFAULT 'main',
        page_id TEXT NOT NULL,
        user_id TEXT NOT NULL DEFAULT '',
        path TEXT NOT NULL,
        title TEXT NOT NULL,
        content_markdown TEXT NOT NULL,
        source_observation_ids TEXT NOT NULL DEFAULT '[]',
        source_assertion_ids TEXT NOT NULL DEFAULT '[]',
        source_evidence_cids TEXT NOT NULL DEFAULT '[]',
        tags TEXT NOT NULL DEFAULT '[]',
        version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
        status TEXT NOT NULL DEFAULT 'active' CHECK (
            status IN ('active', 'stale', 'retired', 'archived', 'draft')
        ),
        trust_tier INTEGER NOT NULL DEFAULT 0,
        sensitivity INTEGER NOT NULL DEFAULT 0,
        access_policy TEXT NOT NULL DEFAULT '{}',
        maintenance TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        embedding BLOB,
        PRIMARY KEY (tenant_id, branch, page_id),
        FOREIGN KEY (tenant_id, branch) REFERENCES branches(tenant_id, name)
    )
    """,
    # Hand-made page paths are unique per owner, not tenant-wide.
    "DROP INDEX IF EXISTS knowledge_pages_tenant_branch_path_idx",
    """
    CREATE UNIQUE INDEX IF NOT EXISTS knowledge_pages_tenant_branch_user_path_idx
        ON knowledge_pages(tenant_id, branch, user_id, path) WHERE status != 'retired' AND status != 'archived'
    """,
    # evidence_fts (Task 4) — FTS5 candidate-recall index over evidence.content.
    #
    # The unicode61 tokenizer splits on ``_`` as mnemosyne.text's tokenizer
    # does for identifier parts (``api_port`` also yields ``api`` and ``port``;
    # a quoted ``"api_port"`` MATCH is the phrase ``api port``). That makes the
    # ``[a-z0-9_]+`` ``fts_safe_query`` predicate sound: for a query whose every
    # token is unicode61-safe, the FTS MATCH candidate set is a SUPERSET of the
    # rows ``lexical_score`` would score > 0, so the app-side rescore (which is the
    # ONLY ranking authority — FTS5 never ranks) reproduces LocalMemoryEngine's
    # full-scan result exactly. Tokens carrying ``:+./-`` are unsafe (unicode61
    # would split them differently) → the engine full-scans instead of
    # prefiltering. The shadow tables (evidence_fts_{data,idx,content,docsize,
    # config}) are created implicitly; table-presence assertions use ``<=`` so
    # they are additive.
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS evidence_fts USING fts5(
        cid UNINDEXED,
        tenant_id UNINDEXED,
        branch UNINDEXED,
        content,
        tokenize = "unicode61"
    )
    """,
    # Keep evidence_fts in lockstep with non-operational evidence rows (standard
    # external trigger pattern). Operational learning_tool_result rows are skipped
    # so raw tool stdout never bloats the lexical index; include_operational reads
    # scan evidence directly.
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
    """,
    f"""
    CREATE TRIGGER IF NOT EXISTS evidence_fts_ad AFTER DELETE ON evidence
    WHEN old.source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL}
    BEGIN
        DELETE FROM evidence_fts WHERE rowid = old.rowid;
    END
    """,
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
    """,
    # evidence_segment_vectors — derived per-segment vectors of long embedded
    # evidence (char spans of its content), never exported or cited on their own.
    # They live exactly as long as the row's text and own vector: the triggers
    # below drop them on erasure, deletion, or any change to either, whichever
    # path makes it. AUTOINCREMENT keeps ``seq`` rising, so (count, max seq)
    # moves on every write and keys the engine's in-memory copy.
    """
    CREATE TABLE IF NOT EXISTS evidence_segment_vectors (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        tenant_id TEXT NOT NULL,
        branch TEXT NOT NULL,
        cid TEXT NOT NULL,
        segment_index INTEGER NOT NULL,
        char_start INTEGER NOT NULL,
        char_end INTEGER NOT NULL,
        embedding BLOB NOT NULL,
        UNIQUE (tenant_id, branch, cid, segment_index)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS evidence_segment_vectors_au
    AFTER UPDATE OF embedding, content, erased ON evidence
    WHEN OLD.embedding IS NOT NEW.embedding OR OLD.content IS NOT NEW.content OR NEW.erased != 0
    BEGIN
        DELETE FROM evidence_segment_vectors
        WHERE tenant_id = OLD.tenant_id AND branch = OLD.branch AND cid = OLD.cid;
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS evidence_segment_vectors_ad AFTER DELETE ON evidence
    BEGIN
        DELETE FROM evidence_segment_vectors
        WHERE tenant_id = OLD.tenant_id AND branch = OLD.branch AND cid = OLD.cid;
    END
    """,
]


def json_text(value: Any) -> str:
    """Canonical JSON TEXT for SQLite columns (sorted keys, Local-store shape)."""
    return json.dumps(value, sort_keys=True)


_EMBEDDING_MAGIC_F32 = b"MNEMF32\x00"
_EMBEDDING_MAGIC_F16 = b"MNEMF16\x00"


def stored_embedding_dtype() -> str:
    """Width the SQLite engine writes vectors in: f64 (default, byte parity with Local)
    or opt-in f32 (``MNEMOSYNE_SQLITE_EMBEDDING_DTYPE=f32``: half the disk and hydrate
    I/O, f32-rounded values). Reads always widen to f64, so scans keep one kernel."""
    return "f32" if os.environ.get("MNEMOSYNE_SQLITE_EMBEDDING_DTYPE", "").strip().lower() == "f32" else "f64"


def pack_embedding(
    embedding: list[float] | None, *, dtype: str = "f64"
) -> bytes | None:
    """Pack an embedding as a little-endian BLOB.

    Default ``dtype="f64"`` emits raw little-endian IEEE-754 float64 bytes for
    zero-copy ``dense_scan_packed`` parity. Opt-in ``dtype="f32"`` and
    ``dtype="f16"`` prepend an 8-byte aligned magic header (``MNEMF32\\x00`` /
    ``MNEMF16\\x00``) so :func:`unpack_embedding` decodes all formats seamlessly.
    """
    if embedding is None:
        return None
    if dtype == "f64":
        packed = array.array("d", (float(value) for value in embedding))
        if sys.byteorder == "big":  # pragma: no cover — no supported big-endian target
            packed.byteswap()
        return packed.tobytes()
    if dtype == "f32":
        packed_f32 = array.array("f", (float(value) for value in embedding))
        if sys.byteorder == "big":  # pragma: no cover — no supported big-endian target
            packed_f32.byteswap()
        return _EMBEDDING_MAGIC_F32 + packed_f32.tobytes()
    if dtype == "f16":
        n = len(embedding)
        if n == 0:
            return _EMBEDDING_MAGIC_F16
        return _EMBEDDING_MAGIC_F16 + struct.pack(
            f"<{n}e", *(float(value) for value in embedding)
        )
    raise ValueError(f"unsupported embedding pack dtype: {dtype!r}")


def unpack_embedding(blob: bytes | None) -> list[float] | None:
    """Inverse of :func:`pack_embedding`; supports raw f64 and tagged f32/f16 BLOBs."""
    if blob is None:
        return None
    if isinstance(blob, memoryview):  # a row of a shared packed f64 buffer
        return list(blob.cast("d"))
    if blob.startswith(_EMBEDDING_MAGIC_F32):
        payload = blob[len(_EMBEDDING_MAGIC_F32) :]
        unpacked_f32 = array.array("f")
        unpacked_f32.frombytes(payload)
        if sys.byteorder == "big":  # pragma: no cover — no supported big-endian target
            unpacked_f32.byteswap()
        return list(unpacked_f32)
    if blob.startswith(_EMBEDDING_MAGIC_F16):
        payload = blob[len(_EMBEDDING_MAGIC_F16) :]
        if not payload:
            return []
        if len(payload) % 2 != 0:
            raise ValueError("truncated f16 embedding blob")
        return list(struct.unpack(f"<{len(payload) // 2}e", payload))
    unpacked = array.array("d")
    unpacked.frombytes(blob)
    if sys.byteorder == "big":  # pragma: no cover — no supported big-endian target
        unpacked.byteswap()
    return list(unpacked)


def embedding_blob_to_f64_bytes(blob: bytes | None) -> bytes | None:
    """Return raw little-endian f64 bytes for ``dense_scan_packed`` without copying f64 blobs."""
    if blob is None:
        return None
    if isinstance(blob, memoryview):  # already a row of a shared packed f64 buffer
        return blob
    if blob.startswith(_EMBEDDING_MAGIC_F32):
        widened = array.array("d", array.array("f", blob[len(_EMBEDDING_MAGIC_F32) :]))
        if sys.byteorder == "big":  # pragma: no cover — no supported big-endian target
            widened.byteswap()
        return widened.tobytes()
    if blob.startswith(_EMBEDDING_MAGIC_F16):
        values = unpack_embedding(blob)
        return pack_embedding(values, dtype="f64")
    return bytes(blob)

# Experience records use the engine transaction and tenant database.
LEARNING_TABLES = ("learning_receipts", "learning_episodes", "learning_credit",
                   "learning_stats", "learning_artifacts", "learning_defects", "learning_policy_state")
ENSURE_STATEMENTS.extend(
    f"CREATE TABLE IF NOT EXISTS {table} (tenant_id TEXT NOT NULL, record_key TEXT NOT NULL, "
    "payload TEXT NOT NULL, PRIMARY KEY (tenant_id, record_key))"
    for table in LEARNING_TABLES
)
ENSURE_STATEMENTS.append(
    "CREATE INDEX IF NOT EXISTS learning_episodes_open_idx "
    "ON learning_episodes(tenant_id, record_key) "
    "WHERE json_valid(payload) AND json_extract(payload, '$.status') = 'open'"
)
ENSURE_STATEMENTS.append(
    "CREATE TABLE IF NOT EXISTS learning_revisions (tenant_id TEXT PRIMARY KEY, revision INTEGER NOT NULL)"
)
for _learning_table in LEARNING_TABLES:
    for _learning_op, _learning_side in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
        ENSURE_STATEMENTS.append(
            f"CREATE TRIGGER IF NOT EXISTS {_learning_table}_revision_{_learning_op.lower()} "
            f"AFTER {_learning_op} ON {_learning_table} BEGIN "
            f"INSERT INTO learning_revisions VALUES ({_learning_side}.tenant_id, 1) "
            f"ON CONFLICT(tenant_id) DO UPDATE SET revision = revision + 1; END"
        )
# Per-row change log: a cached learning snapshot patches only the rows other
# connections changed instead of reloading every row. Keys only, no payloads.
ENSURE_STATEMENTS.append(
    "CREATE TABLE IF NOT EXISTS learning_changes (tenant_id TEXT NOT NULL, record_table TEXT NOT NULL, "
    "record_key TEXT NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY (tenant_id, record_table, record_key))"
)
ENSURE_STATEMENTS.append(
    "CREATE INDEX IF NOT EXISTS learning_changes_seq_idx ON learning_changes(tenant_id, seq)"
)
for _learning_table in LEARNING_TABLES:
    for _learning_op, _learning_side in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD")):
        ENSURE_STATEMENTS.append(
            f"CREATE TRIGGER IF NOT EXISTS {_learning_table}_change_{_learning_op.lower()} "
            f"AFTER {_learning_op} ON {_learning_table} BEGIN "
            f"INSERT INTO learning_changes VALUES ({_learning_side}.tenant_id, '{_learning_table}', "
            f"{_learning_side}.record_key, (SELECT COALESCE(MAX(seq), 0) + 1 FROM learning_changes "
            f"WHERE tenant_id = {_learning_side}.tenant_id)) "
            f"ON CONFLICT(tenant_id, record_table, record_key) DO UPDATE SET seq = excluded.seq; END"
        )

# Transaction-coupled source changes let maintained answers revalidate only the
# affected source dependency closure. These tables contain identifiers only.
ENSURE_STATEMENTS.extend([
    "CREATE TABLE IF NOT EXISTS memory_source_revisions (tenant_id TEXT PRIMARY KEY, revision INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS memory_source_changes (tenant_id TEXT NOT NULL, revision INTEGER NOT NULL, collection TEXT NOT NULL, branch TEXT NOT NULL, item_id TEXT NOT NULL, PRIMARY KEY (tenant_id, revision))",
    "CREATE INDEX IF NOT EXISTS memory_source_changes_item_idx ON memory_source_changes(tenant_id, collection, item_id)",
])
_RELATION_UPDATE_WHEN = (
    "WHEN OLD.tenant_id IS NOT NEW.tenant_id OR OLD.branch IS NOT NEW.branch "
    "OR OLD.source IS NOT NEW.source OR OLD.predicate IS NOT NEW.predicate "
    "OR OLD.target IS NOT NEW.target OR OLD.confidence IS NOT NEW.confidence "
    "OR OLD.weight IS NOT NEW.weight OR OLD.valid_from IS NOT NEW.valid_from "
    "OR OLD.valid_to IS NOT NEW.valid_to OR OLD.expired_at IS NOT NEW.expired_at "
    "OR OLD.justification_id IS NOT NEW.justification_id OR OLD.status IS NOT NEW.status "
    "OR OLD.source_evidence_cids IS NOT NEW.source_evidence_cids "
    "OR OLD.access_policy IS NOT NEW.access_policy "
)


def _ddl_columns(table: str) -> list[str]:
    """Column names of ``table`` as declared above, so a new column counts as a change."""
    ddl = next(st for st in ENSURE_STATEMENTS if f"CREATE TABLE IF NOT EXISTS {table} (" in st)
    probe = sqlite3.connect(":memory:")
    try:
        probe.execute(ddl)
        return [row[1] for row in probe.execute(f"PRAGMA table_info({table})")]
    finally:
        probe.close()


# Access marks (read bookkeeping) are not source changes: they must not bump the
# revision, grow the change log, or invalidate other processes' caches. Fail
# closed: any other column, or metadata beyond the two counters, still fires.
# temporal_anchors/anchor_version/temporal_intervals are derived; their backfill logs one wildcard change per batch.
_ACCESS_PATHS = "'$.lifecycle.access_count', '$.lifecycle.last_accessed'"
_EVIDENCE_UPDATE_WHEN = (
    "WHEN "
    + " OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in _ddl_columns("evidence") if c not in {"metadata", "temporal_anchors", "anchor_version", "temporal_intervals"})
    + " OR CASE WHEN json_valid(OLD.metadata) AND json_valid(NEW.metadata) "
    f"THEN json_remove(OLD.metadata, {_ACCESS_PATHS}) IS NOT json_remove(NEW.metadata, {_ACCESS_PATHS}) "
    "ELSE OLD.metadata IS NOT NEW.metadata END "
)
_ASSERTION_UPDATE_WHEN = (
    "WHEN "
    + " OR ".join(
        f"OLD.{c} IS NOT NEW.{c}"
        for c in _ddl_columns("assertions")
        if c not in {"last_accessed", "access_count"}
    )
    + " "
)
_UPDATE_WHEN = {
    "relations": _RELATION_UPDATE_WHEN,
    "evidence": _EVIDENCE_UPDATE_WHEN,
    "assertions": _ASSERTION_UPDATE_WHEN,
}
for _source_table in ("evidence", "assertions", "relations", "preferences", "observations"):
    for _operation in ("INSERT", "UPDATE", "DELETE"):
        _sides = ("OLD", "NEW") if _operation == "UPDATE" else (("OLD",) if _operation == "DELETE" else ("NEW",))
        _body = []
        for _side in _sides:
            if _source_table == "evidence":
                _id = f"{_side}.cid"
            elif _source_table == "observations":
                _id = f"{_side}.observation_id"
            else:
                _id = f"{_side}.id"
            _branch = "'*'" if _source_table == "preferences" else f"{_side}.branch"
            if _operation == "DELETE":
                _body.append(f"DELETE FROM memory_source_changes WHERE tenant_id = OLD.tenant_id AND collection = '{_source_table}' AND item_id = {_id};")
                _collection, _branch, _id = "*", "'*'", "'*'"
            else:
                _collection = _source_table
            _body.extend([
                f"INSERT INTO memory_source_revisions VALUES ({_side}.tenant_id, 1) ON CONFLICT(tenant_id) DO UPDATE SET revision = revision + 1;",
                f"INSERT INTO memory_source_changes SELECT {_side}.tenant_id, revision, '{_collection}', {_branch}, {_id} FROM memory_source_revisions WHERE tenant_id = {_side}.tenant_id;",
            ])
        _when = _UPDATE_WHEN.get(_source_table, "") if _operation == "UPDATE" else ""
        ENSURE_STATEMENTS.append(
            f"CREATE TRIGGER IF NOT EXISTS memory_source_{_source_table}_{_operation.lower()} AFTER {_operation} ON {_source_table} {_when}BEGIN {' '.join(_body)} END"
        )

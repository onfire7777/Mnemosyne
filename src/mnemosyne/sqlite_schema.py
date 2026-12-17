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

# v2 stores learning audit keys and slots individually. Null markers prevent
# a still-open v1 client from treating the moved maps as empty dictionaries.
SCHEMA_VERSION = 2

# Normalize whole seconds and UTC offsets without letting SQLite round the
# fraction to milliseconds. Use the same expression for the index and cursor.
OBSERVATION_CLOCK = """datetime(substr(created_at, 1, 19) ||
    CASE WHEN substr(created_at, -6, 1) IN ('+', '-') THEN substr(created_at, -6) ELSE '' END)
    || printf('.%06d', CASE WHEN substr(created_at, 20, 1) = '.'
        THEN round(CAST(substr(created_at, 20, 7) AS REAL) * 1000000) ELSE 0 END)"""

# Ordinary lower-case keys and known aliases can be read directly by predicate.
# Keep everything needing Unicode, whitespace or negation handling in a partial index.
PREDICATE_VARIANT = """(predicate GLOB '*[^a-z0-9._]*' OR instr(predicate, char(0))
    OR instr(predicate, 'not_') OR instr(predicate, 'never_') OR instr(predicate, 'no_longer_'))"""

# Keep the index predicate identical to the context read, including its malformed JSON guard.
ENTITY_BEARING = """status IN ('active', 'superseded') AND json_valid(calibration)
    AND json_extract(calibration, '$.epistemic_class') = 'direct_user'
    AND (predicate = 'entity_alias' OR COALESCE(
        json_extract(calibration, '$.entity_mentions'), '') NOT IN ('', '[]', '{}', 0))"""

# Index the common short lists. Keep longer citation lists intact and scan only their tails.
CITATION_SLOTS = tuple(f"json_extract(source_evidence_cids, '$[{i}]')" for i in range(2))
CITATION_TAIL = f"json_valid(source_evidence_cids) AND json_array_length(source_evidence_cids) > {len(CITATION_SLOTS)}"

# Share one index for case-insensitive profile matches and exact replays.
# SQLite lower() folds only ASCII. Non-printing or Unicode text uses the
# fallback bucket, then the caller checks Python strip/casefold on candidates.
_PREF_TEXT = "json_extract(record, '$.statement')"
PREFERENCE_PREFIX = f"""CASE WHEN {_PREF_TEXT} GLOB '*[^ -~]*' OR instr({_PREF_TEXT}, char(0))
    THEN '' ELSE lower(substr(trim({_PREF_TEXT}), 1, 32)) END"""
PREFERENCE_KEY = f"""json_extract(record, '$.user_id'), {PREFERENCE_PREFIX},
    json_extract(record, '$.category'), substr({_PREF_TEXT}, 1, 128)"""

_LEFT, _RIGHT = "json_extract(record, '$.a')", "json_extract(record, '$.b')"
CONTRADICTION_PAIR = f"min({_LEFT}, {_RIGHT}), max({_LEFT}, {_RIGHT})"
OPEN_CONTRADICTION = "json_valid(record) AND json_extract(record, '$.status') = 'open'"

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


def check_schema_version(conn: sqlite3.Connection) -> int:
    # Refuse a store a newer release wrote before touching it: older code could
    # drop or misread its erasure, trust or history fields.
    try:
        stored = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: meta":
            raise
        return 0
    if stored is None:
        return 0
    if not (str(stored[0]).isdigit() and int(stored[0]) <= SCHEMA_VERSION):
        raise RuntimeError(
            f"sqlite store was written by a newer Mnemosyne (schema {stored[0]!r} > {SCHEMA_VERSION}); "
            "upgrade or restore a backup"
        )
    version = int(stored[0])
    if version >= 2:
        # CREATE IF NOT EXISTS must never turn a lost keyring into an empty one.
        for table in AUDIT_TABLES.values():
            try:
                conn.execute(f"SELECT tenant_id, record_key, payload FROM {table} LIMIT 0")
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc):
                    raise
                raise RuntimeError(f"missing {table}, restore a verified backup") from exc
    return version


def begin_immediate(conn: sqlite3.Connection, *, nowait: bool) -> None:
    """Acquire the writer slot, preserving the connection's own wait policy."""
    if not nowait:
        conn.execute("BEGIN IMMEDIATE")
        return
    timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    conn.execute("PRAGMA busy_timeout=0")
    try:
        conn.execute("BEGIN IMMEDIATE")
    finally:
        conn.execute(f"PRAGMA busy_timeout={timeout}")


def configure_connection(conn: sqlite3.Connection) -> None:
    """Enable WAL even when several clients open a new database at once."""
    # Switching to WAL changes the file header even if we subsequently decline the schema.
    check_schema_version(conn)
    apply_pragmas(conn, PRAGMA_STATEMENTS)


def apply_pragmas(conn: sqlite3.Connection, statements: tuple[str, ...], *, timeout: float = 5.0) -> None:
    """Apply connection settings even when multiple processes enable WAL at startup."""
    # SQLite may return SQLITE_BUSY immediately during a journal-mode lock
    # upgrade, without invoking its built-in busy handler. Only retry busy
    # responses, within the same time budget as ordinary writes.
    deadline = time.monotonic() + timeout
    for pragma in statements:
        while True:
            try:
                conn.execute(pragma)
                break
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", 0)
                if (code & 0xFF) != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                    raise
                time.sleep(0.025)


# unicode61 splits identifier parts (api_port -> api, port) in the same
# places as text.py. FTS only supplies candidates. Python still scores them.
_FTS_TABLE = """CREATE VIRTUAL TABLE IF NOT EXISTS evidence_fts USING fts5(
    cid UNINDEXED, tenant_id UNINDEXED, branch UNINDEXED, content, tokenize = "unicode61"
)"""


def _fts_projection(prefix: str, anchors: bool) -> str:
    """Use exactly the same text and eligibility for writes, recovery and maintenance."""
    content = f"{prefix}content"
    if anchors:
        dates = f"{prefix}temporal_anchors"
        content = (f"CASE WHEN {content} != '' AND {dates} != '' "
                   f"THEN {content} || char(10) || {dates} ELSE {content} END")
    origin = "" if prefix else " FROM evidence"
    return (f"INSERT INTO evidence_fts(rowid, cid, tenant_id, branch, content) "
            f"SELECT {prefix}rowid, {prefix}cid, {prefix}tenant_id, {prefix}branch, {content}{origin} "
            f"WHERE {prefix}source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL} AND {prefix}erased = 0")


def _fts_triggers(anchors: bool, *, segments=True) -> dict[str, str]:
    insert = _fts_projection("new.", anchors) + ";"
    delete = "DELETE FROM evidence_fts WHERE rowid = old.rowid;"
    keys = "cid, tenant_id, branch, rowid, _rowid_, oid"
    fields = keys + ", content, source_type, erased" + (", temporal_anchors" if anchors else "")
    changed = ("(new.tenant_id,new.branch,new.cid,new.rowid) IS NOT "
               "(old.tenant_id,old.branch,old.cid,old.rowid)")
    # With recursive triggers off, REPLACE can evict one row by key and
    # another by rowid. Save only numeric positions. IGNORE can leave a
    # marker until the next write, so always check the parent before removal.
    segment = """(SELECT s.seq FROM evidence e JOIN evidence_segment_vectors s
                   USING(tenant_id,branch,cid) WHERE e.rowid=new.rowid LIMIT 1)""" if segments else "NULL"
    previous = f"""INSERT INTO meta(key, value)
        SELECT 'evidence_prior_row', json_array(prior, {segment}) FROM (
            SELECT rowid AS prior FROM evidence
            WHERE tenant_id=new.tenant_id AND branch=new.branch AND cid=new.cid
            UNION ALL SELECT rowid FROM evidence WHERE rowid=new.rowid LIMIT 1
        ) WHERE true ON CONFLICT(key) DO UPDATE SET value=excluded.value;"""
    marker = "FROM meta WHERE key='evidence_prior_row'"
    pending = f"EXISTS (SELECT 1 {marker})"

    def cleanup(displaced: str) -> str:
        sql = f"""DELETE FROM evidence_fts WHERE rowid IN (
                SELECT json_extract(value,'$[0]') {marker} UNION ALL SELECT new.rowid)
            AND NOT EXISTS (SELECT 1 FROM evidence WHERE rowid=evidence_fts.rowid
                            AND source_type NOT IN {OPERATIONAL_SOURCE_TYPES_SQL} AND erased=0);"""
        if segments:
            sql += f"""DELETE FROM evidence_segment_vectors WHERE {displaced};
                DELETE FROM evidence_segment_vectors WHERE (tenant_id,branch,cid)=(
                    SELECT tenant_id,branch,cid FROM evidence_segment_vectors s
                    WHERE seq=(SELECT json_extract(value,'$[1]') {marker})
                    AND NOT EXISTS (SELECT 1 FROM evidence e
                                    WHERE (e.tenant_id,e.branch,e.cid)=(s.tenant_id,s.branch,s.cid)));"""
        return sql + "DELETE FROM meta WHERE key='evidence_prior_row';"

    target = "(tenant_id,branch,cid)=(new.tenant_id,new.branch,new.cid)"
    moved = "(tenant_id,branch,cid) IS NOT (old.tenant_id,old.branch,old.cid)"
    return {
        "evidence_fts_" + key: f"CREATE TRIGGER IF NOT EXISTS evidence_fts_{key} {op} ON evidence {when} BEGIN {body} END"
        for key, op, when, body in (
            ("bi", "BEFORE INSERT", "", previous),
            ("bu", f"BEFORE UPDATE OF {keys}", f"WHEN {changed}", previous),
            ("ri", "AFTER INSERT", f"WHEN {pending}", cleanup(target)),
            ("ru", f"AFTER UPDATE OF {keys}", f"WHEN {changed} AND {pending}", cleanup(f"{target} AND {moved}")),
            ("ai", "AFTER INSERT", "", insert),
            ("ad", "AFTER DELETE", "", delete),
            ("au", f"AFTER UPDATE OF {fields}", "", f"{delete} {insert}"),
        )
    }


_FTS_TRIGGERS = _fts_triggers(True)


def refresh_evidence_fts(conn: sqlite3.Connection, *, force: bool = False, anchors: bool = True) -> None:
    """Repair the tenant file inside the caller's transaction, including lost or legacy triggers."""
    stored = dict(conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE name IN ('evidence_fts','evidence_segment_vectors') "
        "OR (type='trigger' AND name GLOB 'evidence_fts_*')"
    ))
    table = stored.get("evidence_fts")
    for name, ddl in _fts_triggers(anchors, segments="evidence_segment_vectors" in stored).items():
        if stored.get(name) != ddl.replace(" IF NOT EXISTS", "", 1):
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            conn.execute(ddl)
            force = True
    if table is not None and "using fts5" not in " ".join(table.lower().split()):
        raise ValueError("evidence_fts is not an FTS5 projection")
    if force or not table or table.split() != _FTS_TABLE.replace(" IF NOT EXISTS", "").split():
        # The complete projection can be replaced transactionally. Deleting
        # individual FTS5 rows would rewrite every posting before rebuilding it.
        if table:
            conn.execute("DROP TABLE evidence_fts")
        conn.execute(_FTS_TABLE)
        conn.execute(_fts_projection("", anchors))
    # FTS5 secure-delete removes forgotten terms immediately. Earlier SQLite
    # versions only remove them on segment merge and cannot open this format.
    if sqlite3.sqlite_version_info >= (3, 42) and not conn.execute(
        "SELECT 1 FROM evidence_fts_config WHERE k = 'secure-delete' AND v = 1"
    ).fetchone():
        conn.execute("INSERT INTO evidence_fts(evidence_fts, rank) VALUES('secure-delete', 1)")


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
    # SQLite appends rowid to the key. Read the newest rows of one branch in insertion order.
    "CREATE INDEX IF NOT EXISTS evidence_branch_live ON evidence(tenant_id, branch) WHERE erased = 0",
    "CREATE INDEX IF NOT EXISTS evidence_scope_source_idx ON evidence(tenant_id, branch, erased, source_type, trust_tier, sensitivity)",
    "DROP INDEX IF EXISTS evidence_scope_created_idx",
    # Check fixed filters first. Comparing branch='main' to a bound branch
    # first makes SQLite recompile unrelated reads on each execution.
    """CREATE INDEX IF NOT EXISTS evidence_learning_session
       ON evidence(tenant_id, user_id, session_id, actor, trust_tier, created_at)
       WHERE erased=0 AND source_type='learning_turn' AND branch='main'""",
    """CREATE INDEX IF NOT EXISTS evidence_learning_prefix
       ON evidence(tenant_id, user_id, json_extract(metadata, '$.prefix_hash'), session_id)
       WHERE erased=0 AND source_type='learning_turn' AND branch='main' AND actor='user'
         AND json_valid(metadata) AND length(json_extract(metadata, '$.prefix_hash'))=64""",
    f"""CREATE INDEX IF NOT EXISTS evidence_user_turns
        ON evidence(tenant_id, branch, user_id, {OBSERVATION_CLOCK}, cid, session_id) WHERE actor = 'user'""",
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
    f"""CREATE INDEX IF NOT EXISTS assertions_predicate_variants_idx
        ON assertions (tenant_id, branch, subject, predicate) WHERE {PREDICATE_VARIANT}""",
    f"""CREATE INDEX IF NOT EXISTS assertions_owner_entities
        ON assertions (tenant_id, branch, user_id, id) WHERE {ENTITY_BEARING}""",
    """CREATE INDEX IF NOT EXISTS assertions_owner_commitments
        ON assertions (tenant_id, branch, user_id, id) WHERE predicate = 'commitment_state'""",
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
    *(f"""CREATE INDEX IF NOT EXISTS {table}_source_{i}
          ON {table} (tenant_id, branch, substr({slot}, -12))
          WHERE json_valid(source_evidence_cids) AND {slot} IS NOT NULL"""
      for table in ("assertions", "relations") for i, slot in enumerate(CITATION_SLOTS)),
    *(f"""CREATE INDEX IF NOT EXISTS {table}_source_tail
          ON {table} (tenant_id, branch) WHERE {CITATION_TAIL}"""
      for table in ("assertions", "relations")),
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
    f"""CREATE INDEX IF NOT EXISTS preferences_lookup
        ON preferences (tenant_id, {PREFERENCE_KEY}) WHERE json_valid(record)""",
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
    f"""CREATE INDEX IF NOT EXISTS contradictions_open ON contradictions (tenant_id, {CONTRADICTION_PAIR})
        WHERE {OPEN_CONTRADICTION}""",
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
    "CREATE INDEX IF NOT EXISTS mental_model_owner ON mental_models"
    "(tenant_id, branch, json_extract(record, '$.owner_id'), model_id)",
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
    f"""
    CREATE INDEX IF NOT EXISTS observations_by_time
        ON observations(tenant_id, branch, status, {OBSERVATION_CLOCK}, observation_id)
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
    """
    CREATE INDEX IF NOT EXISTS knowledge_pages_by_path
        ON knowledge_pages(tenant_id, branch, status, path, page_id)
    """,
    _FTS_TABLE, *_FTS_TRIGGERS.values(),
    # evidence_segment_vectors — derived per-segment vectors of long embedded
    # evidence (char spans of its content), never exported or cited on their own.
    # They live exactly as long as the row's text and own vector: the triggers
    # below drop them on erasure, deletion, or any change to either, whichever
    # path makes it. The derived revision below also covers in-place repairs.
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
    AFTER UPDATE OF embedding, content, erased, tenant_id, branch, cid ON evidence
    WHEN OLD.embedding IS NOT NEW.embedding OR OLD.content IS NOT NEW.content OR NEW.erased != 0
      OR (OLD.tenant_id, OLD.branch, OLD.cid) IS NOT (NEW.tenant_id, NEW.branch, NEW.cid)
    BEGIN
        DELETE FROM evidence_segment_vectors
        WHERE tenant_id = OLD.tenant_id AND branch = OLD.branch AND cid = OLD.cid;
    END
    """,
    # Recording an access also changes metadata. Avoid loading the evidence
    # text and vector on that path. Parse only if there are segments to retire.
    """
    CREATE TRIGGER IF NOT EXISTS evidence_segment_vectors_space
    AFTER UPDATE OF metadata ON evidence
    WHEN EXISTS (SELECT 1 FROM evidence_segment_vectors
                 WHERE tenant_id=OLD.tenant_id AND branch=OLD.branch AND cid=OLD.cid)
      AND CASE WHEN json_valid(OLD.metadata) AND json_valid(NEW.metadata)
              THEN json_extract(OLD.metadata, '$.embedding_space') IS NOT json_extract(NEW.metadata, '$.embedding_space')
              ELSE OLD.metadata IS NOT NEW.metadata END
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


_encode_json = json.JSONEncoder(sort_keys=True).encode
_decode_json = json.JSONDecoder().decode


def json_value(raw):
    """Decode a SQLite JSON column. Empty containers must be independent on each read."""
    if type(raw) is not str:
        return json.loads(raw)
    if raw == "{}":
        return {}
    if raw == "[]":
        return []
    return _decode_json(raw)


def json_text(value: Any) -> str:
    """Canonical JSON TEXT for SQLite columns (sorted keys, Local-store shape)."""
    if type(value) is list and not value:
        return "[]"
    if type(value) is dict and not value:
        return "{}"
    return _encode_json(value)


_EMBEDDING_MAGIC_F32 = b"MNEMF32\x00"
_EMBEDDING_MAGIC_F16 = b"MNEMF16\x00"


# Read only the format tag and BLOB length when checking a parent vector.
EMBEDDING_DIMS_SQL = (
    f"CASE substr(embedding, 1, 8) WHEN X'{_EMBEDDING_MAGIC_F32.hex()}' THEN (length(embedding) - 8) / 4 "
    f"WHEN X'{_EMBEDDING_MAGIC_F16.hex()}' THEN (length(embedding) - 8) / 2 "
    "ELSE length(embedding) / 8 END"
)

# A store normally has one text vector width. Invalid metadata needs the
# original ordered probe, which may ignore it outside the latest 256 rows.
TEXT_WIDTH = (
    "CASE WHEN NOT json_valid(metadata) THEN -1 "
    f"WHEN json_extract(metadata, '$.media_embedding') IS NULL THEN {EMBEDDING_DIMS_SQL} END"
)
ENSURE_STATEMENTS.append(
    f"CREATE INDEX IF NOT EXISTS evidence_text_width ON evidence({TEXT_WIDTH}) WHERE embedding IS NOT NULL"
)


# The same prefixes distinguish compact storage when validating a direct branch copy.
EMBEDDING_ALIGNED_SQL = (
    f"length(embedding) % CASE substr(embedding, 1, 8) WHEN X'{_EMBEDDING_MAGIC_F32.hex()}' THEN 4 "
    f"WHEN X'{_EMBEDDING_MAGIC_F16.hex()}' THEN 2 ELSE 8 END = 0"
)


def stored_embedding_dtype() -> str:
    """Width the SQLite engine writes vectors in: f64 (default, byte parity with Local)
    or opt-in f32 (``MNEMOSYNE_SQLITE_EMBEDDING_DTYPE=f32``: half the disk and hydrate
    I/O, f32-rounded values). Reads always widen to f64, so scans keep one kernel."""
    return "f32" if os.environ.get("MNEMOSYNE_SQLITE_EMBEDDING_DTYPE", "").strip().lower() == "f32" else "f64"


_VECTOR_FORMATS = {
    "f64": (b"", "d"),
    "f32": (_EMBEDDING_MAGIC_F32, "f"),
    "f16": (_EMBEDDING_MAGIC_F16, "e"),
}


def pack_embedding(embedding: list[float] | None, *, dtype: str = "f64") -> bytes | None:
    """Write little-endian vectors. The default f64 has no header, narrower formats carry an 8-byte tag."""
    if embedding is None:
        return None
    if dtype not in _VECTOR_FORMATS:
        raise ValueError(f"unsupported embedding pack dtype: {dtype!r}")
    tag, code = _VECTOR_FORMATS[dtype]
    fmt = f"<{len(embedding)}{code}"
    try:
        return tag + struct.pack(fmt, *embedding)
    except struct.error:
        # Older maintenance records can hold numeric strings.
        return tag + struct.pack(fmt, *map(float, embedding))


def _stored_array(blob):
    if blob.startswith(_EMBEDDING_MAGIC_F32):
        values = array.array("f")
        values.frombytes(memoryview(blob)[8:])
    else:
        values = array.array("d", blob)
    if sys.byteorder == "big":  # pragma: no cover — no supported big-endian target
        values.byteswap()
    return values


_VECTOR_LAYOUTS = {tag: (len(tag), struct.calcsize(code)) for tag, code in _VECTOR_FORMATS.values()}


def packed_embedding_width(blob: bytes) -> int | None:
    """Measure without unpacking. Malformed rows still go through the decoder."""
    offset, size = _VECTOR_LAYOUTS.get(blob[:8], (0, 8))
    dims, remainder = divmod(len(blob) - offset, size)
    return None if remainder else dims


def unpack_embedding(blob: bytes | None) -> list[float] | None:
    """Decode an on-disk vector or a row of the shared f64 scan buffer."""
    if blob is None:
        return None
    if isinstance(blob, memoryview):
        return list(blob.cast("d"))
    if blob.startswith(_EMBEDDING_MAGIC_F16):
        if len(blob) % 2:
            raise ValueError("truncated f16 embedding blob")
        return list(struct.unpack_from(f"<{(len(blob) - 8) // 2}e", blob, 8))
    return _stored_array(blob).tolist()


def embedding_blob_to_f64_bytes(blob: bytes | None) -> bytes | None:
    """Widen compact storage for dense scans, borrowing existing f64 buffers."""
    if blob is None or isinstance(blob, memoryview):
        return blob
    if blob.startswith(_EMBEDDING_MAGIC_F32):
        widened = array.array("d", _stored_array(blob))
        if sys.byteorder == "big":  # pragma: no cover — no supported big-endian target
            widened.byteswap()
        return widened.tobytes()
    if blob.startswith(_EMBEDDING_MAGIC_F16):
        return pack_embedding(unpack_embedding(blob))
    return bytes(blob)


# Experience records use the engine transaction and tenant database.
AUDIT_TABLES = {"audit_keys": "learning_audit_keys", "audit_key_slots": "learning_audit_key_slots"}
LEARNING_TABLES = ("learning_receipts", "learning_episodes", "learning_credit",
                   "learning_stats", "learning_artifacts", "learning_defects", "learning_policy_state",
                   *AUDIT_TABLES.values())


# The lookup holds only hashed identifiers, never a decrypted value.
# A new or edited row is always considered until its header is indexed.
_AUDIT_LOOKUP = {
    "learning_audit_lookup": """CREATE TABLE learning_audit_lookup (
        ref BLOB NOT NULL CHECK(length(ref) IN (0,32,33)), seq INTEGER NOT NULL, PRIMARY KEY (ref,seq)) WITHOUT ROWID""",
    "learning_audit_seq": "CREATE INDEX learning_audit_seq ON learning_audit_lookup(seq)",
}
for _op in ("INSERT", "UPDATE", "DELETE"):
    _name = "learning_audit_dirty_" + _op.lower()
    _AUDIT_LOOKUP[_name] = (
        f"CREATE TRIGGER {_name} AFTER {_op} ON audit_log BEGIN "
        + ("DELETE FROM learning_audit_lookup WHERE seq=OLD.seq; " if _op != "INSERT" else "")
        + ("DELETE FROM learning_audit_lookup WHERE seq=NEW.seq; "
           "INSERT INTO learning_audit_lookup VALUES (x'',NEW.seq); " if _op != "DELETE" else "")
        + "END"
    )


def audit_lookup_valid(conn) -> bool:
    return dict(conn.execute(
        "SELECT name,sql FROM sqlite_master WHERE name GLOB 'learning_audit_*' AND "
        "(name IN ('learning_audit_lookup','learning_audit_seq') OR name GLOB 'learning_audit_dirty_*')"
    )) == _AUDIT_LOOKUP


def ensure_audit_lookup(conn) -> None:
    if audit_lookup_valid(conn):
        return
    for name, sql in reversed(_AUDIT_LOOKUP.items()):
        conn.execute(f"DROP {sql.split()[1]} IF EXISTS {name}")
    for sql in _AUDIT_LOOKUP.values():
        conn.execute(sql)
    conn.execute("INSERT OR REPLACE INTO meta(key,value) SELECT 'audit_lookup_legacy',seq "
                 "FROM audit_log ORDER BY seq DESC LIMIT 1")


def save_audit_map(conn, tenant, name, entries, previous=None, touched=None):
    """Only a changed key needs a new payload. No secret enters the change feed."""
    if not isinstance(entries, dict):
        raise ValueError(f"invalid learning {name} map")
    table = AUDIT_TABLES[name]
    insert = f"INSERT INTO {table}(tenant_id, record_key, payload) VALUES (?, ?, ?)"
    if previous is not None:
        if touched is None:
            conn.executemany(f"DELETE FROM {table} WHERE tenant_id=? AND record_key=?",
                             ((tenant, k) for k in previous.keys() - entries.keys()))
        insert += " ON CONFLICT(tenant_id,record_key) DO UPDATE SET payload=excluded.payload"
    rows = entries.items() if touched is None else ((k, entries[k]) for k in touched)
    conn.executemany(insert, (
        (tenant, k, json.dumps(v, sort_keys=True, allow_nan=False)) for k, v in rows
        if not previous or k not in previous or (previous[k] is not v and previous[k] != v)
    ))


def split_audit_maps(conn: sqlite3.Connection, tenant: str) -> None:
    """Upgrade a v1 store within the caller's transaction."""
    for name in AUDIT_TABLES:
        row = conn.execute("SELECT payload FROM learning_policy_state WHERE tenant_id=? AND record_key=?",
                           (tenant, name)).fetchone()
        if row is None:
            continue
        save_audit_map(conn, tenant, name, json.loads(row[0]))
        conn.execute("UPDATE learning_policy_state SET payload='null' WHERE tenant_id=? AND record_key=?",
                     (tenant, name))


ENSURE_STATEMENTS.extend(
    f"CREATE TABLE IF NOT EXISTS {table} (tenant_id TEXT NOT NULL, record_key TEXT NOT NULL, "
    "payload TEXT NOT NULL, PRIMARY KEY (tenant_id, record_key))"
    for table in LEARNING_TABLES
)
# Even a v1 process that opened an empty file before another client upgraded
# it must never be allowed to start writing a second, inline keyring.
ENSURE_STATEMENTS.extend(
    f"CREATE TRIGGER IF NOT EXISTS learning_policy_audit_{op.lower()} "
    f"BEFORE {op} ON learning_policy_state "
    f"WHEN NEW.record_key IN {tuple(AUDIT_TABLES)} AND NEW.payload <> 'null' "
    "AND (SELECT CAST(value AS INTEGER) FROM meta WHERE key='schema_version') >= 2 "
    "BEGIN SELECT RAISE(ABORT, 'audit keys require an upgraded client'); END"
    for op in ("INSERT", "UPDATE")
)
ENSURE_STATEMENTS.append(
    "CREATE INDEX IF NOT EXISTS learning_episodes_open_idx "
    "ON learning_episodes(tenant_id, record_key) "
    "WHERE json_valid(payload) AND json_extract(payload, '$.status') = 'open'"
)
ENSURE_STATEMENTS.append(
    "CREATE TABLE IF NOT EXISTS learning_revisions (tenant_id TEXT PRIMARY KEY, revision INTEGER NOT NULL)"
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
    for _op, _side in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD"), ("REKEY", "OLD")):
        # A renamed or transferred record must also invalidate its previous identity.
        _event = (f"UPDATE OF tenant_id, record_key ON {_learning_table} "
                  "WHEN OLD.tenant_id IS NOT NEW.tenant_id OR OLD.record_key IS NOT NEW.record_key"
                  if _op == "REKEY" else f"{_op} ON {_learning_table}")
        _tenant = f"{_side}.tenant_id"
        ENSURE_STATEMENTS.extend((
            f"CREATE TRIGGER IF NOT EXISTS {_learning_table}_revision_{_op.lower()} "
            f"AFTER {_event} BEGIN INSERT INTO learning_revisions VALUES ({_tenant}, 1) "
            "ON CONFLICT(tenant_id) DO UPDATE SET revision = revision + 1; END",
            f"CREATE TRIGGER IF NOT EXISTS {_learning_table}_change_{_op.lower()} "
            f"AFTER {_event} BEGIN INSERT INTO learning_changes VALUES ({_tenant}, '{_learning_table}', "
            f"{_side}.record_key, (SELECT COALESCE(MAX(seq), 0) + 1 FROM learning_changes WHERE tenant_id = {_tenant})) "
            "ON CONFLICT(tenant_id, record_table, record_key) DO UPDATE SET seq = excluded.seq; END",
        ))

# Transaction-coupled source changes let maintained answers revalidate only the
# affected source dependency closure. These tables contain identifiers only.
ENSURE_STATEMENTS.extend([
    "CREATE TABLE IF NOT EXISTS memory_source_revisions (tenant_id TEXT PRIMARY KEY, revision INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS memory_source_changes (tenant_id TEXT NOT NULL, revision INTEGER NOT NULL, collection TEXT NOT NULL, branch TEXT NOT NULL, item_id TEXT NOT NULL, PRIMARY KEY (tenant_id, revision))",
    "CREATE INDEX IF NOT EXISTS memory_source_changes_item_idx ON memory_source_changes(tenant_id, collection, item_id)",
])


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
_METADATA_CHANGED = (
    "CASE WHEN json_valid(OLD.metadata) AND json_valid(NEW.metadata) "
    f"THEN json_remove(OLD.metadata, {_ACCESS_PATHS}) IS NOT json_remove(NEW.metadata, {_ACCESS_PATHS}) "
    # A first access creates the lifecycle object. No other field may appear in it.
    "AND NOT (json_type(OLD.metadata, '$.lifecycle') IS NULL "
    "AND json_type(NEW.metadata, '$.lifecycle') IS 'object' "
    f"AND json_extract(json_remove(NEW.metadata, {_ACCESS_PATHS}), '$.lifecycle') IS '{{}}' "
    "AND json(OLD.metadata) IS json_remove(NEW.metadata, '$.lifecycle')) "
    "ELSE OLD.metadata IS NOT NEW.metadata END "
)


def _source_update(table: str) -> str:
    # Avoid loading old content and vectors for a derived-only stamp or access count.
    # Primary key and rowid moves have their own trigger.
    ignored = {
        "relations": {"id", "recorded_at"},
        "evidence": {"temporal_anchors", "anchor_version", "temporal_intervals"},
        "assertions": {"last_accessed", "access_count"},
    }.get(table)
    if ignored is None:
        return f"UPDATE ON {table}"
    columns = [c for c in _ddl_columns(table) if c not in ignored]
    changed = [_METADATA_CHANGED if c == "metadata" else f"OLD.{c} IS NOT NEW.{c}" for c in columns]
    return f"UPDATE OF {', '.join(columns)} ON {table} WHEN " + " OR ".join(changed)


# Each SQLite file holds one tenant. Dedicated counters avoid sweeping these
# tables on every prompt and detect edits that do not increment a model version.
for _table, _kind in (("knowledge_pages", "page"), ("evidence_segment_vectors", "segment"),
                      ("observations", "observation_view")):
    for _operation in ("INSERT", "UPDATE", "DELETE"):
        ENSURE_STATEMENTS.append(
            f"CREATE TRIGGER IF NOT EXISTS memory_source_{_kind}s_{_operation.lower()} "
            f"AFTER {_operation} ON {_table} BEGIN "
            f"INSERT INTO meta(key, value) VALUES ('{_kind}_revision', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = value + 1; END"
        )

for _source_table in ("evidence", "assertions", "relations", "preferences", "observations"):
    # A raw REPLACE at an explicit rowid can evict a *different* key
    # without a DELETE trigger. Moving a row also changes scan order.
    # Invalidate the tenant file without logging the evicted identity.
    _key = {"evidence": "cid", "observations": "observation_id"}.get(_source_table, "id")
    _pk = [_key] if _source_table == "preferences" else ["tenant_id", "branch", _key]
    _hit = " AND ".join(f"{c}=NEW.{c}" for c in _pk)
    _moved = " OR ".join(f"OLD.{c} IS NOT NEW.{c}" for c in ["rowid", *_pk])
    for _tag, _event, _when in (
        ("insert", "BEFORE INSERT", f"EXISTS (SELECT 1 FROM {_source_table} WHERE rowid=NEW.rowid) "
                                    f"OR EXISTS (SELECT 1 FROM {_source_table} WHERE {_hit})"),
        ("update", "AFTER UPDATE OF rowid, _rowid_, oid, " + ", ".join(_pk), _moved),
    ):
        ENSURE_STATEMENTS.append(
            f"CREATE TRIGGER IF NOT EXISTS memory_source_{_source_table}_rowid_{_tag} "
            f"{_event} ON {_source_table} WHEN {_when} BEGIN "
            "UPDATE memory_source_revisions SET revision=revision+1; "
            "INSERT INTO memory_source_changes SELECT tenant_id, revision, '*', '*', '*' FROM memory_source_revisions; END"
        )
    for _operation in ("INSERT", "UPDATE", "DELETE"):
        _sides = ("OLD", "NEW") if _operation == "UPDATE" else (("OLD",) if _operation == "DELETE" else ("NEW",))
        _body = []
        for _side in _sides:
            _id = f"{_side}.{_key}"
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
        _event = _source_update(_source_table) if _operation == "UPDATE" else f"{_operation} ON {_source_table}"
        ENSURE_STATEMENTS.append(
            f"CREATE TRIGGER IF NOT EXISTS memory_source_{_source_table}_{_operation.lower()} AFTER {_event} "
            f"BEGIN {' '.join(_body)} END"
        )


# The engine installs FTS after migrating the evidence columns, before
# recording the schema stamp. Keep the standalone DDL list complete.
BASE_STATEMENTS = [s for s in ENSURE_STATEMENTS if s != _FTS_TABLE and s not in _FTS_TRIGGERS.values()]

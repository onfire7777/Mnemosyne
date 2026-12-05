"""Copy a whole memory store into another backend, row by row (``mneme store migrate``).

Rows are copied as stored, never replayed through the write API: transaction and valid times,
trust tiers, provenance, access policies and the audit log (order and bytes, so an exported audit
chain still verifies) come across unchanged. The interchange is the Local store document: every
collection the Local JSON store persists, plus SQLite's branch-copy ids. Evidence whose cid the
deletion log records as erased is carried only as its tombstone, so a migration never brings back
forgotten content. A store's side files (object store, skill library) are copied too.

Runtime side state (user profile, learning pointer, gate cases, queued jobs, metrics) goes through the
document rather than as a file: Local and SQLite keep it in one ``<store>.runtime.json``, Postgres as
``runtime_state`` rows per tenant with ``user_latent`` and ``eval_cases`` mirrors. It is scrubbed by the
forget path's own profile erasure for every erased cid it cites (unless, as for forget, a live copy remains
on another branch), and jobs or legacy learning records citing one are dropped. Local state splits by each row's
tenant; store-wide state (the gate suite, metrics, and jobs or legacy records of no known tenant) goes to the
``system`` scope only (PostgresRuntimeState's default tenant), never into a memory tenant. Per-tenant state joins
back into one file; a tenant's own gate cases join its store-wide suite only when no other tenant is there to see
them (otherwise they go to its ``tenant_gate_cases`` scope, which only a runtime bound to that tenant reads). A learning checkpoint the runtime names (``<runtime>.learning.json``, a Local store of its own)
is copied beside a Local or SQLite target's runtime state, with its own erasures applied, or merged into a
Postgres target.

Not copied, because the target rebuilds them: SQLite's lexical index, per-segment vectors,
item vectors of assertions/observations/preferences, caches and change counters. Intention firing
receipts are rebuilt from the audit log's ``fire_intention`` rows. A Local store cannot hold SQLite's
branch-copy ids or shared-profile owner bindings; the plan counts them under ``not_carried``.

PostgreSQL (a ``postgresql://`` DSN whose database already has sql/schema.sql) is a source or target
through the same mapping, written in one transaction that is read back and checked before it commits.
Evidence vectors and the temporal index are left for the engine to rebuild (on read and in retrieval
maintenance). Audit and deletion rows keep their source record beside the columns, so the Postgres
export, and an audit chain built over it, is byte-identical; a Postgres source's own rows keep their
Postgres form (tenant UUID, table shape) into a Postgres target, and every tenant keeps its name, so a
Postgres-to-Postgres copy exports as its source. Through a Local or SQLite store they keep it too: each such row
carries a ``_postgres_native`` field with only the structural values (tenant UUID, row id, merge time) that rebuild
its Postgres record from the row, never content, so a forget's redaction of the row still covers what returns.
Postgres keys assertions, relations,
preferences, justifications, contradictions and entities by a UUID unique across branches: a store
with other ids is refused. It keys users by UUID and recovers the external id from cited evidence;
the plan counts rows where that would differ, and side files, which a database does not hold. From a
Postgres source, rows left in the pre-payload learning tables (trajectories, lessons, procedures), which
PostgresRuntimeState imports on its next learning load, are carried as the native layout's pending legacy
payload (upgraded, with its evidence guards, on the target's first learning read) under the tenant whose
runtime would import them; a row whose tenant cannot be resolved is skipped and counted.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import sqlite3
from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mnemosyne.backup import _files, _is_sqlite, data_paths, sqlite_online_backup

# Local store collections in its document; the five below are written without shared-value encoding.
LIST_KEYS = ("branches", "evidence", "assertions", "relations", "preferences", "justifications", "contradictions",
             "calibrations", "isotonic_calibrators", "entities", "intentions", "working_memory", "mental_models",
             "documents", "observations", "knowledge_pages", "audit_log", "deletion_log", "merge_log")
_PLAIN_KEYS = ("mental_models", "documents", "observations", "knowledge_pages", "isotonic_calibrators")
# Rows that live on a branch (SQLite: a foreign key to the tenant's branch row).
_BRANCHED = ("evidence", "assertions", "relations", "mental_models", "documents", "observations", "knowledge_pages")
_RECORD_TABLES = ("preferences", "justifications", "contradictions", "calibrations", "entities", "mental_models",
                  "documents", "intentions")
_SIDE_NAMES = ("skills.sqlite", "frameworks.sqlite", "skill-sources", "framework-cache")
_PROFILE_LISTS = ("entries", "latent_profiles", "mistake_events", "support_strategies")
_LEGACY_LEARNING = ("trajectories", "attributions", "lessons", "procedures")
_UNFINISHED_JOBS = ("queued", "running", "retry")
SYSTEM_TENANT = "system"  # PostgresRuntimeState's default tenant: the store-wide runtime scope
PG_NATIVE_KEY = "_postgres_native"  # on Local/SQLite audit, deletion and merge rows of a Postgres source


def parse_location(text: str) -> tuple[str, Any]:
    """``local:PATH``, ``sqlite:DIR`` or a Postgres DSN (URL or ``key=value``); a bare ``*.json`` path is Local."""
    if text.startswith(("postgres://", "postgresql://")) or re.match(r"\s*[a-z_]+\s*=", text):
        return "postgres", text
    backend, sep, rest = text.partition(":")
    if sep and backend in {"local", "sqlite", "postgres"}:
        return backend, (rest if backend == "postgres" else Path(rest).expanduser().resolve())
    path = Path(text).expanduser().resolve()
    return ("local" if path.suffix == ".json" else "sqlite"), path


def _tenant(value: Any) -> str | None:
    return value if isinstance(value, str) and value and value != "*" else None


# --- Local JSON store ---------------------------------------------------------------------------

def _read_local(path: Path) -> dict[str, Any]:
    from mnemosyne.engine import _SHARED_VALUES_KEY, STORE_FORMAT_VERSION, _decode_shared_values

    raw = json.loads(path.read_text(encoding="utf-8"))  # written by atomic replace: one consistent snapshot
    found = raw.pop("format_version", 0)
    if type(found) is not int or found > STORE_FORMAT_VERSION:
        raise ValueError(f"{path} was written by a newer Mnemosyne (format {found!r}); upgrade first")
    shared = raw.pop(_SHARED_VALUES_KEY, None)
    plain = {key: raw.pop(key) for key in _PLAIN_KEYS if key in raw}
    doc = {**_decode_shared_values(raw, shared if isinstance(shared, dict) else {}), **plain}
    for key in LIST_KEYS:
        doc.setdefault(key, [])
    branches = doc["branches"]
    if isinstance(branches, dict):  # Local keeps one global registry; SQLite keeps one row per tenant
        on_branch: dict[str, set[str]] = {}
        for key in _BRANCHED:
            for row in doc[key]:
                if _tenant(row.get("tenant_id")):
                    on_branch.setdefault(row.get("branch") or "main", set()).add(row["tenant_id"])
        doc["branches"] = [
            {"tenant_id": tenant, "name": name, "from_branch": meta.get("from"), "kind": meta.get("kind"),
             "created_at": meta.get("created_at")}
            for name, meta in branches.items()
            for tenant in sorted(set(meta.get("tenants") or []) | on_branch.get(name, set()), key=str) or [None]
        ]
    return doc


def _write_local(path: Path, doc: dict[str, Any]) -> None:
    from mnemosyne.engine import STORE_FORMAT_VERSION, LocalMemoryEngine
    from mnemosyne.storage import _atomic_write_bytes

    data = {key: doc[key] for key in (*LIST_KEYS, "policy", "learning_state") if key in doc}
    data["format_version"] = STORE_FORMAT_VERSION
    _atomic_write_bytes(path, json.dumps(data, indent=2, sort_keys=True).encode("utf-8"))
    path.chmod(0o600)
    LocalMemoryEngine(store_path=path, read_only=True)  # the written store must load


# --- SQLite store (one file per tenant) ---------------------------------------------------------

def _read_sqlite(root: Path) -> dict[str, Any]:
    from mnemosyne.experience.store import TABLES as LEARNING
    from mnemosyne.sqlite_engine import (
        _assertion_from_row, _evidence_from_row, _knowledge_page_from_row, _observation_from_row,
        _relation_from_row, _working_from_row,
    )

    doc: dict[str, Any] = {key: [] for key in (*LIST_KEYS, "branch_copies")}
    doc["learning_state"], doc["profile_owners"] = {}, {}
    columns = {"evidence": _evidence_from_row, "assertions": _assertion_from_row, "relations": _relation_from_row,
               "observations": _observation_from_row, "knowledge_pages": _knowledge_page_from_row,
               "working_memory": _working_from_row}
    for path in sorted(root.glob("*.db")):
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN")  # one snapshot of this tenant's file
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            owners = [row[0] for row in conn.execute("SELECT DISTINCT tenant_id FROM branches")]
            if len(owners) != 1:
                raise ValueError(f"{path.name} is not a single-tenant Mnemosyne database")
            tenant = owners[0]
            if "runtime_jobs" in tables:
                pending = conn.execute(f"SELECT count(*) FROM runtime_jobs WHERE status IN {_UNFINISHED_JOBS}"
                                       ).fetchone()[0]
                if pending:
                    raise ValueError(f"tenant {tenant!r} has {pending} unfinished background jobs; let the "
                                     "worker finish them, then migrate")
            rows = lambda table, order="rowid": conn.execute(f"SELECT * FROM {table} ORDER BY {order}")  # noqa: E731
            doc["branches"] += [{"tenant_id": r["tenant_id"], "name": r["name"], "from_branch": r["from_branch"],
                                 "kind": r["kind"], "created_at": r["created_at"]} for r in rows("branches")]
            for table, convert in columns.items():
                if table in tables:
                    doc[table] += [convert(r).to_dict() for r in rows(table)]
            for table in _RECORD_TABLES:
                if table in tables:
                    doc[table] += [json.loads(r["record"]) for r in rows(table)]
            if "isotonic_calibrators" in tables:
                doc["isotonic_calibrators"] += [{"tenant_id": r["tenant_id"], "memory_type": r["memory_type"],
                                                 **json.loads(r["record"])} for r in rows("isotonic_calibrators")]
            for table in ("audit_log", "deletion_log", "merge_log"):
                doc[table] += [json.loads(r["record"]) for r in rows(table, "seq")]
            if "branch_copies" in tables:
                doc["branch_copies"] += [dict(r) for r in rows("branch_copies")]
            owner = conn.execute("SELECT value FROM meta WHERE key = 'shared_profile_owner'").fetchone()
            if owner is not None:  # a shared profile reserves its tenant for one owner
                doc["profile_owners"][tenant] = owner[0]
            learning = {key: {r["record_key"]: json.loads(r["payload"]) for r in rows(table)}
                        for key, table in LEARNING.items() if table in tables}
            if any(learning.values()):
                doc["learning_state"][tenant] = {key: learning.get(key, {}) for key in LEARNING}
        finally:
            conn.close()
    return doc


def _tenants(doc: dict[str, Any]) -> list[str]:
    found = {_tenant(row.get("tenant_id")) for key in LIST_KEYS for row in doc.get(key, [])}
    found.update(_tenant(key) for key in doc.get("learning_state") or {})
    return sorted(found - {None})


def _merge_owners(doc: dict[str, Any], home: str | None) -> list[str | None]:
    """The tenant each merge record belongs to: the one whose ``merge`` audit row names its branch."""
    return [audit["tenant_id"] if audit is not None and _tenant(audit.get("tenant_id")) else home
            for audit in _merge_audits(doc)]


def _merge_time(record: dict[str, Any], audit: dict[str, Any] | None) -> Any:
    """When a merge happened: its report's time, else its audit row's (a Postgres target keeps it as ``at``)."""
    return record.get("merged_at") or (audit or {}).get("at")


def _merge_audits(doc: dict[str, Any]) -> list[dict[str, Any] | None]:
    """Each merge record's own ``merge`` audit row (Local merge reports carry no time; their audit row does).

    A tenant's row first; else an all-tenant one, which gives the time but no owner."""
    found: list[dict[str, Any] | None] = [None] * len(doc["merge_log"])
    for scoped in (True, False):
        audits = [row for row in doc["audit_log"]
                  if row.get("op") == "merge" and bool(_tenant(row.get("tenant_id"))) == scoped]
        for index, record in enumerate(doc["merge_log"]):
            match = None if found[index] is not None else next(
                (row for row in audits if row.get("target_id") == record.get("from_branch")), None)
            if match is not None:
                audits.remove(match)
                found[index] = match
    return found


def _write_sqlite(root: Path, doc: dict[str, Any]) -> None:
    from mnemosyne.calibration import IsotonicCalibrator
    from mnemosyne.experience.store import TABLES as LEARNING
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.models import Assertion, Evidence, Relation, dt_to_json, parse_dt
    from mnemosyne.observations import Observation
    from mnemosyne.sqlite_engine import (
        _ASSERTION_INSERT, _BRANCH_COPY_INSERT, _EVIDENCE_INSERT, _RELATION_INSERT, Intention, SqliteEngine,
        WorkingMemoryItem, _assertion_insert_values, _evidence_insert_values, _relation_insert_values,
        _split_kp_embedding,
    )
    from mnemosyne.sqlite_schema import json_text

    def stamp(value: Any) -> Any:
        parsed = parse_dt(value) if isinstance(value, str) else None
        return dt_to_json(parsed) if parsed is not None else value

    tenants = _tenants(doc)
    if not tenants:
        return
    home = tenants[0]  # holds rows of no single tenant (e.g. audit rows of an all-tenant operation)
    merge_owners = _merge_owners(doc, home)
    branch_meta = {(row.get("tenant_id"), row["name"]): row for row in doc["branches"]}
    by_name = {row["name"]: row for row in doc["branches"]}
    engine = SqliteEngine(root)
    try:
        for tenant in tenants:
            mine = {key: [row for row in doc[key] if row.get("tenant_id") == tenant] for key in LIST_KEYS}
            if tenant == home:
                for key in ("audit_log", "deletion_log"):
                    mine[key] = [row for row in doc[key] if row.get("tenant_id") == tenant
                                 or _tenant(row.get("tenant_id")) not in tenants]
            mine["merge_log"] = [row for row, owner in zip(doc["merge_log"], merge_owners) if owner == tenant]
            names = {"main"} | {row["name"] for row in mine["branches"]}
            names |= {row.get("branch") or "main" for key in _BRANCHED for row in mine[key]}
            conn = engine._connect(tenant)
            with conn:
                for name in sorted(names, key=lambda item: (item != "main", item)):
                    meta = branch_meta.get((tenant, name)) or by_name.get(name) or {}
                    conn.execute(
                        "INSERT OR REPLACE INTO branches(tenant_id, name, from_branch, kind, head, created_at) "
                        "VALUES (?, ?, ?, ?, NULL, ?)",
                        (tenant, name, meta.get("from_branch"), meta.get("kind") or "scratch",
                         stamp(meta.get("created_at")) or dt_to_json(datetime.now(UTC))))
                for row in mine["evidence"]:
                    conn.execute(_EVIDENCE_INSERT, _evidence_insert_values(Evidence.from_dict(row)))
                for row in mine["assertions"]:
                    conn.execute(_ASSERTION_INSERT, _assertion_insert_values(Assertion.from_dict(row)))
                for row in mine["relations"]:
                    conn.execute(_RELATION_INSERT, _relation_insert_values(Relation.from_dict(row)))
                for table in ("preferences", "justifications", "contradictions"):
                    conn.executemany(f"INSERT INTO {table}(id, tenant_id, record) VALUES (?, ?, ?)",
                                     [(row["id"], tenant, json_text(row)) for row in mine[table]])
                conn.executemany("INSERT INTO calibrations(tenant_id, memory_type, record) VALUES (?, ?, ?)",
                                 [(tenant, row["memory_type"], json_text(row)) for row in mine["calibrations"]])
                conn.executemany(
                    "INSERT INTO isotonic_calibrators(tenant_id, memory_type, record) VALUES (?, ?, ?)",
                    [(tenant, str(row.get("memory_type") or "fact"), json_text(IsotonicCalibrator.from_dict(row).to_dict()))
                     for row in mine["isotonic_calibrators"]])
                conn.executemany("INSERT INTO entities(tenant_id, canonical, record) VALUES (?, ?, ?)",
                                 [(tenant, row["canonical"], json_text(row)) for row in mine["entities"]])
                conn.executemany(
                    "INSERT INTO mental_models(tenant_id, branch, model_id, version, record) VALUES (?, ?, ?, ?, ?)",
                    [(tenant, row["branch"], row["model_id"], row["version"], json_text(row))
                     for row in mine["mental_models"]])
                conn.executemany(
                    "INSERT INTO documents(tenant_id, branch, owner_id, document_id, revision, record) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    [(tenant, row["branch"], row["owner_id"], row["document_id"], row["revision"], json_text(row))
                     for row in mine["documents"]])
                conn.executemany(
                    "INSERT INTO intentions(tenant_id, intention_id, status, due_at, record) VALUES (?, ?, ?, ?, ?)",
                    [(tenant, row["intention_id"], row["status"], dt_to_json(Intention.from_dict(row).due_at),
                      json_text(row)) for row in mine["intentions"]])
                # Local keeps a firing receipt only as its audit row; SQLite also indexes it.
                conn.executemany(
                    "INSERT OR IGNORE INTO intention_fire_receipts(event_id, tenant_id, intention_id, occurred_at) "
                    "VALUES (?, ?, ?, ?)",
                    [(row["id"], tenant, row["target_id"], stamp(row["at"])) for row in mine["audit_log"]
                     if row.get("op") == "fire_intention" and row.get("tenant_id") == tenant])
                for row in mine["working_memory"]:
                    item = WorkingMemoryItem.from_dict(row)
                    conn.execute(
                        "INSERT INTO working_memory (tenant_id, session_id, item_id, user_id, agent_id, kind, "
                        "task_id, content, created_at, expires_at, trust_tier, capability_tags, sensitivity, status, "
                        "expired_at, evidence_ids, access_policy, metadata, salience, access_count, last_accessed_at, "
                        "superseded_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        SqliteEngine._working_insert_values({f.name: getattr(item, f.name) for f in fields(item)}))
                for row in mine["observations"]:
                    obs = Observation.from_dict(row)
                    conn.execute(
                        "INSERT INTO observations (tenant_id, branch, observation_id, user_id, subject, topic, "
                        "content, proof_quotes, source_evidence_cids, independent_source_count, "
                        "corroboration_velocity, contradiction_history, freshness_watermark, standing, salience, "
                        "access_velocity, access_count, last_accessed_at, status, superseded_by, version, trust_tier, "
                        "sensitivity, access_policy, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (tenant, obs.branch, obs.observation_id, obs.user_id, obs.subject, obs.topic, obs.content,
                         json_text([q.to_dict() for q in obs.proof_quotes]), json_text(obs.source_evidence_cids),
                         obs.independent_source_count, obs.corroboration_velocity,
                         json_text([c.to_dict() for c in obs.contradiction_history]),
                         dt_to_json(obs.freshness_watermark), obs.standing, obs.salience, obs.access_velocity,
                         obs.access_count, dt_to_json(obs.last_accessed_at), obs.status, obs.superseded_by,
                         obs.version, obs.trust_tier, obs.sensitivity, json_text(obs.access_policy),
                         dt_to_json(obs.created_at), dt_to_json(obs.updated_at)))
                for row in mine["knowledge_pages"]:
                    kp = KnowledgePage.from_dict(row)
                    maintenance, vector, _ = _split_kp_embedding(kp.maintenance)
                    conn.execute(
                        "INSERT INTO knowledge_pages (tenant_id, branch, page_id, user_id, path, title, "
                        "content_markdown, source_observation_ids, source_assertion_ids, source_evidence_cids, tags, "
                        "version, status, trust_tier, sensitivity, access_policy, maintenance, created_at, "
                        "updated_at, embedding) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (tenant, kp.branch, kp.page_id, kp.user_id, kp.path, kp.title, kp.content_markdown,
                         json_text(kp.source_observation_ids), json_text(kp.source_assertion_ids),
                         json_text(kp.source_evidence_cids), json_text(kp.tags), kp.version, kp.status,
                         kp.trust_tier, kp.sensitivity, json_text(kp.access_policy), json_text(maintenance),
                         dt_to_json(kp.created_at), dt_to_json(kp.updated_at), vector))
                for table in ("audit_log", "deletion_log"):
                    conn.executemany(f"INSERT INTO {table}(tenant_id, record) VALUES (?, ?)",
                                     [(row.get("tenant_id"), json_text(row)) for row in mine[table]])
                conn.executemany("INSERT INTO merge_log(tenant_id, record) VALUES (?, ?)",
                                 [(tenant, json_text(row)) for row in mine["merge_log"]])
                conn.executemany(_BRANCH_COPY_INSERT, [
                    (tenant, row["branch"], row["kind"], row["id"], row["origin_id"])
                    for row in doc.get("branch_copies", []) if row.get("tenant_id") == tenant])
                for key, table in LEARNING.items():
                    conn.executemany(
                        f"INSERT INTO {table}(tenant_id, record_key, payload) VALUES (?, ?, ?)",
                        [(tenant, record_key, json.dumps(payload, sort_keys=True, allow_nan=False))
                         for record_key, payload in ((doc.get("learning_state") or {}).get(tenant) or {}).get(key, {}).items()])
    finally:
        engine.close()
    from mnemosyne.shared_profile import bind_sqlite_owner

    # The binding is the meta row plus the triggers that reject other owners' writes; bind after the copy.
    for tenant, owner in (doc.get("profile_owners") or {}).items():
        bind_sqlite_owner(root, tenant, owner)


# --- PostgreSQL store (sql/schema.sql; tenants and users keyed by mnemosyne.ids.stable_uuid) -----

# PostgresRuntimeState's tables: per tenant, what Local and SQLite keep in one ``<store>.runtime.json``.
_PG_RUNTIME_TABLES = ("runtime_state", "user_latent", "eval_cases")
_PG_LEGACY_LEARNING_TABLES = ("trajectories", "lessons", "procedures")
# Collections whose row id is the table's UUID primary key.
_PG_UUID_IDS = ("assertions", "relations", "preferences", "justifications", "contradictions", "entities")


def _pg_connect(dsn: str) -> Any:
    from mnemosyne.postgres_engine import _read_naive_datetimes_as_local_time, _require_psycopg

    psycopg, _ = _require_psycopg()
    conn = psycopg.connect(dsn, row_factory=psycopg.rows.dict_row)
    _read_naive_datetimes_as_local_time(conn)
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ  # every read sees one snapshot
    return conn


def _pg_set_tenant(cur: Any, db_tenant: Any) -> None:
    cur.execute("SELECT set_config('mnemosyne.tenant_id', %s, true)", (str(db_tenant),))


def _pg_legacy_learning(cur: Any, db_tenant: Any, name: str, pointer: Any) -> tuple[str | None, dict[str, list], int]:
    """One tenant's pre-payload learning rows as a legacy payload, and the tenant they belong to.

    PostgresRuntimeState(T) imports the rows of tenant UUID stable_uuid(T); its learning pointer names T in
    ``engine_tenants``. The owner is that one name (the tenant's own name when it has no pointer) when it maps back
    to this tenant's UUID; otherwise (no name, several, or another UUID) it is None and nothing is carried."""
    from mnemosyne.ids import stable_uuid
    from mnemosyne.postgres_engine import _bytes_list_to_cids
    from mnemosyne.postgres_runtime_state import legacy_learning_from_tables

    cur.execute("SELECT " + ", ".join(f"(SELECT count(*) FROM {table} WHERE tenant_id = %s) AS {table}"
                                      for table in _PG_LEGACY_LEARNING_TABLES), (db_tenant,) * 3)
    found = sum(cur.fetchone().values())
    if not found:
        return name, {}, 0
    names = pointer.get("engine_tenants") if isinstance(pointer, dict) and "engine_tenants" in pointer else [name]
    owner = names[0] if isinstance(names, list) and len(names) == 1 and isinstance(names[0], str) else None
    if owner is None or str(stable_uuid("tenant", owner)) != str(db_tenant):
        return None, {}, found
    items = legacy_learning_from_tables(cur, db_tenant, owner)
    for table in ("lessons", "procedures"):  # their source evidence, so the target's guard drops erased-sourced ones
        cur.execute(f"SELECT id, source_evidence_cids FROM {table} WHERE tenant_id = %s", (db_tenant,))
        for row in cur.fetchall():
            items[table][str(row["id"])].source_cids = _bytes_list_to_cids(row["source_evidence_cids"])
    return owner, {key: [item.to_dict() for _, item in sorted(found_items.items())]
                   for key, found_items in items.items()}, found


def _pg_schema_missing(cur: Any) -> list[str]:
    from mnemosyne.experience.store import TABLES as LEARNING

    tables = ("tenants", "branches", "evidence", "assertions", "relations", "preferences", "justifications",
              "contradictions", "conformal_calibration", "isotonic_calibrators", "entities", "entity_aliases",
              "intentions", "intention_firing_receipts", "intention_firing_receipts_v2", "working_memory", "mental_models", "documents",
              "observations", "knowledge_pages", "audit_log", "deletion_log", "merges", "runtime_jobs",
              *_PG_RUNTIME_TABLES, *_PG_LEGACY_LEARNING_TABLES, *LEARNING.values())
    cur.execute("SELECT name FROM unnest(%s::text[]) AS name WHERE to_regclass(name) IS NULL", (list(tables),))
    return [row["name"] for row in cur.fetchall()]


def _read_postgres_cursor(cur: Any) -> dict[str, Any]:
    """Every tenant's rows in the Local document shape; erased evidence comes back as its tombstone."""
    from mnemosyne.calibration import IsotonicCalibrator
    from mnemosyne.experience.store import TABLES as LEARNING
    from mnemosyne.models import dt_to_json
    from mnemosyne.postgres_engine import (
        AUDIT_EXPORT_SQL, MIGRATED_RECORD_KEY, PostgresEngine, _bytes_list_to_cids, _bytes_to_cid, _json_safe,
        _row_to_assertion, _row_to_audit_log, _row_to_evidence, _row_to_knowledge_page, _row_to_observation,
        _row_to_preference, _row_to_relation,
    )
    from mnemosyne.postgres_runtime_state import gate_case_from_row

    missing = _pg_schema_missing(cur)
    if missing:
        raise ValueError(f"Not a Mnemosyne PostgreSQL store (missing {', '.join(missing)}); apply sql/schema.sql")
    doc: dict[str, Any] = {key: [] for key in LIST_KEYS}
    doc["learning_state"], doc["runtime_by_tenant"], doc["pg_records"] = {}, {}, {}
    doc["legacy_learning"], doc["legacy_learning_unresolved"] = {}, 0
    cur.execute("SELECT id, name FROM tenants ORDER BY name")
    tenants = [(row["id"], row["name"]) for row in cur.fetchall()]
    doc["tenant_names"] = [name for _, name in tenants]
    names = {str(db_id): name for db_id, name in tenants}

    def keep(record: dict[str, Any], exported: dict[str, Any]) -> dict[str, Any]:
        """``record`` in the Local shape; a Postgres target stores ``exported`` (for a merge: its time), so its
        export stays the source's. Keyed by object: the document's rows are never copied."""
        if record is not exported:
            doc["pg_records"][id(record)] = exported
        return record

    def audit_row(row: dict[str, Any]) -> dict[str, Any]:
        exported = _row_to_audit_log(row)
        tenant = names.get(str(exported.get("tenant_id")))  # Postgres's own rows (and copies of them) name the UUID
        return keep({**exported, "tenant_id": tenant} if tenant else exported, exported)

    def deletion_row(row: dict[str, Any]) -> dict[str, Any]:
        propagated = dict(row["propagated"] or {})
        exported = copy.deepcopy(propagated[MIGRATED_RECORD_KEY]) if MIGRATED_RECORD_KEY in propagated \
            else _json_safe(dict(row))
        if "erasure_mode" in exported:  # already the Local shape (copied in from a Local or SQLite store)
            return exported
        native = dict(exported.get("propagated") or {})
        mode = native.pop("erasure_mode", None)
        return keep({"id": str(exported.get("id")), "tenant_id": names.get(str(exported.get("tenant_id")), name),
                     "evidence_cid": exported.get("evidence_cid"), "requested_by": exported.get("requested_by"),
                     "erasure_mode": mode, "propagated": native, "at": exported.get("at")}, exported)

    def rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        cur.execute(sql, args)
        return cur.fetchall()

    for db_id, name in tenants:
        _pg_set_tenant(cur, db_id)
        pending = rows("SELECT count(*) AS n FROM runtime_jobs WHERE tenant_id = %s AND status = ANY(%s)",
                       db_id, list(_UNFINISHED_JOBS))[0]["n"]
        if pending:
            raise ValueError(f"tenant {name!r} has {pending} unfinished background jobs; let the worker finish "
                             "them, then migrate")
        state = {r["key"]: r["payload"] for r in rows(
            "SELECT key, payload FROM runtime_state WHERE tenant_id = %s ORDER BY key", db_id)}
        if "gate_cases" not in state:  # PostgresRuntimeState falls back to the eval_cases mirror
            cases = [gate_case_from_row(r).to_dict() for r in rows(
                "SELECT * FROM eval_cases WHERE tenant_id = %s AND origin = 'runtime_state' ORDER BY id", db_id)]
            if cases:
                state["gate_cases"] = cases
        if isinstance(state.get("user_model"), dict):  # the runtime reads only its own tenant's profile rows
            state["user_model"] = {key: [row for row in value if isinstance(row, dict) and row.get("tenant_id") == name]
                                   if key in _PROFILE_LISTS and isinstance(value, list) else value
                                   for key, value in state["user_model"].items()}
        if state:
            doc["runtime_by_tenant"][name] = state
        owner, legacy, found = _pg_legacy_learning(cur, db_id, name, state.get("learning"))
        if owner is None:
            doc["legacy_learning_unresolved"] += found
        elif found:
            doc["legacy_learning"][owner] = legacy
        doc["branches"] += [{"tenant_id": name, "name": r["name"], "from_branch": r["from_branch"], "kind": r["kind"],
                             "created_at": dt_to_json(r["created_at"])}
                            for r in rows("SELECT * FROM branches WHERE tenant_id = %s ORDER BY name", db_id)]
        doc["evidence"] += [_row_to_evidence({**r, "tenant_name": name}, _bytes_to_cid(r["cid"])).to_dict()
                            for r in rows("SELECT * FROM evidence WHERE tenant_id = %s ORDER BY created_at, branch, cid",
                                          db_id)]
        # Postgres keys users by UUID; the external id lives on the evidence a row cites (as its export does).
        owner = ("(SELECT ev.metadata->>'_external_user_id' FROM evidence ev WHERE ev.tenant_id = x.tenant_id{} "
                 "AND ev.cid = ANY(x.source_evidence_cids) ORDER BY ev.created_at, ev.cid LIMIT 1)")
        doc["assertions"] += [_row_to_assertion({**r, "tenant_name": name}).to_dict() for r in rows(
            f"SELECT x.*, {owner.format(' AND ev.branch = x.branch')} AS external_user_id FROM assertions x "
            "WHERE x.tenant_id = %s ORDER BY x.branch, x.id", db_id)]
        doc["relations"] += [_row_to_relation(r, name).to_dict() for r in rows(
            "SELECT * FROM relations WHERE tenant_id = %s ORDER BY branch, id", db_id)]
        doc["preferences"] += [_row_to_preference(r, name).to_dict() for r in rows(
            f"SELECT x.*, {owner.format('')} AS external_user_id FROM preferences x WHERE x.tenant_id = %s "
            "ORDER BY x.id", db_id)]
        doc["justifications"] += [
            {"tenant_id": name, "assertion_id": str(r["assertion_id"]) if r["assertion_id"] else None,
             "evidence_cids": _bytes_list_to_cids(r["evidence_cids"]), "rule": r["rule"],
             "dependency_ids": [str(item) for item in r["dependency_ids"] or []], "kind": r["kind"],
             "label": dict(r["label"] or {}), "hypothesis_prob": r["hypothesis_prob"], "id": str(r["id"])}
            for r in rows("SELECT * FROM justifications WHERE tenant_id = %s ORDER BY id", db_id)]
        doc["contradictions"] += [
            {"tenant_id": name, "a": str(r["a"]), "b": str(r["b"]), "status": r["status"], "resolution": r["resolution"],
             "detected_at": dt_to_json(r["detected_at"]), "id": str(r["id"])}
            for r in rows("SELECT * FROM contradictions WHERE tenant_id = %s ORDER BY detected_at, id", db_id)]
        doc["calibrations"] += [
            {"tenant_id": name, "memory_type": r["memory_type"], "scores": [float(s) for s in r["scores"]],
             "target_coverage": float(r["target_coverage"])}
            for r in rows("SELECT * FROM conformal_calibration WHERE tenant_id = %s ORDER BY memory_type", db_id)]
        doc["isotonic_calibrators"] += [
            {"tenant_id": name, "memory_type": r["memory_type"],
             **IsotonicCalibrator(knots_x=tuple(r["knots_x"]), knots_y=tuple(r["knots_y"])).to_dict()}
            for r in rows("SELECT * FROM isotonic_calibrators WHERE tenant_id = %s ORDER BY memory_type", db_id)]
        doc["entities"] += [
            {"id": str(r["id"]), "tenant_id": name, "canonical": r["canonical"], "type": r["type"],
             "summary": r["summary"], "salience": float(r["salience"]), "aliases": sorted(r["aliases"]),
             "source_evidence_cids": _bytes_list_to_cids(r["source_evidence_cids"]),
             "access_policy": dict(r["access_policy"] or {}), "updated_at": dt_to_json(r["updated_at"])}
            for r in rows("SELECT e.*, COALESCE(array_agg(a.alias ORDER BY a.alias) FILTER (WHERE a.alias IS NOT NULL), "
                          "'{}') AS aliases FROM entities e LEFT JOIN entity_aliases a ON a.tenant_id = e.tenant_id "
                          "AND a.entity_id = e.id WHERE e.tenant_id = %s GROUP BY e.id ORDER BY e.canonical", db_id)]
        doc["intentions"] += [PostgresEngine._row_to_intention(r, name).to_dict() for r in rows(
            "SELECT * FROM intentions WHERE tenant_id = %s ORDER BY intention_id", db_id)]
        doc["working_memory"] += [PostgresEngine._working_from_row({**r, "tenant_name": name}).to_dict() for r in rows(
            "SELECT * FROM working_memory WHERE tenant_id = %s ORDER BY created_at, item_id", db_id)]
        for key, order in (("mental_models", "branch, model_id"), ("documents", "branch, owner_id, document_id")):
            doc[key] += [copy.deepcopy(r["record"]) for r in rows(
                f"SELECT record FROM {key} WHERE tenant_id = %s ORDER BY {order}", db_id)]
        doc["observations"] += [_row_to_observation(r, name).to_dict() for r in rows(
            "SELECT * FROM observations WHERE tenant_id = %s ORDER BY created_at, observation_id", db_id)]
        doc["knowledge_pages"] += [_row_to_knowledge_page(r, name).to_dict() for r in rows(
            "SELECT * FROM knowledge_pages WHERE tenant_id = %s ORDER BY path, branch", db_id)]
        doc["audit_log"] += [audit_row(r) for r in rows(AUDIT_EXPORT_SQL, db_id)]
        doc["deletion_log"] += [deletion_row(r) for r in rows(
            "SELECT * FROM deletion_log WHERE tenant_id = %s ORDER BY id", db_id)]
        doc["merge_log"] += [keep(dict(r["report"] or {}), {"merged_at": dt_to_json(r["at"])}) for r in rows(
            # As the export orders them (``id`` is a random UUID); the export also reads the time from ``at``.
            "SELECT report, at FROM merges WHERE tenant_id = %s ORDER BY at, id", db_id)]
        learning = {key: {r["record_key"]: r["payload"] for r in rows(
            f"SELECT record_key, payload FROM {table} WHERE tenant_id = %s ORDER BY record_key", db_id)}
            for key, table in LEARNING.items()}
        if any(learning.values()):
            doc["learning_state"][name] = learning
    for tenant, payload in doc["legacy_learning"].items():  # after the loop: the owner may be read after its rows
        policy = doc["learning_state"].setdefault(tenant, {key: {} for key in LEARNING})["policy"]
        pending = policy.get("legacy_learning")
        pending = json.loads(pending) if isinstance(pending, str) else dict(pending or {})
        policy["legacy_learning"] = {key: (pending.get(key) or []) + payload[key] for key in payload}
    # Operations on no single tenant (audit only); visible under every tenant setting.
    doc["audit_log"] += [audit_row(r) for r in rows("SELECT * FROM audit_log WHERE tenant_id IS NULL ORDER BY id")]
    return doc


def _read_postgres(dsn: str) -> dict[str, Any]:
    with _pg_connect(dsn) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            return _read_postgres_cursor(cur)


def _pg_blockers(doc: dict[str, Any]) -> dict[str, int]:
    """Rows a Postgres store cannot hold as they are: ids that are not UUIDs, or one id on two branches."""
    from mnemosyne.ids import uuid_or_none

    found: dict[str, int] = {}
    for key in _PG_UUID_IDS:
        ids = [row.get("id") for row in doc[key]]
        bad = sum(1 for value in ids if not isinstance(value, str) or uuid_or_none(value) != value.lower())
        bad += len(ids) - len(set(ids))
        if bad:
            found[key] = bad
    return found


def _pg_lost_owners(doc: dict[str, Any]) -> int:
    """Assertions/preferences whose user id Postgres would recover from other (or no) cited evidence."""
    from mnemosyne.ids import uuid_or_none
    from mnemosyne.models import parse_dt

    epoch = datetime.min.replace(tzinfo=UTC)
    evidence: dict[tuple[Any, Any], list[tuple[Any, ...]]] = {}
    for row in doc["evidence"]:
        when = parse_dt(row["created_at"]) if isinstance(row.get("created_at"), str) else None
        evidence.setdefault((row.get("tenant_id"), row.get("cid")), []).append(
            (row.get("branch") or "main", (when or epoch).astimezone(UTC), row.get("cid"), row.get("user_id")))
    lost = 0
    for key, same_branch in (("assertions", True), ("preferences", False)):
        for row in doc[key]:
            user = row.get("user_id")
            if not user:
                continue
            cited = sorted((when, cid, owner) for source in row.get("source_evidence_cids") or []
                           for branch, when, cid, owner in evidence.get((row.get("tenant_id"), source), [])
                           if not same_branch or branch == (row.get("branch") or "main"))
            if (cited[0][2] if cited else uuid_or_none(user)) != user:
                lost += 1
    return lost


def _write_postgres_cursor(cur: Any, doc: dict[str, Any]) -> None:
    from psycopg.types.json import Jsonb

    from mnemosyne.access_policy import vector_partition_for_item
    from mnemosyne.experience.store import TABLES as LEARNING
    from mnemosyne.gate import RegressionCase
    from mnemosyne.ids import stable_uuid, uuid_or_none
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.models import Assertion, Contradiction, Evidence, Justification, Preference, Relation, parse_dt, utc_now
    from mnemosyne.observations import Observation
    from mnemosyne.postgres_engine import (
        MIGRATED_RECORD_KEY, PostgresEngine, _cid_list_to_bytes, _cid_to_bytes, _vector_literal,
    )
    from mnemosyne.postgres_runtime_state import _gate_case_db_id
    from mnemosyne.sqlite_engine import Intention, WorkingMemoryItem
    from mnemosyne.user_model import LatentUserProfile

    def put(sql: str, values: list[tuple[Any, ...]]) -> None:
        if values:
            cur.executemany(sql, values)

    def at(value: Any) -> Any:
        return (parse_dt(value) if isinstance(value, str) else value) or utc_now()

    tenants = _tenants(doc)
    home = tenants[0] if tenants else None
    merge_owners = _merge_owners(doc, home)
    merge_times = {id(row): _merge_time(row, audit) for row, audit in zip(doc["merge_log"], _merge_audits(doc))}
    branch_meta = {(row.get("tenant_id"), row["name"]): row for row in doc["branches"]}
    by_name = {row["name"]: row for row in doc["branches"]}
    exported = doc.get("pg_records") or {}

    def source_record(key: str, row: dict[str, Any]) -> dict[str, Any]:
        """What the target's export shows for ``row``: its Postgres record when it came from one, else the row."""
        return exported.get(id(row)) or _pg_native(key, row) or _without_native(row)

    for tenant in tenants:
        db = stable_uuid("tenant", tenant)
        mine = {key: [row for row in doc[key] if row.get("tenant_id") == tenant] for key in LIST_KEYS}
        if tenant == home:
            mine["deletion_log"] += [row for row in doc["deletion_log"] if _tenant(row.get("tenant_id")) not in tenants]
        mine["merge_log"] = [row for row, owner in zip(doc["merge_log"], merge_owners) if owner == tenant]
        cur.execute("INSERT INTO tenants(id, name) VALUES (%s, %s)", (db, tenant))
        _pg_set_tenant(cur, db)
        names = {"main"} | {row["name"] for row in mine["branches"]}
        names |= {row.get("branch") or "main" for key in _BRANCHED for row in mine[key]}
        put("INSERT INTO branches(tenant_id, name, from_branch, kind, created_at) VALUES (%s, %s, %s, %s, %s)", [
            (db, name, meta.get("from_branch"), meta.get("kind") or ("protected" if name == "main" else "scratch"),
             at(meta.get("created_at")))
            for name in sorted(names, key=lambda item: (item != "main", item))
            for meta in [branch_meta.get((tenant, name)) or by_name.get(name) or {}]])
        evidence = []
        for row in mine["evidence"]:
            ev = Evidence.from_dict(row)
            partition = vector_partition_for_item(sensitivity=int(ev.sensitivity), access_policy=ev.access_policy)
            explicit = ev.embedding is not None and partition != "none"
            metadata = {**ev.metadata, "_external_tenant_id": tenant, "_external_user_id": ev.user_id,
                        **({"_external_session_id": ev.session_id} if ev.session_id else {}),
                        **({"_mnemosyne_embedding_explicit": True} if explicit else {})}
            evidence.append((
                _cid_to_bytes(ev.cid), ev.branch or "main", db, stable_uuid("user", ev.user_id),
                stable_uuid("session", ev.session_id) if ev.session_id else None, ev.actor, ev.source_type,
                ev.source_identity, ev.document_segment_id, ev.retired_at, ev.content, ev.content_pointer,
                ev.modality, Jsonb(metadata), ev.trust_tier, list(ev.capability_tags), ev.sensitivity,
                Jsonb(ev.signed_provenance) if ev.signed_provenance else None, Jsonb(ev.access_policy),
                _vector_literal(ev.embedding) if explicit else None, partition, ev.erased, ev.created_at))
        # anchor_version 0: the engine re-derives the temporal index; vectors it embeds on read and in maintenance.
        put("INSERT INTO evidence (cid, branch, tenant_id, user_id, session_id, actor, source_type, source_identity, "
            "document_segment_id, retired_at, content, content_pointer, modality, metadata, trust_tier, "
            "capability_tags, sensitivity, signed_provenance, access_policy, embedding, embedding_partition, "
            "anchor_version, erased, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "%s, %s, %s, %s, %s::vector, %s, 0, %s, %s)", evidence)
        put("INSERT INTO assertions (id, tenant_id, user_id, branch, subject, predicate, object, scope, confidence, "
            "calibration, valid_from, valid_to, transaction_time, expired_at, justification_id, source_evidence_cids, "
            "status, version, superseded_by, trust_tier, sensitivity, access_policy, embedding_partition, lexeme, "
            "last_accessed, access_count) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "%s, %s, %s, %s, %s, %s, to_tsvector('english', %s), %s, %s)", [
                (a.id, db, stable_uuid("user", a.user_id) if a.user_id else None, a.branch or "main", a.subject,
                 a.predicate, a.object, Jsonb(a.scope), a.confidence, Jsonb(a.calibration), a.valid_from, a.valid_to,
                 a.transaction_time, a.expired_at, a.justification_id, _cid_list_to_bytes(a.source_evidence_cids),
                 a.status, a.version, a.superseded_by, a.trust_tier, a.sensitivity, Jsonb(a.access_policy),
                 vector_partition_for_item(sensitivity=int(a.sensitivity), access_policy=a.access_policy,
                                           status=a.status),
                 a.statement(), a.last_accessed, a.access_count)
                for a in map(Assertion.from_dict, mine["assertions"])])
        put("INSERT INTO relations (id, tenant_id, branch, source, predicate, target, confidence, valid_from, valid_to, "
            "source_evidence_cids, access_policy) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", [
                (r.id, db, r.branch or "main", r.source, r.predicate, r.target, r.confidence, r.valid_from, r.valid_to,
                 _cid_list_to_bytes(r.source_evidence_cids), Jsonb(r.access_policy))
                for r in map(Relation.from_dict, mine["relations"])])
        put("INSERT INTO preferences (id, tenant_id, user_id, category, statement, scope, confidence, explicit, "
            "exceptions, source_evidence_cids, valid_from, valid_to, status, access_policy) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", [
                (p.id, db, stable_uuid("user", p.user_id), p.category, p.statement, Jsonb(p.scope), p.confidence,
                 p.explicit, Jsonb(p.exceptions), _cid_list_to_bytes(p.source_evidence_cids), p.valid_from, p.valid_to,
                 p.status, Jsonb(p.access_policy))
                for p in map(Preference.from_dict, mine["preferences"])])
        put("INSERT INTO justifications (id, tenant_id, assertion_id, evidence_cids, rule, dependency_ids, kind, label, "
            "hypothesis_prob) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)", [
                (j.id, db, j.assertion_id, _cid_list_to_bytes(j.evidence_cids), j.rule, list(j.dependency_ids), j.kind,
                 Jsonb(j.label), j.hypothesis_prob)
                for j in map(Justification.from_dict, mine["justifications"])])
        put("INSERT INTO contradictions (id, tenant_id, a, b, detected_at, status, resolution) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)", [
                (c.id, db, c.a, c.b, at(c.detected_at), c.status, c.resolution)
                for c in (Contradiction(**row) for row in mine["contradictions"])])
        put("INSERT INTO conformal_calibration (tenant_id, memory_type, scores, target_coverage) VALUES (%s, %s, %s, %s)",
            [(db, row["memory_type"], list(row["scores"]), row["target_coverage"]) for row in mine["calibrations"]])
        put("INSERT INTO isotonic_calibrators (tenant_id, memory_type, knots_x, knots_y) VALUES (%s, %s, %s, %s)",
            [(db, str(row.get("memory_type") or "fact"), list(row["knots_x"]), list(row["knots_y"]))
             for row in mine["isotonic_calibrators"]])
        put("INSERT INTO entities (id, tenant_id, canonical, type, summary, salience, source_evidence_cids, access_policy, "
            "updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)", [
                (row["id"], db, row["canonical"], row.get("type") or "unknown", row.get("summary"),
                 row.get("salience", 0.5), _cid_list_to_bytes(row.get("source_evidence_cids") or []),
                 Jsonb(row.get("access_policy") or {}), at(row.get("updated_at")))
                for row in mine["entities"]])
        put("INSERT INTO entity_aliases (tenant_id, alias, entity_id) VALUES (%s, %s, %s)",
            [(db, alias, row["id"]) for row in mine["entities"] for alias in row.get("aliases") or []])
        put("INSERT INTO intentions (tenant_id, intention_id, user_id, external_user_id, agent_id, trigger_type, "
            "trigger_expression, action, due_at, status, priority, dependencies, reschedule_history, cancellation_state, "
            "evidence_ids, session_id, recurrence_policy, recurrence_state) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", [
                (db, i.intention_id, stable_uuid("user", i.user_id), i.user_id, i.agent_id, i.trigger_type,
                 Jsonb(i.trigger_expression), Jsonb(i.action), i.due_at, i.status, i.priority, list(i.dependencies),
                 Jsonb(i.reschedule_history), Jsonb(i.cancellation_state) if i.cancellation_state else None,
                 _cid_list_to_bytes(i.evidence_ids), i.session_id, Jsonb(i.recurrence_policy),
                 Jsonb(i.recurrence_state))
                for i in map(Intention.from_dict, mine["intentions"])])
        # Local keeps a firing receipt only as its audit row; Postgres also indexes it, so it never fires twice.
        put("INSERT INTO intention_firing_receipts_v2 (tenant_id, intention_id, operation, occurrence, canonical_event_id, "
            "created_at) VALUES (%s, %s, 'fire', %s, %s, %s) ON CONFLICT DO NOTHING", [
                (db, row["target_id"], int((row.get("diff") or {}).get("occurrence") or 0), row["id"], at(row.get("at")))
                for row in mine["audit_log"] if row.get("op") == "fire_intention" and row.get("target_id")])
        working = []
        for row in mine["working_memory"]:
            item = WorkingMemoryItem.from_dict(row)
            working.append(PostgresEngine._working_insert_values(
                {f.name: getattr(item, f.name) for f in fields(item)}, db, stable_uuid("session", item.session_id),
                stable_uuid("user", item.user_id), Jsonb))
        put("INSERT INTO working_memory (tenant_id, session_id, external_session_id, item_id, user_id, external_user_id, "
            "agent_id, kind, task_id, content, created_at, expires_at, trust_tier, capability_tags, sensitivity, status, "
            "expired_at, evidence_ids, access_policy, metadata, salience, access_count, last_accessed_at, superseded_by) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            working)
        put("INSERT INTO mental_models (tenant_id, branch, model_id, version, record) VALUES (%s, %s, %s, %s, %s)",
            [(db, row["branch"], row["model_id"], row["version"], Jsonb(row)) for row in mine["mental_models"]])
        put("INSERT INTO documents (tenant_id, branch, owner_id, document_id, revision, record) "
            "VALUES (%s, %s, %s, %s, %s, %s)", [(db, row["branch"], row["owner_id"], row["document_id"], row["revision"],
                                                Jsonb(row)) for row in mine["documents"]])
        put("INSERT INTO observations (tenant_id, branch, observation_id, user_id, subject, topic, content, proof_quotes, "
            "source_evidence_cids, independent_source_count, corroboration_velocity, contradiction_history, "
            "freshness_watermark, standing, salience, access_velocity, access_count, last_accessed_at, status, "
            "superseded_by, version, trust_tier, sensitivity, access_policy, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [(db, o.branch, o.observation_id, o.user_id, o.subject, o.topic, o.content,
              Jsonb([q.to_dict() for q in o.proof_quotes]), list(o.source_evidence_cids), o.independent_source_count,
              o.corroboration_velocity, Jsonb([c.to_dict() for c in o.contradiction_history]),
              parse_dt(o.freshness_watermark) if o.freshness_watermark else None, o.standing, o.salience,
              o.access_velocity, o.access_count, parse_dt(o.last_accessed_at) if o.last_accessed_at else None,
              o.status, o.superseded_by, o.version, o.trust_tier, o.sensitivity, Jsonb(o.access_policy),
              at(o.created_at), at(o.updated_at))
             for o in map(Observation.from_dict, mine["observations"])])
        put("INSERT INTO knowledge_pages (tenant_id, branch, page_id, user_id, path, title, content_markdown, "
            "source_observation_ids, source_assertion_ids, source_evidence_cids, tags, version, status, trust_tier, "
            "sensitivity, access_policy, maintenance, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [(db, k.branch, k.page_id, k.user_id, k.path, k.title, k.content_markdown, list(k.source_observation_ids),
              list(k.source_assertion_ids), list(k.source_evidence_cids), Jsonb(k.tags), k.version, k.status,
              k.trust_tier, k.sensitivity, Jsonb(k.access_policy), Jsonb(k.maintenance), at(k.created_at),
              at(k.updated_at))
             for k in map(KnowledgePage.from_dict, mine["knowledge_pages"])])
        put("INSERT INTO deletion_log (tenant_id, evidence_cid, requested_by, propagated, at) VALUES (%s, %s, %s, %s, %s)",
            [(db, _cid_to_bytes(row["evidence_cid"]) if row.get("evidence_cid") else None, row.get("requested_by"),
              Jsonb({**(row.get("propagated") or {}), "erasure_mode": row.get("erasure_mode"),
                     MIGRATED_RECORD_KEY: source_record("deletion_log", row)}),
              at(row.get("at")))
             for row in mine["deletion_log"]])
        put("INSERT INTO merges (tenant_id, frm, into_, report, at) VALUES (%s, %s, %s, %s, %s)",
            [(db, row.get("from_branch"), row.get("into_branch"), Jsonb(_without_native(row)),
              at((exported.get(id(row)) or _pg_native("merge_log", row) or {"merged_at": merge_times[id(row)]})
                 .get("merged_at")))
             for row in mine["merge_log"]])
        for key, table in LEARNING.items():
            put(f"INSERT INTO {table} (tenant_id, record_key, payload) VALUES (%s, %s, %s)",
                [(db, record_key, Jsonb(payload)) for record_key, payload in
                 ((doc.get("learning_state") or {}).get(tenant) or {}).get(key, {}).items()])
    runtime = doc.get("runtime_by_tenant") or {}
    for tenant in sorted(set(doc.get("tenant_names") or []) | set(runtime)):
        if tenant not in tenants:  # a tenant with no memory rows: runtime state only, or nothing (kept by name)
            cur.execute("INSERT INTO tenants(id, name) VALUES (%s, %s)", (stable_uuid("tenant", tenant), tenant))
    for tenant, state in sorted(runtime.items()):
        db = stable_uuid("tenant", tenant)
        _pg_set_tenant(cur, db)
        put("INSERT INTO runtime_state (tenant_id, key, payload) VALUES (%s, %s, %s)",
            [(db, key, Jsonb(payload)) for key, payload in sorted(state.items())])
        # The mirrors PostgresRuntimeState keeps beside the payloads (its preferences mirror is a memory row).
        profiles = [LatentUserProfile.from_dict(row) for row in (state.get("user_model") or {}).get("latent_profiles", [])]
        put("INSERT INTO user_latent (tenant_id, user_id, embedding, summary, updated_at) "
            "VALUES (%s, %s, %s::vector, %s, %s) ON CONFLICT (tenant_id, user_id) DO UPDATE SET "
            "embedding = EXCLUDED.embedding, summary = EXCLUDED.summary, updated_at = EXCLUDED.updated_at", [
                (db, stable_uuid("user", p.user_id), _vector_literal(p.embedding) if len(p.embedding) == 1024 else None,
                 p.summary, p.updated_at) for p in profiles])
        put("INSERT INTO eval_cases (id, tenant_id, origin, signature, query, expected, tier, protected) "
            "VALUES (%s, %s, 'runtime_state', %s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING", [
                (_gate_case_db_id(db, c.id), db, c.signature, c.query,
                 Jsonb({"case_id": c.id, "expected_substring": c.expected_substring, "case_origin": c.origin,
                        "case_mode": c.mode}), c.tier, c.protected)
                for c in map(RegressionCase.from_dict, state.get("gate_cases") or [])])
    # Audit rows last and in source order: ids follow insertion, so the exported chain keeps its order.
    for row in doc["audit_log"]:
        tenant = _tenant(row.get("tenant_id"))
        db = stable_uuid("tenant", tenant) if tenant in tenants else None
        if db is not None:
            _pg_set_tenant(cur, db)
        target = row.get("target_id")
        diff = dict(row["diff"]) if isinstance(row.get("diff"), dict) else {}
        if target and not uuid_or_none(str(target)):
            diff.setdefault("target_id", target)  # where the engine keeps a non-UUID target
        cur.execute(
            "INSERT INTO audit_log (event_id, tenant_id, actor, op, target_id, trust_tier, capability_tags, diff, at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (row.get("id"), db, row.get("actor"), row["op"], uuid_or_none(str(target)) if target else None,
             row.get("trust_tier"), list(row.get("capability_tags") or []),
             Jsonb({**diff, MIGRATED_RECORD_KEY: source_record("audit_log", row)}),
             at(row.get("at"))))


def _without_native(row: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if key != PG_NATIVE_KEY}


def _pg_native(key: str, row: dict[str, Any]) -> dict[str, Any] | None:
    """The Postgres record a Local-shape ``row`` of ``key`` stands for, rebuilt from its passthrough; else None.

    Content always comes from the row itself, so whatever a later forget redacted there stays redacted."""
    overlay = row.get(PG_NATIVE_KEY)
    if not isinstance(overlay, dict):
        return None
    if key == "merge_log":  # the export takes a merge's time from its row, the rest from the report
        return dict(overlay)
    native = _without_native(row)
    if key == "deletion_log":  # Postgres keeps the erasure mode inside ``propagated``
        mode = native.pop("erasure_mode", None)
        native["propagated"] = {**(native.get("propagated") or {}), **({"erasure_mode": mode} if mode else {})}
    rebuilt = {**native, **overlay}
    if str(overlay.get("id")) != str(native.get("id")):  # re-keyed by a later erasure: its old id must not return
        rebuilt["id"] = native.get("id")
    return rebuilt


def _attach_pg_native(doc: dict[str, Any]) -> None:
    """Give the Local-shape rows read from a Postgres source the passthrough that rebuilds their record exactly.

    Only structural values (tenant UUID, row id, merge time) go in it, only where the row alone would not rebuild
    the record, and only when the rebuild is exact."""
    from mnemosyne.models import parse_dt

    def instant(value: Any) -> Any:
        return parse_dt(value) if isinstance(value, str) else value

    exported = doc.get("pg_records") or {}
    merge_times = {id(row): _merge_time(row, audit) for row, audit in zip(doc["merge_log"], _merge_audits(doc))}
    for key in ("audit_log", "deletion_log", "merge_log"):
        for row in doc[key]:
            source = exported.get(id(row))
            if source is None or (key == "merge_log" and instant(merge_times[id(row)]) == instant(source["merged_at"])):
                continue
            overlay = dict(source) if key == "merge_log" else {name: source.get(name) for name in ("tenant_id", "id")}
            if _pg_native(key, {**row, PG_NATIVE_KEY: overlay}) == source:
                row[PG_NATIVE_KEY] = overlay


def _inline_checkpoint(doc: dict[str, Any], checkpoint: dict[str, Any]) -> None:
    """Merge a learning checkpoint (a Local store of its own) into ``doc`` for a target that keeps no side store.

    Evidence both hold is kept once (a tombstone wins); learning records both hold differently are refused."""
    def evidence_key(row: dict[str, Any]) -> tuple[Any, ...]:
        return row.get("tenant_id"), row.get("branch") or "main", row.get("cid")

    index = {evidence_key(row): position for position, row in enumerate(doc["evidence"])}
    for row in checkpoint["evidence"]:
        position = index.get(evidence_key(row))
        if position is None:
            index[evidence_key(row)] = len(doc["evidence"])
            doc["evidence"].append(row)
        elif row.get("erased"):
            doc["evidence"][position] = row
    branches = {(row.get("tenant_id"), row["name"]) for row in doc["branches"]}
    doc["branches"] += [row for row in checkpoint["branches"] if (row.get("tenant_id"), row["name"]) not in branches]
    for key in LIST_KEYS:
        if key not in ("evidence", "branches"):
            doc[key] += checkpoint[key]
    for tenant, state in (checkpoint.get("learning_state") or {}).items():
        mine = doc.setdefault("learning_state", {}).setdefault(tenant, {})
        for table, records in state.items():
            held = mine.setdefault(table, {})
            for record_key, payload in records.items():
                if held.get(record_key, payload) != payload:
                    raise ValueError(f"The store and its learning checkpoint both hold learning record "
                                     f"{table}/{record_key} of tenant {tenant!r}, differently; load the checkpoint "
                                     "into the store first, then migrate")
                held[record_key] = payload


def _pg_is_empty(cur: Any) -> bool:
    cur.execute("SELECT NOT EXISTS (SELECT 1 FROM tenants) AND NOT EXISTS (SELECT 1 FROM audit_log) AS empty")
    return bool(cur.fetchone()["empty"])


# --- planning and applying ----------------------------------------------------------------------

def _erased(doc: dict[str, Any]) -> set[tuple[Any, Any]]:
    """(tenant, cid) of every evidence row the deletion log erased, derived evidence included."""
    erased: set[tuple[Any, Any]] = set()
    for row in doc["deletion_log"]:
        propagated = row.get("propagated") if isinstance(row.get("propagated"), dict) else {}
        for cid in (row.get("evidence_cid"), *(propagated.get("erased_derived_evidence") or [])):
            erased.add((row.get("tenant_id"), cid))
    return erased


def _drop_erased(doc: dict[str, Any]) -> int:
    """Drop live evidence the deletion log erased; tombstones are kept, blanked, as the replay blocklist.

    A forget can be scoped to one branch, and its tombstone marks that branch: a live copy on another
    branch was never erased and is kept. A deletion-logged cid with no tombstone anywhere is erased
    content that should not be live, so it is dropped wherever it appears.
    """
    erased = _erased(doc)
    tombstoned = {(row.get("tenant_id"), row.get("cid")) for row in doc["evidence"] if row.get("erased")}
    kept = []
    for row in doc["evidence"]:
        key = (row.get("tenant_id"), row.get("cid"))
        if row.get("erased"):
            kept.append({**row, "content": "", "embedding": None})
        elif key not in erased or key in tombstoned:
            kept.append(row)
    dropped = len(doc["evidence"]) - len(kept)
    doc["evidence"] = kept
    return dropped


# --- runtime side state: Local/SQLite keep one <store>.runtime.json; Postgres a row set per tenant -----

def _scrub_runtime(state: dict[str, Any], erased: set[tuple[Any, Any]]) -> int:
    """Run the forget path's profile erasure over ``state`` for every erased cid it cites; drop queue jobs and
    legacy learning records that cite one. Returns how many profile rows, jobs and records changed."""
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.runtime_state import user_model_from_payload, user_model_payload

    def cites(value: Any, cids: set[str]) -> bool:
        text = json.dumps(value, sort_keys=True, default=str)
        return any(cid in text for cid in cids)

    cids = {cid for _, cid in erased if isinstance(cid, str) and cid}
    changed = 0
    profile = state.get("user_model")
    text = json.dumps(profile, sort_keys=True, default=str) if isinstance(profile, dict) else ""
    cited = sorted(((tenant, cid) for tenant, cid in erased if cid in cids and cid in text), key=str)
    if cited:
        model = user_model_from_payload(profile)
        before = user_model_payload(model)
        for tenant, cid in cited:
            MemoryTools._erase_profile_model(model, None, tenant, cid)
        after = user_model_payload(model)
        if after != before:
            changed += sum(1 for key in _PROFILE_LISTS for row in before[key] if row not in after[key])
            state["user_model"] = after
    queue = state.get("queue")
    if isinstance(queue, dict) and isinstance(queue.get("jobs"), list):
        jobs = [job for job in queue["jobs"] if not cites(job, cids)]
        if len(jobs) != len(queue["jobs"]):
            changed += len(queue["jobs"]) - len(jobs)
            kept = {job.get("id") for job in jobs}
            state["queue"] = {**queue, "jobs": jobs, "order": [i for i in queue.get("order") or [] if i in kept]}
    learning = state.get("learning")
    if isinstance(learning, dict):
        for key in _LEGACY_LEARNING:
            if isinstance(learning.get(key), list):
                rows = [row for row in learning[key] if not cites(row, cids)]
                changed += len(learning[key]) - len(rows)
                learning[key] = rows
    return changed


def _scrub_legacy_learning(doc: dict[str, Any], erased: set[tuple[Any, Any]]) -> int:
    """Drop records of a pending legacy learning payload (native layout) that cite their tenant's erased evidence.

    The Postgres table rows merged into that payload (``doc["legacy_learning"]``, which the report counts as carried)
    lose the same records, so a scrubbed row is never also counted as carried."""
    dropped = 0
    for tenant, state in (doc.get("learning_state") or {}).items():
        pending = (state.get("policy") or {}).get("legacy_learning")
        pending = json.loads(pending) if isinstance(pending, str) else pending
        cids = {cid for owner, cid in erased if owner == tenant and isinstance(cid, str) and cid}
        if not isinstance(pending, dict) or not cids:
            continue

        def kept(rows: list[Any]) -> list[Any]:
            return [row for row in rows or [] if not any(cid in json.dumps(row, sort_keys=True, default=str) for cid in cids)]

        for key in _LEGACY_LEARNING:
            rows = kept(pending.get(key))
            dropped += len(pending.get(key) or []) - len(rows)
            if key in pending:
                pending[key] = rows
        state["policy"]["legacy_learning"] = pending
        tables = (doc.get("legacy_learning") or {}).get(tenant) or {}
        for key in tables:
            tables[key] = kept(tables[key])
    return dropped


def _runtime_split(state: dict[str, Any], tenants: list[str]) -> dict[str, dict[str, Any]]:
    """One Local runtime document as Postgres's per-tenant payloads (what PostgresRuntimeState(tenant) loads)."""
    owners = set(tenants)
    profile = state.get("user_model") if isinstance(state.get("user_model"), dict) else None
    for key in _PROFILE_LISTS:
        owners |= {row["tenant_id"] for row in (profile or {}).get(key, []) if _tenant(row.get("tenant_id"))}
    home = SYSTEM_TENANT  # what belongs to no known tenant: never a memory tenant's, which would expose it
    out: dict[str, dict[str, Any]] = {}
    if profile is not None:
        for tenant in sorted(owners | {home}):
            part = {key: [row for row in profile.get(key, []) if row.get("tenant_id") == tenant]
                    for key in _PROFILE_LISTS}
            if any(part.values()) or (tenant == home and profile.get("support_strategy_threshold", 2) != 2):
                part["support_strategy_threshold"] = profile.get("support_strategy_threshold", 2)
                out.setdefault(tenant, {})["user_model"] = part
    learning = state.get("learning") if isinstance(state.get("learning"), dict) else {}
    if "engine_tenants" in learning:  # a pointer: the records themselves are the store's learning state
        for tenant in learning["engine_tenants"]:
            out.setdefault(tenant, {})["learning"] = {"engine_tenants": [tenant]}
    else:
        for tenant in sorted({row.get("tenant_id") or home for key in _LEGACY_LEARNING
                              for row in learning.get(key) or []}):
            out.setdefault(tenant, {})["learning"] = {key: [row for row in learning.get(key) or []
                                                            if (row.get("tenant_id") or home) == tenant]
                                                      for key in _LEGACY_LEARNING}
    queue = state.get("queue") if isinstance(state.get("queue"), dict) else {}
    by_tenant: dict[str, list[dict[str, Any]]] = {}
    for job in queue.get("jobs") or []:
        owner = (job.get("payload") or {}).get("tenant_id")
        by_tenant.setdefault(owner if owner in owners else home, []).append(job)
    for tenant, jobs in by_tenant.items():
        ids = {job.get("id") for job in jobs}
        out.setdefault(tenant, {})["queue"] = {"order": [i for i in queue.get("order") or [] if i in ids], "jobs": jobs}
    metrics = state.get("metrics")
    if isinstance(metrics, dict) and any(metrics.values()):  # store-wide telemetry
        out.setdefault(home, {})["metrics"] = metrics
    if state.get("gate_cases"):  # the store-wide gate suite (queries and expected answers): system scope only
        out.setdefault(home, {})["gate_cases"] = state["gate_cases"]
    scoped = state.get("tenant_gate_cases")
    for tenant, cases in sorted((scoped if isinstance(scoped, dict) else {}).items()):  # a tenant's own suite: its scope
        joined = out.setdefault(tenant, {}).get("gate_cases") or []
        known = {case.get("id") for case in joined}
        out[tenant]["gate_cases"] = joined + [case for case in cases or [] if case.get("id") not in known]
    return out


def _runtime_join(by_tenant: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Postgres's per-tenant payloads as one Local runtime document."""
    from mnemosyne.runtime_state import _merge_metrics

    state: dict[str, Any] = {}
    for tenant, part in sorted(by_tenant.items()):
        profile = part.get("user_model")
        if isinstance(profile, dict):
            joined = state.setdefault("user_model", {**{key: [] for key in _PROFILE_LISTS},
                                                     "support_strategy_threshold": 2})
            for key in _PROFILE_LISTS:
                joined[key] += profile.get(key) or []
            joined["support_strategy_threshold"] = max(joined["support_strategy_threshold"],
                                                       profile.get("support_strategy_threshold", 2))
        learning = part.get("learning")
        if isinstance(learning, dict):
            joined = state.setdefault("learning", {"engine_tenants": []})
            if "engine_tenants" in learning and "engine_tenants" in joined:
                joined["engine_tenants"] = sorted(set(joined["engine_tenants"]) | set(learning["engine_tenants"]))
            elif "engine_tenants" not in learning:  # an unmigrated legacy payload: Local imports it on load
                joined.pop("engine_tenants", None)
                for key in _LEGACY_LEARNING:
                    joined[key] = joined.get(key, []) + [{"tenant_id": tenant, **row} for row in learning.get(key) or []]
        queue = part.get("queue")
        if isinstance(queue, dict):
            joined = state.setdefault("queue", {"order": [], "jobs": []})
            joined["order"] += queue.get("order") or []
            joined["jobs"] += queue.get("jobs") or []
        if isinstance(part.get("metrics"), dict):  # counters add up, samples append
            state["metrics"] = _merge_metrics({}, part["metrics"], state["metrics"]) if "metrics" in state \
                else part["metrics"]
        if isinstance(part.get("gate_cases"), list):
            joined = state.setdefault("gate_cases", [])
            known = {case.get("id") for case in joined}
            joined += [case for case in part["gate_cases"] if case.get("id") not in known]
    return state


def _write_runtime(path: Path, state: dict[str, Any]) -> None:
    from mnemosyne.storage import _atomic_write_bytes

    _atomic_write_bytes(path, json.dumps(state, indent=2, sort_keys=True).encode("utf-8"))  # RuntimeState's format
    path.chmod(0o600)


def _sidecars(backend: str, store: Path) -> dict[str, Path]:
    data_paths(backend, store)  # refuses an object store or skill library configured outside the store
    inside = store if backend == "sqlite" else store.parent
    return {"runtime_state": store.parent / f"{store.name}.runtime.json", "objects": store.parent / "objects",
            **{name: inside / name for name in _SIDE_NAMES}}


def _is_empty(path: Path) -> bool:
    return not path.exists() or (path.is_dir() and not any(path.iterdir()))


def _copy_tree(source: Path, target: Path) -> None:
    for file in _files(source):
        copy = target / file.relative_to(source) if source.is_dir() else target
        copy.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if _is_sqlite(file):
            sqlite_online_backup(file, copy)
        else:
            shutil.copyfile(file, copy)
            copy.chmod(0o600)


def _counts(doc: dict[str, Any]) -> dict[str, int]:
    counts = {key: len(doc.get(key) or []) for key in LIST_KEYS}
    counts["learning_records"] = sum(len(rows) for state in (doc.get("learning_state") or {}).values()
                                     for rows in state.values())
    return counts


def _redact(dsn: str) -> str:
    """A DSN for reports: the password never leaves the process."""
    return re.sub(r"(password\s*=\s*)\S+", r"\1***", re.sub(r"(://[^:/@]*:)[^@]*@", r"\1***@", dsn))


def migrate_store(source: str, target: str, *, apply: bool = False) -> dict[str, Any]:
    """Plan (default) or perform a copy of the store at ``source`` into an empty ``target``."""
    (src_backend, src), (dst_backend, dst) = parse_location(source), parse_location(target)
    if src == dst:
        raise ValueError("Source and target are the same store")
    if src_backend != "postgres" and not src.exists():
        raise ValueError(f"No {src_backend} store at {src}")
    if dst_backend == "postgres":
        with _pg_connect(dst) as conn, conn.cursor() as cur:
            missing = _pg_schema_missing(cur)
            if missing:
                raise ValueError(f"Target database lacks the Mnemosyne schema ({', '.join(missing)}); "
                                 "apply sql/schema.sql first")
            if not _pg_is_empty(cur):
                raise ValueError(f"Target {_redact(dst)} is not empty; migrate only into a new store")
    elif not _is_empty(dst) or (dst_backend == "local" and dst.is_dir()):
        raise ValueError(f"Target {dst} is not empty; migrate only into a new store")
    src_side = _sidecars(src_backend, src) if src_backend != "postgres" else {}
    dst_side = _sidecars(dst_backend, dst) if dst_backend != "postgres" else {}
    # Runtime state goes through the document (scrubbed, and per tenant on Postgres), not as a file copy.
    src_runtime, dst_runtime = src_side.pop("runtime_state", None), dst_side.pop("runtime_state", None)
    present = {name: path for name, path in src_side.items() if path.exists()}
    sides = {name: (path, dst_side[name]) for name, path in present.items()
             if dst_side and path.resolve() != dst_side[name].resolve()}
    # RuntimeState's learning checkpoint: the file beside its runtime state, named by the learning pointer.
    src_ckpt, dst_ckpt = (None if path is None else path.with_suffix(path.suffix + ".learning.json")
                          for path in (src_runtime, dst_runtime))
    taken = [str(dst_path) for _, dst_path in sides.values() if not _is_empty(dst_path)]
    taken += [str(path) for path in (dst_runtime, dst_ckpt) if path is not None and not _is_empty(path)]
    if taken:  # per-store: a stale runtime state or checkpoint would be adopted as the target's
        raise ValueError(f"Target side files already exist: {', '.join(taken)}")

    readers = {"local": _read_local, "sqlite": _read_sqlite, "postgres": _read_postgres}
    doc = readers[src_backend](src)
    if src_runtime is not None and src_runtime.exists():
        doc["runtime"] = json.loads(src_runtime.read_text(encoding="utf-8"))  # published by atomic replace
    pointer = (doc.get("runtime") or {}).get("learning")
    checkpoint, checkpoint_state = None, None
    if isinstance(pointer, dict) and "engine_tenants" in pointer and pointer.get("engine_path") is not None:
        if pointer["engine_path"] != src_ckpt.name:
            raise ValueError("The runtime state's learning checkpoint must be adjacent to it; it names "
                             f"{pointer['engine_path']!r}")
        if not src_ckpt.is_file():
            checkpoint_state = "missing"  # the target fails soft on it, as the source does
        elif dst_backend == "postgres":
            _inline_checkpoint(doc, _read_local(src_ckpt))  # before erasure: its deletion log covers its rows too
            pointer.pop("engine_path")
            checkpoint_state = "merged"
        else:
            checkpoint, checkpoint_state = _read_local(src_ckpt), "copied"
        if dst_ckpt is not None and "engine_path" in pointer:
            pointer["engine_path"] = dst_ckpt.name  # RuntimeState accepts only its own adjacent name
    erased = _drop_erased(doc) + (_drop_erased(checkpoint) if checkpoint is not None else 0)
    tenants = _tenants(doc)
    # As forget does: state built on evidence still live on another branch (a branch-scoped forget) is kept.
    gone = _erased(doc) - {(row.get("tenant_id"), row.get("cid")) for row in doc["evidence"] if not row.get("erased")}
    scrubbed = sum(_scrub_runtime(state, gone)
                   for state in ([doc["runtime"]] if "runtime" in doc else []) + list(doc.get("runtime_by_tenant", {}).values()))
    legacy_scrubbed = _scrub_legacy_learning(doc, gone)
    scoped_gate_cases: dict[str, list[dict[str, Any]]] = {}
    if dst_backend == "postgres" and "runtime" in doc:
        doc["runtime_by_tenant"] = _runtime_split(doc.pop("runtime"), tenants)
    elif dst_backend != "postgres" and doc.get("runtime_by_tenant"):
        by_tenant = doc.pop("runtime_by_tenant")
        # Local keeps one store-wide gate suite: a tenant's own cases join it only when no other tenant would see them;
        # otherwise they keep to the tenant's scope, which only a runtime bound to that tenant reads.
        if len((set(tenants) | set(by_tenant)) - {SYSTEM_TENANT}) > 1:
            scoped_gate_cases = {tenant: cases for tenant, part in sorted(by_tenant.items())
                                 if tenant != SYSTEM_TENANT and (cases := part.pop("gate_cases", None))}
        doc["runtime"] = _runtime_join(by_tenant)
        if scoped_gate_cases:
            doc["runtime"]["tenant_gate_cases"] = scoped_gate_cases
    runtime = doc.get("runtime") or doc.get("runtime_by_tenant")
    if dst_backend != "postgres":
        _attach_pg_native(doc)
    not_carried: dict[str, Any] = {}
    if dst_backend != "sqlite":
        not_carried["branch_copy_ids"] = len(doc.get("branch_copies") or [])
        not_carried["profile_owner_bindings"] = len(doc.get("profile_owners") or {})
    # Legacy learning rows of a tenant no runtime would import them under: skipped, never guessed.
    not_carried["legacy_learning_rows_without_a_tenant"] = doc.get("legacy_learning_unresolved", 0)
    if checkpoint_state == "missing":
        not_carried["learning_checkpoint"] = f"{src_ckpt.name} is named by the runtime state but missing"
    if dst_backend != "local":
        not_carried["tenantless_branches"] = sum(1 for row in doc["branches"]
                                                 if not _tenant(row.get("tenant_id")) and row["name"] != "main")
        if not tenants:
            not_carried["rows_without_a_tenant"] = sum(_counts(doc).values())
        from mnemosyne.policy import OperatingPolicy

        if doc.get("policy") not in (None, OperatingPolicy().to_dict()):
            not_carried["policy"] = f"{dst_backend} takes its operating policy from configuration, not the store"
    if dst_backend == "postgres":
        blocked = _pg_blockers(doc)
        if blocked:
            raise ValueError(f"PostgreSQL keys these rows by a UUID unique across branches; rows with another id or "
                             f"one id on several branches cannot move as stored: {blocked}")
        not_carried["side_files"] = sorted(present)  # objects and skills stay file-based
        not_carried["user_ids_resolved_from_evidence"] = _pg_lost_owners(doc)
    location = {"local": str, "sqlite": str, "postgres": _redact}
    report: dict[str, Any] = {
        "from": {"backend": src_backend, "store": location[src_backend](src)},
        "to": {"backend": dst_backend, "store": location[dst_backend](dst)},
        "tenants": tenants, "rows": _counts(doc), "erased_evidence_skipped": erased,
        "side_files": sorted(sides), "not_carried": {k: v for k, v in not_carried.items() if v},
        "applied": False,
    }
    if runtime:
        report["runtime_state"] = {"tenants": sorted(runtime) if "runtime_by_tenant" in doc else None,
                                   "sections": sorted({key for part in (doc["runtime_by_tenant"].values()
                                                                         if "runtime_by_tenant" in doc else [runtime])
                                                       for key in part}),
                                   "erased_rows_scrubbed": scrubbed}
        if checkpoint_state:
            report["runtime_state"]["learning_checkpoint"] = checkpoint_state
        if scoped_gate_cases:
            report["runtime_state"]["tenant_gate_cases"] = {tenant: len(cases) for tenant, cases in scoped_gate_cases.items()}
    carried = {tenant: sum(len(rows) for rows in payload.values())
               for tenant, payload in (doc.get("legacy_learning") or {}).items()}
    if any(carried.values()) or legacy_scrubbed:
        report["legacy_learning_table_rows"] = {"carried": carried, "erased_rows_scrubbed": legacy_scrubbed}
    if not apply:
        report["next"] = "Stop every client of the source store, then re-run with --apply"
        return report

    def check(written: dict[str, Any]) -> None:
        expected, found = (({k: v for k, v in counts.items() if k != "branches"})
                           for counts in (report["rows"], _counts(written)))
        if tenants and found != expected:
            raise RuntimeError(f"Migrated store does not match the plan: {found} != {expected}")
        if dst_backend == "postgres" and written["runtime_by_tenant"] != json.loads(json.dumps(
                doc.get("runtime_by_tenant") or {})):
            raise RuntimeError("Migrated runtime state does not read back as written")

    if dst_backend == "postgres":
        with _pg_connect(dst) as conn, conn.cursor() as cur:  # one transaction: written and verified, or nothing
            if not _pg_is_empty(cur):
                raise ValueError(f"Target {_redact(dst)} is not empty; migrate only into a new store")
            _write_postgres_cursor(cur, doc)
            check(_read_postgres_cursor(cur))
        report["applied"] = True
        report["next"] = "Point clients at --backend postgres with the target DSN"
        return report

    # A SQLite store is built beside its final path and renamed into place, skill library included.
    staging = dst.parent / f".{dst.name}.migrating-{os.getpid()}" if dst_backend == "sqlite" else None
    created: list[Path] = [staging] if staging else []
    try:
        dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if staging:
            staging.mkdir(mode=0o700)
        for name, (src_path, dst_path) in sides.items():
            if staging and name in _SIDE_NAMES:
                dst_path = staging / name
            created.append(dst_path)
            _copy_tree(src_path, dst_path)
        created.append(dst)
        if checkpoint is not None:
            created.append(dst_ckpt)
            _write_local(dst_ckpt, checkpoint)
        if runtime:
            created.append(dst_runtime)
            _write_runtime(dst_runtime, runtime)
        if staging:
            _write_sqlite(staging, doc)
            if dst.exists():
                dst.rmdir()
            staging.rename(dst)
        else:
            _write_local(dst, doc)
        check(_read_local(dst) if dst_backend == "local" else _read_sqlite(dst))
    except BaseException:
        for path in reversed(created):  # nothing here existed before: the target had to be empty
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        raise
    report["applied"] = True
    report["next"] = f"Point clients at --backend {dst_backend} --store {dst}"
    return report

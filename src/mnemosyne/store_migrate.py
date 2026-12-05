"""Copy a whole memory store into another backend, row by row (``mneme store migrate``).

Rows are copied as stored, never replayed through the write API: transaction and valid times,
trust tiers, provenance, access policies and the audit log (order and bytes, so an exported audit
chain still verifies) come across unchanged. The interchange is the Local store document: every
collection the Local JSON store persists, plus SQLite's branch-copy ids. Evidence whose cid the
deletion log records as erased is carried only as its tombstone, so a migration never brings back
forgotten content. A store's side files (runtime state, object store, skill library) are copied too.

Not copied, because the target rebuilds them: SQLite's lexical index, per-segment vectors,
item vectors of assertions/observations/preferences, caches and change counters. Intention firing
receipts are rebuilt from the audit log's ``fire_intention`` rows. A Local store cannot hold SQLite's
branch-copy ids or shared-profile owner bindings; the plan counts them under ``not_carried``.
Postgres is not supported yet.
"""

from __future__ import annotations

import json
import os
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
_UNFINISHED_JOBS = ("queued", "running", "retry")


def parse_location(text: str) -> tuple[str, Any]:
    """``local:PATH``, ``sqlite:DIR`` or a ``postgresql://`` DSN; a bare ``*.json`` path is Local."""
    if text.startswith(("postgres://", "postgresql://")):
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


def _merge_owners(doc: dict[str, Any], home: str) -> list[str]:
    """The tenant each merge record belongs to: the one whose ``merge`` audit row names its branch."""
    audits = [row for row in doc["audit_log"] if row.get("op") == "merge" and _tenant(row.get("tenant_id"))]
    owners = []
    for record in doc["merge_log"]:
        match = next((row for row in audits if row.get("target_id") == record.get("from_branch")), None)
        if match is not None:
            audits.remove(match)
        owners.append(match["tenant_id"] if match is not None else home)
    return owners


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


# --- planning and applying ----------------------------------------------------------------------

def _drop_erased(doc: dict[str, Any]) -> int:
    """Drop live evidence the deletion log erased; tombstones are kept, blanked, as the replay blocklist.

    A forget can be scoped to one branch, and its tombstone marks that branch: a live copy on another
    branch was never erased and is kept. A deletion-logged cid with no tombstone anywhere is erased
    content that should not be live, so it is dropped wherever it appears.
    """
    erased: set[tuple[Any, Any]] = set()
    for row in doc["deletion_log"]:
        propagated = row.get("propagated") if isinstance(row.get("propagated"), dict) else {}
        for cid in (row.get("evidence_cid"), *(propagated.get("erased_derived_evidence") or [])):
            erased.add((row.get("tenant_id"), cid))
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


def migrate_store(source: str, target: str, *, apply: bool = False) -> dict[str, Any]:
    """Plan (default) or perform a copy of the store at ``source`` into an empty ``target``."""
    (src_backend, src), (dst_backend, dst) = parse_location(source), parse_location(target)
    if "postgres" in (src_backend, dst_backend):
        raise ValueError("Postgres stores cannot be migrated yet; use Local or SQLite on both sides")
    if src == dst:
        raise ValueError("Source and target are the same store")
    if not src.exists():
        raise ValueError(f"No {src_backend} store at {src}")
    if not _is_empty(dst) or (dst_backend == "local" and dst.is_dir()):
        raise ValueError(f"Target {dst} is not empty; migrate only into a new store")
    src_side, dst_side = _sidecars(src_backend, src), _sidecars(dst_backend, dst)
    sides = {name: (path, dst_side[name]) for name, path in src_side.items()
             if path.exists() and path.resolve() != dst_side[name].resolve()}
    taken = [str(dst_path) for _, dst_path in sides.values() if not _is_empty(dst_path)]
    if "runtime_state" not in sides and not _is_empty(dst_side["runtime_state"]):
        taken.append(str(dst_side["runtime_state"]))  # per-store: a stale one would be adopted as the target's
    if taken:
        raise ValueError(f"Target side files already exist: {', '.join(taken)}")

    doc = _read_local(src) if src_backend == "local" else _read_sqlite(src)
    erased = _drop_erased(doc)
    tenants = _tenants(doc)
    not_carried: dict[str, Any] = {}
    if dst_backend == "local":
        not_carried["branch_copy_ids"] = len(doc.get("branch_copies") or [])
        not_carried["profile_owner_bindings"] = len(doc.get("profile_owners") or {})
    if dst_backend == "sqlite":
        not_carried["tenantless_branches"] = sum(1 for row in doc["branches"]
                                                 if not _tenant(row.get("tenant_id")) and row["name"] != "main")
        if not tenants:
            not_carried["rows_without_a_tenant"] = sum(_counts(doc).values())
        from mnemosyne.policy import OperatingPolicy

        if doc.get("policy") not in (None, OperatingPolicy().to_dict()):
            not_carried["policy"] = "SQLite takes its operating policy from configuration, not the store"
    report: dict[str, Any] = {
        "from": {"backend": src_backend, "store": str(src)}, "to": {"backend": dst_backend, "store": str(dst)},
        "tenants": tenants, "rows": _counts(doc), "erased_evidence_skipped": erased,
        "side_files": sorted(sides), "not_carried": {k: v for k, v in not_carried.items() if v},
        "applied": False,
    }
    if not apply:
        report["next"] = "Stop every client of the source store, then re-run with --apply"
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
        if staging:
            _write_sqlite(staging, doc)
            if dst.exists():
                dst.rmdir()
            staging.rename(dst)
        else:
            _write_local(dst, doc)
        written = _read_local(dst) if dst_backend == "local" else _read_sqlite(dst)
        expected, found = (({k: v for k, v in counts.items() if k != "branches"})
                           for counts in (report["rows"], _counts(written)))
        if tenants and found != expected:
            raise RuntimeError(f"Migrated store does not match the plan: {found} != {expected}")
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

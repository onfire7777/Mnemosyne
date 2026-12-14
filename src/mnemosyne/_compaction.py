"""Bounded SQLite maintenance. Preview and apply traverse the same candidates."""

from __future__ import annotations

import gzip
import json
import os
import re
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import file_digest, sha256
from pathlib import Path
from typing import Any

_CORE = ("evidence", "assertions", "relations", "observations", "knowledge_pages", "mental_models", "preferences")
# These receipts are authorization, undo or replay state, even after the age cutoff.
_PROTECTED = re.compile(
    r"eras|forget|delet|shred|retention|blocked|quarantine|break_glass|defect|rollback|privacy|"
    r"revok|retier|trust|retire|intention|working|learning|access_policy", re.I,
)


def _is_sqlite_file(path: Path) -> bool:
    from mnemosyne.backup import _is_sqlite

    try:
        return path.is_file() and _is_sqlite(path)
    except OSError:
        return False


def _sizes(path):
    result = {}
    for name, suffix in (("db", ""), ("wal", "-wal"), ("shm", "-shm")):
        try:
            result[name + "_bytes"] = os.stat(str(path) + suffix).st_size
        except FileNotFoundError:
            result[name + "_bytes"] = 0
    return {**result, "total_bytes": sum(result.values())}


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


@contextmanager
def _maintenance(path, dry, backup, vacuum, stamp, *, cache=False):
    """Lock before copying. An error before commit rolls back DDL, data and new audit files."""
    from mnemosyne.backup import backup_tenant_file, sqlite_online_backup
    from mnemosyne.sqlite_schema import check_schema_version

    if not _is_sqlite_file(path):
        raise ValueError(f"target is not a valid SQLite database: {path}")
    now = datetime.now(UTC)
    stamp = stamp or now.strftime("%Y%m%dT%H%M%S%fZ")
    if not re.fullmatch(r"[\w.-]+", stamp):
        raise ValueError("invalid maintenance timestamp")
    report = {"path": str(path), "dry_run": dry, "before": _sizes(path)}
    uri = path.resolve().as_uri() + ("?mode=ro" if dry else "?mode=rw")
    with closing(sqlite3.connect(uri, uri=True, timeout=30.0)) as conn, ExitStack() as rollback:
        conn.row_factory = sqlite3.Row
        with conn:
            if not dry:
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA secure_delete=ON")
            conn.execute("BEGIN" if dry else "BEGIN IMMEDIATE")
            if cache:
                if not _columns(conn, "http_embedding_cache"):
                    report["skipped"] = "missing http_embedding_cache table"
            elif not {"tenant_id", "branch", "cid", "erased", "source_type", "content", "metadata"} <= _columns(conn, "evidence"):
                report["skipped"] = "not a Mnemosyne tenant store"
            else:
                check_schema_version(conn)
            if "skipped" in report:
                yield None, report, now, stamp, rollback
                return
            if not dry:
                copy = None
                if backup and cache:
                    copy = path.with_name(f"{path.name}.bak-{stamp}")
                    sqlite_online_backup(path, copy)
                elif backup:
                    copy = backup_tenant_file(path, stamp)
                report["backup_path"] = str(copy) if copy else None
            yield conn, report, now, stamp, rollback
            if dry:
                return
            check = conn.execute("PRAGMA quick_check").fetchone()[0]
            if check != "ok":
                raise RuntimeError(f"SQLite quick_check failed before commit: {check}")
            report["quick_check"] = check
        rollback.pop_all()
        # SQLite forbids VACUUM in a transaction. Never remove a committed archive on a space error.
        if vacuum:
            try:
                conn.execute("VACUUM")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error as exc:
                raise RuntimeError(f"Data compaction committed, file cleanup failed for {path}: {exc}") from exc
    report["after"] = _sizes(path)
    report["reclaimed_bytes"] = report["before"]["total_bytes"] - report["after"]["total_bytes"]


def _pages(conn, table, fields, where="1", key="rowid"):
    """Do not edit the rows of an active SQLite cursor. Read one stable key range at a time."""
    after, args = "", ()
    while batch := conn.execute(
        f"SELECT {key}, {fields} FROM {table} WHERE {where}{after} ORDER BY {key} LIMIT 64", args,
    ).fetchall():
        after, args = f" AND {key} > ?", (batch[-1][0],)
        yield batch


def _object(raw):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _archive_file(path, rollback):
    out = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")
    rollback.callback(path.unlink, missing_ok=True)
    return out


def _audit(conn, path, now, stamp, rollback, archive_dir, dry, days, limit):
    from mnemosyne.models import optional_dt

    cutoff = now - timedelta(days=days) if days >= 0 else None
    stats = {"pruned_rows": 0, "deduped_rows": 0, "compacted_rows": 0, "saved_bytes": 0}
    genesis = chain = sha256(f"mnemosyne-audit-archive:{path.name}:{stamp}".encode()).hexdigest()
    stream = first = None
    count = total = 0
    # Keep the dedup index out of the Python heap, including in read-only previews.
    conn.execute("CREATE TEMP TABLE kept_relations (digest BLOB PRIMARY KEY) WITHOUT ROWID")
    with ExitStack() as handles:
        for page in _pages(conn, "audit_log", "tenant_id, record", key="seq"):
            deletes, updates = [], []
            for seq, tenant, record in page:
                obj = _object(record)
                if not obj or not isinstance(op := obj.get("op"), str) or _PROTECTED.search(op):
                    continue
                diff = obj.get("diff")
                if (obj.get("source") in ("experience", "working_memory") or
                    isinstance(diff, dict) and (diff.get("source_payload_erased") or diff.get("idempotency_key"))):
                    continue
                action = None
                if cutoff and (at := optional_dt(obj.get("at"))) and at < cutoff:
                    action = "pruned"
                elif op == "add_relation":
                    # Ignore only receipt identity and time. Distinct actors and labels are distinct events.
                    body = {k: v for k, v in obj.items() if k not in ("at", "id")}
                    key = sha256(json.dumps([tenant, body], sort_keys=True).encode()).digest()
                    if not conn.execute("INSERT OR IGNORE INTO kept_relations VALUES (?)", (key,)).rowcount:
                        action = "deduped"
                raw = record.encode()
                if action is None and (len(raw) <= limit or isinstance(diff, dict) and diff.get("_compacted")):
                    continue
                digest = sha256(raw).hexdigest() if action is None or archive_dir else None
                saved = len(raw)
                if action:
                    deletes.append((seq,))
                else:
                    obj["diff"] = {"_compacted": True, "original_bytes": len(raw), "original_sha256": digest,
                                   "diff_keys": sorted(diff) if isinstance(diff, dict) else [], "archived": bool(archive_dir)}
                    slim = json.dumps(obj, sort_keys=True)
                    saved -= len(slim.encode())
                    if saved <= 0:
                        continue
                    updates.append((slim, seq))
                    action = "compacted"
                stats[action + "_rows"] += 1
                stats["saved_bytes"] += saved
                if archive_dir is None or dry:
                    continue
                if stream is None:
                    root = Path(archive_dir)
                    root.mkdir(mode=0o700, parents=True, exist_ok=True)
                    name = f"{path.stem}-audit-{stamp}"
                    archive = root / f"{name}.jsonl.gz"
                    manifest = root / f"{name}.manifest.json"
                    file = handles.enter_context(_archive_file(archive, rollback))
                    stream = handles.enter_context(gzip.GzipFile(fileobj=file, mode="wb", compresslevel=1))
                    first = seq
                last = seq
                previous = chain
                chain = sha256(f"{previous}:{seq}:{digest}".encode()).hexdigest()
                line = dict(seq=seq, tenant_id=str(tenant), action=action, record_sha256=digest, record=record,
                            prev_chain_sha256=previous, chain_sha256=chain)
                stream.write((json.dumps(line, sort_keys=True) + "\n").encode())
                count += 1
                total += len(raw)
            if not dry:
                conn.executemany("DELETE FROM audit_log WHERE seq=?", deletes)
                conn.executemany("UPDATE audit_log SET record=? WHERE seq=?", updates)
    if stream is None:
        return stats, None
    with archive.open("rb") as handle:
        checksum = file_digest(handle, "sha256").hexdigest()
    info = dict(archived_rows=count, head_chain_sha256=chain)
    data = dict(info, version=1, db_name=path.name, created_at=now.isoformat(), archive_file=archive.name,
                archive_file_sha256=checksum, archived_raw_bytes=total, first_seq=first, last_seq=last, genesis_sha256=genesis)
    with _archive_file(manifest, rollback) as handle:
        handle.write((json.dumps(data, indent=2, sort_keys=True) + "\n").encode())
    return stats, dict(info, archive_path=str(archive), manifest_path=str(manifest))


def _pack_page(doc, existing):
    from mnemosyne._measurements import finite_vector
    from mnemosyne.sqlite_schema import pack_embedding, unpack_embedding
    from mnemosyne.text import plain_float_snapshot

    values = doc.get("embedding")
    if not isinstance(values, list) or not values:
        return None
    try:
        if not finite_vector(values):
            return None
        if plain_float_snapshot(values) is None and not all(type(x) in (float, int) for x in values):
            return None
        if existing is not None and unpack_embedding(existing) != values:
            return None
        blob = existing or pack_embedding(values)
    except (TypeError, ValueError, OverflowError, AttributeError):
        return None
    del doc["embedding"]
    return (blob,)


def _tool_metadata(doc, content):
    from mnemosyne.experience.signals import _compact_tool_observation, _raw_tool_output

    event = doc.get("tool_observation")
    if not isinstance(event, dict) or "output_span" in event or not (raw := _raw_tool_output(event)) or raw not in content:
        return None
    event = doc["tool_observation"] = _compact_tool_observation(event, content)
    encoded = raw.encode()
    event["output_sha256"] = sha256(encoded).hexdigest()
    event["output_bytes"] = len(encoded)
    return ()


def _episode(doc, tenant, conn):
    from mnemosyne.experience.signals import _compact_episode_tool_event, _raw_tool_output

    events = doc.get("tool_events")
    cids = doc.get("source_cids")
    if not isinstance(events, list) or not isinstance(cids, list) or doc.get("tenant_id") != tenant:
        return None
    changed = False
    linked = {cid for cid in cids if isinstance(cid, str)}
    for i, event in enumerate(events):
        if not isinstance(event, dict) or not isinstance(cid := event.get("source_cid"), str) or cid not in linked:
            continue
        raw = _raw_tool_output(event)
        if not raw or len(raw) <= 512 or "output_sha256" in event:
            continue
        row = conn.execute(
            "SELECT content, metadata FROM evidence WHERE tenant_id=? AND branch='main' AND cid=? AND user_id=? "
            "AND session_id IS ? AND actor='tool' AND source_type='learning_tool_result' AND erased=0 AND retired_at IS NULL",
            (tenant, cid, doc.get("user_id"), doc.get("session_id")),
        ).fetchone()
        if row:
            from mnemosyne.experience.signals import retained_output

            if raw == retained_output(row[0], _object(row[1])):
                events[i] = _compact_episode_tool_event(event, cid)
                changed = True
    return () if changed else None


def _rewrite(conn, dry, table, fields, where, edit, assignments):
    total = saved = 0
    for batch in _pages(conn, table, fields, where):
        pending = []
        for key, raw, *rest in batch:
            doc = _object(raw)
            if not doc or (extra := edit(doc, *rest)) is None:
                continue
            encoded = json.dumps(doc, sort_keys=True, separators=(",", ":"))
            delta = len(raw.encode()) - len(encoded.encode())
            if extra and rest[0] is None:
                delta -= len(extra[0])
            if not extra and delta <= 0:
                continue
            saved += max(0, delta)
            total += 1
            pending.append((encoded, *extra, key))
        if pending and not dry:
            conn.executemany(f"UPDATE {table} SET {assignments} WHERE rowid=?", pending)
    count = "migrated_rows" if table == "knowledge_pages" else "compacted_rows"
    return {count: total, "saved_bytes": saved}


def _previews(stats, wal):
    names = {"pruned_rows": "rows_to_prune", "deduped_rows": "rows_to_dedup", "compacted_rows": "rows_to_compact",
             "saved_bytes": "estimated_saved_bytes", "migrated_rows": "rows_to_migrate", "deleted_rows": "expired_rows_to_delete"}
    return {key: {names.get(k, k): v for k, v in values.items() if k not in ("triggers_upgraded", "rows_after")}
            for key, values in stats.items()} | {"wal_bytes_to_checkpoint": wal}


def compact_local_store(
    db_path: Path,
    *,
    dry_run: bool = False,
    backup: bool = True,
    archive_dir: Path | None = None,
    keep_recent_audit_days: int = 7,
    max_audit_record_bytes: int = 16384,
    compact_fts: bool = True,
    compact_tool_metadata: bool = True,
    compact_learning: bool = True,
    compact_knowledge_page_embeddings: bool = True,
    compact_source_changes: bool = True,
    expire_working: bool = True,
    vacuum: bool = True,
    stamp: str | None = None,
) -> dict[str, Any]:
    """Compact one tenant file, checking row counts and SQLite integrity before committing."""
    from mnemosyne.models import OPERATIONAL_SOURCE_TYPES_SQL
    from mnemosyne.sqlite_engine import SqliteEngine, _DUE_WORKING
    from mnemosyne.sqlite_schema import refresh_evidence_fts

    path = Path(db_path)
    with _maintenance(path, dry_run, backup, vacuum, stamp) as (conn, report, now, stamp, rollback):
        if conn is None:
            report["after"] = report["before"]
            return report
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        def count(table, predicate="1", args=()):
            return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {predicate}", args).fetchone()[0]

        def core():
            return {table: count(table) for table in _CORE if table in tables}

        before = core()
        stats = {"audit_log": {"pruned_rows": 0, "deduped_rows": 0, "compacted_rows": 0, "saved_bytes": 0},
                 "evidence_fts": {"rows_before": 0, "rows_after": 0, "triggers_upgraded": False},
                 "evidence_tool_metadata": {"compacted_rows": 0, "saved_bytes": 0},
                 "learning_episodes": {"compacted_rows": 0, "saved_bytes": 0},
                 "knowledge_pages_embeddings": {"migrated_rows": 0, "saved_bytes": 0},
                 "working_memory": {"deleted_rows": 0},
                 "memory_source_changes": {"rows_before": 0, "rows_after": 0, "pruned_rows": 0}}
        archive = None
        if compact_source_changes and {"memory_source_changes", "memory_source_revisions"} <= tables:
            changes = stats["memory_source_changes"]
            changes["rows_before"] = count("memory_source_changes")
            # Holes inside the most recent window force every incremental reader into a full scan.
            for tenant, revision in conn.execute("SELECT tenant_id, revision FROM memory_source_revisions"):
                cutoff = revision - SqliteEngine.SOURCE_CHANGE_WINDOW
                if cutoff <= 0:
                    continue
                where = "tenant_id=? AND revision<=?"
                if dry_run:
                    removed = count("memory_source_changes", where, (tenant, cutoff))
                else:
                    removed = conn.execute(f"DELETE FROM memory_source_changes WHERE {where}", (tenant, cutoff)).rowcount
                changes["pruned_rows"] += removed
            changes["rows_after"] = changes["rows_before"] - changes["pruned_rows"]
        if compact_fts:
            fts = stats["evidence_fts"]
            if "evidence_fts" in tables:
                fts["rows_before"] = count("evidence_fts")
            if dry_run:
                fts["operational_rows_to_remove"] = count(
                    "evidence_fts f JOIN evidence e ON e.rowid=f.rowid",
                    f"e.source_type IN {OPERATIONAL_SOURCE_TYPES_SQL}",
                ) if "evidence_fts" in tables else 0
            else:
                refresh_evidence_fts(conn, force=True, anchors="temporal_anchors" in _columns(conn, "evidence"))
                conn.execute("INSERT INTO evidence_fts(evidence_fts) VALUES('optimize')")
                conn.execute("INSERT INTO evidence_fts(evidence_fts) VALUES('integrity-check')")
                fts.update(triggers_upgraded=True, rows_after=count("evidence_fts"))
        if compact_tool_metadata:
            stats["evidence_tool_metadata"] = _rewrite(
                conn, dry_run, "evidence", "metadata, content", "source_type='learning_tool_result' AND erased=0",
                _tool_metadata, "metadata=?",
            )
        if compact_learning and "learning_episodes" in tables:
            stats["learning_episodes"] = _rewrite(
                conn, dry_run, "learning_episodes", "payload, tenant_id", "1",
                lambda doc, tenant: _episode(doc, tenant, conn), "payload=?",
            )
        if compact_knowledge_page_embeddings and "knowledge_pages" in tables:
            columns = _columns(conn, "knowledge_pages")
            field = "embedding" if "embedding" in columns else "NULL"
            if not dry_run and field == "NULL":
                conn.execute("ALTER TABLE knowledge_pages ADD COLUMN embedding BLOB")
            if "maintenance" in columns:
                stats["knowledge_pages_embeddings"] = _rewrite(
                    conn, dry_run, "knowledge_pages", f"maintenance, {field}", "instr(maintenance, 'embedding')",
                    _pack_page, "maintenance=?, embedding=?",
                )
        if "audit_log" in tables:
            stats["audit_log"], archive = _audit(conn, path, now, stamp, rollback, archive_dir, dry_run,
                                                 int(keep_recent_audit_days), int(max_audit_record_bytes))
        if expire_working and "working_memory" in tables:
            where = f"status='expired' OR ({_DUE_WORKING})"
            args = (now.isoformat(),)
            if dry_run:
                deleted = count("working_memory", where, args)
            else:
                engine = SqliteEngine(path.parent)
                for tenant, in conn.execute(f"SELECT DISTINCT tenant_id FROM working_memory WHERE {_DUE_WORKING}", args):
                    rows = conn.execute(f"SELECT * FROM working_memory WHERE tenant_id=? AND {_DUE_WORKING}", (tenant, *args))
                    engine._expire_working_rows(conn, tenant, now, rows, purging=True)
                deleted = conn.execute(f"DELETE FROM working_memory WHERE {where}", args).rowcount
            stats["working_memory"]["deleted_rows"] = deleted
        if dry_run:
            estimates = _previews(stats, report["before"]["wal_bytes"] if vacuum else 0)
            # Payload shrinkage cannot guarantee physical space recovery (SQLite pages and WAL).
            report.update(core_row_counts=before, estimates=estimates, estimated_reclaim_bytes_lower_bound=0,
                          estimated_payload_bytes_removed=sum(item.get("saved_bytes", 0) for item in stats.values()))
        else:
            if before != core():
                raise RuntimeError("core row counts changed during compaction")
            report.update(archive=archive, stats=stats, core_row_counts_preserved=before)
    return report


def compact_embedding_cache(
    cache_path: Path,
    *,
    dtype: str = "f64",
    dry_run: bool = False,
    backup: bool = True,
    vacuum: bool = True,
    stamp: str | None = None,
) -> dict[str, Any]:
    """Convert readable JSON vectors to provider-compatible blobs, losslessly by default."""
    import struct
    from mnemosyne.retrieval import _CACHE_FORMATS, _json_cache_vector, _pack_embedding_cache_blob

    if dtype not in _CACHE_FORMATS:
        raise ValueError(f"unsupported embedding cache dtype: {dtype!r}")
    path = Path(cache_path)
    with _maintenance(path, dry_run, backup, vacuum, stamp, cache=True) as (conn, report, *_):
        if conn is None:
            return report
        has_blob = "vector_blob" in _columns(conn, "http_embedding_cache")
        if not dry_run:
            if not has_blob:
                conn.execute("ALTER TABLE http_embedding_cache ADD COLUMN vector_blob BLOB")
            conn.execute("CREATE INDEX IF NOT EXISTS http_embedding_cache_lru_idx "
                         "ON http_embedding_cache(scope_sha256, last_access_at)")
        report.update(dtype=dtype, total_rows=conn.execute("SELECT COUNT(*) FROM http_embedding_cache").fetchone()[0])
        where = "vector_json != ''" + (" AND vector_blob IS NULL" if has_blob else "")
        converted = invalid = old_bytes = new_bytes = 0
        for page in _pages(conn, "http_embedding_cache", "dims, vector_json", where):
            updates = []
            for rowid, dims, raw in page:
                try:
                    vector = _json_cache_vector(raw, dims)
                    blob, _ = _pack_embedding_cache_blob(vector, dtype)
                except (ValueError, TypeError, OverflowError, struct.error, RecursionError):
                    invalid += 1
                    continue
                old_bytes += len(raw.encode()) if isinstance(raw, str) else len(raw)
                new_bytes += len(blob)
                updates.append((blob, rowid))
            converted += len(updates)
            if not dry_run:
                conn.executemany("UPDATE http_embedding_cache SET vector_blob=?, vector_json='' WHERE rowid=?", updates)
        report["rows_skipped_invalid"] = invalid
        if dry_run:
            report.update(rows_to_migrate=converted, json_bytes_to_replace=old_bytes, estimated_blob_bytes=new_bytes,
                          estimated_reclaim_bytes=max(0, old_bytes - new_bytes),
                          estimated_after_bytes=max(new_bytes, report["before"]["total_bytes"] + new_bytes - old_bytes))
        else:
            report.update(rows_migrated=converted, json_bytes_replaced=old_bytes, blob_bytes_written=new_bytes)
    return report

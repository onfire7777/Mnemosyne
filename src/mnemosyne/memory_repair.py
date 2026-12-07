"""Remove memory that earlier releases formed from non-personal sources.

Before ``project_observations`` became opt-in, every tool result could become an
assertion, relation and knowledge page. Those rows describe code, config files
and other tools' instructions, not the person, and they crowded out real
memories in recall. Hosts also delivered their own notices (task
notifications, system reminders) through the user channel, where they were
stored as things the user said. Consolidation could strand canary branches.

``plan_memory_repair`` reports what a repair would remove without writing.
``apply_memory_repair`` deletes the derived rows inside one source transaction,
so the store's change triggers keep every index consistent, and erases the
host-envelope turns through the native ``forget`` cascade. Raw tool evidence is
kept: it is operational history the learning runtime still reads.
"""
from __future__ import annotations

import json
from typing import Any, Callable
from uuid import NAMESPACE_URL, uuid5

from mnemosyne.host_envelopes import is_host_envelope_only

#: Assertion kinds tool-output projection produces. A consolidated fact counts only when all its evidence is tool output.
TOOL_DERIVED_PROJECTION_KINDS = frozenset({
    "project_observation",
    "project_config_snapshot",
    "consolidated_fact",
})
_USER_SOURCE_TYPES = ("learning_turn", "chat", "user_statement", "user")


def _require_sqlite(engine: Any) -> None:
    if not all(hasattr(engine, name) for name in ("_connect", "_lock", "source_transaction", "_source_operation", "_source_write")):
        raise NotImplementedError("memory repair currently supports the SQLite engine")


def _loads(value: Any, default: Any) -> Any:
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def _scan(conn, tenant_id: str, branch: str) -> dict[str, Any]:
    tool_cids = {
        row[0]
        for row in conn.execute(
            "SELECT cid FROM evidence WHERE tenant_id = ? AND branch = ? AND source_type = 'learning_tool_result'",
            (tenant_id, branch),
        )
    }
    assertion_ids: list[str] = []
    kinds: dict[str, int] = {}
    for row in conn.execute(
        "SELECT id, calibration, source_evidence_cids FROM assertions WHERE tenant_id = ? AND branch = ?",
        (tenant_id, branch),
    ):
        kind = _loads(row[1], {}).get("projection_kind") if row[1] else None
        # Consolidation also writes this kind for facts the person stated; those stay.
        cids = set(_loads(row[2], []))
        if kind == "consolidated_fact" and not (cids and cids <= tool_cids):
            continue
        if kind in TOOL_DERIVED_PROJECTION_KINDS:
            assertion_ids.append(row[0])
            kinds[kind] = kinds.get(kind, 0) + 1
    purged = set(assertion_ids)
    derived_relation_ids = {str(uuid5(NAMESPACE_URL, "project-observation-relation:" + aid)) for aid in purged}
    relation_ids: list[str] = []
    for rid, sources in conn.execute(
        "SELECT id, source_evidence_cids FROM relations WHERE tenant_id = ? AND branch = ?", (tenant_id, branch)
    ):
        cids = set(_loads(sources, []))
        if rid in derived_relation_ids or (cids and cids <= tool_cids):
            relation_ids.append(rid)
    page_ids: list[str] = []
    pages_to_refresh: list[str] = []
    live_assertions = {
        row[0] for row in conn.execute("SELECT id FROM assertions WHERE tenant_id = ? AND branch = ?", (tenant_id, branch))
    }
    for page_id, obs_ids, a_ids, ev_cids in conn.execute(
        "SELECT page_id, source_observation_ids, source_assertion_ids, source_evidence_cids "
        "FROM knowledge_pages WHERE tenant_id = ? AND branch = ?",
        (tenant_id, branch),
    ):
        a_set = set(_loads(a_ids, []))
        e_set = set(_loads(ev_cids, []))
        # A page is tool-derived when every source it cites is tool output or a
        # tool-derived assertion (already gone, or being removed now).
        tool_assertions = a_set <= (purged | (a_set - live_assertions))
        tool_evidence = e_set <= tool_cids
        if not (a_set or e_set):
            continue
        if not _loads(obs_ids, []) and tool_assertions and tool_evidence:
            page_ids.append(page_id)
        elif (a_set & purged) or (e_set & tool_cids):
            pages_to_refresh.append(page_id)
    envelope_cids = [
        row[0]
        for row in conn.execute(
            "SELECT cid, content FROM evidence WHERE tenant_id = ? AND branch = ? AND actor = 'user' "
            f"AND erased = 0 AND source_type IN ({','.join('?' for _ in _USER_SOURCE_TYPES)})",
            (tenant_id, branch, *_USER_SOURCE_TYPES),
        )
        if is_host_envelope_only(row[1])
    ]
    canaries = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM branches WHERE tenant_id = ? AND kind = 'canary' AND name != 'main'", (tenant_id,)
        )
    ]
    backlog = 0
    try:
        current = conn.execute("SELECT revision FROM memory_source_revisions WHERE tenant_id = ?", (tenant_id,)).fetchone()
        low = conn.execute("SELECT min(revision) FROM memory_source_changes WHERE tenant_id = ?", (tenant_id,)).fetchone()
        if current and low and low[0] is not None:
            backlog = max(0, int(current[0]) - 4096 - int(low[0]))
    except Exception:
        backlog = 0
    return {
        "assertion_ids": assertion_ids,
        "assertion_kinds": kinds,
        "relation_ids": relation_ids,
        "knowledge_page_ids": page_ids,
        "knowledge_pages_to_refresh": pages_to_refresh,
        "host_envelope_cids": envelope_cids,
        "canary_branches": canaries,
        "source_change_backlog": backlog,
    }


def plan_memory_repair(engine: Any, tenant_id: str, branch: str = "main") -> dict[str, Any]:
    """Count what a repair would remove. Read-only."""
    _require_sqlite(engine)
    with engine._lock:
        found = _scan(engine._connect(tenant_id), tenant_id, branch)
    return {
        "tenant_id": tenant_id,
        "branch": branch,
        "tool_derived_assertions": len(found["assertion_ids"]),
        "tool_derived_assertion_kinds": found["assertion_kinds"],
        "tool_derived_relations": len(found["relation_ids"]),
        "knowledge_pages_to_delete": len(found["knowledge_page_ids"]),
        "knowledge_pages_to_refresh": len(found["knowledge_pages_to_refresh"]),
        "host_envelope_user_turns": len(found["host_envelope_cids"]),
        "canary_branches": found["canary_branches"],
        "source_change_backlog_upper_bound": found["source_change_backlog"],
        "_targets": found,
    }


def _delete_ids(conn, table: str, key: str, tenant_id: str, branch: str, ids: list[str]) -> int:
    removed = 0
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        cursor = conn.execute(
            f"DELETE FROM {table} WHERE tenant_id = ? AND branch = ? AND {key} IN ({','.join('?' for _ in chunk)})",
            (tenant_id, branch, *chunk),
        )
        removed += cursor.rowcount or 0
    return removed


def _reset_read_caches(engine: Any) -> None:
    """Drop in-process read caches so the next recall sees the repaired store."""
    import secrets

    for name in ("_scan_oracle_memo", "_graph_oracle_memo", "_registries"):
        cache = getattr(engine, name, None)
        if hasattr(cache, "clear"):
            cache.clear()
    if hasattr(engine, "_passage_bm25_index"):
        engine._passage_bm25_index = None
    if hasattr(engine, "_retrieval_result_cache_nonce"):
        engine._retrieval_result_cache_nonce = secrets.token_hex(16)


def apply_memory_repair(
    engine: Any,
    tenant_id: str,
    branch: str = "main",
    *,
    forget: Callable[[str], Any] | None = None,
    discard: Callable[[str], Any] | None = None,
    actor: str = "operator",
) -> dict[str, Any]:
    """Delete tool-derived rows, erase host-envelope turns and drop canaries."""
    _require_sqlite(engine)
    plan = plan_memory_repair(engine, tenant_id, branch)
    targets = plan.pop("_targets")
    report: dict[str, Any] = {"before": dict(plan), "discarded_canaries": [], "forgotten_cids": [], "errors": []}

    # Clear the change-log backlog first, in short transactions, so no later
    # write pays for it inside one statement.
    trim = getattr(engine, "trim_source_changes", None)
    if callable(trim):
        try:
            report["trimmed_source_changes"] = trim(tenant_id, batch=50000)
        except Exception as exc:
            report["errors"].append({"trim_source_changes": f"{type(exc).__name__}: {exc}"})

    for name in targets["canary_branches"]:
        try:
            (discard or (lambda b: engine.discard(b, tenant_id=tenant_id)))(name)
            report["discarded_canaries"].append(name)
        except Exception as exc:  # report and continue; one bad branch must not stop the repair
            report["errors"].append({"canary": name, "error": f"{type(exc).__name__}: {exc}"})

    with engine.source_transaction(tenant_id, branch), engine._source_operation(tenant_id, branch):
        with engine._lock:
            conn = engine._connect(tenant_id)
            with engine._source_write(conn):
                report["deleted_relations"] = _delete_ids(conn, "relations", "id", tenant_id, branch, targets["relation_ids"])
                report["deleted_knowledge_pages"] = _delete_ids(
                    conn, "knowledge_pages", "page_id", tenant_id, branch, targets["knowledge_page_ids"]
                )
                report["deleted_assertions"] = _delete_ids(
                    conn, "assertions", "id", tenant_id, branch, targets["assertion_ids"]
                )
                orphaned = set(targets["assertion_ids"])
                if orphaned:
                    surviving = {row[0] for row in conn.execute("SELECT id FROM assertions WHERE tenant_id = ?", (tenant_id,))}
                    engine._prune_dangling(conn, tenant_id, orphaned - surviving)
                for page_id in targets["knowledge_pages_to_refresh"]:
                    conn.execute(
                        "UPDATE knowledge_pages SET status = 'stale' WHERE tenant_id = ? AND branch = ? AND page_id = ?",
                        (tenant_id, branch, page_id),
                    )
                engine._audit_row(
                    conn,
                    tenant_id,
                    actor,
                    "memory_repair",
                    branch,
                    {
                        "deleted_assertions": report["deleted_assertions"],
                        "deleted_relations": report["deleted_relations"],
                        "deleted_knowledge_pages": report["deleted_knowledge_pages"],
                        "stale_knowledge_pages": len(targets["knowledge_pages_to_refresh"]),
                        "projection_kinds": sorted(TOOL_DERIVED_PROJECTION_KINDS),
                    },
                )
    _reset_read_caches(engine)
    try:
        from mnemosyne.mental_model_sources import purge_source_snapshot_caches

        purge_source_snapshot_caches(engine, tenant_id)
    except Exception as exc:
        report["errors"].append({"cache_purge": f"{type(exc).__name__}: {exc}"})

    for cid in targets["host_envelope_cids"]:
        try:
            if forget is not None:
                forget(cid)
            else:
                engine.forget(tenant_id=tenant_id, cid=cid, branch=branch, requested_by=actor)
            report["forgotten_cids"].append(cid)
        except Exception as exc:
            report["errors"].append({"cid": cid, "error": f"{type(exc).__name__}: {exc}"})

    after = plan_memory_repair(engine, tenant_id, branch)
    after.pop("_targets")
    report["after"] = after
    report["ok"] = not report["errors"] and after["tool_derived_assertions"] == 0 and after["host_envelope_user_turns"] == 0
    return report

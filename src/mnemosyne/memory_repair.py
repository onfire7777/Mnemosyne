"""Remove memory that earlier releases formed from non-personal sources.

Before ``project_observations`` became opt-in, every tool result could become an
assertion, relation and knowledge page. Those rows describe code, config files
and other tools' instructions, not the person, and they crowded out real
memories in recall. Hosts also delivered their own notices (task
notifications, system reminders) through the user channel, where they were
stored as things the user said. Consolidation could strand canary branches.
Observations outlived the turns they came from, or quoted only the host or
pasted part of a turn, and "mixed" turns kept the host's envelope or a pasted
block beside what the person typed.

``plan_memory_repair`` reports what a repair would remove without writing.
``apply_memory_repair`` deletes the derived rows inside one source transaction,
so the store's change triggers keep every index consistent, and erases the
host-envelope turns through the native ``forget`` cascade. A mixed turn is
stored again as only the person's words (evidence is content-addressed, so that
is a new row with the old row's time and provenance), with any pasted block as
lower-trust evidence, before the old row is erased. Raw tool evidence is kept:
it is operational history the learning runtime still reads.
"""
from __future__ import annotations

import json
from typing import Any, Callable
from uuid import NAMESPACE_URL, uuid5

from mnemosyne.host_envelopes import (
    has_host_envelope, has_pasted_content, own_words, pasted_evidence, split_turn,
)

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


def _squash(text: str) -> str:
    return " ".join(text.split()).casefold()


def _host_text_only(texts: list[str], sources: list[str]) -> bool:
    """True when the texts appear in the sources, but never in what the person typed there."""
    in_source = in_own_words = False
    for text in filter(None, map(_squash, texts)):
        for source in sources:
            if text in _squash(source):
                in_source = True
                in_own_words = in_own_words or text in _squash(own_words(source))
    return in_source and not in_own_words


def _scan_observations(conn, tenant_id: str, branch: str) -> tuple[list[str], list[str]]:
    """Observations whose source is gone, and observations that only quote host or pasted text."""
    orphaned: list[str] = []
    host_text: list[str] = []
    for observation_id, content, quotes, cids in conn.execute(
        "SELECT observation_id, content, proof_quotes, source_evidence_cids FROM observations "
        "WHERE tenant_id = ? AND branch = ? AND content != '[erased]' ORDER BY rowid",
        (tenant_id, branch),
    ).fetchall():
        cids = [cid for cid in _loads(cids, []) if isinstance(cid, str)]
        live = dict(conn.execute(
            "SELECT cid, content FROM evidence WHERE tenant_id = ? AND branch = ? AND erased = 0 "
            f"AND cid IN ({','.join('?' for _ in cids)})",
            (tenant_id, branch, *cids),
        ).fetchall()) if cids else {}
        if len(live) < len(set(cids)):
            orphaned.append(observation_id)
            continue
        quoted = [str(quote.get("exact_quote") or quote.get("quote") or "")
                  for quote in _loads(quotes, []) if isinstance(quote, dict)]
        if _host_text_only([text for text in quoted if text] or [content or ""], list(live.values())):
            host_text.append(observation_id)
    return orphaned, host_text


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
    orphaned_observations, host_text_observations = _scan_observations(conn, tenant_id, branch)
    retracted_observations = set(orphaned_observations) | set(host_text_observations)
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
        cites_retracted = bool(retracted_observations.intersection(_loads(obs_ids, [])))
        if not (a_set or e_set):
            if cites_retracted:
                pages_to_refresh.append(page_id)
            continue
        if not _loads(obs_ids, []) and tool_assertions and tool_evidence:
            page_ids.append(page_id)
        elif (a_set & purged) or (e_set & tool_cids) or cites_retracted:
            pages_to_refresh.append(page_id)
    envelope_cids: list[str] = []
    mixed_cids: list[str] = []
    for cid, content in conn.execute(
        "SELECT cid, content FROM evidence WHERE tenant_id = ? AND branch = ? AND actor = 'user' "
        f"AND erased = 0 AND source_type IN ({','.join('?' for _ in _USER_SOURCE_TYPES)})",
        (tenant_id, branch, *_USER_SOURCE_TYPES),
    ):
        if not (has_host_envelope(content) or has_pasted_content(content)):
            continue
        if split_turn(content) == ("", []):  # nothing the person typed or pasted
            envelope_cids.append(cid)
        else:
            mixed_cids.append(cid)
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
        "mixed_turn_cids": mixed_cids,
        "orphaned_observation_ids": orphaned_observations,
        "host_text_observation_ids": host_text_observations,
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
        "mixed_user_turns": len(found["mixed_turn_cids"]),
        "orphaned_observations": len(found["orphaned_observation_ids"]),
        "host_text_observations": len(found["host_text_observation_ids"]),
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


def _retract_observations(conn, tenant_id: str, branch: str, observation_ids: list[str]) -> int:
    """Retract and wipe observations, and the subject/topic slugs their audit rows kept."""
    from mnemosyne.sqlite_schema import json_text

    from mnemosyne._engine_custody import erase_observation_ids_sqlite

    if not observation_ids:
        return 0
    erase_observation_ids_sqlite(conn, tenant_id, branch, observation_ids)
    targets = set(observation_ids)
    for seq, raw in conn.execute("SELECT seq, record FROM audit_log WHERE tenant_id = ?", (tenant_id,)).fetchall():
        record = _loads(raw, {})
        if record.get("target_id") in targets and record.get("diff") != {"source_payload_erased": True}:
            record["diff"] = {"source_payload_erased": True}
            conn.execute("UPDATE audit_log SET record = ? WHERE seq = ?", (json_text(record), seq))
    return len(observation_ids)


def _keep_lifecycle(engine: Any, tenant_id: str, branch: str, formed_ids: list[str],
                    before: dict[tuple, dict], was_scheduled: set[str]) -> set[tuple]:
    """A belief formed again from a clean turn keeps the state its original had reached.

    Forming it again starts it as current, so without this a commitment the person later
    cancelled would come back as pending with a new reminder. Returns what was formed.
    """
    from mnemosyne._engine_prospective import intention_revision
    from mnemosyne.models import Assertion

    scheduled = {item.intention_id: item for item in engine.list_intentions(tenant_id) if item.status == "scheduled"}
    rows = engine.knowledge_source_batch(tenant_id, branch, collection="assertions", ids=formed_ids) if formed_ids else []
    formed = {(row["subject"], row["predicate"], row["object"]) for row in rows}
    for row in rows:
        old = before.get((row["subject"], row["predicate"], row["object"]))
        if old is None:
            continue
        closed = old["status"] not in {"active", "contested"}
        if closed and row["status"] != old["status"]:
            engine.upsert_assertion(Assertion.from_dict({
                **row, **{key: old.get(key) for key in ("status", "valid_to", "superseded_by", "expired_at")},
            }), branch=branch)
        reminder = scheduled.get(row.get("calibration", {}).get("intention_id"))
        if reminder is not None and (closed or old.get("calibration", {}).get("intention_id") not in was_scheduled):
            engine.cancel_intention(
                tenant_id, reminder.intention_id, cancelled_by=row.get("user_id") or "memory-repair",
                session_id=reminder.session_id or "memory-repair", expected_revision=intention_revision(reminder),
                idempotency_key="memory-repair:" + row["id"],
            )
    return formed


def _respan(value: Any, old_cid: str, clean: Any) -> Any:
    """Point every source span and source reference in ``value`` at the clean row.

    Raises LookupError when a quoted span is not in the clean text.
    """
    if isinstance(value, dict):
        if value.get("cid") == old_cid and isinstance(value.get("quote"), str):
            start = clean.content.find(value["quote"])
            if start < 0:
                raise LookupError(old_cid)
            value = {**value, "start": start, "end": start + len(value["quote"])}
        return {key: _respan(item, old_cid, clean) for key, item in value.items()}
    if isinstance(value, list):
        return [_respan(item, old_cid, clean) for item in value]
    return clean.cid if value == old_cid else value


def _carry_over(engine: Any, tenant_id: str, branch: str, cid: str, clean: Any, before: dict[tuple, dict],
                relations: list[Any], formed: set[tuple]) -> list[str]:
    """Keep current beliefs of the old row that were not formed again, citing the clean row.

    A belief a semantic provider proposed cannot be formed again where no provider is
    configured, and it was already reviewed against these words. It is carried only when
    the old row was its sole source and its quote is still in the clean text.
    """
    from mnemosyne.models import Assertion

    carried = []
    for key, old in before.items():
        quote = (old.get("calibration") or {}).get("source_quote")
        if (key in formed or old["status"] not in {"active", "contested"} or old.get("source_evidence_cids") != [cid]
                or not quote or quote not in clean.content):
            continue
        try:
            calibration = _respan(old["calibration"], cid, clean)
        except LookupError:
            continue
        identifier = str(uuid5(NAMESPACE_URL, f"memory-repair-carried:{old['id']}:{clean.cid}"))
        engine.upsert_assertion(Assertion.from_dict({
            **old, "id": identifier, "source_evidence_cids": [clean.cid], "calibration": calibration,
        }), branch=branch)
        for relation in relations:
            if (relation.source, relation.predicate, relation.target) == key:
                relation.id = str(uuid5(NAMESPACE_URL, f"memory-repair-carried:{relation.id}:{clean.cid}"))
                relation.source_evidence_cids = [clean.cid]
                engine.add_relation(relation, branch=branch)
        carried.append(identifier)
    return carried


def _rewrite_mixed_turn(engine: Any, tenant_id: str, branch: str, cid: str, forget: Callable[[str], Any]) -> dict:
    """Store a mixed turn again as only the person's words, then erase the original.

    The clean rows are written first, so a failure in between leaves both and
    the next run finishes the job. Beliefs are formed again from the clean text,
    with the providers and time zone the live runtime would use, and keep the
    state their originals had reached; a current belief that cannot be formed
    again is carried over. Observations follow at the next consolidation.
    ``stored`` is the clean turn's cid, None when the turn held nothing the
    person typed.
    """
    from mnemosyne.memory_formation import _scoped_rows, project_direct_user_memory
    from mnemosyne.models import Evidence
    from mnemosyne.sqlite_engine import _relation_from_row

    source = engine.get_evidence(tenant_id, cid, branch=branch)
    if source is None or source.erased:
        return {"erased": cid, "stored": None}
    words, pasted = split_turn(source.content)
    if words == source.content:  # nothing to remove: never erase the only copy
        return {"erased": cid, "stored": cid}
    new_cid = None
    if words:
        # A signature over the old content cannot vouch for the new one.
        new_cid = engine.append_evidence(Evidence.from_dict({
            **source.to_dict(), "content": words, "cid": None, "embedding": None, "signed_provenance": None,
        }), branch=branch)
    workspace = source.metadata.get("workspace")
    for block in pasted:
        # The paste was readable under the turn's restrictions; it keeps them.
        engine.append_evidence(pasted_evidence(
            tenant_id, source.user_id, source.session_id, block, message_cid=new_cid,
            metadata={"workspace": workspace} if workspace else None, created_at=source.created_at,
            sensitivity=source.sensitivity, access_policy=dict(source.access_policy) or None,
            capability_tags=list(source.capability_tags), trust_tier=source.trust_tier,
        ), branch=branch)
    before = {(row["subject"], row["predicate"], row["object"]): row
              for row in _scoped_rows(engine, tenant_id, branch, citing=cid) if cid in row.get("source_evidence_cids", [])}
    was_scheduled = {item.intention_id for item in engine.list_intentions(tenant_id) if item.status == "scheduled"}
    with engine._lock:
        relations = [relation for relation in map(_relation_from_row, engine._connect(tenant_id).execute(
            "SELECT * FROM relations WHERE tenant_id = ? AND branch = ?", (tenant_id, branch)).fetchall())
            if relation.source_evidence_cids == [cid]]
    forget(cid)
    carried: list[str] = []
    if new_cid:
        config = getattr(engine, "_learning_configuration", {})
        projection = project_direct_user_memory(
            engine, tenant_id, new_cid, branch, session_id=source.session_id,
            semantic_proposer=config.get("semantic_proposer"), semantic_reviewer=config.get("semantic_reviewer"),
            timezone=source.metadata.get("source_timezone", config.get("source_timezone")),
        )
        formed = _keep_lifecycle(engine, tenant_id, branch, projection["assertion_ids"], before, was_scheduled)
        carried = _carry_over(engine, tenant_id, branch, cid, engine.get_evidence(tenant_id, new_cid, branch=branch),
                              before, relations, formed)
    return {"erased": cid, "stored": new_cid, "carried_beliefs": carried}


def apply_memory_repair(
    engine: Any,
    tenant_id: str,
    branch: str = "main",
    *,
    forget: Callable[[str], Any] | None = None,
    discard: Callable[[str], Any] | None = None,
    actor: str = "operator",
) -> dict[str, Any]:
    """Delete tool-derived rows, retract leftover observations, clean host-envelope turns and drop canaries."""
    _require_sqlite(engine)
    plan = plan_memory_repair(engine, tenant_id, branch)
    targets = plan.pop("_targets")
    report: dict[str, Any] = {"before": dict(plan), "discarded_canaries": [], "forgotten_cids": [],
                              "rewritten_turns": [], "errors": []}
    forget_cid = forget or (lambda cid: engine.forget(tenant_id=tenant_id, cid=cid, branch=branch, requested_by=actor))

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
                report["retracted_observations"] = _retract_observations(
                    conn, tenant_id, branch,
                    targets["orphaned_observation_ids"] + targets["host_text_observation_ids"],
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
                        "retracted_observations": report["retracted_observations"],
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
            forget_cid(cid)
            report["forgotten_cids"].append(cid)
        except Exception as exc:
            report["errors"].append({"cid": cid, "error": f"{type(exc).__name__}: {exc}"})
    for cid in targets["mixed_turn_cids"]:
        try:
            report["rewritten_turns"].append(_rewrite_mixed_turn(engine, tenant_id, branch, cid, forget_cid))
        except Exception as exc:
            report["errors"].append({"cid": cid, "error": f"{type(exc).__name__}: {exc}"})

    after = plan_memory_repair(engine, tenant_id, branch)
    after.pop("_targets")
    report["after"] = after
    report["ok"] = not report["errors"] and not any(after[name] for name in (
        "tool_derived_assertions", "host_envelope_user_turns", "mixed_user_turns",
        "orphaned_observations", "host_text_observations",
    ))
    return report

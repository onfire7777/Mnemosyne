"""``mneme residue-cleanup``: remove what older versions left in an existing store.

Every category is something the current code no longer writes. The scan changes nothing;
``apply=True`` fixes what it found (data only, no schema change), so a second run reports zeros.
Steps run in a fixed order: tag old turns the way ``observe_turn`` tags them today, withdraw rows
derived only from such turns, recount observation sources, withdraw derived rows today's extraction
rules would not write from their sources, re-derive or reopen facts older extraction and cardinality rules
got wrong, then the erasure and job categories, then compaction
(skippable: it locks a large SQLite store). Reports hold counts and ids, never text.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import combinations
from pathlib import Path, PurePath
from typing import Any, Iterable
from uuid import NAMESPACE_URL, uuid5

from mnemosyne._engine_common import relation_closed_with
from mnemosyne._engine_custody import erased_metadata, observation_lost_custody
from mnemosyne.assertion_semantics import (
    assertion_predicate_key, assertions_conflict, assertions_same_value, subject_is_person,
)
from mnemosyne.episodic_facts import _STATE_ADVERB_TAIL
from mnemosyne.consolidation import (
    CONSOLIDATION_PROVENANCE, _FACT_ENTITY, ConsolidationJob, ConsolidationWorker, _deterministic_candidates,
    _entity_key, _observation_candidate_grounded,
)
from mnemosyne.memory_formation import is_host_envelope
from mnemosyne.models import Assertion, Preference, Relation, parse_dt, utc_now
from mnemosyne.observations import compute_independent_source_count
from mnemosyne.passages import passage_sidecar_files, purge_passage_sidecars
from mnemosyne.pipeline import is_low_information_turn
from mnemosyne.project_observations import (
    _CONFIG_SUFFIXES, _config_data, _event, _leaves, _named_subject, _output, _tracked_config_leaf,
)
from mnemosyne.retrieval import is_retired_summary_metadata
from mnemosyne.security import revision_rank
from mnemosyne.sqlite_schema import configure_connection, json_text

CATEGORIES = (
    "host_generated_turns",  # wholly marked-up user turns stored as the user's words: tagged as observe_turn tags them
    "phatic_turns",  # "ok thanks" turns with no memory_role: tagged phatic so consolidation skips them
    # active assertions, relations, observations, preferences and profile entries resting only on such turns
    "derived_from_ineligible",
    # active pairs the current write would not leave both current ("use Vim" beside "not_use Vim anymore"): superseded
    "stale_active_facts",
    "observation_source_counts",  # active observations whose stored independent_source_count the current rule changes
    "erased_rows",  # tombstoned evidence that still holds text, a vector or free-text metadata: run through forget() again
    "unscrubbed_erasures",  # beliefs, edges, preferences a past forget retracted but left their text in
    "embedding_cache_rows",  # SQLite write-only mirror of evidence vectors; nothing reads the table
    "finished_jobs",  # complete queue jobs, or their stored result where the queue keeps the row
    "single_source_gists",  # active summary of exactly one memory: retired like a superseded summary
    "cadence_killed_jobs",  # consolidation jobs the old 5-step cadence rail drove to 'dead': queued again
    "sqlite_free_pages",  # may still hold erased text; apply also rebuilds FTS, VACUUMs and truncates the WAL
    "stale_temp_files",  # runtime-state / passage-index copies a killed save left; forget never reaches them
    "unnamed_prose_claims",  # tool-prose "facts" whose subject is no name ("if the cache", "Do not"): superseded
    "erased_objects",  # externalized payloads only tombstones reference (older forgets kept them): shredded
    "backup_erased_objects",  # copies of such payloads in the store's backups (older forgets left them): removed
    # payloads no evidence row names at all (older branch discards deleted their rows and kept them): shredded
    "orphaned_objects",
    "backup_orphaned_objects",  # backup copies of payloads only rows on since-discarded branches name: removed
    # payloads a forget or discard could not shred yet (another store sharing the object store unreadable, a
    # failed shred): shredded once no live row of any store names them, else cleared from the list
    "pending_shreds",
    # Still written, as a cache: an older forget left erased text in it. Deleted; rebuilt on the next query.
    "passage_sidecars",
    # configuration.* claims the structural leaf rule no longer tracks (list items, deep or wide-table leaves)
    "untracked_config_leaves",
    "pronoun_observations",  # synthesized observations about "that", "I", "this": the subject guard rejects them now
    # consolidated facts / synthesized observations the tightened regex extractor no longer reads from their sources
    # (imperatives, code lines, pronoun pairs): superseded or retracted
    "stale_extractions",
    # consolidated facts the old extractor filed under a name without its numeral ("Entity" for "Entity 5"),
    # where numbered siblings revised each other: retracted, and re-derived from their sources through today's
    # consolidation gate (a re-derived fact the gate refuses is reported under ``refused``, not written)
    "numbered_name_facts",
    # synthesized observations filed under such a numeral-less key: retracted, and re-synthesized under the numbered key
    "numbered_name_observations",
    # person "run" facts the old exclusive rule superseded with a sibling value ("run a blog" by "run a podcast"): reopened
    "person_run_supersessions",
    # unowned facts written before consolidation marked its facts, that today's consolidation re-derives exactly from
    # their own sources: listed under ``candidates``; apply only marks them (``derived_by``), never retracts
    "unmarked_consolidated_facts",
    # gate cases whose expected answer was an erased source's whole text, which no live evidence still holds
    # (older forgets left them in the runtime gate suite): dropped. ``forget`` drops new ones by substring.
    "erased_gate_cases",
)
REQUESTED_BY = "residue-cleanup"
_CADENCE_REFUSAL = re.compile(r"consolidation pass refused: \d+ step\(s\) since last pass < \d+-step .*cadence lower bound")
_SCRUBBED_CALIBRATION = {"dependency_erased": True}
_UNMARKED_LISTING = "unmarked_consolidated_facts_candidates"
_PROPAGATED = {"assertions": "retracted_assertions", "relations": "expired_relations", "preferences": "retracted_preferences"}


def residue_cleanup(
    engine: Any, runtime_state: Any = None, *, apply: bool = False, skip_compaction: bool = False,
    object_store: Any = None, every_bucket_store_registered: bool = False,
) -> dict[str, Any]:
    """Count (and with ``apply`` remove) what older versions left in the store.

    A bucket has no neighbour scan: a store sharing it that has not opened since stores registered themselves is
    invisible. Until the bucket records its owner's acknowledgement that every store sharing it is registered,
    unnamed bucket payloads are only counted, and erased or pending payloads this store did not alone write wait on
    the pending-shred list (``pending_unconfirmed_bucket``). ``every_bucket_store_registered`` with ``apply``
    writes that acknowledgement (who, when) into the bucket; without ``apply`` it previews the acknowledged run.
    """
    from mnemosyne.payloads import (
        ACKNOWLEDGE_HINT,
        acknowledge_every_store_registered,
        bucket_unconfirmed,
        is_bucket,
    )

    acknowledged = None
    if every_bucket_store_registered and apply and object_store is not None:
        acknowledged = acknowledge_every_store_registered(engine, object_store)
    # A bucket that cannot hold the acknowledgement stays unconfirmed: only its owner's flag vouches for it.
    unconfirmed = (not every_bucket_store_registered and is_bucket(object_store)
                   and (bucket_unconfirmed(object_store) or not hasattr(object_store, "registry_acknowledgement")))
    orphans_report_only = unconfirmed
    held: list[str] = []
    counts, file_bytes, samples = _run(engine, runtime_state, apply=False, object_store=object_store,
                                       unconfirmed=unconfirmed, held=held)
    report: dict[str, Any] = {"apply": apply, "counts": counts, "file_bytes": file_bytes, "samples": samples, "ok": True}
    pruned = samples.pop("pruned_store_records", [])
    if acknowledged is not None:
        report["bucket_registry_acknowledged"] = acknowledged
    if listed := samples.pop(_UNMARKED_LISTING, None):  # every candidate, not a sample: the owner reviews them all
        report["candidates"] = {"unmarked_consolidated_facts": listed}
    if apply:
        held.clear()
        _, report["file_bytes_after"], applied = _run(engine, runtime_state, apply=True, skip_compaction=skip_compaction,
                                                      object_store=object_store, unconfirmed=unconfirmed, held=held)
        applied.pop(_UNMARKED_LISTING, None)
        # Re-derivations today's consolidation refused: their damaged rows are withdrawn, nothing written in their place.
        if refused := {category: applied[key] for category in ("numbered_name_facts", "numbered_name_observations")
                       if (key := f"{category}_refused") in applied}:
            report["refused"] = refused
        report["after"], _, after = _run(engine, runtime_state, apply=False, object_store=object_store)
        after.pop(_UNMARKED_LISTING, None)
        pruned += [*applied.pop("pruned_store_records", []), *after.pop("pruned_store_records", [])]
        # Without compaction free pages are reported, not fixed.
        report["ok"] = not any(value for key, value in report["after"].items()
                               if not (skip_compaction and key == "sqlite_free_pages")
                               and not (orphans_report_only and key == "orphaned_objects"))
    if held:
        # Erased bytes another store the bucket's registry may not know could name: not shredded, still readable.
        report["pending_unconfirmed_bucket"] = {"count": len(set(held)), "note": ACKNOWLEDGE_HINT}
    if orphans_report_only and counts["orphaned_objects"]:
        report["orphaned_objects_report_only"] = (
            "unnamed bucket payloads are counted, not shredded: pass --every-bucket-store-registered once every "
            "store sharing the bucket has opened with this version")
    if pruned:
        # Registry records of stores positively deleted (folder gone, database dropped): they hold nothing back now.
        report["pruned_store_records"] = sorted(set(pruned))
    if unreadable := samples.pop("unreadable_object_stores", None):
        # Stores sharing the object store this run could not read: no unnamed payload was shredded meanwhile.
        report["unreadable_object_stores"] = unreadable
    from mnemosyne.backup import _engine_backups

    if (found := _engine_backups(engine)) and found[3]:
        # Registered backups this run could not reach: whatever they hold was neither counted nor removed.
        report["unreachable_backups"] = found[3]
    return report


def _run(
    engine: Any, runtime_state: Any, *, apply: bool, skip_compaction: bool = False, object_store: Any = None,
    unconfirmed: bool = False, held: list[str] | None = None,
) -> tuple[dict[str, int], dict[str, int], dict[str, list[str]]]:
    counts = dict.fromkeys(CATEGORIES, 0)
    files: dict[str, int] = {}
    samples: dict[str, list[str]] = {}
    kind = type(engine).__name__
    # Standing profile entries live in runtime state, not the engine; withdrawn ones are saved once.
    model = runtime_state.load_user_model() if runtime_state is not None else None
    # The promotion gate's cases, as the runtime's consolidation worker loads them.
    gate_cases = runtime_state.load_gate_cases() if runtime_state is not None else []
    profile_changed = False
    for tenant_id in _tenants(engine, kind):  # first: the erasure categories and compaction run after it
        ineligible = _repair(engine, tenant_id, counts, samples, apply)
        profile_changed |= _withdraw_standing(engine, tenant_id, ineligible, model, counts, samples, apply)
        _rederive(engine, tenant_id, counts, samples, apply)
        _legacy_semantics(engine, tenant_id, counts, samples, apply, gate_cases=gate_cases)
    if profile_changed:
        runtime_state.save_user_model(model)
    if kind == "SqliteEngine":
        _sqlite(engine, counts, files, apply, skip_compaction)
    elif kind == "PostgresEngine":
        _postgres(engine, counts, apply)
    else:
        _local(engine, counts, apply)
    if runtime_state is not None:
        _runtime_queue(runtime_state, counts, apply)
        erased_cases = erased_gate_case_ids(engine, runtime_state.load_gate_cases())
        _sample("erased_gate_cases", erased_cases, counts, samples)
        if apply and erased_cases:
            runtime_state.save_gate_cases([case for case in runtime_state.load_gate_cases()
                                           if case.id not in set(erased_cases)])
    _stale_temp_files(engine, runtime_state, counts, files, apply)
    if object_store is not None:
        from mnemosyne.payloads import live_elsewhere, other_store_references, writer_id

        # Read once: stores sharing the object store, and whether a live row of theirs names each payload.
        pruned: list[str] = []
        named, unreadable = (other_store_references(engine, object_store, pruned)
                             if hasattr(object_store, "registered_stores") else ({}, []))
        live_others = set(live_elsewhere(named))
        # On an unconfirmed bucket only bytes this store alone wrote are shredded; ``held`` gets the rest.
        hold = _Hold(object_store, writer_id(engine), [] if held is None else held) if unconfirmed else None
        _erased_objects(engine, object_store, counts, apply, live_others, unreadable, hold)
        _pending_shreds(engine, object_store, counts, apply, live_others, unreadable, hold)
        _orphaned_objects(engine, object_store, counts, apply, {cid for cids in named.values() for cid in cids},
                          unreadable, shred=apply and not unconfirmed)
        if unreadable:
            samples["unreadable_object_stores"] = unreadable
        if pruned:
            samples["pruned_store_records"] = pruned
    counts["passage_sidecars"] = purge_passage_sidecars(engine) if apply else len(passage_sidecar_files(engine))
    return counts, files, samples


def _tenants(engine: Any, kind: str) -> list[str]:
    if kind == "SqliteEngine":
        return engine._all_tenant_ids()
    if kind == "PostgresEngine":
        with engine.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT name FROM tenants ORDER BY name")
            return [row[0] for row in cur.fetchall()]
    return sorted({ev.tenant_id for ev in engine.evidence.values()})


def _normalized(text: str) -> str:
    return " ".join(text.casefold().split())


_TOMBSTONE_FIELDS = ("cid", "user_id", "source_type", "content_pointer", "modality", "sensitivity",
                     "document_segment_id")


def _tombstones(engine: Any) -> list[dict[str, Any]]:
    """Every tombstoned evidence row of every tenant and branch: the fields its content address hashes."""
    kind = type(engine).__name__
    if kind == "SqliteEngine":
        return [{"tenant_id": tenant, **{name: row[name] for name in _TOMBSTONE_FIELDS}}
                for tenant in engine._all_tenant_ids() for row in engine._connect(tenant).execute(
                    "SELECT * FROM evidence WHERE tenant_id = ? AND erased = 1", (tenant,)).fetchall()]
    if kind == "PostgresEngine":
        from mnemosyne.postgres_engine import _bytes_to_cid

        rows = []
        with engine.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id::text, name FROM tenants ORDER BY name")
            for db_tenant_id, tenant in cur.fetchall():
                engine._set_tenant(cur, db_tenant_id)
                cur.execute(f"SELECT {', '.join(_TOMBSTONE_FIELDS[2:])}, cid, metadata FROM evidence "
                            "WHERE tenant_id = %s AND erased", (db_tenant_id,))
                rows += [{"tenant_id": tenant, **dict(zip(_TOMBSTONE_FIELDS[2:], row[:5])),
                          "cid": _bytes_to_cid(row[5]), "user_id": (row[6] or {}).get("_external_user_id") or ""}
                         for row in cur.fetchall()]
        return rows
    return [{"tenant_id": ev.tenant_id, **{name: getattr(ev, name) for name in _TOMBSTONE_FIELDS}}
            for ev in engine.evidence.values() if ev.erased]


def _addresses(row: dict[str, Any], text: str) -> bool:
    """Whether tombstone ``row`` is the content address of ``text`` (all a tombstone keeps of its words)."""
    from mnemosyne.ids import evidence_cid, evidence_unscoped_cid

    fields = {"tenant_id": row["tenant_id"], "source_type": row["source_type"],
              "content_pointer": row["content_pointer"], "modality": row["modality"]}
    return row["cid"] in {evidence_unscoped_cid(text, **fields), evidence_cid(
        text, **fields, user_id=row["user_id"] or "", sensitivity=int(row["sensitivity"] or 0),
        document_segment_id=row["document_segment_id"])}


def erased_gate_case_ids(engine: Any, cases: list[Any], erased_texts: Iterable[str] | None = None) -> list[str]:
    """Ids of gate cases built on erased evidence: the erased words held the expected answer and no live
    evidence of any tenant still holds it, so the case could only pass by bringing the erased text back.

    ``erased_texts``: what a forget just erased (the answer is a substring of it). Without them (residue) a
    tombstone keeps only its content address, so a case matches one only when its answer or query was that
    source's whole text. Synthetic cases and answers under four characters or with no word never match.
    """
    from mnemosyne.text import tokenize

    candidates = [(case, text) for case in cases
                  if case.origin != "synthetic" and len(text := _normalized(case.expected_substring)) >= 4
                  and tokenize(text)]
    if erased_texts is not None:
        erased = [_normalized(body) for body in erased_texts]
        candidates = [(case, text) for case, text in candidates if any(text in body for body in erased)]
    if not candidates:
        return []
    if erased_texts is None:
        tombstones = _tombstones(engine)
        candidates = [(case, text) for case, text in candidates if any(
            _addresses(row, value) for row in tombstones for value in {case.expected_substring, case.query})]
        if not candidates:
            return []
    live = [_normalized(row["content"]) for tenant in _tenants(engine, type(engine).__name__)
            for row in engine.export_tenant(tenant).get("evidence", [])
            if not row.get("erased") and isinstance(row.get("content"), str)]
    return [case.id for case, text in candidates if not any(text in body for body in live)]


_HOST_PATCH = {"reality_class": "externally_suggested", "memory_role": "host_generated"}
_PHATIC_PATCH = {"memory_role": "phatic"}
_INELIGIBLE_ROLES = {"host_generated", "phatic"}


def _turn_patch(row: dict[str, Any]) -> dict[str, str] | None:
    """The tags observe_turn writes today. trust_tier stays as stored: it is a column a metadata patch cannot move."""
    role = (row.get("metadata") or {}).get("memory_role")
    if row["actor"] == "user" and role != "host_generated" and is_host_envelope(row["content"]):
        return _HOST_PATCH
    if role is None and is_low_information_turn(row["content"]):
        return _PHATIC_PATCH
    return None


def _scan(engine: Any, tenant_id: str, branch: str, collection: str) -> Iterable[dict[str, Any]]:
    key, after = ("cid" if collection == "evidence" else "id"), ""
    while batch := engine.knowledge_source_batch(tenant_id, branch, collection=collection, after=after, limit=512):
        after = batch[-1][key]
        yield from (row for row in batch if row.get("branch", "main") == branch)


def _live_relation(row: dict[str, Any], now: datetime) -> bool:
    ends = (row.get("valid_to"), (row.get("access_policy") or {}).get("expires_at"))
    return all(parse_dt(end) is None or parse_dt(end) > now for end in ends)


def _sample(category: str, ids: list[str], counts: dict[str, int], samples: dict[str, list[str]]) -> None:
    counts[category] += len(ids)
    if ids:  # ids only, never text: the owner inspects a sample before --apply
        samples.setdefault(category, []).extend(ids[:5 - len(samples.get(category, []))])


def _repair(engine: Any, tenant_id: str, counts: dict[str, int], samples: dict[str, list[str]], apply: bool) -> set[str]:
    """Classify turns, withdraw what rests only on them, recount observations; engine APIs only, so every engine agrees.

    Returns the tenant's ineligible turn cids, every branch, for the tenant-wide preferences and profile.
    """
    tenant_ineligible: set[str] = set()
    for branch in sorted({"main", *engine.list_branches(tenant_id)}):
        patches: dict[str, dict[str, str]] = {}
        ineligible: set[str] = set()
        for row in _scan(engine, tenant_id, branch, "evidence"):
            if row["source_type"] != "learning_turn" or row.get("erased") or row.get("retired_at"):
                continue
            if patch := _turn_patch(row):
                patches[row["cid"]] = patch
            if {**(row.get("metadata") or {}), **(patch or {})}.get("memory_role") in _INELIGIBLE_ROLES:
                ineligible.add(row["cid"])
        tenant_ineligible |= ineligible
        rows = list(_scan(engine, tenant_id, branch, "assertions"))
        assertions = [
            Assertion.from_dict(row) for row in rows
            if row["status"] in {"active", "contested"} and row["source_evidence_cids"]
            and set(row["source_evidence_cids"]) <= ineligible
        ]
        stale = _stale_facts(rows, {item.id for item in assertions})
        # Retracting an assertion leaves the edge it shares a triple with, so the edge is withdrawn on its own.
        now = utc_now()
        relations = [
            Relation.from_dict(row) for row in _scan(engine, tenant_id, branch, "relations")
            if _live_relation(row, now) and row["source_evidence_cids"] and set(row["source_evidence_cids"]) <= ineligible
        ]
        observations = engine.observation_list(tenant_id, branch, limit=2**62)
        withdrawn = [obs for obs in observations if obs.source_evidence_cids and set(obs.source_evidence_cids) <= ineligible]

        def source(cid: str) -> Any:
            row = engine.get_evidence(tenant_id, cid, branch=branch)
            return replace(row, metadata={**row.metadata, **patches[cid]}) if row is not None and cid in patches else row

        recount = []
        for obs in observations:
            # A missing, erased or retired source is a custody loss: observation_get retracts that row, and
            # observation_upsert would refuse its proof quotes and abort the whole apply.
            if obs in withdrawn or observation_lost_custody(obs, source):
                continue
            rows = [source(cid) for cid in obs.source_evidence_cids]
            if obs.independent_source_count != compute_independent_source_count(rows):
                recount.append(obs)
        found = {
            "host_generated_turns": [cid for cid, patch in patches.items() if patch is _HOST_PATCH],
            "phatic_turns": [cid for cid, patch in patches.items() if patch is _PHATIC_PATCH],
            "derived_from_ineligible": [item.id for item in assertions] + [item.id for item in relations]
            + [obs.observation_id for obs in withdrawn],
            "stale_active_facts": list(stale),
            "observation_source_counts": [obs.observation_id for obs in recount],
        }
        for category, ids in found.items():
            _sample(category, ids, counts, samples)
        if not apply:
            continue
        for cid, patch in patches.items():
            engine.update_evidence_metadata(tenant_id, cid, patch, branch=branch, actor="consolidation", source=REQUESTED_BY)
        for item in assertions:  # kept with its sources, as reprojection retires a stale automatic row
            item.status, item.expired_at = "retracted", utc_now()
            item.calibration = {**item.calibration, "withdrawn_reason": "ineligible_sources"}
            engine.upsert_assertion(item, branch=branch)
            engine.record_audit_event(
                tenant_id, "consolidation", "withdraw_assertion", item.id,
                {"branch": branch, "reason": "ineligible_sources", "source_evidence_cids": item.source_evidence_cids},
                source=REQUESTED_BY, trust_tier=item.trust_tier)
        for loser, winner in stale.values():  # as the write would have: superseded, its triple's edges closed
            loser_from, winner_from = parse_dt(loser["valid_from"]), parse_dt(winner["valid_from"])
            valid_to = max(winner_from, loser_from + timedelta(microseconds=1))
            engine.upsert_assertion(Assertion.from_dict({**loser, "status": "superseded", "valid_to": valid_to.isoformat(),
                                                         "superseded_by": winner["id"]}), branch=branch)
            engine.record_audit_event(
                tenant_id, "consolidation", "supersede_stale_assertion", loser["id"],
                {"branch": branch, "reason": "stale_active_fact", "superseded_by": winner["id"]},
                source=REQUESTED_BY, trust_tier=loser["trust_tier"])
        for edge in relations:  # a serving expiry, as reprojection retires an edge: never a world-time end
            edge.access_policy = {**edge.access_policy, "expires_at": now.isoformat()}
            engine.add_relation(edge, branch=branch)
            engine.record_audit_event(
                tenant_id, "consolidation", "withdraw_relation", edge.id,
                {"branch": branch, "reason": "ineligible_sources", "source_evidence_cids": edge.source_evidence_cids},
                source=REQUESTED_BY)
        for obs in withdrawn:
            engine.observation_retract(tenant_id, obs.observation_id, branch, reason="ineligible_sources", actor=REQUESTED_BY)
        for obs in recount:  # observation_upsert recomputes the count and standing from the stored sources
            engine.observation_upsert(tenant_id, obs, branch)
    return tenant_ineligible


def _stale_facts(rows: list[dict[str, Any]], skip: set[str]) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    """Active rows upsert_assertion_transition would have superseded: loser id -> (loser, winner).

    Peers as the write path groups them (user, subject, scope, predicate key). Objects are compared with the
    state-adverb tail the current extractor strips, so "VS Code anymore" meets "VS Code". The winner is the
    more trusted row, or the later one at equal trust; a tie on both is a contest the write keeps, so it is left.
    """
    groups: dict[tuple[Any, ...], list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for row in rows:
        if row["status"] == "active" and row["id"] not in skip:
            key = (row.get("user_id"), row["subject"], json.dumps(row.get("scope") or {}, sort_keys=True),
                   assertion_predicate_key(row["predicate"])[0])
            groups.setdefault(key, []).append((row, {**row, "object": _STATE_ADVERB_TAIL.sub("", row["object"]) or row["object"]}))
    def rank(row: dict[str, Any]) -> tuple[int, float]:
        return revision_rank(row["trust_tier"]), -parse_dt(row["valid_from"]).timestamp()

    stale: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for group in groups.values():
        for (left, left_key), (right, right_key) in combinations(group, 2):
            if assertions_same_value(left_key, right_key) or not assertions_conflict(left_key, right_key):
                continue
            winner, loser = sorted((left, right), key=rank)
            if rank(winner) != rank(loser) and (loser["id"] not in stale or rank(winner) < rank(stale[loser["id"]][1])):
                stale[loser["id"]] = (loser, winner)
    return stale


def _withdraw_standing(
    engine: Any, tenant_id: str, ineligible: set[str], model: Any, counts: dict[str, int],
    samples: dict[str, list[str]], apply: bool,
) -> bool:
    """Retract profile entries and preferences resting only on ineligible turns, as profile_retire does; kept, audited."""
    entries = [] if model is None else [
        entry for entry in model.entries.values()
        if entry.tenant_id == tenant_id and entry.status == "active"
        and (cids := model.originating_evidence_cids(entry)) and set(cids) <= ineligible
    ]
    twins = {entry.scope.get("_preference_id") for entry in entries}  # closed with its entry, whatever it cites
    preferences = [
        Preference.from_dict(row) for row in _scan(engine, tenant_id, "main", "preferences")
        if row["status"] == "active" and (row["id"] in twins or (
            row["source_evidence_cids"] and set(row["source_evidence_cids"]) <= ineligible))
    ]
    _sample("derived_from_ineligible", [entry.id for entry in entries] + [pref.id for pref in preferences],
            counts, samples)
    if not apply:
        return False
    now = utc_now()
    for entry in entries:
        model.close_entry(entry.id, tenant_id=tenant_id, user_id=entry.user_id, status="retracted", at=now)
        engine.record_audit_event(tenant_id, "consolidation", "withdraw_profile_entry", entry.id,
                                  {"reason": "ineligible_sources", "source_evidence_cids": entry.source_evidence_cids},
                                  source=REQUESTED_BY)
    for pref in preferences:
        pref.status, pref.valid_to = "retracted", now
        engine.add_preference(pref)
        engine.record_audit_event(tenant_id, "consolidation", "withdraw_preference", pref.id,
                                  {"reason": "ineligible_sources", "source_evidence_cids": pref.source_evidence_cids},
                                  source=REQUESTED_BY)
    return bool(entries)


def _rederive(engine: Any, tenant_id: str, counts: dict[str, int], samples: dict[str, list[str]], apply: bool) -> None:
    """Derived rows the current extraction rules would not write from their stored sources: withdrawn, custody kept.

    Automatic knowledge pages rebuild from the changed claims on the KnowledgeMaintenanceWorker's next tick.
    """
    for branch in sorted({"main", *engine.list_branches(tenant_id)}):
        cache: dict[str, Any] = {}

        def source(cid: str) -> Any:
            if cid not in cache:
                row = engine.get_evidence(tenant_id, cid, branch=branch)
                cache[cid] = None if row is None or row.erased else row
            return cache[cid]

        leaves = [row for row in _scan(engine, tenant_id, branch, "assertions") if _untracked_config_leaf(row, source)]
        deictic = [obs for obs in engine.observation_list(tenant_id, branch, limit=2**62)
                   if (shape := _synthesized(obs)) and not _observation_candidate_grounded(*shape)]
        facts = [row for row in _scan(engine, tenant_id, branch, "assertions")
                 if row["status"] in {"active", "contested"}
                 and _consolidated(row)
                 and _stale_extraction((row["subject"], row["predicate"], row["object"]),
                                       row["source_evidence_cids"], source, _fact_produced(row))]
        observations = [obs for obs in engine.observation_list(tenant_id, branch, limit=2**62)
                        if obs not in deictic and (shape := _synthesized(obs))
                        and _stale_extraction((shape[0], obs.topic.replace("_", " "), shape[1]),
                                              obs.source_evidence_cids, source, _observation_produced(obs))]
        found = {"untracked_config_leaves": [row["id"] for row in leaves],
                 "pronoun_observations": [obs.observation_id for obs in deictic],
                 "stale_extractions": [row["id"] for row in facts] + [obs.observation_id for obs in observations]}
        for category, ids in found.items():
            counts[category] += len(ids)
            if ids:  # ids only, never text
                samples.setdefault(category, []).extend(ids[:5 - len(samples.get(category, []))])
        if not apply:
            continue
        _withdraw_prose_claims(engine, [(tenant_id, branch, row) for row in leaves], reason="untracked-config-leaf")
        for obs in deictic:
            engine.observation_retract(tenant_id, obs.observation_id, branch, reason="deictic_subject", actor=REQUESTED_BY)
        _withdraw_prose_claims(engine, [(tenant_id, branch, row) for row in facts], reason="stale-extraction")
        for obs in observations:
            engine.observation_retract(tenant_id, obs.observation_id, branch, reason="stale_extraction", actor=REQUESTED_BY)


_NUMERAL_TAIL = re.compile(r"(?:\s+\d+)+$")


def _legacy_semantics(engine: Any, tenant_id: str, counts: dict[str, int], samples: dict[str, list[str]],
                      apply: bool, *, gate_cases: list[Any] | None = None) -> None:
    """Facts older cardinality and extraction rules got wrong, repaired from their intact sources; audited.

    A row citing a missing or erased source is never judged or rewritten: custody handling owns it. Re-derived
    facts pass today's consolidation rails and promotion gate (``ConsolidationWorker.run_job``, the queue
    worker's path); re-derived observations go through the live synthesizer, which reconciles them.
    """
    worker = None
    for branch in sorted({"main", *engine.list_branches(tenant_id)}):
        cache: dict[str, Any] = {}

        def source(cid: str) -> Any:
            if cid not in cache:
                row = engine.get_evidence(tenant_id, cid, branch=branch)
                cache[cid] = None if row is None or row.erased else row
            return cache[cid]

        rows = list(_scan(engine, tenant_id, branch, "assertions"))
        numbered = [(row, found) for row in rows if (found := _numbered_name_rederivation(row, source))]
        observations = [(obs, found) for obs in engine.observation_list(tenant_id, branch, limit=2**62)
                        if (found := _numbered_observation_rederivation(obs, source))]
        reopen = _person_run_reopenings(rows, source)
        unmarked = [row for row in rows if _rederived_unmarked(row, source)]
        _sample("unmarked_consolidated_facts", [row["id"] for row in unmarked], counts, samples)
        samples.setdefault(_UNMARKED_LISTING, []).extend(
            {"tenant_id": tenant_id, "branch": branch, "id": row["id"]} for row in unmarked)
        if apply and unmarked:  # disjoint from numbered_name_facts (rows today's extractor no longer yields)
            _mark_consolidated(engine, tenant_id, branch, unmarked)
            # A person "run" row can also be reopened below: its rewrite keeps the marker just added in place.
            marked = {row["id"] for row in unmarked}
            reopen = [(row, {**calibration, **CONSOLIDATION_PROVENANCE} if row["id"] in marked else calibration)
                      for row, calibration in reopen]
        _sample("numbered_name_facts", [row["id"] for row, _ in numbered], counts, samples)
        _sample("numbered_name_observations", [obs.observation_id for obs, _ in observations], counts, samples)
        _sample("person_run_supersessions", [row["id"] for row, _ in reopen], counts, samples)
        if not apply or not (numbered or observations or reopen):
            continue
        # The queue worker's construction: the runtime's gate cases, no pass cadence (one named job at a time).
        worker = worker or ConsolidationWorker(engine, gate_cases=list(gate_cases or []), consolidation_min_steps=0)
        now = utc_now()
        relations = list(_scan(engine, tenant_id, branch, "relations"))
        for row, found in numbered:  # never stated: retracted with custody, its edges given a serving expiry
            engine.upsert_assertion(Assertion.from_dict({**row, "status": "retracted", "expired_at": now.isoformat(),
                "calibration": {**(row.get("calibration") or {}), "withdrawn_reason": "numbered_name_rederived"}}),
                branch=branch)
            engine.record_audit_event(tenant_id, "consolidation", "withdraw_assertion", row["id"],
                                      {"branch": branch, "reason": "numbered_name_rederived",
                                       "source_evidence_cids": row["source_evidence_cids"],
                                       "rederived_from": [job.source_evidence_cids for job in found]},
                                      source=REQUESTED_BY, trust_tier=row["trust_tier"])
            triple = tuple(row[key].strip().casefold() for key in ("subject", "predicate", "object"))
            for edge in relations:
                expires = parse_dt((edge.get("access_policy") or {}).get("expires_at"))
                if ((edge["source"].strip().casefold(), edge["predicate"].strip().casefold(),
                     edge["target"].strip().casefold()) == triple and (expires is None or expires > now)
                        and edge["source_evidence_cids"]  # an unsourced edge is not this row's to expire
                        and set(edge["source_evidence_cids"]) <= set(row["source_evidence_cids"])):
                    edge["access_policy"] = {**(edge.get("access_policy") or {}), "expires_at": now.isoformat()}
                    engine.add_relation(Relation.from_dict(edge), branch=branch)
        # Re-derived oldest first, through today's consolidation gate, so today's revision rules settle each name.
        jobs = [(row["id"], job) for row, found in numbered for job in found]
        refused: dict[str, None] = {}
        for row_id, job in sorted(jobs, key=lambda pair: min(source(cid).created_at for cid in pair[1].source_evidence_cids)):
            # The gate canaries from main and merges into main, so it judges main's facts only.
            result = worker.run_job(job) if branch == "main" else None
            if result is not None and result.promoted:
                continue  # the engine audited the write
            refused[row_id] = None
            engine.record_audit_event(tenant_id, "consolidation", "rederive_refused", row_id,
                                      {"branch": branch, "reason": "numbered_name_rederived",
                                       "failed_cases": result.failed_cases if result is not None else ["gate_main_only"],
                                       "source_evidence_cids": job.source_evidence_cids},
                                      source=REQUESTED_BY, trust_tier=job.trust_tier)
        if refused:
            samples.setdefault("numbered_name_facts_refused", []).extend(refused)
        for obs, found in observations:
            cids = sorted({cid for candidate in found for cid in candidate["source_evidence_cids"]})
            synthesis = worker._run_observation_synthesizer(
                tenant_id, branch, [source(cid) for cid in cids], found, {"source_evidence_cids": cids})
            engine.observation_retract(tenant_id, obs.observation_id, branch, reason="numbered_name_rederived",
                                       actor=REQUESTED_BY)
            if not any(synthesis.get(key) for key in ("synthesized", "corroborated", "refined", "evolved")):
                samples.setdefault("numbered_name_observations_refused", []).append(obs.observation_id)
        for row, calibration in reopen:
            closed = Assertion.from_dict(row)
            engine.upsert_assertion(Assertion.from_dict({**row, "status": "active", "valid_to": None,
                                                         "superseded_by": None, "calibration": calibration}),
                                    branch=branch, reopen=True)
            for edge in relations:
                if relation_closed_with(closed, closed.valid_to, item := Relation.from_dict(edge)):
                    item.valid_to = None
                    engine.add_relation(item, branch=branch)
            engine.record_audit_event(tenant_id, "consolidation", "reopen_assertion", row["id"],
                                      {"branch": branch, "reason": "person_run_additive",
                                       "superseded_by": row.get("superseded_by"),
                                       "source_evidence_cids": row["source_evidence_cids"]},
                                      source=REQUESTED_BY, trust_tier=row["trust_tier"])


def _consolidated(row: dict[str, Any]) -> bool:
    """A fact consolidation wrote: owned ones carry ``projection_kind``, and every one written today ``derived_by``."""
    calibration = row.get("calibration") or {}
    return (calibration.get("projection_kind") == "consolidated_fact"
            or calibration.get("derived_by") == CONSOLIDATION_PROVENANCE["derived_by"])


# What the engines' own write adds to an unowned consolidated fact's calibration (reality monitoring, the schema fast
# path, contested odds) and the source event time consolidation records: a row with any other key had another writer.
_UNOWNED_FACT_CALIBRATION = {"reality_monitoring", "reality_class", "schema_fast_path", "hypothesis_prob",
                             "qualifiers", "event_time"}


def _rederived_unmarked(row: dict[str, Any], source: Any) -> bool:
    """An unowned, unmarked fact today's consolidation re-derives exactly from its own sources.

    Exact, never a resemblance: today's deterministic extractor reads this very triple (as stored) from every cited
    source, and from nothing else it cites; the row has no owner, no scope and only calibration the engines add to
    an unowned consolidated write. A source that is missing or erased leaves the row to custody handling.
    """
    calibration = row.get("calibration") or {}
    if (row["status"] not in {"active", "contested", "superseded"} or row.get("user_id") is not None
            or row.get("scope") or not row["source_evidence_cids"] or not set(calibration) <= _UNOWNED_FACT_CALIBRATION):
        return False
    sources = [source(cid) for cid in row["source_evidence_cids"]]
    if None in sources:
        return False
    triple = (row["subject"], row["predicate"], row["object"])
    stating = {cid for candidate in _deterministic_candidates({}, sources)
               if (candidate["candidate_subject"], candidate["candidate_predicate"], candidate["candidate_object"]) == triple
               for cid in candidate["source_evidence_cids"]}
    return stating == set(row["source_evidence_cids"])


def _mark_consolidated(engine: Any, tenant_id: str, branch: str, rows: list[dict[str, Any]]) -> None:
    """Add the provenance marker in place, audited: no re-upsert, so times, status, edges and custody stay as stored."""
    ids = [row["id"] for row in rows]
    kind = type(engine).__name__
    if kind == "SqliteEngine":
        with engine._lock:
            conn = engine._connect(tenant_id)
            with conn:
                conn.executemany(
                    "UPDATE assertions SET calibration = json_patch(calibration, ?) "
                    "WHERE tenant_id = ? AND branch = ? AND id = ?",
                    [(json_text(CONSOLIDATION_PROVENANCE), tenant_id, branch, item) for item in ids])
    elif kind == "PostgresEngine":
        from mnemosyne.ids import stable_uuid

        db_tenant_id = str(stable_uuid("tenant", tenant_id))
        with engine.connect() as conn, conn.cursor() as cur:
            engine._set_tenant(cur, db_tenant_id)
            cur.execute("UPDATE assertions SET calibration = calibration || %s "
                        "WHERE tenant_id = %s AND branch = %s AND id::text = ANY(%s)",
                        (engine._jsonb(CONSOLIDATION_PROVENANCE), db_tenant_id, branch, ids))
    else:
        with engine._lock:
            for item in ids:
                key = engine._branch_key(tenant_id, branch, item)
                found = engine.assertions[key]
                found.calibration = {**found.calibration, **CONSOLIDATION_PROVENANCE}
                engine.assertions[key] = found
            engine._persist()
    for row in rows:
        engine.record_audit_event(tenant_id, "consolidation", "mark_consolidated_fact", row["id"],
                                  {"branch": branch, "reason": "rederived_by_consolidation",
                                   "source_evidence_cids": row["source_evidence_cids"]},
                                  source=REQUESTED_BY, trust_tier=row["trust_tier"])


def _numbered_name_rederivation(row: dict[str, Any], source: Any) -> list[ConsolidationJob]:
    """The fact jobs today's extractor reads in place of a consolidated row that lost a name's numeral.

    Only when no live source still yields the row itself and some source yields it with a numbered subject or
    object ("Entity 5 lives in Perth" for "Entity lives in Perth"); one job per re-derived triple, carrying the
    row's owner, trust and access policy as the gate's reader and write.
    """
    if (row["status"] not in {"active", "contested", "superseded"} or not row["source_evidence_cids"]
            or not _consolidated(row)
            or (row.get("calibration") or {}).get("dependency_erased")):
        return []
    sources = [source(cid) for cid in row["source_evidence_cids"]]
    if None in sources:
        return []
    produced = _fact_produced(row)
    candidates = _deterministic_candidates({}, sources)
    if any(produced(candidate) for candidate in candidates):
        return []
    found: dict[tuple[str, str, str], ConsolidationJob] = {}
    for candidate in _numbered(candidates, produced):
        key = (candidate["candidate_subject"], candidate["candidate_predicate"], candidate["candidate_object"])
        if key in found:
            found[key].source_evidence_cids = sorted({*found[key].source_evidence_cids,
                                                      *candidate["source_evidence_cids"]})
            continue
        found[key] = ConsolidationJob(
            row["tenant_id"], candidate["signature"], candidate["query"], *key,
            list(candidate["source_evidence_cids"]), confidence=row["confidence"], trust_tier=row["trust_tier"],
            sensitivity=row["sensitivity"], access_policy=row["access_policy"], entity_key=candidate["entity_key"],
            user_id=row.get("user_id"))
    return list(found.values())


def _numbered(candidates: list[dict[str, Any]], produced: Any, *, subject_only: bool = False) -> list[dict[str, Any]]:
    """Candidates that, with their name's numeral dropped, are what ``produced`` matches."""
    found = []
    for candidate in candidates:
        subject = _NUMERAL_TAIL.sub("", candidate["candidate_subject"])
        obj = candidate["candidate_object"] if subject_only else _NUMERAL_TAIL.sub("", candidate["candidate_object"])
        if ((subject, obj) != (candidate["candidate_subject"], candidate["candidate_object"]) and produced(
                {**candidate, "candidate_subject": subject, "candidate_object": obj, "entity_key": _entity_key(subject)})):
            found.append(candidate)
    return found


def _numbered_observation_rederivation(obs: Any, source: Any) -> list[dict[str, Any]]:
    """The candidates the synthesizer reads today in place of an observation keyed under a name without its numeral.

    Only a synthesized row ("Entity lives in Perth" under ``entity``) whose live sources no longer yield it and
    yield it under a numbered subject ("Entity 5 lives in Perth", keyed ``entity-5``); one candidate per triple.
    """
    shape = _synthesized(obs)
    if shape is None or not obs.source_evidence_cids:
        return []
    sources = [source(cid) for cid in obs.source_evidence_cids]
    if None in sources:
        return []
    keyed = _observation_produced(obs)
    words = " ".join(re.findall(r"\w+", shape[1].casefold()))
    candidates = _deterministic_candidates({}, sources)
    if any(keyed(candidate) for candidate in candidates):
        return []
    found: dict[tuple[str, str, str], dict[str, Any]] = {}
    for candidate in _numbered(candidates, lambda item: keyed(item) and " ".join(
            re.findall(r"\w+", item["candidate_object"].casefold())) == words, subject_only=True):
        key = (candidate["candidate_subject"], candidate["candidate_predicate"], candidate["candidate_object"])
        cids = {*found.get(key, {}).get("source_evidence_cids", []), *candidate["source_evidence_cids"]}
        found[key] = {**candidate, "source_evidence_cids": sorted(cids)}
    return list(found.values())


def _instant(value: Any) -> datetime | None:
    moment = parse_dt(value)
    return None if moment is None else moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _person_run_reopenings(rows: list[dict[str, Any]], source: Any) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Superseded person "run" rows whose only reviser was a sibling value today's additive rule keeps beside them.

    The person is the first-person user, a row formation typed (``subject_kind``), or a name the owner introduced
    as a person or pet. The row must be at least as trusted as its reviser (revision rank), end exactly where the
    reviser began, and no current peer may hold its value or contradict it. Returns (row, calibration to store with ``subject_kind``).
    """
    kinds: dict[tuple[Any, str], set[Any]] = {}
    for row in rows:
        kind = (row.get("calibration") or {}).get("entity_kind")
        if row["subject"] == "user" and kind and row["status"] in {"active", "superseded"}:
            kinds.setdefault((row.get("user_id"), row["object"]), set()).add(kind)
    by_id = {row["id"]: row for row in rows}

    def slot(row: dict[str, Any]) -> tuple[Any, ...]:
        return (row.get("user_id"), row["subject"], json.dumps(row.get("scope") or {}, sort_keys=True),
                assertion_predicate_key(row["predicate"])[0])

    found = []
    for row in rows:
        calibration = dict(row.get("calibration") or {})
        if (row["status"] != "superseded" or assertion_predicate_key(row["predicate"]) != ("run", False)
                or calibration.get("dependency_erased") or not row["source_evidence_cids"]
                or any(source(cid) is None for cid in row["source_evidence_cids"])):
            continue
        introduced = kinds.get((row.get("user_id"), row["subject"]), set())
        if not subject_is_person(row["subject"], calibration):
            if not introduced or not introduced <= {"person", "pet"}:
                continue
            calibration["subject_kind"] = "person"
        candidate = {**row, "calibration": calibration, "valid_to": None}  # as reopened: its old end hides the clash
        end, start = _instant(row.get("valid_to")), _instant(row["valid_from"])
        # A superseded_by naming no row (a residue withdrawal) is not a sibling revision: no fallback search.
        reviser = by_id.get(row["superseded_by"]) if row.get("superseded_by") else next(
            (peer for peer in rows if end is not None and peer["id"] != row["id"] and slot(peer) == slot(row)
             and _instant(peer["valid_from"]) == end), None)
        # The user replaced it on purpose (MCP supersede, a source edit, a correction): never undone here.
        # A more trusted reviser outranks the row under any cardinality rule: only an equal or lower one is undone.
        if (reviser is None or revision_rank(int(row["trust_tier"])) > revision_rank(int(reviser["trust_tier"]))
                or (reviser.get("calibration") or {}).get("replaces_assertion_id") == row["id"]
                or any(getattr(source(cid), "source_type", None) == "correction"
                       for cid in reviser["source_evidence_cids"])
                or slot(reviser) != slot(row) or assertions_same_value(reviser, candidate)
                or assertions_conflict(reviser, candidate)
                or end not in {None, _instant(reviser["valid_from"]), start + timedelta(microseconds=1)}):
            continue
        if any(peer["status"] in {"active", "contested"} and slot(peer) == slot(row)
               and (assertions_same_value(peer, candidate) or assertions_conflict(peer, candidate)) for peer in rows):
            continue
        found.append((row, calibration))
    return found


_COPULAS = {"is", "are", "was", "were"}


def _regex_read(triple: tuple[str, str, str], text: str) -> bool:
    """Whether the regex extractor's patterns read this triple from the text: a whole copular sentence, or two
    names joined by the predicate. A row a model extractor paraphrased fails this and is never re-judged here."""
    subject, predicate, obj = triple
    words = [r"\W+".join(map(re.escape, part.split())) for part in triple]
    sentences = [part.strip() for line in text.splitlines() for part in re.split(r"(?<=[.!?])\s+", line.strip())]
    if predicate.casefold() in _COPULAS:
        pattern = re.compile(r"(?:the\s+)?{}\s+{}\s+{}[.!?]?".format(*words), re.IGNORECASE)
        return any(pattern.fullmatch(sentence) for sentence in sentences)
    if not (_FACT_ENTITY.fullmatch(subject) and _FACT_ENTITY.fullmatch(obj)):
        return False
    pattern = re.compile(r"(?<!\w){}(?:['’]s?)?\W+{}\W+{}".format(*words), re.IGNORECASE)
    return any(pattern.search(sentence) for sentence in sentences)


def _stale_extraction(triple: tuple[str, str, str], cids: list[str], source: Any, produced: Any) -> bool:
    """The regex extractor read the row from a cited source, and none of its live sources yields it today."""
    sources = [source(cid) for cid in cids]
    if not sources or None in sources or not any(_regex_read(triple, item.content) for item in sources):
        return False  # a lost source is custody handling's; a model-extracted row is not this rule's to judge
    return not any(produced(candidate) for candidate in _deterministic_candidates({}, sources))


def _fact_produced(row: dict[str, Any]) -> Any:
    """Compared as loosely as _regex_read matched: a model's casing, leading article or punctuation is not staleness."""
    def key(subject: str, predicate: str, obj: str) -> tuple[str, ...]:
        return (_entity_key(subject), *(" ".join(re.findall(r"\w+", part.casefold())) for part in (predicate, obj)))
    triple = key(row["subject"], row["predicate"], row["object"])
    return lambda candidate: key(candidate["candidate_subject"], candidate["candidate_predicate"],
                                 candidate["candidate_object"]) == triple


def _observation_produced(obs: Any) -> Any:
    """As the synthesizer keys a candidate: same subject key and topic, and past the subject guard."""
    return lambda candidate: (
        candidate["entity_key"] == obs.subject
        and re.sub(r"\s+", "_", candidate["candidate_predicate"].lower()).strip("_") == obs.topic
        and _observation_candidate_grounded(candidate["candidate_subject"], candidate["candidate_object"]))


def _synthesized(obs: Any) -> tuple[str, str] | None:
    """(subject label, object) when the row reads as the synthesizer's "<label> <topic> <object>" for its own key.

    Observations an agent wrote directly carry other text and stay out of these categories.
    """
    label, found, obj = obs.content.partition(f" {obs.topic.replace('_', ' ')} ")
    return (label, obj) if found and label and obj and _entity_key(label) == obs.subject else None


def _untracked_config_leaf(row: dict[str, Any], source: Any) -> bool:
    """An active configuration.* claim whose every source file, parsed today, holds the key as an untracked leaf.

    The next full re-read retires such a leaf through snapshot reconciliation; this does it now for files never re-read.
    """
    path = (row.get("scope") or {}).get("file")
    if (row.get("status") not in {"active", "contested"} or not row["source_evidence_cids"]
            or (row.get("calibration") or {}).get("projection_kind") != "project_observation"
            or not row["predicate"].startswith("configuration.") or not isinstance(path, str)
            or PurePath(path).suffix.lower() not in _CONFIG_SUFFIXES):
        return False
    for cid in row["source_evidence_cids"]:
        evidence = source(cid)
        data = None if evidence is None else _config_data(_output(evidence, _event(evidence, None)), path)
        leaf = next((parts for parts, _ in _leaves(data) if "configuration." + ".".join(parts) == row["predicate"]),
                    None) if data is not None else None
        if leaf is None or _tracked_config_leaf(data, leaf):
            return False  # unreadable, absent or still tracked: left to the next re-read
    return True


def _erased_pointers(engine: Any, *, erased_only: bool = True) -> set[str]:
    """Distinct ``content_pointer`` values on tombstoned evidence (any evidence without ``erased_only``), every tenant."""
    kind = type(engine).__name__
    found: set[str] = set()
    if kind == "SqliteEngine":
        for path in sorted(Path(engine.root_dir).glob("*.db")):
            conn = sqlite3.connect(path)
            try:
                found.update(row[0] for row in conn.execute(
                    f"SELECT DISTINCT content_pointer FROM evidence WHERE {'erased = 1 AND ' * erased_only}"
                    "COALESCE(content_pointer, '') != ''"))
            except sqlite3.OperationalError:
                continue  # not a store file
            finally:
                conn.close()
    elif kind == "PostgresEngine":
        from mnemosyne.payloads import postgres_pointers

        with engine.connect() as conn, conn.cursor() as cur:
            found.update(postgres_pointers(cur, erased_only=erased_only))
    else:
        found.update(ev.content_pointer for ev in engine.evidence.values()
                     if (ev.erased or not erased_only) and ev.content_pointer)
    return found


class _Hold:
    """On a bucket whose owner has not confirmed every store sharing it is registered: which payloads wait."""

    def __init__(self, object_store: Any, writer: str | None, held: list[str]):
        self.object_store, self.writer, self.held = object_store, writer, held

    def __call__(self, pointer: str) -> bool:
        """Whether ``pointer`` must wait (a store the registry does not know may name it); notes it if so."""
        from mnemosyne.payloads import sole_writer

        if sole_writer(self.object_store, self.writer, pointer):
            return False
        self.held.append(pointer)
        return True


def _erased_objects(engine: Any, object_store: Any, counts: dict[str, int], apply: bool, live_others: set[str],
                    unreadable: list[str], hold: _Hold | None = None) -> None:
    """Erased payloads still readable. Bytes another store sharing the object store holds live stay; while one
    of those stores cannot be read they are counted, not shredded. On an unconfirmed bucket those this store did
    not alone write go on the pending-shred list instead. This store's backups lose them either way."""
    from mnemosyne.backup import _engine_backups, _object_cid, scrub_backup_objects

    backed_up = _engine_backups(engine) is not None
    unneeded: list[str] = []
    waiting: list[str] = []
    for pointer in sorted(_erased_pointers(engine)):
        try:
            present = object_store.exists(pointer)
        except ValueError:
            continue  # not this store's object
        # Gone here, a payload may still sit in a backup; the reference scan runs only when it can matter.
        if not (present or backed_up) or engine.has_live_pointer_reference(pointer):
            continue
        unneeded.append(pointer)
        if present and _object_cid(pointer) not in live_others:
            counts["erased_objects"] += 1
            if unreadable:
                continue
            if hold is not None and hold(pointer):
                waiting.append(pointer)
            elif apply:
                object_store.shred(pointer)
    if apply and waiting:
        from mnemosyne.payloads import record_pending_shreds

        record_pending_shreds(object_store, waiting, [])
    counts["backup_erased_objects"] += scrub_backup_objects(engine, unneeded, apply=apply)


def _pending_shreds(engine: Any, object_store: Any, counts: dict[str, int], apply: bool, live_others: set[str],
                    unreadable: list[str], hold: _Hold | None = None) -> None:
    """Retry the pending-shred list: shred what no live row of any store names; a payload one names leaves the
    list unshredded. While a store sharing the object store cannot be read every entry stays (and is counted);
    on an unconfirmed bucket so does every entry whose bytes this store did not alone write."""
    from mnemosyne.backup import _object_cid

    pending = getattr(object_store, "pending_shreds", None)
    for key, pointer in sorted(pending().items()) if pending is not None else ():
        counts["pending_shreds"] += 1
        if unreadable or (not apply and hold is None):
            continue
        try:
            present = object_store.exists(pointer)
        except ValueError:
            continue  # another kind of store's payload (encrypted or not) in this folder: left, counted, for its own
        named = engine.has_live_pointer_reference(pointer) or _object_cid(pointer) in live_others
        if present and not named and hold is not None and hold(pointer):
            continue
        if not apply:
            continue
        if present and not named:
            object_store.shred(pointer)
        object_store.clear_pending_shred(key)


_ORPHAN_GRACE_SECONDS = 3600  # ingestion writes the payload before its row: a young unnamed payload may be in flight


def _orphaned_objects(engine: Any, object_store: Any, counts: dict[str, int], apply: bool, others: set[str],
                      unreadable: list[str], *, shred: bool) -> None:
    """Payloads in the object store (a directory or an S3 bucket) that no store sharing it names.

    Erased ones belong to erased_objects. ``others`` are the cids other stores name; while one of them cannot be
    read (``unreadable``) any payload might be its, so none is counted or shredded.
    """
    from mnemosyne.backup import _object_cid, scrub_discarded_objects

    referenced = {cid for pointer in _erased_pointers(engine, erased_only=False) if (cid := _object_cid(pointer))}
    orphans: list[str] = []
    if hasattr(object_store, "object_cids") and not unreadable:
        now = time.time()
        for cid, modified in object_store.object_cids():
            if cid in referenced or cid in others or now - modified <= _ORPHAN_GRACE_SECONDS:
                continue
            uri = object_store.uri_prefix + cid
            if object_store.exists(uri):  # an encrypted payload whose key is shredded is already unreadable
                orphans.append(uri)
    counts["orphaned_objects"] += len(orphans)
    if shred:  # a bucket's orphans only with every_bucket_store_registered: no neighbour scan backs its registry
        for uri in orphans:
            object_store.shred(uri)
    counts["backup_orphaned_objects"] += scrub_discarded_objects(engine, referenced=referenced, apply=apply)


def _stale_temp_files(engine: Any, runtime_state: Any, counts: dict[str, int], files: dict, apply: bool) -> None:
    """Older than 60 s, so a save in progress is never touched; old runtime saves used mkstemp's 8 random chars."""
    found: list[Path] = []
    root = getattr(engine, "root_dir", None) or (Path(engine.store_path).parent if getattr(engine, "store_path", None) else None)
    if root is not None and Path(root).is_dir():
        found += Path(root).glob(".passage_bm25_*.mnpb.*.tmp")
    path = getattr(runtime_state, "path", None)
    if path is not None and Path(path).parent.is_dir():
        pattern = re.compile(re.escape(Path(path).name) + r"(\.tmp|[a-z0-9_]{8})")
        found += [item for item in Path(path).parent.iterdir() if pattern.fullmatch(item.name)]
    for item in found:
        try:
            if time.time() - item.stat().st_mtime <= 60:
                continue
            counts["stale_temp_files"] += 1
            files[item.name] = item.stat().st_size
            if apply:
                item.unlink(missing_ok=True)
                files[item.name] = 0
        except FileNotFoundError:
            continue


def _single_source_gist(metadata: Any) -> bool:
    summary = metadata.get("summary") if isinstance(metadata, dict) else None
    if not isinstance(summary, dict) or is_retired_summary_metadata(metadata):
        return False
    return len(set(summary.get("source_evidence_cids") or metadata.get("source_evidence_cids") or [])) == 1


def _retired_gist(metadata: dict[str, Any]) -> dict[str, Any]:
    now = datetime.now(UTC).isoformat()
    return {"summary": {**metadata["summary"], "status": "retired", "retired_at": now, "retired_by": REQUESTED_BY}}


def _cadence_killed(kind: str, status: str, last_error: str | None) -> bool:
    return kind == "consolidate_evidence" and status == "dead" and bool(_CADENCE_REFUSAL.fullmatch(last_error or ""))


def _unscrubbed_metadata(metadata: Any) -> bool:
    return (metadata or {}) != erased_metadata(metadata)


def _erasure_ids(propagated_rows: Iterable[Any]) -> dict[str, set[str]]:
    """Ids a past forget retracted; older versions emptied their sources, so only the log links them."""
    ids: dict[str, set[str]] = {table: set() for table in _PROPAGATED}
    for propagated in propagated_rows:
        if isinstance(propagated, dict):
            for table, key in _PROPAGATED.items():
                ids[table].update(str(item) for item in propagated.get(key) or [])
    return ids


def _unnamed_prose_claim(row: dict[str, Any]) -> bool:
    calibration = row.get("calibration") or {}
    return (row.get("status") in {"active", "contested"} and calibration.get("projection_kind") == "project_observation"
            and calibration.get("observation_kind") == "reported_fact" and not _named_subject(row.get("subject") or ""))


def _scan_prose_claims(engine: Any, tenant_id: str, branch: str, ids: list[str]) -> list[tuple[str, str, dict[str, Any]]]:
    rows = [row for start in range(0, len(ids), 4096)
            for row in engine.knowledge_source_batch(tenant_id, branch, ids=ids[start:start + 4096], limit=4096)]
    return [(tenant_id, branch, row) for row in rows if _unnamed_prose_claim(row)]


def _withdraw_prose_claims(
    engine: Any, rows: Iterable[tuple[str, str, dict[str, Any]]], *, reason: str = "prose-subject"
) -> None:
    """Supersede the claim and close its edge, as project observation reconciliation does; history stays."""
    now = datetime.now(UTC)
    for tenant_id, branch, row in rows:
        valid_from = parse_dt(row["valid_from"])
        valid_to = max(now, valid_from + timedelta(microseconds=1))
        # A stable pointer to no row, naming the withdrawal (the audit event carries the reason); a UUID, which
        # Postgres's superseded_by column requires.
        engine.upsert_assertion(Assertion.from_dict({**row, "status": "superseded", "valid_to": valid_to.isoformat(),
                                                     "superseded_by": str(uuid5(NAMESPACE_URL, f"{REQUESTED_BY}:{reason}"))}),
                                branch=branch)
        engine.record_audit_event(tenant_id, "consolidation", "withdraw_assertion", row["id"],
                                  {"branch": branch, "reason": reason, "source_evidence_cids": row["source_evidence_cids"]},
                                  source=REQUESTED_BY, trust_tier=row["trust_tier"])
        if (row.get("calibration") or {}).get("projection_kind") != "project_observation":
            continue  # upsert_assertion already closed the fact's own edge; only projections key theirs by id
        engine.add_relation(Relation(tenant_id, row["subject"], row["predicate"], row["object"], branch=branch,
            valid_from=valid_from, valid_to=valid_to, source_evidence_cids=row["source_evidence_cids"],
            access_policy=row["access_policy"], id=str(uuid5(NAMESPACE_URL, "project-observation-relation:" + row["id"]))),
            branch=branch)


def _forget_again(engine: Any, rows: Iterable[tuple[str, str, str]]) -> None:
    for tenant_id, branch, cid in rows:
        engine.forget(tenant_id, cid, branch, requested_by=REQUESTED_BY)


def _retire_gists(engine: Any, rows: Iterable[tuple[str, str, str, dict[str, Any]]]) -> None:
    for tenant_id, branch, cid, metadata in rows:
        engine.update_evidence_metadata(
            tenant_id, cid, _retired_gist(metadata), branch=branch, actor="consolidation", source=REQUESTED_BY
        )


def _runtime_queue(runtime_state: Any, counts: dict[str, int], apply: bool) -> None:
    """The JSON / runtime-state queue: complete jobs are dropped by ``to_dict`` on save."""
    queue = runtime_state.load_queue()
    finished = [job for job in queue.jobs.values() if job.status == "complete" or job.result is not None]
    killed = [job for job in queue.jobs.values() if _cadence_killed(job.kind, job.status, job.last_error)]
    counts["finished_jobs"] += len(finished)
    counts["cadence_killed_jobs"] += len(killed)
    if apply and (finished or killed):
        for job in finished:
            job.result = None
        for job in killed:
            job.status, job.attempts, job.last_error, job.updated_at = "queued", 0, None, datetime.now(UTC)
        runtime_state.save_queue(queue)


# --- SQLite: every <tenant>.db plus system.db under the store root ------------------------------

_SQLITE_UNSCRUBBED = {
    "assertions": "status = 'retracted' AND source_evidence_cids = '[]' AND NOT (subject = '[erased]' "
    "AND predicate = 'erased' AND object = '[erased]' AND scope = '{}' AND calibration = :calibration)",
    "relations": "source_evidence_cids = '[]' AND valid_to IS NOT NULL "
    "AND NOT (source = '[erased]' AND predicate = 'erased' AND target = '[erased]')",
}
_SQLITE_SCRUB = {
    "assertions": "subject = '[erased]', predicate = 'erased', object = '[erased]', scope = '{}', calibration = :calibration",
    "relations": "source = '[erased]', predicate = 'erased', target = '[erased]'",
}


def _sqlite(engine: Any, counts: dict[str, int], files: dict, apply: bool, skip_compaction: bool) -> None:
    for path in sorted(Path(engine.root_dir).glob("*.db")):
        conn = sqlite3.connect(path, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            configure_connection(conn)
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'evidence'").fetchone() is None:
                continue  # not a store file
            _sqlite_file(engine, conn, path, counts, files, apply, skip_compaction)
        finally:
            conn.close()


def _sqlite_file(
    engine: Any, conn: sqlite3.Connection, path: Path, counts: dict[str, int], files: dict, apply: bool,
    skip_compaction: bool,
) -> None:
    erased = [(row["tenant_id"], row["branch"], row["cid"]) for row in conn.execute(
        "SELECT tenant_id, branch, cid, content, embedding, metadata FROM evidence WHERE erased = 1").fetchall()
        if row["content"] or row["embedding"] is not None or _unscrubbed_metadata(json.loads(row["metadata"] or "{}"))]
    gists = [
        (row["tenant_id"], row["branch"], row["cid"], metadata)
        for row in conn.execute(
            "SELECT tenant_id, branch, cid, metadata FROM evidence "
            "WHERE source_type = 'consolidation-summary' AND erased = 0 AND retired_at IS NULL").fetchall()
        if _single_source_gist(metadata := json.loads(row["metadata"] or "{}"))
    ]
    ids = _erasure_ids(json.loads(row["record"]).get("propagated") for row in conn.execute("SELECT record FROM deletion_log"))
    calibration = {"calibration": json_text(_SCRUBBED_CALIBRATION)}
    unscrubbed = {
        table: [row[0] for row in conn.execute(
            f"SELECT rowid, id FROM {table} WHERE {where}", calibration) if row[1] in ids[table]]
        for table, where in _SQLITE_UNSCRUBBED.items()
    }
    preferences = []
    for row in conn.execute("SELECT rowid, id, record FROM preferences").fetchall():
        pref = Preference.from_dict(json.loads(row["record"]))
        if row["id"] in ids["preferences"] and pref.status == "retracted" and not pref.source_evidence_cids and (
            pref.statement, pref.scope, pref.exceptions) != ("[erased]", {}, {}):
            pref.statement, pref.scope, pref.exceptions = "[erased]", {}, {}
            preferences.append((json_text(pref.to_dict()), row["rowid"]))
    killed = [row["id"] for row in conn.execute(
        "SELECT id, kind, status, last_error FROM runtime_jobs WHERE status = 'dead'").fetchall()
        if _cadence_killed(row["kind"], row["status"], row["last_error"])]
    candidates: dict[tuple[str, str], list[str]] = {}
    for row in conn.execute(
            "SELECT tenant_id, branch, id, subject FROM assertions WHERE status IN ('active', 'contested') "
            "AND json_extract(calibration, '$.projection_kind') = 'project_observation' "
            "AND json_extract(calibration, '$.observation_kind') = 'reported_fact'"):
        if not _named_subject(row["subject"]):
            candidates.setdefault((row["tenant_id"], row["branch"]), []).append(row["id"])
    prose = [item for (tenant_id, branch), ids in candidates.items()
             for item in _scan_prose_claims(engine, tenant_id, branch, ids)]
    counts["unnamed_prose_claims"] += len(prose)
    counts["erased_rows"] += len(erased)
    counts["single_source_gists"] += len(gists)
    counts["unscrubbed_erasures"] += sum(map(len, unscrubbed.values())) + len(preferences)
    counts["embedding_cache_rows"] += conn.execute("SELECT COUNT(*) FROM embedding_cache").fetchone()[0]
    counts["finished_jobs"] += conn.execute(
        "SELECT COUNT(*) FROM runtime_jobs WHERE status = 'complete' OR result IS NOT NULL").fetchone()[0]
    counts["cadence_killed_jobs"] += len(killed)
    counts["sqlite_free_pages"] += conn.execute("PRAGMA freelist_count").fetchone()[0]
    files[path.name] = _sqlite_bytes(path)
    if not apply:
        return
    _forget_again(engine, erased)
    _retire_gists(engine, gists)
    _withdraw_prose_claims(engine, prose)
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table, rowids in unscrubbed.items():
            conn.executemany(f"UPDATE {table} SET {_SQLITE_SCRUB[table]} WHERE rowid = :rowid",
                             [{**calibration, "rowid": rowid} for rowid in rowids])
        conn.executemany("UPDATE preferences SET record = ? WHERE rowid = ?", preferences)
        conn.execute("DELETE FROM embedding_cache")
        conn.execute("DELETE FROM runtime_jobs WHERE status = 'complete'")
        conn.execute("UPDATE runtime_jobs SET result = NULL WHERE result IS NOT NULL")
        conn.executemany(
            "UPDATE runtime_jobs SET status = 'queued', attempts = 0, last_error = NULL, updated_at = ? WHERE id = ?",
            [(datetime.now(UTC).isoformat(), job_id) for job_id in killed])
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    if skip_compaction:
        return
    # Deleted FTS terms and freed pages keep the old text until rewritten; the WAL keeps the old frames.
    conn.execute("INSERT INTO evidence_fts(evidence_fts) VALUES('rebuild')")
    conn.execute("VACUUM")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    files[path.name] = _sqlite_bytes(path)


def _sqlite_bytes(path: Path) -> int:
    return sum(item.stat().st_size for item in (path, Path(f"{path}-wal")) if item.exists())


# --- Local JSON store ---------------------------------------------------------------------------


def _local(engine: Any, counts: dict[str, int], apply: bool) -> None:
    rows = list(engine.evidence.values())
    erased = [(ev.tenant_id, ev.branch, ev.cid) for ev in rows
              if ev.erased and (ev.content or ev.embedding is not None or _unscrubbed_metadata(ev.metadata))]
    gists = [
        (ev.tenant_id, ev.branch, ev.cid, ev.metadata)
        for ev in rows
        if not ev.erased and ev.retired_at is None and ev.source_type == "consolidation-summary"
        and _single_source_gist(ev.metadata)
    ]
    ids = _erasure_ids(entry.get("propagated") for entry in engine.deletion_log)
    assertions = [
        key for key, item in engine.assertions.items()
        if item.id in ids["assertions"] and item.status == "retracted" and not item.source_evidence_cids
        and (item.subject, item.predicate, item.object, item.scope, item.calibration)
        != ("[erased]", "erased", "[erased]", {}, _SCRUBBED_CALIBRATION)
    ]
    relations = [
        key for key, item in engine.relations.items()
        if item.id in ids["relations"] and item.valid_to is not None and not item.source_evidence_cids
        and (item.source, item.predicate, item.target) != ("[erased]", "erased", "[erased]")
    ]
    preferences = [
        item for item in engine.preferences.values()
        if item.id in ids["preferences"] and item.status == "retracted" and not item.source_evidence_cids
        and (item.statement, item.scope, item.exceptions) != ("[erased]", {}, {})
    ]
    counts["erased_rows"] += len(erased)
    counts["single_source_gists"] += len(gists)
    counts["unscrubbed_erasures"] += len(assertions) + len(relations) + len(preferences)
    prose = [(item.tenant_id, item.branch, row) for item in list(engine.assertions.values())
             if _unnamed_prose_claim(row := item.to_dict())]
    counts["unnamed_prose_claims"] += len(prose)
    if not apply:
        return
    _forget_again(engine, erased)
    _retire_gists(engine, gists)
    _withdraw_prose_claims(engine, prose)
    if not (assertions or relations or preferences):
        return
    with engine._lock:
        # Same values forget writes; re-assigning re-indexes the scrubbed subject/source.
        for key in assertions:
            item = engine.assertions[key]
            item.subject = item.object = "[erased]"
            item.predicate, item.scope, item.calibration = "erased", {}, dict(_SCRUBBED_CALIBRATION)
            engine.assertions[key] = item
        for key in relations:
            item = engine.relations[key]
            item.source = item.target = "[erased]"
            item.predicate = "erased"
            engine.relations[key] = item
        for item in preferences:
            item.statement, item.scope, item.exceptions = "[erased]", {}, {}
        engine._persist()


# --- PostgreSQL (run as the admin or consolidator role) -----------------------------------------

_PG_UNSCRUBBED = {
    "assertions": (
        "status = 'retracted' AND source_evidence_cids = '{}' AND NOT (subject = '[erased]' AND predicate = 'erased' "
        "AND object = '[erased]' AND scope = '{}'::jsonb AND calibration = %(calibration)s "
        "AND lexeme IS NULL AND embedding IS NULL)",
        "subject = '[erased]', predicate = 'erased', object = '[erased]', scope = '{}'::jsonb, "
        "calibration = %(calibration)s, lexeme = NULL, embedding = NULL, embedding_partition = 'none'",
    ),
    "relations": (
        "source_evidence_cids = '{}' AND valid_to IS NOT NULL "
        "AND NOT (source = '[erased]' AND predicate = 'erased' AND target = '[erased]')",
        "source = '[erased]', predicate = 'erased', target = '[erased]'",
    ),
    "preferences": (
        "status = 'retracted' AND source_evidence_cids = '{}' "
        "AND NOT (statement = '[erased]' AND scope = '{}'::jsonb AND exceptions = '{}'::jsonb)",
        "statement = '[erased]', scope = '{}'::jsonb, exceptions = '{}'::jsonb",
    ),
}


def _postgres(engine: Any, counts: dict[str, int], apply: bool) -> None:
    from mnemosyne.postgres_engine import _bytes_to_cid

    with engine.connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id::text, name FROM tenants ORDER BY name")
        tenants = cur.fetchall()
    for db_tenant_id, tenant_id in tenants:
        with engine.connect() as conn, conn.cursor() as cur:
            engine._set_tenant(cur, db_tenant_id)
            cur.execute(
                "SELECT branch, cid, COALESCE(content, '') <> '' OR embedding IS NOT NULL, metadata "
                "FROM evidence WHERE tenant_id = %s AND erased", (db_tenant_id,))
            erased = [(tenant_id, branch, _bytes_to_cid(cid)) for branch, cid, residue, metadata in cur.fetchall()
                      if residue or _unscrubbed_metadata(metadata)]
            cur.execute(
                "SELECT branch, cid, metadata FROM evidence WHERE tenant_id = %s AND NOT erased "
                "AND source_type = 'consolidation-summary' AND retired_at IS NULL", (db_tenant_id,))
            gists = [(tenant_id, branch, _bytes_to_cid(cid), metadata) for branch, cid, metadata in cur.fetchall()
                     if _single_source_gist(metadata)]
            cur.execute("SELECT propagated FROM deletion_log WHERE tenant_id = %s", (db_tenant_id,))
            ids = _erasure_ids(row[0] for row in cur.fetchall())
            params = {"tenant": db_tenant_id, "calibration": engine._jsonb(_SCRUBBED_CALIBRATION)}
            for table, (where, scrub) in _PG_UNSCRUBBED.items():
                scope = {**params, "ids": sorted(ids[table])}
                sql = f"FROM {table} WHERE tenant_id = %(tenant)s AND id::text = ANY(%(ids)s) AND {where}"
                cur.execute(f"SELECT COUNT(*) {sql}", scope)
                counts["unscrubbed_erasures"] += cur.fetchone()[0]
                if apply:
                    cur.execute(f"UPDATE {table} SET {scrub} WHERE id IN (SELECT id {sql})", scope)
            cur.execute("SELECT COUNT(*) FROM runtime_jobs WHERE tenant_id = %s AND (status = 'complete' OR result IS NOT NULL)",
                        (db_tenant_id,))
            counts["finished_jobs"] += cur.fetchone()[0]
            cur.execute("SELECT id, kind, status, last_error FROM runtime_jobs WHERE tenant_id = %s AND status = 'dead'",
                        (db_tenant_id,))
            killed = [row[0] for row in cur.fetchall() if _cadence_killed(*row[1:])]
            cur.execute(
                "SELECT branch, id::text, subject FROM assertions WHERE tenant_id = %s AND status IN ('active', 'contested') "
                "AND calibration->>'projection_kind' = 'project_observation' "
                "AND calibration->>'observation_kind' = 'reported_fact'", (db_tenant_id,))
            candidates: dict[str, list[str]] = {}
            for branch, assertion_id, subject in cur.fetchall():
                if not _named_subject(subject):
                    candidates.setdefault(branch, []).append(assertion_id)
            if apply:
                cur.execute("DELETE FROM runtime_jobs WHERE tenant_id = %s AND status = 'complete'", (db_tenant_id,))
                cur.execute("UPDATE runtime_jobs SET result = NULL WHERE tenant_id = %s AND result IS NOT NULL",
                            (db_tenant_id,))
                cur.execute("UPDATE runtime_jobs SET status = 'queued', attempts = 0, last_error = NULL, updated_at = now() "
                            "WHERE id = ANY(%s)", (killed,))
        counts["erased_rows"] += len(erased)
        counts["single_source_gists"] += len(gists)
        counts["cadence_killed_jobs"] += len(killed)
        prose = [item for branch, ids in candidates.items() for item in _scan_prose_claims(engine, tenant_id, branch, ids)]
        counts["unnamed_prose_claims"] += len(prose)
        if apply:
            _forget_again(engine, erased)
            _retire_gists(engine, gists)
            _withdraw_prose_claims(engine, prose)

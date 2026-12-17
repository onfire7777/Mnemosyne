"""Shared custody, derived-erasure, privacy-backfill, observation, and knowledge-page helpers."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, fields, replace
from datetime import datetime
from functools import lru_cache
from heapq import heappop, heappush
from types import SimpleNamespace
from typing import Any, Literal

from mnemosyne.access_policy import (
    same_access_policy,
    AccessDecision,
    apply_text_redactions,
    evidence_expiry_deadline,
    may_embed_item,
    may_read_item,
    merge_access_policies,
    validate_access_policy,
    vector_partition_for_item,
)
from mnemosyne.cid_lists import intern_cids
from mnemosyne.erasure_ids import (
    audit_custody_names, audit_source_key, build_erasure_placeholder_map, erasure_deletion_record_id,
    redact_erased_cids, rekey_audit_custody, redact_source_audit_payload, PAGE_AUDIT_OPS,
)
from mnemosyne.ids import new_id, uuid_or_none
from mnemosyne.knowledge_pages import (
    AcyclicCustodyViolation,
    CustodyInvalidError,
    CustodyNotFoundError,
    KnowledgePage,
    KnowledgePageConflict,
    page_visible_to,
    render_knowledge_page_markdown,
    knowledge_page_sources,
    scrub_automatic_pages,
    validate_knowledge_page_path,
)
from mnemosyne.mental_model_storage import cited_cids, invalidate_record, record_affected
from mnemosyne.models import Hit, Relation, dt_to_json, iso_utc, parse_dt, utc_now
from mnemosyne.observations import (
    Observation,
    ObservationConflict,
    apply_synthesis_standing,
    compute_dynamic_standing,
    compute_independent_source_count,
    reconcile_observation,
    verify_observation_proof_quotes,
)
from mnemosyne.privacy import ErasureMode
from mnemosyne._measurements import finite_vector as _finite_vector
from mnemosyne.retrieval import (
    _citation_page,
    _item_field,
    EVIDENCE_LINEAGE_KEYS,
    EmbeddingScope,
    derived_source_cids,
    is_retired_summary_metadata,
    projection_sources_readable,
    source_embedding_partition,
    stored_vector_stale,
    trim_derived_source_cids,
)
from mnemosyne.standing import SELF_GENERATED_CEILING, standing_erasure_cascade_report


def _int_or_default(value: Any, *, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def metadata_source_cids(metadata: Mapping[str, Any]) -> set[str]:
    sources, _ = derived_source_cids({"metadata": metadata})
    return set(sources)


def trim_metadata_source_cids(
    metadata: Mapping[str, Any],
    affected_cids: set[str],
    *,
    source_type: str = "",
) -> dict[str, Any]:
    return trim_derived_source_cids(
        dict(metadata or {}), affected_cids, source_type=source_type
    )


#: Structural, non-text metadata a tombstone keeps. An allowlist because free
#: text (ocr_text, caption, derived_text, tool_observation, resource, ...) can
#: sit under any key.
ERASED_METADATA_KEYS = (
    "embedding_partition",
    "reality_class",
    "memory_role",
    "workspace",
    "reply_to_cid",
    "reply_cid",
    "derived_text_sources",
    "modality",
    "media_type",
    # Postgres keeps external ids here, not in columns; its erased-replay guard
    # rebuilds the user-scoped cid from _external_user_id.
    "_external_tenant_id",
    "_external_user_id",
    "_external_session_id",
)
_ERASED_METADATA_CID_LISTS = (
    "source_evidence_cids",
    "source_summary_cids",
    "child_summary_cids",
)


def erased_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    """The metadata a tombstoned evidence row keeps: structural keys and lineage cids only."""
    md = metadata if isinstance(metadata, Mapping) else {}
    kept: dict[str, Any] = {key: md[key] for key in ERASED_METADATA_KEYS if key in md}
    if isinstance(md.get("source_evidence_cid"), str):
        kept["source_evidence_cid"] = md["source_evidence_cid"]
    for key in _ERASED_METADATA_CID_LISTS:
        if isinstance(md.get(key), list):
            kept[key] = [item for item in md[key] if isinstance(item, str)]
    return kept


def derived_evidence_forget_plan(
    cid: str,
    candidates: Iterable[tuple[str, Mapping[str, Any]]],
    *,
    legal_blind: bool = False,
    source_types: Mapping[str, str] | None = None,
    byte_keys: bool = False,
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Compute transitive derived-evidence erasure and surviving-source metadata trims."""
    # Walk in storage order. Only revisit earlier dependents when a parent disappears.
    # A heap keeps the original sweep order of the public erasure receipt even for cycles.
    types = source_types or {}
    affected = {cid}
    malformed: set[str] = set()
    aliases: dict[str, str] = {}
    erased = []
    retained = {}
    children: dict[str, list[int]] = {}
    waiting: list[tuple[str, Mapping[str, Any]]] = []
    remaining: list[int] = []
    pending: list[tuple[int, int]] = []

    def revoke(key, metadata, has_support, sweep, position):
        # Verbatim digests and jointly ratified proposals cannot lose even one input.
        if has_support and not legal_blind and key not in malformed and types.get(key) != "ratified-proposal":
            summary = metadata.get("summary")
            if not (isinstance(summary, Mapping) and summary.get("kind") == "session_digest"):
                retained[key] = metadata
                return
        affected.add(key)
        erased.append(key)
        retained.pop(key, None)
        for index in children.pop(key, ()):
            remaining[index] -= 1
            heappush(pending, (sweep + (index <= position), index))

    for item, metadata in candidates:
        key = str(item)
        parents, valid = derived_source_cids({"metadata": metadata}, for_erasure=True)
        if key in affected or not parents:
            continue
        if not valid:
            malformed.add(key)
        sources = set(parents)
        if byte_keys:
            # PostgreSQL stores binary ids but historical JSON can cite the same
            # bytes in upper case or with a cidv1 prefix. Count that parent once.
            for parent in parents:
                raw = cid_bytes_or_none(parent)
                if raw is not None and (canonical := raw.hex()) != parent:
                    aliases[parent] = canonical
                    sources.discard(parent)
                    sources.add(canonical)
        if not affected.isdisjoint(sources):
            sources.difference_update(affected)
            revoke(key, metadata, bool(sources), 0, len(waiting))
            if key in affected:
                continue
        for parent in sources:
            children.setdefault(parent, []).append(len(waiting))
        waiting.append((key, metadata))
        remaining.append(len(sources))
    while pending:
        sweep, index = heappop(pending)
        key, metadata = waiting[index]
        if key not in affected:
            revoke(key, metadata, remaining[index] > 0, sweep, index)
    if aliases and retained:
        affected.update(alias for alias, parent in aliases.items() if parent in affected)
    return erased, {key: trim_metadata_source_cids(meta, affected, source_type=types.get(key, ""))
                    for key, meta in retained.items()}


def prepare_evidence_erasure(
    cid: str, candidates: Iterable[tuple[str, dict, str]], mode: ErasureMode, requested_by: str,
    *, byte_keys: bool = False,
):
    """Plan cascades and audit exactly the records changed, in storage order."""
    rows, types = {}, {}
    for key, metadata, source_type in candidates:
        if isinstance(metadata, dict) and not EVIDENCE_LINEAGE_KEYS.isdisjoint(metadata):
            rows[key], types[key] = metadata, source_type
    erased, retained = derived_evidence_forget_plan(
        cid, rows.items(), legal_blind=mode is ErasureMode.HARD_DELETE_LEGAL and requested_by == "legal",
        source_types=types, byte_keys=byte_keys,
    )
    cascade = standing_erasure_cascade_report(
        source_cid=cid, erasure_mode=mode.value, affected_cids={cid, *erased, *retained},
        erased_derived_cids=erased,
        retained_metadata_by_cid={key: {**meta, "source_type": types[key]} for key, meta in retained.items()},
        metadata_by_cid={key: {**rows[key], "source_type": types[key]} for key in (*erased, *retained)},
    )
    return erased, retained, cascade


class ErasureLog:
    """Keep one set of placeholders per hard delete. The caller gets the original propagation report."""

    def __init__(self, tenant, owner, cid, affected, propagated, branch, mode):
        self.affected = affected
        self.branch = branch
        self.projections = {ident for key in (
            "retracted_assertions", "trimmed_assertions", "expired_relations", "trimmed_relations",
            "retracted_preferences", "trimmed_preferences",
        ) for ident in propagated[key]}
        self.observations = set(propagated["retracted_observations"])
        self.pages = set(propagated["erased_knowledge_pages"])
        self.record_cid = self.target = cid
        self.propagated = propagated
        self.placeholders = {}
        if mode is ErasureMode.HARD_DELETE_LEGAL:
            self.placeholders = build_erasure_placeholder_map(affected, tenant)
            self.propagated = redact_erased_cids(propagated, self.placeholders)
            self.target = self.placeholders[cid]
            self.record_cid = erasure_deletion_record_id(cid, tenant, owner or "")

    def audit_keys(self):
        """Lossless prefilter for small cascades of hex IDs. Otherwise inspect the full history.

        SQL stores must also inspect escaped JSON and normalize whitespace and case
        for byte-key aliases. The parsed record always decides whether to redact.
        """
        keys = self.affected | self.projections | self.observations | self.pages
        if len(keys) > 12 or any(not isinstance(k, str) or not k or k.strip("0123456789abcdefABCDEF-") for k in keys):
            return ()
        return tuple(k.lower() for k in keys)

    def scrub(self, row):
        diff = row.get("diff") or {}
        original = diff.get("_migrated_record")
        event = original if isinstance(original, Mapping) else row
        op = event.get("op", "")
        if op == "forget" or event.get("branch", self.branch) != self.branch or diff.get("branch", self.branch) != self.branch:
            return row
        target = str(event.get("target_id") or diff.get("target_id") or "")
        if op in PAGE_AUDIT_OPS:
            hit = event.get("page_id", target) in self.pages
        elif "observation" in op:
            hit = event.get("observation_id", target) in self.observations
        elif op.startswith("append_evidence") or op in {
            "update_evidence_metadata", "backfill_evidence_privacy", "retier_evidence_trust",
        }:
            hit = audit_source_key(target, self.affected) in self.affected
        else:
            hit = target in self.projections
        if hit and ("observation" in op or op in PAGE_AUDIT_OPS):
            fields = ("subject", "topic", "title", "path", "reason")
            if any(key in row for key in fields):
                row = {key: value for key, value in row.items() if key not in fields}
        # Local observations can have just envelope fields, with no previous payload.
        if not diff and "observation_id" in row:
            return row if row.get("diff") == {} else {**row, "diff": {}}
        clean = redact_source_audit_payload(diff, self.affected, target_affected=hit, branch=self.branch)
        return row if clean is diff or clean == row.get("diff") else {**row, "diff": clean}

    def redact(self, row, *, audit=False):
        cleaned = self.scrub(row) if audit else row
        if not self.placeholders:
            return cleaned
        redacted = redact_erased_cids(cleaned, self.placeholders, rekey=new_id)
        # Erasing a working snapshot also erases the evidence list used to identify its digests.
        if cleaned is not row and audit_custody_names(row, self.placeholders):
            redacted = rekey_audit_custody(redacted, new_id())
        return row if redacted == row else redacted

    def entry(self, tenant, actor, mode):
        return {"id": new_id(), "tenant_id": tenant, "evidence_cid": self.record_cid,
                "requested_by": actor, "erasure_mode": mode.value, "propagated": self.propagated,
                "at": utc_now().isoformat()}


def relation_windows_overlap(left: Relation, right: Relation) -> bool:
    """Return whether two half-open relation validity windows overlap."""
    return (left.valid_to is None or right.valid_from < left.valid_to) and (
        right.valid_to is None or left.valid_from < right.valid_to
    )


def merge_relation_state(
    target: Relation,
    incoming: Relation,
    *,
    union_sources: Callable[[Any, Any], list[Any]] | None = None,
) -> None:
    """Reinforce one overlapping semantic relation without widening policy."""
    target.confidence = max(target.confidence, incoming.confidence)
    target.valid_from = min(target.valid_from, incoming.valid_from)
    target.valid_to = (
        None
        if target.valid_to is None or incoming.valid_to is None
        else max(target.valid_to, incoming.valid_to)
    )
    if union_sources is not None:
        target.source_evidence_cids = union_sources(
            target.source_evidence_cids, incoming.source_evidence_cids
        )
    else:
        target.source_evidence_cids = intern_cids(
            sorted(set(list(target.source_evidence_cids) + list(incoming.source_evidence_cids)))
        )
    target.access_policy = merge_access_policies(
        [target.access_policy, incoming.access_policy],
        tenant_id=target.tenant_id,
    )


def merge_relation_overlap_component(
    incoming: Relation,
    peers: list[Relation],
    *,
    union_sources: Callable[[Any, Any], list[Any]] | None = None,
) -> tuple[Relation | None, list[Relation]]:
    """Fold every transitively overlapping peer into one deterministic winner."""
    # A later expiry or a different justification cannot stand in for the older edge.
    remaining = sorted((p for p in peers if p.status == incoming.status and p.expired_at == incoming.expired_at
                        and p.justification_id == incoming.justification_id), key=lambda item: (item.valid_from, item.id))
    component: list[Relation] = []
    expanded = copy.deepcopy(incoming)
    while remaining:
        pending: list[Relation] = []
        matched = False
        for peer in remaining:
            same_record = (
                peer.id == incoming.id
                and peer.valid_from == incoming.valid_from
                and peer.valid_to == incoming.valid_to
            )
            if same_record or relation_windows_overlap(peer, expanded):
                merge_relation_state(expanded, peer, union_sources=union_sources)
                component.append(peer)
                matched = True
            else:
                pending.append(peer)
        if not matched:
            break
        remaining = pending
    if not component:
        return None, []

    winner = min(component, key=lambda item: (item.valid_from, item.id))
    for peer in component:
        if peer is not winner:
            merge_relation_state(winner, peer, union_sources=union_sources)
    merge_relation_state(winner, incoming, union_sources=union_sources)
    return winner, [peer for peer in component if peer is not winner]


def normalise_privacy_tags(pii_tags: list[str]) -> list[str]:
    return sorted({str(tag).strip().lower() for tag in pii_tags if str(tag).strip()})


def privacy_backfill_access_policy(
    access_policy: Mapping[str, Any],
    *,
    tenant_id: str,
    pii_tags: list[str],
    target_sensitivity: int,
    owner_principal: str | None = None,
) -> dict[str, Any]:
    policy = dict(access_policy or {})
    if owner_principal and not policy.get("allow_principals"):
        policy["allow_principals"] = [owner_principal]
    if pii_tags:
        policy["data_class"] = "pii"
        policy["max_sensitivity"] = max(
            _int_or_default(policy.get("max_sensitivity"), default=target_sensitivity),
            target_sensitivity,
        )
    return validate_access_policy(
        policy, tenant_id=tenant_id, location="evidence.access_policy"
    )


def privacy_backfill_metadata(
    metadata: Mapping[str, Any],
    *,
    access_policy: Mapping[str, Any],
    pii_tags: list[str],
    embedding_partition: str,
) -> dict[str, Any]:
    updated = dict(metadata or {})
    privacy = updated.get("privacy") if isinstance(updated.get("privacy"), dict) else {}
    updated["privacy"] = {
        **dict(privacy),
        "pii_tags": pii_tags,
        "residency": privacy.get("residency")
        or access_policy.get("residency")
        or "local",
        "detector": "mnemosyne.privacy.classify_privacy",
        "backfilled": True,
    }
    updated["embedding_partition"] = embedding_partition
    return updated


def privacy_backfill_controls(
    sensitivity: int,
    access_policy: Mapping[str, Any],
    metadata: Mapping[str, Any],
) -> dict[str, Any]:
    policy = dict(access_policy or {})
    return {
        "sensitivity": int(sensitivity),
        "data_class": str(policy.get("data_class") or "standard"),
        "policy_max_sensitivity": _int_or_default(
            policy.get("max_sensitivity"), default=int(sensitivity)
        ),
        "embedding_partition": str(
            (metadata or {}).get("embedding_partition") or "public"
        ),
    }


def validate_retier(trust_tier: int, expected_trust_tier: int) -> int:
    """Both tiers must be real tiers (0..5) and differ: a re-tier that changes nothing is not audited."""
    tiers = (trust_tier, expected_trust_tier)
    if any(isinstance(tier, bool) or not isinstance(tier, int) or not 0 <= tier <= 5 for tier in tiers):
        raise ValueError("trust tiers must be integers from 0 to 5")
    if trust_tier == expected_trust_tier:
        raise ValueError("re-tier must change the trust tier")
    return trust_tier


def retier_audit_diff(branch: str, from_tier: int, to_tier: int, reason: str) -> dict[str, Any]:
    return {"branch": branch, "trust_tier_from": int(from_tier), "trust_tier_to": int(to_tier), "reason": reason}


@dataclass(frozen=True, slots=True)
class PrivacyBackfillPlan:
    tags: list[str]
    target_sensitivity: int
    access_policy: dict[str, Any]
    embedding_partition: str
    metadata: dict[str, Any]
    clear_embedding: bool
    audit_diff: dict[str, Any]


def prepare_privacy_backfill_plan(
    *,
    tenant_id: str,
    branch: str,
    tags: list[str],
    pii_sensitivity: int,
    current_sensitivity: int,
    current_access_policy: Mapping[str, Any],
    current_metadata: Mapping[str, Any],
    source_type: str,
    owner_principal: str | None = None,
) -> PrivacyBackfillPlan:
    before = privacy_backfill_controls(
        current_sensitivity, current_access_policy, current_metadata
    )
    target_sensitivity = max(
        int(current_sensitivity),
        int(pii_sensitivity) if tags else int(current_sensitivity),
    )
    access_policy = privacy_backfill_access_policy(
        current_access_policy,
        tenant_id=tenant_id,
        pii_tags=tags,
        target_sensitivity=target_sensitivity,
        owner_principal=owner_principal,
    )
    embedding_partition = vector_partition_for_item(
        sensitivity=target_sensitivity,
        access_policy=access_policy,
    )
    metadata = privacy_backfill_metadata(
        current_metadata,
        access_policy=access_policy,
        pii_tags=tags,
        embedding_partition=embedding_partition,
    ) if tags or not owner_principal else {**current_metadata, "embedding_partition": embedding_partition}
    audit_diff = {
        "branch": branch,
        "pii_tags": tags,
        "before": before,
        "after": privacy_backfill_controls(target_sensitivity, access_policy, metadata),
        "source_type": source_type,
        **({"owner_principal": owner_principal} if owner_principal else {}),
    }
    return PrivacyBackfillPlan(
        tags=tags,
        target_sensitivity=target_sensitivity,
        access_policy=access_policy,
        embedding_partition=embedding_partition,
        metadata=metadata,
        clear_embedding=(embedding_partition == "none"),
        audit_diff=audit_diff,
    )


def normalize_observation_arg(
    observation_or_tenant: Observation | dict[str, Any] | str,
    observation: Observation | dict[str, Any] | None = None,
    branch: str = "main",
) -> tuple[str, Observation, str]:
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
    if obs.tenant_id != tenant_id:
        raise ValueError("tenant_id does not match the record")
    if branch == "main" and getattr(obs, "branch", None):
        branch = obs.branch
    else:
        obs.branch = branch
    return tenant_id, obs, branch


def observation_cited_cids(obs: Observation) -> list[str]:
    return list(dict.fromkeys([*obs.source_evidence_cids, *(q.cid for q in obs.proof_quotes)]))


def observation_window(engine, items, context, branch, *, cur=None, db_tenant=None):
    """Check both endpoints of every correction with a single ancestor and evidence read per window."""
    tenant = context["tenant_id"]
    groups = [observation_cited_cids(item) if isinstance(item, Observation) else direct_citations(item)
              for item in items]
    histories = [_item_field(item, "contradiction_history") or () for item in items]
    ids = {key for history in histories for s in history if (key := _item_field(s, "prior_observation_id"))}
    prior = {}
    if ids:
        if cur is not None:
            prior = observation_records_sql(cur, db_tenant, branch, ids, postgres=True, external=tenant)
        elif load := getattr(engine, "_observation_records", None):
            prior = load(tenant, branch, ids)
    citations = {
        key: direct_citations(row) for key, row in prior.items()
        if row["status"] == "superseded" and visible_projection_row(engine, row, context, branch, historical=True)
    }
    groups.extend(citations.values())
    groups.extend(_item_field(s, "superseding_evidence_cids", ()) for h in histories for s in h)
    sources = _citation_page(engine, tenant, branch, groups, **({"cur": cur} if cur is not None else {}))
    if not any(histories):
        return items, sources

    def readable(cids):
        return projection_sources_readable(
            sources, cids, tenant_id=tenant, branch=branch, filt=context, policy=engine.policy,
        )

    visible = {key: cids for key, cids in citations.items() if readable(cids)}

    def scope(item, history, direct):
        if not history:
            return item
        current = _item_field(item, "observation_id")
        # A rationale can mention the replacement as well as the old claim. The caller
        # checks the current citations before delivery. Check any extra historical ones here.
        allowed = []
        for snapshot in history:
            key = _item_field(snapshot, "prior_observation_id")
            if key not in visible or prior[key]["content"] != _item_field(snapshot, "content"):
                continue
            replacement = prior[key]["superseded_by"]
            checked = direct if replacement == current else visible.get(replacement)
            cited = _item_field(snapshot, "superseding_evidence_cids", ())
            if checked is not None and (cited == checked or readable(cited)):
                allowed.append(snapshot)
        if len(allowed) == len(history):
            return item
        if isinstance(item, Observation):
            return replace(item, contradiction_history=allowed)
        return {**item, "contradiction_history": allowed}

    return [scope(item, history, groups[i]) for i, (item, history) in enumerate(zip(items, histories, strict=True))], sources


def scoped_observation(engine, item, context, branch):
    if not _item_field(item, "contradiction_history"):
        return item
    rows, _ = observation_window(engine, [item], context, branch)
    return rows[0]


def decode_custody_json(row, fields, decoded):
    """Share small read-only values inside one SQLite batch. Never cache returned objects."""
    for name in fields:
        raw = row[name]
        if len(raw) <= 256 and raw in decoded:
            row[name] = decoded[raw]
        else:
            row[name] = json.loads(raw)
            if len(decoded) < 16 and len(raw) <= 256:
                decoded[raw] = row[name]


def observation_records_sql(cur, tenant, branch, ids, *, postgres=False, external=None):
    """Read current fields and citations without vectors or copied histories."""
    where = "observation_id = ANY(%s::text[])" if postgres else "observation_id IN (SELECT value FROM json_each(?))"
    slot = "%s" if postgres else "?"
    rows = cur.execute(
        "SELECT tenant_id, branch, user_id, observation_id, subject, topic, content, status, version, superseded_by, "
        "trust_tier, sensitivity, access_policy, source_evidence_cids, proof_quotes FROM observations "
        f"WHERE tenant_id = {slot} AND branch = {slot} AND {where}",
        (tenant, branch, list(ids) if postgres else json.dumps(list(ids))),
    )
    result, decoded = {}, {}
    for row in rows:
        if postgres:
            row["tenant_id"] = external
        else:
            row = dict(row)
            decode_custody_json(row, ("access_policy", "source_evidence_cids", "proof_quotes"), decoded)
        result[row["observation_id"]] = row
    return result


def current_observation_citations(engine, tenant, branch, context, rows):
    """Recheck selected cached observations against storage before using their text or proof."""
    lookup = getattr(engine, "observation_get", None)
    keys = [row.get("observation_id") or row.get("id") for row in rows]
    load = getattr(engine, "_observation_records", None)
    native = getattr(lookup, "__func__", None) is _EngineCustodyMixin.observation_get
    records = load(tenant, branch, keys) if native and callable(load) else None
    groups = []
    for key, row in zip(keys, rows, strict=True):
        cids = direct_citations(row)
        if records is not None:
            live = records.get(key)
            if (not live or not visible_projection_row(engine, live, context, branch)
                    or any(live.get(name) != row.get(name) for name in ("version", "user_id", "subject", "topic", "content"))
                    or direct_citations(live) != cids):
                cids = []
        elif callable(lookup):
            item = lookup(tenant, key, branch=branch)
            if item is None or not _visible_projection(engine, item, context) or item.version != row.get("version", item.version):
                cids = []
        groups.append(cids)
    return groups


def visible_projection_row(engine, row, context, branch, *, historical=False):
    """Make the projection's own authorization decision at read time, including on cache hits."""
    policy = getattr(engine, "policy", None)
    if (row.get("tenant_id", context["tenant_id"]) != context["tenant_id"]
            or row.get("branch", branch) != branch or (not historical and row.get("status", "active") != "active")
            or not page_visible_to(row.get("user_id"), context.get("user_id"))
            or int(row.get("trust_tier") or 0) > context.get("max_trust_tier", getattr(policy, "max_trust_tier", 4))):
        return False
    decision = may_read_item(
        item_tenant_id=context["tenant_id"], sensitivity=int(row.get("sensitivity") or 0),
        access_policy=row.get("access_policy"), context=context,
        policy_max_sensitivity=getattr(policy, "max_sensitivity", 3),
    )
    return decision.allowed and not decision.redacted


def _visible_projection(
    engine: Any, item: Any, context: Mapping[str, Any], *, management: bool = False,
) -> bool:
    if (item is None or item.tenant_id != context["tenant_id"]
            or not page_visible_to(item.user_id, context.get("user_id"))
            or item.trust_tier > int(context.get("max_trust_tier", engine.policy.max_trust_tier))):
        return False
    # An owner can inspect history. Search and indirect citations still require live rows.
    status = item.status
    if management and (
        (isinstance(item, KnowledgePage) and status in {"draft", "archived", "retired", "stale"})
        or (isinstance(item, Observation) and status in {"superseded", "retracted", "contested"})
    ):
        status = "active"
    decision = may_read_item(
        item_tenant_id=item.tenant_id, sensitivity=item.sensitivity, access_policy=item.access_policy,
        context=context, policy_max_sensitivity=engine.policy.max_sensitivity, status=status,
    )
    return decision.allowed and not decision.redacted


def _readable_citations(
    engine: Any, context: Mapping[str, Any], branch: str, direct: Sequence[str],
    observations: Sequence[str] = (), assertions: Sequence[str] = (), *, embedding: EmbeddingScope | None = None,
    reader=None,
) -> list[str] | None:
    """Resolve both layers before scoring or disclosure. None means a denied dependency."""
    tenant = context["tenant_id"]
    sources = list(direct)
    for oid in observations:
        obs = engine.observation_get(tenant, oid, branch=branch, validate_custody=False)
        if not _visible_projection(engine, obs, context):
            return None
        if embedding is not None:
            embedding.include(obs)
        sources.extend(observation_cited_cids(obs))
    for aid in assertions:
        fact = engine._get_projection_for_adapter(tenant, branch, "assertion", aid)
        if not _visible_projection(engine, fact, context):
            return None
        if embedding is not None:
            embedding.include(fact)
        sources.extend(fact.source_evidence_cids)
    if not projection_sources_readable(
        engine if reader is None else reader, sources, tenant_id=tenant, branch=branch, filt=context,
        policy=engine.policy, embedding=embedding,
    ):
        return None
    return list(dict.fromkeys(sources))


def projection_readable(
    engine: Any, item: Any, context: Mapping[str, Any], branch: str, *, management: bool = False, reader=None,
) -> bool:
    if not _visible_projection(engine, item, context, management=management):
        return False
    if isinstance(item, KnowledgePage):
        return _readable_citations(
            engine, context, branch, item.source_evidence_cids,
            item.source_observation_ids, item.source_assertion_ids,
        ) is not None
    if isinstance(item, Observation):
        cids = observation_cited_cids(item)
    elif hasattr(item, "evidence_ids"):  # Working items always cite evidence on main.
        cids = item.evidence_ids
        branch = "main"
    else:
        cids = item.source_evidence_cids
    return projection_sources_readable(
        engine if reader is None else reader, cids, tenant_id=context["tenant_id"], branch=branch,
        filt=context, policy=engine.policy,
    )


def readable_projections(
    engine: Any, method: Callable[..., list[Any]] | None, context: Mapping[str, Any],
    branch: str, limit: int, *, management: bool = False, **filters: Any,
) -> list[Any]:
    """Fill the requested window after access checks. Expand only if denied rows took slots."""
    if method is None or limit <= 0:
        return []
    size = limit
    while True:
        rows = method(context["tenant_id"], user_id=context["user_id"], branch=branch, limit=size, **filters)
        visible = []
        reader = None
        if rows and isinstance(rows[0], Observation):
            rows, reader = observation_window(engine, rows, context, branch)
        for item in rows:
            if projection_readable(engine, item, context, branch, management=management, reader=reader):
                visible.append(item)
                if len(visible) == limit:
                    return visible
        if len(rows) < size:
            return visible
        size *= 2


def citation_ids(row: Mapping[str, Any], field: str) -> list[str]:
    """Represent malformed references as an unresolved dependency, never a free-standing row."""
    values = row.get(field, ())
    if not isinstance(values, (list, tuple)) or any(not isinstance(v, str) or not v.strip() for v in values):
        return [""]
    return list(values)


def direct_citations(row: Mapping[str, Any]) -> list[str]:
    cids = citation_ids(row, "source_evidence_cids")
    quotes = row.get("proof_quotes", ())
    if not isinstance(quotes, (list, tuple)):
        return [""]
    for quote in quotes:
        if type(quote) is not dict and not isinstance(quote, Mapping):
            return [""]
        cid = quote.get("cid") or quote.get("source_evidence_cid") or quote.get("source_cid")
        if not isinstance(cid, str) or not cid.strip():
            return [""]
        cids.append(cid)
    return list(dict.fromkeys(cids)) if quotes else cids


def synthesized_candidate(
    engine: Any, row: Mapping[str, Any], kind: Literal["observation", "knowledge_page"],
    context: Mapping[str, Any], branch: str, max_trust: int, max_sensitivity: int,
    fallback_id: str = "", *, reader=None,
) -> tuple[Hit, AccessDecision] | None:
    """Build the same scoped, source-backed candidate for all storage and search routes."""
    tenant = context["tenant_id"]
    status = str(row.get("status") or "active")
    trust = int(row.get("trust_tier") or 0)
    sensitivity = int(row.get("sensitivity") or 0)
    if (status != "active" or trust > max_trust or sensitivity > max_sensitivity
            or not page_visible_to(row.get("user_id"), context.get("user_id"))):
        return None
    policy = row.get("access_policy")
    decision = may_read_item(
        item_tenant_id=tenant, sensitivity=sensitivity, access_policy=policy,
        context=context, policy_max_sensitivity=engine.policy.max_sensitivity, status=status,
    )
    if not decision.allowed:
        return None
    scope = EmbeddingScope()
    cids = _readable_citations(
        engine, context, branch, direct_citations(row), row.get("source_observation_ids") or (),
        row.get("source_assertion_ids") or (), embedding=scope, reader=reader,
    )
    if cids is None:
        return None
    metadata: dict[str, Any]
    if kind == "observation":
        item_id = str(row.get("observation_id") or fallback_id)
        subject, topic = str(row.get("subject") or ""), str(row.get("topic") or "")
        raw = str(row.get("content") or f"{subject} {topic}".strip())
        if reader is None and not decision.redacted and row.get("contradiction_history"):
            row = scoped_observation(engine, row, context, branch)
        metadata = {
            "subject": "" if decision.redacted else subject,
            "topic": "" if decision.redacted else topic,
            "standing": float(row.get("standing", 0.51)),
            "salience": float(row.get("salience", 0.5)),
            "contradiction_history": [] if decision.redacted else list(row.get("contradiction_history") or ()),
        }
    else:
        item_id = str(row.get("page_id") or fallback_id)
        title, body = str(row.get("title") or ""), str(row.get("content_markdown") or "")
        raw = f"{title}\n{body}".strip() if title and body else (title or body)
        metadata = {
            "page_id": item_id,
            "path": "" if decision.redacted else str(row.get("path") or ""),
            "title": "" if decision.redacted else title,
            "version": int(row.get("version") or 1),
            "tags": [] if decision.redacted else list(row.get("tags") or []),
        }
    text, privacy = apply_text_redactions(raw, policy, decision)
    metadata.update(
        status=status, memory_type=kind, privacy=privacy,
        embedding_partition=scope.for_item(sensitivity, policy),
    )
    for key in ("created_at", "updated_at"):
        stamp = row.get(key)
        metadata[key] = iso_utc(stamp) if isinstance(stamp, datetime) else str(stamp or "")
    return Hit(
        id=item_id, kind=kind, tenant_id=tenant, branch=branch, text=text, score=0.0, channel="candidate",
        provenance=cids, trust_tier=trust, sensitivity=sensitivity, metadata=metadata,
    ), decision


# This is the complete evidence projection needed for quote checks and independent-source counts.
OBSERVATION_SOURCES = ("cid, actor, source_identity, session_id, content, metadata, erased, retired_at, "
                       "source_type, trust_tier, capability_tags, access_policy")


def observation_source(row, cid: str, *, postgres=False):
    metadata = (row["metadata"] or {}) if postgres else json.loads(row["metadata"])
    session = row["session_id"]
    if postgres and session:
        session = str(metadata.get("_external_session_id") or session)
    tags = row["capability_tags"] if postgres else json.loads(row["capability_tags"])
    policy = row["access_policy"] if postgres else json.loads(row["access_policy"])
    return SimpleNamespace(cid=cid, actor=row["actor"], source_identity=row["source_identity"], session_id=session,
                           source_type=row["source_type"], trust_tier=row["trust_tier"], capability_tags=tags,
                           content=row["content"] or "", metadata=metadata, access_policy=policy, erased=bool(row["erased"]),
                           retired_at=row["retired_at"])


@dataclass(frozen=True, slots=True)
class _ObservationChange:
    previous: tuple[str, int] | None
    mode: str


def _observation_revision(obs):
    return (obs.observation_id, obs.version) if obs else None


def remaining_snapshots(history, blocked, erased):
    """The rationale names both claims. Drop just the transitions touching an erased endpoint."""
    return [item for item in history if _item_field(item, "prior_observation_id") not in blocked
            and erased.isdisjoint(_item_field(item, "superseding_evidence_cids") or ())]


def observation_changes(incoming, existing, load_sources, reconcile, ancestors):
    """Validate and replace both sides of a correction under the same write lock."""
    change = reconcile if isinstance(reconcile, _ObservationChange) else None
    if change and change.previous != _observation_revision(existing):
        raise ObservationConflict("The observation changed after classification")
    ids = observation_cited_cids(incoming)
    if existing:
        ids.extend(observation_cited_cids(existing))
    history = incoming.contradiction_history
    if history:
        ids.extend(cid for s in history for cid in s.superseding_evidence_cids)
    sources = load_sources(list(dict.fromkeys(ids))) if ids else {}
    erased = {cid for cid, row in sources.items() if row is not None and row.erased}
    if history:
        # A client can replay a pre-forget copy long after the original source was removed.
        prior = ancestors({s.prior_observation_id for s in history if s.prior_observation_id})
        removed = {key for key, row in prior.items() if row["status"] == "retracted" and row["content"] == "[erased]"}
        blocked = {key for key, row in prior.items() if row["superseded_by"] in removed}
        incoming.contradiction_history = remaining_snapshots(history, blocked | removed, erased)
    items = []
    conflict = False
    if existing:
        incoming, conflict = reconcile_observation(
            existing, incoming, evidence_getter=sources.get, reconciliation_mode=change.mode if change else "auto",
        )
        if incoming is existing and not erased:
            # A repeated source earns neither a new version nor a freshness bump.
            verify_observation_proof_quotes(existing, sources.get)
            return [], False
        if conflict:
            if incoming.observation_id == existing.observation_id:
                incoming.observation_id = new_id()
            existing.status = "superseded"
            existing.superseded_by = incoming.observation_id
            items.append(existing)
    items.append(incoming)
    for item in items:
        prepare_observation_for_upsert(item, sources.get, erased)
    if change and existing and incoming.status == "active":
        apply_synthesis_standing(existing, incoming, change.mode)
    return items, conflict


def revise_observation(obs: Observation, old, expected: int | None, *, embedded: bool) -> bool:
    """Assign a version under the write lock and tell the store whether to discard its vector."""
    current = int(old["version"]) if old else 0
    if expected is not None and expected != current:
        raise ObservationConflict(f"Version conflict: expected {expected}, got {current}")
    if old is None:
        obs.version = obs.version or 1
        return False
    obs.version = current + 1
    obs.created_at = parse_dt(old["created_at"]) or utc_now()
    obs.updated_at = utc_now()
    if not embedded:
        return False
    fields = {k: json.loads(old[k]) if isinstance(old[k], str) else old[k]
              for k in ("access_policy", "source_evidence_cids", "proof_quotes")}
    return (obs.content != old["content"] or obs.user_id != old["user_id"] or obs.status != "active"
            or obs.sensitivity > old["sensitivity"] or not same_access_policy(obs.access_policy, fields["access_policy"])
            or set(observation_cited_cids(obs)) != set(direct_citations(fields)))


_OBSERVATION_KEYS = ("tenant_id", "branch", "observation_id", "created_at")
_OBSERVATION_COLUMNS = tuple(f.name for f in fields(Observation) if f.name not in _OBSERVATION_KEYS)
_OBSERVATION_FIELDS = _OBSERVATION_KEYS + _OBSERVATION_COLUMNS
_PAGE_FIELDS = tuple(f.name for f in fields(KnowledgePage))
OBSERVATION_SELECT = ", ".join(_OBSERVATION_FIELDS)
PAGE_SELECT = ", ".join(_PAGE_FIELDS)


def projection_from_row(row, cls, tenant=None, *, maintenance=None):
    """Decode persisted model fields, excluding private database ids and ranking vectors."""
    page = cls is KnowledgePage
    names = _PAGE_FIELDS if page else _OBSERVATION_FIELDS
    if not isinstance(row, dict):  # SQLite stores structured values as text.
        row = dict(row)
    data = {name: row[name] for name in names if name in row}
    data["tenant_id"] = tenant or str(row.get("tenant_name") or row["tenant_id"])
    data["user_id"] = str(row.get("user_id") or "")
    for name in ("created_at", "updated_at"):
        data[name] = parse_dt(row.get(name)) or utc_now()
    if page:
        if maintenance is not None:
            data["maintenance"] = maintenance
        elif isinstance(data.get("maintenance"), str):
            data["maintenance"] = json.loads(data["maintenance"])
        else:
            data["maintenance"] = dict(data.get("maintenance") or {})
        arrays = ("source_evidence_cids", "source_observation_ids", "source_assertion_ids", "tags")
    else:
        data["last_accessed_at"] = parse_dt(row.get("last_accessed_at"))
        data["freshness_watermark"] = dt_to_json(row.get("freshness_watermark"))
        arrays = ("source_evidence_cids", "proof_quotes", "contradiction_history")
    for name in arrays:
        value = row.get(name)
        data[name] = json.loads(value) if isinstance(value, str) else list(value or ())
    policy = row.get("access_policy")
    data["access_policy"] = json.loads(policy) if isinstance(policy, str) else dict(policy or {})
    return cls(**data)


@lru_cache
def _observation_sql(postgres, update, clear):
    slot = "%s" if postgres else "?"
    if not update:
        names = _OBSERVATION_FIELDS
        return f"INSERT INTO observations ({', '.join(names)}) VALUES ({', '.join([slot] * len(names))})"
    assignments = [f"{name} = {slot}" for name in _OBSERVATION_COLUMNS]
    assignments.extend(f"{name} = NULL" for name in clear)
    return (f"UPDATE observations SET {', '.join(assignments)} "
            f"WHERE tenant_id = {slot} AND branch = {slot} AND observation_id = {slot}")


def write_observations(cur, tenant, obs, *, reconcile, expected, postgres, load_sources, decode, encode, audit):
    """The caller holds the tenant write lock and owns commit or rollback, including audit rows."""
    def lookup(where, args):
        sql = "SELECT * FROM observations WHERE tenant_id = ? AND branch = ? AND " + where
        return cur.execute(sql.replace("?", "%s") + " FOR UPDATE" if postgres else sql,
                           (tenant, obs.branch, *args)).fetchone()

    existing = None
    if reconcile:
        row = lookup("subject = ? AND topic = ? AND user_id = ? AND status = 'active'",
                     (obs.subject, obs.topic, obs.user_id))
        if row:
            existing = decode(row)
    items, conflict = observation_changes(
        obs, existing, load_sources, reconcile,
        lambda ids: observation_records_sql(cur, tenant, obs.branch, ids, postgres=postgres, external=obs.tenant_id),
    )
    if not items:
        return existing, False
    for item in items:
        old = lookup("observation_id = ?", (item.observation_id,))
        vectors = tuple(name for name in ("embedding", "embedding_space") if old and name in old.keys())
        clear = vectors if revise_observation(item, old, expected, embedded=any(old[k] is not None for k in vectors)) else ()
        data = item.to_dict()
        for key in ("access_policy", "proof_quotes", "contradiction_history"):
            data[key] = encode(data[key])
        if postgres:
            for key in ("freshness_watermark", "last_accessed_at", "updated_at", "created_at"):
                data[key] = parse_dt(data[key])
        else:
            data["source_evidence_cids"] = encode(data["source_evidence_cids"])
            data["freshness_watermark"] = dt_to_json(item.freshness_watermark)
        values = [data[name] for name in _OBSERVATION_COLUMNS]
        keys = [tenant, item.branch, item.observation_id]
        args = [*values, *keys] if old else [*keys, data["created_at"], *values]
        cur.execute(_observation_sql(postgres, old is not None, clear), args)
        audit(cur, tenant, item.user_id, "upsert_observation", item.observation_id,
              {"op": "update" if old else "create", "version": item.version, "branch": item.branch,
               "subject": item.subject, "topic": item.topic},
              source=item.user_id, trust_tier=item.trust_tier)
    saved = items[-1]
    if existing:
        audit(cur, tenant, obs.user_id or "system", "observation_reconcile", saved.observation_id,
              {"is_contradiction": conflict, "status": saved.status}, source="reconcile")
    return saved, conflict


def prepare_observation_for_upsert(
    obs: Observation, get_evidence: Callable[[str], Any], erased: Iterable[str] = ()
) -> Observation:
    # ``erased``: cited cids tombstoned on the target branch. A stale copy citing one lands as forget's blank.
    if erase_observation_for_sources(obs, set(erased)):
        return obs
    verify_observation_proof_quotes(obs, get_evidence)
    obs.independent_source_count = compute_independent_source_count(
        row for cid in obs.source_evidence_cids if (row := get_evidence(cid)) is not None
    )
    obs.standing = compute_dynamic_standing(
        independent_source_count=obs.independent_source_count,
        corroboration_velocity=obs.corroboration_velocity,
        contradiction_count=len(obs.contradiction_history),
        access_velocity=obs.access_velocity,
    )
    return obs


def observation_lost_custody(
    obs: Observation, get_evidence: Callable[[str], Any]
) -> bool:
    for cid in observation_cited_cids(obs):
        ev = get_evidence(cid)
        if (
            ev is None
            or getattr(ev, "erased", False)
            or getattr(ev, "retired_at", None) is not None
        ):
            return True
    return False


#: Standing of an observation retracted because a source left custody.
CUSTODY_RETRACTED_STANDING = min(SELF_GENERATED_CEILING, 0.20)


def retract_observation_sql(cur, tenant, obs, actor, reason, custody, *, audit, postgres=False, clear=None):
    """A late read must never retract a newer observation."""
    if clear is None:
        clear = ", embedding = NULL, embedding_space = NULL"
    sql = (f"UPDATE observations SET status = 'retracted', standing = ?, version = ?, updated_at = ?{clear} "
           "WHERE tenant_id = ? AND branch = ? AND observation_id = ? AND version = ?")
    cur.execute(sql.replace("?", "%s") if postgres else sql,
                (obs.standing, obs.version, obs.updated_at if postgres else dt_to_json(obs.updated_at),
                 tenant, obs.branch, obs.observation_id, obs.version - 1))
    if not cur.rowcount:
        return False
    audit(cur, tenant, actor, "retract_observation", obs.observation_id,
          {"reason": reason, "standing": obs.standing, "status": obs.status, "version": obs.version},
          source="transitive_custody" if custody else actor)
    return True


def erase_observation_for_sources(obs: Observation, affected_cids: set[str]) -> bool:
    """Retract and blank ``obs`` in place when it cites an erased source.

    One lost source is total custody loss (``observation_lost_custody``), and
    synthesized content and verbatim proof quotes cannot be split by source.
    Subject and topic are slugs of the same sentence, so they are blanked too.
    """
    cited = set(observation_cited_cids(obs))
    if not cited & affected_cids:
        return False
    obs.status = "retracted"
    obs.standing = 0.0
    obs.subject, obs.topic, obs.content = "[erased]", "erased", "[erased]"
    obs.independent_source_count = 0
    obs.proof_quotes = []
    obs.contradiction_history = []
    obs.source_evidence_cids = []
    obs.version += 1
    obs.updated_at = utc_now()
    return True


def cid_bytes_or_none(cid: str | None) -> bytes | None:
    if not cid or not isinstance(cid, str):
        return None
    try:
        return bytes.fromhex(cid.removeprefix("cidv1:"))
    except ValueError:
        return None


def projection_impact(changed: set[str], projections, load_metadata) -> set[str]:
    """Follow only the sources of existing projections. A summary can itself cite another summary."""
    affected = set(changed)
    pending = {cid for record in projections for cid in cited_cids(record)} - affected
    seen = set(affected)
    children = {}
    while pending:
        seen.update(pending)
        rows = load_metadata(pending)
        current, pending = pending, set()
        for cid in current:
            parents, valid = derived_source_cids({"metadata": rows.get(cid)})
            if not valid or cid not in rows:
                affected.add(cid)  # Missing or corrupt lineage cannot keep a stored answer live.
            for parent in parents:
                children.setdefault(parent, []).append(cid)
                if parent not in seen:
                    pending.add(parent)
    stack = list(affected)
    while stack:
        for child in children.pop(stack.pop(), ()):
            if child not in affected:
                affected.add(child)
                stack.append(child)
    return affected


def _sqlite_keys(ids):
    # Older JSON1 builds truncate at NUL. Never alias a bad key to its prefix.
    return [key for key in ids if isinstance(key, str) and "\x00" not in key]


def sqlite_ids(ids):
    return json.dumps(_sqlite_keys(ids))


def sqlite_evidence_rows(conn, tenant, branch, ids, columns, clause="", *params):
    """Look up one branch's requested IDs. SQL fragments are fixed by the caller."""
    keys = _sqlite_keys(ids)
    if len(keys) == 1 and keys[0].isascii():
        return conn.execute(
            f"SELECT {columns} FROM evidence WHERE tenant_id = ? AND branch = ? AND cid = ? {clause}",
            (tenant, branch, keys[0], *params),
        )
    # Let each ID drive a primary-key lookup. An IN list plus erased=0 can
    # scan the entire live branch when SQLite lacks statistics.
    return conn.execute(
        f"SELECT {columns} FROM json_each(?) AS ids CROSS JOIN evidence ON cid = ids.value "
        f"WHERE tenant_id = ? AND branch = ? {clause}", (json.dumps(keys), tenant, branch, *params),
    )


def _projection_metadata(cur, tenant, branch, ids, postgres):
    if postgres:
        keys = {raw: cid for cid in ids if (raw := cid_bytes_or_none(cid)) is not None}
        cur.execute("SELECT cid, metadata FROM evidence WHERE tenant_id = %s AND branch = %s AND NOT erased "
                    "AND cid = ANY(%s::bytea[])", (tenant, branch, list(keys)))
        return {keys[bytes(row["cid"])]: row["metadata"] for row in cur}
    rows = sqlite_evidence_rows(cur, tenant, branch, ids, "cid, metadata", "AND erased = 0")
    return {row["cid"]: json.loads(row["metadata"]) for row in rows}


def _overlaps(column: str, postgres: bool) -> str:
    if postgres:
        return f"{column} && %s::text[]"
    return f"EXISTS (SELECT 1 FROM json_each({column}) WHERE value IN (SELECT value FROM json_each(?)))"


def _erase_history_sql(cur, tenant, branch, ids, cids, postgres=False):
    """Prune copied snapshots in the erasure transaction, without re-encoding unrelated rows."""
    slot = "%s" if postgres else "?"
    scope = f"tenant_id = {slot} AND branch = {slot}"
    blocked = set(ids)
    if ids:
        where = "superseded_by = ANY(%s::text[])" if postgres else "superseded_by IN (SELECT value FROM json_each(?))"
        cur.execute(f"SELECT observation_id FROM observations WHERE {scope} AND {where}",
                    (tenant, branch, list(ids) if postgres else json.dumps(list(ids))))
        blocked.update(row["observation_id"] for row in cur)
    erased = set(cids)
    cur.execute(f"SELECT observation_id, contradiction_history FROM observations WHERE {scope} "
                "AND contradiction_history <> '[]'" + (" FOR UPDATE" if postgres else ""), (tenant, branch))
    updates = []
    now = utc_now() if postgres else dt_to_json(utc_now())
    for row in cur:
        raw = row["contradiction_history"]
        history = raw if postgres else json.loads(raw)
        kept = remaining_snapshots(history, blocked, erased)
        if len(kept) != len(history):
            updates.append((json.dumps(kept), now, tenant, branch, row["observation_id"]))
    if updates:
        value = "%s::jsonb" if postgres else "?"
        cur.executemany(f"UPDATE observations SET contradiction_history = {value}, version = version + 1, "
                        f"updated_at = {slot} WHERE {scope} AND observation_id = {slot}", updates)


def erase_observations_sql(cur, tenant, branch, cids, *, postgres=False, clear=", embedding = NULL, embedding_space = NULL"):
    """Revoke direct and proof-only dependents in every state. Do not read unrelated vectors or text."""
    cited = _overlaps("source_evidence_cids", postgres)
    if postgres:
        proof = ("EXISTS (SELECT FROM jsonb_array_elements(proof_quotes) "
                 "WHERE COALESCE(NULLIF(value->>'cid', ''), NULLIF(value->>'source_evidence_cid', ''), "
                 "value->>'source_cid') = ANY(%s::text[]))")
        refs = list(cids)
        cur.execute(
            "UPDATE observations SET status = 'retracted', standing = 0.0, subject = '[erased]', topic = 'erased', "
            "content = '[erased]', proof_quotes = '[]', contradiction_history = '[]', source_evidence_cids = '{}', "
            f"independent_source_count = 0, version = version + 1, updated_at = now(){clear} "
            f"WHERE tenant_id = %s AND branch = %s AND ({cited} OR {proof}) RETURNING observation_id",
            (tenant, branch, refs, refs),
        )
        ids = [row["observation_id"] for row in cur.fetchall()]
        _erase_history_sql(cur, tenant, branch, ids, cids, postgres=True)
        return ids
    proof = ("EXISTS (SELECT 1 FROM json_each(proof_quotes) WHERE "
             "COALESCE(NULLIF(json_extract(value, '$.cid'), ''), NULLIF(json_extract(value, '$.source_evidence_cid'), ''), "
             "json_extract(value, '$.source_cid')) "
             "IN (SELECT value FROM json_each(?)))")
    refs = json.dumps(list(cids))
    cur.execute(
        f"SELECT observation_id FROM observations WHERE tenant_id = ? AND branch = ? AND ({cited} OR {proof}) ORDER BY rowid",
        (tenant, branch, refs, refs),
    )
    ids = [row["observation_id"] for row in cur.fetchall()]
    erase_observation_ids_sqlite(cur, tenant, branch, ids, cids)
    return ids


def erase_observation_ids_sqlite(cur, tenant, branch, ids, cids=()):
    if ids:
        cur.execute(
            "UPDATE observations SET status = 'retracted', standing = 0.0, subject = '[erased]', topic = 'erased', "
            "content = '[erased]', proof_quotes = '[]', contradiction_history = '[]', source_evidence_cids = '[]', "
            "independent_source_count = 0, version = version + 1, updated_at = ?, embedding = NULL, embedding_space = NULL "
            "WHERE tenant_id = ? AND branch = ? AND observation_id IN (SELECT value FROM json_each(?))",
            (dt_to_json(utc_now()), tenant, branch, json.dumps(ids)),
        )
    _erase_history_sql(cur, tenant, branch, ids, cids)


def _manual_page_dependencies(cids, propagated):
    return {
        "source_evidence_cids": cids,
        "source_observation_ids": set(propagated["retracted_observations"]),
        "source_assertion_ids": set(propagated["retracted_assertions"]).union(propagated["trimmed_assertions"]),
    }


def erase_pages_sql(cur, tenant, branch, cids, propagated=None, *, models=False, postgres=False,
                    clear=", embedding = NULL, embedding_space = NULL"):
    """Read only the link graph for automatic pages or matching hand-written pages' references."""
    if not cids:
        return
    automatic = propagated is None
    slot = "%s" if postgres else "?"
    scope = f"tenant_id = {slot} AND branch = {slot}"
    answers = []
    if models:
        lock = " FOR UPDATE" if postgres else ""
        cur.execute(f"SELECT record FROM mental_models WHERE {scope}{lock}", (tenant, branch))
        answers = [r["record"] if postgres else json.loads(r["record"]) for r in cur]
    schema = "maintenance->>'schema'" if postgres else "json_extract(maintenance, '$.schema')"
    condition = f"COALESCE({schema}, '') {'=' if automatic else '<>'} 'mnemosyne.automatic-knowledge/v1'"
    args = [tenant, branch]
    if automatic:
        fields = ["source_evidence_cids", "maintenance"]
    else:
        dependencies = _manual_page_dependencies(cids, propagated)
        fields = list(dependencies)
        filters = []
        for name, ids in dependencies.items():
            if ids:
                filters.append(_overlaps(name, postgres))
                args.append(list(ids) if postgres else json.dumps(list(ids)))
        condition += " AND (" + " OR ".join(filters) + ")"
    order = "FOR UPDATE" if postgres else "ORDER BY rowid"
    cur.execute(f"SELECT page_id, path, status, version, {', '.join(fields)} FROM knowledge_pages "
                f"WHERE {scope} AND {condition} {order}", args)
    rows = [dict(row) for row in cur.fetchall()]
    if not postgres:
        for row in rows:
            for name in fields:
                row[name] = json.loads(row[name])
    if automatic:
        cids = projection_impact(cids, [*rows, *answers],
                                 lambda ids: _projection_metadata(cur, tenant, branch, ids, postgres))
        for record in answers:
            if record_affected(record, cids):
                saved = invalidate_record(record)
                data = "%s::jsonb" if postgres else "?"
                cur.execute(f"UPDATE mental_models SET version = {slot}, record = {data} "
                            f"WHERE {scope} AND model_id = {slot}",
                            (saved["version"], json.dumps(saved), tenant, branch, saved["model_id"]))
        pages = scrub_automatic_pages(rows, cids)
    else:
        pages = erase_manual_knowledge_pages(rows, cids, propagated)
    if not pages:
        return
    if automatic:
        _erase_topic_receipts(cur, tenant, branch, [p["page_id"] for p in pages], postgres)
    clock = "now()" if postgres else "?"
    metadata = "%s::jsonb" if postgres else "?"
    sql = (f"UPDATE knowledge_pages SET title = {slot}, path = {slot}, content_markdown = '', maintenance = {metadata}, "
           f"source_evidence_cids = {slot}, source_observation_ids = {slot}, source_assertion_ids = {slot}, "
           f"version = {slot}, status = {slot}, updated_at = {clock}{clear} WHERE {scope} AND page_id = {slot}")
    for page in pages:
        sources = [page[name] for name in ("source_evidence_cids", "source_observation_ids", "source_assertion_ids")]
        if not postgres:
            sources = [json.dumps(values, separators=(",", ":")) for values in sources]
        cur.execute(sql, (page["title"], page["path"], json.dumps(page["maintenance"]), *sources,
                          page["version"], page["status"], *(() if postgres else (page["updated_at"],)),
                          tenant, branch, page["page_id"]))
        if not automatic:
            propagated["erased_knowledge_pages"].append(page["page_id"])


def _erase_topic_receipts(cur, tenant, branch, ids, postgres):
    """Remove title and path when source links disappear, including retirement before forget."""
    if postgres:
        cur.execute(
            """UPDATE audit_log SET diff = '{"source_payload_erased":true}'::jsonb
               WHERE tenant_id = %s AND op = ANY(%s::text[]) AND COALESCE(diff->>'branch', %s) = %s
               AND COALESCE(target_id::text, diff->>'target_id', diff#>>'{_migrated_record,page_id}') = ANY(%s::text[])""",
            (tenant, list(PAGE_AUDIT_OPS), branch, branch, ids),
        )
    else:
        cur.execute(
            """UPDATE audit_log SET record = json_set(json_remove(record,'$.title','$.path','$.reason'),
                                                       '$.diff',json('{"source_payload_erased":true}'))
               WHERE tenant_id = ? AND json_extract(record,'$.op') IN (SELECT value FROM json_each(?))
               AND COALESCE(json_extract(record,'$.diff.branch'), json_extract(record,'$.branch'), ?) = ?
               AND COALESCE(json_extract(record,'$.target_id'),json_extract(record,'$.page_id'))
                   IN (SELECT value FROM json_each(?))""",
            (tenant, json.dumps(PAGE_AUDIT_OPS), branch, branch, json.dumps(ids)),
        )


def erase_manual_knowledge_pages(
    records: list[dict[str, Any]],
    affected_cids: set[str],
    propagated: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Blank hand-made pages citing an erased source, observation or assertion.

    Free-form markdown cannot be trimmed by source, so the page is blanked even
    when other sources survive; it stays (stale) so the owner can see a page
    existed. Automatic pages go through ``scrub_automatic_pages``.
    """
    dependencies = _manual_page_dependencies(affected_cids, propagated)
    result = []
    for original in records:
        if (original.get("maintenance") or {}).get("schema") == "mnemosyne.automatic-knowledge/v1":
            continue
        if all(ids.isdisjoint(original.get(key) or ()) for key, ids in dependencies.items()):
            continue
        row = dict(original)
        row.update(
            title="Unavailable page", content_markdown="", maintenance={},
            **{key: [value for value in original.get(key) or () if value not in ids]
               for key, ids in dependencies.items()},
            version=int(row.get("version", 1)) + 1, updated_at=dt_to_json(utc_now()),
        )
        if row.get("status") not in {"archived", "retired"}:
            row["status"] = "stale"
        result.append(copy.deepcopy(row))
    return result


def normalize_knowledge_page_arg(
    page_or_tenant: KnowledgePage | dict[str, Any] | str,
    page: KnowledgePage | dict[str, Any] | None = None,
    branch: str = "main",
) -> tuple[str, KnowledgePage, str]:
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
    if kp.tenant_id != tenant_id:
        raise ValueError("tenant_id does not match the record")
    kp.path = validate_knowledge_page_path(kp.path)
    if branch == "main" and getattr(kp, "branch", None):
        branch = kp.branch
    else:
        kp.branch = branch
    return tenant_id, kp, branch


def resolve_knowledge_page_lookup(
    page_id_or_path_or_branch: str | None = None,
    branch: str = "main",
    *,
    page_id: str | None = None,
    path: str | None = None,
) -> tuple[str, str | None, str | None]:
    actual_branch = branch
    actual_page_id = page_id
    actual_path = path
    if page_id_or_path_or_branch is not None:
        if page_id is not None or path is not None:
            actual_branch = page_id_or_path_or_branch
        elif "/" in page_id_or_path_or_branch:
            actual_path = page_id_or_path_or_branch
        else:
            actual_page_id = page_id_or_path_or_branch
    return actual_branch, actual_page_id, actual_path


@dataclass(frozen=True, slots=True)
class ProjectionList:
    tenant: str
    branch: str
    user_id: str | None
    status: str
    pages: bool = False
    subject: str | None = None
    topic: str | None = None
    prefix: str | None = None
    tags: tuple[str, ...] = ()

    def sql(self, tenant, after, size, *, postgres=False):
        """Filter before paging. A stable cursor survives retraction of earlier rows."""
        table = "knowledge_pages" if self.pages else "observations"
        columns = PAGE_SELECT if self.pages else OBSERVATION_SELECT
        if self.pages and not postgres:
            columns += ", embedding"  # SQLite separates the page's maintenance embedding on disk.
        sql = f"SELECT {columns} FROM {table} WHERE tenant_id = ? AND branch = ?"
        params = [tenant, self.branch]
        for column, value in (("subject", self.subject), ("topic", self.topic),
                              ("status", None if self.status == "all" else self.status)):
            if value is not None:
                sql += f" AND {column} = ?"
                params.append(value)
        if self.user_id is not None:
            sql += " AND user_id IN (?, '')" if self.pages else " AND user_id = ?"
            params.append(self.user_id)
        if self.tags and postgres:
            # Same containment test as @>. Under RLS the operator's selectivity
            # estimate can turn a limited page lookup into a tenant-wide sort.
            sql += " AND jsonb_contains(tags, ?::jsonb)"
            params.append(json.dumps(self.tags))
        elif self.tags:
            for tag in self.tags:
                sql += " AND EXISTS (SELECT 1 FROM json_each(tags) WHERE value = ?)"
                params.append(tag)
        if self.pages:
            path = 'path COLLATE "C"' if postgres else "path"
            fields = (path, "page_id")
            if self.prefix is not None:
                # In byte order '0' follows '/'. Match the exact page or the range of its descendants.
                root = self.prefix.rstrip("/")
                start = root if self.prefix == root else root + "/"
                sql += f" AND {path} >= ? AND {path} < ? AND ({path} = ? OR {path} >= ?)"
                params.extend((start, root + "0", self.prefix, root + "/"))
        elif postgres:
            fields = ("created_at", "observation_id")
        else:
            from mnemosyne.sqlite_schema import OBSERVATION_CLOCK
            fields = (OBSERVATION_CLOCK, "observation_id")
        if after is not None:
            op = ">" if self.pages else "<"
            sql += f" AND ({fields[0]}, {fields[1]}) {op} (?, ?)"
            if self.pages:
                params.extend((after.path, after.page_id))
            else:
                clock = after.created_at
                if not postgres:
                    clock = clock.replace(tzinfo=None).isoformat(" ", timespec="microseconds")
                params.extend((clock, after.observation_id))
        direction = "ASC" if self.pages else "DESC"
        sql += f" ORDER BY {fields[0]} {direction}, {fields[1]} {direction} LIMIT ?"
        params.append(size)
        return (sql.replace("?", "%s") if postgres else sql), tuple(params)


def _page_lookups(engine, pages, tenant, branch):
    """One read per kind of parent, even when many pages cite the same records."""
    observations = {key for page in pages for key in page.source_observation_ids}
    assertions = {key for page in pages for key in page.source_assertion_ids}
    if not observations and not assertions:
        return {}
    obs, facts = engine._page_parents(tenant, branch, observations, assertions)
    return {"get_observation": obs.get, "get_assertion": facts.get}


def read_page_parents(cur, tenant, branch, observations, assertions, *, postgres=False):
    """Select only custody fields. Missing IDs stay missing in the returned maps."""
    obs, facts = {}, {}
    for table, column, keys, target in (
        ("observations", "observation_id", observations, obs),
        ("assertions", "id", assertions, facts),
    ):
        if not keys:
            continue
        proof = ", proof_quotes" if table == "observations" else ""
        sql = f"SELECT {column}, status, source_evidence_cids{proof} FROM {table}"
        if postgres:
            keys = [uuid_or_none(k) for k in keys] if not proof else list(keys)
            kind = "text" if proof else "uuid"
            cur.execute(sql + f" WHERE tenant_id = %s AND branch = %s AND {column} = ANY(%s::{kind}[])",
                        (tenant, branch, keys))
        else:
            cur.execute(sql + f" WHERE tenant_id = ? AND branch = ? AND {column} IN (SELECT value FROM json_each(?))",
                        (tenant, branch, json.dumps(list(keys))))
        for row in cur:
            sources = row["source_evidence_cids"]
            refs = row["proof_quotes"] if proof else []
            if not postgres:
                sources = json.loads(sources)
                refs = json.loads(refs) if proof else []
            elif not proof:
                sources = [bytes(cid).hex() for cid in sources]
            target[str(row[column])] = {"status": row["status"], "source_evidence_cids": sources, "proof_quotes": refs}
    if postgres:
        facts = {key: facts.get(uuid_or_none(key)) for key in assertions}
    return obs, facts


def _check_page_sources(engine, page):
    lookups = _page_lookups(engine, [page], page.tenant_id, page.branch)
    cids = knowledge_page_sources(page, engine, page.branch, **lookups)
    if cids:
        live = engine.evidence_created_at_many(page.tenant_id, list(cids), branch=page.branch)
        for cid in cids:
            if cid not in live:
                raise CustodyInvalidError(f"Source evidence CID {cid} is missing, erased, or retired.")


def prepare_page_write(engine, page, old, action, expected):
    """Validate the saved version and decide whether its vector still describes this page."""
    if action == "create" and old:
        raise KnowledgePageConflict(f"KnowledgePage already exists with page_id {page.page_id!r}")
    if not old and action != "create":
        raise CustodyNotFoundError(f"KnowledgePage {page.page_id!r} not found")
    if expected is not None and expected != old.version:
        raise KnowledgePageConflict(f"Version conflict: expected {expected}, got {old.version}")
    if action in ("archive", "stale"):
        # Keep all fields from the locked record, including any concurrent redaction.
        page = replace(old, status="archived" if action == "archive" else "stale")
    else:
        _check_page_sources(engine, page)
    page = replace(page, maintenance=dict(page.maintenance))
    if old:
        page.version = old.version + (action != "stale")
        page.created_at = old.created_at
        page.updated_at = utc_now()

    prior = old.maintenance if old else {}
    same = "embedding" not in page.maintenance or page.maintenance["embedding"] == prior.get("embedding")
    changed = old and any(getattr(page, key) != getattr(old, key) for key in (
        "title", "content_markdown", "user_id", "access_policy", "sensitivity",
        "source_observation_ids", "source_assertion_ids", "source_evidence_cids",
    ))
    if page.status != "active" or (changed and same):
        page.maintenance.pop("embedding_space", None)
        page.maintenance.pop("embedding", None)
        if page.maintenance.get("schema") == "mnemosyne.automatic-knowledge/v1":
            page.maintenance["embedding"] = []
        return page, False
    if same and old:
        for key in ("embedding", "embedding_space"):
            if key in prior:
                page.maintenance[key] = prior[key]
        return page, True
    # An explicitly replaced vector cannot inherit the previous model's stamp.
    if old and page.maintenance.get("embedding_space") == prior.get("embedding_space"):
        page.maintenance.pop("embedding_space", None)
    return page, False


def read_page_sql(cur, tenant, branch, key, path, user, *, postgres, lock=False):
    slot = "%s" if postgres else "?"
    columns = PAGE_SELECT if postgres else PAGE_SELECT + ", embedding"
    sql = f"SELECT {columns} FROM knowledge_pages WHERE tenant_id = {slot} AND branch = {slot}"
    params = [tenant, branch]
    if key is not None:
        sql += f" AND page_id = {slot}"
        params.append(key)
    else:
        sql += f" AND path = {slot} AND status != 'retired' AND status != 'archived'"
        params.append(path)
    if user is not None:
        sql += f" AND user_id IN ({slot}, '')"
        params.append(user)
        if key is None:
            sql += " ORDER BY user_id = ''"
    cur.execute(sql + " LIMIT 1" + (" FOR UPDATE" if postgres and lock else ""), params)
    return cur.fetchone()


def write_page_sql(engine, cur, tenant, page, action, expected, actor, reason, *,
                   postgres, decode, encode, audit, split_embedding=None):
    key = (tenant, page.branch, page.page_id)
    old = None
    if action != "create":
        row = read_page_sql(cur, *key, None, None, postgres=postgres, lock=True)
        if row is not None:
            old = decode(row)
    page, keep = prepare_page_write(engine, page, old, action, expected)
    data = page.to_dict()
    data.update(tenant_id=tenant)
    if postgres:
        data.update(created_at=page.created_at, updated_at=page.updated_at)
    else:
        for field in ("source_observation_ids", "source_assertion_ids", "source_evidence_cids"):
            data[field] = encode(data[field])
        data["maintenance"], blob, _ = split_embedding(page.maintenance)
        if not keep:
            data["embedding"] = blob
            data["embedding_space"] = None
    for field in ("tags", "access_policy", "maintenance"):
        data[field] = encode(data[field])
    slot = "%s" if postgres else "?"
    if old:
        for field in ("tenant_id", "branch", "page_id", "created_at"):
            del data[field]
        if postgres and not keep and engine._column_exists(cur, "knowledge_pages", "embedding"):
            data["embedding"] = None
        assignments = ", ".join(f"{field} = {slot}" for field in data)
        cur.execute(f"UPDATE knowledge_pages SET {assignments} WHERE tenant_id = {slot} AND branch = {slot} "
                    f"AND page_id = {slot} AND version = {slot}", (*data.values(), *key, old.version))
    else:
        slots = ", ".join([slot] * len(data))
        cur.execute(f"INSERT INTO knowledge_pages ({', '.join(data)}) VALUES ({slots}) ON CONFLICT DO NOTHING",
                    tuple(data.values()))
    if cur.rowcount != 1:
        raise KnowledgePageConflict(f"KnowledgePage conflict for {page.page_id!r} at path {page.path!r}")
    if action != "stale":
        info = ({"status": "archived", "reason": reason} if action == "archive"
                else {"path": page.path, "title": page.title})
        actor = actor or page.user_id or "system"
        audit(cur, tenant, actor, f"{action}_knowledge_page", page.page_id, {**info, "version": page.version, "branch": page.branch},
              source=actor, trust_tier=None if action == "archive" else page.trust_tier)
    return page


def _grounded_records(engine, query, rows):
    """Validate live citations together, with the full retraction path only for lost custody."""
    if query.status != "active":
        return rows
    if query.pages:
        from mnemosyne.knowledge_maintenance import automatic_page_current

        lookups = _page_lookups(engine, rows, query.tenant, query.branch)
    candidates, sources = [], set()
    for item in rows:
        if not query.pages:
            ids = observation_cited_cids(item)
        elif item.maintenance.get("schema") == "mnemosyne.automatic-knowledge/v1":
            if not automatic_page_current(engine, item):
                continue
            ids = ()
        else:
            try:
                ids = knowledge_page_sources(item, engine, query.branch, **lookups)
            except Exception:
                continue
        sources.update(ids)
        candidates.append((item, ids))
    if not sources:
        return [row for row, _ in candidates]
    live = engine.evidence_created_at_many(query.tenant, list(sources), branch=query.branch)
    kept = []
    for item, ids in candidates:
        if all(cid in live for cid in ids):
            kept.append(item)
        elif not query.pages:
            engine.observation_get(query.tenant, item.observation_id, branch=query.branch)
    return kept


def sources_allow_embedding(
    source_cids: Sequence[str], get_evidence: Callable[[str], Any]
) -> bool:
    return source_embedding_partition(
        lambda ids: {cid: get_evidence(cid) for cid in ids}, source_cids,
    ) != "none"


def check_embedding_policy(
    *,
    sensitivity: int,
    access_policy: Any,
    status: str | None = None,
    erased: bool = False,
    source_cids: Sequence[str] = (),
    sources_allow_fn: Callable[[Sequence[str]], bool] | None = None,
) -> bool:
    if not may_embed_item(
        sensitivity=int(sensitivity),
        access_policy=access_policy,
        status=status,
        erased=erased,
    ):
        return False
    if sources_allow_fn is not None and not sources_allow_fn(source_cids):
        return False
    return True


_EMBEDDING_KINDS = {
    "evidence": "evidence",
    "evidence_segments": "evidence_segment",
    "assertions": "assertion",
    "observations": "observation",
    "preferences": "preference",
    "knowledge_pages": "knowledge_page",
}


# Used by both SQL stores. Only the fixed identifiers here can enter SQL.
_PROJECTION_TEXT = {
    "assertions": ("id", "subject", "predicate", "object"),
    "observations": ("observation_id", "subject", "topic", "content"),
    "preferences": ("id", "category", "statement"),
    "knowledge_pages": ("page_id", "path", "title", "content_markdown"),
}


def _projection_fields(table: str, pg: bool, with_text: bool) -> str:
    if table == "preferences" and not pg:
        return "record"
    fields = "status, access_policy, source_evidence_cids"
    if table != "preferences":
        fields += ", sensitivity" + ("" if with_text else ", trust_tier")
    if table == "observations":
        fields += ", proof_quotes"
    elif table == "knowledge_pages":
        fields += ", maintenance, source_observation_ids, source_assertion_ids"
    if with_text:
        fields += ", user_id, " + ", ".join(_PROJECTION_TEXT[table])
    return fields


def projection_scans(*, pg: bool = False):
    """Use the same text and dependencies when selecting work and checking it at commit."""
    for table, (key, *_) in _PROJECTION_TEXT.items():
        fields = _projection_fields(table, pg, True)
        where = "status = 'active'"
        if table == "assertions":
            where = "status IN ('active', 'contested')"
        elif table == "preferences" and not pg:
            where = "COALESCE(json_extract(record, '$.status'), 'active') = 'active'"
        elif table == "knowledge_pages" and not pg:
            fields += ", embedding_space"
        yield table, key, fields, where


def projection_record(table: str, item) -> dict[str, Any]:
    """Local assertions and preferences are slotted records, not SQL rows."""
    return {
        **{key: getattr(item, key) for key in _PROJECTION_TEXT[table]},
        "user_id": item.user_id, "status": item.status, "sensitivity": getattr(item, "sensitivity", 0),
        "trust_tier": getattr(item, "trust_tier", None), "access_policy": item.access_policy,
        "source_evidence_cids": item.source_evidence_cids,
    }


def projection_selection(table: str, tenant: str, branch: str, item_id: str, *, pg: bool = False, with_text=False):
    key = _PROJECTION_TEXT[table][0]
    marker = "%s" if pg else "?"
    suffix = "::uuid" if pg and key == "id" else ""
    fields = _projection_fields(table, pg, with_text)
    params = [tenant]
    where = f"tenant_id = {marker}"
    if table != "preferences":
        where += f" AND branch = {marker}"
        params.append(branch)
    return fields, f"{where} AND {key} = {marker}{suffix}", (*params, item_id)


@dataclass(frozen=True, slots=True)
class ProjectionEmbedding:
    """One vector update. Resolve every reference inside the store's write transaction."""
    table: str
    tenant_id: str
    branch: str
    item_id: str
    embedding: list[float] | None
    actor: str
    source: str
    only_if_missing: bool
    space: str | None
    expected: Mapping[str, Any] | None = None

    @property
    def kind(self) -> str:
        return _EMBEDDING_KINDS[self.table]

    def applies(self, row, embedded: bool, stamp: str | None) -> bool:
        if self.embedding is None:
            return True  # A revoked or inactive row can still be cleared.
        # Provider I/O runs outside the lock. Never attach an earlier text's
        # vector to a row that was edited, moved or restricted in the meantime.
        if self.expected is not None and format_unembedded_target(self.kind, row) != self.expected:
            return False
        status = row.get("status", "active")
        if self.kind == "knowledge_page":
            if status in {"archived", "retired"}:
                return False
            maintenance = row.get("maintenance") or {}
            legacy = maintenance.get("embedding")
            if not embedded and isinstance(legacy, list) and legacy:
                embedded, stamp = True, maintenance.get("embedding_space")
        elif status != "active" and not (self.kind == "assertion" and status == "contested"):
            return False
        return not (self.only_if_missing and embedded and (self.space is None or stamp == self.space))

    def partition(self, row, lookup, sources) -> str:
        """Inherit the strictest rule of the row, its projections and all evidence roots."""
        scope = EmbeddingScope()
        cids = []
        now = utc_now()

        def include(record):
            if record is None:
                return False
            policy = record.get("access_policy")
            deadline = evidence_expiry_deadline(policy, None)
            if deadline is not None and deadline <= now:
                return False
            scope.include(record)
            cids.extend(direct_citations(record))
            return scope.partition != "none"

        if not include(row):
            return "none"
        for table, field in (("observations", "source_observation_ids"), ("assertions", "source_assertion_ids")):
            for key in dict.fromkeys(citation_ids(row, field)):
                ref = lookup(table, key) if key else None
                if not ref or ref.get("status") != "active" or not include(ref):
                    return "none"
        return sources(cids, scope.partition)

    def audit(self, write, *prefix, tier=None, partition="none", operation=None):
        op = operation or f"set_{self.kind}_embedding"
        diff = {} if self.kind == "preference" else {"branch": self.branch}
        if partition == "none":
            op += ".blocked_policy"
            diff["reason"] = "embedding_not_allowed"
        else:
            diff["embedding_dims"] = len(self.embedding)
            if self.kind == "assertion":
                diff["embedding_partition"] = partition
        write(*prefix, self.actor, op, self.item_id, diff, source=self.source, trust_tier=tier)


class EmbeddingTargets:
    """Collect a bounded window of eligible rows per kind, in the store's rotation order."""

    def __init__(self, limit: int, space: str | None, restamp_unstamped: bool) -> None:
        self.limit = max(0, int(limit))
        self.space = space
        self.restamp = restamp_unstamped
        self.rows: dict[str, list[dict[str, Any]]] = {key: [] for key in _EMBEDDING_KINDS}

    def full(self, group: str) -> bool:
        return len(self.rows[group]) >= self.limit

    def add(self, group: str, row: Mapping[str, Any]) -> None:
        status = row.get("status", "active")
        if status != "active" and not (group == "assertions" and status == "contested"):
            return
        if is_retired_summary_metadata(row.get("metadata")) or not may_embed_item(
            sensitivity=int(row.get("sensitivity") or 0), access_policy=row.get("access_policy"), status=status,
        ):
            return
        if group == "knowledge_pages":
            # Older stores kept the page vector in maintenance instead of the vector column.
            maint = row.get("maintenance")
            if isinstance(maint, dict) and isinstance(maint.get("embedding"), list) and maint["embedding"]:
                stamp = row.get("embedding_space") or maint.get("embedding_space")
                if not stored_vector_stale(stamp, self.space, self.restamp):
                    return
        self.rows[group].append(format_unembedded_target(_EMBEDDING_KINDS[group], row))


def format_unembedded_target(kind: str, data: Mapping[str, Any]) -> dict[str, Any]:
    user_id = str(data.get("user_id") or "")
    if kind == "evidence_segment":
        return {"cid": str(data["cid"]), "user_id": user_id, "source_type": str(data.get("source_type") or "")}
    # The worker needs the original policy to select the public or sensitive provider.
    # Never let a caller mutate the store's nested permission lists through a target.
    policy = copy.deepcopy(data.get("access_policy") or {})
    sensitivity = int(data.get("sensitivity") or 0)
    content = str(data.get("content") or "")
    if kind == "evidence":
        return {
            "cid": str(data["cid"]), "user_id": user_id, "content": content, "text": content,
            "source_type": str(data.get("source_type") or ""), "sensitivity": sensitivity, "access_policy": policy,
        }
    shared = {
        "user_id": user_id,
        "source_evidence_cids": direct_citations(data),
        "access_policy": policy,
    }
    if kind == "preference":
        statement = str(data.get("statement") or "")
        return {
            **shared, "id": str(data["id"]), "category": str(data.get("category") or ""),
            "statement": statement, "text": statement,
        }
    shared["sensitivity"] = sensitivity
    subject = str(data.get("subject") or "")
    if kind == "assertion":
        predicate = str(data.get("predicate") or "")
        obj = str(data.get("object") or "")
        return {
            **shared, "id": str(data["id"]), "subject": subject, "predicate": predicate,
            "object": obj, "text": f"{subject} {predicate} {obj}".strip(),
        }
    shared["status"] = str(data.get("status") or "active")
    if kind == "observation":
        return {
            **shared, "observation_id": str(data["observation_id"]), "subject": subject,
            "topic": str(data.get("topic") or ""), "statement": content, "content": content, "text": content,
        }
    if kind == "knowledge_page":
        title = str(data.get("title") or "")
        body = str(data.get("content_markdown") or "")
        maint = data.get("maintenance")
        summary = maint.get("summary") if isinstance(maint, dict) else None
        return {
            **shared, "page_id": str(data["page_id"]), "path": str(data.get("path") or ""),
            "source_assertion_ids": citation_ids(data, "source_assertion_ids"),
            "source_observation_ids": citation_ids(data, "source_observation_ids"),
            "title": title, "summary": str(summary or title), "body": body, "content_markdown": body,
            "text": f"{title}\n{body}".strip() if title and body else (title or body),
        }
    raise ValueError(f"unsupported unembedded target kind: {kind!r}")


@dataclass(frozen=True, slots=True)
class _SourceStatus:
    """One of two guarded transitions on a live row. A tier change requires a matching old tier."""

    actor: str
    source: str
    diff: dict
    expected: int | None = None
    target: int | None = None

    @property
    def retiring(self):
        return self.target is None

    def audit(self, write, *prefix, cid, tier, tags):
        operation = "retire_evidence" if self.retiring else "retier_evidence_trust"
        write(*prefix, self.actor, operation, cid, self.diff, source=self.source,
              trust_tier=tier, capability_tags=tags)


@dataclass(slots=True)
class _EvidenceVectors:
    """One parent embedding or its complete set of segment vectors, validated against the locked row."""

    cid: str
    branch: str
    actor: str
    source: str
    space: str | None
    embedding: list[float] | None = None
    segments: Sequence[tuple[int, int, list[float]]] | None = None
    only_if_missing: bool = False
    expected_content: str | None = None

    def applies(self, metadata, width, chars=None) -> bool:
        if not isinstance(metadata, dict):
            raise ValueError("stored evidence metadata must be an object")
        stamp = metadata.get("embedding_space")
        if self.segments is None:
            if self.only_if_missing and width and (self.space is None or stamp == self.space):
                return False
            return bool(self.embedding) and _finite_vector(self.embedding)
        return bool(
            width and chars and self.segments and (not self.space or stamp in (None, "", self.space))
            and all(type(start) is int and type(end) is int and 0 <= start < end <= chars
                    and len(vector) == width and _finite_vector(vector)
                    for start, end, vector in self.segments)
        )

    def stamped(self, current, partition):
        metadata = {**current, "embedding_partition": partition}
        if self.space:
            metadata["embedding_space"] = self.space
        else:
            metadata.pop("embedding_space", None)
        return metadata

    def rows(self, key, encode):
        return ((*key, i, start, end, encode(vector)) for i, (start, end, vector) in enumerate(self.segments))

    def audit(self, write, *prefix, partition, source_type, tier, tags):
        if self.segments is not None:
            op = "set_evidence_segment_vectors"
            diff = {"segments": len(self.segments), "embedding_dims": len(self.segments[0][2])}
        elif partition == "none":
            op = "set_evidence_embedding.blocked_policy"
            diff = {"source_type": source_type, "reason": "embedding_not_allowed"}
        else:
            op = "set_evidence_embedding"
            diff = {"source_type": source_type, "embedding_dims": len(self.embedding)}
        write(*prefix, self.actor, op, self.cid, {"branch": self.branch, **diff},
              source=self.source, trust_tier=tier, capability_tags=tags)


class _EngineCustodyMixin:
    """Source changes, observations and knowledge pages shared by the native stores."""

    def retire_evidence(
        self, tenant_id: str, cid: str, branch: str = "main", *, actor: str = "agent"
    ) -> bool:
        """Close a live source's transaction time. Its text stays readable as history."""
        with self._source_operation(tenant_id, branch):
            change = _SourceStatus(actor, "evidence_revision", {"branch": branch})
            return self._change_source_status(tenant_id, cid, branch, change)

    def retier_evidence_trust(
        self, tenant_id: str, cid: str, trust_tier: int, branch: str = "main", *,
        expected_trust_tier: int, actor: str, source: str, reason: str,
    ) -> bool:
        """Record a trust correction only if the live row still has the expected tier."""
        with self._source_operation(tenant_id, branch):
            target = validate_retier(trust_tier, expected_trust_tier)
            diff = retier_audit_diff(branch, expected_trust_tier, target, reason)
            change = _SourceStatus(actor, source, diff, expected_trust_tier, target)
            if not self._change_source_status(tenant_id, cid, branch, change):
                return False
            self._revoke_snapshots(tenant_id)
            return True

    def backfill_evidence_privacy(
        self, tenant_id: str, cid: str, pii_tags: list[str], branch: str = "main", *,
        pii_sensitivity: int = 3, actor: str = "privacy_backfill", source: str = "privacy_backfill",
        owner_principal: str | None = None,
    ) -> bool:
        """Apply the privacy decision to the row locked for update and revoke cached projections."""
        with self._source_operation(tenant_id, branch):
            tags = normalise_privacy_tags(pii_tags)
            if tags and int(pii_sensitivity) < 3:
                raise ValueError("pii_sensitivity must be at least 3 for detected PII")

            def prepare(sensitivity, policy, metadata, source_type):
                if not isinstance(metadata, dict) or not isinstance(policy, dict):
                    raise ValueError("evidence metadata and access policy must be objects")
                return prepare_privacy_backfill_plan(
                    tenant_id=tenant_id, branch=branch, source_type=source_type,
                    current_sensitivity=int(sensitivity), current_access_policy=policy, current_metadata=metadata,
                    tags=tags, pii_sensitivity=int(pii_sensitivity), owner_principal=owner_principal,
                )

            if not self._backfill_source_privacy(tenant_id, cid, branch, actor, source, prepare):
                return False
            self._revoke_snapshots(tenant_id)
            return True

    def observation_upsert(
        self, observation_or_tenant: Observation | dict[str, Any] | str,
        observation: Observation | dict[str, Any] | None = None, branch: str = "main",
    ) -> str:
        _, obs, _ = normalize_observation_arg(observation_or_tenant, observation, branch)
        saved, _ = self._store_observation(obs)
        return saved.observation_id

    def observation_reconcile(
        self, tenant_id: str, branch: str = "main", *, observation: Observation | dict[str, Any],
    ) -> tuple[Observation, bool]:
        _, obs, _ = normalize_observation_arg(tenant_id, observation, branch)
        return self._store_observation(obs, reconcile=True)

    def _reconcile_observation_change(self, incoming, previous, mode):
        change = _ObservationChange(_observation_revision(previous), mode)
        return self._store_observation(incoming, reconcile=change)

    def observation_get(
        self, tenant_id: str, observation_id: str, branch: str = "main", *, validate_custody: bool = True,
    ) -> Observation | None:
        return self._current_observation(tenant_id, observation_id, branch, validate_custody)

    def observation_retract(
        self, tenant_id: str, observation_id: str, branch: str = "main", *,
        reason: str = "user_retraction", actor: str = "system",
    ) -> bool:
        return self._current_observation(tenant_id, observation_id, branch, True, (actor, reason)) is not None

    def _current_observation(self, tenant, key, branch, validate, retract=None):
        # Retry a raced version with its own citations instead of reusing the old custody decision.
        for _ in range(3):
            obs = self._read_observation(tenant, key, branch)
            if not obs or not validate:
                return obs
            if retract is None:
                if obs.status != "active":
                    return obs
                ids = observation_cited_cids(obs)
                if not ids or len(self.evidence_created_at_many(tenant, ids, branch)) == len(ids):
                    return obs
            obs.status = "retracted"
            obs.standing = 0.0 if retract else CUSTODY_RETRACTED_STANDING
            obs.version += 1
            obs.updated_at = utc_now()
            actor, reason = retract or ("system", "transitive_custody_erasure")
            if self._retract_observation(obs, actor, reason, custody=retract is None):
                return obs
        raise ObservationConflict("Observation changed during retraction")

    def observation_list(
        self, tenant_id: str, branch: str = "main", *, subject: str | None = None, topic: str | None = None,
        user_id: str | None = None, status: str = "active", limit: int = 100,
    ) -> list[Observation]:
        query = ProjectionList(tenant_id, branch, user_id, status, subject=subject, topic=topic)
        return self._projection_list(query, limit)

    def knowledge_page_create(
        self, page_or_tenant: KnowledgePage | dict[str, Any] | str, page: KnowledgePage | dict[str, Any] | None = None,
        branch: str = "main",
    ) -> str:
        _, page, _ = normalize_knowledge_page_arg(page_or_tenant, page, branch)
        return self._store_page(page, "create").page_id

    def knowledge_page_update(
        self, page_or_tenant: KnowledgePage | dict[str, Any] | str, page: KnowledgePage | dict[str, Any] | None = None,
        branch: str = "main", *, expected_version: int | None = None,
    ) -> KnowledgePage:
        _, page, _ = normalize_knowledge_page_arg(page_or_tenant, page, branch)
        return self._store_page(page, "update", expected_version)

    def knowledge_page_get(
        self, tenant_id: str, page_id_or_path_or_branch: str | None = None, branch: str = "main", *,
        page_id: str | None = None, path: str | None = None, validate_custody: bool = True,
        user_id: str | None = None,
    ) -> KnowledgePage | None:
        branch, key, path = resolve_knowledge_page_lookup(
            page_id_or_path_or_branch, branch=branch, page_id=page_id, path=path,
        )
        if key is None:
            if path is None:
                return None
            path = validate_knowledge_page_path(path)
        page = self._read_page(tenant_id, branch, key, path, user_id)
        if not page or not validate_custody:
            return page
        if page.maintenance.get("schema") == "mnemosyne.automatic-knowledge/v1":
            from mnemosyne.knowledge_maintenance import automatic_page_current
            from mnemosyne.knowledge_pages import scrub_automatic_pages

            if not automatic_page_current(self, page):
                return KnowledgePage.from_dict(scrub_automatic_pages([page.to_dict()])[0])
        if page.status == "active":
            try:
                _check_page_sources(self, page)
            except (CustodyNotFoundError, CustodyInvalidError, AcyclicCustodyViolation):
                return self._store_page(page, "stale", page.version)
        return page

    def knowledge_page_archive(
        self, tenant_id: str, page_id_or_path_or_branch: str | None = None, branch: str = "main", *,
        page_id: str | None = None, path: str | None = None, reason: str = "archived", actor: str = "system",
        user_id: str | None = None,
    ) -> bool:
        page = self.knowledge_page_get(tenant_id, page_id_or_path_or_branch, branch=branch, page_id=page_id,
                                       path=path, validate_custody=False, user_id=user_id)
        if not page:
            return False
        self._store_page(page, "archive", page.version, actor, reason)
        return True

    def knowledge_page_list(
        self, tenant_id: str, branch: str = "main", *, path_prefix: str | None = None, folder: str | None = None,
        tags: list[str] | None = None, status: str = "active", limit: int = 100, user_id: str | None = None,
    ) -> list[KnowledgePage]:
        prefix = folder or path_prefix
        query = ProjectionList(tenant_id, branch, user_id, status, pages=True, tags=tuple(tags or ()),
                               prefix=prefix.strip().lower() if prefix is not None else None)
        return self._projection_list(query, limit)

    def _projection_windows(self, query: ProjectionList, size: int):
        after = None
        while True:
            rows = self._projection_window(query, after, size)
            yield rows
            if len(rows) < size:
                return
            after = rows[-1]
            size = min(256, max(8, 2 * size))

    def _projection_list(self, query: ProjectionList, limit: int):
        """Only records with current sources consume the caller's limit."""
        if limit <= 0:
            return []
        kept = []
        with closing(self._projection_windows(query, min(limit, 256))) as windows:
            for rows in windows:
                kept.extend(_grounded_records(self, query, rows))
                if len(kept) >= limit:
                    del kept[limit:]
                    break
        return kept

    def set_evidence_embedding(
        self, tenant_id: str, cid: str, embedding: list[float], branch: str = "main", *,
        actor: str = "consolidation", source: str = "embedder", only_if_missing: bool = False,
        space: str | None = None, _expected_content: str | None = None,
    ) -> bool:
        with self._source_operation(tenant_id, branch):
            update = _EvidenceVectors(cid, branch, actor, source, space, embedding=embedding,
                                      only_if_missing=only_if_missing, expected_content=_expected_content)
            return self._write_evidence_vectors(tenant_id, update)

    def set_evidence_segment_vectors(
        self, tenant_id: str, cid: str, segments: Sequence[tuple[int, int, list[float]]], branch: str = "main", *,
        actor: str = "consolidation", source: str = "embedder", space: str | None = None,
    ) -> bool:
        """Replace all spans of a live text row, using offsets in characters and its current model."""
        with self._source_operation(tenant_id, branch):
            update = _EvidenceVectors(cid, branch, actor, source, space, segments=segments)
            return self._write_evidence_vectors(tenant_id, update)

    def set_assertion_embedding(
        self, tenant_id: str, assertion_id: str, embedding: list[float] | None, branch: str = "main",
        *, actor: str = "consolidation", source: str = "embedder", only_if_missing: bool = False,
        space: str | None = None, _expected: Mapping[str, Any] | None = None,
    ) -> bool:
        return self._write_projection_embedding(ProjectionEmbedding(
            "assertions", tenant_id, branch, assertion_id, embedding, actor, source, only_if_missing, space, _expected,
        ))

    def set_observation_embedding(
        self, tenant_id: str, observation_id: str, embedding: list[float] | None, branch: str = "main",
        *, actor: str = "consolidation", source: str = "embedder", only_if_missing: bool = False,
        space: str | None = None, _expected: Mapping[str, Any] | None = None,
    ) -> bool:
        return self._write_projection_embedding(ProjectionEmbedding(
            "observations", tenant_id, branch, observation_id, embedding, actor, source, only_if_missing, space, _expected,
        ))

    def set_preference_embedding(
        self, tenant_id: str, pref_id: str, embedding: list[float] | None,
        *, actor: str = "consolidation", source: str = "embedder", only_if_missing: bool = False,
        space: str | None = None, _expected: Mapping[str, Any] | None = None,
    ) -> bool:
        return self._write_projection_embedding(ProjectionEmbedding(
            "preferences", tenant_id, "main", pref_id, embedding, actor, source, only_if_missing, space, _expected,
        ))

    def set_knowledge_page_embedding(
        self, tenant_id: str, page_id: str, embedding: list[float] | None, branch: str = "main",
        *, actor: str = "consolidation", source: str = "embedder", only_if_missing: bool = False,
        space: str | None = None, _expected: Mapping[str, Any] | None = None,
    ) -> bool:
        return self._write_projection_embedding(ProjectionEmbedding(
            "knowledge_pages", tenant_id, branch, page_id, embedding, actor, source, only_if_missing, space, _expected,
        ))

    def list_unembedded_targets(
        self: Any, tenant_id: str, branch: str = "main", *, limit: int = 128, start: str = "",
        space: str | None = None, restamp_unstamped: bool = False, _user_id: str | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Rotate at start, limiting each kind after exclusions. Workers can scope the scan by owner."""
        targets = EmbeddingTargets(limit, space, restamp_unstamped)
        if targets.limit:
            self._collect_embedding_targets(tenant_id, branch, targets, start, _user_id)
        return targets.rows

    def get_observation_record(
        self: Any, tenant_id: str, observation_id: str, branch: str = "main"
    ) -> dict[str, Any] | None:
        obs = self.observation_get(tenant_id, observation_id, branch=branch)
        return obs.to_dict() if obs is not None else None

    def list_observation_records(
        self: Any,
        tenant_id: str,
        branch: str = "main",
        *,
        subject: str | None = None,
        topic: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return [
            obs.to_dict()
            for obs in self.observation_list(
                tenant_id,
                branch=branch,
                subject=subject,
                topic=topic,
                status=status or "all",
                limit=limit,
            )
        ]

    def save_observation_record(
        self: Any,
        tenant_id: str,
        observation_id: str,
        record: dict[str, Any],
        *,
        branch: str = "main",
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        obs = Observation.from_dict({**record, "tenant_id": tenant_id, "branch": branch, "observation_id": observation_id})
        self._store_observation(obs, expected=expected_version)
        saved = self.observation_get(tenant_id, observation_id, branch=branch)
        return saved.to_dict() if saved is not None else record

    def knowledge_page_render_markdown(
        self: Any,
        tenant_id: str,
        page_id_or_path_or_branch: str | None = None,
        branch: str = "main",
        *,
        page_id: str | None = None,
        path: str | None = None,
        include_frontmatter: bool = True,
        include_citations_ledger: bool = True,
        user_id: str | None = None,
    ) -> str:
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
            ident = page_id or path or page_id_or_path_or_branch
            raise CustodyNotFoundError(f"KnowledgePage '{ident}' not found")
        actual_branch = getattr(page, "branch", branch) or branch
        return render_knowledge_page_markdown(
            page,
            get_observation=lambda oid: self.observation_get(
                tenant_id, oid, branch=actual_branch, validate_custody=False
            ),
            get_evidence=lambda cid: self.get_evidence(
                tenant_id, cid, branch=actual_branch
            ),
            include_frontmatter=include_frontmatter,
            include_citations_ledger=include_citations_ledger,
        )

    def knowledge_page_refresh(
        self: Any,
        tenant_id: str,
        page_id_or_path_or_branch: str | None = None,
        branch: str = "main",
        *,
        page_id: str | None = None,
        path: str | None = None,
        user_id: str | None = None,
    ) -> KnowledgePage | None:
        return self.knowledge_page_get(
            tenant_id,
            page_id_or_path_or_branch,
            branch=branch,
            page_id=page_id,
            path=path,
            validate_custody=True,
            user_id=user_id,
        )

    def get_knowledge_page_record(
        self: Any, tenant_id: str, page_id_or_path: str, branch: str = "main"
    ) -> dict[str, Any] | None:
        page = self.knowledge_page_get(
            tenant_id, branch, page_id=page_id_or_path, validate_custody=False
        )
        if page is None:
            page = self.knowledge_page_get(
                tenant_id, branch, path=page_id_or_path, validate_custody=False
            )
        return page.to_dict() if page is not None else None

    def list_knowledge_page_records(
        self: Any,
        tenant_id: str,
        branch: str = "main",
        *,
        path_prefix: str | None = None,
        tags: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        return [
            p.to_dict()
            for p in self.knowledge_page_list(
                tenant_id, branch=branch, path_prefix=path_prefix, tags=tags, status="all"
            )
        ]

    def save_knowledge_page_record(
        self: Any,
        tenant_id: str,
        page_id: str,
        record: dict[str, Any],
        *,
        branch: str = "main",
        expected_revision: int | None = None,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        expected = expected_revision if expected_revision is not None else expected_version
        existing = self.knowledge_page_get(
            tenant_id, branch, page_id=page_id, validate_custody=False
        )
        data = dict(record)
        data["tenant_id"] = tenant_id
        data["branch"] = branch
        data["page_id"] = page_id
        page = KnowledgePage.from_dict(data)
        if existing is None:
            if expected not in (None, 0):
                raise KnowledgePageConflict(
                    "knowledge page not found for revision check"
                )
            self.knowledge_page_create(page, branch=branch)
            saved = self.knowledge_page_get(
                tenant_id, branch, page_id=page_id, validate_custody=False
            )
            return saved.to_dict() if saved is not None else record
        saved = self.knowledge_page_update(
            page, branch=branch, expected_version=expected
        )
        return saved.to_dict()

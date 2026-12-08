"""Shared custody, derived-erasure, privacy-backfill, observation, and knowledge-page helpers."""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mnemosyne.access_policy import (
    may_embed_item,
    merge_access_policies,
    validate_access_policy,
    vector_partition_for_item,
)
from mnemosyne.cid_lists import intern_cids
from mnemosyne.knowledge_pages import (
    CustodyNotFoundError,
    KnowledgePage,
    KnowledgePageConflict,
    render_knowledge_page_markdown,
    verify_knowledge_page_acyclic_custody,
)
from mnemosyne.models import Relation, dt_to_json, utc_now
from mnemosyne.observations import (
    Observation,
    ObservationConflict,
    compute_dynamic_standing,
    compute_independent_source_count,
    verify_observation_proof_quotes,
)
from mnemosyne.retrieval import derived_source_cids, trim_derived_source_cids
from mnemosyne.standing import SELF_GENERATED_CEILING


def _int_or_default(value: Any, *, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def metadata_source_cids(metadata: Mapping[str, Any]) -> set[str]:
    sources, _ = derived_source_cids({"metadata": dict(metadata or {})})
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
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Compute transitive derived-evidence erasure and surviving-source metadata trims."""
    candidate_list = [(str(item_cid), dict(meta or {})) for item_cid, meta in candidates]
    affected = {cid}
    erased_cids: list[str] = []
    retained: dict[str, dict[str, Any]] = {}
    changed = True
    while changed:
        changed = False
        for candidate_cid, metadata in candidate_list:
            if candidate_cid in affected:
                continue
            sources = metadata_source_cids(metadata)
            if not affected.intersection(sources):
                continue
            surviving_sources = sources - affected
            summary = metadata.get("summary")
            # A session digest quotes its turns verbatim: trimming its lineage would keep the erased words.
            verbatim = isinstance(summary, Mapping) and summary.get("kind") == "session_digest"
            # A ratified proposal quotes one source and is vouched for by the other: losing either erases it.
            joint = (source_types or {}).get(candidate_cid) == "ratified-proposal"
            if surviving_sources and not legal_blind and not verbatim and not joint:
                retained[candidate_cid] = trim_metadata_source_cids(
                    metadata,
                    affected,
                    source_type=(source_types or {}).get(candidate_cid, ""),
                )
                continue
            affected.add(candidate_cid)
            retained.pop(candidate_cid, None)
            erased_cids.append(candidate_cid)
            changed = True
    return erased_cids, retained


def derived_evidence_forget_plan_bytes(
    cid: str,
    candidates: Iterable[tuple[bytes, Mapping[str, Any]]],
    *,
    legal_blind: bool = False,
    source_types: Mapping[str, str] | None = None,
    bytes_to_cid: Callable[[bytes | memoryview], str],
) -> tuple[list[bytes], list[str], dict[bytes, dict[str, Any]]]:
    """Byte-keyed adapter for PostgresEngine backwards compatibility."""
    by_cid: dict[str, bytes] = {}
    str_candidates: list[tuple[str, Mapping[str, Any]]] = []
    for raw_bytes, metadata in candidates:
        cand_cid = bytes_to_cid(raw_bytes)
        by_cid[cand_cid] = raw_bytes
        str_candidates.append((cand_cid, metadata))
    erased_cids, retained_by_cid = derived_evidence_forget_plan(
        cid,
        str_candidates,
        legal_blind=legal_blind,
        source_types=source_types,
    )
    erased_bytes = [by_cid[item] for item in erased_cids]
    retained_bytes = {by_cid[item]: meta for item, meta in retained_by_cid.items()}
    return erased_bytes, erased_cids, retained_bytes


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
    remaining = sorted(peers, key=lambda item: (item.valid_from, item.id))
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
    if branch == "main" and getattr(obs, "branch", None):
        branch = obs.branch
    else:
        obs.branch = branch
    return tenant_id, obs, branch


def observation_cited_cids(obs: Observation) -> list[str]:
    return list(dict.fromkeys([*obs.source_evidence_cids, *(q.cid for q in obs.proof_quotes)]))


def prepare_observation_for_upsert(
    obs: Observation, get_evidence: Callable[[str], Any], erased: Iterable[str] = ()
) -> Observation:
    # ``erased``: cited cids tombstoned on the target branch. A stale copy citing one lands as forget's blank.
    erase_observation_for_sources(obs, set(erased))
    verify_observation_proof_quotes(obs, get_evidence)
    ev_rows = [get_evidence(cid) for cid in obs.source_evidence_cids]
    obs.independent_source_count = compute_independent_source_count(
        r for r in ev_rows if r is not None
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
    for cid in obs.source_evidence_cids:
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


def retract_observation_for_custody(obs: Observation) -> dict[str, Any]:
    obs.status = "retracted"
    obs.standing = CUSTODY_RETRACTED_STANDING
    obs.updated_at = utc_now()
    return {
        "reason": "transitive_custody_erasure",
        "status": "retracted",
        "standing": obs.standing,
    }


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


def erase_manual_knowledge_pages(
    records: list[dict[str, Any]],
    affected_cids: set[str],
    retracted_observation_ids: set[str],
) -> list[dict[str, Any]]:
    """Blank hand-made pages citing an erased source or retracted observation.

    Free-form markdown cannot be trimmed by source, so the page is blanked even
    when other sources survive; it stays (stale) so the owner can see a page
    existed. Automatic pages go through ``scrub_automatic_pages``.
    """
    result = []
    for original in records:
        if (original.get("maintenance") or {}).get("schema") == "mnemosyne.automatic-knowledge/v1":
            continue
        cids = list(original.get("source_evidence_cids") or [])
        obs_ids = list(original.get("source_observation_ids") or [])
        if not (affected_cids.intersection(cids) or retracted_observation_ids.intersection(obs_ids)):
            continue
        row = copy.deepcopy(original)
        row.update(
            title="Unavailable page", content_markdown="", maintenance={},
            source_evidence_cids=[c for c in cids if c not in affected_cids],
            source_observation_ids=[o for o in obs_ids if o not in retracted_observation_ids],
            version=int(row.get("version", 1)) + 1, updated_at=dt_to_json(utc_now()),
        )
        if row.get("status") not in {"archived", "retired"}:
            row["status"] = "stale"
        result.append(row)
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


def filter_knowledge_pages(
    pages: list[KnowledgePage],
    *,
    engine: Any,
    path_prefix: str | None = None,
    folder: str | None = None,
    tags: list[str] | None = None,
    status: str = "active",
) -> list[KnowledgePage]:
    prefix = folder or path_prefix
    filtered = list(pages)
    if prefix is not None:
        norm_prefix = prefix.strip().lower().rstrip("/") + "/"
        exact_prefix = prefix.strip().lower()
        filtered = [
            p
            for p in filtered
            if p.path.lower().startswith(norm_prefix) or p.path.lower() == exact_prefix
        ]
    if tags:
        tag_set = set(tags)
        filtered = [p for p in filtered if tag_set.issubset(set(p.tags))]
    if status == "active":
        from mnemosyne.knowledge_maintenance import automatic_page_current

        filtered = [
            p for p in filtered
            if automatic_page_current(engine, p) and _manual_page_custody_holds(engine, p)
        ]
    return filtered


def _manual_page_custody_holds(engine: Any, page: KnowledgePage) -> bool:
    if page.maintenance.get("schema") == "mnemosyne.automatic-knowledge/v1":
        return True
    try:
        verify_knowledge_page_acyclic_custody(
            page,
            get_observation=lambda oid: engine.observation_get(
                page.tenant_id, oid, branch=page.branch, validate_custody=False
            ),
            get_evidence=lambda cid: engine.get_evidence(page.tenant_id, cid, branch=page.branch),
        )
    except Exception:
        return False
    return True


def drop_lost_custody_observations(
    engine: Any, tenant_id: str, branch: str, observations: list[Observation], status: str
) -> list[Observation]:
    """Active listings re-check custody the way ``observation_get`` does (retracting lazily)."""
    if status != "active":
        return observations
    kept = []
    for obs in observations:
        live = engine.observation_get(tenant_id, obs.observation_id, branch=branch)
        if live is not None and live.status == "active":
            kept.append(obs)
    return kept


def sources_allow_embedding(
    source_cids: Sequence[str], get_evidence: Callable[[str], Any]
) -> bool:
    for cid in source_cids:
        ev = get_evidence(cid)
        if ev is None:
            continue
        if bool(getattr(ev, "erased", False)) or not may_embed_item(
            sensitivity=int(getattr(ev, "sensitivity", 0) or 0),
            access_policy=getattr(ev, "access_policy", None),
            erased=bool(getattr(ev, "erased", False)),
        ):
            return False
    return True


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


def format_unembedded_target(kind: str, data: Mapping[str, Any]) -> dict[str, Any]:
    if kind == "evidence":
        content = str(data.get("content") or "")
        return {
            "cid": str(data["cid"]),
            "user_id": str(data.get("user_id") or ""),
            "content": content,
            "text": content,
            "source_type": str(data.get("source_type") or ""),
            "sensitivity": int(data.get("sensitivity", 0) or 0),
            "access_policy": dict(data.get("access_policy") or {}),
        }
    if kind == "assertion":
        subject = str(data.get("subject") or "")
        predicate = str(data.get("predicate") or "")
        obj = str(data.get("object") or "")
        return {
            "id": str(data["id"]),
            "user_id": str(data.get("user_id") or ""),
            "subject": subject,
            "predicate": predicate,
            "object": obj,
            "text": f"{subject} {predicate} {obj}".strip(),
            "source_evidence_cids": list(data.get("source_evidence_cids") or []),
            "sensitivity": int(data.get("sensitivity", 0) or 0),
            "access_policy": dict(data.get("access_policy") or {}),
        }
    if kind == "observation":
        content = str(data.get("content") or "")
        return {
            "observation_id": str(data["observation_id"]),
            "user_id": str(data.get("user_id") or ""),
            "subject": str(data.get("subject") or ""),
            "topic": str(data.get("topic") or ""),
            "statement": content,
            "content": content,
            "text": content,
            "source_evidence_cids": list(data.get("source_evidence_cids") or []),
            "status": str(data.get("status") or "active"),
        }
    if kind == "preference":
        statement = str(data.get("statement") or "")
        return {
            "id": str(data["id"]),
            "user_id": str(data.get("user_id") or ""),
            "category": str(data.get("category") or ""),
            "statement": statement,
            "text": statement,
            "source_evidence_cids": list(data.get("source_evidence_cids") or []),
            "access_policy": dict(data.get("access_policy") or {}),
        }
    if kind == "knowledge_page":
        title = str(data.get("title") or "")
        body = str(data.get("content_markdown") or "")
        page_text = f"{title}\n{body}".strip() if title and body else (title or body)
        maint = data.get("maintenance") or {}
        summary = (
            maint.get("summary")
            if isinstance(maint, dict) and maint.get("summary")
            else title
        )
        return {
            "page_id": str(data["page_id"]),
            "user_id": str(data.get("user_id") or ""),
            "path": str(data.get("path") or ""),
            "title": title,
            "summary": str(summary or ""),
            "body": body,
            "content_markdown": body,
            "text": page_text,
            "source_evidence_cids": list(data.get("source_evidence_cids") or []),
            "status": str(data.get("status") or "active"),
        }
    raise ValueError(f"unsupported unembedded target kind: {kind!r}")


class _EngineCustodyMixin:
    """Shared observation-record and knowledge-page-record orchestration."""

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
        existing = self.observation_get(tenant_id, observation_id, branch=branch)
        if expected_version is not None:
            current_ver = existing.version if existing is not None else 0
            if current_ver != expected_version:
                raise ObservationConflict(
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

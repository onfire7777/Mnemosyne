"""Bounded derived candidates from already scored, source-owned vectors."""
from __future__ import annotations

from operator import attrgetter, itemgetter

from mnemosyne.access_policy import VECTOR_PARTITION_NONE, may_read_item, may_use_stored_embedding
from mnemosyne.retrieval import EmbeddingScope, projection_sources_readable, scored_channel_for_hit
from mnemosyne.text import lexical_score


def _eligible(engine, candidate, branch, filt, oracle):
    lookup = engine if oracle is None else oracle
    row = (engine._get_projection_for_adapter(candidate.tenant_id, branch, candidate.kind, candidate.id)
           if oracle is None else oracle._projection_row(candidate))
    if row is None or row.tenant_id != candidate.tenant_id:
        return False
    scope = EmbeddingScope()
    if not projection_sources_readable(
        lookup, candidate.provenance, tenant_id=candidate.tenant_id, branch=branch,
        filt=filt, policy=engine.policy, embedding=scope,
    ):
        return False
    sensitivity = int(getattr(row, "sensitivity", 0))
    decision = may_read_item(
        item_tenant_id=row.tenant_id, sensitivity=sensitivity, access_policy=row.access_policy,
        context=filt, policy_max_sensitivity=engine.policy.max_sensitivity, status=row.status,
    )
    return may_use_stored_embedding(
        decision=decision, sensitivity=sensitivity, access_policy=row.access_policy,
        embedding_partition=scope.partition,
    )


def expand_source_vectors(engine, query, hits, candidates, k, filt, *, oracle=None):
    """Propose at most two readable projections per source, reserving half the slots for original hits."""
    ranked = hits[:max(0, k)]
    sources = {(h.tenant_id, h.branch, h.id): h for h in ranked if h.kind == "evidence"}
    if k < 2 or not sources or not candidates.projection_positions:
        return ranked
    direct = {(h.kind, h.id) for h in ranked if h.kind != "evidence"}
    grouped = {}
    for index in candidates.projection_positions:
        row = candidates[index]
        if (row.kind, row.id) in direct or row.metadata.get("embedding_partition") == VECTOR_PARTITION_NONE:
            continue
        branch = row.branch if candidates.branch_override is None else candidates.branch_override
        anchors = [hit for cid in row.provenance if (hit := sources.get((row.tenant_id, branch, cid)))]
        if anchors:
            anchor = max(anchors, key=attrgetter("score"))
            grouped.setdefault(anchor.id, []).append((
                (-anchor.score, -lexical_score(query, row.text), row.id), row, branch, anchors,
            ))

    # Check the full source graph only until two eligible projections win each group.
    proposed = []
    for group in grouped.values():
        limit = len(proposed) + 2
        for key, row, branch, anchors in sorted(group, key=itemgetter(0)):
            if _eligible(engine, row, branch, filt, oracle):
                proposed.append((key, row, anchors))
                if len(proposed) == limit:
                    break

    keep = min(len(ranked), max((k + 1) // 2, k - len(proposed)))
    result = ranked[:keep]
    for key, row, anchors in sorted(proposed, key=itemgetter(0))[:k - keep]:
        hit = candidates.clone(row)
        hit.score = -key[0]
        hit.channel = scored_channel_for_hit(kind=hit.kind, base_channel="dense")
        hit.metadata.update(source_vector_proxy=True, dense_source_cids=[h.id for h in anchors],
                            stored_embedding_used=False)
        result.append(hit)
    return sorted(result, key=attrgetter("score"), reverse=True)

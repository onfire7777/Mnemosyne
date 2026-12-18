"""Shared retrieval post-processing, reality-monitoring, state-transition, and mixin helpers."""

from __future__ import annotations

import copy
import json
import logging
import math
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from hashlib import sha256
from itertools import batched
from typing import Any, Literal

from mnemosyne import text as text_kernels
from mnemosyne._engine_prospective import Intention, IntentionChange
from mnemosyne._engine_working_memory import WorkingMemoryItem, WorkingReader, working_datetime, working_values
from mnemosyne.access_policy import (
    effective_max_sensitivity,
    expiry_deadline,
    evidence_expiry_deadline,
    apply_relation_redactions,
    valid_citations,
    filter_export_for_context,
    may_read_item,
    may_use_stored_embedding,
    merge_access_policies,
    validate_access_policy,
    same_access_policy,
    vector_partition_for_item,
    VECTOR_PARTITION_NONE,
    VECTOR_PARTITION_PUBLIC,
    VECTOR_PARTITION_PRIVATE,
)
from mnemosyne.algorithms import ppr_power_iteration, fit_budget, mmr_from_vectors, mmr_uses_query, rrf_fuse, u_curve_order
from mnemosyne.assertion_semantics import (
    assertion_predicate_key,
    assertion_replacement_id,
    assertions_conflict,
    assertions_same_value,
)
from mnemosyne.canary_overlay import _relation_group_keys
from mnemosyne.calibration import (
    CalibrationSet,
    IsotonicCalibrator,
    calibrate_neural_margin_confidence,
    calibrate_retrieval_decision_confidence,
    conformal_prediction_set_size_for_hits,
    fuse_calibrated_confidence_from_hit,
)
from mnemosyne.cid_lists import CidList, JSON_LISTS, JSON_MAPS, copy_field, intern_cids, shared_or_copy
from mnemosyne.consciousness import RealityMonitor
from mnemosyne.ids import new_id
from mnemosyne.models import (
    OPERATIONAL_SOURCE_TYPES,
    Assertion,
    MergeReport,
    Contradiction,
    Justification,
    Evidence,
    Hit,
    Preference,
    Relation,
    RetrievalResult,
    dt_to_json,
    iso_utc,
    parse_dt,
    utc_now,
)
from mnemosyne.privacy import ErasureMode
from mnemosyne.pipeline import (
    currency_staleness_note,
    owner_scope_read_note,
    read_instant,
    run_retrieval_pipeline,
)
from mnemosyne.retrieval import (
    filter_derived_adapter_hits,
    validate_adapter_hit_scope,
    read_evidence_for_context,
    GLOBAL_SENSEMAKING_MODE,
    MEMORY_CHANNELS,
    QUERY_SUPPORT_THRESHOLD,
    HashingEmbeddingProvider,
    _bounded_float,
    derived_evidence_readable,
    _item_field,
    _native_evidence_reader,
    embed_query,
    embedding_space_id,
    evidence_current_for_context,
    declares_lineage,
    is_raptor_summary_item,
    is_retired_summary_metadata,
    marginal_gain_cutoff,
    query_mode_from_filter,
    query_support,
    workspace_broadcast_from_context,
)
from mnemosyne.policy import OperatingPolicy
from mnemosyne.retrieval_maintenance import fill_embeddings
from mnemosyne.security import (
    TrustTier,
    assemble_system_prompt as assemble_guarded_system_prompt,
    is_write_tainted,
    more_trusted,
    revision_rank,
    sanitize_retrieved_text,
    trust_weight,
)
from mnemosyne.standing import (
    normalise_reality_class,
    self_generation_budget_report,
    summary_sources,
    standing,
    standing_abstention_report,
    standing_observability_record,
)

logger = logging.getLogger(__name__)

def _to_utc_opt(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def mutation_scope_sql(cur, tenant, branch, *, postgres=False):
    """Both limits must see the same commit. SQLite can scan its live index in row order."""
    if postgres:
        scope, active, summary = "tenant_id=%s AND branch=%s", "NOT erased", "metadata->'summary'"
    else:
        scope, active = "tenant_id=? AND branch=?", "erased=0"
        summary = "CASE WHEN json_type(metadata, '$.summary')='object' THEN json_extract(metadata, '$.summary') END"
    rows = cur.execute(f"""
        SELECT id, NULL, NULL FROM assertions WHERE {scope} AND status='active'
        UNION ALL
        SELECT NULL, cid, summary FROM (
            SELECT cid, {summary} AS summary FROM evidence
            WHERE {scope} AND {active} AND retired_at IS NULL {"" if postgres else "ORDER BY rowid"}
        ) AS live
    """, (tenant, branch, tenant, branch))
    facts, live = set(), set()
    for fact, cid, summary in rows:
        if fact:
            facts.add(str(fact))
        elif cid:
            if summary and is_retired_summary_metadata({"summary": summary if postgres else json.loads(summary)}):
                continue
            live.add(cid.hex() if postgres else cid)
    return facts, live


def _capture_scopes(engine, tenant_id, branch, cids):
    """Probe active and tombstoned capture keys together, without fetching bodies or vectors."""
    if _native_evidence_reader(engine):
        return engine._evidence_column(tenant_id, cids, branch, "capture")
    # Adapters with a custom evidence reader keep control of visibility.
    rows = {}
    for cid in cids:
        if row := engine.get_evidence(tenant_id, cid, branch):
            rows[cid] = row.user_id, row.actor, row.session_id, row.erased
    return rows


def _normalized_sources(values: CidList) -> list[str]:
    return values if values._plain_cids() else intern_cids(str(cid) for cid in values if str(cid))


@dataclass(slots=True)
class RoutePlan:
    """Result of the cheap fast-vs-deep retrieval router (§22.1 / §30.4)."""

    mode: Literal["fast", "deep"]
    reason: str
    signals: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "reason": self.reason, "signals": dict(self.signals)}


_DEEP_ROUTE_MARKERS: tuple[str, ...] = (
    "why",
    "histor",
    "reconstruct",
    "trace",
    "timeline",
    "as of",
    "as-of",
    "originally",
    "evolve",
    "evolution",
    "decision",
    "how did",
    "what changed",
    "root cause",
    "over time",
    "across sessions",
    "back then",
)


def route(query: str, ctx: dict[str, Any] | None = None) -> RoutePlan:
    """Cheap fast-vs-deep retrieval router (§22.1 plan step / §30.4 fast path)."""
    ctx = ctx or {}
    workspace_broadcast = workspace_broadcast_from_context(ctx)
    override = ctx.get("mode")
    if override in ("fast", "deep"):
        return RoutePlan(
            override,
            f"explicit mode override -> {override}",
            {"override": override, "workspace_broadcast": workspace_broadcast},
        )

    normalized = query.lower().strip()
    tokens = normalized.split()
    matched_markers = [marker for marker in _DEEP_ROUTE_MARKERS if marker in normalized]
    long_query = len(tokens) >= 12
    exhaustive = ctx.get("required_accuracy") == "exhaustive"
    as_of_requested = bool(ctx.get("as_of"))
    signals: dict[str, Any] = {
        "deep_markers": matched_markers,
        "token_count": len(tokens),
        "long_query": long_query,
        "required_accuracy": ctx.get("required_accuracy"),
        "as_of": as_of_requested,
        "workspace_broadcast": workspace_broadcast,
    }

    if matched_markers:
        return RoutePlan(
            "deep", f"deep markers fired: {', '.join(matched_markers)}", signals
        )
    if exhaustive:
        return RoutePlan("deep", "caller requested exhaustive accuracy", signals)
    if as_of_requested:
        return RoutePlan("deep", "historical as-of reconstruction requested", signals)
    if long_query:
        return RoutePlan(
            "deep", "long multi-clause query suggests decomposition", signals
        )
    return RoutePlan("fast", "current-truth fast path; no deep signals", signals)


# import_message_ids: chat-export import keys an idempotent re-capture notes on the existing row.
_NON_CUSTODY_METADATA_KEYS = frozenset({"retrieval_index_retry", "lifecycle", "import_message_ids"})


def metadata_update(current, patch, branch, source_type, *, visible=None):
    """Merge public fields, keeping stored provenance out of the audit key lists."""
    if not isinstance(current, dict):
        raise ValueError("stored evidence metadata must be an object")
    updated = {**current, **patch}
    diff = {
        "branch": branch, "patch": patch, "source_type": source_type,
        "before_keys": sorted(visible(current) if visible else current),
        "after_keys": sorted(visible(updated) if visible else updated),
    }
    # Unknown keys scrub so a new revoking key cannot leave plaintext pages behind.
    return updated, diff, not patch or not _NON_CUSTODY_METADATA_KEYS.issuperset(patch)


def metadata_field_values(metadatas: Iterable[Mapping[str, Any]], fields: Sequence[str]) -> set[str]:
    """Values of the given metadata fields, list items flattened, for ``evidence_metadata_values``."""
    found: set[str] = set()
    for metadata in metadatas:
        for name in fields:
            value = metadata.get(name)
            found.update(str(item) for item in (value if isinstance(value, list) else [value]) if item is not None)
    return found


def graph_scope(tenant_id, branch, filt):
    """Resolve the same scope before traversal, adapter dispatch and cache lookup."""
    context = dict(filt or {})
    tenant = tenant_id or context.get("tenant_id") or context.get("tenant")
    branch = branch or context.get("branch") or "main"
    if any(context.get(key, tenant) != tenant for key in ("tenant_id", "tenant")) or context.get("branch", branch) != branch:
        return None
    if tenant is not None:
        context["tenant_id"] = tenant
    context["branch"] = branch
    return context


def graph_ppr_seed_hash(seed_set: set[str]) -> str:
    payload = json.dumps(
        sorted(seed_set), sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    # Earlier versions could match (or connect) two masked endpoints.
    return sha256(b"graph_ppr:v3:" + payload).hexdigest()


@dataclass(slots=True)
class GraphWindow:
    """Half-open interval around a lookup with no scheduled change of visibility."""

    moment: datetime
    start: datetime | None = None
    end: datetime | None = None

    def cut(self, boundary: datetime | None) -> None:
        if boundary is None:
            return
        if boundary <= self.moment:
            if self.start is None or boundary > self.start:
                self.start = boundary
        elif self.end is None or boundary < self.end:
            self.end = boundary

    def contains(self, moment: datetime) -> bool:
        return (self.start is None or self.start <= moment) and (self.end is None or moment < self.end)


class _GraphCacheMixin:
    """Only cache a plain reader's graph. Source revisions include transitive changes.

    Scheduled validity and access expiry can change *without* a write. Record
    their nearest boundaries at refresh, then check both clocks on each read.
    A race during traversal prevents publication, including after erasure.
    """

    _graph_live_key = "live"

    def _graph_key(self, seeds, as_of):
        return graph_ppr_seed_hash(seeds), graph_ppr_as_of_key(
            as_of, parse_dt(as_of), none_key=self._graph_live_key, fixed_width=self._graph_live_key == "live",
        )

    def _graph_stamp(self, revision, boundaries):
        if revision is None:
            return None
        window = GraphWindow(utc_now())
        for row in boundaries:
            for value in row:
                if value:
                    window.cut(value if isinstance(value, datetime) else expiry_deadline(value))
        return json.dumps([
            revision, int(self.policy.max_trust_tier), int(self.policy.max_sensitivity),
            dt_to_json(window.start), dt_to_json(window.end),
        ], separators=(",", ":"))

    def _graph_current(self, stamp, revision):
        if revision is None or not stamp:
            return False
        try:
            version, trust, sensitivity, start, end = json.loads(stamp)
            now = utc_now()
            return (
                (version, trust, sensitivity) ==
                (revision, int(self.policy.max_trust_tier), int(self.policy.max_sensitivity))
                and GraphWindow(now, parse_dt(start), parse_dt(end)).contains(now)
            )
        except (ValueError, TypeError, OverflowError):
            return False  # Old digests and malformed payloads are misses.

    def _read_graph_ppr_cache(self, tenant, branch, seeds, k, as_of, context):
        if (
            not seeds or not tenant or k <= 0 or self.adapters.graph_retriever is not None
            or context.keys() - {"tenant_id", "tenant", "branch", "role", "mnemosyne_role"}
            or any(str(context.get(key) or "reader").lower() != "reader" for key in ("role", "mnemosyne_role"))
        ):
            return None
        row = self._graph_payload(tenant, branch, *self._graph_key(seeds, as_of))
        if row is None:
            return None
        stamp, depth, data, revision = row
        if depth < k or not self._graph_current(stamp, revision):
            return None
        try:
            if isinstance(data, str):
                data = json.loads(data)
            if not isinstance(data, list) or len(data) < k:
                return None
            hits = [Hit(**item) for item in data[:k]]
            if any(hit.tenant_id != tenant or hit.branch != branch or not isinstance(hit.metadata, dict)
                   for hit in hits):
                return None
            for hit in hits:
                hit.metadata["graph_signal_cached"] = True
            return hits
        except (TypeError, ValueError):
            return None

    def refresh_graph_ppr_cache(
        self,
        seeds: list[str],
        k: int,
        as_of: datetime | None = None,
        tenant_id: str | None = None,
        branch: str = "main",
    ) -> dict[str, Any]:
        """Publish only a traversal whose source revision and time window still match."""
        seed_set = {str(seed).lower() for seed in seeds}
        if not seed_set or not tenant_id:
            return {"refreshed": False, "reason": "missing_seed_or_tenant", "hit_count": 0}
        if self.adapters.graph_retriever is not None:
            return {"refreshed": False, "reason": "external_graph", "hit_count": 0}
        tenant, branch = str(tenant_id), str(branch or "main")
        stamp = self._relations_fingerprint(tenant, branch)
        if stamp is None:
            return {"refreshed": False, "reason": "missing_source_revision", "hit_count": 0}
        seed_hash, key = self._graph_key(seed_set, as_of)
        hits = self.graph_ppr(seeds, k, as_of=as_of, tenant_id=tenant, branch=branch, use_cache=False)
        published = self._publish_graph(
            tenant, branch, seed_hash, key, stamp, k, sorted(seed_set), as_of, [hit.to_dict() for hit in hits],
        )
        result = {
            "refreshed": published, "hit_count": len(hits) if published else 0,
            "seed_hash": seed_hash, "as_of_key": key, "relation_fingerprint": stamp,
        }
        if not published:
            result["reason"] = "graph_changed"
        return result


def restated_relation_fold_key(hit: Hit, access_policy: Any) -> tuple[Any, ...] | None:
    """Restatements of one triple fold into one graph hit, never across security or redaction."""
    meta = hit.metadata
    if isinstance((meta.get("privacy") or {}).get("redacted_record"), dict):
        return None
    triple = (hit.branch, *(str(meta[key]).casefold() for key in ("source", "predicate", "target")))
    return _relation_fold_key(triple, access_policy, hit.trust_tier, hit.sensitivity, meta)


def _relation_fold_key(triple, policy, trust, sensitivity, meta):
    return (*triple, json.dumps(policy or {}, sort_keys=True, default=str), trust, sensitivity,
            meta.get("reality_class"), meta.get("source_evidence_status"))


def fold_restated_relation_hit(kept: Hit, other: Hit) -> Hit:
    """One hit per restated triple: the newest copy speaks and cites every copy's sources."""
    rep, rest = (kept, other)
    if (str(other.metadata.get("created_at") or ""), other.id) > (
        str(kept.metadata.get("created_at") or ""), kept.id
    ):
        rep, rest = (other, kept)
    cids = list(dict.fromkeys([*rep.provenance, *rest.provenance]))
    security = list(rep.metadata.get("source_evidence_security") or [])
    secured = {entry.get("cid") for entry in security if isinstance(entry, dict)}
    security += [
        entry for entry in rest.metadata.get("source_evidence_security") or []
        if not (isinstance(entry, dict) and entry.get("cid") in secured)
    ]
    restated = [
        rid for rid in (kept.id, *kept.metadata.get("restated_relation_ids", ()), other.id)
        if rid != rep.id
    ]
    return replace(
        rep,
        score=max(float(kept.score), float(other.score)),
        provenance=cids,
        metadata={
            **rep.metadata,
            "source_evidence_cids": list(cids),
            "source_evidence_security": security,
            "restated_relation_ids": restated,
        },
    )


@lru_cache(maxsize=1 << 16)
def _node_tokens(node: str) -> frozenset[str]:
    return frozenset(text_kernels.tokenize(node))


def graph_seeds(nodes, seeds):
    return {n for n in nodes if isinstance(n, str) and (n in seeds or not _node_tokens(n).isdisjoint(seeds))}


def masked_nodes(source, target, privacy):
    """A hidden endpoint is a unique leaf, never a searchable name or shared placeholder."""
    if not privacy.get("redacted_record"):
        return None, None
    fields = {field.strip(".") for field in privacy["redact_fields"]}
    return (object() if "source" in fields else source, object() if "target" in fields else target)


def graph_horizon(nodes, matched, hops):
    """Shortest paths through edges that survived the reader and time checks."""
    reached = set(matched)
    frontier = matched
    for _ in range(hops):
        frontier = {n for node in frontier for n in nodes[node] if n not in reached}
        if not frontier:
            break
        reached.update(frontier)
    return reached


@dataclass(slots=True)
class HopLimit:
    hops: int
    beyond: int = 0


class RelationGraph:
    """One ordered edge group per unordered node pair, reachable from either end."""

    __slots__ = ("nodes", "groups", "aliases")

    def __init__(self):
        self.nodes: dict[object, dict[object, list]] = {}
        self.groups: list[tuple[object, object, list]] = []
        self.aliases = False

    def add(self, rel, branch, decision, security=None):
        a, b = rel.source.lower(), rel.target.lower()
        if decision.redacted:
            _, privacy = apply_relation_redactions(source=rel.source, predicate=rel.predicate, target=rel.target,
                                                   access_policy=rel.access_policy, decision=decision)
            a, b = masked_nodes(a, b, privacy)
            if not isinstance(a, str) and not isinstance(b, str):
                return
        links = self.nodes.setdefault(a, {})
        group = links.get(b)
        if group is None:
            group = links[b] = self.nodes.setdefault(b, {})[a] = []
            self.groups.append((a, b, group))
            # Different graph nodes (Straße, STRASSE) can name one folded fact.
            if not decision.redacted:
                self.aliases = self.aliases or a.casefold() != a or b.casefold() != b
        group.append((rel, branch, decision, security))

    def _ranked_groups(self, matched):
        if not matched:
            return
        if len(matched) > 1 or any(n in self.nodes[n] for n in matched):
            for a, b, group in self.groups:
                if a in matched and b in matched:
                    yield a, b, group, None
        # An absent seed has no edges and cannot influence any other rank.
        ranks = ppr_power_iteration(self.nodes, matched.__contains__, closed=True)
        for node in sorted(ranks, key=ranks.get, reverse=True):
            score = ranks[node]
            if score <= 0:
                break
            if node in matched:
                continue
            links = self.nodes[node]
            direct = False
            for other, group in links.items():
                if other in matched:
                    direct = True
                    yield node, other, group, score
            if not direct:
                # With no seed neighbor use the first pair mentioning this node.
                other = next(iter(links))
                yield node, other, links[other], score

    def search(self, seeds, k, *, resolve=None, backend=None, limit=None):
        """Render after ranking and finish every copy of the last selected triple."""
        hits: list[Hit] = []
        emitted = []
        seen: set[str] = set()
        folded: dict[Any, int] = {}
        triples: set[tuple[str, ...]] = set()
        postgres = backend is not None
        matched = graph_seeds(self.nodes, seeds)
        if limit is not None:
            reached = graph_horizon(self.nodes, matched, limit.hops)
            outside = set()
        for a, b, group, rank in self._ranked_groups(matched):
            far = limit is not None and (a not in reached or b not in reached)
            for rel, branch, decision, security in group:
                if rel.id in seen:
                    continue
                # Only aliases, restatements and returned hits need a full fold key.
                unique = far and (decision.redacted or (len(group) == 1 and not self.aliases))
                triple = None if unique else (branch, rel.source.casefold(), rel.predicate.casefold(), rel.target.casefold())
                if not far and len(hits) >= k and triple not in triples:
                    continue
                if security is None:
                    security = resolve(rel, branch)
                    if security is None:  # Access may have expired during ranking.
                        continue
                seen.add(rel.id)
                if far:
                    # Count each out-of-range fact once, without building a full public Hit.
                    outside.add(rel.id if unique else _relation_fold_key(
                        triple, rel.access_policy, security["trust_tier"], security["sensitivity"], security,
                    ))
                    continue
                fields = {"source": rel.source, "predicate": rel.predicate, "target": rel.target}
                text, privacy = apply_relation_redactions(**fields, access_policy=rel.access_policy, decision=decision)
                if decision.redacted:
                    # A fallback text mask does not identify safe structured fields.
                    fields = privacy.setdefault("redacted_record", {key: "[REDACTED]" for key in fields})
                score = float(rel.confidence) if rank is None else rank
                if postgres and rank is not None:
                    score *= float(rel.confidence)
                meta = {
                    **fields, "confidence": rel.confidence, "created_at": iso_utc(rel.valid_from),
                    "source_evidence_cids": shared_or_copy(rel.source_evidence_cids),
                    "reality_class": security["reality_class"],
                    "source_evidence_status": security["source_evidence_status"],
                    "source_evidence_security": [item.copy() for item in security["source_evidence_security"]],
                    "privacy": privacy,
                }
                if rank is None:
                    meta["direct_seed_relation"] = True
                if postgres:
                    meta["backend"] = backend
                else:
                    emitted.append((rel, branch, score))
                hit = Hit(
                    id=rel.id, kind="relation", tenant_id=rel.tenant_id, branch=branch, text=text, score=score,
                    channel="postgres_graph_ppr" if postgres else "graph_ppr",
                    provenance=shared_or_copy(rel.source_evidence_cids), trust_tier=security["trust_tier"],
                    sensitivity=security["sensitivity"], metadata=meta,
                )
                key = restated_relation_fold_key(hit, rel.access_policy) or hit.id
                if key in folded:
                    slot = folded[key]
                    hits[slot] = fold_restated_relation_hit(hits[slot], hit)
                elif len(hits) < k:
                    folded[key] = len(hits)
                    triples.add(triple)
                    hits.append(hit)
            if limit is None and len(hits) >= k and not self.aliases:
                break
        if limit is not None:
            limit.beyond = len(outside)
        return hits, emitted


def graph_ppr_as_of_key(
    as_of: datetime | None,
    moment: datetime,
    *,
    none_key: str = "live",
    fixed_width: bool = True,
) -> str:
    if as_of is None:
        return none_key
    return dt_to_json(moment) if fixed_width else moment.isoformat()


type AccessRefs = dict[tuple[str, str], tuple[Counter[str], set[str]]]


def retrieval_access_refs(hits: Sequence[Hit]) -> AccessRefs:
    """Count assertion visits, deduplicate evidence and exclude transient working hits."""
    refs = defaultdict(lambda: (Counter(), set()))
    for hit in hits:
        if hit.kind == "working":
            continue
        assertions, cids = refs[hit.tenant_id, hit.branch]
        if hit.id and hit.kind == "assertion":
            assertions[hit.id] += 1
        elif hit.id and hit.kind == "evidence":
            cids.add(hit.id)
        cids.update(str(cid) for cid in hit.provenance if cid)
    return refs


def next_access_lifecycle(metadata: dict, stamp: datetime, visits: int = 1) -> dict:
    lifecycle = metadata.get("lifecycle")
    lifecycle = dict(lifecycle) if isinstance(lifecycle, dict) else {}
    try:
        count = int(lifecycle.get("access_count", 0))
    except (TypeError, ValueError, OverflowError):
        count = 0
    lifecycle.update(access_count=count + visits, last_accessed=stamp.isoformat())
    return lifecycle


def assertion_epistemic_metadata(scope: object, calibration: object) -> dict[str, Any]:
    """Hit metadata naming how an assertion is known (observed_tool, reported_belief, ...)."""
    scope = scope if isinstance(scope, Mapping) else {}
    calibration = calibration if isinstance(calibration, Mapping) else {}
    qualifiers = calibration.get("qualifiers")
    value = (scope.get("epistemic_class") or calibration.get("epistemic_class")
             or (qualifiers.get("epistemic_class") if isinstance(qualifiers, Mapping) else None))
    return {"epistemic_class": value} if value else {}


def writer_metadata(metadata: Mapping[str, Any] | None) -> dict[str, str]:
    """The recorded writing client's label, so search hits name who wrote them."""
    writer = (metadata or {}).get("agent_id")
    return {"agent_id": writer} if isinstance(writer, str) and writer.strip() else {}


RECORD_FIELDS = {
    cls: tuple(f.name for f in fields(cls))
    for cls in (Evidence, Assertion, Relation, Preference, Intention, WorkingMemoryItem, Contradiction, Justification)
}


def clone_record[T](row: T, *, access_policy=None) -> T:
    """Detach a row, preserving aliases. A supplied policy is already a private snapshot."""
    cls = type(row)
    names = RECORD_FIELDS.get(cls)
    if names is None:  # Preserve subclass copy protocols.
        clone = copy.deepcopy(row)
        if access_policy is not None:
            clone.access_policy = access_policy
        return clone
    clone = cls.__new__(cls)
    memo: dict[int, Any] = {id(row): clone}
    if isinstance(row, Evidence) and type(vector := row.embedding) is list:
        snapshot = text_kernels.plain_float_snapshot(vector)
        if snapshot is not None:
            memo[id(vector)] = snapshot
    for name in names:
        value = getattr(row, name)
        if access_policy is not None and name == "access_policy":
            object.__setattr__(clone, name, access_policy)
            continue
        kind = type(value)
        if value is not None and kind is not str and kind is not int and kind is not float and kind is not bool:
            if kind is datetime and value.tzinfo is UTC:
                value = memo.setdefault(id(value), value)
            elif kind in JSON_MAPS or kind in JSON_LISTS:
                value = copy_field(value, memo) if value else memo.setdefault(id(value), value.copy())
            else:
                value = copy.deepcopy(value, memo)
        object.__setattr__(clone, name, value)
    return clone


def classify_evidence_reality(ev: Evidence) -> str:
    return classify_source(ev.actor, ev.source_type, ev.trust_tier, ev.metadata)


def classify_source(actor: str, source_type: str, trust_tier: int, metadata: dict[str, Any]) -> str:
    if not isinstance(metadata, dict):
        return "unknown"
    explicit = normalise_reality_class(metadata["reality_class"]) if "reality_class" in metadata else None
    if explicit and explicit != "grounded":
        return explicit
    source = source_type.lower()
    actor = actor.lower()
    if "simulation" in source or "synthetic" in source or "generated" in source or "hypothesis" in source:
        base_class = "simulated"
    elif actor == "assistant" or "summary" in source or "trace" in source or "analysis" in source or "consolidation" in source:
        base_class = "self_generated"
    elif actor in {"system", "tool"} and any(
        marker in source for marker in ("scratchpad", "workspace", "thought", "reflection")
    ):
        base_class = "self_generated"
    elif actor == "external" or trust_tier >= int(TrustTier.LOW):
        base_class = "externally_suggested"
    else:
        return "grounded"
    # An explicit label cannot promote a source to grounded.
    return "unknown" if explicit else base_class


#: Media-extraction lineage a derived-text hit carries, so the agent can fetch the original.
MEDIA_LINEAGE_KEYS = ("source_evidence_cid", "source_modality", "media_type")


def evidence_hit_text(content: str | None, content_pointer: str | None, modality: str, metadata: Mapping[str, Any]) -> str:
    """Hit text for an evidence row; a textless media row names its type, never its storage URI."""
    if content:
        return content
    if modality == "text":
        return content_pointer or f"{modality} evidence"
    resource = metadata.get("resource") if isinstance(metadata.get("resource"), Mapping) else {}
    media_type = metadata.get("media_type") or (resource.get("metadata") or {}).get("media_type") or "media"
    return f"[{modality} {media_type} with no extracted text]"


def is_textless_media_without_vector(content: str | None, modality: str, metadata: Mapping[str, Any]) -> bool:
    """A media row with no text and no media vector: only a placeholder could match, so it is no candidate."""
    return not content and modality != "text" and not isinstance(metadata.get("media_embedding"), dict)


_SELF_ANCESTORS = ("self_generated_ancestor_cids", "self_generated_ancestors", "derived_from_self_cids", "source_self_cids")
_SELF_KEYS = frozenset((*_SELF_ANCESTORS, "provenance"))


def has_self_generated_ancestor(metadata: Mapping[str, Any]) -> bool:
    if not metadata or _SELF_KEYS.isdisjoint(metadata):
        return False
    for key in _SELF_ANCESTORS:
        value = metadata.get(key)
        if value is None:
            continue
        if isinstance(value, (list, tuple, set)) and any(str(item) for item in value):
            return True
        if isinstance(value, str) and value.strip():
            return True
    provenance = metadata.get("provenance")
    return isinstance(provenance, dict) and bool(provenance.get("self_generated") or provenance.get("self_generated_ancestor"))


NON_FACT_ROLES = frozenset({"operational", "conversational_request", "host_generated", "phatic"})


def derived_fact_source(ev) -> bool:
    """A restatement may carry useful text but is never a new witness."""
    name = (getattr(ev, "source_type", "") or "").lower()
    meta = getattr(ev, "metadata", None)
    if declares_lineage(name, meta) or "summary" in name or "consolidation" in name:
        return True
    if meta and (not isinstance(meta, dict) or meta.get("kind") == "abstractive_gist"):
        return True
    for tag in getattr(ev, "capability_tags", None) or ():
        if str(tag).startswith("derived-") or str(tag) in {"consolidation-gist", "source:consolidation"}:
            return True
    return False


def corroboration_rejection(ev, reality_class: str) -> str | None:
    """Same reasons for an independent vote in a fact, graph edge or observation."""
    metadata = getattr(ev, "metadata", None) or {}
    if getattr(ev, "erased", False):
        return "erased"
    if getattr(ev, "retired_at", None) is not None:
        return "retired"
    if not isinstance(metadata, dict):
        return "not_grounded:unknown"
    if metadata.get("quarantine_reason"):
        return "quarantined"
    if is_retired_summary_metadata(metadata):
        return "retired"
    if is_write_tainted(getattr(ev, "capability_tags", None)):
        return "sanitized_data_only"
    deadline = evidence_expiry_deadline(getattr(ev, "access_policy", None), metadata)
    if deadline is not None and deadline <= utc_now():
        return "expired"
    if reality_class != "grounded":
        return f"not_grounded:{reality_class}"
    if has_self_generated_ancestor(metadata):
        return "shares_self_generated_ancestor"
    if getattr(ev, "source_type", None) in OPERATIONAL_SOURCE_TYPES or metadata.get("memory_role") in NON_FACT_ROLES:
        return "operational"
    if derived_fact_source(ev):
        return "derived"
    return None


def independent_source_key_from_evidence(ev: Evidence) -> str:
    identity = ev.source_identity or ev.content_pointer or ev.cid or ev.content
    return f"{ev.source_type}:{identity}"


@lru_cache(maxsize=16)
def _source_weights(tier: int) -> tuple[float, float]:
    weight = trust_weight(tier)
    return weight, round(weight, 6)


def source_vote(cid: str, root: str, tier: int) -> tuple[float, dict]:
    """Accumulate full precision. Only the published weight is rounded."""
    weight, display = _source_weights(tier)
    return weight, {"cid": cid, "root": root, "trust_tier": tier, "weight": display}


def independent_corroboration_report_from_evidence(
    rows: Sequence[Evidence], *, missing_cids: Sequence[str] = ()
) -> dict[str, Any]:
    roots: set[str] = set()
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    self_generated_count = 0
    trust_sum = 0.0
    for ev in rows:
        cid = ev.cid or ""
        reality_class = classify_evidence_reality(ev)
        reason = corroboration_rejection(ev, reality_class)
        if reason in {"not_grounded:self_generated", "not_grounded:simulated"}:
            self_generated_count += 1
        root = independent_source_key_from_evidence(ev)
        if reason is None and root in roots:
            reason = "duplicate_source_root"
        if reason is not None:
            rejected.append(
                {"cid": cid, "reason": reason, "reality_class": reality_class}
            )
            continue
        roots.add(root)
        weight, vote = source_vote(cid, root, int(ev.trust_tier))
        trust_sum += weight
        accepted.append(vote)
    for cid in missing_cids:
        rejected.append({"cid": cid, "reason": "missing", "reality_class": "unknown"})
    return {
        "independent_corroboration_count": len(accepted),
        "independent_corroboration_weight": round(min(trust_sum, 5.0) / 5.0, 6),
        "self_generated_corroboration_count": self_generated_count,
        "rejected_corroboration_count": len(rejected),
        "accepted_corroborators": accepted,
        "rejected_corroborators": rejected,
    }


def embedding_key(hit: Hit) -> tuple[str, str, str, str]:
    return hit.kind, hit.tenant_id, "*" if hit.kind == "preference" else hit.branch, hit.id


def hit_is_redacted(hit: Hit, *, missing: bool = False) -> bool:
    privacy = hit.metadata.get("privacy")
    if privacy is None:
        return missing
    return not isinstance(privacy, dict) or privacy.get("redacted", missing) is not False


def hit_embedding_partition(hit: Hit) -> str:
    partition = hit.metadata.get("embedding_partition") or VECTOR_PARTITION_PUBLIC
    if partition == VECTOR_PARTITION_PUBLIC and (hit.sensitivity >= 2 or hit_is_redacted(hit)):
        return VECTOR_PARTITION_PRIVATE
    return partition


def stored_embedding_from_record(hit: Hit, row, vector, filt, adapters, max_sensitivity, stamp=None, *, segment_dims=None):
    """Check a stored vector without copying it. Packed input is always in f64 units."""
    if row is None or hit.metadata.get("embedding_partition") == VECTOR_PARTITION_NONE or hit_is_redacted(hit):
        return None
    if not vector and hit.kind == "knowledge_page":
        maintenance = row.get("maintenance") or {}
        if isinstance(maintenance, dict) and isinstance(maintenance.get("embedding"), list):
            vector = maintenance["embedding"]
            stamp = maintenance.get("embedding_space")
    if not vector or _item_field(row, "tenant_id", hit.tenant_id) != hit.tenant_id:
        return None
    status = _item_field(row, "status", "active")
    if status != "active" and not (hit.kind == "assertion" and status == "contested"):
        return None
    partition, media = None, False
    if hit.kind == "evidence":
        if not evidence_current_for_context(row, filt):
            return None
        meta = _item_field(row, "metadata") or {}
        stamp, partition = meta.get("embedding_space"), meta.get("embedding_partition")
        media = meta.get("media_embedding")
    elif hit.kind != "preference" and _item_field(row, "branch", hit.branch) != hit.branch:
        return None
    embedder = adapters.embedding
    if stamp and stamp != embedding_space_id(embedder):
        return None
    if type(embedder) is HashingEmbeddingProvider and not media:
        # A packed parent can be a presence marker. Segment scoring checks
        # each individual buffer against the query's exact width.
        expected = embedder.dims
        if segment_dims is None:
            segment_dims = len(vector)
            if isinstance(vector, (bytes, memoryview)):
                expected *= 8
        if segment_dims != expected:
            return None
    sensitivity = int(_item_field(row, "sensitivity") or 0)
    policy = _item_field(row, "access_policy")
    decision = may_read_item(
        item_tenant_id=hit.tenant_id, sensitivity=sensitivity, access_policy=policy,
        context=filt, policy_max_sensitivity=max_sensitivity,
        status=status, erased=bool(_item_field(row, "erased")),
    )
    if may_use_stored_embedding(
        decision=decision, sensitivity=sensitivity, access_policy=policy, embedding_partition=partition,
    ):
        return vector
    return None


DenseSegment = tuple[int, int, int, Sequence[float]]


def dense_segment_metadata(index: int, start: int, end: int, score: float) -> dict[str, Any]:
    """Where in a hit's text its best segment vector sits (``_trim_hit_window`` centres on it)."""
    return {"index": int(index), "char_start": int(start), "char_end": int(end), "score": float(score)}


def prepare_write[T](row: T, kind: str, branch: str | None = None) -> T:
    """Detach a write once, including the private policy snapshot made by validation."""
    policy = validate_access_policy(row.access_policy, tenant_id=row.tenant_id, location=f"{kind}.access_policy")
    item = clone_record(row, access_policy=policy)
    if branch is not None:
        item.branch = branch
    return item


def check_preference_owner(pref: Preference, stored: Preference | None) -> None:
    if stored and (stored.tenant_id, stored.user_id) != (pref.tenant_id, pref.user_id):
        raise ValueError("preference id belongs to another owner")


def apply_preference_replay(pref: Preference, existing_preferences: Iterable[Preference]) -> None:
    for item in existing_preferences:
        if (
            item.id != pref.id
            and item.status == pref.status == "active"
            and item.tenant_id == pref.tenant_id
            and item.user_id == pref.user_id
            and item.category == pref.category
            and item.scope == pref.scope
            and item.statement == pref.statement
            and item.exceptions == pref.exceptions
            and same_access_policy(item.access_policy, pref.access_policy)
            and set(item.source_evidence_cids) == set(pref.source_evidence_cids)
        ):
            pref.id = item.id
            pref.valid_from = item.valid_from
            pref.explicit = pref.explicit or item.explicit
            break


def preference_vector_current(previous: Preference, current: Preference) -> bool:
    return (
        current.status == previous.status == "active"
        and previous.statement == current.statement
        and same_access_policy(previous.access_policy, current.access_policy)
        and set(previous.source_evidence_cids) == set(current.source_evidence_cids)
    )


def audit_fields(actor, source, trust_tier, capability_tags, diff, event_time):
    """Normalize a receipt without mutating the caller's payload."""
    if event_time.tzinfo is None:
        raise ValueError("audit event time must be timezone-aware")
    tags = sorted(set(capability_tags)) if capability_tags else []
    body = dict(diff)
    body.setdefault("source", source or actor)
    if trust_tier is not None:
        body.setdefault("trust_tier", trust_tier)
    if tags:
        body.setdefault("capability_tags", tags)
    return tags, body, event_time.astimezone(UTC)


def audit_record(tenant_id, actor, op, target_id, diff, source, trust_tier, capability_tags, event_id, event_time):
    """The local file and SQLite persist the same audit envelope."""
    tags, body, at = audit_fields(actor, source, trust_tier, capability_tags, diff, event_time)
    return {
        "id": event_id or new_id(), "tenant_id": tenant_id, "actor": actor, "op": op,
        "target_id": target_id, "source": source or actor, "trust_tier": trust_tier,
        "capability_tags": tags, "diff": body, "at": at.isoformat(),
    }


def preference_audit(pref: Preference) -> dict[str, Any]:
    return {
        "category": pref.category,
        "explicit": pref.explicit,
        "source_evidence_cids": pref.source_evidence_cids,
        "access_policy": pref.access_policy,
    }


def register_entity_transition(
    tenant_id: str,
    canonical: str,
    existing: dict[str, Any] | None,
    *,
    alias: str | None = None,
    entity_type: str = "unknown",
    summary: str | None = None,
    source_evidence_cids: list[str] | None = None,
    access_policy: dict[str, Any] | None = None,
    union_sources: Callable[[Any, Any], list[Any]] | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    canonical = canonical.strip() or "unknown-entity"
    incoming_access_policy = copy.deepcopy(
        validate_access_policy(
            access_policy if access_policy is not None else {"tenant": tenant_id},
            tenant_id=tenant_id,
            location="entity.access_policy",
        )
    )
    source_cids = (
        source_evidence_cids
        if type(source_evidence_cids) is CidList
        else list(source_evidence_cids or [])
    )
    aliases = {canonical}
    if alias and alias.strip():
        aliases.add(alias.strip())
    if existing is None:
        effective_access_policy = incoming_access_policy
        row: dict[str, Any] = {
            "id": new_id(),
            "tenant_id": tenant_id,
            "canonical": canonical,
            "type": entity_type,
            "summary": copy.deepcopy(summary),
            "salience": 0.5,
            "aliases": [],
            "source_evidence_cids": [],
            "access_policy": effective_access_policy,
            "updated_at": utc_now().isoformat(),
        }
    else:
        row = existing
        current_access_policy = validate_access_policy(
            row.get("access_policy") or {"tenant": tenant_id},
            tenant_id=tenant_id,
            location="entity.access_policy",
        )
        effective_access_policy = (
            merge_access_policies(
                [current_access_policy, incoming_access_policy],
                tenant_id=tenant_id,
            )
            if access_policy is not None
            else current_access_policy
        )
    row["type"] = row.get("type") or entity_type
    if summary:
        row["summary"] = copy.deepcopy(summary)
    row["access_policy"] = effective_access_policy
    row["aliases"] = sorted(set(row.get("aliases", [])) | aliases)
    if union_sources is not None:
        row["source_evidence_cids"] = union_sources(
            row.get("source_evidence_cids", []), source_cids
        )
    else:
        row["source_evidence_cids"] = intern_cids(
            sorted(set(row.get("source_evidence_cids", [])) | set(source_cids))
        )
    row["updated_at"] = utc_now().isoformat()
    audit_diff = {"aliases": list(row["aliases"])}
    return canonical, row, audit_diff


def reinstate_after_erasure(retracted_ids: Collection[str], assertions: Sequence[Assertion]) -> list[Assertion]:
    """Superseded predecessors to reopen because the update that replaced them was erased.

    Only a row closed exactly when its erased successor began (an ordinary supersede)
    qualifies, so a trust-rejected row (no ``valid_to``) or one with its own stated end
    stays closed. One row per slot, the newest, and none where a conflicting value is
    still current.
    """
    by_id = {item.id: item for item in assertions}

    def slot(item: Assertion) -> tuple[Any, ...]:
        return (item.user_id, item.subject, assertion_predicate_key(item.predicate)[0],
                json.dumps(item.scope, sort_keys=True))

    newest: dict[tuple[Any, ...], Assertion] = {}
    for item in assertions:
        successor = by_id.get(item.superseded_by or "")
        if (item.status != "superseded" or item.id in retracted_ids or successor is None
                or successor.id not in retracted_ids or item.valid_to is None
                or _to_utc_opt(item.valid_to) != _to_utc_opt(successor.valid_from)):
            continue
        key = slot(item)
        if key not in newest or item.valid_from > newest[key].valid_from:
            newest[key] = item
    current = [item for item in assertions if item.status in {"active", "contested"}]
    return [item for key, item in newest.items()
            if not any(slot(peer) == key and assertions_conflict(peer, item) for peer in current)]


def relation_closed_with(item: Assertion, closed_at: datetime | None, relation: Relation) -> bool:
    """Was ``relation`` closed when ``item`` was superseded at ``closed_at``?"""
    return (
        relation.valid_to is not None
        and _to_utc_opt(relation.valid_to) == _to_utc_opt(closed_at)
        and (relation.source.strip().lower(), relation.predicate.strip().lower())
        in _relation_group_keys(item.subject, item.predicate)
        and relation.target.strip().lower() == item.object.strip().lower()
        and (item.user_id is None or bool(set(item.source_evidence_cids) & set(relation.source_evidence_cids)))
    )


def assertion_closure(item: Assertion) -> dict[str, Any] | None:
    """What closes ``item`` (a closed status, its ends, its successor) in a JSON-stable form; None when open."""
    closure = {
        "status": item.status if item.status not in {"candidate", "active", "contested"} else None,
        **{name: moment.isoformat() if (moment := _to_utc_opt(getattr(item, name))) else None
           for name in ("valid_to", "expired_at")},
        "superseded_by": item.superseded_by or None,
    }
    return closure if any(closure.values()) else None


def merge_carries_reopen(incoming: Assertion, stored: Assertion | None) -> bool:
    """Whether a merged branch copy reopens ``stored`` on the target (all three merges ask this).

    Only when the branch explicitly reopened (``reopened_closure``) the very closure ``stored`` still
    holds. A closure the target made after the branch forked or reopened differs from it, so a stale
    copy keeps that closure (``hold_assertion_closure``). A target that already took this reopen (it
    carries the same marker) and closed again, even with an identical closure (a supersession's end
    and successor are deterministic), is past it: the stale copy never reopens it twice.
    """
    marker = (incoming.calibration or {}).get("reopened_closure")
    return (bool(marker) and stored is not None and assertion_closure(incoming) is None
            and assertion_closure(stored) == _marker_closure(marker)
            and (stored.calibration or {}).get("reopened_closure") != marker)


def _marker_closure(marker: Any) -> Any:
    """The closure a ``reopened_closure`` marker records, without when it was reopened."""
    return {key: value for key, value in marker.items() if key != "reopened_at"} if isinstance(marker, dict) else marker


def keep_target_reopen(incoming: Assertion, stored: Assertion | None, forked_at: Any) -> None:
    """Keep a reopen the target made after the branch forked against the branch's stale copy (all merges).

    The copy still holds the very closure the target reopened (``reopened_closure``, stamped
    ``reopened_at``) after ``forked_at``, and never saw that reopen, so it takes the target's open
    state instead of closing the row again. A closure the branch made itself differs from the
    reopened one, or follows the branch's own copy of the reopen, and still merges.
    """
    marker = None if stored is None else (stored.calibration or {}).get("reopened_closure")
    if stored is None or not isinstance(marker, dict) or not isinstance(marker.get("reopened_at"), str):
        return
    reopened_at, fork = parse_dt(marker["reopened_at"]), parse_dt(forked_at)
    if (assertion_closure(stored) is not None or fork is None or reopened_at is None or reopened_at <= fork
            or (incoming.calibration or {}).get("reopened_closure") == marker
            or assertion_closure(incoming) != _marker_closure(marker)):
        return
    for name in ("status", "superseded_by", "valid_to", "expired_at"):
        setattr(incoming, name, copy.deepcopy(getattr(stored, name)))


def assertion_vector_partition(item: Assertion) -> str:
    deadline = evidence_expiry_deadline(item.access_policy, None)
    if deadline is not None and deadline <= utc_now():
        return "none"
    return vector_partition_for_item(
        sensitivity=int(item.sensitivity), access_policy=item.access_policy, status=item.status,
    )


@dataclass(slots=True)
class AssertionReplay:
    source: Assertion
    forked_at: Any
    corrected_id: str | None
    existing: Assertion | None = None

    @classmethod
    def from_source(cls, source, prior, forked_at, planned=None):
        # Only a reciprocal correction in the same owner's fact history can replay a closed target.
        completed = (prior is not None and prior.status == "superseded" and prior.superseded_by == source.id
                     and prior.id != source.id and prior.tenant_id == source.tenant_id
                     and prior.user_id == source.user_id and prior.subject == source.subject
                     and prior.scope == source.scope
                     and assertion_predicate_key(prior.predicate)[0] == assertion_predicate_key(source.predicate)[0])
        corrected = (planned.get(prior.id, prior.id) if planned else prior.id) if completed else None
        return cls(source, forked_at, corrected)

    def same_fact(self, item):
        return (not self.existing and self.source.statement() == item.statement()
                and self.source.source_evidence_cids == item.source_evidence_cids
                and self.source.user_id == item.user_id)


def remap_assertion_links(item: Assertion, ids: Mapping[str, str]) -> None:
    """Keep both directions of a correction and any saved closure on the destination branch."""
    if item.superseded_by:
        item.superseded_by = ids.get(item.superseded_by, item.superseded_by)
    calibration = item.calibration or {}
    replaced = calibration.get("replaces_assertion_id")
    if isinstance(replaced, str) and replaced in ids:
        item.calibration = {**calibration, "replaces_assertion_id": ids[replaced]}
    marker = calibration.get("reopened_closure")
    if isinstance(marker, dict) and isinstance(next_id := marker.get("superseded_by"), str) and next_id in ids:
        item.calibration = {**item.calibration, "reopened_closure": {**marker, "superseded_by": ids[next_id]}}


def replay_assertions(report: MergeReport, rows: Sequence[Assertion], planned: Mapping[str, str],
                      forked_at: Any, apply: Callable[[Assertion, AssertionReplay], str]) -> dict[str, str]:
    """Replay a branch through normal belief revision. Return planned IDs absorbed by another peer."""
    history = {(a.tenant_id, a.id): a for a in rows if a.status == "superseded" and a.superseded_by}
    absorbed = {}
    for source in rows:
        item = clone_record(source)
        item.branch = report.into_branch
        item.id = planned.get(source.id, source.id)
        remap_assertion_links(item, planned)
        replaced = (source.calibration or {}).get("replaces_assertion_id")
        prior = history.get((source.tenant_id, replaced)) if isinstance(replaced, str) else None
        replay = AssertionReplay.from_source(source, prior, forked_at, planned)
        actual = apply(item, replay)
        report.assertion_id_map[source.id] = actual
        if actual == item.id and replay.existing is None:
            report.assertions_added += 1
        else:
            report.assertions_merged += 1
            if actual != item.id:
                absorbed[item.id] = actual
    return absorbed


def hold_assertion_closure(incoming: Assertion, stored: Assertion | None, *, reopen: bool = False,
                           replay: AssertionReplay | None = None) -> None:
    """Keep a stored row's end when ``incoming`` re-upserts its id (all three engines call this first).

    An upsert may set or tighten ``valid_to`` / ``expired_at`` and close a row further, but a stale copy
    never clears an end or revives a closed status: only ``reopen=True`` (the explicit un-supersede path) does.
    A reopen records the closure it cleared (``reopened_closure``) so a merge can carry it (``merge_carries_reopen``).
    A row erasure scrubbed is final: no copy, reopening or not, brings back its text, sources or status.
    """
    if stored is None:
        return
    if replay is not None:
        replay.existing = stored
        keep_target_reopen(incoming, stored, replay.forked_at)
        reopen = merge_carries_reopen(incoming, stored)
    if incoming.user_id != stored.user_id:
        raise ValueError("assertion id belongs to another owner")
    if (stored.calibration or {}).get("dependency_erased"):
        for name in ("subject", "predicate", "object", "scope", "calibration", "source_evidence_cids",
                     "status", "valid_to", "expired_at", "superseded_by"):
            setattr(incoming, name, copy.deepcopy(getattr(stored, name)))
        return
    # The last reopen stays recorded however the row is rewritten, so a stale copy cannot replay it.
    if (kept_marker := (stored.calibration or {}).get("reopened_closure")) and not (
            incoming.calibration or {}).get("reopened_closure"):
        incoming.calibration = {**(incoming.calibration or {}), "reopened_closure": kept_marker}
    if reopen:
        cleared = assertion_closure(stored)
        if cleared is not None and assertion_closure(incoming) is None:
            # A merge carries the branch's own marker (and its time); a fresh reopen is stamped now.
            carried = (incoming.calibration or {}).get("reopened_closure")
            marker = carried if (carried != kept_marker and _marker_closure(carried) == cleared) else {
                **cleared, "reopened_at": utc_now().isoformat()}
            incoming.calibration = {**(incoming.calibration or {}), "reopened_closure": marker}
        return
    for name in ("valid_to", "expired_at"):
        kept, new = _to_utc_opt(getattr(stored, name)), _to_utc_opt(getattr(incoming, name))
        if kept is not None and (new is None or new > kept):
            setattr(incoming, name, getattr(stored, name))
    start, end = _to_utc_opt(incoming.valid_from), _to_utc_opt(incoming.valid_to)
    if start is not None and end is not None and start >= end and end == _to_utc_opt(stored.valid_to):
        incoming.valid_from = stored.valid_from  # a held end closes the stored interval: never invert it
    if stored.status not in {"candidate", "active", "contested"} and incoming.status in {"candidate", "active", "contested"}:
        incoming.status, incoming.superseded_by = stored.status, stored.superseded_by


def superseded_relations(
    relations: Iterable[Relation], subject: str, predicate: str, obj: str, valid_to: datetime,
    source_evidence_cids: Sequence[str] | None,
) -> Iterable[Relation]:
    """Only close matching edges that already existed at the end of the old fact."""
    groups = _relation_group_keys(subject, predicate)
    target = obj.strip().lower()
    sources = None if source_evidence_cids is None else set(source_evidence_cids)
    end = _to_utc_opt(valid_to)
    if end is None or (sources is not None and not sources):
        return
    for rel in relations:
        if (rel.source.strip().lower(), rel.predicate.strip().lower()) not in groups or rel.target.strip().lower() != target:
            continue
        if sources is not None and sources.isdisjoint(rel.source_evidence_cids):
            continue
        start, stop = _to_utc_opt(rel.valid_from), _to_utc_opt(rel.valid_to)
        if (start is None or start < end) and (stop is None or stop > end):
            yield rel


def _rebalance_contested(items: list[Assertion]) -> None:
    total = sum(max(item.confidence, 0.01) for item in items)
    for item in items:
        item.calibration = {**item.calibration, "hypothesis_prob": max(item.confidence, 0.01) / total}


def _apply_schema_fast_path(
    item: Assertion, requested: str, policy: OperatingPolicy, corroborate: Callable[[list[str]], dict[str, Any]],
) -> None:
    """A schema match needs independent evidence before the fact can be active."""
    if requested not in {"candidate", "active"} or not policy.schema_fast_path_enabled:
        return
    calibration = item.calibration
    existing = calibration.get("schema_fast_path")
    info = dict(existing) if isinstance(existing, dict) else {}
    scope = item.scope if isinstance(item.scope, dict) else {}
    if not (calibration.get("schema_congruent") or info.get("schema_congruent")
            or scope.get("schema_congruent") or scope.get("schema_fast_path")):
        return
    minimum = max(1, int(policy.schema_fast_path_min_corroboration))
    report = corroborate(item.source_evidence_cids)
    count = int(report["independent_corroboration_count"])
    if count < minimum:
        item.status = "contested"
    info.update(
        schema_congruent=True, corroboration_count=count, min_corroboration=minimum,
        raw_source_count=len({cid for cid in item.source_evidence_cids if cid}),
        independent_corroboration_weight=report["independent_corroboration_weight"],
        rejected_corroboration_count=report["rejected_corroboration_count"],
        rejected_corroborators=report["rejected_corroborators"],
        reason="uncorroborated_but_congruent" if count < minimum else "corroborated_schema_fast_path",
    )
    item.calibration = {**calibration, "schema_fast_path": info}


def upsert_assertion_transition(
    incoming: Assertion,
    branch: str,
    *,
    holders: Sequence[Assertion],
    replay: AssertionReplay | None = None,
    sync_relations: Callable[[str, str, str, datetime | None, Sequence[str] | None], None],
    apply_reality_monitoring: Callable[[Assertion], None],
    policy: OperatingPolicy,
    corroborate: Callable[[list[str]], dict[str, Any]],
    invalidate_vector: Callable[[Assertion], None] | None = None,
    now: datetime | None = None,
    audit: bool = True,
    row_snapshot: Callable[[Assertion], dict[str, Any]] = Assertion.to_dict,
    union_sources: Callable[[Any, Any], list[Any]] | None = None,
) -> tuple[str, Assertion | None, list[tuple[str, str, dict[str, Any], int | None]]]:
    """Execute assertion conflict/reinforce/insert state transitions.

    Returns ``(result_id, inserted_assertion_or_none, emitted_audits)`` where
    each emitted audit is ``(op, target_id, diff, trust_tier)``.
    Existing ``holders`` are mutated in place (contest/supersede/reinforce).
    """
    requested_status = incoming.status
    incoming.status = "active" if incoming.status == "candidate" else incoming.status
    apply_reality_monitoring(incoming)
    _apply_schema_fast_path(incoming, requested_status, policy, corroborate)
    peers = (
        list(holders) if incoming.status in {"active", "contested"} else []
    )
    peer_ids = {item.id for item in peers}
    historical = (replay is not None and replay.corrected_id and replay.corrected_id not in peer_ids
                  and replay.corrected_id == incoming.calibration.get("replaces_assertion_id"))
    replacement_id = None if historical else assertion_replacement_id(
        incoming.calibration, peer_ids,
        replayed_calibration=next((item.calibration for item in peers if item.id == incoming.id), None),
    )
    same = [item for item in peers if assertions_same_value(item, incoming)]
    winner = max(same, key=lambda item: item.confidence, default=None)
    if replacement_id is not None:
        conflicts = [item for item in peers if item.id == replacement_id and not assertions_same_value(item, incoming)]
    elif winner is None:
        conflicts = [item for item in peers if assertions_conflict(item, incoming)]
    else:
        conflicts = []
    successor_id = winner.id if winner else incoming.id
    emitted_audits: list[tuple[str, str, dict[str, Any], int | None]] = []
    if conflicts:
        current = min(
            conflicts,
            key=lambda item: (revision_rank(item.trust_tier), -item.valid_from.timestamp()),
        )
        inc_vf = _to_utc_opt(incoming.valid_from) or datetime.min.replace(tzinfo=UTC)
        cur_vf = _to_utc_opt(current.valid_from) or datetime.min.replace(tzinfo=UTC)
        if revision_rank(incoming.trust_tier) < revision_rank(current.trust_tier):
            incoming.version = current.version + 1
            incoming.justification_id = new_id()
            op = "upsert_assertion.trust_supersede"
        elif revision_rank(incoming.trust_tier) > revision_rank(current.trust_tier):
            incoming.status = "superseded"
            incoming.superseded_by = current.id
            op = "upsert_assertion.trust_rejected"
        elif inc_vf > cur_vf:
            incoming.version = current.version + 1
            incoming.justification_id = new_id()
            op = "upsert_assertion.supersede"
        elif inc_vf == cur_vf:
            current.status = "contested"
            incoming.status = "contested"
            incoming.justification_id = current.justification_id or new_id()
            _rebalance_contested([current, incoming])
            op = "upsert_assertion.contest"
        else:
            incoming.status = "superseded"
            incoming.valid_to = current.valid_from
            op = "upsert_assertion.historical_superseded"
        if op in {"upsert_assertion.supersede", "upsert_assertion.trust_supersede"}:
            for loser in conflicts:
                loser.valid_to = (
                    incoming.valid_from
                    if inc_vf > (_to_utc_opt(loser.valid_from) or cur_vf)
                    else loser.valid_from + timedelta(microseconds=1)
                )
                loser.status = "superseded"
                loser.superseded_by = successor_id
                sync_relations(
                    loser.subject,
                    loser.predicate,
                    loser.object,
                    loser.valid_to,
                    loser.source_evidence_cids if loser.user_id is not None else None,
                )
        elif op == "upsert_assertion.historical_superseded":
            sync_relations(
                incoming.subject,
                incoming.predicate,
                incoming.object,
                incoming.valid_to,
                incoming.source_evidence_cids if incoming.user_id is not None else None,
            )
        if audit:
            emitted_audits.append(
                (
                    op,
                    incoming.id,
                    {
                        "conflict_with": current.id,
                        "source_evidence_cids": incoming.source_evidence_cids,
                    },
                    incoming.trust_tier,
                )
            )

    if (
        requested_status == "superseded"
        and incoming.valid_to is not None
        and not any(
            item.id != incoming.id and assertions_same_value(item, incoming)
            for item in holders
        )
    ):
        sync_relations(
            incoming.subject,
            incoming.predicate,
            incoming.object,
            incoming.valid_to,
            incoming.source_evidence_cids if incoming.user_id is not None else None,
        )

    stamp = utc_now() if now is None else now
    if replay and (stored := replay.existing) is not None:
        # A fork carries the parent's old counters. Its merge isn't a read.
        incoming.last_accessed = stored.last_accessed
        incoming.access_count = stored.access_count
        incoming.transaction_time = stored.transaction_time
        # Compare only after checking current sources, closures and conflicts.
        if not conflicts and winner is None and incoming == stored:
            return stored.id, None, []
        # An absorbed successor has a different ID on the other branch. The
        # final ID remap updates the link without creating a new version.
        if (stored.superseded_by and incoming.superseded_by
                and replace(incoming, superseded_by=stored.superseded_by) == stored):
            stamp = stored.transaction_time
    incoming.transaction_time = stamp

    if winner is not None and (replacement_id is None or incoming.status != "superseded"):
        # These updates replace fields. Freeze audit payloads only for real changes.
        before = copy.copy(winner)
        winner.access_policy = merge_access_policies(
            [winner.access_policy, incoming.access_policy],
            tenant_id=winner.tenant_id,
        )
        winner.sensitivity = max(winner.sensitivity, incoming.sensitivity)
        winner.confidence = max(winner.confidence, incoming.confidence)
        confirms = bool(set(incoming.source_evidence_cids) - set(winner.source_evidence_cids))
        # A newer, equally trusted restatement keeps the user's latest spelling.
        if (winner.object != incoming.object and incoming.trust_tier <= winner.trust_tier
                and (_to_utc_opt(incoming.valid_from) or datetime.min.replace(tzinfo=UTC))
                >= (_to_utc_opt(winner.valid_from) or datetime.min.replace(tzinfo=UTC))):
            winner.object = incoming.object
        if union_sources is not None:
            winner.source_evidence_cids = union_sources(
                winner.source_evidence_cids, incoming.source_evidence_cids
            )
        else:
            winner.source_evidence_cids = intern_cids(
                sorted(
                    set(winner.source_evidence_cids)
                    | set(incoming.source_evidence_cids)
                )
            )
        if invalidate_vector and (winner.object != before.object or vector_partition_for_item(
            sensitivity=winner.sensitivity, access_policy=winner.access_policy, status=winner.status,
        ) == "none"):
            invalidate_vector(winner)
        winner.trust_tier = more_trusted(winner.trust_tier, incoming.trust_tier)
        if replay is None or confirms:
            winner.last_accessed = utc_now() if now is None else now
        apply_reality_monitoring(winner)
        fast_path = winner.calibration.get("schema_fast_path")
        if (winner.status == "contested" and isinstance(fast_path, dict)
                and fast_path.get("reason") == "uncorroborated_but_congruent"):
            # Re-run the gate over the merged sources; it re-contests if support is still thin.
            winner.status = "active"
            _apply_schema_fast_path(winner, "active", policy, corroborate)
        inc_vf = _to_utc_opt(incoming.valid_from) or datetime.min.replace(tzinfo=UTC)
        if confirms:
            last = _to_utc_opt(parse_dt(winner.calibration.get("last_confirmed_at")))
            winner.calibration = {**winner.calibration,
                                  "last_confirmed_at": max(inc_vf, last or inc_vf).isoformat()}
        rivals = [item for item in peers if item.status == "contested" and item is not winner
                  and not assertions_same_value(item, winner) and assertions_conflict(item, winner)]
        # A later, independently sourced mention of one side settles a contest it is trusted to settle.
        if (rivals and confirms and incoming.status != "contested"
                and revision_rank(incoming.trust_tier) <= min(revision_rank(item.trust_tier) for item in rivals)
                and all(inc_vf > (_to_utc_opt(item.valid_from) or inc_vf) for item in rivals)):
            winner.status = "active"
            winner.calibration = {key: value for key, value in winner.calibration.items() if key != "hypothesis_prob"}
            for rival in rivals:
                rival.status, rival.superseded_by, rival.valid_to = "superseded", winner.id, incoming.valid_from
                sync_relations(
                    rival.subject,
                    rival.predicate,
                    rival.object,
                    rival.valid_to,
                    rival.source_evidence_cids if rival.user_id is not None else None,
                )
            if audit:
                emitted_audits.append((
                    "upsert_assertion.contest_resolved",
                    winner.id,
                    {"resolved_by": incoming.id, "superseded": [item.id for item in rivals],
                     "source_evidence_cids": incoming.source_evidence_cids},
                    incoming.trust_tier,
                ))
        if audit and (replay is None or winner != before or emitted_audits):
            emitted_audits.append(
                (
                    "upsert_assertion.noop_or_reinforce",
                    winner.id,
                    {
                        "before": row_snapshot(before),
                        "after": row_snapshot(winner),
                        "source_evidence_cids": winner.source_evidence_cids,
                    },
                    winner.trust_tier,
                )
            )
        return winner.id, None, emitted_audits

    if audit:
        emitted_audits.append(
            (
                "upsert_assertion",
                incoming.id,
                {
                    "statement": incoming.statement(),
                    "status": incoming.status,
                    "source_evidence_cids": incoming.source_evidence_cids,
                },
                incoming.trust_tier,
            )
        )
    return incoming.id, incoming, emitted_audits


def search_limits(filt: Mapping[str, Any], policy: OperatingPolicy) -> tuple[bool, int, int]:
    """Apply identical quarantine, trust (including the legacy alias) and sensitivity ceilings."""
    quarantine = bool(filt.get("include_quarantined", False))
    default = TrustTier.UNTRUSTED_EXTERNAL if quarantine else policy.max_trust_tier
    trust = int(filt.get("max_trust_tier", filt.get("min_trust_tier", default)))
    return quarantine, trust, effective_max_sensitivity(filt, policy.max_sensitivity)


@dataclass(frozen=True, slots=True)
class EvidenceReview:
    """Read only source columns required for a branch page, a preview or a copy check."""

    branch: str | None = None
    cid: str | None = None
    tombstones: bool = False

    @property
    def fields(self):
        if self.cid is not None:
            return ("branch", "user_id", "actor", "content", "content_pointer", "erased")
        preview = ("branch", "user_id", "actor", "content", "cid", "created_at", "trust_tier")
        if self.branch is None:
            return preview
        return (*preview, "tenant_id", "source_type", "sensitivity", "access_policy",
                "document_segment_id", "metadata", "retired_at")

    def select(self, tenant, *, postgres=False):
        columns = ", ".join(self.fields)
        if postgres:
            columns += ", metadata->>'_external_user_id' AS external_user_id"
        where, args = ["tenant_id = ?"], [tenant]
        if not self.tombstones:
            where.append("NOT erased")
        if self.branch is not None:
            where.append("branch = ?")
            args.append(self.branch)
        if self.cid is not None:
            where.append("cid = ?")
            args.append(bytes.fromhex(self.cid.removeprefix("cidv1:")) if postgres else self.cid)
        sql = f"SELECT {columns} FROM evidence WHERE " + " AND ".join(where)
        return (sql.replace("?", "%s") if postgres else sql + " ORDER BY rowid"), args


class _EngineCommonMixin:
    """Shared retrieval, calibration, reality-monitoring, and convenience methods."""

    _rrf_annotate_channel_scores: bool = False
    _passage_epoch: int = 0

    def graph_ppr(
        self, seeds: list[str], k: int, as_of: datetime | None = None,
        tenant_id: str | None = None, branch: str | None = None, use_cache: bool = False,
        filt: dict[str, Any] | None = None,
    ) -> list[Hit]:
        """Resolve scope once, before cache access, adapter dispatch or traversal."""
        context = graph_scope(tenant_id, branch, filt)
        if not seeds or k <= 0 or not context:
            return []
        tenant, branch = context.get("tenant_id"), context["branch"]
        if isinstance(self, _GraphCacheMixin):
            if not tenant:
                return []
            if use_cache and self.adapters.graph_retriever is None:
                cached = self._read_graph_ppr_cache(tenant, branch, {s.lower() for s in seeds}, k, as_of, context)
                if cached is not None:
                    return self._mark_retrieved_text_as_data(cached)
        return self._compute_graph_ppr(seeds, k, as_of=as_of, tenant_id=tenant, branch=branch, filt=context)

    def _bounded_graph(self, seeds, k, limit, context):
        """Use the same authorized graph for ranking and the hop limit when possible."""
        if not seeds or not context.get("tenant_id"):
            return []
        if self.adapters.graph_retriever is not None:
            return None
        return self._compute_graph_ppr(seeds, k, as_of=None, tenant_id=context["tenant_id"],
                                      branch=context["branch"], filt=context, limit=limit)

    def add_justification(self, justification: Justification) -> str:
        return self._store_belief_link(justification, "justification", {
            "assertion_id": justification.assertion_id,
            "evidence_cids": justification.evidence_cids,
            "dependencies": justification.dependency_ids,
        })

    def add_contradiction(self, contradiction: Contradiction) -> str:
        return self._store_belief_link(contradiction, "contradiction", {"a": contradiction.a, "b": contradiction.b})

    def mental_model_source_rows(
        self, tenant_id: str, changes: list[tuple[str, str, str]]
    ) -> list[dict[str, Any]]:
        """Refresh changed sources in bounded pages. Preserve request order, gaps and duplicates."""
        result, duplicates = [], []
        groups = defaultdict(dict)
        for change in changes:
            collection, branch, key = change
            entry = {"key": tuple(change), "record": None}
            result.append(entry)
            original = groups[collection, branch].setdefault(key, entry)
            if original is not entry:
                duplicates.append((entry, original))
        with getattr(self, "_lock", None) or nullcontext():
            for (collection, branch), pending in groups.items():
                field = "cid" if collection == "evidence" else "id"
                for page in batched(pending, 256):
                    for row in self.knowledge_source_batch(
                        tenant_id, branch, collection=collection, ids=list(page), limit=len(page),
                    ):
                        if not row.get("erased"):
                            pending[row[field]]["record"] = row
        for entry, original in duplicates:
            entry["record"] = copy.deepcopy(original["record"])
        return result

    def _lexical_adapter_hits(
        self, query: str, k: int, filt: dict[str, Any], tenant_id: str, branch: str,
    ) -> list[Hit]:
        scope = {"tenant_id": tenant_id, "branch": branch, "k": k}
        hits = self.adapters.lexical_retriever.search(query, filt=filt, **scope)
        hits = validate_adapter_hit_scope(hits, adapter_name="lexical", **scope)
        return self._mark_retrieved_text_as_data(filter_derived_adapter_hits(self, hits, filt))

    def _rank_passages(self, query: str, k: int, load: Callable[[], Sequence[Hit]]) -> list[Hit]:
        from mnemosyne.passages import rank_passages

        return self._mark_retrieved_text_as_data(rank_passages(self, query, load, k))

    @property
    def _passage_graph(self):
        """The graph shares the lifetime of its source index and is built only on demand."""
        index = getattr(self, "_passage_bm25_index", None)
        return index.passage_graph if index is not None else None

    def _resolve_vectors(self, hits, filt):
        """Return vectors and their origin without annotating shared candidate rows."""
        vectors = self._stored_vectors(hits, filt) if self.adapters.reuse_stored_embeddings else [None] * len(hits)
        stored = [True if vector is not None else None for vector in vectors]

        def missing():
            for i, hit in enumerate(hits):
                if vectors[i] is None and (partition := hit_embedding_partition(hit)) != VECTOR_PARTITION_NONE:
                    stored[i] = False
                    yield i, hit.text, partition

        if self.adapters.embed_missing_on_read:
            fill_embeddings(self.adapters.embedding, vectors, missing())
        return vectors, stored

    def _embeddings_for_hits(self, hits: Sequence[Hit], filt: dict[str, Any] | None = None):
        vectors, stored = self._resolve_vectors(hits, filt)
        for hit, used in zip(hits, stored, strict=True):
            if used is not None:
                hit.metadata["stored_embedding_used"] = used
        return vectors

    def _mmr(self, query: str, hits: list[Hit], k: int, filt: dict[str, Any] | None = None) -> list[Hit]:
        if not hits or k <= 0:
            return []
        query_vec = embed_query(self.adapters.embedding, query) if mmr_uses_query() else []
        return mmr_from_vectors(hits, k, query_vec, self._embeddings_for_hits(hits, filt), self.policy.mmr_lambda)

    def _purge_erased_embedding_cache(self: Any) -> None:
        purge = getattr(self.adapters.embedding, "purge_cache", None)
        if purge is not None:
            try:
                purge()
            except Exception:  # Cache cleanup cannot undo durable erasure.
                logger.warning(
                    "embedding cache purge failed after source erasure", exc_info=True
                )

    def __enter__(self: Any) -> Any:
        return self

    def __exit__(self: Any, *_exc_info: object) -> None:
        self.close()

    def evidence_turn_scopes(
        self: Any, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> dict[str, tuple[str | None, str, str | None, str, str]]:
        """Private fields for comparing captured turns, without loading text or embeddings."""
        return self._evidence_column(tenant_id, cids, branch, "turn")

    def evidence_turn_scope(
        self, tenant_id: str, cid: str, branch: str = "main"
    ) -> tuple[str | None, str, str | None, str, str] | None:
        return self.evidence_turn_scopes(tenant_id, [cid], branch).get(cid)

    def evidence_metadata_many(
        self: Any, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> dict[str, dict[str, Any]]:
        return self._evidence_column(tenant_id, cids, branch, "metadata")

    def evidence_created_at_many(
        self: Any, tenant_id: str, cids: Sequence[str], branch: str = "main"
    ) -> dict[str, datetime]:
        """Only live evidence can date a search hit. Other projections include retired rows."""
        return self._evidence_column(tenant_id, cids, branch, "created_at")

    def evidence_created_at(
        self: Any, tenant_id: str, cid: str, branch: str = "main"
    ) -> datetime | None:
        """Read a live source's date without taking an access-policy snapshot via get_evidence."""
        return self.evidence_created_at_many(tenant_id, [cid], branch).get(cid)

    def _graph_adapter_hits(self, seeds, k, moment, context):
        scope = dict(tenant_id=context["tenant_id"], branch=context["branch"], k=k)
        raw = self.adapters.graph_retriever.search(seeds, as_of=moment, filt=dict(context), **scope)
        candidates = []
        for hit in validate_adapter_hit_scope(raw, adapter_name="graph", **scope):
            if hit.kind != "relation" or not isinstance(hit.metadata, dict):
                continue
            cids = hit.metadata.get("source_evidence_cids", hit.provenance)
            if isinstance(cids, str):
                cids = [cids]
            if not cids or not valid_citations(cids) or not valid_citations(hit.provenance):
                continue
            if hit.provenance and set(hit.provenance) != set(cids):
                continue
            candidates.append((hit, tuple(cids)))
        if not candidates:
            return []

        # Adapter ids need not be unique. A different result may never supply
        # permission for this one, even if it shares an id.
        checked = self._graph_adapter_security(dict.fromkeys(ids for _, ids in candidates), context)
        visible = []
        for hit, ids in candidates:
            security = checked.get(ids)
            if security is None:
                continue
            item = copy.deepcopy(hit)
            item.trust_tier = int(security["trust_tier"])
            item.sensitivity = int(security["sensitivity"])
            item.provenance = list(ids)
            item.metadata.update({key: copy.deepcopy(value) for key, value in security.items()
                                  if key not in {"trust_tier", "sensitivity"}})
            item.metadata["source_evidence_cids"] = list(ids)
            visible.append(item)
        return self._mark_retrieved_text_as_data(visible)

    def retrieve(
        self: Any,
        query: str,
        tenant_id: str,
        branch: str = "main",
        deep: bool = False,
        filt: dict[str, Any] | None = None,
        *,
        record_access: bool = True,
    ) -> RetrievalResult:
        result = run_retrieval_pipeline(
            self,
            query=query,
            tenant_id=tenant_id,
            branch=branch,
            deep=deep,
            filt=filt,
            policy=self.policy,
            record_access=record_access,
        )
        channels = result.explain.setdefault("channels", {})
        for name in MEMORY_CHANNELS:
            count = sum(
                1
                for hit in result.hits
                if hit.channel == name or name in str(hit.channel).split("+")
            )
            if count:
                channels[name] = count
        if (
            query_mode_from_filter(filt) != GLOBAL_SENSEMAKING_MODE
            and isinstance(filt, dict)
            and filt.get("assembly") == "marginal_gain"
        ):
            selected, used = marginal_gain_cutoff(
                result.hits,
                token_budget=int(self.policy.token_budget),
            )
            result.hits = selected
            result.used_tokens = used
            result.explain["assembly"] = {
                "mode": "marginal_gain",
                "selected": len(selected),
                "used_tokens": used,
            }
        if result.uncertainty_note is None:
            result.uncertainty_note = currency_staleness_note(
                query,
                result.hits,
                instant=read_instant(filt),
                stale_after_days=self.policy.currency_stale_after_days,
            )
        access_note = owner_scope_read_note(filt)
        if access_note:
            result.explain["access_note"] = access_note
        return result

    def retrieve_with_route(
        self: Any,
        query: str,
        tenant_id: str,
        branch: str = "main",
        filt: dict[str, Any] | None = None,
        *,
        ctx: dict[str, Any] | None = None,
        record_access: bool = True,
    ) -> RetrievalResult:
        """Route then retrieve — replaces a hardcoded ``deep`` bool (§30.4 / #29)."""
        route_ctx: dict[str, Any] = {}
        if isinstance(filt, dict):
            route_ctx.update(filt)
        if isinstance(ctx, dict):
            route_ctx.update(ctx)
        plan = route(query, route_ctx)
        result = self.retrieve(
            query=query,
            tenant_id=tenant_id,
            branch=branch,
            deep=(plan.mode == "deep"),
            filt=filt,
            record_access=record_access,
        )
        result.explain["route"] = plan.to_dict()
        return result

    def deep_search(
        self: Any,
        query: str,
        tenant_id: str,
        branch: str = "main",
        filt: dict[str, Any] | None = None,
    ) -> RetrievalResult:
        return self.retrieve(
            query=query, tenant_id=tenant_id, branch=branch, deep=True, filt=filt
        )

    def explain(self: Any, query: str, tenant_id: str, branch: str = "main") -> dict[str, Any]:
        return self.retrieve(query=query, tenant_id=tenant_id, branch=branch, deep=True).to_dict()

    def correct(
        self: Any,
        tenant_id: str,
        user_id: str,
        subject: str,
        predicate: str,
        object_value: str,
        correction_text: str,
        branch: str = "main",
        confidence: float = 0.95,
    ) -> str:
        cid = self.append_evidence(
            Evidence(
                tenant_id=tenant_id,
                user_id=user_id,
                actor="user",
                source_type="correction",
                content=correction_text,
                trust_tier=0,
                access_policy={"tenant": tenant_id},
            ),
            branch=branch,
        )
        return self.upsert_assertion(
            Assertion(
                tenant_id=tenant_id,
                user_id=user_id,
                subject=subject,
                predicate=predicate,
                object=object_value,
                confidence=confidence,
                source_evidence_cids=[cid],
                status="active",
                trust_tier=0,
                access_policy={"tenant": tenant_id},
            ),
            branch=branch,
        )

    def get_evidence_for_read(
        self,
        tenant_id: str,
        cid: str,
        branch: str = "main",
        *,
        access_context: Mapping[str, Any] | None = None,
    ) -> Evidence | None:
        with self._lock:
            return read_evidence_for_context(
                self, tenant_id, cid, branch, access_context=access_context
            )

    def touch_working(
        self: Any, tenant_id: str, session_id: str, item_id: str, *,
        accessed_at: datetime | None = None, touched_at: datetime | None = None,
        salience: float | None = None, salience_delta: float | None = None, extend_ttl_seconds: float = 0.0,
    ) -> WorkingMemoryItem | None:
        """Rehearse a live working item. A keep-alive may renew it exactly at its deadline."""
        at = accessed_at if accessed_at is not None else touched_at
        clock = utc_now() if at is None else working_datetime(at, "accessed_at")
        return self._touch_working(tenant_id, session_id, item_id, clock, salience, salience_delta, extend_ttl_seconds)

    def put_working(
        self, item: WorkingMemoryItem, *, max_working_items_per_session: int | None = None,
    ) -> str:
        """Insert one active item without replacing singleton kinds."""
        return self._save_working(item, max_working_items_per_session, replacing=False)

    def replace_working(
        self, item: WorkingMemoryItem, *, supersedes_item_id: str | None = None,
        singleton_kind: bool = False, max_working_items_per_session: int | None = None,
        _reader: WorkingReader | None = None,
    ) -> str:
        """Atomically supersede an item or a singleton kind and insert its replacement."""
        return self._save_working(
            item, max_working_items_per_session, replacing=True,
            supersedes_item_id=supersedes_item_id, singleton_kind=singleton_kind, reader=_reader,
        )

    def _save_working(
        self: Any, item: WorkingMemoryItem, capacity: int | None, *, replacing: bool,
        supersedes_item_id: str | None = None, singleton_kind: bool = False, reader: WorkingReader | None = None,
    ) -> str:
        if not isinstance(item, WorkingMemoryItem):
            raise TypeError("item must be a WorkingMemoryItem")
        # Revalidate mutable input and detach its containers exactly once.
        owned = WorkingMemoryItem(**working_values(item))
        if owned.status != "active":
            op = "replace_working" if replacing else "put_working"
            raise ValueError(f"{op} accepts only active working items")
        if supersedes_item_id == owned.item_id:
            raise ValueError("item cannot supersede itself")
        if replacing and supersedes_item_id is None and not (
            singleton_kind or owned.kind in {"active_goal", "current_plan"}
        ):
            raise ValueError("supersedes_item_id is required when singleton_kind is not enabled")

        if capacity is None:
            capacity = getattr(self.policy, "max_working_items_per_session", None)
        superseded = self._write_working(
            owned, capacity, replacing=replacing, supersedes_item_id=supersedes_item_id, reader=reader,
        )
        # Publish the effective permissions only after the transaction commits.
        item.trust_tier = owned.trust_tier
        item.capability_tags = owned.capability_tags.copy()
        item.sensitivity = owned.sensitivity
        item.access_policy = copy.deepcopy(owned.access_policy)
        if superseded:
            item.metadata = {**item.metadata, "supersedes": superseded.copy()}
        return owned.item_id

    def _combine_exports(
        self, tenants: list[dict[str, Any]], branches: list[dict[str, Any]],
        merge_log: list[dict[str, Any]], *, local_order: bool = False,
        optional: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Flatten the archive's explicit collections, keeping backend field order.

        A tenant may have additional private data. Never promote it into the
        top-level export by enumerating the tenant's keys.
        """
        def rows(name: str) -> list[Any]:
            if name in optional or name in ("observations", "knowledge_pages"):
                return [row for tenant in tenants for row in tenant.get(name, ())]
            return [row for tenant in tenants for row in tenant[name]]

        projections = {name: rows(name) for name in ("observations", "knowledge_pages")}
        return {
            "policy": self.policy.to_dict(),
            "branches": branches,
            **{name: rows(name) for name in (
                "evidence", "assertions", "relations", "preferences", "justifications",
                "contradictions", "calibrations", "entities", "mental_models", "documents",
            )},
            **({} if local_order else projections),
            "audit_log": rows("audit_log"),
            "deletion_log": rows("deletion_log"),
            "merge_log": merge_log,
            "tenants": tenants,
            "working_memory": rows("working_memory"),
            **(projections if local_order else {}),
        }

    def list_raptor_summaries(self, tenant_id: str, branch: str = "main") -> list[Evidence]:
        """Return detached, live RAPTOR summaries in a stable order."""
        rows = self._source_evidence(tenant_id, branch, "consolidation-summary")
        return sorted((row for row in rows if row.retired_at is None and is_raptor_summary_item(row)),
                      key=lambda row: row.cid or "")

    def assertions_citing(self, tenant_id: str, cids: Sequence[str], branch: str = "main") -> list[Assertion]:
        """Return live and superseded assertions citing these sources, as detached copies."""
        return self._citing(tenant_id, cids, branch, listing=False)

    def _visible_memories(self, tenant_id, context):
        # Apply exactly the export rules, including expiry and transitive source
        # checks, without materializing the tenant's vectors, documents and audits.
        rows = self._review_evidence(tenant_id, EvidenceReview(branch=context["branch"]))
        for chunk in batched(rows, 128):
            yield from self._filter_export({"tenant_id": tenant_id, "evidence": chunk}, context)["evidence"]

    def export_tenant_filtered(
        self: Any, tenant_id: str, access_context: dict[str, Any], ids: set[str] | None = None
    ) -> dict[str, Any]:
        exported = self.export_tenant(tenant_id) if ids is None else self.export_tenant(tenant_id, ids)
        return self._filter_export(exported, {**(access_context or {}), "tenant_id": tenant_id})

    def _filter_export(self, exported, context):
        return filter_export_for_context(
            exported, context, policy_max_sensitivity=self.policy.max_sensitivity,
            evidence_gate=lambda row: derived_evidence_readable(
                self, row, tenant_id=context["tenant_id"], branch=str(row.get("branch") or "main"),
                filt=context, policy=self.policy,
            ),
        )

    def to_json(self: Any) -> str:
        return json.dumps(self.export_all(), indent=2, sort_keys=True)

    def assemble_system_prompt(
        self: Any, *, tenant_id: str, hits: Any, sink: str = "system_prompt"
    ) -> str:
        """§31 RAIL-6 serve-time sink guard: ``untrusted_to_system_prompt`` forbidden."""
        return assemble_guarded_system_prompt(
            hits or [], sink=str(sink).strip().lower()
        )

    def _rrf(
        self: Any,
        ranked_lists: list[list[Hit]],
        k: int,
        *,
        channel_weights: Mapping[str, float] | None = None,
    ) -> list[Hit]:
        return rrf_fuse(
            ranked_lists,
            k,
            rrf_k=self.policy.rrf_k,
            annotate_channel_scores=getattr(self, "_rrf_annotate_channel_scores", True),
            channel_weights=channel_weights,
        )

    def set_isotonic_calibrator(
        self,
        tenant_id: str,
        calibrator: IsotonicCalibrator,
        *,
        memory_type: str = "fact",
    ) -> None:
        if not isinstance(calibrator, IsotonicCalibrator):
            raise TypeError("calibrator must be an IsotonicCalibrator")
        store = getattr(self, "_isotonic_calibrators", None)
        if store is None:
            store = {}
            setattr(self, "_isotonic_calibrators", store)
        store[(str(tenant_id), str(memory_type or "fact"))] = calibrator

    def _isotonic_for(
        self, tenant_id: str, memory_type: str = "fact"
    ) -> IsotonicCalibrator | None:
        store = getattr(self, "_isotonic_calibrators", None)
        if not isinstance(store, Mapping):
            return None
        return store.get((str(tenant_id), str(memory_type or "fact")))

    @staticmethod
    def _calibration_explain(
        calibration: CalibrationSet | None, threshold: float
    ) -> dict[str, Any]:
        if calibration is None:
            return {
                "source": "policy",
                "memory_type": "fact",
                "threshold": threshold,
                "nonconformity": "per_example",
            }
        return {
            "source": "conformal",
            "memory_type": calibration.memory_type,
            "threshold": threshold,
            "target_coverage": calibration.target_coverage,
            "scores": len(calibration.scores),
            "nonconformity": "per_example",
        }

    @staticmethod
    def _mark_retrieved_text_as_data(hits: list[Hit]) -> list[Hit]:
        for hit in hits:
            hit.metadata = {
                **hit.metadata,
                "retrieved_text": sanitize_retrieved_text(hit.text, hit.trust_tier),
            }
        return hits

    @staticmethod
    def _u_curve_order(hits: list[Hit]) -> list[Hit]:
        return u_curve_order(hits)

    @staticmethod
    def _fit_budget(hits: list[Hit], budget: int) -> tuple[list[Hit], int]:
        return fit_budget(hits, budget)

    @staticmethod
    def _confidence(
        query: str, hits: list[Hit], *, support_score: float | None = None
    ) -> float:
        if not hits:
            return 0.0
        # Use the two largest finite scores, even when a policy has reordered hits.
        best = hits[0]
        top_raw = runner_up = 0.0
        for hit in hits:
            score = hit.score
            if score > runner_up and math.isfinite(score):
                if score > top_raw:
                    runner_up, top_raw, best = top_raw, score, hit
                else:
                    runner_up = score
        scale = max(top_raw, 0.01)
        offset = 0.01 / scale
        weighted = 0.0
        total = 0.0
        for rank, hit in enumerate(hits, start=1):
            score = hit.score if 0 < hit.score <= top_raw else 0.0
            relevance = score / scale
            trust = trust_weight(hit.trust_tier)
            explicit = hit.metadata.get("confidence")
            channel = hit.channel
            channel_count = (len({p for p in channel.split("+") if p and p != "candidate"})
                             if "+" in channel else int(bool(channel) and channel != "candidate"))
            channel_support = min(channel_count / 3.0, 1.0)
            provenance_support = min(len(hit.provenance) / 3.0, 1.0)
            quality = (
                0.03
                + 0.25 * relevance
                + 0.35 * trust
                + 0.10 * channel_support
                + 0.27 * provenance_support
            )
            if explicit is not None:
                quality = 0.55 * _bounded_float(explicit, default=0.0) + 0.45 * quality
            quality *= 0.55 + 0.45 * trust
            rank_weight = (relevance + offset) / rank
            weighted += max(0.0, min(1.0, quality)) * rank_weight
            total += rank_weight
        confidence = weighted / max(total, 0.01)
        if len(hits) > 1:
            margin = (top_raw - runner_up) / scale
            confidence *= 0.90 + 0.10 * max(0.0, min(1.0, margin))
        support = min(len(hits) / 3.0, 1.0)
        confidence *= 0.85 + 0.15 * support
        evidence_quality = max(0.0, min(1.0, confidence))
        if support_score is not None and not math.isfinite(support_score):
            return 0.0
        query_support_score = (
            support_score
            if support_score is not None
            else query_support(query, hits)["score"]
        )
        query_support_score = _bounded_float(query_support_score, default=0.0)
        trusted_lexical = (
            len(hits) in (2, 3)
            and all(h.trust_tier == 0 for h in hits)
            and any(h.metadata.get("score_scale") in ("bm25", "reciprocal_rank") or "bm25" in h.channel for h in hits)
        )
        if query_support_score < QUERY_SUPPORT_THRESHOLD or len(hits) >= 4 or trusted_lexical:
            # Unbounded BM25 hits stay on the same scale on both sides of 1.
            if top_raw > 1.0 or best.metadata.get("score_scale") == "bm25":
                top_strength = min(1.0, math.log1p(top_raw) / math.log1p(12.0))
            else:
                top_strength = max(0.25, top_raw)
            base_conf = calibrate_retrieval_decision_confidence(
                evidence_quality, query_support_score, support_threshold=QUERY_SUPPORT_THRESHOLD,
                top_score_strength=top_strength,
            )
        else:
            base_conf = evidence_quality
        return calibrate_neural_margin_confidence(hits, base_confidence=base_conf)[0]

    @staticmethod
    def _prediction_set_size(hits: list[Hit], threshold: float) -> int:
        """Per-example conformal set size (I8 / §7 #12) — not packet-relative."""
        return conformal_prediction_set_size_for_hits(hits, threshold=threshold)

    @staticmethod
    def _merge_schema_fast_path_reports(
        first: dict[str, Any], second: dict[str, Any]
    ) -> dict[str, Any]:
        boosted = sorted(
            set(first.get("boosted_hit_ids") or [])
            | set(second.get("boosted_hit_ids") or [])
        )
        reasons: dict[str, Any] = {}
        if isinstance(first.get("reasons"), dict):
            reasons.update(first["reasons"])
        if isinstance(second.get("reasons"), dict):
            reasons.update(second["reasons"])
        return {
            "applied": bool(first.get("applied")) or bool(second.get("applied")),
            "boost": second.get("boost", first.get("boost")),
            "boosted_hit_ids": boosted,
            "reasons": reasons,
            "passes": [first, second],
        }

    @staticmethod
    def _normalise_reality_class(value: object) -> str | None:
        return normalise_reality_class(value)

    @classmethod
    def _projection_reality_monitoring_from_calibration(
        cls, calibration: dict[str, Any]
    ) -> dict[str, Any]:
        monitoring = (
            calibration.get("reality_monitoring")
            if isinstance(calibration, dict)
            else None
        )
        if isinstance(monitoring, dict):
            normalized = (
                cls._normalise_reality_class(monitoring.get("reality_class"))
                or "unknown"
            )
            return {**monitoring, "reality_class": normalized}
        normalized = cls._normalise_reality_class(
            monitoring
        ) or cls._normalise_reality_class(
            calibration.get("reality_class") if isinstance(calibration, dict) else None
        )
        return {
            "source": "legacy_or_unclassified_projection",
            "applied": False,
            "reality_class": normalized or "unknown",
        }

    @classmethod
    def _classify_evidence_reality(cls, ev: Evidence) -> str:
        return classify_evidence_reality(ev)

    def cancel_intention(
        self, tenant_id: str, intention_id: str, *, cancelled_by: str, session_id: str,
        expected_revision: str | None = None, idempotency_key: str | None = None,
        _authenticated_owner: str | None = None,
    ) -> Intention | None:
        """Cancel once. The authenticated tool also needs the row from this transition."""
        result = self._change_intention(tenant_id, intention_id, IntentionChange(
            operation="cancel", actor=cancelled_by, session_id=session_id, owner=_authenticated_owner,
            expected_revision=expected_revision, idempotency_key=idempotency_key,
        ))
        return result if _authenticated_owner is not None else None

    def update_intention(
        self, tenant_id: str, intention_id: str, *, user_id: str, agent_id: str, session_id: str,
        due_at: datetime | None = None, action: dict[str, Any] | None = None,
        recurrence_policy: dict[str, Any] | None = None,
        expected_revision: str | None = None, idempotency_key: str | None = None,
    ) -> Intention:
        return self._change_intention(tenant_id, intention_id, IntentionChange(
            operation="update", actor=user_id, agent_id=agent_id, session_id=session_id,
            due_at=due_at, action=action, recurrence_policy=recurrence_policy,
            expected_revision=expected_revision, idempotency_key=idempotency_key,
        ))

    def update_evidence_metadata(
        self, tenant_id: str, cid: str, metadata_patch: dict[str, Any], branch: str = "main",
        *, actor: str = "consolidation", source: str = "metadata_update",
    ) -> bool:
        """Merge metadata and audit the change in the same source transaction."""
        with self._source_operation(tenant_id, branch):
            if "access_policy" in metadata_patch:
                raise ValueError("metadata_patch.access_policy cannot shadow evidence.access_policy")
            return self._update_source_metadata(tenant_id, cid, metadata_patch, branch, actor, source)

    def forget(
        self,
        tenant_id: str,
        cid: str,
        branch: str = "main",
        requested_by: str = "user",
        erasure_mode: ErasureMode | str = ErasureMode.TOMBSTONE_RECOMPUTE,
        *, owner_id: str | None = None,
    ) -> dict[str, Any]:
        """Erase a source and dependent state atomically, optionally restricted to its owner."""
        with self.source_transaction(tenant_id, branch), self._source_operation(tenant_id, branch):
            result = self._forget(tenant_id, cid, branch, requested_by, erasure_mode, owner_id=owner_id)
            if result.get("erased"):
                if branch == "main":
                    from mnemosyne.experience.runtime import LearningRuntime
                    LearningRuntime(self).erase(tenant_id, result["cid"])
                self._finish_erasure(tenant_id)
            return result

    def _forget_miss(self, tenant_id, cid, mode, *, absent):
        # A previous writer may have already deleted this source without being
        # able to notify this process. Revoke snapshots even on a retry.
        if absent:
            self._revoke_snapshots(tenant_id)
        return {"erased": False, "reason": "evidence_not_found", "cid": cid, "erasure_mode": mode.value}

    def _revoke_snapshots(self, tenant_id):
        from mnemosyne.mental_model_sources import purge_source_snapshot_caches
        self._after_source_commit(lambda: purge_source_snapshot_caches(self, tenant_id))

    def _finish_erasure(self, tenant_id):
        self._after_source_commit(self._purge_erased_embedding_cache)
        self._revoke_snapshots(tenant_id)

    def append_evidence(self, ev: Evidence, branch: str = "main", *, fresh_capture: bool = False, _with_status=False):
        """Return the CID as usual. Capture also needs the insertion result from inside the write lock."""
        result = self._admit_evidence(ev, branch, fresh_capture)
        return result if _with_status else result[0]

    @staticmethod
    def _append_diff(ev: Evidence, branch: str, *, erased=False):
        return {"source_type": ev.source_type, "source_identity": None if erased else ev.source_identity, "branch": branch}

    def _generation_window(self, rows, grounded, incoming):
        """Check citations in the writer's transaction. Limit pending summaries to one page."""
        if incoming and grounded(incoming).issuperset(incoming):
            return None
        events = size = ticks = 0
        pending = []

        def charge_unverified():
            nonlocal events, size
            live = grounded({cid for refs, _ in pending for cid in refs})
            for refs, n in pending:
                if not live.issuperset(refs):
                    events += 1
                    size += n
            pending.clear()

        for actor, kind, tier, metadata, byte_count in rows():
            if classify_source(actor, kind, tier, metadata) not in {"self_generated", "simulated"}:
                ticks += 1
                if ticks >= self.policy.self_generation_budget_window_ticks:
                    break
            elif kind == "consolidation-summary" and (refs := summary_sources(kind, metadata)):
                pending.append((refs, byte_count))
                if len(pending) == 128:
                    charge_unverified()
            else:
                events += 1
                size += byte_count
        if pending:
            charge_unverified()
        return events, size

    def _generation_budget(self, ev: Evidence, branch: str, reality_class: str, *storage, tenant_id=None):
        if reality_class not in {"self_generated", "simulated"}:
            return None
        usage = self._self_generation_budget_usage(
            *storage, tenant_id=tenant_id or ev.tenant_id, branch=branch,
            incoming=summary_sources(ev.source_type, ev.metadata),
        )
        if usage is None:
            return None
        events, size = usage
        return self_generation_budget_report(
            current_events=events, current_bytes=size, incoming_bytes=len(ev.content.encode("utf-8")),
            max_events=self.policy.self_generation_budget_max_events,
            window_ticks=self.policy.self_generation_budget_window_ticks,
        )

    @staticmethod
    def _deferred_generation_diff(
        ev: Evidence, branch: str, reality_class: str, report: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "branch": branch, "source_type": ev.source_type, "source_identity": ev.source_identity,
            "reality_class": reality_class, "self_generation_budget": report, "stored": False,
            "reversible_pointer_preserved": bool(ev.content_pointer),
        }

    def _record_generation_budget(
        self: Any, metadata: dict[str, Any], report: dict[str, Any], ev: Evidence, cid: str,
    ) -> None:
        metadata["self_generation_budget"] = report
        metadata["self_generation_lifecycle"] = {
            "status": "budgeted_low_groundedness",
            "demotable": True,
            "gc_after_idle_ticks": self.policy.self_generation_gc_after_idle_ticks,
            "pointer_preserved": bool(ev.content_pointer or cid),
            "critical_path_allowed": False,
        }

    def _stored_evidence(
        self, ev: Evidence, cid: str, branch: str, access_policy: dict[str, Any],
        reality_class: str, budget_report: dict[str, Any] | None,
    ) -> Evidence:
        stored = clone_record(ev, access_policy=access_policy)
        stored.cid, stored.branch = cid, branch
        partition = vector_partition_for_item(sensitivity=int(stored.sensitivity), access_policy=access_policy)
        if stored.embedding and partition == VECTOR_PARTITION_NONE:
            stored.embedding = None
        if type(stored.metadata) is not dict:
            stored.metadata = dict(stored.metadata)
        stored.metadata.setdefault("reality_class", reality_class)
        stored.metadata["embedding_partition"] = partition
        if budget_report is not None:
            self._record_generation_budget(stored.metadata, budget_report, ev, cid)
        return stored

    @staticmethod
    def _aggregate_reality_classes(classes: list[str]) -> str:
        normalized = [item for item in classes if item]
        if not normalized:
            return "unknown"
        if all(item == "grounded" for item in normalized):
            return "grounded"
        if "self_generated" in normalized:
            return "self_generated"
        if "simulated" in normalized:
            return "simulated"
        if "externally_suggested" in normalized:
            return "externally_suggested"
        return "unknown"

    @staticmethod
    def _shadow_reality_monitor_tag(
        monitor: RealityMonitor, hit: Hit
    ) -> dict[str, Any]:
        metadata = hit.metadata if isinstance(hit.metadata, dict) else {}
        tag = monitor.tag(
            source_type=str(metadata.get("source_type") or hit.kind),
            actor=str(metadata.get("actor") or ""),
            trust_tier=int(hit.trust_tier),
            metadata={"reality_class": metadata.get("reality_class")},
            provenance_count=len(hit.provenance),
        )
        explicit_class = (
            str(metadata.get("reality_class") or "").strip().lower().replace("-", "_")
        )
        source_type = str(metadata.get("source_type") or hit.kind).strip().lower()
        preserve_simulated = explicit_class in {"simulated", "simulation"} and (
            hit.kind == "assertion"
            or any(
                marker in source_type
                for marker in ("simulation", "synthetic", "generated", "hypothesis")
            )
        )
        reality_class = "simulated" if preserve_simulated else tag.reality_class
        return {
            "reality_class": reality_class,
            "confidence": tag.confidence,
            "calibrated": tag.calibrated,
            "signals": tag.signals,
        }

    @staticmethod
    def _hit_source_evidence_cids(hit: Hit) -> list[str]:
        raw = hit.metadata.get("source_evidence_cids")
        if isinstance(raw, list | tuple):
            if type(raw) is CidList:
                return _normalized_sources(raw)
            return [str(cid) for cid in raw if str(cid)]
        if isinstance(raw, str) and raw:
            return [raw]
        if type(hit.provenance) is CidList:
            return _normalized_sources(hit.provenance)
        return [str(cid) for cid in hit.provenance if str(cid)]

    def _independent_corroboration_report_from_evidence(
        self: Any, rows: Sequence[Evidence], *, missing_cids: Sequence[str] = ()
    ) -> dict[str, Any]:
        return independent_corroboration_report_from_evidence(
            rows, missing_cids=missing_cids
        )

    def _standing_cids(self, hit: Hit) -> list[str]:
        cids = self._hit_source_evidence_cids(hit)
        if hit.kind != "evidence" or not hit.id or len(cids) == 1 and cids[0] == hit.id:
            return cids
        return sorted({*cids, hit.id})

    def _standing_sources(self, hits):
        """Batch live SQL checks by scope for this pass. Ranking and the decision read independently."""
        groups = defaultdict(list)
        for hit in hits:
            groups[hit.tenant_id, hit.branch].append(self._standing_cids(hit))
        batches = {
            scope: zip(cids, self._standing_reports(*scope, cids), strict=True)
            for scope, cids in groups.items()
        }
        for hit in hits:
            yield next(batches[hit.tenant_id, hit.branch])

    def _standing_signals_for_hit(
        self: Any, hit: Hit, reality_class: str, sources=None,
    ) -> dict[str, Any]:
        source_cids, corroboration = sources if sources is not None else next(self._standing_sources([hit]))
        meta = hit.metadata
        lifecycle = meta.get("lifecycle")
        lifecycle = lifecycle if isinstance(lifecycle, dict) else {}
        activation = meta.get("activation")
        earned_autonomy = meta.get("earned_autonomy")
        earned_autonomy = earned_autonomy if isinstance(earned_autonomy, dict) else {}
        return {
            "reality_class": reality_class,
            "trust_tier": hit.trust_tier,
            "calibrated_confidence": fuse_calibrated_confidence_from_hit(
                metadata=meta, corroboration=corroboration, reality_class=reality_class,
                trust_tier=int(hit.trust_tier) if hit.trust_tier is not None else 5,
            ),
            "corroboration_count": len(source_cids),
            "independent_corroboration_count": corroboration["independent_corroboration_count"],
            "independent_corroboration_weight": corroboration["independent_corroboration_weight"],
            "self_generated_corroboration_count": corroboration["self_generated_corroboration_count"],
            "rejected_corroboration_count": corroboration["rejected_corroboration_count"],
            "contradiction_pressure": 1.0 if meta.get("status") == "contested" else 0.0,
            "groundedness_decay": lifecycle.get(
                "decay", lifecycle.get("groundedness_decay", 0.0)
            ),
            "activation": activation.get("score")
            if isinstance(activation, dict)
            else 0.0,
            # Forgetter rows carry a predicted utility; legacy ones only a pass-inflated salience.
            "lifecycle_salience": lifecycle.get("utility", 0.0)
            if lifecycle.get("updated_by") == "consolidation.forgetter"
            else lifecycle.get("salience", 0.0),
            "birth_groundedness": earned_autonomy.get("birth_groundedness", meta.get("birth_groundedness")),
        }

    def _standing_scores(self, hits):
        for hit, sources in zip(hits, self._standing_sources(hits), strict=True):
            reality = self._normalise_reality_class(hit.metadata.get("reality_class")) or "unknown"
            yield hit, reality, sources[0], standing(self._standing_signals_for_hit(hit, reality, sources))

    def _apply_standing_scores(self: Any, hits: list[Hit]) -> list[Hit]:
        weighted: list[Hit] = []
        for hit, _, source_cids, score in self._standing_scores(hits):
            multiplier = 0.75 + 0.20 * score.groundedness + 0.05 * score.salience
            metadata = {
                **hit.metadata,
                "standing": score.to_dict(),
                "standing_rank_multiplier": round(multiplier, 6),
                "standing_observability": standing_observability_record(
                    target_id=hit.id,
                    kind=hit.kind,
                    tenant_id=hit.tenant_id,
                    branch=hit.branch,
                    source_evidence_cids=source_cids,
                    score=score,
                    surface="retrieval.rank",
                ),
            }
            weighted.append(hit.with_metadata(metadata, score=max(hit.score, 0.0) * multiplier))
        return sorted(weighted, key=lambda item: item.score, reverse=True)

    def _reality_monitoring_report(self: Any, hits: list[Hit]) -> dict[str, Any]:
        risky = {"self_generated", "simulated", "externally_suggested"}
        ungrounded = risky | {"unknown"}
        counts: dict[str, int] = {}
        grounded_cids: set[str] = set()
        risky_hit_ids: list[str] = []
        shadow_tags: dict[str, dict[str, Any]] = {}
        standing_rows: list[dict[str, Any]] = []
        monitor = RealityMonitor()
        for index, (hit, reality_class, _, score) in enumerate(self._standing_scores(hits)):
            counts[reality_class] = counts.get(reality_class, 0) + 1
            tag = self._shadow_reality_monitor_tag(monitor, hit)
            shadow_tags[hit.id or f"{hit.kind}:{index}"] = tag
            if reality_class == "grounded":
                grounded_cids.update(str(cid) for cid in hit.provenance if cid)
                if hit.kind == "evidence" and hit.id:
                    grounded_cids.add(hit.id)
            elif reality_class in ungrounded:
                risky_hit_ids.append(hit.id)
            standing_rows.append(
                {
                    "hit_id": hit.id or f"{hit.kind}:{index}",
                    "kind": hit.kind,
                    "authority": score.authority,
                    "groundedness": score.groundedness,
                    "salience": score.salience,
                    "standing_fn_version": score.standing_fn_version,
                    "reality_class": reality_class,
                    "explain": score.explain,
                }
            )
        hit_count = len(hits)
        grounded = counts.get("grounded", 0)
        ungrounded_only = (
            hit_count > 0
            and grounded == 0
            and any(counts.get(item, 0) for item in ungrounded)
        )
        standing_report = standing_abstention_report(standing_rows)
        standing_report["p1_mirror"] = {
            "boolean_ungrounded_only": ungrounded_only,
            "standing_ungrounded_only": standing_report["abstention_gate"]["active"],
            "zero_divergence": standing_report["abstention_gate"]["active"]
            is ungrounded_only,
        }
        standing_report["legacy_reality_monitoring"] = {
            "ungrounded_only": ungrounded_only,
            "explain_only": True,
        }
        return {
            "applied": True,
            "classes": counts,
            "grounded_hit_count": grounded,
            "grounded_source_count": len(grounded_cids),
            "risky_hit_ids": risky_hit_ids,
            "ungrounded_only": ungrounded_only,
            "shadow_only": False,
            "critical_path": True,
            "abstention_gate": {
                "critical_path": True,
                "shadow_only": False,
                "trigger": "ungrounded_only",
                "active": ungrounded_only,
            },
            "shadow_source": "RealityMonitor",
            "shadow_tags_shadow_only": True,
            "shadow_tags_critical_path": False,
            "shadow_tags": shadow_tags,
            "standing": standing_report,
        }

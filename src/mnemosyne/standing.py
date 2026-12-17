"""Derived Standing scores for the unified cognitive substrate.

Standing is a projection: it is recomputable from existing evidence/retrieval
signals and never writes to the evidence ledger. It is a two-axis score:
``groundedness`` controls answer authority, while ``salience`` may affect which
memories surface. Salience is deliberately excluded from authority.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence

from mnemosyne._measurements import bounded_unit as _bounded_unit

if TYPE_CHECKING:
    from mnemosyne.models import Evidence


STANDING_FN_VERSION = "standing.continuous.v1"
AUTHORITY_THRESHOLD = 0.5
SELF_GENERATED_CEILING = 0.49
GROUNDED_FLOOR = 0.51
EVIDENCE_DOMINANCE_GAP = round(GROUNDED_FLOOR - SELF_GENERATED_CEILING, 6)
SELF_GENERATION_BUDGET_VERSION = "self-generation-budget.v1"



@dataclass(frozen=True, slots=True)
class Standing:
    """Versioned, deterministic Standing tuple.

    Authority is intentionally a pure function of groundedness. Salience may
    rank retrieval candidates, but it must never make a low-groundedness unit
    assertable.
    """

    groundedness: float
    salience: float
    standing_fn_version: str
    authority_threshold: float
    authority: bool
    explain: dict[str, Any]

    @property
    def value(self) -> float:
        """P1 scalar compatibility value; authority uses groundedness only."""

        return self.groundedness

    def to_dict(self) -> dict[str, Any]:
        return {
            "standing_fn_version": self.standing_fn_version,
            "value": self.value,
            "groundedness": self.groundedness,
            "salience": self.salience,
            "authority_threshold": self.authority_threshold,
            "authority": self.authority,
            "authority_axis": "groundedness",
            "mode": "continuous_two_axis",
            "derived": True,
            "writes_evidence": False,
            "explain": self.explain,
        }


def standing(unit_signals: Mapping[str, Any] | None) -> Standing:
    """Compute deterministic Standing from already-available unit signals.

    Missing or unknown signals fail closed to the low groundedness band. Only
    provenance-independent external corroboration raises groundedness. Self-
    generated or unknown content is hard-capped below the external-evidence
    band even when it is salient or repeated.
    """

    signals = dict(unit_signals or {})
    reality_class = _normalise_reality_class(signals.get("reality_class"))
    trust_tier = _bounded_int(signals.get("trust_tier"), default=5, upper=5)
    calibrated_confidence = _bounded_unit(signals.get("calibrated_confidence"))
    raw_corroboration_count = _bounded_int(signals.get("corroboration_count"))
    independent_corroboration_count = _bounded_int(signals.get("independent_corroboration_count", raw_corroboration_count))
    independent_corroboration_weight = _bounded_unit(
        signals.get("independent_corroboration_weight"),
        default=min(independent_corroboration_count, 5) / 5.0,
    )
    self_generated_corroboration_count = _bounded_int(signals.get("self_generated_corroboration_count"))
    rejected_corroboration_count = _bounded_int(
        signals.get("rejected_corroboration_count"),
        default=max(0, raw_corroboration_count - independent_corroboration_count),
    )
    contradiction_pressure = _bounded_unit(signals.get("contradiction_pressure"))
    groundedness_decay = _bounded_unit(signals.get("groundedness_decay"))
    activation = _bounded_unit(signals.get("activation"))
    lifecycle_salience = _bounded_unit(signals.get("lifecycle_salience"))
    explicit_salience = _bounded_unit(signals.get("salience"))
    birth_groundedness = _bounded_unit(signals.get("birth_groundedness"), default=None)

    external_grounded = reality_class == "grounded"
    trust_component = (5 - trust_tier) / 5.0
    effective_independent_corroboration_count = independent_corroboration_count if external_grounded else 0
    if not external_grounded:
        rejected_corroboration_count += independent_corroboration_count
    corroboration_component = independent_corroboration_weight if external_grounded else 0.0

    if external_grounded:
        raw_groundedness = (
            GROUNDED_FLOOR
            + 0.20 * corroboration_component
            + 0.14 * calibrated_confidence
            + 0.10 * trust_component
            - 0.18 * contradiction_pressure
            - 0.10 * groundedness_decay
        )
        groundedness = max(GROUNDED_FLOOR, min(1.0, raw_groundedness))
    else:
        self_birth_groundedness = 0.08
        if birth_groundedness is not None:
            self_birth_groundedness = min(SELF_GENERATED_CEILING, birth_groundedness)
        raw_groundedness = (
            self_birth_groundedness
            + 0.08 * calibrated_confidence
            + 0.06 * trust_component
            - 0.16 * contradiction_pressure
            - 0.08 * groundedness_decay
        )
        groundedness = max(0.0, min(SELF_GENERATED_CEILING, raw_groundedness))

    groundedness = _fixed(groundedness)
    salience = _fixed(max(activation, lifecycle_salience, explicit_salience))
    authority = groundedness >= AUTHORITY_THRESHOLD
    explain = {
        "inputs": {
            "reality_class": reality_class,
            "trust_tier": trust_tier,
            "calibrated_confidence": _fixed(calibrated_confidence),
            "corroboration_count": raw_corroboration_count,
            "independent_corroboration_count": independent_corroboration_count,
            "effective_independent_corroboration_count": effective_independent_corroboration_count,
            "independent_corroboration_weight": _fixed(independent_corroboration_weight),
            "self_generated_corroboration_count": self_generated_corroboration_count,
            "rejected_corroboration_count": rejected_corroboration_count,
            "contradiction_pressure": _fixed(contradiction_pressure),
            "groundedness_decay": _fixed(groundedness_decay),
            "activation": salience,
            "birth_groundedness": _fixed(self_birth_groundedness if not external_grounded else GROUNDED_FLOOR),
            "credential_birth_groundedness_applied": birth_groundedness is not None and not external_grounded,
        },
        "bands": {
            "grounded_floor": GROUNDED_FLOOR,
            "self_generated_ceiling": SELF_GENERATED_CEILING,
            "evidence_dominance_gap": EVIDENCE_DOMINANCE_GAP,
        },
        "fail_closed": reality_class == "unknown",
        "authority_axis": "groundedness",
        "salience_excluded_from_authority": True,
        "self_corroboration_rejected": self_generated_corroboration_count > 0,
        "h1_independent_external_only": True,
        "h2_authority_uses_groundedness_only": True,
        "h3_evidence_dominance_gap": True,
        "h11_earned_autonomy_bounded": birth_groundedness is None or groundedness <= SELF_GENERATED_CEILING,
    }
    return Standing(
        groundedness=groundedness,
        salience=salience,
        standing_fn_version=STANDING_FN_VERSION,
        authority_threshold=AUTHORITY_THRESHOLD,
        authority=authority,
        explain=explain,
    )


def effective_independent_external_count(unit_signals: Mapping[str, Any] | None) -> int:
    """Return Standing's effective independent *external* corroboration count.

    Self-generated / unknown reality classes always yield 0 — the §23.3 fact
    gate must never treat self-echo as external corroboration.
    """

    score = standing(unit_signals)
    inputs = score.explain.get("inputs", {})
    return int(inputs.get("effective_independent_corroboration_count", 0) or 0)


def standing_from_authority_state(*, answer_authority: bool, critical_path: bool) -> dict[str, Any]:
    """Mirror an authority/critical-path state as a Standing report."""

    grounded = bool(answer_authority) and bool(critical_path)
    score = standing(
        {
            "reality_class": "grounded" if grounded else "self_generated",
            "trust_tier": 0 if grounded else 5,
            "calibrated_confidence": 1.0 if grounded else 0.0,
            "independent_corroboration_count": 1 if grounded else 0,
            "independent_corroboration_weight": 1.0 if grounded else 0.0,
            "contradiction_pressure": 0.0,
            "activation": 0.0,
        }
    )
    payload = score.to_dict()
    payload["authority_state"] = {
        "answer_authority": bool(answer_authority),
        "critical_path": bool(critical_path),
        "standing_authority_matches_state": score.authority is grounded,
    }
    return payload


def standing_abstention_report(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize hit-level Standing rows and mirror the existing abstention gate."""

    hit_count = len(rows)
    low = [row["hit_id"] for row in rows if row.get("authority") is not True]
    active = hit_count > 0 and len(low) == hit_count
    return {
        "standing_fn_version": STANDING_FN_VERSION,
        "mode": "continuous_two_axis",
        "authority_axis": "groundedness",
        "authority_threshold": AUTHORITY_THRESHOLD,
        "evidence_dominance_gap": EVIDENCE_DOMINANCE_GAP,
        "hit_count": hit_count,
        "authoritative_hit_count": hit_count - len(low),
        "low_standing_hit_ids": low,
        "abstention_gate": {
            "trigger": "standing_low_authority_only",
            "active": active,
            "critical_path": True,
            "shadow_only": False,
        },
        "hits": rows,
    }


def standing_observability_record(
    *,
    target_id: str,
    kind: str,
    tenant_id: str,
    branch: str,
    source_evidence_cids: Iterable[Any],
    score: Standing,
    surface: str,
) -> dict[str, Any]:
    """Return a replayable trace for one derived Standing value.

    This is intentionally metadata, not authority. The record gives operators a
    stable place to find the derived value, the provenance used to recompute it,
    and the fact that replay is bitemporal/projection-based.
    """

    source_cids = _sorted_texts(source_evidence_cids)
    return {
        "schema_version": "standing.observability.v1",
        "standing_fn_version": score.standing_fn_version,
        "surface": str(surface or "unknown"),
        "target": {
            "id": str(target_id or ""),
            "kind": str(kind or "unknown"),
            "tenant_id": str(tenant_id or ""),
            "branch": str(branch or "main"),
        },
        "values": {
            "groundedness": score.groundedness,
            "salience": score.salience,
            "authority": score.authority,
        },
        "source_evidence_cids": source_cids,
        "provenance_available": bool(source_cids),
        "derived": True,
        "writes_evidence": False,
        "replayable": True,
        "bitemporal_replay": {
            "supported": True,
            "projection_recomputes_from_ledger": True,
        },
        "h12_observability": True,
    }


def standing_erasure_cascade_report(
    *,
    source_cid: str,
    erasure_mode: str,
    affected_cids: Iterable[Any],
    erased_derived_cids: Iterable[Any],
    retained_metadata_by_cid: Mapping[str, Mapping[str, Any]] | None = None,
    metadata_by_cid: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return the H8/H12 audit projection for an erasure cascade.

    Standing is recomputed on read, so erasure does not mutate a stored Standing
    column. The cascade report records exactly which derived units were erased
    or source-trimmed, and marks self-derivations as demoted/erased so the audit
    log is replayable.
    """

    retained = {str(cid): dict(metadata) for cid, metadata in (retained_metadata_by_cid or {}).items()}
    metadata = {str(cid): dict(value) for cid, value in (metadata_by_cid or {}).items()}
    erased = _sorted_texts(erased_derived_cids)
    actions: list[dict[str, Any]] = []
    for cid in erased:
        before = metadata.get(cid, {})
        self_derivation = _metadata_is_self_derivation(before)
        actions.append(
            {
                "cid": cid,
                "action": "erased_self_derivation" if self_derivation else "erased_derived",
                "self_derivation": self_derivation,
                "source_evidence_cids_before": _metadata_source_cids(before),
                "source_evidence_cids_after": [],
                "standing_recomputed_on_read": True,
            }
        )
    for cid, after in sorted(retained.items()):
        before = metadata.get(cid, {})
        self_derivation = _metadata_is_self_derivation(before) or _metadata_is_self_derivation(after)
        actions.append(
            {
                "cid": cid,
                "action": "trimmed_self_derivation" if self_derivation else "trimmed_derived",
                "self_derivation": self_derivation,
                "source_evidence_cids_before": _metadata_source_cids(before),
                "source_evidence_cids_after": _metadata_source_cids(after),
                "standing_recomputed_on_read": True,
            }
        )
    return {
        "schema_version": "standing.erasure-cascade.v1",
        "standing_fn_version": STANDING_FN_VERSION,
        "source_cid": str(source_cid or ""),
        "erasure_mode": str(erasure_mode or ""),
        "affected_cids": _sorted_texts(affected_cids),
        "erased_derived_cids": erased,
        "retained_derived_cids": sorted(retained),
        "self_derivation_actions": [item for item in actions if item["self_derivation"]],
        "derived_actions": actions,
        "standing_recomputed_on_read": True,
        "cascade_bounded_by_single_forget": True,
        "h8_cascade_to_self_derivations": True,
        "h12_observable_replayable_reversible": str(erasure_mode) != "hard_delete_legal",
        "reversibility": {
            "ledger_rebuild_supported": str(erasure_mode) != "hard_delete_legal",
            "tombstone_modes_reversible": str(erasure_mode) != "hard_delete_legal",
            "hard_delete_legal_is_intentionally_irreversible": str(erasure_mode) == "hard_delete_legal",
        },
    }


_REALITY_ALIASES = {
    label: canonical for canonical, labels in (
        ("grounded", ("grounded", "evidence_grounded", "external_grounded", "observed", "user_grounded")),
        ("self_generated", ("self_generated", "self", "generated", "assistant_generated")),
        ("simulated", ("simulated", "simulation")),
        ("externally_suggested", ("external", "externally_suggested", "suggested", "untrusted_suggestion")),
    ) for label in labels
}


def normalise_reality_class(value: object, *, preserve_unknown: bool = False) -> str | None:
    if value is None:
        return None
    if type(value) is str and value in _REALITY_ALIASES:
        return _REALITY_ALIASES[value]
    key = str(value).strip().lower().replace("-", "_")
    return key if preserve_unknown and key == "unknown" else _REALITY_ALIASES.get(key)


# Monitoring accepts fewer labels than source ingestion. Keep simulated
# observations below the authority threshold even when the source is external.
_MONITOR_ALIASES = {
    "grounded": "grounded", "evidence_grounded": "grounded",
    "self_generated": "self_generated", "simulated": "self_generated",
    "external": "externally_suggested", "externally_suggested": "externally_suggested",
    "unknown": "unknown",
}


def monitor_reality_class(value: object) -> str | None:
    if type(value) is str and value in _MONITOR_ALIASES:
        return _MONITOR_ALIASES[value]
    return _MONITOR_ALIASES.get(value.strip().lower().replace("-", "_")) if isinstance(value, str) else None


def _normalise_reality_class(value: Any) -> str:
    if type(value) is str and value in {"grounded", "self_generated", "simulated", "externally_suggested"}:
        return value
    raw = str(value or "").strip().lower().replace("-", "_")
    if raw in {"grounded", "evidence_grounded"}:
        return "grounded"
    return raw if raw in {"self_generated", "simulated", "externally_suggested"} else "unknown"


def _metadata_source_cids(metadata: Mapping[str, Any]) -> list[str]:
    sources: set[str] = set()
    single = metadata.get("source_evidence_cid")
    if single:
        sources.add(str(single))
    values = metadata.get("source_evidence_cids")
    if isinstance(values, list | tuple | set):
        sources.update(str(item) for item in values if str(item))
    summary = metadata.get("summary")
    if isinstance(summary, Mapping):
        summary_values = summary.get("source_evidence_cids")
        if isinstance(summary_values, list | tuple | set):
            sources.update(str(item) for item in summary_values if str(item))
    return sorted(sources)


def _metadata_is_self_derivation(metadata: Mapping[str, Any]) -> bool:
    reality_class = _normalise_reality_class(metadata.get("reality_class"))
    if reality_class in {"self_generated", "simulated"}:
        return True
    if isinstance(metadata.get("self_generation_lifecycle"), Mapping):
        return True
    source_type = str(metadata.get("source_type") or metadata.get("source") or "").lower()
    if any(marker in source_type for marker in ("summary", "trace", "analysis", "consolidation", "reflection")):
        return True
    summary = metadata.get("summary")
    if isinstance(summary, Mapping):
        summary_source = str(summary.get("source") or summary.get("kind") or "").lower()
        return any(marker in summary_source for marker in ("summary", "consolidation", "reflection"))
    return False


def _sorted_texts(values: Iterable[Any]) -> list[str]:
    if isinstance(values, (list, tuple)) and len(values) == 1:
        return [cid] if (cid := str(values[0])) else []
    return sorted({text for item in values if (text := str(item))})


def _bounded_int(value: Any, *, default: int = 0, upper: int = 10_000) -> int:
    if value is None:
        return default
    try:
        numeric = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return 0 if numeric < 0 else upper if numeric > upper else numeric


@lru_cache(maxsize=512)
def _fixed(value: float) -> float:
    return round(value, 6)


def source_backed_summary(
    evidence: Evidence, lookup: Any, classify: Any, *, branch: str | None = None,
) -> bool:
    """Separate sourced consolidation from autonomous self-generation budgets.

    This only exempts a write from the autonomous-event cap. The summary
    remains self-generated for authority, corroboration, and answer grounding.
    Missing, erased, cross-scope, or derived sources never grant the exemption.
    """
    from mnemosyne._engine_common import corroboration_rejection

    def grounded(cid):
        source = lookup(cid)
        return (
            source is not None and source.tenant_id == evidence.tenant_id and source.branch == (branch or evidence.branch)
            and not corroboration_rejection(source, classify(source))
        )

    sources = summary_sources(evidence.source_type, evidence.metadata)
    return bool(sources) and all(map(grounded, sources))


def summary_sources(source_type: str, metadata: Mapping[str, Any]) -> Sequence[str]:
    """Only a well-formed consolidation summary can qualify for the sourced exemption."""
    if source_type == "consolidation-summary" and isinstance(metadata, Mapping):
        sources = metadata.get("source_evidence_cids")
        if isinstance(sources, list) and all(isinstance(cid, str) and cid for cid in sources):
            return sources
    return ()


def self_generation_budget_report(
    *,
    current_events: int,
    incoming_events: int = 1,
    current_bytes: int = 0,
    incoming_bytes: int = 0,
    max_events: int = 2,
    window_ticks: int = 4,
    duplicate_noop: bool = False,
) -> dict[str, Any]:
    """Return a deterministic H4 budget decision for self-generated writes."""

    max_events = max(0, int(max_events))
    window_ticks = max(1, int(window_ticks))
    incoming_events = max(0, int(incoming_events))
    current_events = max(0, int(current_events))
    current_bytes = max(0, int(current_bytes))
    incoming_bytes = max(0, int(incoming_bytes))
    projected_events = current_events if duplicate_noop else current_events + incoming_events
    allowed = duplicate_noop or projected_events <= max_events
    reason = "duplicate_noop" if duplicate_noop else ("within_budget" if allowed else "self_generation_budget_exceeded")
    return {
        "schema_version": SELF_GENERATION_BUDGET_VERSION,
        "window_ticks": window_ticks,
        "max_events": max_events,
        "current_events": current_events,
        "incoming_events": incoming_events,
        "projected_events": projected_events,
        "current_bytes": current_bytes,
        "incoming_bytes": incoming_bytes,
        "allowed": allowed,
        "deferred": not allowed,
        "duplicate_noop": duplicate_noop,
        "reason": reason,
    }

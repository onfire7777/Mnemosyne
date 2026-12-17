"""First-Class Evolving Observations for the Mnemosyne cognitive substrate.

Observations capture evolving, evidence-grounded beliefs and behavioral patterns
synthesized across multiple sessions. They maintain verbatim proof quotes against
un-erased source evidence, algorithmic independent source accounting, dynamic
salience and standing scaling with corroboration velocity, and live transitive
custody invalidation.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
import hashlib
from itertools import chain
import math
from typing import Any, Iterable, Literal

from mnemosyne.ids import new_id
from mnemosyne.models import dt_to_json, parse_dt, snapshot_value, utc_now
from mnemosyne.standing import (
    AUTHORITY_THRESHOLD,
    GROUNDED_FLOOR,
    SELF_GENERATED_CEILING,
)

ObservationStatus = Literal["active", "superseded", "retracted", "quarantined", "contested"]


class ProofQuoteValidationError(ValueError):
    """Raised when a proof quote cannot be verified against source evidence."""


ProofQuoteVerificationError = ProofQuoteValidationError


class ObservationConflict(ValueError):
    """Raised on version/concurrency conflict updating an observation."""


@dataclass
class ProofQuote:
    """Verbatim quote span grounded in source evidence."""

    cid: str = ""
    quote: str = ""
    start: int | None = None
    end: int | None = None
    sha256: str | None = None
    source_evidence_cid: str | None = None
    source_cid: str | None = None
    slice_sha256: str | None = None
    exact_quote: str | None = None
    byte_start: int | None = None
    byte_end: int | None = None
    block_index: int | None = None
    modality: str = "text"
    attachment_cid: str | None = None

    def __post_init__(self) -> None:
        if not self.cid:
            self.cid = str(self.source_evidence_cid or self.source_cid or "")
        if self.cid:
            self.source_evidence_cid = self.source_evidence_cid or self.cid
            self.source_cid = self.source_cid or self.cid
        if self.sha256 is None:
            self.sha256 = self.slice_sha256
        if self.slice_sha256 is None:
            self.slice_sha256 = self.sha256
        if not self.quote and self.exact_quote:
            self.quote = self.exact_quote
        if self.quote and not self.exact_quote:
            self.exact_quote = self.quote

        # Historical records repeat character offsets in both fields. Only a
        # byte-only input explicitly selects UTF-8 offsets.
        self._utf8 = self.start is None and self.end is None and (self.byte_start is not None or self.byte_end is not None)
        if self.start is None:
            self.start = self.byte_start
        if self.end is None:
            self.end = self.byte_end
        if self.byte_start is None:
            self.byte_start = self.start
        if self.byte_end is None:
            self.byte_end = self.end

        if not self.modality or not isinstance(self.modality, str):
            self.modality = "text"
        if self.block_index is not None and not isinstance(self.block_index, bool):
            self.block_index = int(self.block_index)

    def to_dict(self) -> dict[str, Any]:
        res: dict[str, Any] = {
            "cid": self.cid,
            "quote": self.quote,
            "source_evidence_cid": self.cid,
            "exact_quote": self.quote,
            "modality": self.modality or "text",
        }
        if self.start is not None:
            res["start"] = res["byte_start"] = self.start
        if self.end is not None:
            res["end"] = res["byte_end"] = self.end
        if self._utf8:
            res.pop("start", None)
            res.pop("end", None)
        if self.sha256 is not None:
            res["sha256"] = self.sha256
        if self.block_index is not None:
            res["block_index"] = self.block_index
        if self.attachment_cid is not None:
            res["attachment_cid"] = self.attachment_cid
        return res

    @classmethod
    def from_dict(cls, data: dict[str, Any] | ProofQuote) -> ProofQuote:
        if isinstance(data, ProofQuote):
            return data
        block = data.get("block_index")
        return cls(
            str(data.get("cid") or data.get("source_evidence_cid") or data.get("source_cid") or ""),
            str(data.get("quote") or data.get("exact_quote") or ""),
            data.get("start"), data.get("end"), data.get("sha256"),
            byte_start=data.get("byte_start"), byte_end=data.get("byte_end"), slice_sha256=data.get("slice_sha256"),
            block_index=None if isinstance(block, bool) else block,
            modality=str(data.get("modality") or "text"),
            attachment_cid=str(data["attachment_cid"]) if data.get("attachment_cid") else None,
        )


@dataclass
class ContradictionSnapshot:
    """Historical record of a prior observation superseded or contradicted."""

    prior_observation_id: str = ""
    content: str = ""
    superseded_at: datetime = field(default_factory=utc_now)
    superseding_evidence_cids: list[str] = field(default_factory=list)
    rationale: str = ""
    timestamp: str | None = None
    contradicting_claim: str | None = None
    resolved: bool = False
    severity: float = 1.0

    def __post_init__(self) -> None:
        if not self.content and self.contradicting_claim:
            self.content = self.contradicting_claim
        elif self.content and not self.contradicting_claim:
            self.contradicting_claim = self.content
        if self.timestamp:
            parsed = parse_dt(self.timestamp)
            if parsed:
                self.superseded_at = parsed

    def to_dict(self) -> dict[str, Any]:
        return {
            "prior_observation_id": self.prior_observation_id,
            "content": self.content,
            "superseded_at": dt_to_json(self.superseded_at),
            "superseding_evidence_cids": list(self.superseding_evidence_cids),
            "rationale": self.rationale,
            "timestamp": dt_to_json(self.superseded_at),
            "contradicting_claim": self.content,
            "resolved": self.resolved,
            "severity": self.severity,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | ContradictionSnapshot) -> ContradictionSnapshot:
        if isinstance(data, ContradictionSnapshot):
            return data
        content = str(data.get("content") or data.get("contradicting_claim") or "")
        return cls(
            prior_observation_id=str(data.get("prior_observation_id") or ""),
            content=content,
            superseded_at=parse_dt(data.get("superseded_at") or data.get("timestamp")) or utc_now(),
            superseding_evidence_cids=list(data.get("superseding_evidence_cids") or []),
            rationale=str(data.get("rationale") or ""),
            contradicting_claim=content,
            resolved=bool(data.get("resolved", False)),
            severity=float(data.get("severity", 1.0)),
        )


@dataclass(slots=True)
class Observation:
    """First-class evolving belief or pattern grounded in source evidence."""

    tenant_id: str
    user_id: str
    subject: str
    topic: str
    content: str
    branch: str = "main"
    observation_id: str = field(default_factory=new_id)
    proof_quotes: list[ProofQuote] = field(default_factory=list)
    source_evidence_cids: list[str] = field(default_factory=list)
    independent_source_count: int = 1
    corroboration_velocity: float = 0.0
    contradiction_history: list[ContradictionSnapshot] = field(default_factory=list)
    standing: float = 0.51
    salience: float = 0.5
    access_velocity: float = 0.0
    access_count: int = 0
    last_accessed_at: datetime | None = None
    status: ObservationStatus = "active"
    superseded_by: str | None = None
    version: int = 1
    freshness_watermark: str | None = None
    trust_tier: int = 0
    sensitivity: int = 0
    access_policy: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        self.proof_quotes = [ProofQuote.from_dict(q) for q in self.proof_quotes or ()]
        self.contradiction_history = [ContradictionSnapshot.from_dict(c) for c in self.contradiction_history or ()]

    @property
    def authority(self) -> bool:
        """Authority is true if standing is at or above the authority threshold."""
        return self.standing >= AUTHORITY_THRESHOLD

    def to_dict(self) -> dict[str, Any]:
        return {
            "observation_id": self.observation_id,
            "tenant_id": self.tenant_id,
            "branch": self.branch,
            "user_id": self.user_id,
            "subject": self.subject,
            "topic": self.topic,
            "content": self.content,
            "proof_quotes": [q.to_dict() for q in self.proof_quotes],
            "source_evidence_cids": list(self.source_evidence_cids),
            "independent_source_count": self.independent_source_count,
            "corroboration_velocity": self.corroboration_velocity,
            "contradiction_history": [c.to_dict() for c in self.contradiction_history],
            "standing": self.standing,
            "salience": self.salience,
            "access_velocity": self.access_velocity,
            "access_count": self.access_count,
            "last_accessed_at": dt_to_json(self.last_accessed_at),
            "status": self.status,
            "superseded_by": self.superseded_by,
            "version": self.version,
            "freshness_watermark": self.freshness_watermark,
            "trust_tier": self.trust_tier,
            "sensitivity": self.sensitivity,
            "access_policy": snapshot_value(self.access_policy),
            "created_at": dt_to_json(self.created_at),
            "updated_at": dt_to_json(self.updated_at),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Observation:
        copy_data = dict(data)
        copy_data["access_policy"] = snapshot_value(data.get("access_policy") or {})
        copy_data["source_evidence_cids"] = list(data.get("source_evidence_cids") or [])
        # __post_init__ decodes nested quotes and contradiction snapshots.
        copy_data["created_at"] = parse_dt(copy_data.get("created_at")) or utc_now()
        copy_data["updated_at"] = parse_dt(copy_data.get("updated_at")) or utc_now()
        copy_data["last_accessed_at"] = parse_dt(copy_data.get("last_accessed_at"))
        return cls(**copy_data)


def verify_proof_quote(
    quote: ProofQuote | dict[str, Any],
    evidence_content: str,
    *,
    is_erased: bool = False,
    is_retired: bool = False,
) -> None:
    """Verify that a proof quote matches live source evidence text and sha256."""
    if isinstance(quote, dict):
        quote = ProofQuote.from_dict(quote)
    if is_erased:
        raise ProofQuoteValidationError(f"Evidence {quote.cid} has been erased")
    if is_retired:
        raise ProofQuoteValidationError(f"Evidence {quote.cid} is retired")
    proof_quote_span(quote, evidence_content)


def proof_quote_span(quote: ProofQuote, content: str) -> tuple[int, int]:
    """Verify the declared coordinates and return the exact character range used by the reader."""
    text = quote.quote
    if not text or not isinstance(text, str):
        raise ProofQuoteValidationError("Proof quote cannot be empty")
    start, end = quote.start, quote.end
    if start is None and end is None:
        start = content.find(text)
        if start < 0:
            raise ProofQuoteValidationError(f"Proof quote is not a substring of evidence {quote.cid}")
        end = start + len(text)
    else:
        if (type(start) is not int and start is not None) or (type(end) is not int and end is not None):
            raise ProofQuoteValidationError("Proof quote offsets must be integers")
        source, needle = content, text
        if quote._utf8 and not content.isascii():
            needle = text.encode()
            # Even a multibyte prefix contains at most one character per byte.
            source = content[:end if end is not None else start + len(needle)].encode()
        if start is None:
            start = end - len(needle)
        elif end is None:
            end = start + len(needle)
        if not 0 <= start < end <= len(source):
            raise ProofQuoteValidationError(f"Proof quote slice [{start}:{end}] out of bounds for content length {len(source)}")
        if end - start != len(needle) or not source.startswith(needle, start):
            raise ProofQuoteValidationError(f"Proof quote text mismatch at [{start}:{end}]")
        if source is not content:
            start = len(source[:start].decode())
            end = start + len(text)

    if quote.sha256 is not None or quote.slice_sha256 is not None:
        digest = hashlib.sha256(text.encode()).hexdigest()
        if quote.sha256 != digest or quote.slice_sha256 != digest:
            if any(str(value).lower() != digest for value in (quote.sha256, quote.slice_sha256) if value is not None):
                raise ProofQuoteValidationError("Proof quote sha256 mismatch")
    return start, end


def verify_observation_proof_quotes(
    observation: Observation,
    engine: Any,
    branch: str = "main",
) -> None:
    """Verify all proof quotes on an observation against the live engine storage."""
    for quote in observation.proof_quotes:
        if callable(engine):
            ev = engine(quote.cid)
        elif hasattr(engine, "get_evidence"):
            ev = engine.get_evidence(observation.tenant_id, quote.cid, branch=branch)
        else:
            raise ValueError("Engine or getter must be provided to verify proof quotes")
        if ev is None:
            raise ProofQuoteValidationError(f"Source evidence {quote.cid} not found")
        is_erased = bool(getattr(ev, "erased", False))
        is_retired = getattr(ev, "retired_at", None) is not None
        verify_proof_quote(
            quote,
            ev.content,
            is_erased=is_erased,
            is_retired=is_retired,
        )


def compute_independent_source_count(evidence_rows: Iterable[Any]) -> int:
    """Count independent, grounded user reports. Replayed text adds no support."""
    from mnemosyne._engine_common import classify_source, corroboration_rejection

    first = {}
    alternatives = {}
    for row in evidence_rows:
        if getattr(row, "actor", None) != "user":
            continue
        reality = classify_source("user", getattr(row, "source_type", ""), getattr(row, "trust_tier", 0),
                                  getattr(row, "metadata", {}))
        if corroboration_rejection(row, reality):
            continue
        origin = getattr(row, "source_identity", None) or getattr(row, "session_id", None) or getattr(row, "cid", None)
        if not origin:
            continue
        origin = str(origin)
        content = str(getattr(row, "content", None) or "")
        clean = " ".join(content.split())
        # Reuse already normalized text. Distinguish textless sources by origin.
        key = (content if content == clean else clean) or (origin,)
        if (prior := first.setdefault(key, origin)) != origin:
            alternatives.setdefault(key, [prior]).append(origin)
    distinct = len(set(first.values()))
    if not alternatives or distinct == len(first):
        return distinct

    # A source with its own unique text needs no template. Assign repeated
    # texts to the remaining origins, at most once on each side.
    fixed = {origin for key, origin in first.items() if key not in alternatives}
    assigned = {}
    for key in alternatives:
        pending = [key]
        via = {key: (None, None)}
        while pending:
            text = pending.pop()
            for source in alternatives[text]:
                if source in fixed:
                    continue
                previous = assigned.get(source)
                if previous is None:
                    # Follow the augmenting path back, moving earlier assignments
                    # to free one place for the new report. No recursive depth limit.
                    while text is not None:
                        assigned[source] = text
                        text, source = via[text]
                    pending.clear()
                    break
                if previous not in via:
                    via[previous] = text, source
                    pending.append(previous)
    return len(fixed) + len(assigned)


def compute_dynamic_standing(
    independent_source_count: int,
    corroboration_velocity: float = 0.0,
    contradiction_count: int = 0,
    access_velocity: float = 0.0,
    base_confidence: float = 0.51,
) -> float:
    """Compute dynamic standing and groundedness.

    - If independent_source_count <= 0: capped at SELF_GENERATED_CEILING (0.49).
    - If independent_source_count >= 1: starts at GROUNDED_FLOOR (0.51),
      scales with corroboration count (+0.10 per additional source up to 0.90),
      adds corroboration velocity bonus (+0.05 * tanh(corroboration_velocity)),
      subtracts contradiction pressure (-0.15 * contradiction_count).
    """
    if independent_source_count <= 0:
        return min(SELF_GENERATED_CEILING, max(0.1, base_confidence))

    score = GROUNDED_FLOOR + 0.10 * min(4, max(0, independent_source_count - 1))
    if corroboration_velocity > 0:
        score += 0.05 * math.tanh(corroboration_velocity)
    if contradiction_count > 0:
        score -= 0.15 * contradiction_count
        return max(0.0, min(0.99, round(score, 4)))
    return max(GROUNDED_FLOOR, min(0.99, round(score, 4)))


def compute_dynamic_salience(
    base_salience: float = 0.5,
    access_count: int = 0,
    created_at: datetime | None = None,
    last_accessed_at: datetime | None = None,
    now: datetime | None = None,
    outcome_utility: float = 0.0,
) -> tuple[float, float]:
    """Compute salience from evidence age and resolved outcome utility.

    Access velocity is returned only for audit compatibility.
    """
    now = now or utc_now()
    created = created_at or now
    hours_elapsed = max(0.0, (now - created).total_seconds() / 3600.0)
    v_access = access_count / (hours_elapsed + 1.0)

    last_access = created
    hours_since_access = max(0.0, (now - last_access).total_seconds() / 3600.0)
    recency_factor = math.exp(-0.05 * hours_since_access)

    salience = 0.5 * base_salience + 0.3 * max(0.0, min(1.0, outcome_utility)) + 0.2 * recency_factor
    clamped_salience = max(0.0, min(1.0, round(salience, 4)))
    return clamped_salience, round(v_access, 4)


def reconcile_observation(
    existing: Observation,
    incoming: Observation,
    *,
    now: datetime | None = None,
    evidence_getter: Any = None,
    reconciliation_mode: Literal["auto", "corroborate", "refine", "supersede_evolved"] = "auto",
) -> tuple[Observation, bool]:
    """Reconcile an incoming observation with an existing active observation.

    Parameters
    ----------
    reconciliation_mode:
        - ``"auto"`` (default): whitespace-normalized identical content corroborates;
          differing content supersedes with a contradiction standing penalty.
        - ``"corroborate"``: merges proof quotes and independent sources while
          preserving ``existing.content``.
        - ``"refine"``: merges proof quotes and updates ``content`` to
          ``incoming.content`` without applying a contradiction penalty.
        - ``"supersede_evolved"``: records a ``ContradictionSnapshot`` in the
          preserved history chain and supersedes ``existing`` for valid temporal
          belief evolution without penalizing grounded standing below
          ``GROUNDED_FLOOR``.

    Returns:
        (reconciled_observation, is_contradiction)
    """
    if reconciliation_mode not in {"auto", "corroborate", "refine", "supersede_evolved"}:
        raise ValueError(f"Unsupported reconciliation_mode: {reconciliation_mode!r}")

    now = now or utc_now()
    if evidence_getter is not None:
        verify_observation_proof_quotes(incoming, evidence_getter)

    same = existing.content == incoming.content or (
        " ".join(existing.content.split()).casefold() == " ".join(incoming.content.split()).casefold()
    )
    if reconciliation_mode in {"corroborate", "refine"} or (reconciliation_mode == "auto" and same):
        all_cids = list(dict.fromkeys([*existing.source_evidence_cids, *incoming.source_evidence_cids]))
        new_sources = existing.independent_source_count
        if evidence_getter is not None:
            new_sources = compute_independent_source_count(
                row for cid in all_cids if (row := evidence_getter(cid)) is not None
            )
        delta = new_sources - existing.independent_source_count
        refine = reconciliation_mode == "refine"
        if delta <= 0 and (not refine or same):
            return existing, False

        # Ordinary quotes replace the prior quote for that source, in last-write order.
        # Numbered blocks keep all distinct excerpts, stably ordered by block.
        latest = {}
        for quote in incoming.proof_quotes:
            if quote.block_index is None:
                latest.pop(quote.cid, None)
                latest[quote.cid] = quote
        kept = {
            (q.cid, q.block_index, q.quote): q for q in chain(existing.proof_quotes, incoming.proof_quotes)
            if q.block_index is not None or q.cid not in latest
        }
        merged = list(kept.values())
        if len(merged) > 1:
            merged.sort(key=lambda q: q.block_index if q.block_index is not None else math.inf)
        merged.extend(latest.values())
        result = Observation(
            existing.tenant_id, existing.user_id, existing.subject, existing.topic, incoming.content if refine else existing.content,
            branch=existing.branch, observation_id=existing.observation_id, proof_quotes=merged,
            independent_source_count=existing.independent_source_count, corroboration_velocity=existing.corroboration_velocity,
            contradiction_history=existing.contradiction_history, standing=existing.standing,
            salience=existing.salience, access_velocity=existing.access_velocity, access_count=existing.access_count,
            last_accessed_at=existing.last_accessed_at, created_at=existing.created_at,
            source_evidence_cids=all_cids, version=existing.version + 1,
            freshness_watermark=dt_to_json(now), updated_at=now, access_policy=dict(existing.access_policy),
            trust_tier=max(existing.trust_tier, incoming.trust_tier), sensitivity=max(existing.sensitivity, incoming.sensitivity),
        )
        if delta > 0:
            velocity = delta / max(0.01, (now - existing.updated_at).total_seconds() / 3600.0)
            result.independent_source_count = new_sources
            result.corroboration_velocity = round(velocity, 4)
            result.standing = compute_dynamic_standing(
                new_sources, velocity, len(existing.contradiction_history), existing.access_velocity,
            )
            result.salience, result.access_velocity = compute_dynamic_salience(
                existing.salience, existing.access_count, existing.created_at, last_accessed_at=now, now=now,
            )
            result.last_accessed_at = now
        return result, False

    # Contradiction or temporal evolution: incoming supersedes existing while
    # preserving the full prior contradiction history chain.
    rationale = (
        f"Belief evolved from {existing.content!r} to {incoming.content!r}"
        if reconciliation_mode == "supersede_evolved"
        else f"Content updated from {existing.content!r} to {incoming.content!r}"
    )
    snapshot = ContradictionSnapshot(
        prior_observation_id=existing.observation_id,
        content=existing.content,
        superseded_at=now,
        superseding_evidence_cids=list(incoming.source_evidence_cids),
        rationale=rationale,
    )
    seen_snapshots: set[tuple[str, str, str]] = set()
    new_history: list[ContradictionSnapshot] = []
    for item in (*existing.contradiction_history, *incoming.contradiction_history, snapshot):
        key = (item.prior_observation_id, item.content, dt_to_json(item.superseded_at))
        if key not in seen_snapshots:
            seen_snapshots.add(key)
            new_history.append(item)

    effective_contradictions = 0 if reconciliation_mode == "supersede_evolved" else len(new_history)
    standing = compute_dynamic_standing(
        independent_source_count=incoming.independent_source_count,
        corroboration_velocity=incoming.corroboration_velocity,
        contradiction_count=effective_contradictions,
        access_velocity=incoming.access_velocity,
    )
    salience, v_acc = compute_dynamic_salience(
        base_salience=incoming.salience,
        access_count=incoming.access_count,
        created_at=incoming.created_at,
        last_accessed_at=now,
        now=now,
    )
    superseding = replace(
        incoming, observation_id=incoming.observation_id or new_id(), contradiction_history=new_history,
        standing=standing, salience=salience, access_velocity=v_acc, last_accessed_at=now,
        status="active", superseded_by=None, version=1, freshness_watermark=dt_to_json(now),
        access_policy=dict(incoming.access_policy), created_at=now, updated_at=now,
    )
    return superseding, True


def apply_synthesis_standing(previous: Observation, current: Observation, mode: str) -> None:
    """Apply the worker's classification after verifying the sources, before publishing either row."""
    refine = (mode == "refine" and previous.independent_source_count == current.independent_source_count
              and previous.corroboration_velocity == current.corroboration_velocity)
    # A genuine change of circumstances starts a new run of contradiction penalties.
    for count, snapshot in enumerate(reversed(current.contradiction_history)):
        if str(snapshot.rationale).startswith("Belief evolved from "):
            current.standing = compute_dynamic_standing(
                current.independent_source_count, current.corroboration_velocity, count, current.access_velocity,
            )
            if refine:
                current.standing = max(previous.standing, current.standing)
            return
    if refine:
        current.standing = previous.standing

"""``mneme assistant-retier``: move assistant turns older versions stored at another trust tier.

Captured assistant replies (``learning_turn`` from observe_turn, ``chat`` from AutoMemorySession)
are now written at ``turn_trust_tier("assistant")``. Older rows kept the tier they were written
at: 5 (hidden by the default read ceiling) or 0 (read as the user's own words). trust_tier is a
column a metadata patch cannot move, so each row goes through the engine's audited
``retier_evidence_trust``. The scan changes nothing; ``apply=True`` re-tiers what it found, so a
second run reports zero. Reports hold counts and ids, never text.

Never moved: erased or retired rows, quarantined or write-tainted rows, rows a live
ratified-proposal quotes when the move would lower their trust (the user adopted that reply),
and assistant rows of these source types that no turn-capture path provably wrote (counted as
``other_capture_path``: an older AutoMemorySession row without a turn segment looks the same as a
deliberate capture, so the operator decides).
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Iterable

from mnemosyne.experience.receipts import source_segment_id
from mnemosyne.security import is_write_tainted, turn_trust_tier

REQUESTED_BY = "assistant-retier"
_TURN_SOURCE_TYPES = frozenset({"learning_turn", "chat"})
_SAMPLE = 10


def _scan(engine: Any, tenant_id: str, branch: str) -> Iterable[dict[str, Any]]:
    after = ""
    while batch := engine.knowledge_source_batch(tenant_id, branch, collection="evidence", after=after, limit=512):
        after = batch[-1]["cid"]
        yield from (row for row in batch if row.get("branch", "main") == branch)


def _live(row: dict[str, Any]) -> bool:
    return not row.get("erased") and row.get("retired_at") is None


def _turn_segment(tenant_id: str, row: dict[str, Any]) -> bool:
    """The two turn-capture paths derive the segment id from owner and session."""
    args = (tenant_id, str(row.get("user_id") or ""), str(row.get("session_id") or ""), "assistant")
    workspace = (row.get("metadata") or {}).get("workspace")
    segment = row.get("document_segment_id")
    return segment == source_segment_id(*args) or (
        row.get("source_type") == "learning_turn" and segment == source_segment_id(*args, workspace=workspace))


def assistant_retier(
    engine: Any, tenant_id: str, *, branch: str = "main", apply: bool = False, actor: str = "operator",
) -> dict[str, Any]:
    target = turn_trust_tier("assistant")
    ratified: set[str] = set()
    # Only (cid, tier, source_type) per row that could move: the scan never holds the store's text.
    found: list[tuple[str, int, str]] = []
    skipped: Counter[str] = Counter()
    for row in _scan(engine, tenant_id, branch):
        if not _live(row):
            continue
        if row.get("source_type") == "ratified-proposal":
            ratified.add(str((row.get("metadata") or {}).get("quoted_from_cid") or ""))
            continue
        if (row.get("actor") != "assistant" or row.get("source_type") not in _TURN_SOURCE_TYPES
                or int(row["trust_tier"]) == target):
            continue
        if not _turn_segment(tenant_id, row):
            skipped["other_capture_path"] += 1
        elif (row.get("metadata") or {}).get("quarantine_reason") or is_write_tainted(row.get("capability_tags")):
            skipped["quarantined"] += 1
        else:
            found.append((str(row["cid"]), int(row["trust_tier"]), str(row["source_type"])))
    candidates: list[tuple[str, int, str]] = []
    for cid, tier, source_type in found:
        # Lowering trust (a higher tier number) of a reply the user adopted would undo their word.
        if tier < target and cid in ratified:
            skipped["user_ratified"] += 1
        else:
            candidates.append((cid, tier, source_type))
    applied: list[str] = []
    failures: list[str] = []
    if apply:
        for cid, tier, source_type in candidates:
            ok = engine.retier_evidence_trust(
                tenant_id, cid, target, branch=branch, expected_trust_tier=tier,
                actor=actor, source=REQUESTED_BY, reason=f"turn_trust_tier:assistant:{source_type}",
            )
            (applied if ok else failures).append(cid)
    return {
        "ok": not failures,
        "tenant_id": tenant_id,
        "branch": branch,
        "apply": apply,
        "target_trust_tier": target,
        "candidate_count": len(candidates),
        "by_change": dict(sorted(Counter(f"{tier}->{target}" for _, tier, _ in candidates).items())),
        "by_source_type": dict(sorted(Counter(source_type for _, _, source_type in candidates).items())),
        "sample_ids": [cid for cid, _, _ in candidates[:_SAMPLE]],
        "skipped": dict(sorted(skipped.items())),
        "applied_count": len(applied),
        "failures": failures,
    }

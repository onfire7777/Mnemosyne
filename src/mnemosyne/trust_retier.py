"""``mneme assistant-retier``: move assistant turns older versions stored at another trust tier.

Captured assistant replies (``learning_turn`` from observe_turn, ``chat`` from AutoMemorySession)
are now written at ``turn_trust_tier("assistant")``. Older rows kept the tier they were written
at: 5 (hidden by the default read ceiling) or 0 (read as the user's own words). trust_tier is a
column a metadata patch cannot move, so each row goes through the engine's audited
``retier_evidence_trust``. The scan changes nothing; ``apply=True`` re-tiers what it found, so a
second run reports zero. Reports hold counts and ids, never text.

Never moved: erased or retired rows, quarantined or write-tainted rows, and rows a live
ratified-proposal quotes when the move would lower their trust (the user adopted that reply).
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


def _captured_assistant_turn(tenant_id: str, row: dict[str, Any]) -> bool:
    """Only rows the two turn-capture paths wrote: their segment id is derived from owner and session."""
    return (row.get("actor") == "assistant" and row.get("source_type") in _TURN_SOURCE_TYPES
            and not row.get("erased") and row.get("retired_at") is None
            and row.get("document_segment_id") == source_segment_id(
                tenant_id, str(row.get("user_id") or ""), str(row.get("session_id") or ""), "assistant"))


def assistant_retier(
    engine: Any, tenant_id: str, *, branch: str = "main", apply: bool = False, actor: str = "operator",
) -> dict[str, Any]:
    target = turn_trust_tier("assistant")
    rows = list(_scan(engine, tenant_id, branch))
    ratified = {
        (row.get("metadata") or {}).get("quoted_from_cid") for row in rows
        if row.get("source_type") == "ratified-proposal" and not row.get("erased") and row.get("retired_at") is None
    }
    candidates: list[dict[str, Any]] = []
    skipped: Counter[str] = Counter()
    for row in rows:
        if not _captured_assistant_turn(tenant_id, row) or int(row["trust_tier"]) == target:
            continue
        if (row.get("metadata") or {}).get("quarantine_reason") or is_write_tainted(row.get("capability_tags")):
            skipped["quarantined"] += 1
        elif int(row["trust_tier"]) < target and row["cid"] in ratified:
            skipped["user_ratified"] += 1
        else:
            candidates.append(row)
    changes = Counter(f"{row['trust_tier']}->{target}" for row in candidates)
    applied: list[str] = []
    failures: list[str] = []
    if apply:
        for row in candidates:
            ok = engine.retier_evidence_trust(
                tenant_id, row["cid"], target, branch=branch, expected_trust_tier=int(row["trust_tier"]),
                actor=actor, source=REQUESTED_BY, reason=f"turn_trust_tier:assistant:{row['source_type']}",
            )
            (applied if ok else failures).append(row["cid"])
    return {
        "ok": not failures,
        "tenant_id": tenant_id,
        "branch": branch,
        "apply": apply,
        "target_trust_tier": target,
        "candidate_count": len(candidates),
        "by_change": dict(sorted(changes.items())),
        "by_source_type": dict(sorted(Counter(row["source_type"] for row in candidates).items())),
        "sample_ids": [row["cid"] for row in candidates[:_SAMPLE]],
        "skipped": dict(sorted(skipped.items())),
        "applied_count": len(applied),
        "failures": failures,
    }

"""Shared, isolated records for the prospective memory contracts."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from mnemosyne.engine import Evidence, Intention, TriggerEvaluationContext

TENANT_ID = "tenant-prospective"
USER_ID = "user-prospective"
AGENT_ID = "agent-prospective"
EVALUATED_AT = datetime(2026, 7, 16, 12, tzinfo=UTC)


def trigger_context(
    tenant_id: str = TENANT_ID, *, infrastructure_available: bool = True,
    events: list[dict[str, Any]] | None = None, conditions: dict[str, dict[str, Any]] | None = None,
) -> TriggerEvaluationContext:
    """Default only missing tenant IDs so cross-tenant tests keep their explicit values."""
    return TriggerEvaluationContext(
        infrastructure_available=infrastructure_available, tenant_id=tenant_id,
        events=[{**event, "tenant_id": event.get("tenant_id", tenant_id)} for event in events or ()],
        conditions={
            key: {**row, "tenant_id": row.get("tenant_id", tenant_id)} for key, row in (conditions or {}).items()
        },
    )


def originating_episode(
    engine, *, tenant_id=TENANT_ID, user_id=USER_ID, agent_id=AGENT_ID,
    trust_tier=2, capability_tags=None, branch="main",
) -> str:
    return engine.append_evidence(Evidence(
        tenant_id, user_id, agent_id, "episode", "Remind me to submit the report.",
        source_identity="conversation:prospective-memory-contract", trust_tier=trust_tier,
        capability_tags=capability_tags or ["prospective-memory"], access_policy={"tenant": tenant_id},
    ), branch=branch)


def intention(evidence_id: str, due_at: datetime, **overrides: Any) -> Intention:
    """Make a fresh exact-time reminder. Keep malformed overrides intact for rejection tests."""
    return Intention(**{
        "intention_id": "intention-submit-report", "tenant_id": TENANT_ID, "user_id": USER_ID,
        "agent_id": AGENT_ID,
        "trigger_type": "exact_time", "trigger_expression": {"at": due_at.isoformat()}, "due_at": due_at,
        "action": {"type": "remind", "message": "Submit the report."}, "evidence_ids": [evidence_id],
        "status": "scheduled", "priority": "normal", "dependencies": [], "reschedule_history": [],
        "cancellation_state": None, **overrides,
    })

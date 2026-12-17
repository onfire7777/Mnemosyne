"""Shared working-memory validation, snapshot, and audit-diff helpers."""

from __future__ import annotations

import copy
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from mnemosyne._measurements import measurement
from mnemosyne.access_policy import (
    apply_record_redactions, apply_text_redactions, may_read_item, merge_access_policies, validate_access_policy,
)
from mnemosyne.cid_lists import JSON_LISTS, JSON_MAPS
from mnemosyne.ids import content_cid, stable_uuid
from mnemosyne.security import TrustTier

_WORKING_MEMORY_KINDS = {
    "active_goal",
    "current_plan",
    "active_constraint",
    "constraint",
    "unresolved_question",
    "tool_result",
    "recent_tool_result",
    "intermediate_conclusion",
    # One spoken or written turn of a live conversation - what was just said,
    # by whom - so an agent's short-term memory of a dialogue can live here
    # rather than in a context window of its own.
    "conversation_turn",
}

PINNED_WORKING_KINDS: frozenset[str] = frozenset(
    {"active_goal", "active_constraint", "current_plan"}
)

_JSON_ATOMS = frozenset({str, bool, int, type(None)})


def normalize_working_json(value: Any, *, path: str) -> Any:
    """Detach validated JSON without invoking a caller's copy protocol."""
    kind = type(value)
    if kind in _JSON_ATOMS:
        return value
    if kind is float:
        if not math.isfinite(value):
            raise ValueError(f"{path} must contain finite JSON numbers")
        return value
    if kind in JSON_MAPS:
        row = value.copy()
        for key, item in row.items():
            if type(key) is not str:
                raise ValueError(f"{path} keys must be strings")
            if type(item) not in _JSON_ATOMS:
                row[key] = normalize_working_json(item, path=f"{path}.{key}")
        return row
    if kind in JSON_LISTS:
        return [
            item if type(item) in _JSON_ATOMS else normalize_working_json(item, path=f"{path}[{i}]")
            for i, item in enumerate(value)
        ]
    raise ValueError(f"{path} must contain JSON data only")


def select_working_items(
    items: list[Any],
    *,
    kinds: list[str] | None = None,
    limit: int | None = None,
) -> list[Any]:
    """Narrow an already scoped, newest-first list of working items.

    ``kinds`` keeps only items of those kinds; ``limit`` keeps the first
    ``limit`` of what is left, which are the newest because every backend's
    ``list_working`` answers in the shared created-desc/id order. With neither,
    the list comes back as it went in. Shared by every backend so the reading
    rule cannot differ between them.
    """

    selected = list(items)
    if kinds is not None:
        if isinstance(kinds, (str, bytes)) or not isinstance(
            kinds, (list, tuple, set, frozenset)
        ):
            raise ValueError("kinds must be a list of working-memory kinds")
        wanted: set[str] = set()
        for kind in kinds:
            if type(kind) is not str or kind not in _WORKING_MEMORY_KINDS:
                raise ValueError(f"unsupported working-memory kind: {kind!r}")
            wanted.add(kind)
        selected = [item for item in selected if getattr(item, "kind", None) in wanted]
    if limit is not None:
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        selected = selected[:limit]
    return selected


class WorkingItemExists(ValueError):
    """A working item ID is occupied, possibly by an inactive item."""


@dataclass(slots=True)
class WorkingMemoryItem:
    """A bounded, data-only item in the local working-memory plane."""

    item_id: str
    tenant_id: str
    session_id: str
    user_id: str
    agent_id: str
    kind: str
    task_id: str
    content: str
    created_at: datetime
    expires_at: datetime
    evidence_ids: list[str]
    trust_tier: int = 0
    access_policy: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    capability_tags: list[str] = field(default_factory=list)
    sensitivity: int = 0
    salience: float = 0.5
    access_count: int = 0
    last_accessed_at: datetime | None = None
    # Lifecycle state is intentionally excluded from value identity: callers
    # can retain the item submitted to put_working while expiry returns its
    # transitioned detached copy.
    status: Literal["active", "expired"] = field(default="active", compare=False)
    expired_at: datetime | None = field(default=None, compare=False)
    superseded_by: str | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        for name in (
            "item_id",
            "tenant_id",
            "session_id",
            "user_id",
            "agent_id",
            "task_id",
        ):
            value = getattr(self, name)
            if type(value) is not str or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if type(self.kind) is not str or self.kind not in _WORKING_MEMORY_KINDS:
            raise ValueError(f"unsupported working-memory kind: {self.kind!r}")
        if type(self.content) is not str or not self.content.strip():
            raise ValueError("content must be a non-empty string")
        for name in ("created_at", "expires_at"):
            value = getattr(self, name)
            if not isinstance(value, datetime) or value.tzinfo is None:
                raise ValueError(f"{name} must be timezone-aware")
        created_at = self.created_at.astimezone(UTC)
        expires_at = self.expires_at.astimezone(UTC)
        if expires_at <= created_at:
            raise ValueError("expires_at must be after created_at")
        if expires_at - created_at > timedelta(hours=24):
            raise ValueError("working-memory TTL must not exceed 24 hours")
        self.created_at = created_at
        self.expires_at = expires_at

        if type(self.evidence_ids) is not list or not self.evidence_ids:
            raise ValueError("evidence_ids must contain originating evidence")
        if any(type(item) is not str or not item.strip() for item in self.evidence_ids):
            raise ValueError("evidence_ids must contain non-empty strings")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("evidence_ids must not contain duplicates")
        self.evidence_ids = self.evidence_ids.copy()
        if type(self.trust_tier) is not int or isinstance(self.trust_tier, bool):
            raise ValueError("trust_tier must be an integer")
        if (
            not int(TrustTier.DIRECT_USER)
            <= self.trust_tier
            <= int(TrustTier.UNTRUSTED_EXTERNAL)
        ):
            raise ValueError("trust_tier is out of range")
        for name in ("access_policy", "metadata"):
            value = getattr(self, name)
            if type(value) not in JSON_MAPS:
                raise ValueError(f"{name} must be a JSON object")
            setattr(self, name, normalize_working_json(value, path=name))
        self.access_policy = validate_access_policy(
            self.access_policy,
            tenant_id=self.tenant_id,
            location="working_memory.access_policy",
        )
        if type(self.capability_tags) is not list or any(
            type(tag) is not str or not tag.strip() for tag in self.capability_tags
        ):
            raise ValueError("capability_tags must be a list of non-empty strings")
        if len(set(self.capability_tags)) != len(self.capability_tags):
            raise ValueError("capability_tags must not contain duplicates")
        self.capability_tags = self.capability_tags.copy()
        if type(self.sensitivity) is not int or isinstance(self.sensitivity, bool):
            raise ValueError("sensitivity must be an integer")
        if self.sensitivity < 0:
            raise ValueError("sensitivity must not be negative")

        if (
            type(self.salience) not in {int, float}
            or isinstance(self.salience, bool)
            or not math.isfinite(float(self.salience))
        ):
            raise ValueError("salience must be a finite float")
        if not (0.0 <= float(self.salience) <= 1.0):
            raise ValueError("salience must be between 0.0 and 1.0")
        self.salience = float(self.salience)

        if (
            type(self.access_count) is not int
            or isinstance(self.access_count, bool)
            or self.access_count < 0
        ):
            raise ValueError("access_count must be a non-negative integer")

        if self.last_accessed_at is not None:
            if (
                not isinstance(self.last_accessed_at, datetime)
                or self.last_accessed_at.tzinfo is None
            ):
                raise ValueError("last_accessed_at must be timezone-aware")
            self.last_accessed_at = self.last_accessed_at.astimezone(UTC)
            if self.last_accessed_at < self.created_at:
                raise ValueError("last_accessed_at cannot precede created_at")
            if self.last_accessed_at > self.expires_at:
                raise ValueError("last_accessed_at cannot exceed expires_at")

        if self.superseded_by is not None:
            if type(self.superseded_by) is not str or not self.superseded_by.strip():
                raise ValueError("superseded_by must be a non-empty string")
        if type(self.status) is not str or self.status not in {"active", "expired"}:
            raise ValueError("status must be active or expired")
        if self.expired_at is not None:
            if (
                not isinstance(self.expired_at, datetime)
                or self.expired_at.tzinfo is None
            ):
                raise ValueError("expired_at must be timezone-aware")
            self.expired_at = self.expired_at.astimezone(UTC)
        if self.status == "active" and self.expired_at is not None:
            raise ValueError("active working-memory items cannot have expired_at")
        if self.status == "expired" and self.expired_at is None:
            raise ValueError("expired working-memory items require expired_at")
        if self.status == "active" and self.superseded_by is not None:
            raise ValueError("active working-memory items cannot have superseded_by")

    def to_dict(self) -> dict[str, Any]:
        return {
            **working_snapshot(self),
            "status": self.status,
            "expired_at": self.expired_at.isoformat() if self.expired_at else None,
            "superseded_by": self.superseded_by,
        }

    @classmethod
    def from_dict(cls, row: dict[str, Any]) -> WorkingMemoryItem:
        if type(row) is not dict:
            raise ValueError("stored working-memory item must be a JSON object")
        return cls(**parse_working_times(row.copy()))


def parse_working_times(parsed: dict[str, Any]) -> dict[str, Any]:
    """Decode timestamps on an owned row, before the working item validates them."""
    for name in ("created_at", "expires_at", "expired_at", "last_accessed_at"):
        value = parsed.get(name)
        if value is not None:
            if type(value) is not str:
                raise ValueError(f"stored working-memory {name} must be ISO-8601")
            try:
                parsed[name] = datetime.fromisoformat(value)
            except ValueError as exc:
                raise ValueError(
                    f"stored working-memory {name} must be ISO-8601"
                ) from exc
    return parsed


def working_datetime(value: Any, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"working-memory {field_name} must be timezone-aware")
    return value.astimezone(UTC)


_WORKING_FIELDS = tuple(field.name for field in fields(WorkingMemoryItem))
_LIFECYCLE_FIELDS = {"status", "expired_at", "superseded_by"}


def working_values(item: WorkingMemoryItem) -> dict[str, Any]:
    """Shallow projection of an already validated, privately owned item."""
    return {name: getattr(item, name) for name in _WORKING_FIELDS}


def working_payload(item: Any) -> dict[str, Any]:
    """Revalidate mutable caller input and detach its containers at the write boundary."""
    values = {name: getattr(item, name, None) for name in _WORKING_FIELDS}
    return working_values(WorkingMemoryItem(**values))


def _working_field(item_or_values: WorkingMemoryItem | Mapping[str, Any], name: str, default: Any = None) -> Any:
    if isinstance(item_or_values, Mapping):
        return item_or_values.get(name, default)
    return getattr(item_or_values, name, default)


WORKING_SOURCE_FIELDS = (
    "user_id", "session_id", "erased", "retired_at", "trust_tier",
    "capability_tags", "sensitivity", "access_policy",
)


def working_provenance(
    item: WorkingMemoryItem, sources: Mapping[str, dict[str, Any]], max_trust_tier: int,
    *, normalize_tags: bool = True, owner: tuple[str, str] | None = None, stored: bool = False,
) -> tuple[int, list[str], int, dict[str, Any]]:
    """Derive one item's restrictions from its exact sources. Never share decisions."""
    tenant = item.tenant_id
    user, session = owner or (item.user_id, item.session_id)
    tier = item.trust_tier
    if tier > max_trust_tier:
        raise PermissionError("working item exceeds the working write trust ceiling")
    sensitivity = item.sensitivity
    tags = set(item.capability_tags)
    policies = [item.access_policy]
    for cid in item.evidence_ids:
        row = sources.get(cid)
        if row is None:
            raise ValueError(f"evidence {cid!r} is missing or outside the working tenant")
        if row["erased"]:
            raise ValueError(f"evidence {cid!r} is erased")
        if not stored and row["retired_at"] is not None:
            raise ValueError(f"evidence {cid!r} is retired")
        if (row["user_id"] is None or str(row["user_id"]) != user
                or row.get("external_user_id") not in (None, item.user_id)):
            raise ValueError("working item user must match originating evidence")
        if (row["session_id"] is None or str(row["session_id"]) != session
                or row.get("external_session_id") not in (None, item.session_id)):
            raise ValueError("working item session must match originating evidence")
        source_tier = row["trust_tier"]
        if type(source_tier) is not int:
            raise ValueError("originating evidence trust tier is invalid")
        if not TrustTier.DIRECT_USER <= source_tier <= TrustTier.UNTRUSTED_EXTERNAL:
            raise ValueError("originating evidence trust tier is out of range")
        if source_tier > max_trust_tier:
            raise PermissionError("originating evidence exceeds the working write trust ceiling")
        source_tags = row["capability_tags"]
        if type(source_tags) not in JSON_LISTS or any(
            type(tag) is not str or not tag.strip() for tag in source_tags
        ):
            raise ValueError("originating evidence capability tags are invalid")
        if type(row["sensitivity"]) is not int:
            raise ValueError("originating evidence sensitivity is invalid")
        if row["sensitivity"] < 0:
            raise ValueError("originating evidence sensitivity is negative")
        tier = max(tier, source_tier)
        sensitivity = max(sensitivity, row["sensitivity"])
        tags.update(source_tags)
        policies.append(row["access_policy"])

    # merge_access_policies validates each nonempty policy. Do not let a
    # malformed falsey object bypass validation as if it were an empty policy.
    for policy in policies:
        if policy is not None and not isinstance(policy, Mapping):
            raise ValueError("working-memory source access_policy must be a JSON object")
    policy = merge_access_policies(policies, tenant_id=tenant)
    if normalize_tags:
        tags = {tag.strip().lower() for tag in tags}
    capabilities = sorted(tags)
    return tier, capabilities, sensitivity, policy


def working_replacements(
    item: WorkingMemoryItem, rows: Iterable[WorkingMemoryItem], target: str | None,
) -> list[WorkingMemoryItem]:
    """Select under the write lock. A session can contain several independent tasks."""
    matches = [
        row for row in rows
        if row.status == "active" and row.tenant_id == item.tenant_id and row.session_id == item.session_id
        and row.user_id == item.user_id and row.agent_id == item.agent_id and row.task_id == item.task_id
        and row.metadata.get("branch") == item.metadata.get("branch")
        and (row.kind == item.kind if target is None else row.item_id == target)
    ]
    if target is not None and not matches:
        raise KeyError(f"working item to supersede {target!r} not found in session")
    return sorted(matches, key=lambda row: (-row.created_at.timestamp(), row.item_id))


@dataclass(slots=True)
class WorkingReader:
    """Apply a verified session's read rules to the projection itself."""

    context: Mapping[str, Any]
    max_sensitivity: int

    def project(self, item: WorkingMemoryItem, *, raw: bool = True) -> WorkingMemoryItem | None:
        if item.tenant_id != self.context.get("tenant_id") or item.user_id != self.context.get("user_id"):
            return None
        decision = may_read_item(
            item_tenant_id=item.tenant_id, sensitivity=item.sensitivity, access_policy=item.access_policy,
            context=self.context, policy_max_sensitivity=self.max_sensitivity,
        )
        if not decision.allowed or (raw and decision.redacted):
            return None
        if not decision.redacted:
            return item
        return replace(
            item, content=apply_text_redactions(item.content, item.access_policy, decision)[0],
            metadata=apply_record_redactions(item.metadata, item.access_policy, decision)[0],
        )


@dataclass(slots=True)
class WorkingSources:
    """One batch of source rows. Derive permissions separately for every owned item."""

    rows: Mapping[str, dict[str, Any]]
    ceiling: int
    backend: Literal["local", "sqlite", "postgres"]

    def refresh(self, item: WorkingMemoryItem, *, stored: bool = True) -> bool:
        owner = None
        if self.backend == "postgres":
            owner = stable_uuid("user", item.user_id), stable_uuid("session", item.session_id)
        item.trust_tier, item.capability_tags, item.sensitivity, item.access_policy = working_provenance(
            item, self.rows, self.ceiling, normalize_tags=self.backend != "sqlite",
            owner=owner, stored=stored,
        )
        # A retired source hides the projection. Still validate all sources and
        # permit an audited sweep. Missing or erased evidence remains an error.
        return not stored or all(self.rows[cid]["retired_at"] is None for cid in item.evidence_ids)

    def prepare(
        self, item: WorkingMemoryItem, replaced: list[WorkingMemoryItem], evicted: list[WorkingMemoryItem],
        target: str | None, reader: WorkingReader | None,
    ) -> list[str]:
        self.refresh(item, stored=False)
        replaced[:] = [old for old in replaced
                       if self.refresh(old) and (reader is None or reader.project(old) is not None)]
        if target is not None and not replaced:
            raise KeyError(f"working item to supersede {target!r} not found in session")
        superseded = []
        for old in replaced:
            superseded.append(old.item_id)
            old.superseded_by = item.item_id
            old.metadata = {**old.metadata, "superseded_by": item.item_id}
        if superseded:
            item.metadata["supersedes"] = superseded
        for old in evicted:
            self.refresh(old)
            old.metadata = {**old.metadata, "evicted": True, "eviction_reason": "capacity"}
        for old in (*replaced, *evicted):
            old.status, old.expired_at = "expired", item.created_at
        return superseded


def working_touch(
    item: WorkingMemoryItem, clock: datetime, salience: float | None,
    salience_delta: float | None, extend_ttl_seconds: float | None,
) -> bool:
    """Update a detached item only while live. A delayed sweep must not extend its lifetime."""
    age = clock - item.created_at
    if age < timedelta(0) or age >= timedelta(days=1) or clock > item.expires_at:
        return False
    expires = item.expires_at
    extension = measurement(extend_ttl_seconds, float) if extend_ttl_seconds is not None else 0.0
    if extension > 0:
        remaining = min(timedelta(days=1) - age, datetime.max.replace(tzinfo=UTC) - clock)
        expires = max(expires, clock + timedelta(seconds=min(extension, remaining.total_seconds())))
    if clock >= expires:
        return False
    if salience is None:
        salience = item.salience + (measurement(salience_delta, float) if salience_delta is not None else 0.0)
    else:
        salience = measurement(salience, float)
    item.access_count += 1
    item.last_accessed_at = max(item.last_accessed_at, clock) if item.last_accessed_at else clock
    item.salience = min(1.0, max(0.0, salience))
    item.expires_at = expires
    return True


def working_touch_receipt(item: WorkingMemoryItem, clock: datetime, *, include_clock: bool = False) -> dict[str, Any]:
    """Preserve existing audit IDs. Only PostgreSQL includes the last access time in the ID."""
    assert item.last_accessed_at is not None
    last = item.last_accessed_at.isoformat()
    key = dict(tenant_id=item.tenant_id, session_id=item.session_id, item_id=item.item_id, access_count=item.access_count)
    diff = dict(key, last_accessed_at=last, salience=item.salience, expires_at=item.expires_at.isoformat(), status="active")
    if include_clock:
        key["clock"] = last
    return dict(actor=item.agent_id, op="touch_working", target_id=item.item_id, diff=diff, source="working_memory",
                trust_tier=item.trust_tier, capability_tags=item.capability_tags, occurred_at=clock,
                event_id=content_cid("working_memory_audit", {**key, "op": "touch_working"}))


def working_snapshot(item_or_values: WorkingMemoryItem | Mapping[str, Any]) -> dict[str, Any]:
    values = working_values(item_or_values) if isinstance(item_or_values, WorkingMemoryItem) else item_or_values
    result = {name: values.get(name) for name in _WORKING_FIELDS if name not in _LIFECYCLE_FIELDS}
    for name in ("created_at", "expires_at", "last_accessed_at"):
        if isinstance(result[name], datetime):
            result[name] = result[name].isoformat()
    result["evidence_ids"] = list(values.get("evidence_ids", []))
    result["capability_tags"] = list(values.get("capability_tags", []))
    result["salience"] = float(values.get("salience", 0.5))
    result["access_count"] = int(values.get("access_count", 0))
    for name in ("access_policy", "metadata"):
        result[name] = copy.deepcopy(values.get(name, {}))
    return result


def working_audit_diff(
    item_or_values: WorkingMemoryItem | Mapping[str, Any],
    *,
    status: str,
    sweep: datetime | None = None,
    digest_key: str = "working_item_digest",
    redact_evidence_ids: bool = False,
    include_item_metadata: bool = True,
) -> dict[str, Any]:
    snapshot = working_snapshot(item_or_values)
    evidence_ids = snapshot["evidence_ids"]
    tenant_id, session_id, item_id = (snapshot[k] for k in ("tenant_id", "session_id", "item_id"))
    diff: dict[str, Any] = {
        digest_key: content_cid("working_memory", snapshot),
        "tenant_id": tenant_id,
        "session_id": session_id,
        "item_id": item_id,
        "deadline": snapshot["expires_at"],
        "status": status,
    }
    if include_item_metadata:
        diff.update((key, snapshot[key]) for key in ("task_id", "kind", "created_at", "expires_at"))
    if redact_evidence_ids:
        diff["evidence_ref_digest"] = content_cid(
            "working_memory_evidence_refs",
            {
                "tenant_id": tenant_id,
                "session_id": session_id,
                "item_id": item_id,
                "evidence_ids": evidence_ids,
            },
        )
        diff["evidence_count"] = len(evidence_ids)
    else:
        diff["evidence_ids"] = evidence_ids
    if sweep is not None:
        diff["sweep"] = sweep.isoformat()
    return diff


def working_event_id(
    item_or_values: WorkingMemoryItem | Mapping[str, Any], op: str, **extra: Any,
) -> str:
    return content_cid(
        "working_memory_audit",
        {
            "tenant_id": _working_field(item_or_values, "tenant_id"),
            "session_id": _working_field(item_or_values, "session_id"),
            "item_id": _working_field(item_or_values, "item_id"),
            "op": op, **extra,
        },
    )


def working_receipt(
    item: WorkingMemoryItem, backend: Literal["local", "sqlite", "postgres"], *,
    incoming: WorkingMemoryItem | None = None, evicted: bool = False,
    superseded: list[str] | None = None,
) -> dict[str, Any]:
    """Keep persisted receipt identities and redaction formats stable across upgrades."""
    postgres, sqlite = backend == "postgres", backend == "sqlite"
    sweep = item.expired_at
    diff = working_audit_diff(
        item, status=item.status, sweep=sweep, redact_evidence_ids=postgres,
        digest_key="working_digest" if sqlite else "working_item_digest",
        include_item_metadata=not sqlite,
    )
    op = "expire_working" if sweep else "put_working"
    actor = incoming.agent_id if incoming else item.agent_id
    if evicted:
        diff["reason"] = "capacity_eviction"
        event_id = working_event_id(item, op, reason=diff["reason"])
    elif item.superseded_by is not None:
        diff["superseded_by"] = item.superseded_by
        suffix = {"superseded_by": item.superseded_by} if postgres else {}
        event_id = working_event_id(item, "replace_working_supersede", **suffix)
    elif sqlite:
        event_id = content_cid(op, {
            k: diff[k] for k in ("tenant_id", "session_id", "item_id", "deadline", "sweep")
        } if sweep else working_snapshot(item))
    else:
        if sweep and postgres:
            actor = "working_memory_sweeper"
        event_id = working_event_id(item, op)
    if superseded:
        diff["supersedes"] = superseded.copy()
    return dict(actor=actor, op=op, target_id=item.item_id, diff=diff, source="working_memory",
                trust_tier=item.trust_tier, capability_tags=item.capability_tags, event_id=event_id,
                occurred_at=sweep or item.created_at)

"""Shared working-memory validation, snapshot, and audit-diff helpers."""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from mnemosyne.access_policy import validate_access_policy
from mnemosyne.ids import content_cid
from mnemosyne.models import dt_to_json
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

_WORKING_FIELDS = (
    "item_id",
    "tenant_id",
    "session_id",
    "user_id",
    "agent_id",
    "kind",
    "task_id",
    "content",
    "created_at",
    "expires_at",
    "evidence_ids",
    "trust_tier",
    "access_policy",
    "metadata",
    "capability_tags",
    "sensitivity",
    "salience",
    "access_count",
    "last_accessed_at",
    "status",
    "expired_at",
    "superseded_by",
)


def normalize_working_json(value: Any, *, path: str) -> Any:
    """Return a plain JSON value without invoking caller-defined copy hooks."""

    if value is None or type(value) in {bool, int, str}:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError(f"{path} must contain finite JSON numbers")
        return value
    if type(value) is list:
        return [
            normalize_working_json(item, path=f"{path}[{index}]")
            for index, item in enumerate(value)
        ]
    if type(value) is dict:
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError(f"{path} keys must be strings")
            normalized[key] = normalize_working_json(item, path=f"{path}.{key}")
        return normalized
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
            if type(value) is not dict:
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
            "item_id": self.item_id,
            "tenant_id": self.tenant_id,
            "session_id": self.session_id,
            "user_id": self.user_id,
            "agent_id": self.agent_id,
            "kind": self.kind,
            "task_id": self.task_id,
            "content": self.content,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "evidence_ids": list(self.evidence_ids),
            "trust_tier": self.trust_tier,
            "access_policy": copy.deepcopy(self.access_policy),
            "metadata": copy.deepcopy(self.metadata),
            "capability_tags": list(self.capability_tags),
            "sensitivity": self.sensitivity,
            "salience": self.salience,
            "access_count": self.access_count,
            "last_accessed_at": self.last_accessed_at.isoformat()
            if self.last_accessed_at
            else None,
            "status": self.status,
            "expired_at": self.expired_at.isoformat() if self.expired_at else None,
            "superseded_by": self.superseded_by,
        }

    @classmethod
    def from_dict(cls, row: dict[str, Any]) -> WorkingMemoryItem:
        if type(row) is not dict:
            raise ValueError("stored working-memory item must be a JSON object")
        parsed = copy.deepcopy(row)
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
        parsed.setdefault("salience", 0.5)
        parsed.setdefault("access_count", 0)
        parsed.setdefault("last_accessed_at", None)
        parsed.setdefault("superseded_by", None)
        return cls(**parsed)


def working_datetime(value: Any, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"working-memory {field_name} must be timezone-aware")
    return value.astimezone(UTC)


def working_payload(item: Any) -> dict[str, Any]:
    """Validate and canonicalize a WorkingMemoryItem (or item-like object) for SQL."""
    values = {name: getattr(item, name, None) for name in _WORKING_FIELDS}
    for name in (
        "item_id",
        "tenant_id",
        "session_id",
        "user_id",
        "agent_id",
        "kind",
        "task_id",
        "content",
    ):
        if type(values[name]) is not str or not values[name].strip():
            raise ValueError(f"working-memory {name} must be a non-empty string")
    if type(values["kind"]) is not str or values["kind"] not in _WORKING_MEMORY_KINDS:
        raise ValueError(f"unsupported working-memory kind: {values['kind']!r}")
    created_at = working_datetime(values["created_at"], "created_at")
    expires_at = working_datetime(values["expires_at"], "expires_at")
    if expires_at <= created_at:
        raise ValueError("working-memory expires_at must be after created_at")
    if expires_at - created_at > timedelta(hours=24):
        raise ValueError("working-memory TTL cannot exceed 24 hours")
    status = values["status"]
    if type(status) is not str or status not in {"active", "expired"}:
        raise ValueError(f"unsupported working-memory status: {status!r}")
    expired_at = values["expired_at"]
    if expired_at is not None:
        expired_at = working_datetime(expired_at, "expired_at")
    if status == "active" and expired_at is not None:
        raise ValueError("active working-memory items cannot have expired_at")
    if status == "expired" and expired_at is None:
        raise ValueError("expired working-memory items require expired_at")
    evidence_ids = values["evidence_ids"]
    if type(evidence_ids) is not list or not evidence_ids:
        raise ValueError(
            "working-memory evidence_ids must contain originating evidence"
        )
    if any(type(cid) is not str or not cid.strip() for cid in evidence_ids):
        raise ValueError("working-memory evidence_ids must contain non-empty strings")
    if len(set(evidence_ids)) != len(evidence_ids):
        raise ValueError("working-memory evidence_ids must not contain duplicates")
    trust_tier = values["trust_tier"]
    if type(trust_tier) is not int or isinstance(trust_tier, bool):
        raise ValueError("working-memory trust_tier must be an integer")
    if (
        not int(TrustTier.DIRECT_USER)
        <= trust_tier
        <= int(TrustTier.UNTRUSTED_EXTERNAL)
    ):
        raise ValueError("working-memory trust_tier is out of range")
    capability_tags = values["capability_tags"] or []
    if type(capability_tags) is not list or any(
        type(tag) is not str or not tag.strip() for tag in capability_tags
    ):
        raise ValueError(
            "working-memory capability_tags must be a list of non-empty strings"
        )
    if len(set(capability_tags)) != len(capability_tags):
        raise ValueError("working-memory capability_tags must not contain duplicates")
    sensitivity = values["sensitivity"]
    if type(sensitivity) is not int or isinstance(sensitivity, bool) or sensitivity < 0:
        raise ValueError("working-memory sensitivity must be a non-negative integer")

    salience = values.get("salience", 0.5)
    if (
        type(salience) not in {int, float}
        or isinstance(salience, bool)
        or not math.isfinite(float(salience))
    ):
        raise ValueError("working-memory salience must be a finite float")
    if not (0.0 <= float(salience) <= 1.0):
        raise ValueError("working-memory salience must be between 0.0 and 1.0")
    salience = float(salience)

    access_count = values.get("access_count", 0)
    if (
        type(access_count) is not int
        or isinstance(access_count, bool)
        or access_count < 0
    ):
        raise ValueError("working-memory access_count must be a non-negative integer")

    last_accessed_at = values.get("last_accessed_at")
    if last_accessed_at is not None:
        last_accessed_at = working_datetime(last_accessed_at, "last_accessed_at")
        if last_accessed_at < created_at:
            raise ValueError(
                "working-memory last_accessed_at cannot precede created_at"
            )
        if last_accessed_at > expires_at:
            raise ValueError("working-memory last_accessed_at cannot exceed expires_at")

    superseded_by = values.get("superseded_by")
    if superseded_by is not None:
        if type(superseded_by) is not str or not superseded_by.strip():
            raise ValueError("working-memory superseded_by must be a non-empty string")
    if status == "active" and superseded_by is not None:
        raise ValueError("active working-memory items cannot have superseded_by")

    access_policy = validate_access_policy(
        values["access_policy"],
        tenant_id=values["tenant_id"],
        location="working_memory.access_policy",
    )
    norm_evidence_ids = normalize_working_json(
        evidence_ids, path="working_memory.evidence_ids"
    )
    norm_access_policy = normalize_working_json(
        access_policy, path="working_memory.access_policy"
    )
    metadata = normalize_working_json(
        values["metadata"], path="working_memory.metadata"
    )
    if type(norm_evidence_ids) is not list or type(norm_access_policy) is not dict:
        raise ValueError(
            "working-memory evidence_ids and access_policy have invalid JSON shapes"
        )
    if type(metadata) is not dict:
        raise ValueError("working-memory metadata must be a JSON object")
    return {
        **values,
        "created_at": created_at,
        "expires_at": expires_at,
        "expired_at": expired_at,
        "evidence_ids": norm_evidence_ids,
        "trust_tier": trust_tier,
        "access_policy": norm_access_policy,
        "metadata": metadata,
        "capability_tags": list(capability_tags),
        "sensitivity": sensitivity,
        "salience": salience,
        "access_count": access_count,
        "last_accessed_at": last_accessed_at,
        "superseded_by": superseded_by,
    }


def _working_field(item_or_values: WorkingMemoryItem | Mapping[str, Any], name: str, default: Any = None) -> Any:
    if isinstance(item_or_values, Mapping):
        return item_or_values.get(name, default)
    return getattr(item_or_values, name, default)


def working_snapshot(item_or_values: WorkingMemoryItem | Mapping[str, Any]) -> dict[str, Any]:
    created_at = _working_field(item_or_values, "created_at")
    expires_at = _working_field(item_or_values, "expires_at")
    last_accessed_at = _working_field(item_or_values, "last_accessed_at")
    return {
        "item_id": _working_field(item_or_values, "item_id"),
        "tenant_id": _working_field(item_or_values, "tenant_id"),
        "session_id": _working_field(item_or_values, "session_id"),
        "user_id": _working_field(item_or_values, "user_id"),
        "agent_id": _working_field(item_or_values, "agent_id"),
        "kind": _working_field(item_or_values, "kind"),
        "task_id": _working_field(item_or_values, "task_id"),
        "content": _working_field(item_or_values, "content"),
        "created_at": created_at.isoformat() if isinstance(created_at, datetime) else created_at,
        "expires_at": expires_at.isoformat() if isinstance(expires_at, datetime) else expires_at,
        "evidence_ids": copy.deepcopy(list(_working_field(item_or_values, "evidence_ids", []))),
        "trust_tier": _working_field(item_or_values, "trust_tier"),
        "access_policy": copy.deepcopy(_working_field(item_or_values, "access_policy", {})),
        "metadata": copy.deepcopy(_working_field(item_or_values, "metadata", {})),
        "capability_tags": list(_working_field(item_or_values, "capability_tags", [])),
        "sensitivity": _working_field(item_or_values, "sensitivity"),
        "salience": float(_working_field(item_or_values, "salience", 0.5)),
        "access_count": int(_working_field(item_or_values, "access_count", 0)),
        "last_accessed_at": last_accessed_at.isoformat()
        if isinstance(last_accessed_at, datetime)
        else last_accessed_at,
    }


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
    evidence_ids = list(_working_field(item_or_values, "evidence_ids", []))
    tenant_id = _working_field(item_or_values, "tenant_id")
    session_id = _working_field(item_or_values, "session_id")
    item_id = _working_field(item_or_values, "item_id")
    expires_at = _working_field(item_or_values, "expires_at")
    expires_iso = expires_at.isoformat() if isinstance(expires_at, datetime) else expires_at

    diff: dict[str, Any] = {
        digest_key: content_cid("working_memory", snapshot),
        "tenant_id": tenant_id,
        "session_id": session_id,
        "item_id": item_id,
        "deadline": expires_iso,
        "status": status,
    }
    if include_item_metadata:
        created_at = _working_field(item_or_values, "created_at")
        diff["task_id"] = _working_field(item_or_values, "task_id")
        diff["kind"] = _working_field(item_or_values, "kind")
        diff["created_at"] = (
            created_at.isoformat() if isinstance(created_at, datetime) else created_at
        )
        diff["expires_at"] = expires_iso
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
        diff["evidence_ids"] = copy.deepcopy(evidence_ids)
    if sweep is not None:
        diff["sweep"] = sweep.isoformat()
    return diff


def working_event_id(
    item_or_values: WorkingMemoryItem | Mapping[str, Any], op: str
) -> str:
    return content_cid(
        "working_memory_audit",
        {
            "tenant_id": _working_field(item_or_values, "tenant_id"),
            "session_id": _working_field(item_or_values, "session_id"),
            "item_id": _working_field(item_or_values, "item_id"),
            "op": op,
        },
    )


def working_from_payload(payload: dict[str, Any]) -> WorkingMemoryItem:
    return WorkingMemoryItem.from_dict(copy.deepcopy(payload))


def working_from_values(values: dict[str, Any]) -> WorkingMemoryItem:
    payload = working_snapshot(values)
    payload.update(
        {
            "created_at": dt_to_json(values["created_at"]),
            "expires_at": dt_to_json(values["expires_at"]),
            "status": values["status"],
            "expired_at": dt_to_json(values["expired_at"]),
            "superseded_by": values.get("superseded_by"),
        }
    )
    return WorkingMemoryItem.from_dict(payload)

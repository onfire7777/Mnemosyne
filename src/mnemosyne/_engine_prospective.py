"""Shared prospective-memory types, validators, and state-transition helpers."""

from __future__ import annotations

import copy
import math
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from operator import ge, gt, le, lt
from typing import Any, Literal

from mnemosyne._callables import accepts_keywords
from mnemosyne._engine_working_memory import normalize_working_json as _normalize_json_value
from mnemosyne.ids import content_cid, stable_uuid
from mnemosyne.models import Evidence
from mnemosyne.security import is_write_tainted

_TRIGGER_TYPES: frozenset[str] = frozenset(
    {"exact_time", "time_window", "event", "condition", "dependency_completion"}
)

_ORDERING = {"lt": lt, "lte": le, "gt": gt, "gte": ge}
_CONDITION_OPERATORS = frozenset({"eq", "ne", "in", *_ORDERING})


def _parse_aware_iso(value: Any, *, field: str) -> datetime:
    if type(value) is not str:
        raise ValueError(f"{field} must be an ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be ISO-8601") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must be timezone-aware")
    return parsed.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class ProspectiveOperatingPoint:
    """A caller-supplied precision/recall operating point for trigger evaluation.

    There is no constructor, engine, CLI, or MCP default. A caller must supply
    this object on every evaluation; invalid or missing values fail before
    state mutation. The ``threshold`` gates event/condition signal confidence;
    deterministic time/dependency triggers do not trade correctness for
    threshold, but the supplied operating point is still recorded in the
    firing audit.
    """

    operating_point_id: str
    threshold: float
    measured_precision: float
    measured_recall: float
    measurement_cid: str

    def __post_init__(self) -> None:
        for name in ("operating_point_id", "measurement_cid"):
            value = getattr(self, name)
            if type(value) is not str or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        for name in ("threshold", "measured_precision", "measured_recall"):
            value = getattr(self, name)
            if type(value) is not float or not math.isfinite(value):
                raise ValueError(f"{name} must be a finite number expressed as float")
            if not (0.0 <= value <= 1.0):
                raise ValueError(f"{name} must be in [0, 1]")

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in ProspectiveOperatingPoint.__slots__}


_EVENT_KEYS = frozenset({"event_id", "event_type", "occurred_at", "payload", "confidence", "tenant_id"})
_CONDITION_KEYS = frozenset({"value", "observed_at", "confidence", "tenant_id"})


@dataclass(slots=True)
class TriggerEvaluationContext:
    """A data-only, prevalidated context for evaluating due intentions.

    ``events`` is a sequence of JSON objects with ``event_id`` (non-empty,
    unique within context), ``event_type``, ``occurred_at`` (aware ISO-8601),
    ``payload`` (JSON object), and ``confidence`` in [0, 1].
    ``conditions`` maps ``condition_id`` to a JSON object with ``value``,
    ``observed_at`` (aware ISO-8601), and ``confidence`` in [0, 1].
    Malformed, naive-time, cross-tenant, or non-JSON input fails closed.
    """

    infrastructure_available: bool
    tenant_id: str
    events: list[dict[str, Any]]
    conditions: dict[str, dict[str, Any]]

    def __post_init__(self) -> None:
        if type(self.infrastructure_available) is not bool:
            raise ValueError("infrastructure_available must be a bool")
        if type(self.tenant_id) is not str or not self.tenant_id.strip():
            raise ValueError("tenant_id must be a non-empty string")
        events = []
        for at, event in _events(self.tenant_id, self.events):
            event["occurred_at"] = at.isoformat()
            events.append(event)
        self.events = events
        conditions = {}
        for key, at, row in _conditions(self.tenant_id, self.conditions):
            row["observed_at"] = at.isoformat()
            conditions[key] = row
        self.conditions = conditions


def _signal(tenant: str, data: Any, path: str, fields: frozenset[str], timestamp: str):
    if type(data) is not dict:
        raise ValueError(f"{path} must be a JSON object")
    row = _normalize_json_value(data, path=path)
    if not fields.issuperset(row):
        raise ValueError(f"{path} contains unknown keys: {sorted(row.keys() - fields)}")
    owner = row.get("tenant_id")
    if type(owner) is not str or not owner.strip():
        raise ValueError(f"{path}.tenant_id must be a non-empty string")
    if owner != tenant:
        raise ValueError(f"{path}.tenant_id must match context tenant_id")
    at = _parse_aware_iso(row.get(timestamp), field=f"{path}.{timestamp}")
    confidence = row.get("confidence")
    if type(confidence) not in {int, float}:
        raise ValueError(f"{path}.confidence must be a finite number")
    if not 0 <= confidence <= 1:
        raise ValueError(f"{path}.confidence must be in [0, 1]")
    row["confidence"] = float(confidence)
    return at, row


def _events(tenant: str, events: list[dict[str, Any]]):
    if type(events) is not list:
        raise ValueError("events must be a list of JSON objects")
    seen = set()
    for i, data in enumerate(events):
        path = f"events[{i}]"
        at, event = _signal(tenant, data, path, _EVENT_KEYS, "occurred_at")
        for key in ("event_id", "event_type"):
            value = event.get(key)
            if type(value) is not str or not value.strip():
                raise ValueError(f"{path}.{key} must be a non-empty string")
        if event["event_id"] in seen:
            raise ValueError(f"{path}.event_id must be unique within context")
        seen.add(event["event_id"])
        payload = event.get("payload")
        if type(payload) is not dict:
            raise ValueError(f"{path}.payload must be a JSON object")
        if payload.get("tenant_id") is not None and payload["tenant_id"] != tenant:
            raise ValueError(f"{path}.payload tenant_id must match context tenant_id")
        yield at, event


def _conditions(tenant: str, conditions: dict[str, dict[str, Any]]):
    if type(conditions) is not dict:
        raise ValueError("conditions must be a mapping of condition_id -> JSON object")
    for key, observation in conditions.items():
        if type(key) is not str or not key.strip():
            raise ValueError("conditions keys must be non-empty strings")
        path = f"conditions[{key}]"
        at, row = _signal(tenant, observation, path, _CONDITION_KEYS, "observed_at")
        if "value" not in row:
            raise ValueError(f"{path}.value is required")
        yield key, at, row


@dataclass(slots=True)
class Intention:
    """A data-only prospective-memory record evaluated by an explicit clock."""

    intention_id: str
    tenant_id: str
    user_id: str
    agent_id: str
    trigger_type: str
    trigger_expression: dict[str, Any]
    action: dict[str, Any]
    due_at: datetime
    status: str = "scheduled"
    priority: str = "normal"
    dependencies: list[str] = field(default_factory=list)
    reschedule_history: list[dict[str, Any]] = field(default_factory=list)
    cancellation_state: dict[str, Any] | None = None
    evidence_ids: list[str] = field(default_factory=list)
    session_id: str | None = None
    recurrence_policy: dict[str, Any] = field(default_factory=lambda: {"type": "none"})
    recurrence_state: dict[str, Any] = field(default_factory=lambda: {"occurrence": 0})

    def __post_init__(self) -> None:
        for name in ("intention_id", "tenant_id", "user_id", "agent_id"):
            value = getattr(self, name)
            if type(value) is not str or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if (
            type(self.trigger_type) is not str
            or self.trigger_type not in _TRIGGER_TYPES
        ):
            raise ValueError(f"trigger_type must be one of {sorted(_TRIGGER_TYPES)}")
        if type(self.status) is not str or self.status != "scheduled":
            raise ValueError("new intentions must be scheduled")
        if type(self.priority) is not str or not self.priority.strip():
            raise ValueError("priority must be a non-empty string")
        if not isinstance(self.due_at, datetime) or self.due_at.tzinfo is None:
            raise ValueError("due_at must be timezone-aware")
        if type(self.trigger_expression) is not dict:
            raise ValueError("trigger_expression must be a JSON object")
        if type(self.action) is not dict:
            raise ValueError("action must be a JSON object")
        self.trigger_expression = _normalize_json_value(
            self.trigger_expression, path="trigger_expression"
        )
        self.action = _normalize_json_value(self.action, path="action")
        due_at = self.due_at.astimezone(UTC)
        self.due_at = due_at
        self._validate_trigger_expression(due_at)
        if type(self.dependencies) is not list or any(
            type(item) is not str or not item.strip() for item in self.dependencies
        ):
            raise ValueError("dependencies must be a list of non-empty strings")
        if self.dependencies and self.trigger_type != "dependency_completion":
            raise ValueError(
                "dependencies are only valid for dependency_completion triggers"
            )
        if self.trigger_type == "dependency_completion":
            if not self.dependencies:
                raise ValueError(
                    "dependency_completion trigger requires non-empty dependencies"
                )
            if len(set(self.dependencies)) != len(self.dependencies):
                raise ValueError("dependencies must not contain duplicates")
            if self.intention_id in self.dependencies:
                raise ValueError("an intention cannot depend on itself")
        if type(self.reschedule_history) is not list:
            raise ValueError("reschedule_history must be a list of JSON objects")
        normalized_history: list[dict[str, Any]] = []
        for index, item in enumerate(self.reschedule_history):
            if type(item) is not dict:
                raise ValueError("reschedule_history must be a list of JSON objects")
            normalized_history.append(
                _normalize_json_value(item, path=f"reschedule_history[{index}]")
            )
        self.reschedule_history = normalized_history
        if self.cancellation_state is not None:
            raise ValueError("new scheduled intentions cannot have cancellation state")
        if type(self.evidence_ids) is not list or not self.evidence_ids:
            raise ValueError("evidence_ids must contain originating evidence")
        if any(type(item) is not str or not item.strip() for item in self.evidence_ids):
            raise ValueError("evidence_ids must contain non-empty strings")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("evidence_ids must not contain duplicates")
        if self.session_id is not None and (
            type(self.session_id) is not str or not self.session_id.strip()
        ):
            raise ValueError("session_id must be a non-empty string when provided")
        # The other containers are detached while validating their JSON.
        self.dependencies = self.dependencies.copy()
        self.evidence_ids = self.evidence_ids.copy()
        self.recurrence_policy = _normalize_recurrence_policy(self.recurrence_policy)
        self.recurrence_state = _normalize_recurrence_state(self.recurrence_state)
        watermark = self.recurrence_state.get("consumed_signal")
        if watermark is not None:
            expected_key = {"event": "event_id", "condition": "condition_id"}.get(
                self.trigger_type
            )
            if expected_key is None or expected_key not in watermark:
                raise ValueError(
                    "recurrence_state.consumed_signal does not match trigger_type"
                )
        maximum = self.recurrence_policy.get("max_occurrences")
        if maximum is not None and self.recurrence_state["occurrence"] >= maximum:
            raise ValueError(
                "recurrence_state.occurrence must be below max_occurrences"
            )

    def _validate_trigger_expression(self, due_at: datetime) -> None:
        expr = self.trigger_expression
        if self.trigger_type == "exact_time":
            at_raw = expr.get("at")
            if type(at_raw) is not str:
                raise ValueError(
                    "exact_time trigger_expression.at must be an ISO-8601 string"
                )
            trigger_at = _parse_aware_iso(at_raw, field="exact_time.at")
            if trigger_at != due_at:
                raise ValueError(
                    "trigger_expression.at must identify the same instant as due_at"
                )
            self.trigger_expression["at"] = due_at.isoformat()
        elif self.trigger_type == "time_window":
            start_raw = expr.get("start")
            end_raw = expr.get("end")
            if type(start_raw) is not str:
                raise ValueError(
                    "time_window trigger_expression.start must be an ISO-8601 string"
                )
            if type(end_raw) is not str:
                raise ValueError(
                    "time_window trigger_expression.end must be an ISO-8601 string"
                )
            start = _parse_aware_iso(start_raw, field="time_window.start")
            end = _parse_aware_iso(end_raw, field="time_window.end")
            if start >= end:
                raise ValueError("time_window start must precede end")
            if start != due_at:
                raise ValueError(
                    "time_window.start must identify the same instant as due_at"
                )
            self.trigger_expression["start"] = start.isoformat()
            self.trigger_expression["end"] = end.isoformat()
        elif self.trigger_type == "event":
            event_type = expr.get("event_type")
            if type(event_type) is not str or not event_type.strip():
                raise ValueError(
                    "event trigger_expression.event_type must be a non-empty string"
                )
            if "match" not in expr:
                raise ValueError("event trigger_expression.match is required")
            match = expr["match"]
            if type(match) is not dict:
                raise ValueError("event trigger_expression.match must be a JSON object")
        elif self.trigger_type == "condition":
            condition_id = expr.get("condition_id")
            if type(condition_id) is not str or not condition_id.strip():
                raise ValueError(
                    "condition trigger_expression.condition_id must be a non-empty string"
                )
            operator = expr.get("operator")
            if type(operator) is not str or operator not in _CONDITION_OPERATORS:
                raise ValueError(
                    f"condition trigger_expression.operator must be one of "
                    f"{sorted(_CONDITION_OPERATORS)}"
                )
            if "value" not in expr:
                raise ValueError("condition trigger_expression.value is required")
        elif self.trigger_type == "dependency_completion":
            require = expr.get("require")
            if require != "all":
                raise ValueError(
                    "dependency_completion trigger_expression.require must be 'all'"
                )

    def _fields(self) -> dict[str, Any]:
        """Borrow nested fields until the constructor or JSON validator takes ownership."""
        row = {name: getattr(self, name) for name in Intention.__slots__}
        row["due_at"] = self.due_at.isoformat()
        return row

    def _rescheduled_fields(self, due: datetime) -> dict[str, Any]:
        """Move both ends of a window without mutating the stored trigger."""
        row = self._fields()
        row["due_at"] = stamp = due.isoformat()
        if self.trigger_type == "exact_time":
            row["trigger_expression"] = {**self.trigger_expression, "at": stamp}
        elif self.trigger_type == "time_window":
            end = _parse_aware_iso(self.trigger_expression["end"], field="time_window.end")
            row["trigger_expression"] = {
                **self.trigger_expression, "start": stamp, "end": (due + (end - self.due_at)).isoformat(),
            }
        return row

    def to_dict(self) -> dict[str, Any]:
        return _normalize_json_value(self._fields(), path="intention")

    @classmethod
    def from_dict(cls, row: dict[str, Any]) -> Intention:
        if type(row) is not dict:
            raise ValueError("stored intention must be a JSON object")
        status = row.get("status", "scheduled")
        if type(status) is not str or status not in {"scheduled", "cancelled", "fired"}:
            raise ValueError(f"unsupported stored intention status: {status!r}")
        due_at = row.get("due_at")
        if type(due_at) is not str:
            raise ValueError("stored intention due_at must be an ISO-8601 string")
        for key in ("dependencies", "reschedule_history", "evidence_ids"):
            if key in row and type(row[key]) is not list:
                raise ValueError(f"stored intention {key} must be a list")
        cancellation_state = row.get("cancellation_state")
        # __post_init__ validates each JSON value and returns fresh containers.
        # Never deepcopy unchecked fields or invoke a caller's copy protocol.
        record = cls(
            intention_id=row["intention_id"], tenant_id=row["tenant_id"],
            user_id=row["user_id"], agent_id=row["agent_id"],
            trigger_type=row["trigger_type"], trigger_expression=row["trigger_expression"],
            action=row["action"], due_at=datetime.fromisoformat(due_at),
            priority=row.get("priority", "normal"), session_id=row.get("session_id"),
            dependencies=row.get("dependencies", []), evidence_ids=row.get("evidence_ids", []),
            reschedule_history=row.get("reschedule_history", []),
            recurrence_policy=row.get("recurrence_policy", {"type": "none"}),
            recurrence_state=row.get("recurrence_state", {"occurrence": 0}),
        )
        record.status = status
        if status == "cancelled":
            if type(cancellation_state) is not dict:
                raise ValueError("cancelled intentions require cancellation state")
            record.cancellation_state = _normalize_json_value(
                cancellation_state, path="cancellation_state"
            )
            cancelled_by = record.cancellation_state.get("cancelled_by")
            if (
                type(cancelled_by) is not str
                or not cancelled_by.strip()
                or cancelled_by not in {record.user_id, record.agent_id}
            ):
                raise ValueError(
                    "cancelled intention state must identify its owning user or agent"
                )
        elif cancellation_state is not None:
            raise ValueError("only cancelled intentions may carry cancellation state")
        return record


# Bounds due-date arithmetic (~31.7 years) so one oversized interval cannot
# overflow datetime math during firing and poison tenant-wide evaluation.
_MAX_RECURRENCE_INTERVAL_SECONDS = 10**9


def _normalize_recurrence_policy(value: Any) -> dict[str, Any]:
    if type(value) is not dict:
        raise ValueError("recurrence_policy must be a JSON object")
    normalized = _normalize_json_value(value, path="recurrence_policy")
    recurrence_type = normalized.get("type", "none")
    if recurrence_type == "none":
        if set(normalized) - {"type"}:
            raise ValueError("non-recurring policy only accepts type")
        return {"type": "none"}
    if recurrence_type != "interval":
        raise ValueError("recurrence_policy.type must be 'none' or 'interval'")
    seconds = normalized.get("interval_seconds")
    if type(seconds) is not int or seconds <= 0:
        raise ValueError(
            "recurrence_policy.interval_seconds must be a positive integer"
        )
    if seconds > _MAX_RECURRENCE_INTERVAL_SECONDS:
        raise ValueError(
            "recurrence_policy.interval_seconds must not exceed "
            f"{_MAX_RECURRENCE_INTERVAL_SECONDS}"
        )
    maximum = normalized.get("max_occurrences")
    if maximum is not None and (type(maximum) is not int or maximum <= 0):
        raise ValueError("recurrence_policy.max_occurrences must be a positive integer")
    if set(normalized) - {"type", "interval_seconds", "max_occurrences"}:
        raise ValueError("recurrence_policy contains unsupported fields")
    if maximum is None:
        normalized.pop("max_occurrences", None)
    return normalized


def _normalize_recurrence_state(value: Any) -> dict[str, Any]:
    if type(value) is not dict or set(value) - {
        "occurrence",
        "last_evaluated_at",
        "consumed_signal",
        "consumed_signals",
    }:
        raise ValueError("recurrence_state contains unsupported fields")
    occurrence = value.get("occurrence")
    if type(occurrence) is not int or occurrence < 0:
        raise ValueError("recurrence_state.occurrence must be a non-negative integer")
    normalized: dict[str, Any] = {"occurrence": occurrence}
    last_evaluated_at = value.get("last_evaluated_at")
    if last_evaluated_at is not None:
        if type(last_evaluated_at) is not str:
            raise ValueError("recurrence_state.last_evaluated_at must be ISO-8601")
        normalized["last_evaluated_at"] = _parse_aware_iso(
            last_evaluated_at, field="recurrence_state.last_evaluated_at"
        ).isoformat()
    if "consumed_signal" in value and "consumed_signals" in value:
        raise ValueError("recurrence_state contains mixed consumed signal shapes")
    if "consumed_signals" in value:
        if type(value["consumed_signals"]) is not list:
            raise ValueError("recurrence_state.consumed_signals must be a JSON array")
        raw_signals = value["consumed_signals"]
    elif "consumed_signal" in value:
        raw_signals = [value["consumed_signal"]]
    else:
        raw_signals = []
    normalized_signals: list[dict[str, Any]] = []
    signal_shapes: set[str] = set()
    for consumed_signal in raw_signals:
        if type(consumed_signal) is not dict:
            raise ValueError("recurrence_state.consumed_signal is invalid")
        keys = set(consumed_signal)
        if keys == {"event_id"}:
            shape = "legacy_event"
        elif keys == {"event_id", "occurred_at"}:
            shape = "event"
        elif keys == {"condition_id", "observed_at"}:
            shape = "condition"
        else:
            raise ValueError("recurrence_state.consumed_signal is invalid")
        signal_shapes.add(shape)
        normalized_signal = _normalize_json_value(
            consumed_signal, path="recurrence_state.consumed_signal"
        )
        id_key = "event_id" if "event_id" in normalized_signal else "condition_id"
        if (
            type(normalized_signal[id_key]) is not str
            or not normalized_signal[id_key].strip()
        ):
            raise ValueError(f"recurrence_state.consumed_signal.{id_key} is invalid")
        if shape == "legacy_event":
            if last_evaluated_at is None:
                raise ValueError(
                    "legacy event signal requires recurrence_state.last_evaluated_at"
                )
            normalized_signal["occurred_at"] = normalized["last_evaluated_at"]
        else:
            time_key = "occurred_at" if shape == "event" else "observed_at"
            normalized_signal[time_key] = _parse_aware_iso(
                normalized_signal[time_key],
                field=f"recurrence_state.consumed_signal.{time_key}",
            ).isoformat()
        normalized_signals.append(normalized_signal)
    if len(signal_shapes) > 1:
        raise ValueError("recurrence_state consumed signal history is ambiguous")
    if normalized_signals:
        if last_evaluated_at is None:
            raise ValueError(
                "recurrence_state consumed signal requires last_evaluated_at"
            )
        watermark = max(normalized_signals, key=_signal_cursor_key)
        if _signal_cursor_key(watermark)[0] > _parse_aware_iso(
            normalized["last_evaluated_at"], field="recurrence_state.last_evaluated_at"
        ):
            raise ValueError(
                "recurrence_state consumed signal is after last_evaluated_at"
            )
        normalized["consumed_signal"] = watermark
    return normalized


def _signal_cursor_key(signal: dict[str, Any]) -> tuple[datetime, str]:
    if "event_id" in signal:
        return (
            _parse_aware_iso(signal["occurred_at"], field="signal.occurred_at"),
            signal["event_id"],
        )
    return (
        _parse_aware_iso(signal["observed_at"], field="signal.observed_at"),
        signal["condition_id"],
    )


def _authorize_intention_update(
    current: Intention, *, user_id: str, agent_id: str, session_id: str
) -> None:
    if type(session_id) is not str or not session_id.strip():
        raise ValueError("session_id must be a non-empty string")
    # Any agent session of the owner may update a commitment the user stated.
    if user_id != current.user_id or (
        agent_id != current.agent_id and current.action.get("type") != "memory_commitment"
    ):
        raise PermissionError("only the owning user and agent may update an intention")
    if current.session_id is not None and session_id != current.session_id:
        raise PermissionError("intention session does not match authenticated session")


def validate_intention_idempotency_key(key: str | None) -> None:
    if (
        type(key) is not str
        or not 1 <= len(key) <= 128
        or any(not 33 <= ord(char) <= 126 for char in key)
    ):
        raise ValueError(
            "idempotency_key must contain 1-128 printable non-space ASCII characters"
        )


def intention_revision(intention: Intention) -> str:
    """Content revision (ETag), not a monotonic edit counter."""
    return intention_record_revision(intention.to_dict())


def intention_record_revision(record: dict[str, Any]) -> str:
    return content_cid("prospective_intention_state/v1", record)


def _intention_request_receipt(
    current: Intention,
    *,
    operation: str,
    scope: dict[str, str],
    patch: dict[str, Any],
    expected_revision: str | None,
    idempotency_key: str | None,
    previous_diffs: list[dict[str, Any]],
) -> tuple[dict[str, str] | None, bool]:
    """Check a locked current-state precondition or recognize a durable request."""
    if idempotency_key is None and expected_revision is None:
        return None, False
    validate_intention_idempotency_key(idempotency_key)
    if (
        type(expected_revision) is not str
        or len(expected_revision) != 64
        or any(char not in "0123456789abcdef" for char in expected_revision)
    ):
        raise ValueError(
            "expected_revision must be a 64-character lowercase SHA-256 token"
        )
    key_digest = content_cid(
        f"intention_{operation}_key/v1", {**scope, "key": idempotency_key}
    )
    request_digest = content_cid(
        f"intention_{operation}_request/v1",
        {
            **scope,
            "expected_revision": expected_revision,
            **patch,
        },
    )
    field_name = f"{operation}_request"
    matching = [
        diff[field_name]
        for diff in previous_diffs
        if isinstance(diff.get(field_name), dict)
        and diff[field_name].get("key_digest") == key_digest
    ]
    if matching:
        if (
            len(matching) != 1
            or matching[0].get("request_digest") != request_digest
            or set(matching[0]) != {"key_digest", "request_digest", "result_revision"}
            or type(matching[0]["result_revision"]) is not str
            or len(matching[0]["result_revision"]) != 64
            or any(
                char not in "0123456789abcdef"
                for char in matching[0]["result_revision"]
            )
        ):
            raise ValueError(f"intention {operation} idempotency conflict")
        return None, True
    if expected_revision != intention_revision(current):
        raise ValueError("intention revision conflict")
    return {"key_digest": key_digest, "request_digest": request_digest}, False


@dataclass(frozen=True, slots=True, kw_only=True)
class IntentionChange:
    """One owner check, revision check and receipt policy for every locked store."""

    operation: Literal["update", "cancel"]
    actor: str
    session_id: str
    expected_revision: str | None
    idempotency_key: str | None
    owner: str | None = None
    agent_id: str | None = None
    due_at: datetime | None = None
    action: dict[str, Any] | None = None
    recurrence_policy: dict[str, Any] | None = None

    @property
    def audit_op(self) -> str:
        return self.operation + "_intention"

    def prepare(
        self, current: Intention, previous_diffs: list[dict[str, Any]], *, legacy_owner: bool = False,
    ) -> tuple[Intention, dict[str, Any] | None]:
        """Return the detached result and its audit diff, or no diff for a replay."""
        principal = self.actor
        if self.owner is not None and self.owner != current.user_id:
            if not (legacy_owner and stable_uuid("user", self.owner) == current.user_id):
                raise PermissionError("only the authenticated user's intentions may be cancelled")
        if (
            legacy_owner and principal != current.user_id
            and (self.operation == "update" or principal != current.agent_id)
            and isinstance(principal, str) and principal.strip()
            and stable_uuid("user", principal) == current.user_id
        ):
            principal = current.user_id
        scope = dict(tenant_id=current.tenant_id, intention_id=current.intention_id, session_id=self.session_id)
        patch = {}
        if self.operation == "cancel":
            scope["cancelled_by"] = principal
            updated = _cancelled_intention(current, cancelled_by=principal, session_id=self.session_id)
        else:
            _authorize_intention_update(
                current, user_id=principal, agent_id=self.agent_id, session_id=self.session_id,
            )
            if self.due_at is not None and (not isinstance(self.due_at, datetime) or self.due_at.tzinfo is None):
                raise ValueError("due_at must be timezone-aware")
            scope.update(user_id=principal, agent_id=self.agent_id)
            patch = {
                "due_at": self.due_at.astimezone(UTC).isoformat() if self.due_at is not None else None,
                "action": self.action, "recurrence_policy": self.recurrence_policy,
            }
        receipt, replay = _intention_request_receipt(
            current, operation=self.operation, scope=scope, patch=patch,
            expected_revision=self.expected_revision, idempotency_key=self.idempotency_key,
            previous_diffs=previous_diffs,
        )
        if replay:
            if self.operation == "cancel" and current.status != "cancelled":
                raise ValueError("cancellation receipt conflicts with current state")
            return current, None
        if self.operation == "update":
            updated = _updated_intention(
                current, user_id=principal, agent_id=self.agent_id, session_id=self.session_id,
                due_at=self.due_at, action=self.action,
                recurrence_policy=self.recurrence_policy,
            )
        if receipt is None and updated == current:
            return current, None
        diff = intention_audit_diff(updated, status=updated.status)
        if receipt is not None:
            receipt["result_revision"] = intention_revision(updated)
            diff[self.operation + "_request"] = receipt
        return updated, diff


def _updated_intention(
    current: Intention,
    *,
    user_id: str,
    agent_id: str,
    session_id: str,
    due_at: datetime | None,
    action: dict[str, Any] | None,
    recurrence_policy: dict[str, Any] | None,
) -> Intention:
    """Validate and build one detached scheduled-intention mutation."""
    _authorize_intention_update(
        current, user_id=user_id, agent_id=agent_id, session_id=session_id
    )
    if current.status != "scheduled":
        raise ValueError("only scheduled intentions may be updated")
    if due_at is None and action is None and recurrence_policy is None:
        raise ValueError("an intention update requires at least one change")
    if due_at is not None and (
        not isinstance(due_at, datetime) or due_at.tzinfo is None
    ):
        raise ValueError("due_at must be timezone-aware")
    if action is not None and type(action) is not dict:
        raise ValueError("action must be a JSON object")
    if due_at is not None and (due := due_at.astimezone(UTC)) != current.due_at:
        try:
            row = current._rescheduled_fields(due)
        except OverflowError:
            raise ValueError("rescheduled time_window exceeds the representable datetime range") from None
        row["reschedule_history"] = [
            *current.reschedule_history,
            {"from": current.due_at.isoformat(), "to": row["due_at"]},
        ]
    else:
        row = current._fields()
    row["session_id"] = session_id
    if action is not None:
        row["action"] = action
    if recurrence_policy is not None:
        row["recurrence_policy"] = recurrence_policy
    return Intention.from_dict(row)


def _cancelled_intention(
    current: Intention, *, cancelled_by: str, session_id: str
) -> Intention:
    """Validate and build one detached intention cancellation."""
    if type(cancelled_by) is not str or not cancelled_by.strip():
        raise ValueError("cancelled_by must be a non-empty string")
    if type(session_id) is not str or not session_id.strip():
        raise ValueError("session_id must be a non-empty string")
    if cancelled_by not in {current.user_id, current.agent_id}:
        raise PermissionError("only the owning user or agent may cancel an intention")
    if current.session_id is not None and session_id != current.session_id:
        raise PermissionError("intention session does not match authenticated session")
    if current.status == "fired":
        raise ValueError("a fired intention cannot be cancelled")
    if current.status == "cancelled":
        return copy.deepcopy(current)
    row = current._fields()
    row["session_id"] = session_id
    row["status"] = "cancelled"
    row["cancellation_state"] = {"cancelled_by": cancelled_by}
    return Intention.from_dict(row)


_RECURRENCE_HISTORY_LIMIT = 50


def _bounded_reschedule_history(
    history: list[dict[str, Any]], entry: dict[str, Any]
) -> list[dict[str, Any]]:
    """Append one recurrence entry, keeping only the newest recurrence entries."""
    combined = [*history, entry]
    surplus = (
        sum(
            1
            for item in combined
            if isinstance(item, dict) and item.get("reason") == "recurrence"
        )
        - _RECURRENCE_HISTORY_LIMIT
    )
    if surplus <= 0:
        return combined
    bounded: list[dict[str, Any]] = []
    for item in combined:
        if surplus and isinstance(item, dict) and item.get("reason") == "recurrence":
            surplus -= 1
            continue
        bounded.append(item)
    return bounded


def _advance_intention_after_fire(
    intention: Intention, *, evaluated_at: datetime, matched_signal: dict[str, Any]
) -> tuple[Intention, Intention]:
    """Return the detached fired occurrence and atomically stored next state."""
    from mnemosyne._engine_common import clone_record

    fired = clone_record(intention)
    fired.status = "fired"
    policy = intention.recurrence_policy
    if policy["type"] == "none":
        return fired, clone_record(fired)
    occurrence = intention.recurrence_state["occurrence"]
    maximum = policy.get("max_occurrences")
    next_state: dict[str, Any] = {
        "occurrence": occurrence,
        "last_evaluated_at": evaluated_at.isoformat(),
    }
    if matched_signal:
        next_state["consumed_signal"] = copy.deepcopy(matched_signal)
    fired.recurrence_state = next_state.copy()
    if maximum is not None and occurrence + 1 >= maximum:
        return clone_record(fired), fired
    try:
        next_due = intention.due_at + timedelta(seconds=policy["interval_seconds"])
        row = intention._rescheduled_fields(next_due)
    except OverflowError:
        return clone_record(fired), fired
    next_state["occurrence"] = occurrence + 1
    row["recurrence_state"] = next_state
    row["reschedule_history"] = _bounded_reschedule_history(
        intention.reschedule_history,
        {
            "from": intention.due_at.isoformat(),
            "to": row["due_at"],
            "reason": "recurrence",
            "occurrence": occurrence + 1,
        },
    )
    return fired, Intention.from_dict(row)


def _is_replayed_evaluation(intention: Intention, evaluated_at: datetime) -> bool:
    last_raw = intention.recurrence_state.get("last_evaluated_at")
    if last_raw is None:
        return False
    last = _parse_aware_iso(
        last_raw, field="recurrence_state.last_evaluated_at"
    ).astimezone(UTC)
    current = evaluated_at.astimezone(UTC)
    if current < last:
        raise ValueError("evaluated_at cannot move backwards")
    return current == last


def _json_deep_contains(haystack: Any, needle: Any, exact: bool = False) -> bool:
    """Events match subsets. Conditions require every key and type, including nested booleans."""
    if type(haystack) is not type(needle):
        return False
    if type(needle) is dict:
        if exact and len(haystack) != len(needle):
            return False
        for key, value in needle.items():
            if key not in haystack or not _json_deep_contains(haystack[key], value, exact):
                return False
        return True
    if type(needle) is list:
        return len(haystack) == len(needle) and all(_json_deep_contains(a, b, exact) for a, b in zip(haystack, needle))
    return haystack == needle


def _compare_condition(observed: Any, operator: str, expected: Any) -> bool:
    if operator in {"eq", "ne"}:
        return _json_deep_contains(observed, expected, True) == (operator == "eq")
    if operator == "in":
        if type(expected) is not list:
            raise ValueError("condition 'in' operator requires a JSON-list value")
        return any(_json_deep_contains(observed, item, True) for item in expected)
    compare = _ORDERING.get(operator)
    if compare is None:
        raise ValueError(f"unsupported condition operator: {operator!r}")
    if type(observed) is not type(expected) or type(observed) not in {int, float, str}:
        raise ValueError(f"condition {operator} operator requires same-type finite numbers or strings")
    # Validation has already rejected nonfinite floats. Keep integers exact.
    return compare(observed, expected)


@dataclass(slots=True)
class _Signals:
    """Validated, eligible signals in this evaluation only."""
    events: dict[str, list[tuple[datetime, str, dict[str, Any] | None]]] = field(default_factory=dict)
    conditions: dict[str, tuple[datetime, Any]] = field(default_factory=dict)


def _evaluate_trigger(
    intention: Intention,
    *,
    evaluated_at: datetime,
    context: _Signals | TriggerEvaluationContext,
    operating_point: ProspectiveOperatingPoint,
    tenant_intentions: dict[tuple[str, str], Intention],
) -> tuple[bool, dict[str, Any]]:
    """Return (fires, matched_signal) for a single intention."""
    if isinstance(context, TriggerEvaluationContext):
        context = _eligible_signals(intention.tenant_id, evaluated_at, context, operating_point, [intention])
    expr = intention.trigger_expression
    evaluated_utc = evaluated_at.astimezone(UTC)
    due_utc = intention.due_at.astimezone(UTC)

    if intention.trigger_type == "exact_time":
        at = _parse_aware_iso(expr["at"], field="exact_time.at")
        fires = evaluated_utc >= at
        return fires, {}

    if intention.trigger_type == "time_window":
        start = _parse_aware_iso(expr["start"], field="time_window.start")
        end = _parse_aware_iso(expr["end"], field="time_window.end")
        fires = start <= evaluated_utc < end
        return fires, {}

    if intention.trigger_type == "event":
        signals = context.events.get(expr["event_type"])
        if signals:
            match = expr.get("match", {})
            start = bisect_left(signals, (due_utc,))
            watermark = intention.recurrence_state.get("consumed_signal")
            if watermark:
                start = bisect_right(signals, _signal_cursor_key(watermark), lo=start, key=lambda r: r[:2])
            for i in range(start, len(signals)):
                occurred, event_id, payload = signals[i]
                if payload is None or _json_deep_contains(payload, match):
                    return True, {"event_id": event_id, "occurred_at": occurred.isoformat()}
        return False, {}

    if intention.trigger_type == "condition":
        condition_id = expr["condition_id"]
        observation = context.conditions.get(condition_id)
        if observation is not None:
            at, value = observation
            watermark = intention.recurrence_state.get("consumed_signal")
            if at < due_utc or (watermark and (at, condition_id) <= _signal_cursor_key(watermark)):
                return False, {}
            if _compare_condition(value, expr["operator"], expr["value"]):
                return True, {"condition_id": condition_id, "observed_at": at.isoformat()}
        return False, {}

    if intention.trigger_type == "dependency_completion":
        for dep_id in intention.dependencies:
            dep = tenant_intentions.get((intention.tenant_id, dep_id))
            if dep is None:
                raise ValueError(f"dependency {dep_id!r} is missing or cross-tenant")
            if dep.status != "fired":
                return False, {}
        fires = evaluated_utc >= due_utc
        return fires, {}

    raise ValueError(f"unsupported trigger_type: {intention.trigger_type!r}")


def find_intention(engine, tenant_id: str, identifier: str | None) -> Intention | None:
    """Read the same visible row on indexed engines and legacy adapters."""
    if not identifier:
        return None
    read = engine.list_intentions
    options = {"_identifier": identifier} if accepts_keywords(read, "_identifier", explicit=True) else {}
    return next((i for i in read(tenant_id, **options)
                 if i.tenant_id == tenant_id and i.intention_id == identifier), None)


def canonicalize_intention(
    intention: Intention, *, require_scheduled: bool = False
) -> Intention:
    """Return the canonical, detached representation used by every backend."""

    if not isinstance(intention, Intention):
        raise ValueError("intention must be an Intention")
    normalized = Intention.from_dict(Intention._fields(intention))
    if require_scheduled and normalized.status != "scheduled":
        raise ValueError("only scheduled intentions may be persisted")
    return normalized


INTENTION_SOURCE_FIELDS = (
    "user_id", "erased", "retired_at", "document_segment_id", "trust_tier", "capability_tags",
)


def intention_provenance(
    intention: Intention, sources: Mapping[str, dict[str, Any]], max_trust_tier: int,
) -> list[dict[str, Any]]:
    """Check every citation against the current owner, including shared sources."""
    checked = []
    for cid in intention.evidence_ids:
        row = sources.get(cid)
        if row is None or row["retired_at"] is not None:
            raise ValueError(f"evidence {cid!r} is missing or outside the intention tenant, erased, or retired")
        validate_intention_provenance_claim(
            intention, evidence_id=cid, user_id=row["user_id"], erased=row["erased"],
            trust_tier=row["trust_tier"], capability_tags=row["capability_tags"], max_trust_tier=max_trust_tier,
        )
        checked.append(row)
    return checked


def validate_intention_provenance_claim(
    intention: Intention,
    *,
    evidence_id: str,
    user_id: str,
    erased: bool,
    trust_tier: int,
    capability_tags: list[str],
    max_trust_tier: int,
) -> None:
    """Apply the canonical provenance and write-capability checks."""

    if erased or evidence_id not in intention.evidence_ids:
        raise ValueError(
            f"evidence {evidence_id!r} is missing or outside the intention tenant"
        )
    if user_id != intention.user_id:
        raise ValueError("intention user must match originating evidence")
    if trust_tier > max_trust_tier:
        raise PermissionError("originating evidence exceeds the write trust ceiling")
    if is_write_tainted(capability_tags):
        raise PermissionError("data-only evidence cannot authorize an intention write")


def intention_audit_context(
    provenance: Sequence[Evidence | dict[str, Any]],
) -> tuple[int, list[str]]:
    """Build the canonical trust and capability context for an audit row."""

    def field_val(source: Evidence | dict[str, Any], name: str) -> Any:
        return getattr(source, name) if isinstance(source, Evidence) else source[name]

    trust_tier = max(int(field_val(item, "trust_tier")) for item in provenance)
    capability_tags = sorted(
        {tag for item in provenance for tag in field_val(item, "capability_tags")}
    )
    return trust_tier, capability_tags


def intention_audit_diff(intention: Intention, *, status: str) -> dict[str, Any]:
    """Build the canonical immutable intention audit payload."""

    # Creation and firing use the same digest. Neither terminal field
    # participates in the identity of a scheduled action.
    immutable_snapshot = intention._fields()
    del immutable_snapshot["status"], immutable_snapshot["cancellation_state"]
    return {
        "intention_digest": content_cid("prospective_intention", immutable_snapshot),
        "trigger_type": intention.trigger_type,
        "due_at": immutable_snapshot["due_at"],
        "evidence_ids": list(intention.evidence_ids),
        "status": status,
    }


def validate_intention_retry(
    intention: Intention, creation_diffs: list[dict[str, Any]]
) -> None:
    """Recognize the original creation without replaying its state transition."""
    expected = intention_audit_diff(intention, status="scheduled")["intention_digest"]
    if [diff.get("intention_digest") for diff in creation_diffs] != [expected]:
        raise ValueError("intention idempotency conflict or missing creation receipt")


def intention_fire_receipt_id(
    tenant_id: str, intention_id: str, occurrence: int = 0
) -> str:
    """Return the single canonical identity for a logical fire transition."""

    identity: dict[str, Any] = {
        "tenant_id": tenant_id,
        "intention_id": intention_id,
        "op": "fire",
    }
    if occurrence:
        identity["occurrence"] = occurrence
    return content_cid("fire_intention", identity)


def validate_intention_dependencies(
    intention: Intention,
    tenant_intentions: dict[tuple[str, str], Intention],
) -> None:
    """Validate tenant-local dependencies and reject transitive cycles."""

    for dependency_id in intention.dependencies:
        if (intention.tenant_id, dependency_id) not in tenant_intentions:
            raise ValueError(f"dependency {dependency_id!r} is missing or cross-tenant")
    if intention.trigger_type != "dependency_completion":
        return
    pending = list(intention.dependencies)
    visited: set[str] = set()
    while pending:
        dependency_id = pending.pop()
        if dependency_id == intention.intention_id:
            raise ValueError("dependency cycle detected involving the new intention")
        if dependency_id in visited:
            continue
        visited.add(dependency_id)
        dependency = tenant_intentions.get((intention.tenant_id, dependency_id))
        if (
            dependency is not None
            and dependency.trigger_type == "dependency_completion"
        ):
            pending.extend(dependency.dependencies)


def validate_intention_evaluation_inputs(
    tenant_id: str, *, evaluated_at: datetime, trigger_context: TriggerEvaluationContext,
    operating_point: ProspectiveOperatingPoint,
    infrastructure_error: str = "evaluate_due_intentions requires infrastructure_available=True",
) -> datetime:
    """Check the caller and evaluation clock before opening the store."""
    if type(tenant_id) is not str or not tenant_id.strip():
        raise ValueError("tenant_id must be a non-empty string")
    if not isinstance(evaluated_at, datetime) or evaluated_at.tzinfo is None:
        raise ValueError("evaluated_at must be timezone-aware")
    if not isinstance(trigger_context, TriggerEvaluationContext):
        raise ValueError("trigger_context must be a TriggerEvaluationContext")
    if not isinstance(operating_point, ProspectiveOperatingPoint):
        raise ValueError("operating_point must be a ProspectiveOperatingPoint")
    if type(trigger_context.tenant_id) is not str or trigger_context.tenant_id != tenant_id:
        raise ValueError("trigger_context tenant_id must match tenant_id")
    if trigger_context.infrastructure_available is not True:
        raise RuntimeError(infrastructure_error)
    return evaluated_at.astimezone(UTC)


def _eligible_signals(
    tenant_id: str, now: datetime, context: TriggerEvaluationContext,
    point: ProspectiveOperatingPoint, due: Iterable[Intention],
) -> _Signals:
    """Revalidate mutable input without retaining unrelated event bodies."""
    snapshot = _Signals()
    patterns = {}
    for item in due:
        if item.trigger_type == "event":
            expr = item.trigger_expression
            kind, match = expr["event_type"], expr["match"]
            common = patterns.setdefault(kind, match)
            if common is not None and common is not match and not _json_deep_contains(common, match, exact=True):
                patterns[kind] = None
    for at, event in _events(tenant_id, context.events):
        kind = event["event_type"]
        if kind not in patterns or at > now or event["confidence"] < point.threshold:
            continue
        payload = event["payload"]
        # A single pattern can be resolved once and discarded. When rules
        # differ, keep one validated payload for all rules of that type.
        if (pattern := patterns[kind]) is not None:
            if not _json_deep_contains(payload, pattern):
                continue
            payload = None
        snapshot.events.setdefault(kind, []).append((at, event["event_id"], payload))
    # Unique event IDs break ties without ever comparing payload objects.
    for signals in snapshot.events.values():
        signals.sort()
    for key, at, row in _conditions(tenant_id, context.conditions):
        if at <= now and row["confidence"] >= point.threshold:
            snapshot.conditions[key] = at, row["value"]
    return snapshot


def build_fire_audit_diff(
    fired_occurrence: Intention,
    *,
    evaluated_at: datetime,
    operating_point: ProspectiveOperatingPoint,
    occurrence: int,
    matched_signal: Mapping[str, Any],
    canonical_event_id: str | None = None,
) -> dict[str, Any]:
    diff: dict[str, Any] = {
        **intention_audit_diff(fired_occurrence, status="fired"),
        "evaluated_at": evaluated_at.isoformat(),
        "operating_point": operating_point.to_dict(),
        "occurrence": occurrence,
    }
    if matched_signal.get("event_id"):
        diff["matched_event_id"] = matched_signal["event_id"]
    if matched_signal.get("condition_id"):
        diff["matched_condition_id"] = matched_signal["condition_id"]
    if canonical_event_id is not None:
        diff["canonical_event_id"] = canonical_event_id
    return diff


def evaluate_due_intentions_core(
    tenant_id: str,
    *,
    evaluated_at_utc: datetime,
    trigger_context: TriggerEvaluationContext,
    operating_point: ProspectiveOperatingPoint,
    candidates: Iterable[Intention] | None = None,
    tenant_intentions: dict[tuple[str, str], Intention],
    load_sources: Callable[[Iterable[str]], Mapping[str, dict[str, Any]]],
    max_trust_tier: int,
    apply_fire: Callable[
        [Intention, Intention, int, dict[str, Any], str, int, list[str]], bool
    ],
    canonical_event_id_in_diff: bool = False,
) -> list[Intention]:
    """Shared candidate-selection, provenance-prevalidation, and firing loop."""

    if candidates is None:
        candidates = (item for (tenant, _), item in tenant_intentions.items() if tenant == tenant_id)

    # Check the recurrence clock before excluding future items. A clock that
    # moved backwards must fail even when the next occurrence is still ahead.
    due = [
        item for item in candidates
        if item.tenant_id == tenant_id and item.status == "scheduled"
        and not _is_replayed_evaluation(item, evaluated_at_utc)
        and (item.due_at <= evaluated_at_utc or item.trigger_type == "dependency_completion")
    ]
    signals = _eligible_signals(tenant_id, evaluated_at_utc, trigger_context, operating_point, due)
    if not due:
        return []
    sources = load_sources(cid for item in due for cid in item.evidence_ids)
    ready = []
    for item in due:
        if any(
            row is not None and (
                row["retired_at"] is not None or (
                    row["document_segment_id"] is not None and (row["erased"] or row["user_id"] != item.user_id)
                )
            )
            for cid in item.evidence_ids for row in [sources.get(cid)]
        ):
            continue
        fires, signal = _evaluate_trigger(
            item, evaluated_at=evaluated_at_utc, context=signals,
            operating_point=operating_point, tenant_intentions=tenant_intentions,
        )
        if fires:
            provenance = intention_provenance(item, sources, max_trust_tier)
            ready.append((item, signal, intention_audit_context(provenance)))
    del signals  # The audit needs only the matched IDs and times.
    # Validate the entire batch before recording even its first delivery.
    ready.sort(key=lambda result: (result[0].due_at, result[0].intention_id))
    fired: list[Intention] = []
    for intention, signal, (trust_tier, capability_tags) in ready:
        occurrence = intention.recurrence_state["occurrence"]
        fired_occurrence, stored = _advance_intention_after_fire(
            intention, evaluated_at=evaluated_at_utc, matched_signal=signal
        )
        event_id = intention_fire_receipt_id(
            tenant_id, intention.intention_id, occurrence
        )
        fire_diff = build_fire_audit_diff(
            fired_occurrence,
            evaluated_at=evaluated_at_utc,
            operating_point=operating_point,
            occurrence=occurrence,
            matched_signal=signal,
            canonical_event_id=event_id if canonical_event_id_in_diff else None,
        )
        if apply_fire(
            fired_occurrence,
            stored,
            occurrence,
            fire_diff,
            event_id,
            trust_tier,
            capability_tags,
        ):
            fired.append(fired_occurrence)
    return fired

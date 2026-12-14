"""Read scope and provider interfaces shared by the memory tools and answer engine."""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime
from typing import Any, Protocol, Sequence


class QueryDecomposer(Protocol):
    def decompose(self, payload: dict[str, object]) -> object: ...


class GroundedReader(Protocol):
    def read(self, payload: dict[str, object]) -> object: ...


class GroundedProvider(QueryDecomposer, GroundedReader, Protocol):
    @property
    def disclosure(self) -> dict[str, object]: ...


def _as_of(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        if not value or (
            "Z" not in value and "+" not in value[10:] and "-" not in value[10:]
        ):
            raise ValueError("answer as_of must include a timezone")
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("answer as_of must be an ISO datetime") from exc
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("answer as_of must be timezone-aware")
    return value.astimezone(UTC)


def _strings(value: Sequence[str], field: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)):
        raise ValueError(f"{field} must contain non-empty strings")
    items = tuple(value)
    if any(not isinstance(item, str) or not item for item in items):
        raise ValueError(f"{field} must contain non-empty strings")
    return tuple(dict.fromkeys(items))


def _upper_bound_narrows(current: int | None, candidate: int | None) -> bool:
    return candidate is not None and (current is None or candidate <= current)


def _bounded_int(value: object, name: str, *, maximum: int) -> None:
    if value is None:
        return
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or value < 0
        or value > maximum
    ):
        raise ValueError(f"answer read context has invalid {name}")


_LIST_FIELDS = ("capability_tags", "purpose", "lawful_basis")


@dataclass(frozen=True, slots=True)
class AnswerReadContext:
    """Complete immutable caller context reapplied at every retrieval hop."""

    tenant_id: str
    branch: str = "main"
    user_id: str | None = None
    role: str = "reader"
    source_identity: str | None = None
    # Provenance of this caller's input, used for write authorization. It must
    # not become a filter on the independent trust labels of readable sources.
    source_trust_tier: int | None = None
    min_trust_tier: int | None = None
    max_trust_tier: int | None = None
    max_sensitivity: int | None = None
    capability_tags: tuple[str, ...] = ()
    purpose: tuple[str, ...] = ()
    residency: str | None = None
    region: str | None = None
    lawful_basis: tuple[str, ...] = ()
    break_glass: bool = False
    as_of: datetime | str | None = None

    def __post_init__(self) -> None:
        if not self.tenant_id or not self.branch or not self.role:
            raise ValueError("answer read context requires tenant, branch, and role")
        if self.role not in {"reader", "agent", "consolidator", "operator"}:
            raise ValueError("answer read context has invalid role")
        if self.source_identity is not None and not self.source_identity:
            raise ValueError("answer read context has invalid source identity")
        if type(self.break_glass) is not bool:
            raise ValueError("answer read context has invalid break_glass")
        for name in ("source_trust_tier", "min_trust_tier", "max_trust_tier"):
            _bounded_int(getattr(self, name), name, maximum=5)
        _bounded_int(self.max_sensitivity, "max_sensitivity", maximum=3)
        if (
            self.min_trust_tier is not None
            and self.max_trust_tier is not None
            and self.min_trust_tier != self.max_trust_tier
        ):
            raise ValueError("legacy min_trust_tier contradicts max_trust_tier")
        effective_max_trust = (
            self.max_trust_tier
            if self.max_trust_tier is not None
            else self.min_trust_tier
        )
        object.__setattr__(self, "min_trust_tier", None)
        object.__setattr__(self, "max_trust_tier", effective_max_trust)
        for key in _LIST_FIELDS:
            object.__setattr__(self, key, _strings(getattr(self, key), key))
        object.__setattr__(self, "as_of", _as_of(self.as_of))

    def to_filter(self) -> dict[str, Any]:
        value: dict[str, Any] = {
            "tenant_id": self.tenant_id,
            "tenant": self.tenant_id,
            "branch": self.branch,
            "role": self.role,
            "source_identity": self.source_identity,
            "break_glass": self.break_glass,
        }
        for key in ("user_id", "min_trust_tier", "max_trust_tier", "max_sensitivity", "residency", "region", "as_of"):
            if (item := getattr(self, key)) is not None:
                value[key] = item
        for key in _LIST_FIELDS:
            if items := getattr(self, key):
                value[key] = list(items)
        return value

    def narrow(self, **changes: Any) -> AnswerReadContext:
        """Return a context with equal or narrower authorization, never wider."""
        if "min_trust_tier" in changes:
            legacy = changes.pop("min_trust_tier")
            if "max_trust_tier" in changes and changes["max_trust_tier"] != legacy:
                raise ValueError("legacy min_trust_tier contradicts max_trust_tier")
            changes["max_trust_tier"] = legacy
        if changes.keys() - {f.name for f in fields(self)}:
            raise ValueError("answer read context cannot add fields")
        candidate = replace(self, **changes)
        for key in changes:
            before, after = getattr(self, key), getattr(candidate, key)
            if key in _LIST_FIELDS:
                allowed = set(after).issubset(before)
            elif key in {"max_sensitivity", "max_trust_tier"}:
                allowed = _upper_bound_narrows(before, after)
            elif key == "break_glass":
                allowed = before or not after
            else:
                # Identity and input provenance (including source trust) are fixed.
                allowed = before == after
            if not allowed:
                raise ValueError(f"answer read context cannot widen or replace {key}")
        return candidate

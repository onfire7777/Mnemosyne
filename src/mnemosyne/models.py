"""Typed records for the Mnemosyne engine contract."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import InitVar, asdict, dataclass, field, fields
from datetime import UTC, date, datetime
from functools import lru_cache
from typing import Any, Literal

from mnemosyne.cid_lists import (
    JSON_LISTS, JSON_MAPS, JSON_SCALARS, CidList, SharedMap, TrackedEvidence, bump_evidence_epoch, shared_or_copy, watch_field,
)
from mnemosyne.ids import evidence_cid, new_id, validate_document_segment_id
from mnemosyne.text import NATIVE

_snapshot_metadata = getattr(NATIVE, "snapshot_metadata", None)

Actor = Literal["user", "assistant", "tool", "system", "external"]
HitKind = Literal[
    "evidence", "assertion", "relation", "preference", "intention", "working", "observation", "knowledge_page"
]
AssertionStatus = Literal[
    "candidate",
    "active",
    "superseded",
    "contested",
    "quarantined",
    "retracted",
]
BeliefOperation = Literal["ADD", "UPDATE", "SUPERSEDE", "NOOP", "CONTEST", "CONTRACTION"]

# Tool transcripts kept for custody but outside ordinary recall, indexes and anchors.
OPERATIONAL_SOURCE_TYPES = frozenset({"learning_tool_result", "learning_host_amendment"})
OPERATIONAL_SOURCE_TYPES_SQL = "('learning_tool_result', 'learning_host_amendment')"

TURN_SOURCE_TYPES = frozenset({"learning_turn", "conversation", "chat", "message"})
DIRECT_SOURCE_TYPES = TURN_SOURCE_TYPES | {"note", "correction", "user"}
PERSONAL_SOURCE_TYPES = DIRECT_SOURCE_TYPES | {"episode", "user_statement"}


@lru_cache
def _field_names(cls: type) -> tuple[str, ...]:
    return tuple(f.name for f in fields(cls))


@dataclass(slots=True)
class _NestedValue:
    value: Any


def snapshot_value(value: Any, *, export: bool = True) -> Any:
    """Detach nested data. In-memory hits keep rich types, exports use asdict semantics."""
    cls = type(value)
    if cls in JSON_SCALARS:
        return value
    if cls in JSON_MAPS:
        if _snapshot_metadata and cls is dict and (plain := _snapshot_metadata(value)) is not None:
            return plain
        # Keep the existing hash table and insertion order for JSON keys.
        snapshot = value.copy()
        rekey = False
        for key, item in snapshot.items():
            if type(key) is not str and type(key) not in JSON_SCALARS:
                rekey = True
            if type(item) not in JSON_SCALARS:
                snapshot[key] = snapshot_value(item, export=export)
        return {snapshot_value(k, export=export): v for k, v in snapshot.items()} if rekey else snapshot
    if cls in JSON_LISTS:
        snapshot = value.copy()
        for index, item in enumerate(snapshot):
            if type(item) not in JSON_SCALARS:
                snapshot[index] = snapshot_value(item, export=export)
        return snapshot
    # Copy flat, shared records in bulk. Rich values still need recursive export.
    if export and ((cls is CidList and value._plain_cids()) or (cls is SharedMap and value._plain_items())):
        return value.copy()
    # Includes nested dataclasses, namedtuples, container subclasses, and custom copy protocols.
    return asdict(_NestedValue(value))["value"] if export else deepcopy(value)


def record_dict(row: Any, /, **encoded: Any) -> dict[str, Any]:
    """Preserve field order and skip the original values of pre-encoded fields."""
    return {key: encoded[key] if key in encoded else snapshot_value(getattr(row, key))
            for key in _field_names(type(row))}


def utc_now() -> datetime:
    return datetime.now(UTC)


def parse_dt(value: str | date | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time(), tzinfo=UTC)
    if not isinstance(value, str):
        raise TypeError("timestamp must be an ISO string, date, datetime, or None")
    normalized = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def optional_dt(value: Any) -> datetime | None:
    """Read a nonessential timestamp from metadata. Required fields use parse_dt directly."""
    try:
        return parse_dt(value)
    except (TypeError, ValueError, OverflowError):
        return None


def dt_to_json(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def iso_utc(value: datetime | str | None) -> str | None:
    """A timestamp as ISO 8601 in UTC with an explicit offset, or ``None``.

    The form a retrieval hit carries for when its record was made. Unlike
    :func:`dt_to_json` it never raises on something that is not a timestamp:
    a hit is still a hit without its date.
    """

    if isinstance(value, str):
        if not value.strip():
            return None
        try:
            value = parse_dt(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat()


def strip_nul(value: Any) -> Any:
    """Replace NUL with U+FFFD in text and nested JSON values; Postgres text and JSONB reject NUL."""

    if isinstance(value, str):
        return value.replace("\x00", "\ufffd")
    if isinstance(value, dict):
        return {strip_nul(key): strip_nul(item) for key, item in value.items()}
    if isinstance(value, list):
        return [strip_nul(item) for item in value]
    return value


_NUL_SAFE_SCALARS = (int, bool, float, bytes, type(None))


def _nul_free_metadata(value: Any) -> bool:
    """Skip rebuilding ordinary, already clean JSON. Preserve strip_nul for richer inputs."""
    if type(value) is dict:
        for key in value:
            if type(key) is not str or "\x00" in key:
                return False
        value = value.values()
    elif type(value) is not list:
        return False
    for item in value:
        if type(item) is str:
            if "\x00" in item:
                return False
        elif type(item) not in _NUL_SAFE_SCALARS and not _nul_free_metadata(item):
            return False
    return True


@dataclass(slots=True, weakref_slot=True)
class Evidence(TrackedEvidence):
    tenant_id: str
    user_id: str
    actor: Actor
    source_type: str
    content: str
    source_identity: str | None = None
    session_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    content_pointer: str | None = None
    modality: Literal["text", "image", "audio", "video", "binary", "multimodal"] = "text"
    embedding: list[float] | None = None
    signed_provenance: dict[str, Any] | None = None
    trust_tier: int = 0
    capability_tags: list[str] = field(default_factory=list)
    sensitivity: int = 0
    access_policy: dict[str, Any] = field(default_factory=dict)
    branch: str = "main"
    cid: str | None = None
    created_at: datetime = field(default_factory=utc_now)
    erased: bool = False
    document_segment_id: str | None = None
    retired_at: datetime | None = None

    def __post_init__(self) -> None:
        validate_document_segment_id(self.document_segment_id)
        if self.cid is None:  # new rows only: loaded rows keep their stored bytes and cid
            if type(self.content) is str and "\x00" not in self.content and _nul_free_metadata(self.metadata):
                return
            content, metadata = strip_nul(self.content), strip_nul(self.metadata)
            if content != self.content or metadata != self.metadata:
                self.content, self.metadata = content, metadata

    def __setattr__(self, name: str, value: Any) -> None:
        tracked = self._stores
        object.__setattr__(self, name, watch_field(self, name, value) if tracked else value)
        if tracked:
            bump_evidence_epoch(visibility=True)

    def _mark_access(self, lifecycle: dict[str, Any]) -> None:
        """Replace only access stamps without invalidating unrelated policy decisions."""
        metadata = {**self.metadata, "lifecycle": lifecycle}
        object.__setattr__(self, "metadata", watch_field(self, "metadata", metadata) if self._stores else metadata)
        if self._stores:
            bump_evidence_epoch()

    def computed_cid(self, *, segment_id: str | None = None) -> str:
        """Use exactly the storage identity, optionally probing another segment."""
        return evidence_cid(
            self.content, tenant_id=self.tenant_id, user_id=self.user_id,
            source_type=self.source_type, content_pointer=self.content_pointer,
            modality=self.modality, sensitivity=int(self.sensitivity),
            document_segment_id=self.document_segment_id if segment_id is None else segment_id,
        )

    def to_dict(self) -> dict[str, Any]:
        encoded: dict[str, Any] = {"created_at": dt_to_json(self.created_at), "retired_at": dt_to_json(self.retired_at)}
        if type(self.embedding) is list:
            from mnemosyne.text import plain_float_snapshot

            snapshot = plain_float_snapshot(self.embedding)
            if snapshot is not None:
                encoded["embedding"] = snapshot
        data = record_dict(self, **encoded)
        if self.document_segment_id is None:
            data.pop("document_segment_id")
        if self.retired_at is None:
            data.pop("retired_at")
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Evidence":
        copy = dict(data)
        copy["created_at"] = parse_dt(copy.get("created_at")) or utc_now()
        copy["retired_at"] = parse_dt(copy.get("retired_at"))
        return cls(**copy)


ASSERTION_TIMES = ("valid_from", "valid_to", "transaction_time", "expired_at", "last_accessed")


def assertion_dates(data: dict[str, Any], *, export: bool = False, allow_missing: bool = False) -> dict[str, Any]:
    """Normalize an owned payload, including legacy timestamps with offsets or missing dates."""
    for name in ASSERTION_TIMES:
        stamp = parse_dt(data.get(name) if allow_missing else data[name])
        if stamp is None and name in ("valid_from", "transaction_time"):
            stamp = utc_now()
        data[name] = dt_to_json(stamp) if export else stamp
    return data


@dataclass(slots=True, init=False)
class _AssertionFields:
    tenant_id: str
    subject: str
    predicate: str
    object: str
    user_id: str | None = None
    branch: str = "main"
    scope: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.7
    calibration: dict[str, Any] = field(default_factory=dict)
    valid_from: datetime = field(default_factory=utc_now)
    valid_to: datetime | None = None
    transaction_time: datetime = field(default_factory=utc_now)
    expired_at: datetime | None = None
    justification_id: str | None = None
    source_evidence_cids: list[str] = field(default_factory=list)
    status: AssertionStatus = "candidate"
    version: int = 1
    superseded_by: str | None = None
    trust_tier: int = 0
    sensitivity: int = 0
    access_policy: dict[str, Any] = field(default_factory=dict)
    last_accessed: datetime | None = None
    access_count: int = 0
    id: str = field(default_factory=new_id)

    def __post_init__(self, qualifiers=None):
        if qualifiers is not None:
            self.calibration = {**self.calibration, "qualifiers": dict(qualifiers)}


@dataclass(slots=True)
class _AssertionInit(_AssertionFields):
    qualifiers: InitVar[dict[str, Any] | None] = field(default=None, kw_only=True)


class Assertion(_AssertionFields):
    """Qualifiers live only in calibration, including when copying or restoring a record."""

    # Accept the keyword without making dataclasses.replace copy it over a new calibration.
    __slots__ = ()
    __init__ = _AssertionInit.__init__

    @property
    def qualifiers(self) -> dict[str, Any]:
        values = self.calibration.get("qualifiers")
        if not isinstance(values, dict):
            values = {}
            self.calibration = {**self.calibration, "qualifiers": values}
        return values

    @qualifiers.setter
    def qualifiers(self, values: dict[str, Any]) -> None:
        # dataclasses.replace may have passed the original calibration dictionary.
        self.calibration = {**self.calibration, "qualifiers": dict(values or {})}

    def statement(self) -> str:
        return f"{self.subject} {self.predicate} {self.object}"

    def to_dict(self) -> dict[str, Any]:
        return record_dict(self, **{key: dt_to_json(getattr(self, key)) for key in ASSERTION_TIMES})

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Assertion":
        return cls(**assertion_dates(dict(data), allow_missing=True))


# Older JSON records omit SQL-only history. Keep their wire shape on unchanged reads.
RELATION_HISTORY = {"weight": 1.0, "recorded_at": None, "expired_at": None,
                    "justification_id": None, "status": "active"}
RELATION_COLUMNS = ["tenant_id", "branch", "id", "source", "predicate", "target", "confidence",
                    "valid_from", "valid_to", "source_evidence_cids", "access_policy", *RELATION_HISTORY]
_RELATION_DATES = ("valid_from", "valid_to", "recorded_at", "expired_at")


@dataclass(slots=True)
class Relation:
    tenant_id: str
    source: str
    predicate: str
    target: str
    branch: str = "main"
    confidence: float = 0.7
    valid_from: datetime = field(default_factory=utc_now)
    valid_to: datetime | None = None
    source_evidence_cids: list[str] = field(default_factory=list)
    access_policy: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=new_id)
    weight: float = 1.0
    recorded_at: datetime | None = None
    expired_at: datetime | None = None
    justification_id: str | None = None
    status: Literal["active", "superseded", "retracted"] = "active"

    @property
    def effective_end(self) -> datetime | None:
        end = parse_dt(self.valid_to)
        if self.expired_at is None:
            return end
        expiry = parse_dt(self.expired_at)
        return expiry if end is None else min(end, expiry)

    def _encode(self, row):
        for key, default in RELATION_HISTORY.items():
            if row[key] == default:
                del row[key]
        for key in _RELATION_DATES:
            if key in row:
                row[key] = dt_to_json(row[key])
        return row

    def to_dict(self) -> dict[str, Any]:
        return self._encode(record_dict(self, **{k: getattr(self, k) for k in _RELATION_DATES}))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Relation":
        copy = dict(data)
        for key in _RELATION_DATES:
            copy[key] = parse_dt(copy.get(key))
        copy["valid_from"] = copy["valid_from"] or utc_now()
        return cls(**copy)


@dataclass(slots=True)
class Preference:
    tenant_id: str
    user_id: str
    category: Literal["format", "tone", "workflow", "tooling", "domain", "constraint"]
    statement: str
    scope: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.7
    explicit: bool = False
    exceptions: dict[str, Any] = field(default_factory=dict)
    source_evidence_cids: list[str] = field(default_factory=list)
    access_policy: dict[str, Any] = field(default_factory=dict)
    valid_from: datetime = field(default_factory=utc_now)
    valid_to: datetime | None = None
    status: AssertionStatus = "active"
    id: str = field(default_factory=new_id)

    def to_dict(self) -> dict[str, Any]:
        return record_dict(self, valid_from=dt_to_json(self.valid_from), valid_to=dt_to_json(self.valid_to))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Preference":
        copy = dict(data)
        copy.setdefault("access_policy", {})
        copy["valid_from"] = parse_dt(copy.get("valid_from")) or utc_now()
        copy["valid_to"] = parse_dt(copy.get("valid_to"))
        return cls(**copy)


@dataclass(slots=True)
class Hit:
    id: str
    kind: HitKind
    tenant_id: str
    branch: str
    text: str
    score: float
    channel: str
    provenance: list[str] = field(default_factory=list)
    trust_tier: int = 0
    sensitivity: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return record_dict(self)

    def with_metadata(self, metadata: dict[str, Any], *, score: float | None = None, channel: str | None = None) -> Hit:
        """Give a ranking pass its own hit with the supplied metadata and independent provenance."""
        return Hit(
            self.id, self.kind, self.tenant_id, self.branch, self.text,
            self.score if score is None else score, self.channel if channel is None else channel,
            shared_or_copy(self.provenance), self.trust_tier, self.sensitivity, metadata,
        )


def visible_tie_break(hit: Hit) -> tuple[int, str, str]:
    """Prefer trusted sources. Use tenant-specific IDs only for indistinguishable visible text."""
    return hit.trust_tier, hit.text, hit.id


def is_passage(hit: Hit) -> bool:
    return (
        hit.kind == "evidence"
        and hit.metadata.get("source_type")
        not in {
            "consolidation-summary",
            "statistical-trace",
            "provider-proposal",
        }
        and not hit.metadata.get("summary")
        and hit.metadata.get("reality_class") not in {"self_generated", "simulated"}
    )


@dataclass(slots=True)
class RetrievalResult:
    query: str
    hits: list[Hit]
    confidence: float
    abstained: bool
    uncertainty_note: str | None
    token_budget: int
    used_tokens: int
    explain: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return record_dict(self, hits=[hit.to_dict() for hit in self.hits])


@dataclass(slots=True)
class MergeReport:
    from_branch: str
    into_branch: str
    evidence_added: int
    assertions_added: int
    assertions_merged: int
    relations_added: int
    conflicts: list[dict[str, Any]]
    # Trailing, backward-compatible source -> actual-destination assertion id
    # map. One complete entry per source assertion promoted by the merge,
    # INCLUDING identity mappings (Local/SQLite frequently preserve the source
    # id) and the deterministic clone ids PostgreSQL mints (source != dest).
    # Destination values need not be globally unique: several sources may
    # absorb into one existing peer. Built positionally-last so every existing
    # ``MergeReport(frm, into, ...)`` call site keeps working unchanged.
    assertion_id_map: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return record_dict(self)


@dataclass(slots=True)
class Resource:
    tenant_id: str
    kind: str
    uri: str
    version: int = 1
    content_hash: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    access_policy: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=new_id)

    def to_dict(self) -> dict[str, Any]:
        return record_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Resource":
        return cls(**dict(data))


@dataclass(slots=True)
class Justification:
    tenant_id: str
    assertion_id: str
    evidence_cids: list[str] = field(default_factory=list)
    rule: str | None = None
    dependency_ids: list[str] = field(default_factory=list)
    kind: Literal["support", "assumption"] = "support"
    label: dict[str, Any] = field(default_factory=dict)
    hypothesis_prob: float | None = None
    id: str = field(default_factory=new_id)

    def to_dict(self) -> dict[str, Any]:
        return record_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Justification":
        return cls(**dict(data))


@dataclass(slots=True)
class Contradiction:
    tenant_id: str
    a: str
    b: str
    status: Literal["open", "resolved"] = "open"
    resolution: str | None = None
    detected_at: datetime = field(default_factory=utc_now)
    id: str = field(default_factory=new_id)

    def to_dict(self) -> dict[str, Any]:
        return record_dict(self, detected_at=dt_to_json(self.detected_at))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Contradiction":
        copy = dict(data)
        copy["detected_at"] = parse_dt(copy.get("detected_at")) or utc_now()
        return cls(**copy)


@dataclass(slots=True)
class BeliefRevisionReport:
    operation: BeliefOperation
    assertion_id: str
    justification_id: str | None
    affected_assertion_ids: list[str]
    contradictions: list[str]
    # AGM theory-change label (expansion / revision / contraction / none)
    agm_operation: str = "none"
    # ATMS in/out labels for root + affected assertions after the op
    atms_by_assertion_id: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return record_dict(self)

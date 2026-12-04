"""Typed records for the Mnemosyne engine contract."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Literal

from mnemosyne.cid_lists import bump_evidence_epoch, evidence_tracked
from mnemosyne.ids import new_id, validate_document_segment_id

Actor = Literal["user", "assistant", "tool", "system", "external"]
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


@dataclass(slots=True, weakref_slot=True)
class Evidence:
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
            content, metadata = strip_nul(self.content), strip_nul(self.metadata)
            if content != self.content or metadata != self.metadata:
                self.content, self.metadata = content, metadata

    def __setattr__(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, value)
        # A row that sits in an engine store changed: per-list caches over evidence are stale.
        if evidence_tracked(self):
            bump_evidence_epoch()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["created_at"] = dt_to_json(self.created_at)
        if self.document_segment_id is None:
            data.pop("document_segment_id")
        if self.retired_at is None:
            data.pop("retired_at")
        else:
            data["retired_at"] = dt_to_json(self.retired_at)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Evidence":
        copy = dict(data)
        copy["created_at"] = parse_dt(copy.get("created_at")) or utc_now()
        copy["retired_at"] = parse_dt(copy.get("retired_at"))
        return cls(**copy)


@dataclass(slots=True)
class Assertion:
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

    def statement(self) -> str:
        return f"{self.subject} {self.predicate} {self.object}"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in ("valid_from", "valid_to", "transaction_time", "expired_at", "last_accessed"):
            data[key] = dt_to_json(getattr(self, key))
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Assertion":
        copy = dict(data)
        for key in ("valid_from", "valid_to", "transaction_time", "expired_at", "last_accessed"):
            copy[key] = parse_dt(copy.get(key))
        if copy.get("valid_from") is None:
            copy["valid_from"] = utc_now()
        if copy.get("transaction_time") is None:
            copy["transaction_time"] = utc_now()
        return cls(**copy)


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

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["valid_from"] = dt_to_json(self.valid_from)
        data["valid_to"] = dt_to_json(self.valid_to)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Relation":
        copy = dict(data)
        copy["valid_from"] = parse_dt(copy.get("valid_from")) or utc_now()
        copy["valid_to"] = parse_dt(copy.get("valid_to"))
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
        data = asdict(self)
        data["valid_from"] = dt_to_json(self.valid_from)
        data["valid_to"] = dt_to_json(self.valid_to)
        return data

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
    kind: Literal["evidence", "assertion", "relation", "preference", "intention", "working"]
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
        return asdict(self)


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
        return {
            "query": self.query,
            "hits": [hit.to_dict() for hit in self.hits],
            "confidence": self.confidence,
            "abstained": self.abstained,
            "uncertainty_note": self.uncertainty_note,
            "token_budget": self.token_budget,
            "used_tokens": self.used_tokens,
            "explain": self.explain,
        }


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
        return asdict(self)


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
        return asdict(self)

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
        return asdict(self)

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
        data = asdict(self)
        data["detected_at"] = dt_to_json(self.detected_at)
        return data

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
        return asdict(self)

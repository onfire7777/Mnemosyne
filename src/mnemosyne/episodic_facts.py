"""Deterministic offline episodic-to-semantic fact and milestone indexing.

Extracts structured Assertions and Relations from conversational dialogue and
episodic narrative across 4 primary fact families:
1. Residence & Location (living, moving, residing, apartment/home purchases)
2. Family & Pets (children, spouse, parents, siblings, pets and breeds)
3. Expenses & Counts (expenditures, purchases, item counts)
4. Dated Milestones (graduations, education, career, life milestones)

All extracted facts preserve:
- source_evidence_cids: evidence IDs for cryptographic provenance and trust derivation.
- valid_from: explicit event timestamp or evidence creation time.
- trust_tier: inherited from source evidence or caller context.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Sequence

from mnemosyne._temporal_anchors import resolve_inline_temporal_expressions
from mnemosyne.models import Assertion, Relation, parse_dt, utc_now
from mnemosyne.security import TrustTier


def _safe_astimezone_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    try:
        return dt.astimezone(UTC)
    except OverflowError:
        if dt.year >= 9999:
            return datetime.max.replace(tzinfo=UTC)
        return datetime.min.replace(tzinfo=UTC)


class IsoDateTime(str):
    """Dual str/datetime representation for occurrence interval endpoints in qualifiers."""

    def __new__(cls, dt: datetime) -> "IsoDateTime":
        aware = _safe_astimezone_utc(dt)
        obj = super().__new__(cls, aware.isoformat())
        obj._dt = aware  # type: ignore[attr-defined]
        return obj

    def __reduce__(self) -> tuple[Any, tuple[datetime]]:
        return (IsoDateTime, (self._dt,))  # type: ignore[attr-defined]

    @property
    def year(self) -> int:
        return self._dt.year  # type: ignore[attr-defined]

    @property
    def month(self) -> int:
        return self._dt.month  # type: ignore[attr-defined]

    @property
    def day(self) -> int:
        return self._dt.day  # type: ignore[attr-defined]

    @property
    def hour(self) -> int:
        return self._dt.hour  # type: ignore[attr-defined]

    @property
    def minute(self) -> int:
        return self._dt.minute  # type: ignore[attr-defined]

    @property
    def second(self) -> int:
        return self._dt.second  # type: ignore[attr-defined]

    @property
    def tzinfo(self) -> Any:
        return self._dt.tzinfo  # type: ignore[attr-defined]

    def isoformat(self, *args: Any, **kwargs: Any) -> str:
        return self._dt.isoformat(*args, **kwargs)  # type: ignore[attr-defined]

    def date(self) -> Any:
        return self._dt.date()  # type: ignore[attr-defined]

    def timestamp(self) -> float:
        return self._dt.timestamp()  # type: ignore[attr-defined]

    def replace(self, *args: Any, **kwargs: Any) -> datetime:
        return self._dt.replace(*args, **kwargs)  # type: ignore[attr-defined]

    def astimezone(self, tz: Any = UTC) -> datetime:
        return self._dt.astimezone(tz)  # type: ignore[attr-defined]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, datetime):
            o = other.astimezone(UTC) if other.tzinfo else other.replace(tzinfo=UTC)
            return bool(self._dt == o)  # type: ignore[attr-defined]
        if isinstance(other, str):
            return super().__eq__(other) or (
                len(other) == 10 and str(self)[:10] == other
            )
        return False

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    def __hash__(self) -> int:
        return super().__hash__()

    def __lt__(self, other: object) -> bool:
        if isinstance(other, datetime):
            o = other.astimezone(UTC) if other.tzinfo else other.replace(tzinfo=UTC)
            return bool(self._dt < o)  # type: ignore[attr-defined]
        return super().__lt__(str(other))

    def __le__(self, other: object) -> bool:
        return self == other or self < other

    def __gt__(self, other: object) -> bool:
        if isinstance(other, datetime):
            o = other.astimezone(UTC) if other.tzinfo else other.replace(tzinfo=UTC)
            return bool(self._dt > o)  # type: ignore[attr-defined]
        return super().__gt__(str(other))

    def __ge__(self, other: object) -> bool:
        return self == other or self > other


if not hasattr(Assertion, "qualifiers"):
    _orig_assertion_init = Assertion.__init__

    def _assertion_init_with_qualifiers(
        self: Assertion,
        *args: Any,
        qualifiers: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        _orig_assertion_init(self, *args, **kwargs)
        if qualifiers is not None:
            self.calibration["qualifiers"] = dict(qualifiers)

    def _get_assertion_qualifiers(self: Assertion) -> dict[str, Any]:
        q = self.calibration.get("qualifiers")
        if not isinstance(q, dict):
            q = {}
            self.calibration["qualifiers"] = q
        return q

    def _set_assertion_qualifiers(self: Assertion, value: dict[str, Any]) -> None:
        self.calibration["qualifiers"] = dict(value or {})

    Assertion.__init__ = _assertion_init_with_qualifiers  # type: ignore[method-assign]
    Assertion.qualifiers = property(
        _get_assertion_qualifiers, _set_assertion_qualifiers
    )  # type: ignore[attr-defined]

MONTH_MAP: dict[str, int] = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

WORD_TO_NUM: dict[str, int] = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
}


@dataclass(slots=True)
class ExtractedFacts:
    """Container for assertions and relations extracted from episodic text."""

    assertions: list[Assertion] = field(default_factory=list)
    relations: list[Relation] = field(default_factory=list)

    def __iter__(self):
        yield self.assertions
        yield self.relations

    def __len__(self) -> int:
        return 2

    def __getitem__(self, index: int) -> list[Any]:
        if index == 0:
            return self.assertions
        elif index == 1:
            return self.relations
        raise IndexError(
            "ExtractedFacts index out of range (0=assertions, 1=relations)"
        )

    @property
    def all_items(self) -> list[Assertion | Relation]:
        return list(self.assertions) + list(self.relations)


@dataclass(frozen=True, slots=True)
class DistilledFact:
    fact_id: str
    speaker_role: str
    category: str
    subject: str
    predicate: str
    value: Any
    valid_from: datetime | None
    valid_to: datetime | None
    is_current: bool
    scope: dict[str, Any] = field(default_factory=dict)


def _to_utc(dt: datetime | None) -> datetime:
    """Normalize datetime to UTC. If None, returns datetime.min with UTC tzinfo. If naive, assumes UTC."""
    if dt is None:
        return datetime.min.replace(tzinfo=UTC)
    return _safe_astimezone_utc(dt)


def _to_utc_opt(dt: datetime | None) -> datetime | None:
    """Normalize datetime to UTC, preserving None. If naive, assumes UTC."""
    if dt is None:
        return None
    return _safe_astimezone_utc(dt)


@dataclass(frozen=True, slots=True)
class TrajectoryStep:
    value: Any
    valid_from: datetime
    valid_to: datetime | None
    status: str  # "CURRENT" or "SUPERSEDED"
    evidence_cids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EntityAttributeTrajectory:
    entity: str
    attribute: str
    steps: tuple[TrajectoryStep, ...]  # chronologically sorted
    current_value: Any

    @property
    def current(self) -> TrajectoryStep | None:
        for s in reversed(self.steps):
            if s.status == "CURRENT":
                return s
        return None

    def as_of(self, dt: datetime) -> TrajectoryStep | None:
        aware_dt = _to_utc(dt)
        for s in self.steps:
            vf = _to_utc(s.valid_from)
            vt = _to_utc_opt(s.valid_to)
            if vf <= aware_dt and (vt is None or aware_dt < vt):
                return s
        return None

    def format_trajectory(self) -> str:
        parts: list[str] = []
        for s in self.steps:
            date_str = s.valid_from.strftime("%Y-%m-%d") if s.valid_from else ""
            if date_str:
                parts.append(
                    f"{s.value} ({date_str}{', CURRENT' if s.status == 'CURRENT' else ''})"
                )
            else:
                parts.append(
                    f"{s.value}{' (CURRENT)' if s.status == 'CURRENT' else ''}"
                )
        return " -> ".join(parts)


@dataclass(frozen=True, slots=True)
class EpisodicUserDigest:
    facts: tuple[DistilledFact, ...]
    trajectories: tuple[EntityAttributeTrajectory, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not isinstance(self.facts, tuple):
            object.__setattr__(self, "facts", tuple(self.facts))
        if not isinstance(self.trajectories, tuple):
            object.__setattr__(self, "trajectories", tuple(self.trajectories))

    def render_markdown(self) -> str:
        lines: list[str] = [
            "=== EPISODIC USER-FACT & STATE DIGEST (AUTHORITATIVE USER STATEMENTS) ===",
            "NOTE: The facts below were authored by the user (speaker_role='user') and represent true state.",
            "They supersede any assistant suggestions, hypotheticals, or speculation.",
            "",
            "## Current State & Facts:",
        ]
        current_facts = [f for f in self.facts if f.is_current]
        if current_facts:
            residences = [f for f in current_facts if f.category == "residence"]
            for f in residences:
                lines.append(f"- Residence: {f.value} [CURRENT]")
            family_pets = [f for f in current_facts if f.category == "family_pet"]
            for f in family_pets:
                lines.append(f"- Family/Pet ({f.predicate}): {f.value} [CURRENT]")
            milestones = [
                f for f in current_facts if f.category in {"education", "milestone"}
            ]
            for f in milestones:
                lines.append(f"- Milestone ({f.predicate}): {f.value} [CURRENT]")
            counts = [f for f in current_facts if f.category == "count"]
            for f in counts:
                lines.append(f"- Quantity/Possession: {f.value} [CURRENT]")
            expenses = [f for f in current_facts if f.category == "expense"]
            for f in expenses:
                lines.append(f"- Expense: {f.value} [CURRENT]")
            durations = [f for f in current_facts if f.category == "duration"]
            for f in durations:
                lines.append(f"- Duration: {f.value} [CURRENT]")
            others = [
                f
                for f in current_facts
                if f.category
                not in {
                    "residence",
                    "family_pet",
                    "education",
                    "milestone",
                    "count",
                    "expense",
                    "duration",
                }
            ]
            for f in others:
                lines.append(f"- {f.predicate}: {f.value} [CURRENT]")
        else:
            lines.append("- (No active user facts recorded)")

        if self.trajectories:
            lines.append("\n## Chronological State Trajectories:")
            for traj in self.trajectories:
                if len(traj.steps) > 1:
                    lines.append(
                        f"- {traj.entity}.{traj.attribute}: {traj.format_trajectory()}"
                    )
                elif len(traj.steps) == 1:
                    if traj.steps[0].status == "CURRENT":
                        lines.append(
                            f"- {traj.entity}.{traj.attribute}: {traj.steps[0].value} (CURRENT)"
                        )
                    else:
                        lines.append(
                            f"- {traj.entity}.{traj.attribute}: {traj.format_trajectory()}"
                        )

        lines.append(
            "========================================================================"
        )
        return "\n".join(lines)


_INACTIVE_ASSERTION_STATUSES = {
    "superseded",
    "retracted",
    "quarantined",
    "contested",
    "expired",
    "archived",
}


def _is_hypothetical_assertion(a: Assertion) -> bool:
    return bool(
        a.qualifiers.get("is_hypothetical")
        or a.qualifiers.get("hypothetical")
        or a.scope.get("is_hypothetical")
        or a.scope.get("hypothetical")
    )


def build_attribute_trajectory(
    assertions: Sequence[Assertion],
    entity: str,
    attribute: str,
) -> EntityAttributeTrajectory:
    """Build a chronological state-evolution trajectory for an entity's attribute (t1 -> t2 -> t3).

    Orders transitions chronologically and explicitly tags the latest valid state as (CURRENT).
    """
    ent_low = entity.strip().lower()
    attr_low = attribute.strip().lower()

    def _matches_pred(p: str) -> bool:
        pl = p.strip().lower()
        if attr_low in {"residence", "lives_in", "lived_in"}:
            return pl in {"residence", "lives_in", "lived_in"}
        if attr_low in {"education", "graduated_from"}:
            return pl in {"education", "graduated_from"}
        if attr_low in {"works_at", "employed_by"}:
            return pl in {"works_at", "employed_by"}
        return pl == attr_low

    matching = [
        a
        for a in assertions
        if a.subject.strip().lower() == ent_low
        and _matches_pred(a.predicate)
        and not _is_hypothetical_assertion(a)
    ]
    if not matching:
        return EntityAttributeTrajectory(
            entity=entity,
            attribute=attribute,
            steps=(),
            current_value=None,
        )

    sorted_assertions = sorted(
        matching,
        key=lambda a: (
            _to_utc(a.valid_from),
            _to_utc(
                getattr(a, "transaction_time", None) or getattr(a, "created_at", None)
            ),
        ),
    )

    steps: list[TrajectoryStep] = []
    n = len(sorted_assertions)
    now_utc = utc_now()

    # Find the latest active and unexpired assertion
    latest_active_idx: int | None = None
    for i in reversed(range(n)):
        a_cand = sorted_assertions[i]
        cand_status = getattr(a_cand, "status", "active") or "active"
        cand_vt_opt = _to_utc_opt(a_cand.valid_to)
        cand_expired = cand_vt_opt is not None and cand_vt_opt < now_utc
        if cand_status not in _INACTIVE_ASSERTION_STATUSES and not cand_expired:
            latest_active_idx = i
            break

    for i, a in enumerate(sorted_assertions):
        is_last = i == n - 1
        vf = (
            _to_utc(a.valid_from)
            if a.valid_from is not None
            else datetime.min.replace(tzinfo=UTC)
        )
        a_status = getattr(a, "status", "active") or "active"

        if i == latest_active_idx:
            status = "CURRENT"
            vt = a.valid_to
        else:
            if a_status in {"retracted", "quarantined", "contested"}:
                status = a_status.upper()
            else:
                status = "SUPERSEDED"
            next_vf = sorted_assertions[i + 1].valid_from or vf if not is_last else None
            vt = a.valid_to if a.valid_to is not None else next_vf

        cids = tuple(str(c) for c in (a.source_evidence_cids or ()))
        steps.append(
            TrajectoryStep(
                value=a.object,
                valid_from=vf,
                valid_to=vt,
                status=status,
                evidence_cids=cids,
            )
        )

    current_val = (
        steps[latest_active_idx].value if latest_active_idx is not None else None
    )
    return EntityAttributeTrajectory(
        entity=entity,
        attribute=attribute,
        steps=tuple(steps),
        current_value=current_val,
    )


def _canonical_attribute(attr: str) -> str:
    al = attr.strip().lower()
    if al in {"residence", "lives_in", "lived_in"}:
        return "residence"
    if al in {"education", "graduated_from"}:
        return "education"
    if al in {"works_at", "employed_by"}:
        return "works_at"
    return al


def build_attribute_trajectories(
    assertions: Sequence[Assertion],
) -> tuple[EntityAttributeTrajectory, ...]:
    """Group assertions by entity and canonical attribute and construct trajectories."""
    groups: dict[tuple[str, str], list[Assertion]] = {}
    for a in assertions:
        if _is_hypothetical_assertion(a):
            continue
        subj = a.subject.strip().lower()
        canonical_p = _canonical_attribute(a.predicate)
        key = (subj, canonical_p)
        groups.setdefault(key, []).append(a)

    trajectories: list[EntityAttributeTrajectory] = []
    for (subj, pred), group in groups.items():
        if len(group) > 1 or (
            group
            and any(
                getattr(a, "status", None) in {"superseded", "retracted", "quarantined"}
                for a in group
            )
        ):
            trajectories.append(build_attribute_trajectory(group, subj, pred))
    return tuple(trajectories)


def build_episodic_user_digest(
    facts: Sequence[Assertion] | ExtractedFacts,
    *,
    as_of: datetime | None = None,
) -> EpisodicUserDigest:
    """Build a high-signal episodic user-fact and state digest from extracted assertions.

    Filters exclusively for user-authored statements (speaker_role="user") and verified user attributes,
    grouping current states, quantities, prices, durations, and active entities above raw dialogue.
    """
    if isinstance(facts, ExtractedFacts):
        raw_assertions = facts.assertions
    elif hasattr(facts, "assertions"):
        raw_assertions = getattr(facts, "assertions", [])
    else:
        raw_assertions = list(facts)

    filtered_assertions: list[Assertion] = []
    for a in raw_assertions:
        s_role = str(a.qualifiers.get("speaker_role") or "user").strip().lower()
        if s_role in {"assistant", "agent", "bot", "ai", "model"}:
            continue
        if a.qualifiers.get("epistemic_class") == "agent_experience":
            continue
        if a.subject.strip().lower() in {"assistant", "agent", "bot", "ai", "model"}:
            continue
        if (
            a.qualifiers.get("is_hypothetical")
            or a.qualifiers.get("hypothetical")
            or a.scope.get("is_hypothetical")
            or a.scope.get("hypothetical")
        ):
            continue
        filtered_assertions.append(a)

    sorted_assertions = sorted(
        filtered_assertions,
        key=lambda a: (
            _to_utc(a.valid_from),
            _to_utc(
                getattr(a, "transaction_time", None) or getattr(a, "created_at", None)
            ),
        ),
    )

    _RESIDENCE_PREDS = {"residence", "lives_in", "lived_in", "resides_in", "moved_to"}
    now = utc_now()

    def _open_now(a: Assertion) -> bool:
        # A stated end still ahead (a temporary state) is current until it passes.
        return a.valid_to is None or _to_utc(a.valid_to) > now

    latest_single_value: dict[tuple[str, str], Assertion] = {}
    for a in sorted_assertions:
        cat_key = a.predicate.lower()
        if cat_key in _RESIDENCE_PREDS:
            if getattr(a, "status", "active") not in _INACTIVE_ASSERTION_STATUSES and _open_now(a):
                latest_single_value[(a.subject.lower(), "residence")] = a

    _NEVER_VALID_AS_OF = {"retracted", "quarantined", "contested"}
    latest_single_value_as_of: dict[tuple[str, str], Assertion] = {}
    if as_of is not None:
        aware_as_of = _to_utc(as_of)
        for a in sorted_assertions:
            cat_key = a.predicate.lower()
            if cat_key in _RESIDENCE_PREDS:
                vf = _to_utc(a.valid_from)
                vt = _to_utc_opt(a.valid_to)
                a_stat = getattr(a, "status", "active") or "active"
                if (
                    vf <= aware_as_of
                    and (vt is None or aware_as_of < vt)
                    and a_stat not in _NEVER_VALID_AS_OF
                ):
                    latest_single_value_as_of[(a.subject.lower(), "residence")] = a

    distilled: list[DistilledFact] = []
    for a in sorted_assertions:
        pred_low = a.predicate.lower()
        is_single = pred_low in _RESIDENCE_PREDS
        if as_of is not None:
            aware_as_of = _to_utc(as_of)
            vf = _to_utc(a.valid_from)
            vt = _to_utc_opt(a.valid_to)
            a_stat = getattr(a, "status", "active") or "active"
            in_window = (
                (vf <= aware_as_of)
                and (vt is None or aware_as_of < vt)
                and (
                    a_stat not in _INACTIVE_ASSERTION_STATUSES
                    or a_stat == "superseded"
                    or (vt is not None and aware_as_of < vt)
                )
                and a_stat not in _NEVER_VALID_AS_OF
            )
            if is_single:
                latest = latest_single_value_as_of.get((a.subject.lower(), "residence"))
                is_curr = in_window and (a is latest)
            else:
                is_curr = in_window
        elif is_single:
            latest = latest_single_value.get((a.subject.lower(), "residence"))
            is_curr = (
                (a is latest)
                and (getattr(a, "status", "active") not in _INACTIVE_ASSERTION_STATUSES)
                and _open_now(a)
            )
        else:
            is_curr = (
                getattr(a, "status", "active") not in _INACTIVE_ASSERTION_STATUSES
            ) and _open_now(a)

        if pred_low in _RESIDENCE_PREDS:
            cat = "residence"
        elif pred_low in {"has_family", "has_pet", "breed"} or pred_low.startswith(
            "has_"
        ):
            cat = "family_pet"
        elif pred_low in {"expense", "spent_on"}:
            cat = "expense"
        elif pred_low in {"count", "owns"}:
            cat = "count"
        elif (
            pred_low in {"duration", "for_duration", "stayed_for"}
            or "duration" in a.scope
        ):
            cat = "duration"
        elif pred_low in {"education", "graduated_from"}:
            cat = "education"
        elif pred_low in {"milestone", "works_at", "employed_by", "married_to"}:
            cat = "milestone"
        else:
            cat = a.scope.get("category") or "user_state"

        distilled.append(
            DistilledFact(
                fact_id=a.id,
                speaker_role=str(a.qualifiers.get("speaker_role") or "user"),
                category=cat,
                subject=a.subject,
                predicate=a.predicate,
                value=a.object,
                valid_from=a.valid_from,
                valid_to=a.valid_to,
                is_current=is_curr,
                scope=dict(a.scope or {}),
            )
        )

    trajectories = build_attribute_trajectories(filtered_assertions)
    return EpisodicUserDigest(facts=tuple(distilled), trajectories=trajectories)


def parse_explicit_date(date_str: str | None) -> datetime | None:
    """Parse an explicit date, month+year, or 4-digit year into a UTC datetime."""
    if not date_str:
        return None
    cleaned = date_str.strip().strip(",.;")
    if not cleaned:
        return None

    # 1. Full date: Month Day, Year (e.g. "May 4, 2018", "June 15 2020", "October 12, 2015")
    m_full = re.search(
        r"(?i)\b(january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(19\d\d|20\d\d)\b",
        cleaned,
    )
    if m_full:
        month_name = m_full.group(1).lower()
        day = int(m_full.group(2))
        year = int(m_full.group(3))
        month = MONTH_MAP.get(month_name, 1)
        try:
            return datetime(year, month, day, 0, 0, 0, tzinfo=UTC)
        except ValueError:
            pass

    # 2. ISO date: YYYY-MM-DD
    m_iso = re.search(r"\b(19\d\d|20\d\d)-(\d{2})-(\d{2})\b", cleaned)
    if m_iso:
        try:
            return datetime(
                int(m_iso.group(1)),
                int(m_iso.group(2)),
                int(m_iso.group(3)),
                0,
                0,
                0,
                tzinfo=UTC,
            )
        except ValueError:
            pass

    # 3. Month and Year: (e.g. "May 2018", "August 2023")
    m_my = re.search(
        r"(?i)\b(january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.?\s+(19\d\d|20\d\d)\b",
        cleaned,
    )
    if m_my:
        month_name = m_my.group(1).lower()
        year = int(m_my.group(2))
        month = MONTH_MAP.get(month_name, 1)
        return datetime(year, month, 1, 0, 0, 0, tzinfo=UTC)

    # 4. 4-digit Year: (e.g. "2021", "2024")
    m_yr = re.search(r"\b(19\d\d|20\d\d)\b", cleaned)
    if m_yr:
        year = int(m_yr.group(1))
        return datetime(year, 1, 1, 0, 0, 0, tzinfo=UTC)

    return None


def _clean_location(loc: str) -> str:
    cleaned = loc.strip().strip(",.;!? ")
    # Strip trailing "in 2024" or "now" or "today" or "recently"
    cleaned = re.sub(
        r"(?i)\s+(?:in\s+\d{4}|now|today|recently|currently|with\s+.*|and\s+.*|"
        r"for\s+the\s+next\s+.*|for\s+(?:a|an|\d+|one|two|three|four|five|six)\s+(?:day|week|month|year)s?\b.*|"
        r"until\s+.*|till\s+.*|through\s+.*|while\s+.*|this\s+(?:week|month)|temporarily|for\s+now)$",
        "",
        cleaned,
    )
    return cleaned.strip()


def classify_epistemic_fact(text: str, speaker_role: str = "user") -> str:
    """Classify an episodic statement into one of four biomimetic epistemic classes:
    - 'world_fact': objective external statements without personal/agent experiential framing
    - 'agent_experience': assistant/agent actions, tool executions, or assistant-attributed experiences
    - 'user_experience': first-person user experiences, preferences, possessions, or personal states
    - 'observation': sensory/observational statements ('I noticed', 'It seems', 'Observed that', etc.)
    """
    raw_role = (speaker_role or "user").strip().lower()
    cleaned = (text or "").strip()

    # Check inline speaker prefix if present
    m_prefix = re.match(
        r"(?i)^(assistant|agent|bot|ai|model|user|human|observer|observation|sensor|monitor)\s*:\s*(.*)$",
        cleaned,
    )
    if m_prefix:
        prefix_role = m_prefix.group(1).lower()
        cleaned = m_prefix.group(2).strip()
        if prefix_role in {"assistant", "agent", "bot", "ai", "model"}:
            raw_role = "assistant"
        elif prefix_role in {"observer", "observation", "sensor", "monitor"}:
            raw_role = "observation"
        elif prefix_role in {"user", "human"}:
            raw_role = "user"

    if raw_role in {"observer", "observation", "sensor", "monitor"}:
        return "observation"

    # Explicit observational markers
    if re.search(
        r"(?i)\b(?:(?:i|we)\s+(?:noticed|observed|saw|spotted|witnessed|overheard|detected|heard)|"
        r"(?:it\s+)?(?:seem(?:s|ed)?|appear(?:s|ed)?|look(?:s|ed)?\s+like|sound(?:s|ed)?\s+like)\b|"
        r"(?:observed|noticed|detected|witnessed)\s+that\b|"
        r"^observed\b|^observation\b|^apparently\b)",
        cleaned,
    ):
        return "observation"

    if raw_role in {"assistant", "agent", "bot", "ai", "model"}:
        return "agent_experience"

    # Explicit assistant/agent references in text
    if re.search(
        r"(?i)\b(?:the\s+(?:assistant|agent|bot|ai)|(?:assistant|agent)\s+(?:recommended|suggested|executed|ran|generated|retrieved|searched|found|updated|deployed|created|fixed|checked))\b",
        cleaned,
    ):
        return "agent_experience"

    # First-person user experiences, preferences, family, possessions, or actions
    if re.search(
        r"(?i)\b(?:i|i'm|i've|i'd|i'll|me|my|mine|myself|we|we're|we've|we'd|we'll|us|our|ours|ourselves)\b",
        cleaned,
    ):
        return "user_experience"

    return "world_fact"


def _end_of_month_dt(year: int, month: int) -> datetime:
    last_day = calendar.monthrange(year, month)[1]
    return datetime(year, month, last_day, 23, 59, 59, tzinfo=UTC)


def _parse_number_token(token: str) -> int:
    t = token.strip().lower()
    if t in {"a", "an"}:
        return 1
    if t.isdigit():
        return int(t)
    return WORD_TO_NUM.get(t, 1)


def parse_relative_or_prose_date(
    text: str,
    reference_time: datetime | None = None,
) -> tuple[datetime | None, datetime | None, str]:
    """Resolve explicit, quarter, part-of-year, seasonal, and relative date expressions.

    Returns (occurrence_start, occurrence_end, temporal_precision) where temporal_precision
    is one of 'day', 'week', 'month', 'quarter', 'season', 'year', or 'none'.
    """
    if not text or not text.strip():
        return None, None, "none"
    cleaned = text.strip()
    ref = (
        reference_time.astimezone(UTC)
        if (reference_time is not None and reference_time.tzinfo is not None)
        else (
            reference_time.replace(tzinfo=UTC)
            if reference_time is not None
            else utc_now()
        )
    )

    # 1. Relative offset from an explicit date: "N days/weeks/months/years after/before <explicit date>"
    m_rel_explicit = re.search(
        r"(?i)\b(\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+"
        r"(day|week|month|year)s?\s+(after|before|following|prior\s+to)\s+([A-Za-z0-9,.\s-]+)",
        cleaned,
    )
    if m_rel_explicit:
        n = _parse_number_token(m_rel_explicit.group(1))
        unit = m_rel_explicit.group(2).lower()
        direction = (
            -1 if m_rel_explicit.group(3).lower().startswith(("before", "prior")) else 1
        )
        anchor = parse_explicit_date(m_rel_explicit.group(4))
        if anchor is not None:
            if unit == "day":
                dt = anchor + timedelta(days=direction * n)
                return (
                    datetime(dt.year, dt.month, dt.day, 0, 0, 0, tzinfo=UTC),
                    datetime(dt.year, dt.month, dt.day, 23, 59, 59, tzinfo=UTC),
                    "day",
                )
            if unit == "week":
                dt = anchor + timedelta(days=7 * direction * n)
                return (
                    datetime(dt.year, dt.month, dt.day, 0, 0, 0, tzinfo=UTC),
                    datetime(dt.year, dt.month, dt.day, 23, 59, 59, tzinfo=UTC),
                    "day",
                )
            if unit == "month":
                total_m = (anchor.year * 12 + (anchor.month - 1)) + direction * n
                y, m0 = divmod(total_m, 12)
                m_val = m0 + 1
                day = min(anchor.day, calendar.monthrange(y, m_val)[1])
                start_dt = datetime(y, m_val, day, 0, 0, 0, tzinfo=UTC)
                return start_dt, _end_of_month_dt(y, m_val), "month"
            if unit == "year":
                y = anchor.year + direction * n
                return (
                    datetime(y, 1, 1, 0, 0, 0, tzinfo=UTC),
                    datetime(y, 12, 31, 23, 59, 59, tzinfo=UTC),
                    "year",
                )

    # 2. Quarter expressions: "Q1 2024", "in Q3 2023", "2024 Q2"
    m_quarter = re.search(
        r"(?i)\bQ([1-4])\s*(?:of\s+)?(19\d\d|20\d\d)\b|\b(19\d\d|20\d\d)\s*[-/]?\s*Q([1-4])\b",
        cleaned,
    )
    if m_quarter:
        q = int(m_quarter.group(1) or m_quarter.group(4))
        y = int(m_quarter.group(2) or m_quarter.group(3))
        start_month = (q - 1) * 3 + 1
        end_month = start_month + 2
        return (
            datetime(y, start_month, 1, 0, 0, 0, tzinfo=UTC),
            _end_of_month_dt(y, end_month),
            "quarter",
        )

    # 3. Part-of-year expressions: "early 2023", "mid 2022", "late 2024" -> 4-month interval, precision "season"
    m_part = re.search(
        r"(?i)\b(early|mid|middle\s+of|late|beginning\s+of|end\s+of)[\s-]+(?:of\s+)?(19\d\d|20\d\d)\b",
        cleaned,
    )
    if m_part:
        part = m_part.group(1).lower()
        y = int(m_part.group(2))
        if part.startswith(("early", "begin")):
            return (
                datetime(y, 1, 1, 0, 0, 0, tzinfo=UTC),
                _end_of_month_dt(y, 4),
                "season",
            )
        if part.startswith("mid"):
            return (
                datetime(y, 5, 1, 0, 0, 0, tzinfo=UTC),
                _end_of_month_dt(y, 8),
                "season",
            )
        return datetime(y, 9, 1, 0, 0, 0, tzinfo=UTC), _end_of_month_dt(y, 12), "season"

    # 4. Seasonal expressions with explicit year: "summer 2022", "winter 2023", "spring of 2021", "fall 2020"
    m_season_yr = re.search(
        r"(?i)\b(spring|summer|fall|autumn|winter)\s+(?:of\s+)?(19\d\d|20\d\d)\b",
        cleaned,
    )
    if m_season_yr:
        season = m_season_yr.group(1).lower()
        y = int(m_season_yr.group(2))
        return _season_interval(season, y)

    # 5. Relative seasonal expressions: "last summer", "last spring", "last fall", "last winter", "this summer"
    m_rel_season = re.search(
        r"(?i)\b(last|this|previous)\s+(spring|summer|fall|autumn|winter)\b",
        cleaned,
    )
    if m_rel_season:
        mod = m_rel_season.group(1).lower()
        season = m_rel_season.group(2).lower()
        y = ref.year - 1 if mod in {"last", "previous"} else ref.year
        return _season_interval(season, y)

    # 6. Relative offsets to reference_time: "N days/weeks/months/years ago"
    m_ago = re.search(
        r"(?i)\b(\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+"
        r"(day|week|month|year)s?\s+ago\b",
        cleaned,
    )
    if m_ago:
        n = _parse_number_token(m_ago.group(1))
        unit = m_ago.group(2).lower()
        if unit == "day":
            dt = ref - timedelta(days=n)
            return (
                datetime(dt.year, dt.month, dt.day, 0, 0, 0, tzinfo=UTC),
                datetime(dt.year, dt.month, dt.day, 23, 59, 59, tzinfo=UTC),
                "day",
            )
        if unit == "week":
            dt = ref - timedelta(days=7 * n)
            return (
                datetime(dt.year, dt.month, dt.day, 0, 0, 0, tzinfo=UTC),
                datetime(dt.year, dt.month, dt.day, 23, 59, 59, tzinfo=UTC),
                "day",
            )
        if unit == "month":
            total_m = (ref.year * 12 + (ref.month - 1)) - n
            y, m0 = divmod(total_m, 12)
            m_val = m0 + 1
            return (
                datetime(y, m_val, 1, 0, 0, 0, tzinfo=UTC),
                _end_of_month_dt(y, m_val),
                "month",
            )
        if unit == "year":
            y = ref.year - n
            return (
                datetime(y, 1, 1, 0, 0, 0, tzinfo=UTC),
                datetime(y, 12, 31, 23, 59, 59, tzinfo=UTC),
                "year",
            )

    # 7. "last month", "last year", "yesterday", "today"
    if re.search(r"(?i)\blast\s+month\b", cleaned):
        total_m = (ref.year * 12 + (ref.month - 1)) - 1
        y, m0 = divmod(total_m, 12)
        m_val = m0 + 1
        return (
            datetime(y, m_val, 1, 0, 0, 0, tzinfo=UTC),
            _end_of_month_dt(y, m_val),
            "month",
        )
    if re.search(r"(?i)\blast\s+year\b", cleaned):
        y = ref.year - 1
        return (
            datetime(y, 1, 1, 0, 0, 0, tzinfo=UTC),
            datetime(y, 12, 31, 23, 59, 59, tzinfo=UTC),
            "year",
        )
    # Day-level deictic dates share the write-time anchor resolver so facts and evidence agree.
    days = {
        a.resolved_date
        for a in resolve_inline_temporal_expressions(
            cleaned, session_index=0, turn_index=0, speaker="user",
            anchor_date=ref.date(), query_date=ref.date(),
        )
        if not a.is_ambiguous
    }
    if len(days) == 1:
        dt = next(iter(days))
        return (
            datetime(dt.year, dt.month, dt.day, 0, 0, 0, tzinfo=UTC),
            datetime(dt.year, dt.month, dt.day, 23, 59, 59, tzinfo=UTC),
            "day",
        )

    # 8. Explicit dates via parse_explicit_date (precision "day", "month", or "year")
    m_full = re.search(
        r"(?i)\b(january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(19\d\d|20\d\d)\b",
        cleaned,
    )
    if m_full:
        dt = parse_explicit_date(m_full.group(0))
        if dt is not None:
            return (
                dt,
                datetime(dt.year, dt.month, dt.day, 23, 59, 59, tzinfo=UTC),
                "day",
            )

    m_iso = re.search(r"\b(19\d\d|20\d\d)-(\d{2})-(\d{2})\b", cleaned)
    if m_iso:
        dt = parse_explicit_date(m_iso.group(0))
        if dt is not None:
            return (
                dt,
                datetime(dt.year, dt.month, dt.day, 23, 59, 59, tzinfo=UTC),
                "day",
            )

    m_my = re.search(
        r"(?i)\b(january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.?\s+(19\d\d|20\d\d)\b",
        cleaned,
    )
    if m_my:
        dt = parse_explicit_date(m_my.group(0))
        if dt is not None:
            return dt, _end_of_month_dt(dt.year, dt.month), "month"

    m_yr = re.search(r"\b(19\d\d|20\d\d)\b", cleaned)
    if m_yr:
        dt = parse_explicit_date(m_yr.group(0))
        if dt is not None:
            return dt, datetime(dt.year, 12, 31, 23, 59, 59, tzinfo=UTC), "year"

    return None, None, "none"


def _season_interval(season: str, year: int) -> tuple[datetime, datetime, str]:
    s = season.lower()
    if s == "spring":
        return (
            datetime(year, 3, 1, 0, 0, 0, tzinfo=UTC),
            _end_of_month_dt(year, 5),
            "season",
        )
    if s == "summer":
        return (
            datetime(year, 6, 1, 0, 0, 0, tzinfo=UTC),
            _end_of_month_dt(year, 8),
            "season",
        )
    if s in {"fall", "autumn"}:
        return (
            datetime(year, 9, 1, 0, 0, 0, tzinfo=UTC),
            _end_of_month_dt(year, 11),
            "season",
        )
    # winter: Dec 1 to Dec 31 of that year (keeps both start and end in `year`)
    return (
        datetime(year, 12, 1, 0, 0, 0, tzinfo=UTC),
        _end_of_month_dt(year, 12),
        "season",
    )


class OpenDomainFacts(list[Assertion]):
    """List of Assertion objects that also exposes .assertions and .relations like ExtractedFacts."""

    def __init__(
        self, assertions: Sequence[Assertion] = (), relations: Sequence[Relation] = ()
    ) -> None:
        super().__init__(assertions)
        self.relations: list[Relation] = list(relations)

    @property
    def assertions(self) -> list[Assertion]:
        return list(self)

    @property
    def all_items(self) -> list[Assertion | Relation]:
        return list(self) + list(self.relations)


_OPEN_DOMAIN_STOP_SUBJECTS = frozenset(
    {
        "what",
        "who",
        "when",
        "where",
        "why",
        "how",
        "which",
        "there",
        "here",
        "it",
        "this",
        "that",
        "these",
        "those",
        "hello",
        "hi",
        "hey",
        "thanks",
        "thank",
        "please",
        "okay",
        "ok",
        "yes",
        "no",
    }
)
_DETERMINER_TOKENS = frozenset({"the", "a", "an", "my", "our", "this", "that", "these", "those"})
_COPULA_VERBS = frozenset({"is", "are", "was", "were", "am", "be", "been", "being"})
_BARE_PRONOUN_OBJECTS = frozenset(
    {
        "it",
        "this",
        "that",
        "these",
        "those",
        "something",
        "anything",
        "everything",
        "nothing",
        "someone",
        "anyone",
        "everyone",
        "none",
        "one",
    }
)
_VACUOUS_GENERIC_NOUNS = frozenset(
    {
        "memory",
        "tool",
        "system",
        "language",
        "project",
        "program",
        "application",
        "app",
        "service",
        "file",
        "thing",
        "item",
        "concept",
        "feature",
        "bug",
        "issue",
        "test",
        "helper",
        "module",
        "database",
        "pet",
        "animal",
        "creature",
        "software",
        "library",
        "package",
        "framework",
        "platform",
        "server",
        "client",
        "script",
        "command",
        "function",
        "class",
        "method",
        "object",
        "entity",
        "record",
        "value",
        "string",
        "number",
        "type",
        "kind",
        "category",
        "example",
        "placeholder",
        "device",
        "machine",
        "computer",
        "person",
        "human",
        "user",
        "stuff",
        "data",
        "code",
        "text",
        "word",
        "term",
        "name",
        "component",
        "utility",
        "engine",
        "product",
        "resource",
        "asset",
        "document",
        "note",
        "fact",
        "task",
        "process",
        "worker",
        "agent",
        "bot",
        "model",
    }
)
_VACUOUS_MODIFIERS = frozenset(
    {
        "simple",
        "basic",
        "general",
        "generic",
        "common",
        "standard",
        "good",
        "great",
        "cool",
        "nice",
        "useful",
        "helpful",
        "trivial",
        "plain",
        "regular",
        "ordinary",
        "typical",
        "normal",
    }
)
_VACUOUS_MOD_PATTERN = "|".join(sorted(_VACUOUS_MODIFIERS))
_HEDGING_ADVERBS = frozenset(
    {
        "just",
        "simply",
        "merely",
        "only",
        "basically",
        "essentially",
        "really",
        "very",
        "quite",
        "pretty",
        "fairly",
        "rather",
        "mostly",
        "generally",
        "literally",
        "still",
        "always",
    }
)
_VACUOUS_MOD_OR_HEDGE_PATTERN = "|".join(sorted(_VACUOUS_MODIFIERS | _HEDGING_ADVERBS))
_HEDGE_ADVERB_RE = re.compile(
    rf"^(?:(?:{'|'.join(sorted(_HEDGING_ADVERBS))})\s+)+",
    re.I,
)
_VACUOUS_OR_HEDGE_RE = re.compile(
    rf"^(?:(?:{'|'.join(sorted(_VACUOUS_MODIFIERS | _HEDGING_ADVERBS))})\s+)+",
    re.I,
)
_TAXONOMY_WRAPPER_RE = re.compile(
    rf"^(?:(?:{'|'.join(sorted(_VACUOUS_MODIFIERS | _HEDGING_ADVERBS))})\s+)*"
    r"(?:kinds?|types?|sorts?|forms?|pieces?|examples?)\s+of\s+(?:(?:a|an)\s+)?",
    re.I,
)


def _strip_vacuous_mods_for_identity(phrase: str, *, unwrap_taxonomy: bool = False) -> str:
    s = phrase.strip()
    while True:
        prev = s
        s = _VACUOUS_OR_HEDGE_RE.sub("", s).strip()
        if unwrap_taxonomy:
            s = _TAXONOMY_WRAPPER_RE.sub("", s).strip()
        if s == prev:
            return s
_AUX_COPULA_PREDS = frozenset(
    {
        "has_been",
        "have_been",
        "had_been",
        "will_be",
        "would_be",
        "can_be",
        "could_be",
        "should_be",
        "may_be",
        "might_be",
        "must_be",
    }
)
_AUX_MODAL_TOKENS = frozenset(
    {
        "do",
        "does",
        "did",
        "can",
        "could",
        "will",
        "would",
        "should",
        "shall",
        "must",
        "may",
        "might",
        "have",
        "has",
        "had",
        "cannot",
        "not",
        "never",
    }
)
_COORD_CONJ_TOKENS = frozenset({"and", "or", "but"})
_NON_VERB_PRED_TOKENS = frozenset(
    {
        "and",
        "or",
        "but",
        "nor",
        "yet",
        "so",
        "for",
        "with",
        "from",
        "into",
        "onto",
        "upon",
        "about",
        "after",
        "before",
        "during",
        "while",
        "because",
        "although",
        "though",
        "since",
        "unless",
        "until",
        "than",
        "then",
        "also",
        "very",
        "too",
        "quite",
        "just",
        "only",
        "even",
        "still",
        "already",
        "now",
        "here",
        "there",
    }
)
_PLURAL_CHE_E_NOUNS = frozenset(
    {
        "caches",
        "niches",
        "psyches",
        "cliches",
        "avalanches",
        "headaches",
        "toothaches",
        "backaches",
        "earaches",
        "stomachaches",
    }
)
_PLURAL_S_EXCEPTIONS = frozenset(
    {
        "aliases",
        "atlases",
        "biases",
        "bonuses",
        "buses",
        "campuses",
        "canvases",
        "censuses",
        "choruses",
        "circuses",
        "consensuses",
        "corpuses",
        "focuses",
        "gases",
        "geniuses",
        "irises",
        "lenses",
        "minibuses",
        "nexuses",
        "omnibuses",
        "pluses",
        "statuses",
        "syllabuses",
        "terminuses",
        "viruses",
    }
)
_PLURAL_ACRONYM_IS_NOUNS = frozenset(
    {
        "apis", "clis", "dbs", "guis", "ids", "ips", "kpis", "prs", "uis", "uris", "urls", "vms",
        "slos", "slas", "crds", "jwts", "sdks", "orms", "cpus", "gpus",
    }
)


_SINGULAR_AS_NOUNS = frozenset(
    {"alias", "atlas", "bias", "canvas", "christmas", "gas", "pancreas"}
)
_IRREGULAR_PLURAL_SINGULARS = {
    "analyses": "analysis",
    "theses": "thesis",
    "crises": "crisis",
    "hypotheses": "hypothesis",
    "syntheses": "synthesis",
    "diagnoses": "diagnosis",
    "synopses": "synopsis",
    "parentheses": "parenthesis",
    "ellipses": "ellipsis",
    "oases": "oasis",
    "emphases": "emphasis",
    "geneses": "genesis",
    "indices": "index",
    "matrices": "matrix",
    "vertices": "vertex",
    "appendices": "appendix",
    "codices": "codex",
    "vortices": "vortex",
    "helices": "helix",
    "quizzes": "quiz",
    "fezzes": "fez",
    "whizzes": "whiz",
    "phenomena": "phenomenon",
    "criteria": "criterion",
    "automata": "automaton",
    "memoranda": "memorandum",
    "spectra": "spectrum",
    "strata": "stratum",
    "addenda": "addendum",
    "errata": "erratum",
    "curricula": "curriculum",
    "stimuli": "stimulus",
    "radii": "radius",
    "foci": "focus",
    "nuclei": "nucleus",
    "fungi": "fungus",
    "cacti": "cactus",
    "alumni": "alumnus",
    "syllabi": "syllabus",
    "termini": "terminus",
    "antennae": "antenna",
    "formulae": "formula",
    "nebulae": "nebula",
    "vertebrae": "vertebra",
    "larvae": "larva",
}
_ALT_PLURAL_SINGULARS = {
    "bases": ("basis", "base"),
    "axes": ("axis", "axe", "ax"),
}


def _singularize_tautology_token(token: str) -> str:
    raw = token.strip()
    if len(raw) >= 3 and raw.endswith("s") and raw[:-1].isupper():
        return raw[:-1].lower()
    if len(raw) >= 4 and raw.endswith("es") and raw[:-2].isupper():
        return raw[:-2].lower()
    w = raw.lower()
    if w in _PLURAL_ACRONYM_IS_NOUNS:
        return w[:-1]
    if w in _IRREGULAR_PLURAL_SINGULARS:
        return _IRREGULAR_PLURAL_SINGULARS[w]
    if w in _ALT_PLURAL_SINGULARS:
        return _ALT_PLURAL_SINGULARS[w][0]
    if len(w) <= 3 or w in _SINGULAR_AS_NOUNS:
        return w
    if w in _PLURAL_S_EXCEPTIONS:
        return w[:-2]
    if w in _PLURAL_CHE_E_NOUNS:
        return w[:-1]
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith(("ches", "shes", "sses", "xes", "zes")) and len(w) > 4:
        return w[:-2]
    if w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def _canonical_tautology_phrase(phrase: str) -> str:
    tokens = phrase.split()
    if not tokens:
        return ""
    return " ".join([*(t.lower() for t in tokens[:-1]), _singularize_tautology_token(tokens[-1])])


def _canonical_tautology_variants(phrase: str) -> set[str]:
    tokens = phrase.split()
    if not tokens:
        return set()
    prefix = [t.lower() for t in tokens[:-1]]
    last_raw = tokens[-1]
    last_low = last_raw.lower()
    singulars = [_singularize_tautology_token(last_raw)]
    if last_low in _ALT_PLURAL_SINGULARS:
        for alt in _ALT_PLURAL_SINGULARS[last_low]:
            if alt not in singulars:
                singulars.append(alt)
    return {" ".join([*prefix, s]) for s in singulars}


def _strip_tautology_articles(text: str) -> str:
    s = re.sub(r"\s+", " ", text.strip().strip(",.;:!?"))
    s = _HEDGE_ADVERB_RE.sub("", s).strip()
    s = re.sub(r"^(?:the|a|an|my|our|this|that|these|those)\s+", "", s, flags=re.I).strip()
    return _HEDGE_ADVERB_RE.sub("", s).strip()


def _is_trivial_copular_tautology(
    subj: str,
    pred: str,
    obj: str,
    *,
    raw_subj: str = "",
    is_owned_copula: bool = False,
) -> bool:
    obj_clean = re.sub(r"\s+", " ", obj.strip().strip(",.;:!?"))
    if not obj_clean:
        return True
    obj_low = obj_clean.lower()

    # Keep explicit negations (e.g. "My server is not a toy") except bare pronoun objects
    if obj_low in _BARE_PRONOUN_OBJECTS:
        return True
    pred_parts = set(pred.split("_"))
    if obj_low.startswith(("not ", "never ")) or "not" in pred_parts or "never" in pred_parts:
        return False

    # 1. Indefinite generic subject: "A server is a program" / "An app is ..."
    if raw_subj and re.match(r"^(?:a|an)\s+", raw_subj.strip(), re.I):
        return True

    # 2. Self-identity: "X is X" modulo articles, case, whitespace, singular/plural head noun
    norm_subj = (
        pred.replace("_", " ").strip()
        if is_owned_copula
        else _strip_tautology_articles(raw_subj or subj)
    )
    norm_obj = _strip_tautology_articles(obj_clean)
    canon_subj_vars = _canonical_tautology_variants(norm_subj)
    canon_obj_vars = _canonical_tautology_variants(norm_obj)
    if canon_subj_vars and canon_obj_vars and (canon_subj_vars & canon_obj_vars):
        return True
    canon_subj_novac_vars = _canonical_tautology_variants(
        _strip_vacuous_mods_for_identity(norm_subj)
    )
    canon_obj_novac_vars = _canonical_tautology_variants(
        _strip_vacuous_mods_for_identity(norm_obj, unwrap_taxonomy=True)
    )
    if canon_subj_novac_vars and canon_obj_novac_vars and (canon_subj_novac_vars & canon_obj_novac_vars):
        return True

    # 3. Vacuous category: "is [just] a/an [vacuous_mods] <generic_noun>",
    #    "are [vacuous_mods] <generic_plural_noun>", or taxonomy wrapper
    obj_for_cat = _HEDGE_ADVERB_RE.sub("", obj_clean).strip()
    obj_tokens = obj_for_cat.split()
    last_obj_tok = obj_tokens[-1] if obj_tokens else ""
    obj_is_plural = bool(
        last_obj_tok and _singularize_tautology_token(last_obj_tok) != last_obj_tok.lower()
    )
    m_tax_direct = re.match(
        rf"^(?:(?:{_VACUOUS_MOD_OR_HEDGE_PATTERN})\s+)*"
        r"(?:(?:kind|type|sort|form|piece|example)\s+of\s+(?:a|an)\s+|"
        r"(?:kinds|types|sorts|forms|pieces|examples)\s+of\s+)(.+)$",
        obj_for_cat,
        re.I,
    )
    if pred == "is_a":
        after_article = obj_for_cat
    else:
        m_art = re.match(r"^(?:a|an)\s+(.+)$", obj_for_cat, re.I)
        if m_art:
            after_article = m_art.group(1).strip()
        elif m_tax_direct:
            after_article = obj_for_cat
        elif pred in {"are", "were"} or ((is_owned_copula or pred in _AUX_COPULA_PREDS) and obj_is_plural):
            after_article = obj_for_cat
        else:
            return False

    after_article = _HEDGE_ADVERB_RE.sub("", after_article).strip()
    m_tax = re.match(
        rf"^(?:(?:{_VACUOUS_MOD_OR_HEDGE_PATTERN})\s+)*(?:kinds?|types?|sorts?|forms?|pieces?|examples?)\s+of\s+(?:(?:a|an)\s+)?(.+)$",
        after_article,
        re.I,
    )
    phrase = m_tax.group(1).strip() if m_tax else after_article
    if not phrase:
        return True

    conjuncts = [
        c.strip()
        for c in re.split(r"\s+(?:and|or)\s+(?:(?:a|an)\s+)?", phrase, flags=re.I)
        if c.strip()
    ]
    if not conjuncts:
        return True

    for conj in conjuncts:
        tokens = conj.split()
        # Any digit/version ("PostgreSQL 16") or capitalized token ("Beagle", "MacBook Pro", "Stripe") is non-vacuous
        if any(any(ch.isdigit() for ch in tok) for tok in tokens):
            return False
        if any(tok[0].isupper() for tok in tokens if tok):
            return False
        while tokens and tokens[0].lower() in (_VACUOUS_MODIFIERS | _HEDGING_ADVERBS):
            tokens = tokens[1:]
        if not tokens:
            return False
        head_singular = _singularize_tautology_token(tokens[-1])
        if len(tokens) != 1 or head_singular not in _VACUOUS_GENERIC_NOUNS:
            return False
    return True


_NEG_CONTR_RE = (
    r"isn't|aren't|wasn't|weren't|don't|doesn't|didn't|can't|couldn't|"
    r"won't|wouldn't|shouldn't|shan't|mustn't|mightn't|hasn't|haven't|hadn't"
)
_CLAUSE_SUBJ_START_BLOCK = (
    rf"(?!(?i:is|are|was|were|am|be|been|being|do|does|did|can|cannot|could|will|would|"
    rf"should|shall|must|may|might|have|has|had|not|never|and|or|but|{_NEG_CONTR_RE})\b)"
)
_CLAUSE_SUBJ_CONT_BLOCK = (
    rf"(?!(?i:is|are|was|were|am|be|been|being|do|does|did|can|cannot|could|will|would|"
    rf"should|shall|must|may|might|have|has|had|not|never|and|or|but|"
    rf"that|which|who|whom|whose|where|when|{_NEG_CONTR_RE})\b)"
)
_CLAUSE_SUBJ_RE = (
    rf"(?:(?i:the|a|an|my|our|this|that)\s+{_CLAUSE_SUBJ_START_BLOCK}[A-Za-z][A-Za-z0-9_.-]*"
    rf"(?:\s+{_CLAUSE_SUBJ_CONT_BLOCK}[A-Za-z0-9_.-]+){{0,4}}"
    rf"|(?i:it|he|she|they)"
    rf"|[A-Z][A-Za-z0-9_.-]*(?:\s+(?:and\s+)?{_CLAUSE_SUBJ_START_BLOCK}[A-Z0-9][A-Za-z0-9_.-]*){{0,4}})"
)
_CLAUSE_VERB_RE = (
    r"(?i:is|are|was|were|am|isn't|aren't|wasn't|weren't)\b"
    r"|(?i:(?:do|does|did|can|cannot|could|will|would|should|shall|may|might|must|have|has|had|"
    r"don't|doesn't|didn't|can't|couldn't|won't|wouldn't|shouldn't|shan't|mustn't|mightn't|hasn't|haven't|hadn't)"
    r"\s+(?:not\s+|never\s+)?(?:be|been|[a-z]{3,}))\b"
    r"|[a-z]{3,}\b"
)
_CLAUSE_SUBJ_ANCHORED_RE = re.compile(rf"^(?:{_CLAUSE_SUBJ_RE})$")
_CLAUSE_VERB_AFTER_RE = re.compile(
    rf"^(?P<verb>{_CLAUSE_VERB_RE})(?P<after>\s+[^\n]+|[.!?]*$)"
)
_COORD_AND_BUT_RE = re.compile(r"\s+(?i:and|but)\s+")
_PAST_FINITE_VERBS = frozenset(
    {
        "built", "made", "wrote", "ran", "sent", "kept", "held", "led", "read",
        "got", "took", "gave", "found", "saw", "knew", "said", "told", "left",
        "met", "lost", "won", "paid", "sold", "bought", "spent", "chose", "spoke",
        "went", "came", "fell", "broke", "grew", "drew", "flew", "threw",
        "caught", "taught", "brought", "thought", "fought", "sought",
        "drove", "rode", "rose", "shook", "ate", "drank", "slept", "swam",
        "began", "sang", "rang", "forgave", "forgot", "froze", "stole", "wore",
        "tore", "heard", "understood", "stood", "sat", "laid", "fed", "bled",
        "fled", "sped",
    }
)
_EXTRA_TECH_PLURAL_VERBS = frozenset(
    {
        "report", "execute", "fix", "match", "compile", "merge", "expire",
        "evict", "encrypt", "decrypt", "authenticate", "monitor", "respond", "scale",
        "crash", "restart", "deploy", "listen", "connect", "accept", "reject",
        "parse", "render", "fetch", "receive", "publish", "subscribe", "route",
        "map", "bind", "query", "filter", "sort", "count", "compute", "generate",
        "import", "install", "configure", "call", "drop", "solve", "enable",
        "disable", "split", "log", "test", "exist", "occur", "happen", "remain",
        "stay", "change", "delete", "fit", "rotate", "allocate", "flush",
        "persist", "recover", "resolve", "sync", "throttle", "emit", "sit",
        "commute", "start", "stop", "wait", "sleep", "retry", "succeed", "trigger",
        "process", "dispatch", "push", "apply", "copy", "reply", "branch",
        "commit", "modify", "notify", "specify", "verify", "record", "cover", "measure",
        "retain", "follow", "share", "employ", "drain", "preserve", "buffer",
        "compress", "decompress", "encode", "decode", "serialize", "deserialize",
        "format", "forward", "lock", "unlock", "migrate", "replicate", "restore",
        "select", "release", "protect", "guard", "warn", "control", "target",
        "aggregate", "clear", "close", "hang", "hide", "ignore", "skip", "leak",
        "miss", "lack", "carry", "pull", "move", "leave", "enter", "extend",
        "reach", "span", "grant", "revoke", "assign", "acquire", "populate",
        "calculate", "evaluate", "duplicate", "truncate", "escalate", "correlate",
        "translate", "annotate", "activate", "deactivate", "invalidate", "mutate",
        "appear", "seem", "become", "prove", "begin", "end", "continue",
        "survive", "degrade", "shrink", "exceed", "equal", "differ", "correspond",
        "exclude", "avoid", "alter", "mean", "represent", "reflect", "govern",
        "restrict", "forbid", "impact", "insert", "reset", "permit", "deny",
        "lead", "drive", "force", "try", "attempt", "tend", "act", "name",
        "matter", "suffice", "prevail", "converge", "diverge", "behave", "vary",
        "fluctuate", "demonstrate", "illustrate", "isolate", "mitigate",
        "eliminate", "terminate", "initiate",
        "access", "bypass", "cross", "pass", "cache", "index", "rely",
        "reload", "purge", "rebuild", "reclaim", "spawn", "poll", "scan",
        "replay", "snapshot", "compact", "reconnect", "detect", "capture",
        "inspect",
    }
)
_EXTRA_3SG_ES_IES_VERBS = frozenset(
    {
        "branches", "commits", "crashes", "matches", "fixes", "passes", "pushes",
        "fetches", "flushes", "dispatches", "caches", "processes", "indexes",
        "retries", "queries", "relies", "replies", "applies", "copies",
        "verifies", "modifies", "notifies", "specifies",
        "compresses", "decompresses", "misses", "accesses", "bypasses", "crosses",
        "tries", "denies", "varies", "carries",
    }
)
_KNOWN_FINITE_VERBS = _PAST_FINITE_VERBS | _EXTRA_TECH_PLURAL_VERBS | _EXTRA_3SG_ES_IES_VERBS | frozenset(
    {f"{v}s" for v in _EXTRA_TECH_PLURAL_VERBS if not v.endswith(("s", "x", "z", "ch", "sh", "y"))}
) | frozenset(
    {
        "is", "are", "was", "were", "am",
        "have", "has", "had", "do", "does", "did",
        "can", "could", "will", "would", "should", "shall", "must", "may", "might",
        "use", "uses", "used", "prefer", "prefers", "preferred",
        "like", "likes", "liked", "love", "loves", "loved",
        "hate", "hates", "hated", "own", "owns", "owned",
        "live", "lives", "lived", "work", "works", "worked",
        "run", "runs", "reside", "resides", "resided",
        "speak", "speaks", "study", "studies", "studied",
        "graduated", "moved", "decided", "deployed", "started", "joined",
        "support", "supports", "supported", "store", "stores", "stored",
        "handle", "handles", "handled", "require", "requires", "required",
        "need", "needs", "needed", "want", "wants", "wanted",
        "contain", "contains", "contained", "provide", "provides", "provided",
        "create", "creates", "created", "return", "returns", "returned",
        "prevent", "prevents", "prevented", "expose", "exposes", "exposed",
        "flow", "flows", "flowed", "propagate", "propagates", "propagated",
        "hold", "holds", "relies", "rely", "relied",
        "track", "tracks", "tracked", "manage", "manages", "managed",
        "serve", "serves", "served", "host", "hosts", "hosted",
        "index", "indexes", "indexed", "cache", "caches", "cached",
        "keep", "keeps", "maintain", "maintains", "maintained",
        "enforce", "enforces", "enforced", "ensure", "ensures", "ensured",
        "pass", "passes", "passed", "fail", "fails", "failed",
        "show", "shows", "showed", "emit", "emits", "emitted",
        "sit", "sits", "listen", "listens", "listened",
        "connect", "connects", "connected", "commute", "commutes", "commuted",
        "accept", "accepts", "accepted", "reject", "rejects", "rejected",
        "allow", "allows", "allowed", "block", "blocks", "blocked",
        "check", "checks", "checked", "verify", "verifies", "verified",
        "validate", "validates", "validated", "parse", "parses", "parsed",
        "render", "renders", "rendered", "fetch", "fetches", "fetched",
        "receive", "receives", "received", "save", "saves", "saved",
        "load", "loads", "loaded", "start", "starts", "stop", "stops", "stopped",
        "restart", "restarts", "restarted", "scale", "scales", "scaled",
        "crash", "crashes", "crashed", "wait", "waits", "waited",
        "sleep", "sleeps", "retry", "retries", "retried",
        "succeed", "succeeds", "succeeded", "trigger", "triggers", "triggered",
        "publish", "publishes", "published", "subscribe", "subscribes", "subscribed",
        "route", "routes", "routed", "map", "maps", "mapped",
        "bind", "binds", "point", "points", "pointed",
        "depend", "depends", "depended", "belong", "belongs", "belonged",
        "exist", "exists", "existed", "occur", "occurs", "occurred",
        "happen", "happens", "happened", "remain", "remains", "remained",
        "stay", "stays", "stayed", "change", "changes", "changed",
        "update", "updates", "updated", "add", "adds", "added",
        "remove", "removes", "removed", "delete", "deletes", "deleted",
        "query", "queries", "queried", "filter", "filters", "filtered",
        "sort", "sorts", "sorted", "count", "counts", "counted",
        "compute", "computes", "computed", "generate", "generates", "generated",
        "produce", "produces", "produced", "consume", "consumes", "consumed",
        "import", "imports", "imported", "export", "exports", "exported",
        "install", "installs", "installed", "configure", "configures", "configured",
        "compile", "compiles", "compiled", "execute", "executes", "executed",
        "call", "calls", "called", "raise", "raises", "raised",
        "drop", "drops", "dropped", "fix", "fixes", "fixed",
        "solve", "solves", "solved", "enable", "enables", "enabled",
        "disable", "disables", "disabled", "match", "matches", "matched",
        "split", "splits", "merge", "merges", "merged",
        "log", "logs", "logged", "test", "tests", "tested",
        "improve", "improves", "improved", "break", "breaks",
        "affect", "affects", "affected", "hit", "hits",
        "open", "opens", "opened", "clean", "cleans", "cleaned",
        "write", "writes", "read", "reads",
        "define", "defines", "describe", "describes", "indicate", "indicates",
        "reveal", "reveals", "include", "includes", "send", "sends",
        "build", "builds", "reduce", "reduces", "increase", "increases",
        "keep", "keeps", "need", "needs", "want", "wants", "have", "has",
        "do", "does", "make", "makes", "take", "takes", "give", "gives",
        "get", "gets", "find", "finds", "see", "sees", "know", "knows",
        "go", "goes", "come", "comes", "fall", "falls", "grow", "grows",
        "draw", "draws", "fly", "flies", "throw", "throws", "catch", "catches",
        "teach", "teaches", "think", "thinks", "bring", "brings", "help", "helps",
        "limit", "limits", "queue", "queues", "request", "requests", "issue", "issues",
    }
)
_SPLIT_QUANTIFIER_RE = re.compile(
    r"^(?:a\s+(?:few|lot|couple|bunch)|(?:the\s+)?(?:many|several|some|various|multiple))\b",
    re.I,
)
_SPLIT_PREP_TOKENS = frozenset(
    {"in", "on", "at", "for", "of", "with", "from", "by", "to", "into", "onto", "over", "under", "about"}
)
_SPLIT_TRAILING_ADVERBS = frozenset(
    {
        "now", "today", "yesterday", "tomorrow", "again", "here", "there",
        "too", "also", "already", "daily", "weekly", "monthly", "yearly",
        "annually", "hourly", "nightly", "locally", "globally", "remotely",
        "internally", "externally", "natively", "automatically", "manually",
        "directly", "separately", "together", "forever", "alone",
    }
)
_REL_CLAUSE_TOKENS = frozenset({"that", "which", "who", "whom", "whose", "where", "when"})
_REPORTING_CLAUSE_VERBS = frozenset(
    {
        "says", "knows", "thinks", "believes", "shows", "proves", "means",
        "indicates", "implies", "expects", "notes", "claims", "suggests",
        "requires", "ensures", "remembers", "forgets", "assumes", "agrees",
        "promises", "hopes", "wishes", "warns", "confirms", "reports",
        "states", "adds", "explains", "finds", "sees", "hears",
    }
)
_PURE_PLURAL_NOUNS = frozenset(
    {
        "tools", "modules", "servers", "crates", "nodes", "clients", "endpoints",
        "packages", "libraries", "plugins", "workers", "agents", "tables", "rows",
        "columns", "keys", "tokens", "headers", "errors", "warnings", "metrics",
        "events", "jobs", "configs", "settings", "options", "schemas",
        "artifacts", "versions", "messages",
        "responses", "payloads", "files", "folders", "directories", "devices",
        "machines", "computers", "laptops", "monitors", "guitars", "apples",
        "oranges", "friends", "brothers", "sisters",
        "replicas", "repos", "aliases", "statuses", "analyses", "theses", "crises", "bases",
    }
)
_NOUN_FIRST_HOMOGRAPHS_PLURAL = frozenset(
    {
        "tests", "logs", "hosts", "caches", "builds", "checks", "updates", "fixes",
        "calls", "links", "views", "queries", "records", "reports", "flags",
        "locks", "plans", "posts", "tags", "routes", "maps", "scripts", "runs",
        "branches", "commits", "queues", "requests",
        "scans", "replays", "snapshots", "indexes", "reloads", "purges", "rebuilds",
        "accesses", "bypasses",
    }
)
_PRENOMINAL_MODIFIER_TOKENS = frozenset(
    {
        "new", "old", "known", "legacy", "simple", "basic", "small", "large",
        "fast", "slow", "good", "bad", "big", "little", "hot", "cold", "full",
        "empty", "clean", "dirty", "raw", "fresh", "stale", "prior", "previous",
        "next", "last", "first", "main", "primary", "secondary", "local", "remote",
        "public", "private", "internal", "external", "static", "dynamic", "active",
        "passive", "custom", "default", "extra", "initial", "final", "current",
        "recent", "early", "late", "modern", "heavy", "light", "open", "closed",
        "short", "long", "high", "low", "well", "newly", "fully", "heavily",
        "previously", "properly", "recently", "widely", "commonly",
    }
)
_SPLIT_OBJ_DETERMINERS = _DETERMINER_TOKENS | frozenset(
    {
        "your", "his", "her", "its", "their", "some", "any", "no", "every",
        "each", "all", "both", "many", "several", "multiple", "various",
        "most", "more", "other", "another",
    }
)
_SPLIT_MASS_NOUNS = frozenset(
    {
        "data", "code", "text", "json", "xml", "yaml", "toml", "html", "css",
        "sql", "traffic", "memory", "state", "time", "work", "info", "information",
        "metadata", "config", "content", "output", "input", "feedback", "access",
        "storage", "cache", "logging", "billing", "auth", "security", "support", "help",
    }
)
_SPLIT_DEGREE_ADVERBS = frozenset(
    {"right", "very", "quite", "pretty", "really", "only", "just", "even", "almost", "nearly"}
)
_NON_CLAUSE_ED_ADJECTIVES = frozenset(
    {
        "hundred", "thousand", "sacred", "wicked", "naked",
        "beloved", "alleged", "ragged", "jagged", "crooked",
    }
)


_NOUN_ADJUNCT_OBJECT_MODIFIERS = frozenset(
    {"test", "log", "build", "query", "route", "cache"}
)
_RUN_NOUN_MODIFIERS = frozenset(
    {
        "test", "tests", "dry", "ci", "cron", "batch", "job", "jobs",
        "pipeline", "build", "builds", "benchmark", "perf", "training",
        "smoke", "integration", "unit", "nightly", "daily", "weekly",
        "monthly", "manual", "automated", "local", "first", "second",
        "third", "last", "next", "previous", "prior", "recent", "earlier",
        "multiple", "several", "few", "many", "some", "all",
    }
)
_PERSON_FIRST_NAMES = frozenset(
    {
        "alice", "bob", "carol", "charlie", "dave", "david", "eve", "frank",
        "grace", "heidi", "ivan", "judy", "mallory", "oscar", "peggy",
        "trent", "victor", "walter", "john", "jane", "sarah", "tom", "alex",
        "sam", "dan", "ben", "max", "leo", "mia", "ava", "liam", "noah",
        "emma", "olivia", "sophia", "lucas", "ines", "mira", "arlo",
        "tamsin", "luna",
    }
)


def _prefix_can_coordinate_bare_np(prefix: str) -> bool:
    raw_tokens = [tok.strip(".,;:!?\"'()[]{}").lower() for tok in prefix.split()]
    tokens = [tok for tok in raw_tokens if tok]
    if not tokens:
        return False
    if any(tok in _COPULA_VERBS for tok in tokens):
        return False
    if any(tok in _DETERMINER_TOKENS for tok in tokens[-3:]):
        return False
    return True


def _prefix_has_finite_verb(
    prefix: str,
    *,
    allow_prep_homograph: bool = False,
    sec_cannot_coordinate: bool = False,
) -> bool:
    raw_tokens = [tok.strip(".,;:!?\"'()[]{}") for tok in prefix.split()]
    tokens = [tok for tok in raw_tokens if tok]
    if not tokens:
        return False
    starts_with_det = tokens[0].lower() in _DETERMINER_TOKENS
    first_prep_idx = next(
        (k for k in range(1, len(tokens)) if tokens[k].lower() in _SUBJECT_PP_PREPS),
        None,
    )
    subj_bound = first_prep_idx if first_prep_idx is not None else len(tokens)
    for idx, tok in enumerate(tokens):
        low = tok.lower()
        prev_is_det = idx > 0 and tokens[idx - 1].lower() in _DETERMINER_TOKENS
        if prev_is_det:
            continue
        if low in _COPULA_VERBS or low in _AUX_MODAL_TOKENS:
            return True
        has_plural_head_before = starts_with_det and (
            tokens[0].lower() in {"these", "those"}
            or any(
                _is_plural_noun_tok(tokens[k]) or tokens[k].lower() == "and"
                for k in range(1, min(idx, subj_bound))
            )
        )
        is_prenominal_ed_mod = (
            starts_with_det
            and idx >= 2
            and idx + 1 < len(tokens)
            and low.endswith("ed")
            and low not in _NON_ED_VERB_WORDS
            and tokens[idx + 1].islower()
            and tokens[idx + 1].lower()
            not in (
                _DETERMINER_TOKENS
                | _SUBJECT_PP_PREPS
                | _SPLIT_TRAILING_ADVERBS
                | _SPLIT_DEGREE_ADVERBS
                | _COORD_CONJ_TOKENS
            )
            and all(
                tokens[k].lower() in (_PRENOMINAL_MOD_BEFORE_ED | _PRENOMINAL_MODIFIER_TOKENS)
                or tokens[k].lower().endswith("ly")
                for k in range(1, idx)
            )
        )
        if is_prenominal_ed_mod:
            continue
        if low in _KNOWN_FINITE_VERBS:
            is_3sg_s = low.endswith("s") and not low.endswith(("ss", "us", "is", "as", "os"))
            if starts_with_det:
                if low not in _PAST_FINITE_VERBS and not is_3sg_s and not low.endswith("ed"):
                    if not (
                        has_plural_head_before
                        and (idx < len(tokens) - 1 or low in _INTRANSITIVE_SVO_VERBS)
                    ):
                        continue
                allow_terminal_intrans_3sg = (
                    idx == len(tokens) - 1
                    and not has_plural_head_before
                    and not (idx > 1 and _is_plural_noun_tok(tokens[idx - 1]))
                    and (
                        sec_cannot_coordinate
                        or (
                            low in _INTRANSITIVE_SVO_VERBS
                            and low
                            not in (
                                _NOUN_FIRST_HOMOGRAPHS_PLURAL
                                | _COMPOUND_PLURAL_HEAD_NOUNS
                                | _PURE_PLURAL_NOUNS
                            )
                        )
                    )
                )
                if (
                    is_3sg_s
                    and (
                        (idx == len(tokens) - 1 and not allow_terminal_intrans_3sg)
                        or (idx > 1 and _is_plural_noun_tok(tokens[idx - 1]))
                        or (
                            not allow_prep_homograph
                            and low in _NOUN_FIRST_HOMOGRAPHS_PLURAL
                            and idx + 1 < len(tokens)
                            and tokens[idx + 1].lower() in _SUBJECT_PP_PREPS
                            and not (
                                low == "runs"
                                and idx + 2 < len(tokens)
                                and idx > 1
                                and tokens[idx - 1].lower() not in _RUN_NOUN_MODIFIERS
                                and not tokens[idx - 1][0].isdigit()
                            )
                        )
                    )
                ):
                    continue
            return True
        if (
            tok.islower()
            and low.isalpha()
            and len(low) >= 4
            and low not in _NON_VERB_PRED_TOKENS
            and low not in _SPLIT_PREP_TOKENS
            and low not in _DETERMINER_TOKENS
            and low
            not in (
                _PURE_PLURAL_NOUNS
                | _COMPOUND_PLURAL_HEAD_NOUNS
                | _NOUN_FIRST_HOMOGRAPHS_PLURAL
                | _NON_VERB_MODIFIER_TOKENS
                | _SINGULAR_S_TOKENS
                | _SINGULAR_AS_NOUNS
                | _PLURAL_S_EXCEPTIONS
                | _PLURAL_ACRONYM_IS_NOUNS
                | _IRREGULAR_PLURAL_SINGULARS.keys()
                | _ALT_PLURAL_SINGULARS.keys()
                | _PLURAL_CHE_E_NOUNS
                | _OPEN_DOMAIN_STOP_SUBJECTS
                | _COORD_CONJ_TOKENS
                | _REL_CLAUSE_TOKENS
                | _SPLIT_TRAILING_ADVERBS
            )
            and (
                low.endswith("ed")
                or (
                    low.endswith("s")
                    and not low.endswith(("ss", "us", "is", "as", "os"))
                    and not low.endswith(_PLURAL_ONLY_NOUN_SUFFIXES)
                    and idx < len(tokens) - 1
                    and not (idx > 1 and _is_plural_noun_tok(tokens[idx - 1]))
                    and not (
                        starts_with_det
                        and not sec_cannot_coordinate
                        and not low.endswith(("izes", "ifies"))
                        and tokens[idx + 1].lower() in _SUBJECT_PP_PREPS
                    )
                )
            )
        ):
            return True
    return False


def _is_valid_split_second_clause(
    subj: str, verb: str, after: str, *, prefix: str = ""
) -> bool:
    subj_tokens = [
        t.strip(".,;:!?\"'()[]{}")
        for t in subj.strip().split()
        if t.strip(".,;:!?\"'()[]{}")
    ]
    if not subj_tokens or _SPLIT_QUANTIFIER_RE.match(subj.strip()):
        return False
    if any(t.lower() in _REL_CLAUSE_TOKENS for t in subj_tokens[1:]):
        return False
    subj_first_low = subj_tokens[0].lower()
    subj_last_low = subj_tokens[-1].lower()
    is_pronoun_subj = len(subj_tokens) == 1 and subj_first_low in {"it", "he", "she", "they"}
    is_det_subj = subj_first_low in _DETERMINER_TOKENS
    subj_is_plural = (
        subj_first_low in {"these", "those", "they"}
        or " and " in subj.lower()
        or (is_det_subj and _is_plural_noun_tok(subj_tokens[-1]))
        or subj_last_low in {"people", "children", "men", "women", "data", "media", "criteria"}
    )
    after_tokens = [
        t.strip(".,;:!?\"'()[]{}")
        for t in after.split()
        if t.strip(".,;:!?\"'()[]{}")
    ]

    v_tokens = verb.lower().split()
    v_first = v_tokens[0]
    if (
        v_first in _COPULA_VERBS
        or v_first in _AUX_MODAL_TOKENS
        or v_first in _NEG_CONTRACTION_STEMS
    ):
        return bool(after_tokens)
    if not verb.islower() or not verb.isalpha():
        return False
    v_low = verb.lower()
    if (
        v_low in _NON_VERB_PRED_TOKENS
        or v_low in _SPLIT_PREP_TOKENS
        or v_low in _DETERMINER_TOKENS
        or v_low in _OPEN_DOMAIN_STOP_SUBJECTS
        or v_low in _SPLIT_TRAILING_ADVERBS
        or v_low in _REL_CLAUSE_TOKENS
        or v_low in _PURE_PLURAL_NOUNS
    ):
        return False
    if not after_tokens:
        if is_pronoun_subj:
            return (
                v_low in _KNOWN_FINITE_VERBS
                or v_low.endswith("ed")
                or (v_low.endswith("s") and not v_low.endswith(("ss", "us", "is", "as", "os")))
            )
        if v_low in _INTRANSITIVE_SVO_VERBS:
            if v_low.endswith("s") and not v_low.endswith(("ss", "us", "is", "as", "os")):
                return not subj_is_plural and v_low not in _NOUN_FIRST_HOMOGRAPHS_PLURAL
            return subj_is_plural
        return v_low in _PAST_FINITE_VERBS or (
            v_low.endswith("ed")
            and v_low not in _NON_ED_VERB_WORDS
            and v_low not in _NON_CLAUSE_ED_ADJECTIVES
        )

    if v_low in {"named", "called"} and (
        subj_first_low in {"a", "an"}
        or (is_det_subj and len(after_tokens) <= 2 and after_tokens[0][0].isupper())
    ):
        return False

    if is_det_subj and (v_low.endswith("ed") or v_low in _IRREGULAR_PARTICIPLES):
        if subj_last_low in _PRENOMINAL_MODIFIER_TOKENS or (
            subj_first_low in {"a", "an"} and subj_last_low.endswith("ed")
        ):
            return False
        first_after = after_tokens[0]
        first_after_low = first_after.lower()
        last_after_low = after_tokens[-1].lower()
        has_clause_obj = (
            first_after[0].isupper()
            or any(ch.isdigit() for ch in first_after)
            or first_after_low
            in (_SPLIT_OBJ_DETERMINERS | _SPLIT_PREP_TOKENS | _SPLIT_TRAILING_ADVERBS | _SPLIT_DEGREE_ADVERBS)
            or (last_after_low.endswith("s") and not last_after_low.endswith(("ss", "us", "is")))
            or (subj_first_low not in {"a", "an"} and last_after_low in _SPLIT_MASS_NOUNS)
        )
        if not has_clause_obj:
            return False

    if v_low.endswith("s") and not v_low.endswith(("ss", "us", "is")):
        first_after_clean = after_tokens[0]
        first_after_low = first_after_clean.lower()
        second_after_clean = after_tokens[1] if len(after_tokens) >= 2 else ""
        second_after_low = second_after_clean.lower()
        if first_after_low in _REL_CLAUSE_TOKENS and v_low not in _REPORTING_CLAUSE_VERBS:
            return False
        first_after_is_past_ed = (
            first_after_clean.islower()
            and first_after_low.isalpha()
            and len(first_after_low) >= 4
            and first_after_low.endswith("ed")
            and first_after_low
            not in (_NON_ED_VERB_WORDS | _NON_CLAUSE_ED_ADJECTIVES | _NON_VERB_MODIFIER_TOKENS)
            and not (
                first_after_low in _PRENOMINAL_ED_ADJECTIVES
                and second_after_clean.islower()
                and second_after_low
                not in (
                    _SPLIT_PREP_TOKENS
                    | _SPLIT_TRAILING_ADVERBS
                    | _DETERMINER_TOKENS
                    | _COORD_CONJ_TOKENS
                    | _NON_VERB_PRED_TOKENS
                )
            )
        )
        is_adjunct_obj_pair = (
            first_after_low in _NOUN_ADJUNCT_OBJECT_MODIFIERS
            and len(after_tokens) == 2
            and second_after_clean.islower()
            and second_after_low.isalpha()
            and second_after_low
            not in (
                _SPLIT_OBJ_DETERMINERS
                | _SPLIT_PREP_TOKENS
                | _SPLIT_TRAILING_ADVERBS
                | _SPLIT_DEGREE_ADVERBS
                | _COORD_CONJ_TOKENS
                | _COPULA_VERBS
                | _AUX_MODAL_TOKENS
                | _SPLIT_MASS_NOUNS
            )
        )
        if (
            is_det_subj
            and first_after_clean.islower()
            and (
                first_after_low in (_COPULA_VERBS | _AUX_MODAL_TOKENS)
                or (len(after_tokens) == 1 and first_after_is_past_ed)
            )
        ):
            return False
        if (
            is_det_subj
            and (
                v_low in (_NOUN_FIRST_HOMOGRAPHS_PLURAL | _COMPOUND_PLURAL_HEAD_NOUNS)
                or (
                    v_low not in _KNOWN_FINITE_VERBS
                    and not v_low.endswith(("izes", "ises", "ifies", "ates"))
                )
            )
            and first_after_clean.islower()
            and not is_adjunct_obj_pair
            and (
                first_after_low in (_CLEAR_PLURAL_VERBS | _COPULA_VERBS | _AUX_MODAL_TOKENS | _PAST_FINITE_VERBS)
                or first_after_is_past_ed
            )
            and (
                len(after_tokens) >= 2
                or first_after_low in (_COPULA_VERBS | _AUX_MODAL_TOKENS | _PAST_FINITE_VERBS | _INTRANSITIVE_SVO_VERBS)
                or first_after_is_past_ed
            )
        ):
            return False
        prefix_has_verb = bool(prefix) and _prefix_has_finite_verb(prefix)
        is_homograph_bare = (
            not is_det_subj
            and not is_pronoun_subj
            and v_low in _NOUN_FIRST_HOMOGRAPHS_PLURAL
            and not (
                prefix_has_verb
                and (v_low in _INTRANSITIVE_SVO_VERBS or subj_first_low in _PERSON_FIRST_NAMES)
            )
            and (not prefix or _prefix_can_coordinate_bare_np(prefix))
        )
        is_unlisted_s = v_low not in _KNOWN_FINITE_VERBS and not v_low.endswith(("izes", "ifies", "ates"))
        if is_unlisted_s or is_homograph_bare:
            if all(t.lower() in (_SPLIT_TRAILING_ADVERBS | _SPLIT_DEGREE_ADVERBS) for t in after_tokens):
                return False
            blocked_preps = (_SPLIT_PREP_TOKENS - {"into", "onto"}) | _COORD_CONJ_TOKENS
            if first_after_low in blocked_preps:
                return False

    if v_low in _KNOWN_FINITE_VERBS:
        if v_low not in _PAST_FINITE_VERBS and not v_low.endswith(("s", "ed")):
            return subj_is_plural
        if (
            v_low.endswith("s")
            and not v_low.endswith(("ss", "us", "is"))
            and (subj_first_low in {"these", "those", "they"} or " and " in subj.lower())
        ):
            return False
        return True
    if v_low.endswith("ed") and v_low not in _NON_CLAUSE_ED_ADJECTIVES:
        return True
    if v_low.endswith("s") and not v_low.endswith(("ss", "us", "is")):
        return subj_first_low not in {"these", "those", "they"} and " and " not in subj.lower()
    return False


def _split_coordinated_copular_clauses(sentence: str) -> list[str]:
    pieces: list[str] = []
    start = 0
    for match in _COORD_AND_BUT_RE.finditer(sentence):
        if match.start() < start:
            continue
        rem = sentence[match.end() :]
        rem_spans = [(m.group(0), m.start(), m.end()) for m in re.finditer(r"\S+", rem)]
        if len(rem_spans) < 2:
            continue
        prefix = sentence[start : match.start()]
        matched_split: tuple[str, str] | None = None
        max_split = min(len(rem_spans) - 1, 6)
        for split_idx in range(1, max_split + 1):
            subj_cand = rem[: rem_spans[split_idx - 1][2]].strip()
            if not _CLAUSE_SUBJ_ANCHORED_RE.match(subj_cand):
                continue
            m_va = _CLAUSE_VERB_AFTER_RE.match(rem[rem_spans[split_idx][1] :])
            if not m_va:
                continue
            verb_cand = m_va.group("verb")
            if _is_valid_split_second_clause(
                subj_cand, verb_cand, m_va.group("after"), prefix=prefix
            ):
                matched_split = (subj_cand, verb_cand)
                break
        if matched_split is None:
            continue
        sec_subj, sec_verb = matched_split
        sec_subj_toks = [
            t.strip(".,;:!?\"'()[]{}")
            for t in sec_subj.split()
            if t.strip(".,;:!?\"'()[]{}")
        ]
        sec_is_pronoun = len(sec_subj_toks) == 1 and sec_subj_toks[0].lower() in {
            "it", "he", "she", "they",
        }
        sec_is_det = bool(sec_subj_toks) and sec_subj_toks[0].lower() in _DETERMINER_TOKENS
        sec_v_toks = sec_verb.lower().split()
        sec_v_first = sec_v_toks[0] if sec_v_toks else ""
        sec_is_singular = sec_v_first in {"is", "was", "has", "does"} or (
            len(sec_v_toks) == 1
            and sec_v_first.endswith("s")
            and not sec_v_first.endswith(("ss", "us", "is"))
        )
        sec_is_proper_active = (
            not sec_is_det and not sec_is_pronoun and sec_v_first not in {"are", "were"}
        )
        if _prefix_has_finite_verb(
            prefix,
            allow_prep_homograph=(sec_is_pronoun or sec_is_singular or sec_is_proper_active),
            sec_cannot_coordinate=(sec_is_pronoun or sec_is_singular),
        ):
            piece = prefix.strip()
            if piece:
                pieces.append(piece)
            start = match.end()
    tail = sentence[start:].strip()
    if tail:
        pieces.append(tail)
    return pieces


def split_episodic_clauses(text: str) -> list[str]:
    """Split independent coordinated claims, retaining the explicit speaker.

    Noun conjunctions ("coffee and tea") stay intact. An omitted subject is
    inherited only before a recognizable verb, never from arbitrary prose.
    """
    clauses: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+|[;\n]+", text or ""):
        speaker = re.match(r"(?i)^\s*(I|We)\b", sentence)
        # A hypothetical's ", so ..." consequence stays with its premise.
        so_branch = "" if _HYPOTHETICAL_PATTERN.search(sentence) else r"|,\s+so"
        parts = re.split(
            r"(?i)(?:,?\s+(?:and|but)" + so_branch + r")\s+(?:now\s+)?(?=(?:I|we|my|our)\b|"
            r"(?:work|works|worked|live|lived|reside|resided|like|love|prefer|hate|"
            r"own|use|have|am|was|speak|study|studied|graduated|moved|decided)\b)",
            sentence,
        )
        for index, part in enumerate(parts):
            part = part.strip()
            if not part:
                continue
            if index and speaker and not re.match(r"(?i)^(I|we|my|our)\b", part):
                part = speaker.group(1) + " " + part
            for sub in _split_coordinated_copular_clauses(part):
                clauses.append(sub)
    return clauses


def _historical_state_window(text: str, reference_time: datetime):
    """Return only an attested past-state window, never an inferred move date."""
    past = re.search(
        r"(?i)\b(?:I|we)\s+(?:used\s+to\s+|did\s+(?:not\s+)?|was\b|were\b|lived\b|resided\b|"
        r"worked\b|liked\b|preferred\b|owned\b|spoke\b)", text,
    ) or re.search(r"(?i)\b(?:my|our)\s+[^.!?]+?\s+(?:was|were)\b", text)
    if not past:
        return None
    start, end, precision = parse_relative_or_prose_date(text, reference_time=reference_time)
    # A date following 'since' asserts a start, not a closing boundary. Bare
    # past tense likewise supplies no known end; store that uncertainty.
    bounded = bool(re.search(r"(?i)\b(?:in|on|during)\s+|\b(?:last|ago|yesterday)\b", text))
    if not bounded or re.search(r"(?i)\bsince\b", text):
        end = None
    return start, end + timedelta(seconds=1) if end is not None else None, precision


_STATE_WINDOW_PREDICATES = frozenset({"residence", "work_at", "work_for", "is_a", "name", "like", "prefer", "own", "speak"})


def _state_window_slot(predicate: str) -> bool:
    from mnemosyne.assertion_semantics import assertion_predicate_key, sentiment_degree

    key = assertion_predicate_key(predicate)[0]
    # love/hate/dislike share the like slot for revision only; windows keep plain "like".
    return key in _STATE_WINDOW_PREDICATES and (key != "like" or sentiment_degree(predicate) == 1)


_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _bounded_present_window(text: str, reference_time: datetime) -> datetime | None:
    """End of a present state the text bounds ("for the next two weeks", "until May 3", "this week")."""
    if _historical_state_window(text, reference_time) is not None:
        return None
    ref = _to_utc(reference_time)
    end: datetime | None = None
    span = re.search(
        r"(?i)\bfor\s+(?:the\s+next\s+)?(a|an|\d+|" + "|".join(WORD_TO_NUM) + r")\s+(day|week|month|year)s?\b", text,
    )
    until = re.search(r"(?i)\b(?:until|till|through|thru)\s+([^,.;!?]+)", text)
    this = re.search(r"(?i)\bthis\s+(week|month)\b", text)
    if span and "next" not in span.group(0).lower() and re.search(r"(?i)\b(?:have|has|had)\b|'ve\b", text):
        span = None  # "I've lived here for two years" measures the past, it bounds nothing ahead
    if span:
        count, unit = _parse_number_token(span.group(1)), span.group(2).lower()
        if unit in {"day", "week"}:
            end = ref + timedelta(days=count * (7 if unit == "week" else 1))
        else:
            months = count * (12 if unit == "year" else 1)
            year, month = ref.year + (ref.month - 1 + months) // 12, (ref.month - 1 + months) % 12 + 1
            end = ref.replace(year=year, month=month, day=min(ref.day, calendar.monthrange(year, month)[1]))
    elif until:
        phrase = until.group(1).strip().lower()
        day = parse_explicit_date(phrase)
        yearless = re.match(r"(" + "|".join(MONTH_MAP) + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b", phrase)
        weekday = phrase.split()[0] if phrase.split() and phrase.split()[0] in _WEEKDAYS else None
        if day is None and yearless:
            try:
                day = datetime(ref.year, MONTH_MAP[yearless.group(1)], int(yearless.group(2)), tzinfo=UTC)
            except ValueError:
                day = None
            if day is not None and day.date() < ref.date():
                day = day.replace(year=ref.year + 1)
        elif day is None and weekday:
            day = ref + timedelta(days=(_WEEKDAYS.index(weekday) - ref.weekday()) % 7 or 7)
        if day is not None:
            end = datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=UTC)
    elif this:
        if this.group(1).lower() == "month":
            end = _end_of_month_dt(ref.year, ref.month)
        else:
            sunday = ref + timedelta(days=6 - ref.weekday())
            end = datetime(sunday.year, sunday.month, sunday.day, 23, 59, 59, tzinfo=UTC)
    return end if end is not None and end > ref else None


def _apply_bounded_present_window(
    text: str, assertions: list[Assertion], relations: list[Relation], reference_time: datetime,
) -> None:
    """Give a temporary present state its stated end, in its own scope so it never retires the lasting value."""
    end = _bounded_present_window(text, reference_time)
    if end is None:
        return
    temporary = [a for a in assertions if _state_window_slot(a.predicate)]
    for assertion in temporary:
        assertion.valid_to = end
        assertion.scope["temporal_context"] = "temporary"
        assertion.qualifiers.update(
            {"temporal_context": "temporary", "validity_semantics": "stated_interval", "end_known": True}
        )
    keys = {(a.subject, a.object) for a in temporary}
    for relation in relations:
        if (relation.source, relation.target) in keys:
            relation.valid_to = end


def _apply_historical_state_window(
    text: str, assertions: list[Assertion], relations: list[Relation], reference_time: datetime,
) -> None:
    window = _historical_state_window(text, reference_time)
    if window is None:
        return
    past_start, past_end, precision = window
    historical = [a for a in assertions if _state_window_slot(a.predicate)]
    for assertion in historical:
        assertion.scope["temporal_context"] = "historical"
        assertion.qualifiers.update({
            "temporal_context": "historical", "current_state": "unknown",
            "validity_semantics": "attested_interval", "end_known": past_end is not None,
        })
        if past_start is not None:
            assertion.valid_from = past_start
        else:
            assertion.qualifiers["start_known"] = False
        assertion.valid_to = past_end
        assertion.status = "superseded"
    if historical:
        historical_keys = {(a.subject, a.object) for a in historical}
        for relation in list(relations):
            if (relation.source, relation.target) not in historical_keys:
                continue
            if past_end is None:
                # Relations have no historical/unknown-time state. Do not
                # turn a historical statement with unknown end into a live edge.
                relations.remove(relation)
            else:
                relation.valid_from = past_start or relation.valid_from
                relation.valid_to = past_end


# Closed-class relation nouns shared with the semantic projector.
_KIN_ROLES = "daughter|son|wife|husband|mother|father|mom|dad|brother|sister"
_PET_SPECIES = "dog|cat|hamster|rabbit|parrot|puppy|kitten"
_EXTRA_KIN_ROLES = (
    "kid|child|grandmother|grandfather|grandma|grandpa|aunt|uncle|cousin|niece|nephew|sibling|"
    "stepmother|stepfather|stepson|stepdaughter"
)
_SOCIAL_ROLES = (
    "friend|partner|girlfriend|boyfriend|fiance|fiancee|manager|boss|colleague|coworker|roommate|"
    "neighbor|neighbour"
)

# Lowercase only, so titles such as "Apocalypse Now" keep their last word.
_STATE_ADVERB_TAIL = re.compile(
    r"(?:,?\s+(?:right now|now|nowadays|anymore|any more|any longer|these days|currently|"
    r"at the moment|lately|again|too|as well|instead|though))+$"
)


def _strip_temporal_affixes(clause: str) -> str:
    s = clause.strip().strip(",.;!")
    # Strip leading temporal phrase followed by comma
    s = re.sub(
        r"(?i)^(?:(?:in|on|during|around|by|since|from|after|before)\s+"
        r"(?:Q[1-4]\s+\d{4}|(?:early|mid|late|spring|summer|fall|autumn|winter)\s+(?:of\s+)?\d{4}|"
        r"last\s+(?:spring|summer|fall|autumn|winter|month|year|week)|"
        r"(?:january|february|march|april|may|june|july|august|september|october|november|december|"
        r"jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)[a-z.,\s0-9]*?\d{4}|\d{4}(?:-\d{2}-\d{2})?)|"
        r"(?:\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+"
        r"(?:day|week|month|year)s?\s+(?:ago|after\s+[^,]+|before\s+[^,]+)|"
        r"yesterday|today|last\s+(?:month|year|week|spring|summer|fall|autumn|winter))\s*,\s*",
        "",
        s,
    )
    # Strip trailing temporal modifier
    s = re.sub(
        r"(?i)\s+(?:in\s+Q[1-4]\s+\d{4}|"
        r"in\s+(?:early|mid|late|spring|summer|fall|autumn|winter)\s+(?:of\s+)?\d{4}|"
        r"last\s+(?:spring|summer|fall|autumn|winter|month|year|week)|"
        r"(?:\d+|a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+"
        r"(?:day|week|month|year)s?\s+(?:ago|after\s+[A-Za-z0-9,\s-]+|before\s+[A-Za-z0-9,\s-]+)|"
        r"(?:in|on|since)\s+(?:january|february|march|april|may|june|july|august|september|october|november|december|"
        r"jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)[a-z.,\s0-9]*?\d{4}|"
        r"(?:in|on|since)\s+\d{4}(?:-\d{2}-\d{2})?)$",
        "",
        s,
    )
    return s.strip().strip(",.;!")


_HYPOTHETICAL_PATTERN = re.compile(
    r"(?i)(?:\b(?:suppose|imagine|hypothetically|what\s+if|let's\s+say|assuming|consider\s+a\s+scenario|counterfactually|in\s+theory)\b"
    r"|^\s*(?:if|unless)\s+(?:i|we|you|he|she|they|my|our)\b"
    r"|\b(?:if|unless)\s+(?:i|we)\s+(?:were\s+to|had|moved|lived|bought|worked|went|took|got|started|quit)\b"
    r"|\b(?:i|we)\s+(?:would|might|could)\s+(?:probably\s+|maybe\s+)?(?:move|live|buy|get|start|consider)\b"
    r"|\b(?:i|we)\s+wish\s+(?:i|we)\s+(?:lived|worked|had|were)\b)"
)
_LEADING_HYPOTHETICAL_RE = re.compile(
    r"(?i)^\s*(?:suppose(?:\s+that|\s*,\s*|\s+)|"
    r"imagine(?:\s+that|\s*,\s*|\s+)|"
    r"hypothetically(?:\s*,\s*|\s+)|"
    r"what\s+if\s+|"
    r"if\s+(?=(?:i|we)\s+(?:moved|lived|were|had|bought|worked|went)\b)|"
    r"let's\s+say\s+|"
    r"assuming(?:\s+that|\s*,\s*|\s+)|"
    r"consider\s+a\s+scenario(?:\s+where|\s*,\s*|\s+))\s*"
)


def strip_hypothetical_prefix(text: str) -> tuple[str, bool]:
    """Strip leading hypothetical triggers ('suppose', 'imagine', 'hypothetically', etc.) from text."""
    s = text.strip()
    is_hypo = bool(_HYPOTHETICAL_PATTERN.search(s))
    while True:
        stripped = _LEADING_HYPOTHETICAL_RE.sub("", s).strip()
        if stripped == s:
            break
        s = stripped
        is_hypo = True
    return s, is_hypo


def _normalize_open_subject(raw_subj: str, speaker_role: str = "user") -> str:
    s = raw_subj.strip()
    s = re.sub(r"(?i)^(?:and|but|so|also|then)\s+", "", s).strip()
    low = s.lower()
    if low in {"i", "we", "me", "us"}:
        return (
            "assistant"
            if speaker_role.strip().lower()
            in {"assistant", "agent", "bot", "ai", "model"}
            else "user"
        )
    if low.startswith(("my ", "our ")):
        return s[s.find(" ") + 1 :].strip()
    if low.startswith(("the ", "a ", "an ")):
        return s[s.find(" ") + 1 :].strip()
    return s


_NEG_CONTRACTION_PRED_EXPANSIONS = {
    "isn't": "is not",
    "aren't": "are not",
    "wasn't": "was not",
    "weren't": "were not",
    "don't": "do not",
    "doesn't": "does not",
    "didn't": "did not",
    "can't": "can not",
    "couldn't": "could not",
    "won't": "will not",
    "wouldn't": "would not",
    "shouldn't": "should not",
    "shan't": "shall not",
    "mustn't": "must not",
    "mightn't": "might not",
    "hasn't": "has not",
    "haven't": "have not",
    "hadn't": "had not",
}


def _normalize_open_predicate(raw_pred: str) -> str:
    p = re.sub(r"\s+", " ", raw_pred.strip().lower())
    p_toks = [_NEG_CONTRACTION_PRED_EXPANSIONS.get(tok, tok) for tok in p.split()]
    p = " ".join(p_toks)
    # Strip leading auxiliary if followed by a main verb/adjective phrase
    p = re.sub(r"^(?:am|is|are|was|were|have\s+been|has\s+been|had\s+been)\s+", "", p)
    p = re.sub(r"[^a-z0-9]+", "_", p).strip("_")
    p = re.sub(r"^no_longer_", "not_", p)
    p = re.sub(r"^worked_", "work_", p)
    p = {"liked": "like", "preferred": "prefer", "owned": "own", "spoke": "speak"}.get(p, p)
    return p or "relates_to"


_DET_SVO_STARTERS = frozenset({"my", "our", "the", "a", "an"})
_TRAILING_PREPS = frozenset({"to", "on", "in", "for", "with", "from", "at", "into", "over"})
_MODALS = frozenset(
    {"can", "cannot", "could", "will", "would", "should", "shall", "must", "may", "might"}
)
_NEG_CONTRACTION_STEMS: dict[str, str] = {
    "hasn't": "has",
    "haven't": "have",
    "hadn't": "had",
    "doesn't": "does",
    "don't": "do",
    "didn't": "did",
    "can't": "can",
    "couldn't": "could",
    "won't": "will",
    "wouldn't": "would",
    "shouldn't": "should",
    "shan't": "shall",
    "mustn't": "must",
    "mightn't": "might",
    "isn't": "is",
    "aren't": "are",
    "wasn't": "was",
    "weren't": "were",
}
_CAPITALIZED_SINGULAR_S_TOKENS = frozenset(
    {
        "keras", "pandas", "windows", "jenkins", "emacs", "travis",
        "solaris", "nagios", "databricks", "wordpress",
    }
)
_NON_VERB_PLUR_SUFFIXES = (
    "tion", "sion", "ment", "ness", "ity", "ism", "ist",
    "ance", "ence", "ship", "hood", "able", "ible", "ful",
    "less", "ous", "ive", "ly",
)
_PURE_NOUN_SS = frozenset(
    {"class", "glass", "grass", "mass", "boss", "loss", "brass", "moss", "fuss", "chess"}
)
_DO_AUX = frozenset({"do", "does", "did"})
_HAVE_AUX = frozenset({"have", "has", "had"})
_IRREGULAR_PARTICIPLES = frozenset(
    {
        "been", "done", "had", "made", "built", "written", "run", "seen",
        "kept", "held", "led", "read", "got", "gotten", "taken", "given",
        "found", "known", "shown", "grown", "drawn", "broken", "chosen",
        "spoken", "gone", "come", "fallen", "sent", "left", "met", "lost",
        "won", "paid", "sold", "bought", "spent", "caught", "taught",
        "thought", "brought", "told", "said", "used",
    }
)
_INVARIABLE_PAST_VERBS = frozenset(
    {
        "read", "set", "put", "cut", "hit", "let", "shut", "split",
        "reset", "cost", "cast", "spread", "hurt",
    }
)
_NON_ED_VERB_WORDS = frozenset(
    {
        "red", "bed", "shed", "sled", "speed", "seed", "feed", "need",
        "bleed", "breed", "reed", "weed", "steed", "creed", "deed",
        "greed", "heed", "hundred", "naked", "wicked", "sacred", "kindred",
    }
)
_SINGULAR_S_TOKENS = frozenset(
    {
        "redis", "postgres", "kubernetes", "atlas", "prometheus", "devops",
        "analytics", "physics", "news", "tls", "https", "css", "aws", "gcs",
        "macos", "ios", "alias", "basis", "status", "analysis", "bus", "gas",
        "lens", "chaos", "cosmos", "ethos", "pathos", "bios", "dos", "series",
        "species", "corps", "means", "compass", "canvas", "bias", "pancreas",
        "christmas", "thesis", "crisis", "hypothesis", "synthesis", "diagnosis",
        "genesis", "axis", "oasis", "ellipsis", "synopsis", "emphasis",
        "parenthesis", "debris", "chassis", "its", "his", "hers", "ours",
        "yours", "theirs", "whose", "yes", "plus", "thus", "was", "has",
    }
)
_PRENOMINAL_MOD_BEFORE_ED = frozenset(
    {
        "new", "old", "primary", "secondary", "main", "other", "same",
        "first", "last", "most", "more", "less", "well", "still",
        "already", "just", "often", "also", "very", "quite",
    }
)
_PRENOMINAL_ED_ADJECTIVES = frozenset(
    {
        "cached", "updated", "distributed", "serialized", "validated",
        "compiled", "encrypted", "configured", "installed", "deprecated",
        "hardcoded", "shared", "fixed", "broken", "closed", "stored",
        "saved", "added", "enabled", "disabled", "retired", "superseded",
    }
)
_COMPOUND_OBJ_ED_PARTICIPLES = _PRENOMINAL_ED_ADJECTIVES | frozenset(
    {
        "generated", "signed", "parsed", "formatted", "encoded", "decoded",
        "compressed", "decompressed", "deserialized", "rendered",
        "authenticated", "hashed", "indexed", "filtered", "sorted",
        "supplied", "crafted",
    }
)
_NON_VERB_MODIFIER_TOKENS = frozenset(
    {
        "settings", "metrics", "secrets", "users", "systems", "policies",
        "constraints", "endpoints", "headers", "workers", "servers",
        "services", "modules", "scripts", "files", "keys", "values",
        "nodes", "jobs", "errors", "packets", "messages", "events",
        "items", "things", "tools", "responses", "results", "entries",
        "devices", "instances", "resources",
        "new", "old", "primary", "secondary", "main", "fast", "slow",
        "local", "global", "public", "private", "active", "inactive",
        "transient", "incoming", "outgoing", "multiple", "various",
        "several", "many", "some", "few", "all", "any", "each", "every",
        "other", "another", "such", "same", "different", "certain",
        "available", "possible", "recent", "current", "previous", "next",
        "last", "first", "second", "third", "raw", "full", "empty",
        "simple", "basic", "general", "generic", "common", "standard",
        "high", "low", "large", "small", "big", "good", "bad", "best",
        "better", "worse", "worst", "daily", "weekly", "monthly", "yearly",
        "hourly", "nightly", "early", "late", "real", "true", "false",
        "valid", "invalid", "static", "dynamic", "async",
        "concurrent", "helper", "utility", "legacy", "internal", "external",
        "remote", "prod", "staging", "default", "custom", "extra", "final",
        "initial", "original", "existing", "modern", "plain", "regular",
        "ordinary", "typical", "normal", "helpful", "useful", "tiny",
        "huge", "heavy", "hard", "soft", "short", "long", "deep", "wide",
        "safe", "secure", "dirty", "pure", "direct", "indirect",
        "hardcoded", "background", "frontend", "backend",
    }
)
_COMPOUND_PLURAL_HEAD_NOUNS = frozenset(
    {
        "logs", "processes", "updates", "calls", "hits", "runs", "tests",
        "checks", "reads", "writes", "builds", "stores", "works", "reports",
        "records", "links", "views", "forms", "plans", "rules", "tags",
        "lists", "sets", "maps", "steps", "blocks", "chunks", "frames",
        "pages", "lines", "words", "nodes", "edges", "routes", "queries",
        "states", "hosts", "ports", "paths", "limits", "rates", "counts",
        "matches", "misses", "issues", "bugs", "features", "tools", "apps",
        "items", "things", "errors", "events", "policies", "constraints",
        "endpoints", "headers", "queues", "requests", "jobs", "sessions",
        "vectors", "keys", "values", "strings", "modules", "servers",
        "workers", "clients", "scripts", "files", "settings", "metrics",
        "secrets", "payments", "operations", "users", "systems",
        "responses", "results", "entries", "devices", "instances", "resources",
        "branches", "commits", "tokens", "artifacts", "crates", "schemas",
        "replicas", "repos",
    }
)
_PLURAL_ONLY_NOUN_SUFFIXES = (
    "ings", "tions", "sions", "ments", "ities", "ness",
    "ships", "hoods", "isms", "ists", "ables", "ibles", "ics",
)
_INTRANSITIVE_SVO_VERBS = frozenset(
    {
        "work", "works", "pass", "passes", "fail", "fails", "run", "runs",
        "scale", "scales", "grow", "grows", "exist", "exists", "occur",
        "occurs", "happen", "happens", "persist", "persists", "crash",
        "crashes", "hang", "hangs", "wait", "waits", "sleep", "sleeps",
        "stay", "stays", "remain", "remains", "sit", "sits", "listen",
        "listens", "connect", "connects", "commute", "commutes",
        "reconnect", "reconnects", "restart", "restarts", "drain", "drains",
        "recover", "recovers", "expire", "expires", "terminate", "terminates",
    }
)
_CLEAR_PLURAL_VERBS = _EXTRA_TECH_PLURAL_VERBS | frozenset(
    {
        "use", "run", "handle", "support", "store", "track", "parse",
        "read", "write", "connect", "return", "export", "hold", "contain",
        "provide", "create", "prevent", "expose", "flow", "propagate",
        "rely", "manage", "serve", "enforce", "ensure", "maintain", "keep",
        "need", "want", "require", "include", "allow", "cause", "block",
        "trigger", "emit", "sit", "listen", "commute", "show", "break",
        "pass", "fail", "improve", "reduce", "increase", "depend",
        "belong", "prefer", "like", "love", "hate", "own", "live", "work",
        "reside", "speak", "study", "indicate", "reveal", "describe",
        "define", "accept", "reject", "validate", "verify", "produce",
        "consume", "send", "receive", "fetch", "load", "save", "delete",
        "remove", "add", "update", "check", "have", "do", "make", "take",
        "give", "get", "find", "see", "know", "go", "come", "fall",
        "grow", "draw", "fly", "throw", "catch", "teach", "think",
        "bring", "build", "help", "affect", "hit", "open", "clean",
        "limit", "queue", "request", "issue",
    }
)
_EXPANDED_FINITE_VERBS = _KNOWN_FINITE_VERBS | _CLEAR_PLURAL_VERBS | _EXTRA_3SG_ES_IES_VERBS | frozenset(
    {
        f"{v}s" for v in _CLEAR_PLURAL_VERBS if not v.endswith(("s", "x", "z", "ch", "sh", "y"))
    }
)
_SUBJECT_PP_PREPS = _SPLIT_PREP_TOKENS | frozenset(
    {
        "without", "across", "within", "through", "between", "around",
        "near", "behind", "above", "below", "during", "after", "before",
    }
)
_PLURAL_COPULA_AUX = frozenset(
    {
        "are", "were", "have", "do", "can", "could", "will", "would",
        "should", "shall", "must", "may", "might",
    }
)
_PURE_NOUN_ONLY_PLURALS = _PURE_PLURAL_NOUNS - _EXPANDED_FINITE_VERBS
_SINGULAR_HOMOGRAPH_HEADS = frozenset(
    {
        w[:-1]
        for w in (_COMPOUND_PLURAL_HEAD_NOUNS | _NOUN_FIRST_HOMOGRAPHS_PLURAL)
        if w.endswith("s") and not w.endswith(("es", "ss"))
    }
) | frozenset(
    {
        "cache", "queue", "index", "process", "update", "store", "change",
        "route", "rule", "frame", "page", "line", "node", "edge", "state",
        "rate", "issue", "feature", "response", "device", "instance",
        "resource", "release", "branch", "crate", "schema", "replica",
        "artifact", "token", "commit", "scan", "snapshot", "replay",
        "reload", "purge", "rebuild",
    }
)
_PREVERBAL_ADVERBS_SVO = frozenset(
    {
        "also", "often", "usually", "always", "still", "already", "only",
        "just", "generally", "typically", "normally", "frequently",
        "sometimes", "rarely", "seldom", "merely", "simply", "actually",
        "currently", "recently", "automatically",
    }
)
_PREVERBAL_ADVERBS_SVO_ALT = "|".join(sorted(_PREVERBAL_ADVERBS_SVO))
_SVO_HAVE_PARTICIPLE_ALT = "|".join(sorted(_IRREGULAR_PARTICIPLES))
_INVARIABLE_DOWNSTREAM_PAST_VERBS = frozenset(
    {"reset", "cost", "put", "cut", "shut", "hit", "split"}
)


def _is_plural_noun_tok(tok: str) -> bool:
    clean = tok.strip(",.;:!?\"'()[]{}")
    if len(clean) < 3 or clean.isupper():
        return False
    low = clean.lower()
    if low in (
        _SINGULAR_S_TOKENS
        | _SINGULAR_AS_NOUNS
        | _COPULA_VERBS
        | _AUX_MODAL_TOKENS
        | _NON_VERB_PRED_TOKENS
        | _DETERMINER_TOKENS
        | _OPEN_DOMAIN_STOP_SUBJECTS
        | _SPLIT_PREP_TOKENS
    ):
        return False
    if clean.endswith("s") and clean[:-1].isupper():
        return True
    if clean.endswith("es") and len(clean) >= 4 and clean[:-2].isupper():
        return True
    if low in _PLURAL_ACRONYM_IS_NOUNS:
        return True
    if low in (
        _PURE_PLURAL_NOUNS
        | _PLURAL_S_EXCEPTIONS
        | _IRREGULAR_PLURAL_SINGULARS.keys()
        | _ALT_PLURAL_SINGULARS.keys()
    ):
        return True
    if clean.endswith("S"):
        return False
    if len(clean) >= 5 and clean[-3:] == "Ops":
        return False
    if clean[0].isupper() and low in _CAPITALIZED_SINGULAR_S_TOKENS:
        return False
    if low.endswith(("ss", "us", "is")):
        return False
    return low.endswith("s")


def _is_valid_verb_word(tok: str) -> bool:
    clean = tok.strip(",.;:!?\"'()[]{}")
    low = clean.lower()
    if not clean or not clean.islower() or not low.isalpha() or len(low) < 2:
        return False
    return low not in (
        _NON_VERB_PRED_TOKENS
        | _DETERMINER_TOKENS
        | _OPEN_DOMAIN_STOP_SUBJECTS
        | _COPULA_VERBS
        | _AUX_MODAL_TOKENS
        | _COORD_CONJ_TOKENS
        | _TRAILING_PREPS
        | _REL_CLAUSE_TOKENS
    )


def _clause_end_index(spans: list[tuple[str, int, int]], start_idx: int) -> int:
    for k in range(start_idx, len(spans)):
        if k > start_idx:
            prev_raw = spans[k - 1][0].rstrip("\"'()[]{}")
            if prev_raw.endswith((".", "!", "?", ";")):
                return k
        tok_low = spans[k][0].strip(",.;:!?\"'()[]{}").lower()
        if tok_low in (_COORD_CONJ_TOKENS | _REL_CLAUSE_TOKENS):
            return k
    return len(spans)


def _is_downstream_past_verb(
    spans: list[tuple[str, int, int]],
    k: int,
    clause_end: int,
    *,
    anchor_idx: int | None = None,
) -> bool:
    if k >= clause_end:
        return False
    w = spans[k][0].strip(",.;:!?\"'()[]{}")
    w_low = w.lower()
    if not w or not w.islower() or not w_low.isalpha():
        return False
    prev1_low = spans[k - 1][0].strip(",.;:!?\"'()[]{}").lower() if k >= 1 else ""
    prev2_low = spans[k - 2][0].strip(",.;:!?\"'()[]{}").lower() if k >= 2 else ""
    in_det_mod = (prev1_low in (_DETERMINER_TOKENS | _SPLIT_OBJ_DETERMINERS)) or (
        prev2_low in (_DETERMINER_TOKENS | _SPLIT_OBJ_DETERMINERS)
        and (
            prev1_low in (_PRENOMINAL_MOD_BEFORE_ED | _PRENOMINAL_MODIFIER_TOKENS)
            or prev1_low.endswith("ly")
        )
    )
    if w_low in _PAST_FINITE_VERBS:
        if w_low == "left" and prev1_low in (_DETERMINER_TOKENS | _SUBJECT_PP_PREPS):
            return False
        if w_low == "read":
            if prev1_low in (_DETERMINER_TOKENS | _SUBJECT_PP_PREPS):
                return False
            if k + 1 < clause_end:
                nxt_read_low = spans[k + 1][0].strip(",.;:!?\"'()[]{}").lower()
                if nxt_read_low in {
                    "operations", "queries", "requests", "path", "paths", "locks",
                    "replicas", "endpoints", "rate", "rates", "latency",
                    "throughput", "traffic", "access", "mode", "only",
                }:
                    return False
        if w_low in _IRREGULAR_PARTICIPLES and in_det_mod:
            return False
        return True
    if w_low in _INVARIABLE_DOWNSTREAM_PAST_VERBS:
        if in_det_mod or prev1_low in _SUBJECT_PP_PREPS:
            return False
        if k + 1 >= clause_end:
            return False
        nxt_clean = spans[k + 1][0].strip(",.;:!?\"'()[]{}")
        nxt_low = nxt_clean.lower()
        if w_low == "cost":
            return bool(
                (nxt_clean and (nxt_clean[0].isdigit() or nxt_clean[0] == "$"))
                or nxt_low in (_DETERMINER_TOKENS | _SPLIT_OBJ_DETERMINERS)
            )
        if (
            nxt_low
            in (
                _DETERMINER_TOKENS
                | _SPLIT_OBJ_DETERMINERS
                | _SPLIT_PREP_TOKENS
                | _SPLIT_TRAILING_ADVERBS
                | _SPLIT_MASS_NOUNS
            )
            or (nxt_clean and (nxt_clean[0].isdigit() or nxt_clean[0] == "$" or nxt_clean[0].isupper()))
            or _is_plural_noun_tok(nxt_clean)
            or (
                k + 2 < clause_end
                and spans[k + 2][0].strip(",.;:!?\"'()[]{}").lower() in _SPLIT_PREP_TOKENS
            )
        ):
            return True
        return False
    if (
        w_low.endswith("ed")
        and len(w_low) >= 4
        and w_low not in (_NON_ED_VERB_WORDS | _NON_VERB_MODIFIER_TOKENS | _NON_CLAUSE_ED_ADJECTIVES)
    ):
        nxt_clean = spans[k + 1][0].strip(",.;:!?\"'()[]{}") if k + 1 < clause_end else ""
        nxt_low = nxt_clean.lower()
        is_explicit_verb_tail = (
            k + 1 >= clause_end
            or nxt_low
            in (
                _DETERMINER_TOKENS
                | _SPLIT_OBJ_DETERMINERS
                | _SPLIT_PREP_TOKENS
                | _SPLIT_TRAILING_ADVERBS
                | _PRENOMINAL_MOD_BEFORE_ED
                | _COORD_CONJ_TOKENS
            )
            or bool(nxt_clean and (nxt_clean[0].isdigit() or nxt_clean[0] == "$"))
        )
        if in_det_mod and not is_explicit_verb_tail:
            return False
        if anchor_idx is not None:
            anchor_low = spans[anchor_idx][0].strip(",.;:!?\"'()[]{}").lower()
            if anchor_low.endswith("ed") and anchor_low not in _NON_ED_VERB_WORDS:
                if k == anchor_idx + 1:
                    return False
                if all(
                    spans[m][0].strip(",.;:!?\"'()[]{}").lower()
                    in (_PRENOMINAL_MODIFIER_TOKENS | _PRENOMINAL_MOD_BEFORE_ED)
                    or spans[m][0].strip(",.;:!?\"'()[]{}").lower().endswith(("ly", "ed"))
                    for m in range(anchor_idx + 1, k)
                ):
                    return False
        if k + 1 >= clause_end or is_explicit_verb_tail:
            return True
        if (
            prev1_low in (_PRENOMINAL_MODIFIER_TOKENS | _PRENOMINAL_MOD_BEFORE_ED)
            or prev1_low.endswith("ly")
            or (
                nxt_low in _SPLIT_MASS_NOUNS
                and (nxt_clean.islower() or w_low in _COMPOUND_OBJ_ED_PARTICIPLES)
            )
        ):
            return False
        if nxt_clean and nxt_clean[0].isupper():
            if (
                anchor_idx is not None
                and k == anchor_idx + 2
                and nxt_clean.isupper()
                and spans[anchor_idx + 1][0].strip(",.;:!?\"'()[]{}").islower()
                and w_low in _COMPOUND_OBJ_ED_PARTICIPLES
                and not (
                    anchor_idx == 2
                    and (
                        spans[1][0].strip(",.;:!?\"'()[]{}").lower()
                        in (_PRENOMINAL_MODIFIER_TOKENS | _PRENOMINAL_MOD_BEFORE_ED)
                        or spans[1][0].strip(",.;:!?\"'()[]{}").lower().endswith("ly")
                    )
                )
            ):
                return False
            has_following_lowercase_noun = any(
                spans[m][0].strip(",.;:!?\"'()[]{}").islower()
                and spans[m][0].strip(",.;:!?\"'()[]{}").lower()
                not in (
                    _SPLIT_PREP_TOKENS
                    | _SPLIT_TRAILING_ADVERBS
                    | _DETERMINER_TOKENS
                    | _COORD_CONJ_TOKENS
                    | _NON_VERB_PRED_TOKENS
                )
                for m in range(k + 2, clause_end)
            )
            return not has_following_lowercase_noun
        if nxt_clean and nxt_clean.islower():
            if nxt_low in (_PRENOMINAL_MODIFIER_TOKENS | _PRENOMINAL_MOD_BEFORE_ED):
                return True
            if anchor_idx is not None:
                anchor_low = spans[anchor_idx][0].strip(",.;:!?\"'()[]{}").lower()
                anchor_is_prenom_ed_subj = (
                    (
                        k >= anchor_idx + 3
                        and any(
                            spans[m][0].strip(",.;:!?\"'()[]{}")[:1].isupper()
                            for m in range(anchor_idx + 1, k)
                        )
                    )
                    or (
                        anchor_idx == 2
                        and (
                            spans[1][0].strip(",.;:!?\"'()[]{}").lower()
                            in (_PRENOMINAL_MODIFIER_TOKENS | _PRENOMINAL_MOD_BEFORE_ED)
                            or spans[1][0].strip(",.;:!?\"'()[]{}").lower().endswith("ly")
                        )
                    )
                )
                if (
                    (
                        anchor_low.endswith("ed")
                        and anchor_low not in _NON_ED_VERB_WORDS
                        and not anchor_is_prenom_ed_subj
                    )
                    or (
                        anchor_low.endswith("s")
                        and not anchor_low.endswith(("ss", "us", "is", "as", "os"))
                        and (
                            anchor_low in _EXPANDED_FINITE_VERBS
                            or anchor_low.endswith(("izes", "ises", "ifies", "ates"))
                        )
                        and anchor_low not in _NOUN_FIRST_HOMOGRAPHS_PLURAL
                        and anchor_low not in _COMPOUND_PLURAL_HEAD_NOUNS
                        and anchor_low not in _PURE_PLURAL_NOUNS
                    )
                    or (
                        k == anchor_idx + 1
                        and anchor_low in _EXPANDED_FINITE_VERBS
                        and not (
                            anchor_low in _NOUN_FIRST_HOMOGRAPHS_PLURAL
                            and w_low in _KNOWN_FINITE_VERBS
                            and w_low not in _PRENOMINAL_ED_ADJECTIVES
                        )
                    )
                ):
                    return False
            if w_low in _PRENOMINAL_ED_ADJECTIVES:
                return False
        return True
    return False


def _has_downstream_finite_verb(
    spans: list[tuple[str, int, int]],
    start_idx: int,
    *,
    anchor_idx: int | None = None,
    subject_can_be_plural: bool = False,
) -> bool:
    clause_end = _clause_end_index(spans, start_idx)
    seen_plural_noun = subject_can_be_plural
    for k in range(start_idx, clause_end):
        w = spans[k][0].strip(",.;:!?\"'()[]{}")
        w_low = w.lower()
        prev1_clean = spans[k - 1][0].strip(",.;:!?\"'()[]{}") if k >= 1 else ""
        prev1_low = prev1_clean.lower()
        if prev1_low == "to":
            if _is_plural_noun_tok(w) or w_low == "data":
                seen_plural_noun = True
            continue
        prev2_low = spans[k - 2][0].strip(",.;:!?\"'()[]{}").lower() if k >= 2 else ""
        prev3_low = spans[k - 3][0].strip(",.;:!?\"'()[]{}").lower() if k >= 3 else ""
        is_participle_after_be = (
            w.islower()
            and w_low.isalpha()
            and (
                (
                    w_low.endswith("ed")
                    and len(w_low) >= 4
                    and w_low not in _NON_ED_VERB_WORDS
                )
                or w_low
                in (
                    _IRREGULAR_PARTICIPLES
                    | _INVARIABLE_DOWNSTREAM_PAST_VERBS
                    | {"heard", "understood", "laid", "fed", "fought", "sought"}
                )
            )
        )
        after_to_be = (prev2_low == "to" and prev1_low == "be") or (
            prev3_low == "to"
            and prev2_low == "be"
            and prev1_clean.islower()
            and prev1_low.isalpha()
            and (
                prev1_low.endswith("ly")
                or prev1_low
                in (_PRENOMINAL_MOD_BEFORE_ED | _PREVERBAL_ADVERBS_SVO | {"not", "never", "being"})
            )
        )
        if after_to_be and (
            is_participle_after_be
            or (prev2_low == "to" and prev1_low == "be" and w_low in {"not", "never", "being"})
        ):
            continue
        if w_low in _COPULA_VERBS or w_low in _AUX_MODAL_TOKENS:
            return True
        if _is_downstream_past_verb(spans, k, clause_end, anchor_idx=anchor_idx):
            return True
        in_det_np = (prev1_low in (_DETERMINER_TOKENS | _SPLIT_OBJ_DETERMINERS)) or (
            prev2_low in (_DETERMINER_TOKENS | _SPLIT_OBJ_DETERMINERS)
            and (
                prev1_low in (_PRENOMINAL_MOD_BEFORE_ED | _PRENOMINAL_MODIFIER_TOKENS)
                or prev1_low.endswith("ly")
            )
        )
        if (
            w.islower()
            and w_low.isalpha()
            and w_low not in (
                _NON_VERB_MODIFIER_TOKENS
                | _COMPOUND_PLURAL_HEAD_NOUNS
                | _PURE_PLURAL_NOUNS
                | _TRAILING_PREPS
                | _DETERMINER_TOKENS
                | _NON_VERB_PRED_TOKENS
            )
        ):
            if (
                not in_det_np
                and seen_plural_noun
                and w_low in _CLEAR_PLURAL_VERBS
                and (k + 1 < clause_end or w_low in _INTRANSITIVE_SVO_VERBS)
            ):
                return True
            if (
                not in_det_np
                and w_low.endswith("s")
                and not w_low.endswith(("ss", "us", "is", "as", "os"))
                and w_low not in _SINGULAR_S_TOKENS
                and w_low in _EXPANDED_FINITE_VERBS
                and (k + 1 < clause_end or w_low in _INTRANSITIVE_SVO_VERBS)
            ):
                return True
        if _is_plural_noun_tok(w) or w_low == "data":
            seen_plural_noun = True
    return False


def _is_plural_following_verb(
    spans: list[tuple[str, int, int]], idx: int, *, anchor_idx: int | None = None
) -> bool:
    if idx >= len(spans):
        return False
    tok_clean = spans[idx][0].strip(",.;:!?\"'()[]{}")
    tok_low = tok_clean.lower()
    if not tok_clean or not tok_clean.islower() or not tok_low.isalpha():
        return False
    if tok_low in _PLURAL_COPULA_AUX:
        return idx + 1 < len(spans)
    clause_end = _clause_end_index(spans, idx)
    if _is_downstream_past_verb(spans, idx, clause_end, anchor_idx=anchor_idx):
        return True
    if tok_low in _PAST_FINITE_VERBS:
        return True
    if tok_low.endswith("ed") and tok_low not in _NON_ED_VERB_WORDS:
        return False
    if tok_low in _NOUN_ADJUNCT_OBJECT_MODIFIERS and idx + 1 < clause_end:
        nxt_clean = spans[idx + 1][0].strip(",.;:!?\"'()[]{}")
        nxt_low = nxt_clean.lower()
        if (
            nxt_clean.islower()
            and nxt_low.isalpha()
            and nxt_low
            not in (
                _DETERMINER_TOKENS
                | _SPLIT_OBJ_DETERMINERS
                | _TRAILING_PREPS
                | _SPLIT_TRAILING_ADVERBS
                | _COORD_CONJ_TOKENS
                | _COPULA_VERBS
                | _AUX_MODAL_TOKENS
                | _SPLIT_MASS_NOUNS
            )
        ):
            return _has_downstream_finite_verb(
                spans, idx + 2, anchor_idx=anchor_idx, subject_can_be_plural=True
            )
    anchor_low_pfv = (
        spans[anchor_idx][0].strip(",.;:!?\"'()[]{}").lower()
        if anchor_idx is not None
        else ""
    )
    anchor_is_unlisted_noun_s = bool(
        anchor_low_pfv
        and anchor_low_pfv.endswith("s")
        and anchor_low_pfv not in _EXPANDED_FINITE_VERBS
        and not anchor_low_pfv.endswith(("izes", "ises", "ifies", "ates"))
    )
    if (
        (
            tok_low in _CLEAR_PLURAL_VERBS
            or tok_low in _KNOWN_FINITE_VERBS
            or (
                anchor_is_unlisted_noun_s
                and not tok_low.endswith("ing")
                and not tok_low.endswith(_NON_VERB_PLUR_SUFFIXES)
                and tok_low
                not in (
                    _PURE_PLURAL_NOUNS
                    | _SPLIT_MASS_NOUNS
                    | _PRENOMINAL_MODIFIER_TOKENS
                    | _PRENOMINAL_MOD_BEFORE_ED
                    | _SPLIT_TRAILING_ADVERBS
                    | _PREVERBAL_ADVERBS_SVO
                )
            )
        )
        and (not tok_low.endswith("s") or (tok_low.endswith("ss") and tok_low not in _PURE_NOUN_SS))
        and tok_low not in (
            _NON_VERB_MODIFIER_TOKENS
            | _COMPOUND_PLURAL_HEAD_NOUNS
            | _TRAILING_PREPS
            | _DETERMINER_TOKENS
            | _NON_VERB_PRED_TOKENS
        )
    ):
        return idx + 1 < len(spans) or tok_low in _INTRANSITIVE_SVO_VERBS
    return False


def _has_coordinated_subject_verb_at_coord(
    spans: list[tuple[str, int, int]], coord_idx: int
) -> bool:
    if coord_idx >= len(spans) or coord_idx + 1 >= len(spans):
        return False
    coord_low = spans[coord_idx][0].strip(",.;:!?\"'()[]{}").lower()
    if coord_low not in _COORD_CONJ_TOKENS:
        return False
    after_coord_clean = spans[coord_idx + 1][0].strip(",.;:!?\"'()[]{}")
    after_coord_low = after_coord_clean.lower()
    _freq_adverbs = frozenset(
        {"daily", "weekly", "monthly", "yearly", "hourly", "nightly", "quarterly"}
    )
    is_coord_ed_finite_verb = False
    if coord_idx + 2 < len(spans):
        ed_clean = spans[coord_idx + 2][0].strip(",.;:!?\"'()[]{}")
        ed_low = ed_clean.lower()
        if (
            ed_clean.islower()
            and ed_low.isalpha()
            and ed_low.endswith("ed")
            and ed_low not in _NON_ED_VERB_WORDS
        ):
            nxt_ed_low = (
                spans[coord_idx + 3][0].strip(",.;:!?\"'()[]{}").lower()
                if coord_idx + 3 < len(spans)
                else ""
            )
            nxt_ed_is_non_prenom_ly = (
                nxt_ed_low.endswith("ly")
                and nxt_ed_low not in _freq_adverbs
                and nxt_ed_low not in _PRENOMINAL_MODIFIER_TOKENS
                and nxt_ed_low not in _PRENOMINAL_MOD_BEFORE_ED
                and (
                    coord_idx + 3 == len(spans) - 1
                    or (
                        coord_idx + 4 < len(spans)
                        and spans[coord_idx + 4][0].strip(",.;:!?\"'()[]{}").lower()
                        in (_SUBJECT_PP_PREPS | _TRAILING_PREPS | _COORD_CONJ_TOKENS)
                    )
                )
            )
            is_coord_ed_finite_verb = bool(
                coord_idx + 2 == len(spans) - 1
                or nxt_ed_low
                in (
                    _SUBJECT_PP_PREPS
                    | _TRAILING_PREPS
                    | _DETERMINER_TOKENS
                    | _COORD_CONJ_TOKENS
                    | (_SPLIT_TRAILING_ADVERBS - _freq_adverbs)
                )
                or (nxt_ed_low in _freq_adverbs and coord_idx + 3 == len(spans) - 1)
                or nxt_ed_is_non_prenom_ly
            )
    is_coord_plural_noun_before_terminal_verb = (
        coord_idx + 2 < len(spans)
        and _is_plural_noun_tok(after_coord_clean)
        and (
            spans[coord_idx + 2][0].strip(",.;:!?\"'()[]{}").lower()
            in (_PLURAL_COPULA_AUX | _PAST_FINITE_VERBS)
            or is_coord_ed_finite_verb
            or (
                not spans[coord_idx + 2][0].strip(",.;:!?\"'()[]{}").lower().endswith("ed")
                and _is_downstream_past_verb(
                    spans, coord_idx + 2, len(spans), anchor_idx=coord_idx + 1
                )
            )
        )
    )
    if after_coord_low not in _DETERMINER_TOKENS and not is_coord_plural_noun_before_terminal_verb and (
        after_coord_low in (_COPULA_VERBS | _AUX_MODAL_TOKENS | _PAST_FINITE_VERBS)
        or (
            after_coord_clean.islower()
            and after_coord_low.endswith("s")
            and not after_coord_low.endswith(("ss", "us", "is", "as", "os"))
            and after_coord_low in _EXPANDED_FINITE_VERBS
        )
        or (
            after_coord_clean.islower()
            and after_coord_low.endswith("ed")
            and after_coord_low not in _NON_ED_VERB_WORDS
        )
    ):
        return False
    for m in range(coord_idx + 2, len(spans)):
        w = spans[m][0].strip(",.;:!?\"'()[]{}")
        w_low = w.lower()
        if w_low in _PLURAL_COPULA_AUX:
            return True
        if _is_downstream_past_verb(spans, m, len(spans)):
            return True
        if (
            w.islower()
            and w_low.isalpha()
            and w_low in _CLEAR_PLURAL_VERBS
            and w_low
            not in (
                _NON_VERB_MODIFIER_TOKENS
                | _COMPOUND_PLURAL_HEAD_NOUNS
                | _PURE_PLURAL_NOUNS
                | _TRAILING_PREPS
                | _DETERMINER_TOKENS
                | _NON_VERB_PRED_TOKENS
            )
        ):
            return True
    return False


def _has_coordinated_subject_verb(spans: list[tuple[str, int, int]], i: int) -> bool:
    coord_idx = _clause_end_index(spans, i + 1)
    return _has_coordinated_subject_verb_at_coord(spans, coord_idx)


def _is_active_verb_boundary(spans: list[tuple[str, int, int]], i: int) -> bool:
    if i + 1 >= len(spans):
        return False
    tok_clean = spans[i][0].strip(",.;:!?\"'()[]{}")
    tok_low = tok_clean.lower()
    if not tok_clean or not tok_clean.islower() or not tok_low.isalpha():
        return False
    if len(tok_low) < 3 and tok_low not in {"go", "do"}:
        return False
    if tok_low in (
        _NON_VERB_PRED_TOKENS
        | _DETERMINER_TOKENS
        | _OPEN_DOMAIN_STOP_SUBJECTS
        | _COPULA_VERBS
        | _AUX_MODAL_TOKENS
        | _COORD_CONJ_TOKENS
        | _TRAILING_PREPS
        | _REL_CLAUSE_TOKENS
        | _NON_VERB_MODIFIER_TOKENS
    ):
        return False

    prev_clean = spans[i - 1][0].strip(",.;:!?\"'()[]{}")
    prev_low = prev_clean.lower()
    if prev_low in _DETERMINER_TOKENS or prev_low in _SUBJECT_PP_PREPS:
        return False
    prev_is_plural = _is_plural_noun_tok(prev_clean)
    first_prep_idx = next(
        (
            k
            for k in range(1, i)
            if spans[k][0].strip(",.;:!?\"'()[]{}").lower() in _SUBJECT_PP_PREPS
        ),
        None,
    )
    if first_prep_idx is not None and first_prep_idx >= 2:
        head_clean = spans[first_prep_idx - 1][0].strip(",.;:!?\"'()[]{}")
    else:
        head_clean = prev_clean
    head_low = head_clean.lower()
    head_is_plural = _is_plural_noun_tok(head_clean)
    subj_head_end = first_prep_idx if first_prep_idx is not None else i
    has_coord_and = any(
        spans[k][0].strip(",.;:!?\"'()[]{}").lower() == "and"
        and (
            k < subj_head_end
            or (
                k + 1 < i
                and spans[k + 1][0].strip(",.;:!?\"'()[]{}").lower() in _DETERMINER_TOKENS
            )
        )
        for k in range(1, i)
    )
    subj_has_plural_head = (
        head_is_plural
        or head_low == "data"
        or has_coord_and
        or any(
            _is_plural_noun_tok(spans[k][0])
            for k in range(1, subj_head_end)
            if spans[k][0].strip(",.;:!?\"'()[]{}").lower()
            in (_COMPOUND_PLURAL_HEAD_NOUNS | _PURE_PLURAL_NOUNS)
            or (
                k + 1 < subj_head_end
                and spans[k + 1][0].strip(",.;:!?\"'()[]{}").lower() in _SUBJECT_PP_PREPS
            )
        )
    )

    nxt_clean = spans[i + 1][0].strip(",.;:!?\"'()[]{}")
    nxt_low = nxt_clean.lower()

    if tok_low in _INVARIABLE_PAST_VERBS:
        if _has_downstream_finite_verb(
            spans, i + 1, anchor_idx=i, subject_can_be_plural=subj_has_plural_head
        ):
            return False
        if (
            tok_low in {"reset", "put", "cut", "shut"}
            and i + 3 < len(spans)
            and nxt_clean.islower()
            and nxt_low.isalpha()
            and not _is_plural_noun_tok(nxt_clean)
            and nxt_low not in (_DETERMINER_TOKENS | _SPLIT_PREP_TOKENS | _COORD_CONJ_TOKENS)
        ):
            nxt2_clean = spans[i + 2][0].strip(",.;:!?\"'()[]{}")
            nxt2_low = nxt2_clean.lower()
            if (
                nxt2_clean.islower()
                and nxt2_low.isalpha()
                and nxt2_low.endswith("s")
                and not nxt2_low.endswith(("ss", "us", "is", "as", "os"))
                and nxt2_low not in (_PURE_PLURAL_NOUNS | _COMPOUND_PLURAL_HEAD_NOUNS | _SINGULAR_S_TOKENS)
            ):
                return False
        if prev_is_plural or prev_low == "data" or subj_has_plural_head:
            return True
        return bool(
            nxt_low in (_DETERMINER_TOKENS | _TRAILING_PREPS)
            or (nxt_clean and (nxt_clean[0].isdigit() or nxt_clean[0] == "$" or nxt_clean[0].isupper()))
            or (
                prev_low not in _PRENOMINAL_MODIFIER_TOKENS
                and (
                    _is_plural_noun_tok(nxt_clean)
                    or nxt_low in _SPLIT_MASS_NOUNS
                    or (
                        (
                            tok_low in {"reset", "put", "cut", "shut"}
                            or (
                                tok_low == "hit"
                                and nxt_low
                                not in {"rate", "rates", "ratio", "ratios", "count", "counts"}
                            )
                        )
                        and nxt_clean.islower()
                        and nxt_low.isalpha()
                        and nxt_low
                        not in (
                            _COPULA_VERBS
                            | _AUX_MODAL_TOKENS
                            | _NON_VERB_PRED_TOKENS
                            | _DETERMINER_TOKENS
                        )
                    )
                )
            )
        )

    if tok_low in _PAST_FINITE_VERBS or tok_low in _IRREGULAR_PARTICIPLES:
        if (
            (
                prev_low.endswith("ly")
                or prev_low in (_PRENOMINAL_MOD_BEFORE_ED | _PRENOMINAL_MODIFIER_TOKENS)
                or tok_low in _IRREGULAR_PARTICIPLES
            )
            and _has_downstream_finite_verb(
                spans, i + 1, anchor_idx=i, subject_can_be_plural=subj_has_plural_head
            )
        ):
            return False
        if tok_low in _PAST_FINITE_VERBS:
            return True

    if tok_low.endswith("ed") and tok_low not in _NON_ED_VERB_WORDS:
        if nxt_low in (_DETERMINER_TOKENS | _SPLIT_OBJ_DETERMINERS):
            return True
        is_prenominal_ed_candidate = (
            prev_low.endswith("ly")
            or prev_low in (_PRENOMINAL_MOD_BEFORE_ED | _PRENOMINAL_MODIFIER_TOKENS)
            or tok_low in _PRENOMINAL_ED_ADJECTIVES
        )
        if _has_downstream_finite_verb(
            spans, i + 1, anchor_idx=i, subject_can_be_plural=subj_has_plural_head
        ) or (is_prenominal_ed_candidate and _has_coordinated_subject_verb(spans, i)):
            if is_prenominal_ed_candidate:
                return False
            if nxt_low not in _TRAILING_PREPS and not (nxt_clean and nxt_clean[0].isdigit()):
                return False
        return True

    if (
        tok_low.endswith("s")
        and not tok_low.endswith(("ss", "us", "is", "as", "os"))
        and tok_low not in _SINGULAR_S_TOKENS
    ):
        is_cap_proper_singular_before_pure_3sg = (
            bool(head_clean)
            and head_clean[0].isupper()
            and not (head_clean.endswith("s") and head_clean[:-1].isupper())
            and not (head_clean.endswith("es") and len(head_clean) >= 4 and head_clean[:-2].isupper())
            and head_low not in (_PURE_PLURAL_NOUNS | _PLURAL_ACRONYM_IS_NOUNS)
            and spans[0][0].strip(",.;:!?\"'()[]{}").lower() not in {"these", "those"}
            and (
                tok_low in _EXPANDED_FINITE_VERBS
                or tok_low.endswith(("izes", "ises", "ifies", "ates"))
            )
            and tok_low not in (_NOUN_FIRST_HOMOGRAPHS_PLURAL | _COMPOUND_PLURAL_HEAD_NOUNS | _PURE_PLURAL_NOUNS)
        )
        if (head_is_plural and head_low != "data" and not is_cap_proper_singular_before_pure_3sg) or has_coord_and:
            return False
        if tok_low in _PURE_NOUN_ONLY_PLURALS:
            return False
        if tok_low not in _EXPANDED_FINITE_VERBS and tok_low.endswith(_PLURAL_ONLY_NOUN_SUFFIXES):
            return False
        if (
            tok_low in (_COMPOUND_PLURAL_HEAD_NOUNS | _PURE_PLURAL_NOUNS | _NOUN_FIRST_HOMOGRAPHS_PLURAL)
            or tok_low not in _EXPANDED_FINITE_VERBS
        ):
            if _is_plural_following_verb(spans, i + 1, anchor_idx=i):
                return False
            if nxt_low in _PREVERBAL_ADVERBS_SVO and _is_plural_following_verb(
                spans, i + 2, anchor_idx=i
            ):
                return False
            if nxt_low in _TRAILING_PREPS and _has_downstream_finite_verb(
                spans,
                i + 1,
                anchor_idx=i,
                subject_can_be_plural=subj_has_plural_head if nxt_low == "to" else True,
            ):
                return False
            if (nxt_low in _TRAILING_PREPS or nxt_low in _COORD_CONJ_TOKENS) and _has_coordinated_subject_verb(spans, i):
                return False
        return True

    if subj_has_plural_head and not tok_low.endswith("ing"):
        is_candidate_verb = (
            tok_low in _EXPANDED_FINITE_VERBS
            or (
                (not tok_low.endswith("s") or (tok_low.endswith("ss") and tok_low not in _PURE_NOUN_SS))
                and not tok_low.endswith(_NON_VERB_PLUR_SUFFIXES)
                and tok_low
                not in (
                    _NON_VERB_MODIFIER_TOKENS
                    | _PURE_PLURAL_NOUNS
                    | _COMPOUND_PLURAL_HEAD_NOUNS
                    | _SPLIT_MASS_NOUNS
                    | _PRENOMINAL_MODIFIER_TOKENS
                    | _PRENOMINAL_MOD_BEFORE_ED
                    | _SPLIT_TRAILING_ADVERBS
                    | _PREVERBAL_ADVERBS_SVO
                )
            )
        )
        if not is_candidate_verb:
            return False
        if nxt_low in (_COPULA_VERBS | _AUX_MODAL_TOKENS | _PAST_FINITE_VERBS):
            return False
        if _is_downstream_past_verb(spans, i + 1, len(spans), anchor_idx=i):
            return False
        if nxt_low in _TRAILING_PREPS and _has_downstream_finite_verb(
            spans, i + 1, anchor_idx=i, subject_can_be_plural=True
        ):
            return False
        if (
            nxt_clean.islower()
            and nxt_low.endswith("s")
            and not nxt_low.endswith(("ss", "us", "is"))
            and nxt_low in _EXPANDED_FINITE_VERBS
            and i + 2 < len(spans)
        ):
            after_nxt_low = spans[i + 2][0].strip(",.;:!?\"'()[]{}").lower()
            if (
                nxt_low not in _NOUN_FIRST_HOMOGRAPHS_PLURAL
                or nxt_low in _INTRANSITIVE_SVO_VERBS
                or (
                    tok_low in _SINGULAR_HOMOGRAPH_HEADS
                    and after_nxt_low not in _SUBJECT_PP_PREPS
                )
            ):
                return False
        if nxt_low in _PREVERBAL_ADVERBS_SVO and _has_downstream_finite_verb(
            spans, i + 2, anchor_idx=i, subject_can_be_plural=True
        ):
            return False
        if (first_prep_idx is not None or nxt_low in _TRAILING_PREPS) and _has_coordinated_subject_verb(spans, i):
            return False
        return True

    return False


def _parse_aux_or_neg_predicate_at(
    spans: list[tuple[str, int, int]], i: int
) -> tuple[int, int, int] | None:
    tok_low = spans[i][0].strip(",.;:!?\"'()[]{}").lower()
    stem_low = _NEG_CONTRACTION_STEMS.get(tok_low, tok_low)
    is_neg_contraction = tok_low in _NEG_CONTRACTION_STEMS
    if stem_low in (_MODALS | _DO_AUX | _HAVE_AUX):
        idx = i + 1
        has_neg = is_neg_contraction
        if not is_neg_contraction and idx < len(spans) and spans[idx][0].strip(",.;:!?\"'()[]{}").lower() in {"not", "never"}:
            has_neg = True
            idx += 1
        elif (
            idx + 1 < len(spans)
            and spans[idx][0].strip(",.;:!?\"'()[]{}").lower() in _PREVERBAL_ADVERBS_SVO
        ):
            peek_clean = spans[idx + 1][0].strip(",.;:!?\"'()[]{}")
            peek_low = peek_clean.lower()
            if stem_low in _HAVE_AUX:
                if peek_low == "been" or (
                    peek_clean.islower()
                    and peek_low.isalpha()
                    and (
                        (peek_low.endswith("ed") and peek_low not in _NON_ED_VERB_WORDS)
                        or peek_low in _IRREGULAR_PARTICIPLES
                    )
                ):
                    idx += 1
            elif peek_low == "be" or _is_valid_verb_word(peek_clean):
                idx += 1
        if stem_low in _HAVE_AUX:
            if idx < len(spans):
                nxt_clean = spans[idx][0].strip(",.;:!?\"'()[]{}")
                nxt_low = nxt_clean.lower()
                if nxt_low == "been":
                    idx += 1
                elif nxt_clean.islower() and nxt_low.isalpha() and (
                    (nxt_low.endswith("ed") and nxt_low not in _NON_ED_VERB_WORDS)
                    or nxt_low in _IRREGULAR_PARTICIPLES
                ):
                    idx += 1
                    if idx + 1 < len(spans) and spans[idx][0].lower() in _TRAILING_PREPS:
                        idx += 1
                elif not has_neg:
                    # Bare possessive have/has/had (e.g. "The server has fast caching.")
                    pass
                else:
                    return None
        else:
            if idx >= len(spans):
                return None
            nxt_clean = spans[idx][0].strip(",.;:!?\"'()[]{}")
            nxt_low = nxt_clean.lower()
            if nxt_low == "be":
                idx += 1
            elif _is_valid_verb_word(nxt_clean):
                idx += 1
                if idx + 1 < len(spans) and spans[idx][0].lower() in _TRAILING_PREPS:
                    idx += 1
            else:
                return None
        if idx >= len(spans):
            return None
        return (spans[i][1], spans[idx - 1][2], idx)

    neg_end: int | None = None
    if tok_low == "no" and i + 1 < len(spans) and spans[i + 1][0].lower() == "longer":
        neg_end = i + 2
    elif tok_low in {"never", "not"}:
        neg_end = i + 1
    if neg_end is not None and neg_end < len(spans):
        v_clean = spans[neg_end][0].strip(",.;:!?\"'()[]{}")
        if _is_valid_verb_word(v_clean) and len(v_clean) >= 3:
            idx = neg_end + 1
            if idx + 1 < len(spans) and spans[idx][0].lower() in _TRAILING_PREPS:
                idx += 1
            if idx < len(spans):
                return (spans[i][1], spans[idx - 1][2], idx)
    return None


def _match_determiner_svo(cleaned: str) -> tuple[str, str, str] | None:
    spans = [(m.group(0), m.start(), m.end()) for m in re.finditer(r"\S+", cleaned)]
    if len(spans) < 3:
        return None
    first_low = spans[0][0].lower().strip(",.;:!?")
    if first_low not in _DET_SVO_STARTERS:
        return None
    w1_clean = spans[1][0].strip(",.;:!?\"'()[]{}")
    w1_low = w1_clean.lower()
    if not w1_clean or not w1_clean[0].isalpha():
        return None
    if (
        w1_low in _COPULA_VERBS
        or w1_low in _AUX_MODAL_TOKENS
        or w1_low in _COORD_CONJ_TOKENS
        or w1_low in _DETERMINER_TOKENS
    ):
        return None

    limit = min(len(spans) - 1, 13)
    in_coord_subj = False
    for i in range(2, limit + 1):
        tok_clean = spans[i][0].strip(",.;:!?\"'()[]{}")
        tok_low = tok_clean.lower()
        if tok_low in _COPULA_VERBS:
            return None
        if tok_low in _COORD_CONJ_TOKENS:
            if (
                tok_low == "and"
                and not in_coord_subj
                and i + 2 < len(spans)
                and _has_coordinated_subject_verb_at_coord(spans, i)
            ):
                in_coord_subj = True
                continue
            return None
        if tok_low in _REL_CLAUSE_TOKENS:
            return None
        if tok_low in _DETERMINER_TOKENS and tok_clean != "A":
            prev_tok_low = spans[i - 1][0].strip(",.;:!?\"'()[]{}").lower()
            if prev_tok_low not in _SUBJECT_PP_PREPS and prev_tok_low != "and":
                return None

        aux_match = _parse_aux_or_neg_predicate_at(spans, i)
        if aux_match is not None:
            p_start, p_end, obj_idx = aux_match
            raw_subj = cleaned[:p_start].strip()
            raw_pred = cleaned[p_start:p_end].strip()
            raw_obj = cleaned[spans[obj_idx][1] :].strip().strip(",.;")
            if raw_subj and raw_pred and raw_obj:
                return (raw_subj, raw_pred, raw_obj)
            return None

        if _is_active_verb_boundary(spans, i):
            p_start = spans[i][1]
            p_end = spans[i][2]
            obj_idx = i + 1
            if obj_idx + 1 < len(spans) and spans[obj_idx][0].lower() in _TRAILING_PREPS:
                p_end = spans[obj_idx][2]
                obj_idx += 1
            raw_subj = cleaned[:p_start].strip()
            raw_pred = cleaned[p_start:p_end].strip()
            raw_obj = cleaned[spans[obj_idx][1] :].strip().strip(",.;")
            if raw_subj and raw_pred and raw_obj:
                return (raw_subj, raw_pred, raw_obj)
            return None
    return None


def extract_open_domain_facts(
    text: str | Any,
    *,
    tenant_id: str = "default",
    user_id: str | None = None,
    branch: str = "main",
    evidence_ids: Sequence[str] | None = None,
    source_evidence_cids: Sequence[str] | None = None,
    evidence_cids: Sequence[str] | None = None,
    trust_tier: int = int(TrustTier.DIRECT_USER),
    access_policy: dict[str, Any] | None = None,
    created_at: datetime | None = None,
    valid_from: datetime | None = None,
    evaluated_at: datetime | None = None,
    speaker_role: str = "user",
    reference_time: datetime | None = None,
    is_hypothetical: bool = False,
) -> OpenDomainFacts:
    """Induce structured Subject-Verb-Object assertions from open-domain conversational statements."""
    if not isinstance(text, str) and hasattr(text, "content"):
        ev_obj = text
        text = str(getattr(ev_obj, "content", "") or "")
        if tenant_id == "default" and getattr(ev_obj, "tenant_id", None):
            tenant_id = str(ev_obj.tenant_id)
        if not (source_evidence_cids or evidence_ids or evidence_cids) and getattr(
            ev_obj, "cid", None
        ):
            source_evidence_cids = [str(ev_obj.cid)]
        if created_at is None and getattr(ev_obj, "created_at", None):
            created_at = ev_obj.created_at
        if valid_from is None and getattr(ev_obj, "valid_from", None):
            valid_from = ev_obj.valid_from
        if access_policy is None and getattr(ev_obj, "access_policy", None):
            access_policy = dict(ev_obj.access_policy)

    cids = list(source_evidence_cids or evidence_ids or evidence_cids or [])
    base_valid_from = valid_from or evaluated_at or created_at or utc_now()
    ref_time = reference_time or evaluated_at or created_at or valid_from or utc_now()
    policy = dict(access_policy or {})

    assertions: list[Assertion] = []
    relations: list[Relation] = []
    seen: set[tuple[str, str, str]] = set()

    sentence_pairs = [(clause, clause) for clause in split_episodic_clauses(text)]

    for sentence, parent_sentence in sentence_pairs:
        if sentence.endswith("?"):
            continue
        cleaned_sent, sent_hypo1 = strip_hypothetical_prefix(sentence)
        cleaned_temporal = _strip_temporal_affixes(cleaned_sent)
        cleaned, sent_hypo2 = strip_hypothetical_prefix(cleaned_temporal)
        if not cleaned or len(cleaned.split()) < 3:
            continue
        first_word = cleaned.split()[0].lower().strip(",.;:!?")
        if first_word in _OPEN_DOMAIN_STOP_SUBJECTS:
            continue

        is_sent_hypo = (
            is_hypothetical
            or sent_hypo1
            or sent_hypo2
            or bool(_HYPOTHETICAL_PATTERN.search(sentence))
            or bool(_HYPOTHETICAL_PATTERN.search(parent_sentence))
        )

        epistemic_class = classify_epistemic_fact(sentence, speaker_role=speaker_role)
        occ_start, occ_end, precision = parse_relative_or_prose_date(
            sentence, reference_time=ref_time
        )
        if precision == "none":
            occ_start, occ_end, precision = parse_relative_or_prose_date(
                parent_sentence, reference_time=ref_time
            )

        qualifiers: dict[str, Any] = {
            "epistemic_class": epistemic_class,
            "speaker_role": speaker_role,
        }
        if is_sent_hypo:
            qualifiers["is_hypothetical"] = True
        if occ_start is not None and occ_end is not None and precision != "none":
            qualifiers["occurrence_start"] = IsoDateTime(occ_start)
            qualifiers["occurrence_end"] = IsoDateTime(occ_end)
            qualifiers["temporal_precision"] = precision

        matched_svo: tuple[str, str, str] | None = None
        copular_rejected = False
        m_owned = re.match(r"(?i)^(?:my|our)\s+([a-z][a-z ]{0,40}?)\s+(?:is|are|was|were)\s+(.+)$", cleaned)
        if m_owned:
            owned_object = m_owned.group(2).strip().strip(",.;")
            negative = bool(re.match(r"(?i)^not\s+", owned_object))
            cand_subj = _normalize_open_subject("I", speaker_role)
            cand_pred = ("not_" if negative else "") + _normalize_open_predicate(m_owned.group(1))
            cand_obj = re.sub(r"(?i)^not\s+", "", owned_object)
            if _is_trivial_copular_tautology(
                cand_subj,
                cand_pred,
                cand_obj,
                raw_subj="",
                is_owned_copula=True,
            ):
                copular_rejected = True
            else:
                matched_svo = (cand_subj, cand_pred, cand_obj)
        m_identity = re.match(r"(?i)^(I|we)\s+(?:am|are|was|were)\s+((?:(?:not|no\s+longer|never)\s+)?(?:a|an)\s+.+)$", cleaned)
        if m_identity and matched_svo is None and not copular_rejected:
            obj = m_identity.group(2).strip().strip(",.;")
            negative = bool(re.match(r"(?i)^(?:not|no\s+longer|never)\s+", obj))
            obj = re.sub(r"(?i)^(?:(?:not|no\s+longer|never)\s+)?(?:a|an)\s+", "", obj)
            cand_subj = _normalize_open_subject(m_identity.group(1), speaker_role)
            cand_pred = "not_is_a" if negative else "is_a"
            if _is_trivial_copular_tautology(cand_subj, cand_pred, obj):
                copular_rejected = True
            else:
                matched_svo = (cand_subj, cand_pred, obj)

        # Pattern 1: Copula + adjective/participle + preposition
        # e.g., "I am allergic to shellfish", "The service is deployed on Kubernetes"
        _det_subj = (
            rf"(?:My|Our|The|A|An|my|our|the|a|an)\s+{_CLAUSE_SUBJ_START_BLOCK}[A-Za-z][A-Za-z0-9_.-]*"
            rf"(?:\s+{_CLAUSE_SUBJ_START_BLOCK}[A-Za-z0-9_.-]+){{0,7}}"
        )
        _prop_subj = (
            rf"[A-Z][A-Za-z0-9_.-]*(?:\s+(?:and\s+)?{_CLAUSE_SUBJ_START_BLOCK}[A-Z0-9][A-Za-z0-9_.-]*){{0,4}}"
        )
        m_cop_prep = re.match(
            rf"^(?P<subj>I|We|i|we|{_det_subj}|{_prop_subj})\s+"
            r"(?P<cop>am|is|are|was|were|isn't|aren't|wasn't|weren't)\s+(?P<pred>(?:(?:not|no\s+longer|never)\s+)?(?!(?:kinds?|sorts?|types?|forms?|pieces?|examples?)\s+of\b)[a-z]{3,}\s+(?:to|in|on|for|with|of|by|from|at|into))\s+"
            r"(?P<obj>[A-Za-z0-9$][^\n!?]{0,120})$",
            cleaned,
        )
        if m_cop_prep and matched_svo is None and not copular_rejected:
            raw_cp_subj = m_cop_prep.group("subj").strip()
            cp_subj_tokens = [tok.lower() for tok in raw_cp_subj.split()]
            if not any(
                tok in _COPULA_VERBS or tok in _AUX_MODAL_TOKENS
                for tok in cp_subj_tokens
            ) and not (
                cp_subj_tokens
                and cp_subj_tokens[0] in _DETERMINER_TOKENS
                and any(tok in _COORD_CONJ_TOKENS for tok in cp_subj_tokens)
            ):
                subj = _normalize_open_subject(raw_cp_subj, speaker_role)
                raw_cp_pred = m_cop_prep.group("pred")
                if m_cop_prep.group("cop").lower() in _NEG_CONTRACTION_STEMS and not raw_cp_pred.lower().startswith("not "):
                    raw_cp_pred = "not " + raw_cp_pred
                pred = _normalize_open_predicate(raw_cp_pred)
                obj = m_cop_prep.group("obj").strip().strip(",.;")
                if subj and pred and obj:
                    matched_svo = (subj, pred, obj)

        # Pattern 2: Active SVO clause
        # e.g., "We deployed the payment service on Kubernetes", "Alice prefers dark mode", "The database uses PostgreSQL 16"
        if matched_svo is None and not copular_rejected:
            svo_parts: tuple[str, str, str] | None = None
            if first_word in _DET_SVO_STARTERS:
                svo_parts = _match_determiner_svo(cleaned)
            else:
                m_svo = re.match(
                    rf"^(?P<subj>I|We|i|we|{_prop_subj})\s+"
                    r"(?P<pred>(?:(?:can|cannot|could|will|would|should|must|may|might|can't|couldn't|won't|wouldn't|shouldn't|mustn't|mightn't)\s+"
                    rf"(?:(?:not|never|{_PREVERBAL_ADVERBS_SVO_ALT})\s+)?be\b|"
                    rf"(?:have|has|had|haven't|hasn't|hadn't)\s+(?:(?:not|never|{_PREVERBAL_ADVERBS_SVO_ALT})\s+)?"
                    rf"(?:been|[a-z]+ed|{_SVO_HAVE_PARTICIPLE_ALT})\b(?:\s+(?:to|on|in|for|with|from|at|into|over))?|"
                    r"(?:have|has|had)\b|"
                    r"(?:(?:do|does|did|can|cannot|could|will|would|should|must|may|might|don't|doesn't|didn't|can't|couldn't|won't|wouldn't|shouldn't|mustn't|mightn't)\s+(?:not\s+|never\s+)?)?"
                    r"(?:(?:no\s+longer|never|not)\s+)?[a-z]{3,}(?:ed|es|s|ing)?(?:\s+(?:to|on|in|for|with|from|at|into|over))?))\s+"
                    r"(?P<obj>[A-Za-z0-9$][^\n!?]{0,120})$",
                    cleaned,
                )
                if m_svo:
                    svo_parts = (
                        m_svo.group("subj"),
                        m_svo.group("pred").strip(),
                        m_svo.group("obj").strip().strip(",.;"),
                    )
            if svo_parts is not None:
                raw_subj, raw_pred, raw_obj = svo_parts
                pred_first = re.sub(r"^(?:no\s+longer|never|not)\s+", "", raw_pred).split()[0].lower()
                subj_tokens_low = [tok.lower() for tok in raw_subj.split()]
                obj_first = raw_obj.split()[0].lower() if raw_obj.split() else ""
                pred_ends_with_to = raw_pred.lower().endswith(" to")
                blocked_obj_copulas = (_COPULA_VERBS - {"be"}) if pred_ends_with_to else _COPULA_VERBS
                if (
                    raw_subj.strip().lower() not in _DETERMINER_TOKENS
                    and not any(
                        tok in _COPULA_VERBS or tok in _AUX_MODAL_TOKENS
                        for tok in subj_tokens_low
                    )
                    and not (
                        subj_tokens_low
                        and subj_tokens_low[0] in _DETERMINER_TOKENS
                        and any(tok in {"or", "but"} for tok in subj_tokens_low)
                    )
                    and pred_first not in _OPEN_DOMAIN_STOP_SUBJECTS
                    and pred_first not in _COPULA_VERBS
                    and pred_first not in _DETERMINER_TOKENS
                    and pred_first not in _NON_VERB_PRED_TOKENS
                    and obj_first not in blocked_obj_copulas
                    and raw_obj
                ):
                    subj = _normalize_open_subject(raw_subj, speaker_role)
                    pred = _normalize_open_predicate(raw_pred)
                    pred_tokens = raw_pred.lower().split()
                    is_infinitive_be = pred_ends_with_to and obj_first == "be" and raw_obj.lower().startswith("be ")
                    taut_obj = raw_obj[3:] if is_infinitive_be else raw_obj
                    if (pred in _AUX_COPULA_PREDS or pred_tokens[-1] in {"be", "been"} or is_infinitive_be) and _is_trivial_copular_tautology(
                        subj, pred, taut_obj, raw_subj=raw_subj
                    ):
                        copular_rejected = True
                    else:
                        matched_svo = (subj, pred, raw_obj)

        # Pattern 3: Simple copular statement ("X is Y")
        if matched_svo is None and not copular_rejected:
            _det_cop_subj = (
                rf"(?:My|Our|The|A|An|my|our|the|a|an)\s+{_CLAUSE_SUBJ_START_BLOCK}[A-Za-z][A-Za-z0-9_.-]*"
                rf"(?:\s+(?:and\s+)?{_CLAUSE_SUBJ_START_BLOCK}[A-Za-z0-9_.-]+){{0,7}}"
            )
            m_cop = re.match(
                rf"^(?P<subj>{_det_cop_subj}|{_prop_subj})\s+"
                r"(?P<pred>is|are|was|were|isn't|aren't|wasn't|weren't)\s+"
                r"(?P<obj>[A-Za-z0-9$][^\n!?]{0,120})$",
                cleaned,
            )
            if m_cop:
                raw_cop_subj = m_cop.group("subj").strip()
                cop_subj_tokens = [tok.lower() for tok in raw_cop_subj.split()]
                subj = _normalize_open_subject(raw_cop_subj, speaker_role)
                raw_cop_pred = m_cop.group("pred").lower()
                pred = _NEG_CONTRACTION_STEMS.get(raw_cop_pred, raw_cop_pred)
                obj = m_cop.group("obj").strip().strip(",.;")
                if raw_cop_pred in _NEG_CONTRACTION_STEMS and obj and not obj.lower().startswith(("not ", "never ")):
                    obj = f"not {obj}"
                if (
                    subj
                    and obj
                    and raw_cop_subj.lower() not in _DETERMINER_TOKENS
                    and subj.lower() not in _OPEN_DOMAIN_STOP_SUBJECTS
                    and not any(
                        tok in _COPULA_VERBS or tok in _AUX_MODAL_TOKENS
                        for tok in cop_subj_tokens
                    )
                    and not (
                        cop_subj_tokens
                        and cop_subj_tokens[0] in _DETERMINER_TOKENS
                        and any(tok in {"or", "but"} for tok in cop_subj_tokens)
                    )
                    and not _is_trivial_copular_tautology(
                        subj, pred, obj, raw_subj=raw_cop_subj
                    )
                ):
                    matched_svo = (subj, pred, obj)

        if matched_svo is not None:
            subj, pred, obj = matched_svo
            obj = _STATE_ADVERB_TAIL.sub("", obj) or obj
            key = (subj, pred, obj)
            if key not in seen:
                seen.add(key)
                a = Assertion(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    branch=branch,
                    subject=subj,
                    predicate=pred,
                    object=obj,
                    scope={"is_hypothetical": True} if is_sent_hypo else {},
                    confidence=0.85,
                    valid_from=base_valid_from,
                    source_evidence_cids=cids,
                    trust_tier=trust_tier,
                    access_policy=policy,
                    status="active",
                    qualifiers=qualifiers,
                )
                assertions.append(a)
                relations.append(
                    Relation(
                        tenant_id=tenant_id,
                        source=subj,
                        predicate=pred,
                        target=obj,
                        branch=branch,
                        confidence=0.85,
                        valid_from=base_valid_from,
                        source_evidence_cids=cids,
                        access_policy=policy,
                    )
                )

                newest_relations = [relations[-1]]
                _apply_historical_state_window(sentence, [a], newest_relations, ref_time)
                _apply_bounded_present_window(sentence, [a], newest_relations, ref_time)
                if not newest_relations:
                    relations.pop()

    return OpenDomainFacts(assertions=assertions, relations=relations)


def extract_episodic_facts(
    text: str | Any,
    *,
    tenant_id: str = "default",
    user_id: str | None = None,
    branch: str = "main",
    evidence_ids: Sequence[str] | None = None,
    source_evidence_cids: Sequence[str] | None = None,
    evidence_cids: Sequence[str] | None = None,
    trust_tier: int = int(TrustTier.DIRECT_USER),
    access_policy: dict[str, Any] | None = None,
    created_at: datetime | None = None,
    valid_from: datetime | None = None,
    evaluated_at: datetime | None = None,
    speaker_role: str = "user",
    reference_time: datetime | None = None,
) -> ExtractedFacts:
    """Extract deterministic assertions and relations across the 4 fact families + open-domain SVO.

    Fact Families:
    1. Residence: "I moved to Halden", "I live in Brookvale", "My apartment is in Eastgate"
       -> Assertion(subject="user", predicate="residence", object=loc) & Relation(source="user", predicate="lives_in", target=loc)
    2. Family/Pets: "My daughter Mira", "My dog Pepper is a Beagle"
       -> Assertion(subject="user", predicate="has_family"/"has_pet", object=name) & Relation(...)
    3. Expenses/Counts: "I spent $70 on garden tools", "I bought 3 stools"
       -> Assertion(subject="user", predicate="expense", object="$70 on garden tools") & Relation(...)
    4. Milestones: "In 2021, I graduated from Northfield College", "In 2019, I started working at Acme"
       -> Assertion(subject="user", predicate="education"/"milestone", object=institution, valid_from=...) & Relation(...)
    5. Open-Domain SVO: "I am allergic to shellfish", "We deployed the payment service on Kubernetes", etc.
    """
    if not isinstance(text, str) and hasattr(text, "content"):
        ev_obj = text
        text = str(getattr(ev_obj, "content", "") or "")
        if tenant_id == "default" and getattr(ev_obj, "tenant_id", None):
            tenant_id = str(ev_obj.tenant_id)
        if not (source_evidence_cids or evidence_ids or evidence_cids) and getattr(
            ev_obj, "cid", None
        ):
            source_evidence_cids = [str(ev_obj.cid)]
        if created_at is None and getattr(ev_obj, "created_at", None):
            created_at = ev_obj.created_at
        if valid_from is None and getattr(ev_obj, "valid_from", None):
            valid_from = ev_obj.valid_from
        if access_policy is None and getattr(ev_obj, "access_policy", None):
            access_policy = dict(ev_obj.access_policy)
        if speaker_role == "user" and getattr(ev_obj, "actor", None):
            actor_str = str(ev_obj.actor).lower()
            if actor_str in {"agent", "assistant", "bot", "ai", "model"}:
                speaker_role = "assistant"
        meta = getattr(ev_obj, "metadata", None)
        if isinstance(meta, dict) and meta.get("speaker_role"):
            speaker_role = str(meta["speaker_role"])

    cids = list(source_evidence_cids or evidence_ids or evidence_cids or [])
    base_valid_from = valid_from or evaluated_at or created_at or utc_now()
    ref_time = reference_time or evaluated_at or created_at or valid_from or utc_now()
    policy = dict(access_policy or {})

    assertions: list[Assertion] = []
    relations: list[Relation] = []

    seen_assertions: set[tuple[str, str, str]] = set()
    seen_relations: set[tuple[str, str, str]] = set()
    current_sentence_qualifiers: dict[str, Any] = {
        "epistemic_class": classify_epistemic_fact(text, speaker_role=speaker_role),
        "speaker_role": speaker_role,
    }

    def add_assertion(
        subject: str,
        predicate: str,
        obj: str,
        *,
        vf: datetime | None = None,
        scope: dict[str, Any] | None = None,
        confidence: float = 0.9,
        qualifiers: dict[str, Any] | None = None,
    ) -> None:
        key = (subject, predicate, obj)
        if key in seen_assertions:
            return
        seen_assertions.add(key)
        q = dict(current_sentence_qualifiers)
        if qualifiers:
            q.update(qualifiers)
        scope_copy = dict(scope or {})
        if q.get("is_hypothetical"):
            scope_copy["is_hypothetical"] = True
        # shortcut: only a date window still open at statement time falls back to the statement time; a closed
        # window that contains the older statement still loses, upgrade in the engine upsert if that shows up.
        if vf is not None and occ_start is not None and occ_end is not None and occ_start <= vf <= parse_dt(ref_time) <= occ_end:
            vf = None
        a = Assertion(
            tenant_id=tenant_id,
            user_id=user_id,
            branch=branch,
            subject=subject,
            predicate=predicate,
            object=obj,
            scope=scope_copy,
            confidence=confidence,
            valid_from=vf or base_valid_from,
            source_evidence_cids=cids,
            trust_tier=trust_tier,
            access_policy=policy,
            status="active",
            qualifiers=q,
        )
        assertions.append(a)

    def add_relation(
        source: str,
        predicate: str,
        target: str,
        *,
        vf: datetime | None = None,
        confidence: float = 0.9,
    ) -> None:
        key = (source, predicate, target)
        if key in seen_relations:
            return
        seen_relations.add(key)
        if vf is not None and occ_start is not None and occ_end is not None and occ_start <= vf <= parse_dt(ref_time) <= occ_end:
            vf = None  # same open-window rule as add_assertion
        r = Relation(
            tenant_id=tenant_id,
            source=source,
            predicate=predicate,
            target=target,
            branch=branch,
            confidence=confidence,
            valid_from=vf or base_valid_from,
            source_evidence_cids=cids,
            access_policy=policy,
        )
        relations.append(r)

    # Split text into sentence/clause candidates while preserving context
    sentences = split_episodic_clauses(text)
    if not sentences:
        sentences = [text.strip()]

    for sentence in sentences:
        s_clean = sentence.strip()
        if not s_clean:
            continue

        sentence_speaker_role = (speaker_role or "user").strip().lower()
        m_prefix = re.match(
            r"(?i)^(assistant|agent|bot|ai|model|user|human|observer|observation|sensor|monitor)\s*:\s*(.*)$",
            s_clean,
        )
        if m_prefix:
            prefix_role = m_prefix.group(1).lower()
            s_clean = m_prefix.group(2).strip()
            if prefix_role in {"assistant", "agent", "bot", "ai", "model"}:
                sentence_speaker_role = "assistant"
            elif prefix_role in {"user", "human"}:
                sentence_speaker_role = "user"
            elif prefix_role in {"observer", "observation", "sensor", "monitor"}:
                sentence_speaker_role = "observation"

        is_assistant = sentence_speaker_role in {
            "assistant",
            "agent",
            "bot",
            "ai",
            "model",
        }
        effective_subject = "assistant" if is_assistant else "user"

        # Hypothetical check: assistant hypothetical statements must NEVER be extracted as facts
        is_hypo = bool(_HYPOTHETICAL_PATTERN.search(s_clean))
        if is_assistant and is_hypo:
            continue

        # Check explicit date and relative/prose occurrence interval in this sentence
        sentence_date = parse_explicit_date(s_clean)
        # Kinship/pet facts start at the sentence date only when the clause states their onset (birth/adoption) and it is not in the future.
        identity_vf = sentence_date if (sentence_date is not None and sentence_date <= base_valid_from and re.search(
            r"(?i)\b(?:was|were)\s+born\b|\badopt(?:ed|ion)\b", s_clean)) else None
        occ_start, occ_end, precision = parse_relative_or_prose_date(
            s_clean, reference_time=ref_time
        )
        effective_class = (
            "agent_experience"
            if is_assistant
            else classify_epistemic_fact(s_clean, speaker_role=sentence_speaker_role)
        )
        current_sentence_qualifiers = {
            "epistemic_class": effective_class,
            "speaker_role": sentence_speaker_role,
        }
        if is_hypo:
            current_sentence_qualifiers["is_hypothetical"] = True
        if occ_start is not None and occ_end is not None and precision != "none":
            current_sentence_qualifiers["occurrence_start"] = IsoDateTime(occ_start)
            current_sentence_qualifiers["occurrence_end"] = IsoDateTime(occ_end)
            current_sentence_qualifiers["temporal_precision"] = precision
        before_count = len(assertions)
        before_relation_count = len(relations)

        # ----------------------------------------------------------------------
        # 1. Residence & Location
        # ----------------------------------------------------------------------
        # Moves: "I moved to Halden in 2024", "In 2024, I moved to Halden", "I moved from Brookvale to Halden"
        m_move = re.search(
            r"(?i)(?:(?:in|on)\s+([A-Za-z0-9, ]+?),?\s+)?(?:I|we)\s+moved\s+(?:from\s+[A-Za-z0-9\s'.-]+?\s+to\s+|to\s+)([A-Z][A-Za-z0-9\s'.-]+?)(?:\s+(?:in|on)\s+([A-Za-z0-9, ]+?))?(?:[.,;]|\s+with|\s+and|\s*$)",
            s_clean,
        )
        if m_move:
            loc = _clean_location(_strip_temporal_affixes(m_move.group(2)))
            dt = (
                parse_explicit_date(m_move.group(1))
                or parse_explicit_date(m_move.group(3))
                or sentence_date
            )
            if (
                loc
                and len(loc) > 1
                and not loc.lower().startswith(("a ", "an ", "the ", "my "))
            ):
                add_assertion(effective_subject, "residence", loc, vf=dt, scope={})
                add_relation(effective_subject, "lives_in", loc, vf=dt)
                add_relation(effective_subject, "residence", loc, vf=dt)

        m_negative_residence = re.search(
            r"(?i)\b(?:I|we)\s+(?:(?:do|did)\s+not|no\s+longer|never)\s+"
            r"(?:live|reside)\s+in\s+([^.!?;]+)", s_clean,
        )
        if m_negative_residence:
            loc = _clean_location(_strip_temporal_affixes(m_negative_residence.group(1)))
            if loc:
                add_assertion(effective_subject, "not_residence", loc)
                add_relation(effective_subject, "not_residence", loc)

        # Current residence: "I live in Brookvale", "I currently live in Brookvale", "I reside in Brookvale"
        m_live = re.search(
            r"(?i)(?:(?:in|since)\s+([A-Za-z0-9, ]+?),?\s+)?(?:I|we)\s+(?:currently\s+|used\s+to\s+)?(?:live|reside|lived|resided)\s+in\s+([A-Z][A-Za-z0-9\s'.-]+?)(?:\s+(?:in|since)\s+([A-Za-z0-9, ]+?))?(?:[.,;]|\s+with|\s+and|\s*$)",
            s_clean,
        )
        if m_live:
            loc = _clean_location(_strip_temporal_affixes(m_live.group(2)))
            dt = (
                parse_explicit_date(m_live.group(1))
                or parse_explicit_date(m_live.group(3))
                or sentence_date
            )
            if (
                loc
                and len(loc) > 1
                and not loc.lower().startswith(("a ", "an ", "the ", "my "))
            ):
                add_assertion(effective_subject, "residence", loc, vf=dt, scope={})
                add_relation(effective_subject, "lives_in", loc, vf=dt)
                add_relation(effective_subject, "residence", loc, vf=dt)

        # "I am living in Eastgate", "I'm currently living in Eastgate"
        m_living = re.search(
            r"(?i)(?:I\s+am|I'm)\s+(?:currently\s+)?living\s+in\s+([A-Z][A-Za-z0-9\s'.-]+?)(?:\s+(?:in|since)\s+([A-Za-z0-9, ]+?))?(?:[.,;]|\s+with|\s+and|\s*$)",
            s_clean,
        )
        if m_living:
            loc = _clean_location(_strip_temporal_affixes(m_living.group(1)))
            dt = parse_explicit_date(m_living.group(2)) or sentence_date
            if (
                loc
                and len(loc) > 1
                and not loc.lower().startswith(("a ", "an ", "the ", "my "))
            ):
                add_assertion(effective_subject, "residence", loc, vf=dt, scope={})
                add_relation(effective_subject, "lives_in", loc, vf=dt)
                add_relation(effective_subject, "residence", loc, vf=dt)

        # "My apartment is in Eastgate", "My flat is in Eastgate", "My house in Halden"
        m_apt = re.search(
            r"(?i)my\s+(?:current\s+)?(?:apartment|house|home|condo|place)\s+(?:is\s+)?in\s+([A-Z][A-Za-z0-9\s'.-]+?)(?:[.,;]|\s+with|\s+and|\s*$)",
            s_clean,
        )
        if m_apt:
            loc = _clean_location(m_apt.group(1))
            if (
                loc
                and len(loc) > 1
                and not loc.lower().startswith(("a ", "an ", "the ", "my "))
            ):
                add_assertion(
                    effective_subject, "residence", loc, vf=sentence_date, scope={}
                )
                add_relation(effective_subject, "lives_in", loc, vf=sentence_date)
                add_relation(effective_subject, "residence", loc, vf=sentence_date)

        # "I bought a house in Halden", "I bought an apartment in Brookvale"
        m_bought_home = re.search(
            r"(?i)(?:I|we)\s+bought\s+(?:an?\s+)?(?:apartment|house|home|condo)\s+in\s+([A-Z][A-Za-z0-9\s'.-]+?)(?:[.,;]|\s+with|\s+and|\s*$)",
            s_clean,
        )
        if m_bought_home:
            loc = _clean_location(m_bought_home.group(1))
            if (
                loc
                and len(loc) > 1
                and not loc.lower().startswith(("a ", "an ", "the ", "my "))
            ):
                add_assertion(
                    effective_subject, "residence", loc, vf=sentence_date, scope={}
                )
                add_relation(effective_subject, "lives_in", loc, vf=sentence_date)
                add_relation(effective_subject, "residence", loc, vf=sentence_date)

        # ----------------------------------------------------------------------
        # 2. Family & Pets
        # ----------------------------------------------------------------------
        # Family: "My daughter Mira", "My son Lucas", "My wife Ines", "My husband Arlo"
        for m_fam in re.finditer(
            rf"(?i:\bmy\s+({_KIN_ROLES}))\s+([A-Z][a-z]+)\b",
            s_clean,
        ):
            role = m_fam.group(1).lower()
            name = m_fam.group(2)
            add_assertion(
                effective_subject,
                "has_family",
                name,
                vf=identity_vf,
                scope={"relation": role},
            )
            add_relation(effective_subject, "has_family", name, vf=identity_vf)
            add_relation(effective_subject, f"has_{role}", name, vf=identity_vf)

        # Family named: "I have a daughter named Mira", "I have a son named Lucas"
        for m_fam_named in re.finditer(
            r"(?i)(?:I\s+have|I've\s+got)\s+a\s+(daughter|son|wife|husband|brother|sister)\s+(?:named|called)\s+([A-Z][a-z]+)\b",
            s_clean,
        ):
            role = m_fam_named.group(1).lower()
            name = m_fam_named.group(2)
            add_assertion(
                effective_subject,
                "has_family",
                name,
                vf=identity_vf,
                scope={"relation": role},
            )
            add_relation(effective_subject, "has_family", name, vf=identity_vf)
            add_relation(effective_subject, f"has_{role}", name, vf=identity_vf)

        # Pets: "My dog Pepper", "My cat Miso", "My pet dog Pepper", "My pet rabbit Coco"
        for m_pet in re.finditer(
            rf"(?i:\bmy\s+(?:pet\s+)?({_PET_SPECIES}))\s+([A-Z][a-z]+)\b",
            s_clean,
        ):
            species = m_pet.group(1).lower()
            name = m_pet.group(2)
            add_assertion(
                effective_subject,
                "has_pet",
                name,
                vf=identity_vf,
                scope={"species": species},
            )
            add_relation(effective_subject, "has_pet", name, vf=identity_vf)
            add_relation(effective_subject, f"has_{species}", name, vf=identity_vf)
            add_relation(name, "is_a", species, vf=identity_vf)

        # Pets named: "I have a dog named Pepper", "I have a pet cat named Miso"
        for m_pet_named in re.finditer(
            r"(?i)(?:I\s+have|I've\s+got)\s+an?\s+(?:pet\s+)?(dog|cat|hamster|rabbit|parrot)\s+(?:named|called)\s+([A-Z][a-z]+)\b",
            s_clean,
        ):
            species = m_pet_named.group(1).lower()
            name = m_pet_named.group(2)
            add_assertion(
                effective_subject,
                "has_pet",
                name,
                vf=identity_vf,
                scope={"species": species},
            )
            add_relation(effective_subject, "has_pet", name, vf=identity_vf)
            add_relation(effective_subject, f"has_{species}", name, vf=identity_vf)
            add_relation(name, "is_a", species, vf=identity_vf)

        # Pet breed / attribute: "My dog Pepper is a Beagle", "Pepper is a Beagle"
        m_breed = re.search(
            r"(?i)\b([A-Z][a-z]+)\s+is\s+an?\s+([A-Z][A-Za-z\s]+?)(?:[.,;]|\s*)$",
            s_clean,
        )
        if m_breed:
            pet_name = m_breed.group(1)
            breed_str = m_breed.group(2).strip().strip(",.;")
            # If pet_name is already known or context suggests pet
            if any(
                a.predicate == "has_pet" and a.object == pet_name for a in assertions
            ):
                add_assertion(pet_name, "breed", breed_str)
                add_relation(pet_name, "breed", breed_str)

        # ----------------------------------------------------------------------
        # 3. Expenses & Counts
        # ----------------------------------------------------------------------
        # Expenses: "I spent $450 on bike repairs", "I spent 120 dollars on groceries"
        m_spent = re.search(
            r"(?i)(?:(?:I|we)\s+spent|\$)\s*(\$?\d+(?:,\d+)*(?:\.\d+)?)\s*(?:dollars?)?\s+(?:on|for)\s+([a-zA-Z0-9\s'-]+?)(?:[.,;]|\s+in\s+\d{4}|\s*$)",
            s_clean,
        )
        if m_spent:
            amt_raw = m_spent.group(1).replace("$", "").replace(",", "")
            item_raw = m_spent.group(2).strip().strip(",.;")
            try:
                amt_float = float(amt_raw)
                obj_str = f"${int(amt_float) if amt_float.is_integer() else amt_float} on {item_raw}"
                add_assertion(
                    effective_subject,
                    "expense",
                    obj_str,
                    vf=sentence_date,
                    scope={"amount": amt_float, "item": item_raw},
                )
                add_relation(effective_subject, "expense", item_raw, vf=sentence_date)
                add_relation(effective_subject, "spent_on", item_raw, vf=sentence_date)
            except ValueError:
                pass

        # "I paid $80 for dinner"
        m_paid = re.search(
            r"(?i)(?:I|we)\s+paid\s+\$?(\d+(?:,\d+)*(?:\.\d+)?)\s*(?:dollars?)?\s+(?:for|on)\s+([a-zA-Z0-9\s'-]+?)(?:[.,;]|\s*$)",
            s_clean,
        )
        if m_paid:
            amt_raw = m_paid.group(1).replace(",", "")
            item_raw = m_paid.group(2).strip().strip(",.;")
            try:
                amt_float = float(amt_raw)
                obj_str = f"${int(amt_float) if amt_float.is_integer() else amt_float} on {item_raw}"
                add_assertion(
                    effective_subject,
                    "expense",
                    obj_str,
                    vf=sentence_date,
                    scope={"amount": amt_float, "item": item_raw},
                )
                add_relation(effective_subject, "expense", item_raw, vf=sentence_date)
            except ValueError:
                pass

        # Counts: "I bought 3 lamps", "I have 5 bicycles", "I own two cars"
        for m_count in re.finditer(
            r"(?i)\b(?:I|we)\s+(?:bought|purchased|have|own|got)\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+([a-zA-Z0-9'-]+(?:\s+(?!and\b|or\b|with\b|in\s+\d{4}\b)[a-zA-Z0-9'-]+)*)",
            s_clean,
        ):
            num_raw = m_count.group(1).lower()
            item_raw = m_count.group(2).strip().strip(",.;")
            count_val = (
                int(num_raw) if num_raw.isdigit() else WORD_TO_NUM.get(num_raw, 1)
            )
            # Avoid matching family or pets as generic counts (e.g. "I have a daughter" or "I have 2 dogs")
            if not any(
                w in item_raw.lower()
                for w in (
                    "dog",
                    "cat",
                    "daughter",
                    "son",
                    "sister",
                    "brother",
                    "wife",
                    "husband",
                    "pet",
                )
            ):
                obj_str = f"{count_val} {item_raw}"
                add_assertion(
                    effective_subject,
                    "count",
                    obj_str,
                    vf=sentence_date,
                    scope={"count": count_val, "item": item_raw},
                )
                add_relation(effective_subject, "owns", item_raw, vf=sentence_date)

        # ----------------------------------------------------------------------
        # 4. Dated Milestones
        # ----------------------------------------------------------------------
        # Education: "In 2021, I graduated from Northfield College", "I graduated from MIT in 2018"
        m_grad = re.search(
            r"(?i)(?:(?:in|on)\s+([A-Za-z0-9, ]+?),?\s+)?(?:I|we)\s+graduated\s+from\s+([A-Z][A-Za-z0-9\s'.-]+?)(?:\s+(?:in|on)\s+([A-Za-z0-9, ]+?))?(?:[.,;]|\s+with|\s+and|\s*$)",
            s_clean,
        )
        if m_grad:
            inst = m_grad.group(2).strip().strip(",.;")
            inst = re.sub(
                r"(?i)\s+(?:in\s+\d{4}|with\s+.*|and\s+.*)$", "", inst
            ).strip()
            dt = (
                parse_explicit_date(m_grad.group(1))
                or parse_explicit_date(m_grad.group(3))
                or sentence_date
            )
            if inst and len(inst) > 1:
                # Add both education and milestone assertions/relations for high recall
                add_assertion(
                    effective_subject,
                    "education",
                    inst,
                    vf=dt,
                    scope={"milestone": "graduation"},
                )
                add_assertion(
                    effective_subject,
                    "milestone",
                    f"graduated from {inst}",
                    vf=dt,
                    scope={"milestone": "graduation"},
                )
                add_relation(effective_subject, "graduated_from", inst, vf=dt)
                add_relation(effective_subject, "education", inst, vf=dt)

        # Degrees: "I received my degree from Northfield College in 2020", "I got my PhD from Lakeside University in 2017"
        m_degree = re.search(
            r"(?i)(?:(?:in|on)\s+([A-Za-z0-9, ]+?),?\s+)?(?:I|we)\s+(?:received|earned|got|completed)\s+(?:my|a|an)\s+(?:degree|bachelor'?s?|master'?s?|phd|doctorate)\s+from\s+([A-Z][A-Za-z0-9\s'.-]+?)(?:\s+(?:in|on)\s+([A-Za-z0-9, ]+?))?(?:[.,;]|\s*$)",
            s_clean,
        )
        if m_degree:
            inst = m_degree.group(2).strip().strip(",.;")
            inst = re.sub(
                r"(?i)\s+(?:in\s+\d{4}|with\s+.*|and\s+.*)$", "", inst
            ).strip()
            dt = (
                parse_explicit_date(m_degree.group(1))
                or parse_explicit_date(m_degree.group(3))
                or sentence_date
            )
            if inst and len(inst) > 1:
                add_assertion(
                    effective_subject,
                    "education",
                    inst,
                    vf=dt,
                    scope={"milestone": "degree"},
                )
                add_assertion(
                    effective_subject,
                    "milestone",
                    f"degree from {inst}",
                    vf=dt,
                    scope={"milestone": "degree"},
                )
                add_relation(effective_subject, "graduated_from", inst, vf=dt)
                add_relation(effective_subject, "education", inst, vf=dt)

        # Career milestones: "In 2019, I started working at Acme", "In 2022, I joined Globex"
        m_career = re.search(
            r"(?i)(?:(?:in|on)\s+([A-Za-z0-9, ]+?),?\s+)?(?:I|we)\s+(?:started\s+(?:working\s+at|at|my\s+job\s+at)|joined)\s+([A-Z][A-Za-z0-9\s'.-]+?)(?:\s+(?:in|on)\s+([A-Za-z0-9, ]+?))?(?:[.,;]|\s*$)",
            s_clean,
        )
        if m_career:
            company = m_career.group(2).strip().strip(",.;")
            company = re.sub(
                r"(?i)\s+(?:in\s+\d{4}|as\s+.*|with\s+.*|and\s+.*)$", "", company
            ).strip()
            dt = (
                parse_explicit_date(m_career.group(1))
                or parse_explicit_date(m_career.group(3))
                or sentence_date
            )
            if company and len(company) > 1:
                add_assertion(
                    effective_subject,
                    "milestone",
                    f"started working at {company}",
                    vf=dt,
                    scope={"milestone": "employment"},
                )
                add_relation(effective_subject, "works_at", company, vf=dt)
                add_relation(effective_subject, "employed_by", company, vf=dt)

        # Marriage: "In 2015, I got married", "On October 12, 2015, I got married to Ines"
        m_married = re.search(
            r"(?i)(?:(?:in|on)\s+([A-Za-z0-9, ]+?),?\s+)?(?:I|we)\s+got\s+married(?:\s+to\s+([A-Z][a-z]+))?(?:\s+(?:in|on)\s+([A-Za-z0-9, ]+?))?(?:[.,;]|\s*$)",
            s_clean,
        )
        if m_married:
            dt = (
                parse_explicit_date(m_married.group(1))
                or parse_explicit_date(m_married.group(3))
                or sentence_date
            )
            spouse = m_married.group(2)
            obj_str = f"got married to {spouse}" if spouse else "got married"
            add_assertion(
                effective_subject,
                "milestone",
                obj_str,
                vf=dt,
                scope={"milestone": "marriage"},
            )
            if spouse:
                add_assertion(
                    effective_subject,
                    "has_family",
                    spouse,
                    vf=dt,
                    scope={"relation": "spouse"},
                )
                add_relation(effective_subject, "married_to", spouse, vf=dt)
                add_relation(effective_subject, "has_family", spouse, vf=dt)

        # ----------------------------------------------------------------------
        # 5. Open-Domain Conversational SVO Induction (when no core family matched)
        # ----------------------------------------------------------------------
        if len(assertions) == before_count and not (is_assistant and is_hypo):
            clean_for_open, open_hypo = strip_hypothetical_prefix(s_clean)
            effective_is_hypo = is_hypo or open_hypo
            open_facts = extract_open_domain_facts(
                clean_for_open,
                tenant_id=tenant_id,
                user_id=user_id,
                branch=branch,
                source_evidence_cids=cids,
                trust_tier=trust_tier,
                access_policy=policy,
                created_at=created_at,
                valid_from=valid_from,
                evaluated_at=evaluated_at,
                speaker_role=sentence_speaker_role,
                reference_time=ref_time,
                is_hypothetical=effective_is_hypo,
            )
            for oa in open_facts.assertions:
                if effective_is_hypo:
                    oa.qualifiers["is_hypothetical"] = True
                    oa.scope["is_hypothetical"] = True
                key = (oa.subject, oa.predicate, oa.object)
                if key not in seen_assertions:
                    seen_assertions.add(key)
                    assertions.append(oa)
            for orel in open_facts.relations:
                rkey = (orel.source, orel.predicate, orel.target)
                if rkey not in seen_relations:
                    seen_relations.add(rkey)
                    relations.append(orel)

        new_assertions = assertions[before_count:]
        new_relations = relations[before_relation_count:]
        _apply_historical_state_window(s_clean, new_assertions, new_relations, ref_time)
        _apply_bounded_present_window(s_clean, new_assertions, new_relations, ref_time)
        relations[before_relation_count:] = new_relations

    return ExtractedFacts(assertions=assertions, relations=relations)

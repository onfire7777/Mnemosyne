"""Cardinality and explicit replacement shared by assertion writers."""

from collections.abc import Collection, Iterable, Mapping
from functools import lru_cache
import re
from typing import Any
import unicodedata


# These describe members or events rather than a single current attribute.
# Other predicates retain the existing exclusive-attribute revision contract.
ADDITIVE_PREDICATES = frozenset({
    "is_a", "has_pet", "has_family", "has_child", "has_sibling", "education",
    "milestone", "expense", "likes", "dislikes", "prefers", "owns",
    "has_hobby", "has_interest", "speaks", "speaks_language", "knows",
    "allergic_to", "has_allergy", "like", "dislike", "prefer", "own",
    "speak", "know", "use", "uses",
    "has_project", "has_server", "has_repository", "has_service", "has_app",
    "has_application", "depends_on", "hosts", "supports", "requires",
    "plan_to", "intend_to", "committed_to", "promised_to", "decided_to",
    "believes", "conclusion",
    # "run" depends on its subject: see _PERSON_ADDITIVE_PREDICATES.
    "love", "hate", "avoid", "maintain", "follow", "study", "build",
    "deploy", "host", "store", "require", "depend_on", "always_use",
    "prefers_tool", "uses_stack", "owns_repo", "project_goal", "workflow_rule",
    "decision", "constraint",
    # One can have many of these; a new one is not a replacement of the last.
    "has_friend", "has_colleague", "has_coworker", "has_neighbor", "has_neighbour", "has_roommate",
})


# A person runs many things at once (a blog and a podcast); a host or service runs one
# (Atlas runs Fedora replaces Atlas runs Debian). Additive only for a person subject.
_PERSON_ADDITIVE_PREDICATES = frozenset({"run"})
_FIRST_PERSON_SUBJECTS = frozenset({"user", "i", "me", "myself", "we", "us"})


# Predicate spellings are retained on the assertion; this key is only for
# semantic comparison. Negation belongs to a value, not an entire member set.
_PREDICATE_ALIASES = {
    "likes": "like", "prefers": "prefer", "owns": "own", "uses": "use",
    "speaks": "speak", "knows": "know", "live_in": "residence",
    "lives_in": "residence", "reside_in": "residence", "resides_in": "residence",
    "works_at": "work_at", "employed_by": "work_at", "works_for": "work_for",
    "has_allergy": "allergic_to",
    "loves": "love", "hates": "hate", "avoids": "avoid", "maintains": "maintain",
    "follows": "follow", "runs": "run", "studies": "study", "studied": "study",
    "builds": "build", "built": "build", "deploys": "deploy", "hosts": "host",
    "stores": "store", "requires": "require", "depends_on": "depend_on",
    "dislikes": "dislike",
}
# Sentiments share the like slot so "I hate X" revises "I love X"; the degree stays part of the value.
_SENTIMENT = {"like": 1, "love": 2, "dislike": -1, "hate": -2}
_NEGATION = re.compile(
    r"^(?:(?:do|does|did|am|is|are|was|were)_)?"
    r"(?:not|never|no_longer)_"
)


@lru_cache(maxsize=8192)
def assertion_predicate_key(predicate: str) -> tuple[str, bool]:
    """Return the semantic attribute and explicit negative polarity."""
    normalized = re.sub(r"\s+", "_", predicate.strip().casefold())
    negative = bool(_NEGATION.match(normalized))
    normalized = _NEGATION.sub("", normalized)
    key = _PREDICATE_ALIASES.get(normalized, normalized)
    return ("like" if key in _SENTIMENT else key), negative


def predicate_group_spellings(predicate: str, spellings: Iterable[str]) -> list[str]:
    """The stored ``spellings`` in ``predicate``'s peer group ('hosts', 'host', 'does_not_host')."""
    group = assertion_predicate_key(predicate)[0]
    return [item for item in dict.fromkeys(spellings)
            if item == predicate or assertion_predicate_key(item)[0] == group]


def indexed_predicate_spellings(predicate: str, variants: Iterable[str]) -> list[str]:
    """Probe normalized spellings and aliases directly. Only unusual spellings need a scan."""
    group = assertion_predicate_key(predicate)[0]
    return predicate_group_spellings(predicate, (group, *_PREDICATE_ALIASES, *_SENTIMENT, *variants))


def sentiment_degree(predicate: str) -> int | None:
    """Signed strength of a sentiment predicate (love 2 ... hate -2), ignoring negation; None otherwise."""
    key = _NEGATION.sub("", re.sub(r"\s+", "_", predicate.strip().casefold()))
    return _SENTIMENT.get(_PREDICATE_ALIASES.get(key, key))


def assertion_value_key(predicate: str) -> tuple[str, bool, int | None]:
    """Predicate part of value identity: slot, explicit negation and sentiment degree."""
    return (*assertion_predicate_key(predicate), sentiment_degree(predicate))


def subject_is_person(subject: Any, *calibrations: Any) -> bool:
    """The first-person user, or an entity formation typed as a person (``subject_kind``)."""
    return str(subject or "").strip().casefold() in _FIRST_PERSON_SUBJECTS or any(
        isinstance(item, Mapping) and item.get("subject_kind") == "person" for item in calibrations)


def assertion_is_additive(predicate: str, subject: Any = None, *calibrations: Any) -> bool:
    """Whether values accumulate; without a subject, subject-dependent predicates stay exclusive."""
    normalized, negative = assertion_predicate_key(predicate)
    return negative or normalized in ADDITIVE_PREDICATES or (
        normalized in _PERSON_ADDITIVE_PREDICATES and subject_is_person(subject, *calibrations))


def _field(item: Any, name: str, default: Any = None) -> Any:
    return item.get(name, default) if isinstance(item, Mapping) else getattr(item, name, default)


def tenant_fact_holds(item: Any, predicate: str, obj: str | None = None) -> bool:
    """A current unowned, unscoped fact; with ``obj``, one a ``predicate obj`` value would join or revise.

    An exclusive value revises any peer. An additive one only joins the same value or
    retracts what it contradicts (a negation, an opposite sentiment, a swapped preference).
    """
    if not (_field(item, "user_id") is None and not _field(item, "scope")
            and _field(item, "status") in {"active", "contested"}):
        return False
    if obj is None or not assertion_is_additive(predicate, _field(item, "subject"), _field(item, "calibration")):
        return True
    candidate = {"subject": _field(item, "subject"), "predicate": predicate, "object": obj,
                 "valid_from": None, "valid_to": None, "calibration": None}
    return assertions_same_value(item, candidate) or assertions_conflict(item, candidate)


def assertions_share_interval(left: Any, right: Any) -> bool:
    from mnemosyne.models import parse_dt

    for first, second in ((left, right), (right, left)):
        end = parse_dt(_field(first, "valid_to"))
        start = parse_dt(_field(second, "valid_from"))
        if end is not None and start is not None and end <= start:
            return False
    return True


def assertion_object_key(value: Any) -> str:
    """Value identity across spelling noise: NFKC, whitespace, trailing punctuation, case."""
    return " ".join(unicodedata.normalize("NFKC", str(value)).split()).rstrip(".,;:!? ").casefold()


def assertions_same_value(left: Any, right: Any) -> bool:
    return (
        assertion_value_key(_field(left, "predicate"))
        == assertion_value_key(_field(right, "predicate"))
        and assertion_object_key(_field(left, "object")) == assertion_object_key(_field(right, "object"))
        and assertions_share_interval(left, right)
    )


_PREF_CMP = re.compile(r"^(.+?)\s+(?:over|to|instead of|rather than)\s+(.+)$")
_PREF_CTX = re.compile(r"\s+(?=(?:for|in|on|at|when|while|during|with)\s)")


def _preference_choices_conflict(left: str, right: str) -> bool:
    """Two preferences name different choices for one context."""
    ma, mb = _PREF_CMP.match(left), _PREF_CMP.match(right)
    if ma or mb:  # comparatives conflict only as an exact swap
        return bool(ma and mb and ma.group(1) == mb.group(2) and ma.group(2) == mb.group(1))
    ha, *ta = _PREF_CTX.split(left, 1)
    hb, *tb = _PREF_CTX.split(right, 1)
    if ta != tb:  # different context: both stay current
        return False
    wa, wb = ha.split(), hb.split()
    if len(wa) != len(wb) or (len(wa) < 2 and not ta):
        return False
    # one differing modifier on the same head noun, or a one-word choice within an identical context
    return sum(x != y for x, y in zip(wa, wb)) == 1 and (len(wa) == 1 or wa[-1] == wb[-1])


def _sentiments_conflict(left: Any, right: Any, left_object: str, right_object: str) -> bool:
    """Opposite feelings about one value conflict; a negation retires what it denies and anything stronger."""
    _, left_negative, left_degree = assertion_value_key(_field(left, "predicate"))
    _, right_negative, right_degree = assertion_value_key(_field(right, "predicate"))
    if left_negative == right_negative:
        return not left_negative and left_degree * right_degree < 0 and left_object == right_object
    stated, positive, denied, negative = (
        (right_degree, right_object, left_degree, left_object) if left_negative
        else (left_degree, left_object, right_degree, right_object)
    )
    # "don't like coffee" retires "love coffee" and "like coffee with milk"; "don't love" leaves "like".
    return (stated * denied > 0 and abs(stated) >= abs(denied)
            and (positive == negative or positive.startswith(negative + " ")))


def assertions_conflict(left: Any, right: Any) -> bool:
    """Compare owned/same-scope peers without erasing unrelated values."""
    left_key, left_negative = assertion_predicate_key(_field(left, "predicate"))
    right_key, right_negative = assertion_predicate_key(_field(right, "predicate"))
    if left_key != right_key or not assertions_share_interval(left, right):
        return False
    left_object = assertion_object_key(_field(left, "object"))
    right_object = assertion_object_key(_field(right, "object"))
    same_object = left_object == right_object
    if left_key == "like":
        return _sentiments_conflict(left, right, left_object, right_object)
    if left_negative != right_negative:
        # Directional: "not coffee" retires "coffee with milk", never the reverse.
        positive, negative = (right_object, left_object) if left_negative else (left_object, right_object)
        return positive == negative or positive.startswith(negative + " ")
    if same_object or left_negative:
        return False
    if left_key == "prefer":
        return _preference_choices_conflict(left_object, right_object)
    return not assertion_is_additive(_field(left, "predicate"), _field(left, "subject"),
                                     _field(left, "calibration"), _field(right, "calibration"))


def assertion_replacement_id(
    calibration: Mapping[str, Any], peer_ids: Collection[str],
    *, replayed_calibration: Mapping[str, Any] | None = None,
) -> str | None:
    """Validate an explicit replacement against the caller's owned peer group."""
    target = calibration.get("replaces_assertion_id")
    if target is None:
        return None
    if replayed_calibration is not None and replayed_calibration.get("replaces_assertion_id") == target:
        return None
    if not isinstance(target, str) or not target or target not in peer_ids:
        raise ValueError("replacement target must be an active assertion in the same owner and scope")
    return target

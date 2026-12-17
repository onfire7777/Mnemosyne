"""Engine-neutral storage validation for advisory mental-model records."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from typing import Any


class MentalModelConflict(ValueError):
    """A create-only operation or optimistic version precondition failed."""


_SURROGATE_PAIR = re.compile(r"[\ud800-\udbff][\udc00-\udfff]")


def _plain_string(value: str) -> str:
    if not value.isascii() and _SURROGATE_PAIR.search(value):
        # Preserve the JSON decoder's treatment of escaped UTF-16 pairs.
        return value.encode("utf-16", "surrogatepass").decode("utf-16", "surrogatepass")
    return value


def json_copy(value: Any) -> Any:
    """Validate and detach once without serializing a second copy of the answer."""
    return _copy(value, 0)


def _copy(value: Any, depth: int) -> Any:
    if depth > 64:
        raise ValueError("mental model JSON nesting is too deep")
    cls = type(value)
    if cls is str:
        return _plain_string(value)
    if cls is int and value.bit_length() > 2100:
        str(value)  # Preserve the interpreter's maximum JSON integer digit count.
    if value is None or cls is bool or cls is int:
        return value
    if cls is float:
        if not math.isfinite(value):
            raise ValueError("mental model records must contain finite JSON values")
        return value
    if cls is list:
        return [_copy(child, depth + 1) for child in value]
    if cls is dict and all(type(k) is str for k in value):
        return {_plain_string(k): _copy(v, depth + 1) for k, v in value.items()}
    raise ValueError("mental model records must contain plain JSON values and string keys")


def model_key(tenant_id: str, model_id: str, branch: str) -> tuple[str, str, str]:
    for value in (tenant_id, model_id, branch):
        if type(value) is not str or not value.strip():
            raise ValueError("mental model tenant, model ID and branch must be non-empty strings")
    return tenant_id, branch, model_id


def read_source_changes(db, tenant, branch: str, after: int, current: int | None, *, postgres=False):
    """A gap anywhere in the tenant log requires a rebuild, even across branches."""
    if current is None or not 0 <= current - after <= 4096:
        return [("*", "*", "*")]
    sql = ("SELECT collection, branch, item_id FROM memory_source_changes "
           "WHERE tenant_id = ? AND revision > ? AND revision <= ? ORDER BY revision LIMIT 4097")
    rows = db.execute(sql.replace("?", "%s") if postgres else sql, (tenant, after, current)).fetchall()
    if len(rows) != current - after:
        return [("*", "*", "*")]
    return list(dict.fromkeys(tuple(row) for row in rows if row[1] in (branch, "*")))


def expected_version(value: int | None, *, allow_create: bool = False) -> None:
    if value is None and allow_create:
        return
    if type(value) is not int or value < 1:
        raise ValueError("expected_version must be a positive integer")


def validate_record(tenant_id: str, model_id: str, record: dict[str, Any], branch: str) -> dict[str, Any]:
    model_key(tenant_id, model_id, branch)
    if type(record) is not dict:
        raise ValueError("mental model record must be a JSON object")
    copied = json_copy(record)
    for field, value in (("tenant_id", tenant_id), ("branch", branch), ("model_id", model_id)):
        if copied.get(field) != value:
            raise ValueError(f"mental model {field} does not match storage scope")
    for field in ("owner_id", "name", "question", "created_at", "updated_at", "status"):
        if type(copied.get(field)) is not str or not copied[field].strip():
            raise ValueError(f"mental model {field} must be a non-empty string")
    if type(copied.get("scope")) is not dict or type(copied.get("revisions")) is not list:
        raise ValueError("mental model scope must be an object and revisions must be a list")
    if "answer" not in copied or "corpus_fingerprint" not in copied:
        raise ValueError("mental model record requires answer and corpus_fingerprint")
    if copied["corpus_fingerprint"] is not None and type(copied["corpus_fingerprint"]) is not str:
        raise ValueError("mental model corpus_fingerprint must be a string or null")
    copied.setdefault("source_evidence_cids", [])
    for field in ("source_evidence_cids", "dependent_cids"):
        sources = copied.get(field, [])
        if type(sources) is not list or any(type(cid) is not str or not cid.strip() for cid in sources):
            raise ValueError(f"mental model {field} must be a list of non-empty strings")
    return copied


def prepare_save(
    tenant_id: str, model_id: str, record: dict[str, Any], branch: str,
    current: dict[str, Any] | None, version: int | None,
) -> dict[str, Any]:
    expected_version(version, allow_create=True)
    copied = validate_record(tenant_id, model_id, record, branch)
    copied["version"] = next_version(copied, current, version)
    return copied


def next_version(record: dict, current: dict | None, version: int | None) -> int:
    """Check a validated, detached record against the locked storage row."""
    if current is None and version is None:
        return 1
    if current is None or version is None or current["version"] != version:
        raise MentalModelConflict("mental model version conflict")
    for field in ("owner_id", "created_at"):
        if record[field] != current[field]:
            raise ValueError(f"mental model {field} is immutable")
    return version + 1


def record_affected(record: dict[str, Any], affected_cids: set[str] | None) -> bool:
    """Whether erasing/retiring ``affected_cids`` must invalidate this model (None: all)."""
    if affected_cids is None:
        return True
    cited = cited_cids(record)
    # Legacy or partial rows with a saved answer but no recorded sources: stay conservative.
    return not affected_cids.isdisjoint(cited) or (not cited and record.get("answer") is not None)


def _items(row: dict[str, Any], key: str) -> list:
    # Invalid legacy fields must not interrupt an erasure transaction.
    values = row.get(key)
    return values if isinstance(values, list) else []


def cited_cids(record: dict[str, Any]) -> list[str]:
    """Include inline citations when legacy source indexes are incomplete."""
    ids = [*_items(record, "source_evidence_cids"), *_items(record, "dependent_cids")]
    answer = record.get("answer")
    if isinstance(answer, dict):
        for claim in [answer, *_items(answer, "claims")]:
            if isinstance(claim, dict):
                ids.extend(_items(claim, "evidence_cids"))
                for field in ("spans", "citations"):
                    ids.extend(s.get("cid") for s in _items(claim, field) if isinstance(s, dict))
    return list(dict.fromkeys(cid.strip() for cid in ids if isinstance(cid, str) and cid.strip()))


def discard_answer(record: dict[str, Any]) -> dict[str, Any]:
    """Remove derived tokens and indexes together with the saved prose."""
    clean = {**record, "answer": None, "status": "stale", "corpus_fingerprint": None, "source_evidence_cids": []}
    for field in ("source_revision", "policy_sha256", "dependent_cids", "dependent_entities", "dependent_predicates"):
        clean.pop(field, None)
    return clean


def scrub_erased(record: dict[str, Any], erased: set[str]) -> dict[str, Any]:
    """Replaying erased evidence cannot restore a saved answer."""
    return discard_answer(record) if erased else record


def invalidate_record(record: dict[str, Any]) -> dict[str, Any]:
    copied = json_copy(discard_answer(record))
    copied.update(version=record["version"] + 1, updated_at=datetime.now(UTC).isoformat())
    return copied

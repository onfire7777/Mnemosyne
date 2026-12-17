"""Read-side access-policy enforcement helpers.

The privacy lane treats ``access_policy`` as a narrowing envelope. This module
keeps that contract shared between local and Postgres retrieval so one backend
cannot drift into a wider disclosure boundary than the other.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from mnemosyne.cid_lists import JSON_LISTS, JSON_MAPS, copy_field
from mnemosyne.ids import stable_uuid


def allowed_owner_ids(owner_id: str) -> set[str]:
    """Postgres may return the canonical UUID even when the caller supplied an alias."""
    clean = str(owner_id or "").strip()
    return {clean, stable_uuid("user", clean)} if clean else set()


ROLE_SENSITIVITY_CEILINGS: dict[str, int] = {
    "reader": 1,
    "agent": 2,
    "consolidator": 3,
    # Operator gets metadata/fingerprint authority by default. Raw S2+ requires
    # item-level and request-level break-glass, so the ordinary retrieval ceiling
    # stays at S1.
    "operator": 1,
}
ROLE_RANK: dict[str, int] = {"reader": 0, "agent": 1, "consolidator": 2, "operator": 3}

ALLOWED_ACCESS_POLICY_KEYS = {
    "allow_principals",
    "allow_roles",
    "allowed_residencies",
    "allowed_residency_transfers",
    "cross_region_transfer",
    "data_class",
    "embed_ok",
    "expires_at",
    "break_glass",
    "hold",
    "lawful_basis",
    "max_sensitivity",
    "min_role_for_raw",
    "purpose",
    "purposes",
    "redact_fields",
    "region",
    "regions",
    "require_capabilities",
    "residency",
    "residencies",
    "restricted",
    "runtime_residency",
    "scope",
    "scopes",
    "tenant",
    "tenant_id",
}


@dataclass(frozen=True, slots=True)
class AccessDecision:
    allowed: bool
    reason: str
    role: str
    ceiling: int
    redacted: bool = False
    unknown_keys: tuple[str, ...] = ()


VECTOR_PARTITION_PUBLIC = "public"
VECTOR_PARTITION_PRIVATE = "private"
VECTOR_PARTITION_NONE = "none"
VECTOR_PARTITIONS = {
    VECTOR_PARTITION_PUBLIC,
    VECTOR_PARTITION_PRIVATE,
    VECTOR_PARTITION_NONE,
}
_PRIVATE_VECTOR_DATA_CLASSES = {
    "biometric",
    "credential",
    "credentials",
    "financial",
    "health",
    "mixed",  # A merged class may include personal information.
    "phi",
    "pii",
    "secret",
    "secrets",
    "sensitive",
    "sensitive_personal",
}


_EMPTY_MAP: dict[str, Any] = {}
_OWNER_POLICY = frozenset({"tenant", "tenant_id", "allow_principals"})
_NO_TERMS: frozenset[str] = frozenset()
PRINCIPAL_KEYS = ("user_id", "subject", "principal", "source_identity")
_RESIDENCY_KEYS = ("residency", "residencies", "region", "regions", "allowed_residencies", "runtime_residency")
_ACTIVE_STATUSES = frozenset({"active", "candidate", "contested"})


def role_for_context(context: Mapping[str, Any] | None) -> str:
    if not context:
        return "reader"
    raw = context.get("role") or context.get("mnemosyne_role")
    if not raw:
        return "reader"
    if type(raw) is str:
        return raw.strip().lower()
    return str(raw).strip().lower()


def effective_max_sensitivity(context: Mapping[str, Any] | None, policy_max_sensitivity: int) -> int:
    """Return the caller's effective ceiling, never wider than role or policy."""

    ctx = context if context is not None else _EMPTY_MAP
    return _ceiling(ctx, role_for_context(ctx), policy_max_sensitivity)


def _ceiling(ctx: Mapping[str, Any], role: str, limit: int) -> int:
    ceiling = ROLE_SENSITIVITY_CEILINGS.get(role, -1)
    if role == "operator" and ctx.get("break_glass") is True:
        ceiling = 3
    try:
        ceiling = min(int(limit), ceiling)
        requested = ctx.get("max_sensitivity")
        if requested is not None:
            ceiling = min(ceiling, int(requested))
        return max(-1, ceiling)
    except (TypeError, ValueError, OverflowError):
        return -1


def _restricted(policy: Mapping[str, Any]) -> bool:
    return bool(policy.get("restricted") or policy.get("hold")) or any(
        value and str(key).startswith("hold:") for key, value in policy.items()
    )


def unknown_access_policy_keys(access_policy: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Return policy keys this runtime cannot enforce."""

    if not access_policy or (type(access_policy) in JSON_MAPS and access_policy.keys() <= ALLOWED_ACCESS_POLICY_KEYS):
        return ()
    return tuple(
        sorted(
            str(key)
            for key in access_policy
            if not isinstance(key, str) or (key not in ALLOWED_ACCESS_POLICY_KEYS and not key.startswith("hold:"))
        )
    )


def same_json_object(left, right) -> bool:
    """A replay must preserve JSON types. Readers distinguish 1, 1.0 and true."""
    if left is right:
        return True
    try:
        return type(left) is type(right) and left == right and (
            not left or json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)
        )
    except (TypeError, ValueError):
        return False  # Never authorize reuse using a non-JSON policy.


same_access_policy = same_json_object


def validate_access_policy(
    access_policy: Mapping[str, Any] | None,
    *,
    tenant_id: str | None = None,
    location: str = "access_policy",
) -> dict[str, Any]:
    """Validate a write-time access-policy envelope before persistence.

    Unknown keys are rejected because they mean the writer expected a guard this
    runtime cannot enforce. Error messages intentionally include key names only,
    never policy values.
    """

    if access_policy is None or (type(access_policy) in JSON_MAPS and not access_policy):
        return {}
    if type(access_policy) not in JSON_MAPS and not isinstance(access_policy, Mapping):
        raise ValueError(f"{location} must be a JSON object")
    policy = dict(access_policy)
    unknown = unknown_access_policy_keys(policy)
    if unknown:
        raise ValueError(f"unknown {location} keys: {', '.join(unknown)}")

    policy_tenants = {
        str(policy[key])
        for key in ("tenant", "tenant_id")
        if key in policy and policy[key] not in (None, "")
    }
    if len(policy_tenants) > 1:
        raise ValueError(f"{location} tenant keys disagree")
    if tenant_id is not None and policy_tenants and next(iter(policy_tenants)) != str(tenant_id):
        raise ValueError(f"{location} tenant does not match row tenant")
    # Callers can reuse or mutate lists after the write. Persist a private snapshot.
    return copy_field(policy, {}) if policy else policy


def may_embed_item(
    *,
    sensitivity: int,
    access_policy: Mapping[str, Any] | None,
    status: str = "active",
    erased: bool = False,
) -> bool:
    """Return whether an item may enter any embedding/vector channel."""

    return vector_partition_for_item(
        sensitivity=sensitivity,
        access_policy=access_policy,
        status=status,
        erased=erased,
    ) != VECTOR_PARTITION_NONE


_VECTOR_UNGUARDED_KEYS = ALLOWED_ACCESS_POLICY_KEYS - {"embed_ok", "hold", "restricted", "expires_at"}


def _embedding_allowed(policy: Mapping[str, Any] | None) -> bool:
    if policy is None:
        return True
    if type(policy) not in JSON_MAPS and not isinstance(policy, Mapping):
        return False
    if policy.keys() <= _VECTOR_UNGUARDED_KEYS:
        return True
    return not (policy.get("embed_ok") is False or unknown_access_policy_keys(policy)
                or _restricted(policy) or _expired(policy.get("expires_at")))


def vector_partition_for_item(
    *,
    sensitivity: int,
    access_policy: Mapping[str, Any] | None,
    status: str = "active",
    erased: bool = False,
) -> str:
    """Return the fail-closed vector partition for a retrievable item.

    ``embed_ok: false`` means no embedding should be accepted or generated.
    Redaction/raw-role policies may still be retrievable textually, but their
    stored raw vectors are private and cannot be used for callers who only see
    a redacted projection.
    """

    if erased or status not in _ACTIVE_STATUSES or int(sensitivity) >= 4:
        return VECTOR_PARTITION_NONE
    if not _embedding_allowed(access_policy):
        return VECTOR_PARTITION_NONE
    if int(sensitivity) >= 2 or (access_policy and _raw_vector_restricted(access_policy)):
        return VECTOR_PARTITION_PRIVATE
    return VECTOR_PARTITION_PUBLIC


def may_use_stored_embedding(
    *,
    decision: AccessDecision,
    sensitivity: int,
    access_policy: Mapping[str, Any] | None,
    embedding_partition: str | None = None,
) -> bool:
    """Return whether a stored raw embedding may influence this caller's rank."""

    if not decision.allowed or decision.redacted or sensitivity >= 4:
        return False
    if _normalise_vector_partition(embedding_partition) == VECTOR_PARTITION_NONE:
        return False
    # A persisted partition may predate a hold or revocation.
    return _embedding_allowed(access_policy)


def _principal_allowed(value: Any, ctx: Mapping[str, Any]) -> bool:
    if value is None:
        return True
    if type(value) in JSON_LISTS and len(value) == 1 and type(value[0]) is str and value[0] == ctx.get("user_id"):
        return True
    principals = _str_set(value)
    return not principals or any(
        str(identity).strip().lower() in principals
        for key in PRINCIPAL_KEYS if (identity := ctx.get(key)) is not None
    )


def may_read_item(
    *,
    item_tenant_id: str,
    sensitivity: int,
    access_policy: Mapping[str, Any] | None,
    context: Mapping[str, Any] | None,
    policy_max_sensitivity: int,
    status: str = "active",
    erased: bool = False,
) -> AccessDecision:
    """Evaluate the read predicate for one retrievable item.

    Denies are existence-silent at the caller layer; the reason is returned only
    for local explain/test metadata and never includes raw sensitive values.
    """

    ctx = context if context is not None else _EMPTY_MAP
    policy = access_policy if access_policy is not None else _EMPTY_MAP
    role = role_for_context(ctx)
    ceiling = _ceiling(ctx, role, policy_max_sensitivity)
    if role not in ROLE_RANK:
        return AccessDecision(False, "invalid_role", role, ceiling)
    if type(policy) not in JSON_MAPS and not isinstance(policy, Mapping):
        return AccessDecision(False, "invalid_access_policy", role, ceiling)
    # Most captured rows carry only the tenant and an owner allow list.
    # A new key must always take the complete validation path.
    simple = not policy or policy.keys() <= _OWNER_POLICY
    if not simple and (unknown := unknown_access_policy_keys(policy)):
        return AccessDecision(False, "unknown_access_policy_key", role, ceiling, unknown_keys=unknown)
    if erased:
        return AccessDecision(False, "erased", role, ceiling)
    if status not in _ACTIVE_STATUSES:
        return AccessDecision(False, "inactive_status", role, ceiling)
    for key in ("tenant_id", "tenant"):
        if (tenant := ctx.get(key)) and str(tenant) != item_tenant_id:
            return AccessDecision(False, "tenant_mismatch", role, ceiling)
        if (tenant := policy.get(key)) and str(tenant) != item_tenant_id:
            return AccessDecision(False, "policy_tenant_mismatch", role, ceiling)
    if not simple:
        if _restricted(policy):
            return AccessDecision(False, "restricted", role, ceiling)
        if _expired(policy.get("expires_at")):
            return AccessDecision(False, "expired_access_policy", role, ceiling)
    if sensitivity >= 4:
        return AccessDecision(False, "s4_raw_not_retrievable", role, ceiling)
    if role == "operator" and sensitivity >= 2 and not (
        ctx.get("break_glass") is True and policy.get("break_glass") is True
    ):
        return AccessDecision(False, "operator_break_glass_required", role, ceiling)
    if not simple and (policy_max := policy.get("max_sensitivity")) is not None:
        try:
            ceiling = min(ceiling, int(policy_max))
        except (TypeError, ValueError, OverflowError):
            return AccessDecision(False, "invalid_policy_max_sensitivity", role, ceiling)
    if sensitivity > ceiling:
        return AccessDecision(False, "sensitivity_ceiling", role, ceiling)

    if not simple:
        if (roles := _str_set(policy.get("allow_roles"))) and role not in roles:
            return AccessDecision(False, "role_not_allowed", role, ceiling)
        if required := _str_set(policy.get("require_capabilities")):
            caps = ctx.get("capability_tags") or ctx.get("capabilities") or ctx.get("capability_set")
            if not required.issubset(_str_set(caps)):
                return AccessDecision(False, "missing_capability", role, ceiling)
    if policy and not _principal_allowed(policy.get("allow_principals"), ctx):
        return AccessDecision(False, "principal_not_allowed", role, ceiling)
    if simple:
        return AccessDecision(True, "allowed", role, ceiling)
    scope = policy.get("scope") or policy.get("scopes")
    if scope and not _scope_allows(scope, ctx.get("scope") or ctx.get("scopes")):
        return AccessDecision(False, "scope_mismatch", role, ceiling)
    purpose = policy.get("purpose") or policy.get("purposes")
    if purpose and not _intersects_if_policy_set(purpose, ctx.get("purpose") or ctx.get("purposes")):
        return AccessDecision(False, "purpose_mismatch", role, ceiling)
    if not _residency_allows(policy, ctx):
        return AccessDecision(False, "residency_mismatch", role, ceiling)
    if not _intersects_if_policy_set(policy.get("lawful_basis"), ctx.get("lawful_basis")):
        return AccessDecision(False, "lawful_basis_mismatch", role, ceiling)

    min_raw = str(policy.get("min_role_for_raw") or "").strip().lower()
    if min_raw and min_raw not in ROLE_RANK:
        return AccessDecision(False, "invalid_min_role_for_raw", role, ceiling)
    redacted = ROLE_RANK[role] < ROLE_RANK.get(min_raw, 0)
    if redacted and not _str_list(policy.get("redact_fields")):
        return AccessDecision(False, "raw_role_required", role, ceiling)
    return AccessDecision(True, "allowed", role, ceiling, redacted=redacted)


_FIELD_END = re.compile(r"[,;\r\n]")
_NEXT_FIELD = re.compile(r"\s*(?:\Z|[,;\r\n]\s*[\w.-]+\s*[:=])")
_JSON = json.JSONDecoder()


def _mask_label(text: str, field: str) -> str | None:
    """Consume a complete value. A comma inside a quoted address is not a separator."""
    pieces = []
    offset = 0
    for match in re.finditer(rf"(?i)\b{re.escape(field)}\b\s*[:=]\s*", text):
        if match.start() < offset:
            continue
        start = match.end()
        if start == len(text) or text[start] == "'":
            return None
        if text[start] in '"[{':
            try:
                _, end = _JSON.raw_decode(text, start)
            except (ValueError, RecursionError):
                return None
        else:
            delimiter = _FIELD_END.search(text, start)
            end = delimiter.start() if delimiter else len(text)
        if start == end or not _NEXT_FIELD.match(text, end):
            return None
        pieces.extend((text[offset:start], f"[REDACTED:{field}]"))
        offset = end
    return "".join(pieces) + text[offset:] if pieces else None


def apply_text_redactions(text: str, access_policy: Mapping[str, Any] | None, decision: AccessDecision) -> tuple[str, dict[str, Any]]:
    metadata = _redaction_metadata(decision)
    if not decision.redacted:
        return text, metadata
    fields = _str_list((access_policy or _EMPTY_MAP).get("redact_fields"))
    if not fields:
        return _redaction_placeholder((), metadata)

    structured = _redact_json_text(text, fields)
    if structured is not None:
        redacted, structured_metadata = structured
        metadata.update(structured_metadata)
        return redacted, metadata

    redacted = text
    for field in dict.fromkeys(fields):
        redacted = _mask_label(redacted, field)
        if redacted is None:
            return _redaction_placeholder(fields, metadata)
    metadata["redaction_mode"] = "label"
    metadata["redacted"] = True
    metadata["redact_fields"] = fields
    return redacted, metadata


def apply_statement_redactions(
    *,
    subject: str,
    predicate: str,
    object_value: str,
    access_policy: Mapping[str, Any] | None,
    decision: AccessDecision,
) -> tuple[str, dict[str, Any]]:
    record = {"subject": subject, "predicate": predicate, "object": object_value}
    structured = _apply_structured_record_redactions(record, ("subject", "predicate", "object"), access_policy, decision)
    if structured is not None:
        return structured
    return apply_text_redactions(f"{subject} {predicate} {object_value}", access_policy, decision)


def apply_relation_redactions(
    *,
    source: str,
    predicate: str,
    target: str,
    access_policy: Mapping[str, Any] | None,
    decision: AccessDecision,
) -> tuple[str, dict[str, Any]]:
    record = {"source": source, "predicate": predicate, "target": target}
    structured = _apply_structured_record_redactions(record, ("source", "predicate", "target"), access_policy, decision)
    if structured is not None:
        return structured
    return apply_text_redactions(f"{source} {predicate} {target}", access_policy, decision)


def apply_record_redactions(
    record: Mapping[str, Any],
    access_policy: Mapping[str, Any] | None,
    decision: AccessDecision,
    *,
    redactable_keys: Sequence[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Redact structured export fields while preserving the record envelope."""

    copied = dict(record)
    metadata = _redaction_metadata(decision)
    if not decision.redacted:
        return copied, metadata
    fields = _str_list((access_policy or {}).get("redact_fields"))
    keys = tuple(redactable_keys or copied.keys())
    if not fields:
        placeholder, metadata = _redaction_placeholder((), metadata)
        for key in keys:
            if key in copied:
                copied[key] = placeholder
        return copied, metadata

    structured = _redact_structured_value({key: copied.get(key) for key in keys if key in copied}, fields)
    if structured is None:
        placeholder, metadata = _redaction_placeholder(fields, metadata)
        for key in keys:
            if key in copied:
                copied[key] = placeholder
        return copied, metadata
    redacted_record, structured_metadata = structured
    metadata.update(structured_metadata)
    for key, value in redacted_record.items():
        copied[key] = value
    return copied, metadata


def valid_citations(cids: Any) -> bool:
    """Missing and malformed references must never become source-free records."""
    if not isinstance(cids, (list, tuple)):
        return False
    for cid in cids:
        if not isinstance(cid, str) or not cid or cid != cid.strip():
            return False
    return True


def _evidence_omission(item, ctx, gate) -> str | None:
    if item.get("retired_at") is not None:
        return "retired"
    if item.get("document_segment_id") is not None and (
        not item.get("user_id") or item.get("user_id") != ctx.get("user_id")
    ):
        return "document_owner_mismatch"
    deadline = evidence_expiry_deadline(item.get("access_policy"), item.get("metadata"))
    if deadline is not None and deadline <= datetime.now(UTC):
        return "expired"
    if gate is not None and not gate(item):
        return "source_custody_denied"
    return None


_WITHHELD = {
    "evidence": ("embedding",),
    "assertions": ("access_count", "calibration", "justification_id", "last_accessed", "scope", "user_id"),
    "preferences": ("exceptions", "scope", "user_id"),
}
_TRIPLES = {"assertions": ("subject", "predicate", "object"), "relations": ("source", "predicate", "target")}


def _export_record(name: str, item: Mapping[str, Any], decision: AccessDecision) -> dict[str, Any]:
    record = dict(item)
    policy = record.pop("access_policy", None) or _EMPTY_MAP
    for key in _WITHHELD.get(name, ()):
        record.pop(key, None)
    if name in ("evidence", "preferences"):
        key = "content" if name == "evidence" else "statement"
        record[key], privacy = apply_text_redactions(str(item.get(key) or ""), policy, decision)
        if name == "evidence" and decision.redacted:
            # Free-form annotations and pointers can repeat the hidden text.
            for field in ("metadata", "signed_provenance", "content_pointer"):
                record.pop(field, None)
            for field in _str_list(policy.get("redact_fields")):
                if field in record and field != key:
                    record[field] = f"[REDACTED:{field}]"
                    privacy["redaction_mode"] = "structured"
    elif not decision.redacted:
        privacy = _redaction_metadata(decision)
    elif name == "entities":
        record, privacy = apply_record_redactions(
            record, policy, decision, redactable_keys=("canonical", "type", "summary", "aliases"),
        )
    else:
        keys = _TRIPLES[name]
        triple = {key: str(item.get(key) or "") for key in keys}
        structured = _apply_structured_record_redactions(triple, keys, policy, decision)
        if structured is not None:
            _, privacy = structured
            record.update(privacy["redacted_record"])
        else:
            text, privacy = apply_text_redactions(" ".join(triple.values()), policy, decision)
            record[keys[0]], record[keys[1]], record[keys[2]] = text, "[REDACTED]", "[REDACTED]"
    record["privacy"] = privacy
    return record


def filter_export_for_context(
    exported: Mapping[str, Any],
    context: Mapping[str, Any],
    *,
    policy_max_sensitivity: int,
    evidence_gate: Callable[[Mapping[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Return a caller-scoped export with explicit omission/redaction disclosure."""

    tenant_id = str(exported.get("tenant_id") or context.get("tenant_id") or context.get("tenant") or "")
    ctx = dict(context)
    if tenant_id:
        ctx.setdefault("tenant_id", tenant_id)
        ctx.setdefault("tenant", tenant_id)
    omitted: dict[str, int] = {}
    omitted_by_reason: dict[str, dict[str, int]] = {}
    redacted: dict[str, int] = {}

    def omit(collection: str, reason: str = "filtered") -> None:
        omitted[collection] = omitted.get(collection, 0) + 1
        reasons = omitted_by_reason.setdefault(collection, {})
        reasons[reason] = reasons.get(reason, 0) + 1

    projections = ("assertions", "relations", "preferences", "entities")
    sources: dict[str, dict[str, tuple[int, bool] | None]] = {}
    track_sources = any(exported.get(name) for name in projections)
    branch = ctx.get("branch")
    readers = allowed_owner_ids(str(ctx.get("user_id") or "")) if exported.get("preferences") else ()
    filtered: dict[str, Any] = {"tenant_id": tenant_id}
    for name in ("evidence", *projections):
        rows = filtered[name] = []
        for item in exported.get(name, ()):
            if type(item) is not dict and not isinstance(item, Mapping):
                omit(name, "invalid_record")
                continue
            item_branch = str(item.get("branch") or "main")
            if branch and item_branch != branch and (name not in ("entities", "preferences") or item.get("branch")):
                omit(name, "foreign_branch")
                continue

            sensitivity = _export_sensitivity(item.get("sensitivity"))
            masked_source = False
            if name == "evidence":
                # Store denial before checking custody. A surviving copy on a
                # different branch cannot authorize this branch's projections.
                if track_sources and item.get("cid"):
                    by_cid = sources.setdefault(item_branch, {})
                    cid = str(item["cid"])
                    ambiguous = cid in by_cid
                    by_cid[cid] = None
                if reason := _evidence_omission(item, ctx, evidence_gate):
                    omit(name, reason)
                    continue
            else:
                if name == "preferences" and item.get("user_id") and str(item["user_id"]) not in readers:
                    omit(name, "owner_mismatch")
                    continue
                cids = item.get("source_evidence_cids", ())
                if not valid_citations(cids):
                    omit(name, "invalid_citations")
                    continue
                by_cid = sources.get(item_branch, {})
                denial = None
                for cid in cids:
                    if (source := by_cid.get(cid)) is None:
                        denial = "source_evidence_denied" if cid in by_cid else "source_evidence_missing"
                        break
                    sensitivity = max(sensitivity, source[0])
                    masked_source |= source[1]
                if denial:
                    omit(name, denial)
                    continue

            decision = may_read_item(
                item_tenant_id=str(item.get("tenant_id") or tenant_id), sensitivity=sensitivity,
                access_policy=item.get("access_policy"), context=ctx, policy_max_sensitivity=policy_max_sensitivity,
                status=str(item.get("status") or "active"), erased=bool(item.get("erased")),
            )
            if not decision.allowed:
                omit(name, decision.reason)
                continue
            if masked_source and not decision.redacted:
                omit(name, "source_evidence_redacted")
                continue
            record = _export_record(name, item, decision)
            if record["privacy"]["redacted"]:
                redacted[name] = redacted.get(name, 0) + 1
            rows.append(record)
            if name == "evidence" and track_sources and item.get("cid") and not ambiguous:
                by_cid[cid] = (sensitivity, decision.redacted)

    filtered["calibrations"] = [dict(item) for item in exported.get("calibrations", ()) if isinstance(item, Mapping)]
    for name in ("justifications", "contradictions", "audit_log", "deletion_log", "merge_log"):
        filtered[name] = []
        trace = name in ("justifications", "contradictions")
        for item in exported.get(name, ()):
            if isinstance(item, Mapping):
                omit(name, "derived_trace_withheld" if trace else "raw_log_withheld")
            elif trace:
                omit(name, "invalid_record")

    disclosure = {
        "filtered": True,
        "tenant_id": tenant_id,
        "role": role_for_context(ctx),
        "effective_max_sensitivity": effective_max_sensitivity(ctx, policy_max_sensitivity),
        "omitted": {key: omitted[key] for key in sorted(omitted)},
        "redacted": {key: redacted[key] for key in sorted(redacted)},
        "omitted_by_reason": {
            collection: {reason: reasons[reason] for reason in sorted(reasons)}
            for collection, reasons in sorted(omitted_by_reason.items())
        },
        "logs": "audit_log, deletion_log, and merge_log are withheld from filtered exports; use internal raw export with an approved operator context for custody review.",
    }
    filtered["disclosure"] = disclosure
    return filtered


def merge_access_policies(policies: Sequence[Mapping[str, Any] | None], *, tenant_id: str | None = None) -> dict[str, Any]:
    """Merge source policies in the most restrictive direction."""

    rows = [
        validate_access_policy(item, tenant_id=tenant_id, location="source access_policy")
        for item in policies
        if item is not None
    ]
    if not rows:
        return {"tenant": tenant_id} if tenant_id else {}
    merged: dict[str, Any] = {}
    tenants = {str(row.get("tenant") or row.get("tenant_id") or "") for row in rows if row.get("tenant") or row.get("tenant_id")}
    if tenant_id:
        tenants.add(str(tenant_id))
    if len(tenants) == 1:
        merged["tenant"] = next(iter(tenants))
    elif len(tenants) > 1:
        merged["tenant"] = sorted(tenants)[0]
        merged["restricted"] = True
        merged["hold"] = "tenant-conflict"

    # Ordinary personal captures restrict the owner only. Keep the same
    # principal intersection, including denial on disjoint owner lists.
    if all(row.keys() <= _OWNER_POLICY for row in rows):
        _merge_intersection(merged, "allow_principals", [row.get("allow_principals") or None for row in rows])
        return merged

    _merge_union(merged, rows, "require_capabilities")
    _merge_union(merged, rows, "redact_fields")
    roles = []
    expirations = []
    scopes: dict[str, Any] = {}
    labels = []
    for row in rows:
        if _restricted(row):
            merged["restricted"] = True
        if row.get("embed_ok") is False:
            merged["embed_ok"] = False
        if (limit := row.get("max_sensitivity")) is not None:
            try:
                limit = int(limit)
                merged["max_sensitivity"] = min(limit, merged.get("max_sensitivity", limit))
            except (TypeError, ValueError, OverflowError):
                merged["restricted"] = True
        if (value := row.get("expires_at")) is not None and value != "":
            expirations.append((expiry_deadline(value) or datetime.min.replace(tzinfo=UTC), str(value)))
        if scope := row.get("scope") or row.get("scopes"):
            if isinstance(scope, Mapping):
                if any(k in scopes and scopes[k] != v for k, v in scope.items()):
                    merged["restricted"] = True
                scopes.update(scope)
            else:
                labels.append(scope)
        if raw := str(row.get("min_role_for_raw") or "").strip().lower():
            roles.append(raw)
            # No redaction fallback on this source. Redaction fields from
            # another source must not grant access below its minimum role.
            if "redact_fields" in merged and not _str_list(row.get("redact_fields")):
                allowed = _str_set(row.get("allow_roles")) or set(ROLE_RANK)
                row["allow_roles"] = [r for r in allowed if ROLE_RANK.get(r, -1) >= ROLE_RANK.get(raw, 99)]
                if not row["allow_roles"]:
                    merged["restricted"] = True
    if scopes and labels:
        merged["restricted"] = True
    elif scopes:
        merged["scope"] = scopes
    elif labels:
        _merge_intersection(merged, "scope", labels)
    if roles:
        merged["min_role_for_raw"] = max(roles, key=lambda role: ROLE_RANK.get(role, 99))
    if expirations:
        merged["expires_at"] = min(expirations)[1]
    if len(rows) == len(policies) and all(row.get("break_glass") is True for row in rows):
        merged["break_glass"] = True
    for keys in (("allow_roles",), ("allow_principals",), ("purpose", "purposes"), _RESIDENCY_KEYS, ("lawful_basis",)):
        _merge_intersection(merged, keys[0], [_first_value(row, keys) for row in rows])
    data_classes = sorted({str(row.get("data_class")) for row in rows if row.get("data_class")})
    if len(data_classes) == 1:
        merged["data_class"] = data_classes[0]
    elif len(data_classes) > 1:
        merged["data_class"] = "mixed"
    return merged


def _normalise_vector_partition(value: object) -> str | None:
    if value is None:
        return None
    partition = str(value).strip().lower()
    if partition in VECTOR_PARTITIONS:
        return partition
    return VECTOR_PARTITION_NONE


def _raw_vector_restricted(policy: Mapping[str, Any]) -> bool:
    if _str_list(policy.get("redact_fields")):
        return True
    if str(policy.get("min_role_for_raw") or "").strip():
        return True
    data_class = str(policy.get("data_class") or "").strip().lower()
    return data_class in _PRIVATE_VECTOR_DATA_CLASSES


def _redaction_metadata(decision: AccessDecision) -> dict[str, Any]:
    metadata = {
        "access_decision": decision.reason,
        "role": decision.role,
        "effective_max_sensitivity": decision.ceiling,
        "redacted": False,
    }
    if decision.unknown_keys:
        metadata["unknown_access_policy_keys"] = list(decision.unknown_keys)
    return metadata


def _redact_json_text(text: str, fields: Sequence[str]) -> tuple[str, dict[str, Any]] | None:
    try:
        if not text.lstrip().startswith(("{", "[")):
            return None
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return _redaction_placeholder(fields, {})
    if not isinstance(parsed, (Mapping, list)):
        return None
    structured = _redact_structured_value(parsed, fields)
    if structured is None:
        return _redaction_placeholder(fields, {})
    redacted, metadata = structured
    return json.dumps(redacted, sort_keys=True, separators=(",", ":")), metadata


def _redact_structured_value(value: Any, fields: Sequence[str]) -> tuple[Any, dict[str, Any]] | None:
    normalized_fields = [field for field in fields if field]
    by_key: dict[str, list[tuple[tuple[str, ...], str]]] = {}
    for field in normalized_fields:
        if suffix := tuple(part for part in field.split(".") if part):
            by_key.setdefault(suffix[-1], []).append((suffix, field))
    found: set[str] = set()

    def walk(node: Any, path: tuple[str, ...]) -> Any:
        if isinstance(node, Mapping):
            redacted_node: dict[Any, Any] = {}
            for key, child in node.items():
                key_text = str(key).strip().lower()
                child_path = (*path, key_text)
                matching_fields = [
                    label for suffix, label in by_key.get(key_text, ())
                    if len(suffix) == 1 or child_path[-len(suffix):] == suffix
                ]
                if matching_fields:
                    label = max(matching_fields, key=lambda item: (item.count("."), len(item)))
                    found.update(matching_fields)
                    redacted_node[key] = f"[REDACTED:{label}]"
                else:
                    redacted_node[key] = walk(child, child_path)
            return redacted_node
        if isinstance(node, list):
            return [walk(item, path) for item in node]
        return node

    redacted = walk(value, ())
    missing = sorted(set(normalized_fields) - found)
    if missing:
        return None
    return (
        redacted,
        {
            "redacted": True,
            "redact_fields": list(normalized_fields),
            "redaction_mode": "structured",
            "redacted_field_count": len(found),
        },
    )


def _apply_structured_record_redactions(
    record: Mapping[str, str],
    render_order: Sequence[str],
    access_policy: Mapping[str, Any] | None,
    decision: AccessDecision,
) -> tuple[str, dict[str, Any]] | None:
    metadata = _redaction_metadata(decision)
    if not decision.redacted:
        return " ".join(str(record[key]) for key in render_order), metadata
    fields = _str_list((access_policy or _EMPTY_MAP).get("redact_fields"))
    if not fields:
        return _redaction_placeholder((), metadata)

    structured = _redact_structured_value(dict(record), fields)
    if structured is None:
        return None
    redacted_record, structured_metadata = structured
    metadata.update(structured_metadata)
    metadata["redacted_record"] = {key: str(redacted_record[key]) for key in render_order}
    return " ".join(str(redacted_record[key]) for key in render_order), metadata


def _redaction_placeholder(fields: Sequence[str], metadata: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    missing = sorted(set(fields))
    metadata.update(
        {
            "redacted": True,
            "redact_fields": list(fields),
            "redaction_mode": "placeholder",
            "missing_redact_fields": missing,
        }
    )
    label = ", ".join(missing) if missing else "unspecified"
    return "[REDACTED fields: " + label + "]", metadata


def _first_value(row: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if value := row.get(key):
            return value
    return None


def _merge_intersection(merged: dict[str, Any], key: str, values: Sequence[Any]) -> None:
    if present := [items for value in values if (items := _str_set(value))]:
        common = present[0].intersection(*present[1:])
        # An empty allow list on its own means unconstrained at read time.
        if not common:
            merged["restricted"] = True
        merged[key] = sorted(common)


def _merge_union(merged: dict[str, Any], rows: Sequence[dict[str, Any]], key: str) -> None:
    union: set[str] = set()
    for row in rows:
        union.update(_str_set(row.get(key)))
    if union:
        merged[key] = sorted(union)


def _scope_allows(policy_scope: Any, context_scope: Any) -> bool:
    if not context_scope:
        return False
    if isinstance(policy_scope, Mapping):
        if not isinstance(context_scope, Mapping):
            return False
        return all(key in context_scope and context_scope[key] == value for key, value in policy_scope.items())
    return bool(_str_set(policy_scope) & _str_set(context_scope))


def _residency_allows(policy: Mapping[str, Any], context: Mapping[str, Any]) -> bool:
    value = _first_value(policy, _RESIDENCY_KEYS)
    if not value or not (policy_set := _str_set(value)):
        return True
    context_set = _str_set(context.get("residency") or context.get("runtime_residency") or context.get("region"))
    if not context_set:
        # Existing local ingest rows sometimes carry residency metadata without
        # a runtime residency context; keep that compatibility, but explicit
        # mismatches below remain deny-by-default.
        return True
    if policy_set & context_set:
        return True
    if policy.get("cross_region_transfer") is False:
        return False
    transfer_set = _str_set(policy.get("allowed_residency_transfers"))
    return bool(transfer_set and context_set <= transfer_set)


def _export_sensitivity(value: Any) -> int:
    if value is None:
        return 0
    try:
        level = int(value)
        return level if level >= 0 else 4
    except (TypeError, ValueError, OverflowError):
        return 4


def _intersects_if_policy_set(policy_value: Any, context_value: Any) -> bool:
    return not policy_value or not (required := _str_set(policy_value)) or not required.isdisjoint(_str_list(context_value))


def expiry_deadline(value: Any) -> datetime | None:
    """Aware-UTC instant at which an ``expires_at`` value flips allow→deny.

    Returns None when the value can never change a read decision over time:
    absent/empty never expires, and an unparseable value is already treated as
    permanently expired by :func:`_expired` (deny now and forever).
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def evidence_expiry_deadline(
    access_policy: Mapping[str, Any] | None,
    metadata: Mapping[str, Any] | None = None,
) -> datetime | None:
    """Earliest explicit expiry of a retained source, normalized to UTC.

    Capture stores transient expiry in metadata. ``valid_until`` is also kept
    by historical imports. Both constrain present source custody alongside
    access-policy expiry, without modifying the stored record. A populated
    malformed expiry is already expired, so it cannot silently become durable.
    """
    if (
        (access_policy is None or type(access_policy) in JSON_MAPS and "expires_at" not in access_policy)
        and (metadata is None or type(metadata) in JSON_MAPS and "expires_at" not in metadata and "valid_until" not in metadata)
    ):
        return None
    earliest = None
    for data, keys in ((access_policy, ("expires_at",)), (metadata, ("expires_at", "valid_until"))):
        if data is None or not (type(data) is dict or isinstance(data, Mapping)):
            continue
        for key in keys:
            value = data.get(key)
            if value is None or value == "":
                continue
            deadline = expiry_deadline(value)
            if deadline is None:
                return datetime.min.replace(tzinfo=UTC)
            if earliest is None or deadline < earliest:
                earliest = deadline
    return earliest


def _expired(value: Any) -> bool:
    if value is None or value == "":
        return False
    deadline = expiry_deadline(value)
    if deadline is None:
        return True
    return deadline <= datetime.now(UTC)


def _str_set(value: Any) -> set[str] | frozenset[str]:
    if value is None:
        return _NO_TERMS
    if type(value) is str:
        return {item} if (item := value.strip().lower()) else _NO_TERMS
    return set(_str_list(value))


def _str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [item] if (item := value.strip().lower()) else []
    if type(value) not in JSON_LISTS and type(value) not in (tuple, set):
        if isinstance(value, Mapping):
            value = (key for key, enabled in value.items() if enabled)
        elif not isinstance(value, Sequence):
            value = (value,)
    return [item for raw in value if (item := str(raw).strip().lower())]

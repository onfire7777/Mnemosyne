"""Stable identifiers and content addressing."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mnemosyne.models import Evidence


_canonical = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode


def new_id() -> str:
    return str(uuid.uuid4())


def canonical_json(value: Any) -> str:
    return _canonical(value)


def _content_hash(content: str):
    # Canonical JSON sorts "content" before "metadata". Keep the hash state at
    # that boundary so checking historical IDs needs just one pass over the text.
    state = hashlib.sha256(b'{"content":')
    state.update(_canonical(content).encode())
    state.update(b',"metadata":')
    return state


def _finish_cid(state, metadata) -> str:
    state.update(_canonical(metadata).encode())
    state.update(b'}')
    return state.hexdigest()


def content_cid(content: str, metadata: dict[str, Any] | None = None) -> str:
    return _finish_cid(_content_hash(content), metadata or {})


def _evidence_fields(tenant_id, source_type, pointer, modality):
    return {"tenant_id": tenant_id, "source_type": source_type, "content_pointer": pointer, "modality": modality}


def _scope(content, fields, user_id, sensitivity, segment):
    if segment is not None:
        fields["document_segment"] = {"version": 1, "id": validate_document_segment_id(segment)}
    if segment is not None or int(sensitivity) >= 2 or _contains_detected_pii(content):
        fields.update(subject_scope="user", user_id=user_id)
    return fields


def capture_candidates(ev: Evidence, segments: Iterable[str | None]) -> list[tuple[str | None, str]]:
    state = _content_hash(ev.content)
    fields = _evidence_fields(ev.tenant_id, ev.source_type, ev.content_pointer, ev.modality)
    return [(segment, _finish_cid(state.copy(), _scope(ev.content, fields.copy(), ev.user_id, ev.sensitivity, segment)))
            for segment in segments]


def evidence_cid(
    content: str,
    *,
    tenant_id: str,
    user_id: str,
    source_type: str,
    content_pointer: str | None,
    modality: str,
    sensitivity: int,
    document_segment_id: str | None = None,
) -> str:
    """Content address evidence without making sensitive content a shared oracle."""

    fields = _evidence_fields(tenant_id, source_type, content_pointer, modality)
    return content_cid(content, _scope(content, fields, user_id, sensitivity, document_segment_id))


def validate_document_segment_id(value: str | None) -> str | None:
    """Validate an opaque, immutable segment-generation identifier.

    This is a storage identity, not a document path or user-facing title. Keeping
    it bounded and unambiguous also prevents accidentally embedding source text.
    """
    if value is not None and (
        type(value) is not str
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}", value) is None
    ):
        raise ValueError("document_segment_id must be 1-256 ASCII identifier characters")
    return value


def evidence_unscoped_cid(
    content: str,
    *,
    tenant_id: str,
    source_type: str,
    content_pointer: str | None,
    modality: str,
) -> str:
    """Legacy evidence CID without subject scoping, for replay collision checks."""

    return content_cid(content, _evidence_fields(tenant_id, source_type, content_pointer, modality))


# SQL only narrows replay candidates. Keep the full session/actor digest and
# include the legacy empty key. Scope and restatement suffixes are checked here.
REPLAY_PREFIX = len("learning:") + 64
_TURN_SCOPE = re.compile(r"^(learning:[0-9a-f]{64}):scope:[0-9a-f]{64}(?=:|$)")


def erased_replay_cid(
    rows: Iterable[tuple[str, str | None, int, str | None]], *, content: str, tenant_id: str,
    source_type: str, content_pointer: str | None, modality: str, user_id: str | None,
    document_segment_id: str | None,
) -> str | None:
    """Match ordered tombstones already scoped to branch, source type, pointer and modality.

    An unsegmented tombstone blocks every unsegmented replay and its owner's
    segments. A segment is otherwise independent across generations and owners.
    """
    # Tombstones from before NUL normalization may address the original bytes.
    texts = {content, content.replace("\ufffd", "\x00")}
    unscoped: set[str] | None = None
    probes: dict[tuple[str, int, str | None], set[str]] = {}
    prefix = (document_segment_id or "")[:REPLAY_PREFIX]
    for cid, owner, sensitivity, segment in rows:
        if segment is None:
            if document_segment_id is not None and owner and owner != user_id:
                continue
            if unscoped is None:
                unscoped = {evidence_unscoped_cid(
                    text, tenant_id=tenant_id, source_type=source_type,
                    content_pointer=content_pointer, modality=modality,
                ) for text in texts}
            if cid in unscoped:
                return cid
        elif owner != user_id:
            continue
        elif segment != document_segment_id:
            # The workspace and parent distinguish live turns, but switching
            # either must never bypass a forget, including pre-scope tombstones.
            if (source_type != "learning_turn" or not document_segment_id or not segment.startswith(prefix)
                    or _TURN_SCOPE.sub(r"\1", segment) != _TURN_SCOPE.sub(r"\1", document_segment_id)):
                continue
        if not isinstance(owner, str):
            continue
        scope = owner, sensitivity, segment
        if scope not in probes:
            probes[scope] = {evidence_cid(
                text, tenant_id=tenant_id, user_id=owner, source_type=source_type,
                content_pointer=content_pointer, modality=modality, sensitivity=int(sensitivity),
                document_segment_id=segment,
            ) for text in texts}
        if cid in probes[scope]:
            return cid
    return None


def bytes_cid(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def uuid_or_none(value: str | None) -> str | None:
    # Even an unhyphenated UUID needs 32 digits. Most user and tenant labels are shorter.
    if not value or (type(value) is str and len(value) < 32):
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def stable_uuid(kind: str, value: str) -> str:
    # canonical form: PostgreSQL hands UUIDs back lowercase-hyphenated
    return uuid_or_none(value) or str(uuid.uuid5(uuid.NAMESPACE_URL, f"mnemosyne:{kind}:{value}"))


def _contains_detected_pii(content: str) -> bool:
    # Local import keeps the generic ID helpers usable by privacy.py itself.
    from mnemosyne.privacy import detect_pii_tags

    return bool(detect_pii_tags(content))

"""Living Knowledge Pages ("Wiki Projection") for Mnemosyne.

Knowledge Pages provide living, hierarchical wiki-style projections with markdown
rendering, inline citations, dynamic Sources & Grounding Ledgers, and strict
3-layer Acyclic Custody enforcement preventing self-fulfilling hallucination cycles.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import copy
from datetime import datetime
import re
from typing import Any, Literal

from mnemosyne.ids import new_id
from mnemosyne.models import dt_to_json, parse_dt, snapshot_value, utc_now

KnowledgePageStatus = Literal["active", "stale", "retired", "archived", "draft"]
EMPTY_PAGE_NOTICE = "No content yet."

_PATH_REGEX = re.compile(r"^[a-z0-9_-]+(?:/[a-z0-9_-]+)*$")
_FORBIDDEN_SOURCE_PREFIXES = (
    "kp-",
    "kp_",
    "page-",
    "page_",
    "mm-",
    "mm_",
    "model-",
    "model_",
)


class AcyclicCustodyViolation(ValueError):
    """Raised when a KnowledgePage cites another KnowledgePage or MentalModel as source evidence."""


# Alias for compatibility with varying caller conventions
AcyclicCustodyViolationError = AcyclicCustodyViolation


class CustodyInvalidError(ValueError):
    """Raised when a cited source has lost live custody or been retracted/erased."""


class CustodyNotFoundError(ValueError):
    """Raised when a cited source cannot be found."""


class KnowledgePageConflict(ValueError):
    """Raised on version/revision conflict updating a knowledge page."""


def page_visible_to(page_user_id: Any, reader_user_id: Any) -> bool:
    """The ``knowledge_page_get``/``_list`` owner rule for any other reader of pages.

    Another owner's page reads as missing; an unowned page is tenant-shared; a read
    without a user (operator, maintenance) is unscoped.
    """
    return not reader_user_id or not page_user_id or str(page_user_id) == str(reader_user_id)


def scrub_automatic_pages(records: list[dict[str, Any]], affected_cids: set[str] | None = None) -> list[dict[str, Any]]:
    """Remove derived plaintext and linked titles on source revocation/erasure.

    Preserve only opaque topic identity and assertion IDs for safe regeneration
    from surviving sources. Archived pages remain regeneration tombstones.
    """
    import hashlib
    import json

    automatic = [r for r in records if (r.get("maintenance") or {}).get("schema") == "mnemosyne.automatic-knowledge/v1"]
    affected = {r["page_id"] for r in automatic if affected_cids is None or
                set(r.get("source_evidence_cids") or []).intersection(affected_cids)}
    if not affected:
        return []
    if len(affected) < len(automatic):
        # Revocation travels from a topic to pages which name it. Visit each link once,
        # including cycles and paths shared across owners.
        backlinks: dict[str, list[dict[str, Any]]] = {}
        pending = []
        for page in automatic:
            if page["page_id"] in affected:
                pending.append(page["path"])
            else:
                for link in page["maintenance"].get("related_topics", []):
                    backlinks.setdefault(link.get("path"), []).append(page)
        while pending:
            for page in backlinks.pop(pending.pop(), ()):
                if page["page_id"] not in affected:
                    affected.add(page["page_id"])
                    pending.append(page["path"])
    result = []
    for original in automatic:
        if original["page_id"] not in affected:
            continue
        row = dict(original)
        meta = row["maintenance"]
        key = meta.get("topic_key")
        topic_hash = meta.get("topic_hash") or hashlib.sha256(json.dumps(
            key, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        row.update(title="Unavailable topic", content_markdown="", source_evidence_cids=[],
                   source_assertion_ids=[], source_observation_ids=[],
                   path="/".join(row["path"].split("/")[:2]) + "/unavailable-" + topic_hash[:12]
                        + "-" + hashlib.sha256(row["page_id"].encode()).hexdigest()[:8],
                   version=int(row.get("version", 1)) + 1, updated_at=dt_to_json(utc_now()))
        if row.get("status") not in {"archived", "retired"}:
            row["status"] = "stale"
        row["maintenance"] = {"schema": meta["schema"], "topic_hash": topic_hash,
                              "context": meta.get("context", {}), "claims": [], "related_topics": [],
                              "assertion_ids": meta.get("assertion_ids") or
                                  [c["assertion_id"] for c in meta.get("claims", [])]}
        result.append(copy.deepcopy(row))
    return result


def validate_knowledge_page_path(path: str) -> str:
    """Validate and normalize a hierarchical knowledge page path.

    Format: [folder/]*slug
    Allowed characters: lowercase alphanumeric, '-', '_', '/'
    Forbids: leading/trailing '/', consecutive '//', '.', '..'
    """
    if not isinstance(path, str):
        raise ValueError("Knowledge page path must be a string")
    normalized = path.strip().lower()
    if not normalized:
        raise ValueError("Knowledge page path cannot be empty")
    if len(normalized) > 512:
        raise ValueError(f"Knowledge page path exceeds 512 characters: {len(normalized)}")

    segments = normalized.split("/")
    if len(segments) > 10:
        raise ValueError(f"Knowledge page path exceeds maximum segment depth of 10: {len(segments)}")
    for segment in segments:
        if not segment:
            raise ValueError("Knowledge page path contains empty segments or consecutive slashes")
        if len(segment) > 64:
            raise ValueError(f"Knowledge page path segment exceeds 64 characters: {segment!r}")
        if segment in (".", ".."):
            raise ValueError(f"Knowledge page path cannot contain relative segments: {segment!r}")

    if not _PATH_REGEX.match(normalized):
        raise ValueError(
            f"Invalid knowledge page path {normalized!r}: must match pattern '^[a-z0-9_-]+(?:/[a-z0-9_-]+)*$'"
        )
    return normalized


@dataclass(slots=True)
class KnowledgePage:
    """Living knowledge page representing an evolving wiki-style topic synthesis."""

    tenant_id: str
    path: str
    title: str
    content_markdown: str
    branch: str = "main"
    page_id: str = field(default_factory=lambda: f"kp-{new_id()[:8]}")
    user_id: str = ""
    source_observation_ids: list[str] = field(default_factory=list)
    source_assertion_ids: list[str] = field(default_factory=list)
    source_evidence_cids: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    version: int = 1
    status: KnowledgePageStatus = "active"
    trust_tier: int = 0
    sensitivity: int = 0
    access_policy: dict[str, Any] = field(default_factory=dict)
    # Versioned derivation metadata belongs to this projection, never its ACL.
    maintenance: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        self.path = validate_knowledge_page_path(self.path)
        if not self.title or not isinstance(self.title, str):
            raise ValueError("Knowledge page title must be a non-empty string")

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_id": self.page_id,
            "tenant_id": self.tenant_id,
            "branch": self.branch,
            "user_id": self.user_id,
            "path": self.path,
            "title": self.title,
            "content_markdown": self.content_markdown,
            "source_observation_ids": list(self.source_observation_ids),
            "source_assertion_ids": list(self.source_assertion_ids),
            "source_evidence_cids": list(self.source_evidence_cids),
            "tags": list(self.tags),
            "version": self.version,
            "status": self.status,
            "trust_tier": self.trust_tier,
            "sensitivity": self.sensitivity,
            "access_policy": snapshot_value(self.access_policy),
            "maintenance": snapshot_value(self.maintenance),
            "created_at": dt_to_json(self.created_at),
            "updated_at": dt_to_json(self.updated_at),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> KnowledgePage:
        copy_data = dict(data)
        copy_data["access_policy"] = snapshot_value(data.get("access_policy") or {})
        for key in ("source_observation_ids", "source_assertion_ids", "source_evidence_cids", "tags"):
            copy_data[key] = list(data.get(key) or [])
        copy_data["maintenance"] = snapshot_value(data.get("maintenance") or {})
        copy_data["created_at"] = parse_dt(copy_data.get("created_at")) or utc_now()
        copy_data["updated_at"] = parse_dt(copy_data.get("updated_at")) or utc_now()
        return cls(**copy_data)


def verify_knowledge_page_acyclic_custody(
    page: KnowledgePage,
    engine: Any | None = None,
    branch: str = "main",
    *,
    get_observation: Any | None = None,
    get_evidence: Any | None = None,
    get_assertion: Any | None = None,
    **kwargs: Any,
) -> None:
    """Verify strict 3-layer Acyclic Custody for a KnowledgePage.

    A KnowledgePage can cite:
    - Layer 1: Observations (source_observation_ids)
    - Layer 1: Assertions (source_assertion_ids)
    - Layer 0: Raw Evidence (source_evidence_cids)

    A KnowledgePage can NEVER cite another KnowledgePage or MentalModel.
    All citations must resolve to live, un-erased Layer 0 evidence.
    """
    cids = knowledge_page_sources(page, engine, branch, get_observation=get_observation,
                                  get_assertion=get_assertion, get_evidence=get_evidence)
    for cid in cids:
        if get_evidence is not None:
            ev = get_evidence(cid)
        elif hasattr(engine, "get_evidence"):
            ev = engine.get_evidence(page.tenant_id, cid, branch=branch)
        elif hasattr(engine, "evidence_is_erased") and engine.evidence_is_erased(page.tenant_id, cid, branch):
            raise CustodyInvalidError(f"Source evidence CID {cid} has been erased.")
        else:
            continue
        if ev is None or _field_of(ev, "erased") or _field_of(ev, "retired_at") is not None:
            raise CustodyInvalidError(f"Source evidence CID {cid} is missing, erased, or retired.")


def _field_of(row: Any, name: str, default: Any = None) -> Any:
    return row.get(name, default) if isinstance(row, dict) else getattr(row, name, default)


def knowledge_page_sources(
    page: KnowledgePage, engine: Any, branch: str, *, get_observation=None, get_assertion=None, get_evidence=None,
) -> dict[str, None]:
    """Check citation types and referenced records before checking the distinct evidence ids."""
    all_sources = (
        list(page.source_evidence_cids)
        + list(page.source_observation_ids)
        + list(page.source_assertion_ids)
    )

    # 1. Prohibit forbidden source prefixes
    for s in all_sources:
        s_lower = str(s).lower()
        if s_lower.startswith(_FORBIDDEN_SOURCE_PREFIXES):
            raise AcyclicCustodyViolation(
                f"Knowledge page {page.path} violates acyclic custody: "
                f"cannot cite KnowledgePage or MentalModel ({s}) as source evidence."
            )

    if engine is None and get_observation is None and get_evidence is None and get_assertion is None:
        return {}

    def observation(oid: str) -> Any:
        if get_observation is not None:
            return get_observation(oid)
        if hasattr(engine, "observation_get"):
            return engine.observation_get(page.tenant_id, oid, branch=branch, validate_custody=False)
        if hasattr(engine, "get_observation_record"):
            return engine.get_observation_record(page.tenant_id, oid, branch)
        return engine(oid) if callable(engine) else None

    def assertion(aid: str) -> Any:
        if get_assertion is not None:
            return get_assertion(aid)
        if hasattr(engine, "get_assertion"):
            return engine.get_assertion(page.tenant_id, aid, branch)
        if hasattr(engine, "_get_projection_for_adapter"):
            return engine._get_projection_for_adapter(page.tenant_id, branch, "assertion", aid)
        return getattr(engine, "assertions", {}).get((page.tenant_id, aid, branch))

    # Check a source once even when multiple citations lead to the same evidence.
    cids = dict.fromkeys(page.source_evidence_cids)
    for kind, ids, load in (
        ("observation", page.source_observation_ids, observation),
        ("assertion", page.source_assertion_ids, assertion),
    ):
        for identifier in ids:
            row = load(identifier)
            if row is None:
                raise CustodyNotFoundError(f"Source {kind} {identifier} does not exist.")
            status = _field_of(row, "status")
            if status in ("retracted", "quarantined"):
                raise CustodyInvalidError(f"Source {kind} {identifier} is {status}.")
            sources = list(_field_of(row, "source_evidence_cids", []))
            sources.extend(_field_of(q, "cid") for q in _field_of(row, "proof_quotes", []))
            for cid in sources:
                if str(cid).lower().startswith(_FORBIDDEN_SOURCE_PREFIXES):
                    raise AcyclicCustodyViolation(f"Source {kind} {identifier} has invalid recursive source {cid}")
                cids[cid] = None

    return cids


def render_knowledge_page_markdown(
    page: KnowledgePage,
    engine: Any | None = None,
    branch: str = "main",
    *,
    include_frontmatter: bool = True,
    include_citations_ledger: bool = True,
    get_observation: Any | None = None,
    get_evidence: Any | None = None,
    **kwargs: Any,
) -> str:
    """Render a KnowledgePage into projected Markdown with frontmatter and citations ledger."""
    sections: list[str] = []

    # 1. Frontmatter
    if include_frontmatter:
        tag_lines = ""
        if page.tags:
            tag_lines = "\ntags:\n" + "\n".join(f'  - "{t}"' for t in page.tags)
        else:
            tag_lines = "\ntags: []"

        frontmatter = (
            f"---\n"
            f'id: "{page.page_id}"\n'
            f'type: "knowledge-page"\n'
            f'path: "{page.path}"\n'
            f'title: "{page.title}"\n'
            f"revision: {page.version}{tag_lines}\n"
            f'updated_at: "{dt_to_json(page.updated_at)}"\n'
            f"custody:\n"
            f'  status: "grounded"\n'
            f"  observations_count: {len(page.source_observation_ids)}\n"
            f"  assertions_count: {len(page.source_assertion_ids)}\n"
            f"  evidence_count: {len(page.source_evidence_cids)}\n"
            f"---"
        )
        sections.append(frontmatter)

    # 2. Main content
    body = page.content_markdown.strip() if page.content_markdown else ""
    if not body:
        body = EMPTY_PAGE_NOTICE
    sections.append(body)

    # 3. Grounding Ledger
    if include_citations_ledger:
        ledger_lines = ["## Sources & Grounding Ledger"]

        if page.source_observation_ids:
            ledger_lines.append("\n### Observations")
            for obs_id in page.source_observation_ids:
                obs = None
                if get_observation is not None:
                    obs = get_observation(obs_id)
                elif engine is not None and hasattr(engine, "observation_get"):
                    obs = engine.observation_get(page.tenant_id, obs_id, branch=branch, validate_custody=False)
                if obs is not None:
                    standing = getattr(obs, "standing", 0.51)
                    sources = getattr(obs, "independent_source_count", 1)
                    topic = getattr(obs, "topic", "General")
                    ledger_lines.append(
                        f"- **[obs:{obs_id}]**: *{topic}* (Standing: {standing:.2f}, Sources: {sources})"
                    )
                    for q in getattr(obs, "proof_quotes", []):
                        quote_text = getattr(q, "quote", "")
                        cid = getattr(q, "cid", "")
                        ledger_lines.append(f'  - Proof Quote: *"{quote_text}"* `[cid:{cid}]`')
                else:
                    ledger_lines.append(f"- **[obs:{obs_id}]**")

        if page.source_assertion_ids:
            ledger_lines.append("\n### Assertions")
            ledger_lines.extend(f"- **[assertion:{aid}]**" for aid in page.source_assertion_ids)

        if page.source_evidence_cids:
            ledger_lines.append("\n### Evidence")
            for cid in page.source_evidence_cids:
                ev = None
                if get_evidence is not None:
                    ev = get_evidence(cid)
                elif engine is not None and hasattr(engine, "get_evidence"):
                    ev = engine.get_evidence(page.tenant_id, cid, branch=branch)
                if ev is not None:
                    session = getattr(ev, "session_id", "default")
                    content_snippet = getattr(ev, "content", "")
                    if len(content_snippet) > 80:
                        content_snippet = content_snippet[:77] + "..."
                    ledger_lines.append(f"- **[cid:{cid}]**: Session `{session}`")
                    ledger_lines.append(f'  > "{content_snippet}"')
                else:
                    ledger_lines.append(f"- **[cid:{cid}]**")

        if not (page.source_observation_ids or page.source_assertion_ids or page.source_evidence_cids):
            ledger_lines.append("\n*No sources cited.*")

        sections.append("\n".join(ledger_lines))

    return "\n\n".join(sections)

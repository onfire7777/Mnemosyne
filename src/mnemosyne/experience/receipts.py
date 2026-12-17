"""Write-once records of what a decision had available."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field

ROUTE_OF_CHANNEL = {
    "lexical": "lexical",
    "lexical_bm25": "lexical",
    "postgres_fts": "lexical",
    "command_lexical": "lexical",
    "postgres_lexical_fallback": "lexical",
    "dense": "vector",
    "dense_hash": "vector",
    "dense_media": "vector",
    "vector": "vector",
    "postgres_pgvector": "vector",
    "postgres_dense_fallback": "vector",
    "graph_ppr": "graph",
    "postgres_graph_ppr": "graph",
    "command_graph_ppr": "graph",
    "passage_graph": "graph",
    "working_memory": "working",
    "prospective_memory": "prospective",
}


_canonical = json.JSONEncoder(sort_keys=True, separators=(",", ":"), allow_nan=False).encode


def digest(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def task_keys(tasks):
    """Batch the exact digest([kind, target, revision, task]) wire format."""
    # Keep JSON's escaping and item order. Encode each common part only once.
    tails = tuple(b"," + _canonical(task).encode() + b"]" for task in tasks)

    def keys(kind, target, revision):
        prefix = _canonical([kind, target, revision])[:-1].encode()
        return (hashlib.sha256(prefix + tail).hexdigest() for tail in tails)

    return keys


def reporting_references(items):
    """Give each served item its reporting field and an unambiguous receipt-local ID."""
    fields = {"item": "used_items", "lesson": "used_lessons", "skill": "used_skills",
              "procedure": "used_skills", "chunk": "used_skills"}
    occupied = {row["item_id"] for row in items}
    references = {}
    next_handle = 1
    for row in items:
        identifier = row["item_id"]
        field = fields.get(row["kind"])
        if not field or identifier in references:
            continue
        reference = row.get("reporting_reference", identifier)
        if reference == identifier and re.fullmatch(r"[0-9a-fA-F]{64}", identifier):
            while f"[M{next_handle}]" in occupied or f"M{next_handle}" in occupied:
                next_handle += 1
            reference = f"[M{next_handle}]"
            next_handle += 1
        references[identifier] = (field, reference)
    return references


def reporting_aliases(references):
    """Map both displayed [M1] and shorthand M1 to the same served ID."""
    aliases = {}
    for identifier, (_, reference) in references.items():
        if reference != identifier:
            aliases[reference] = aliases[reference[1:-1]] = identifier
    return aliases


def source_segment_id(tenant: str, user: str, session: str, actor: str, *, workspace=None, origin=None) -> str:
    """Keep the original turn address unless the workspace or source restricts reuse."""
    base = "learning:" + digest([tenant, user, session, actor])
    return base + ":scope:" + digest([workspace, origin]) if workspace or origin else base


@dataclass(frozen=True)
class ServedItem:
    kind: str
    item_id: str
    routes: tuple[str, ...]
    rank: int
    revision: int = 1


@dataclass(frozen=True)
class ContextReceipt:
    id: str
    tenant_id: str
    user_id: str
    session_id: str
    task_class: str
    prediction: float
    policy_version: str
    created_at: str
    turn_index: int
    items: tuple[ServedItem, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict:
        result = asdict(self)
        result["prediction_hash"] = digest(self.prediction)
        return result

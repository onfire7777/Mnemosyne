"""A provider-independent owner and durable SQLite store for personal MCP clients."""

from __future__ import annotations

import json
import os
import sys
from graphlib import CycleError, TopologicalSorter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from mnemosyne._file_lock import exclusive_file_lock
from mnemosyne.security import SessionIdentity, TrustTier
from mnemosyne.storage import _atomic_write_bytes

if TYPE_CHECKING:
    import sqlite3


def default_profile_path() -> Path:
    home = Path.home()
    if sys.platform == "darwin":
        data = home / "Library" / "Application Support"
    elif sys.platform == "win32":
        data = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    else:
        xdg = Path(os.environ.get("XDG_DATA_HOME", ""))
        data = xdg if xdg.is_absolute() else home / ".local" / "share"
    return data / "mnemosyne" / "profile.json"


def _identifier(value: object, label: str) -> str:
    if (not isinstance(value, str) or not value.strip() or value != value.strip()
            or not value.isprintable() or len(value) > 256):
        raise ValueError(f"Provide a nonempty printable {label} of at most 256 characters")
    return value


def _timezone(value: object, where: Path | str) -> str:
    from mnemosyne.retrieval import resolve_query_timezone

    try:
        resolve_query_timezone(value)  # type: ignore[arg-type]
    except ValueError as exc:
        raise ValueError(f"Invalid timezone for {where}: {exc}") from exc
    return value  # type: ignore[return-value]


@dataclass(frozen=True)
class SharedProfile:
    tenant_id: str
    user_id: str
    store: Path
    timezone: str | None = None  # the owner's IANA zone; a mutable setting, not identity

    @classmethod
    def load(cls, path: Path) -> SharedProfile:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ValueError(f"No shared profile at {path}. Run 'mneme profile init' first.") from exc
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            raise ValueError(f"Unsupported shared profile format at {path}")
        location = data.get("store")
        if not isinstance(location, str) or not Path(location).is_absolute():
            raise ValueError(f"The SQLite store in {path} must be an absolute directory path")
        zone = data.get("timezone")
        return cls(_identifier(data.get("tenant_id"), "tenant ID"),
                   _identifier(data.get("user_id"), "owner ID"), Path(location),
                   None if zone is None else _timezone(zone, path))

    def as_dict(self) -> dict:
        return {"version": 1, "tenant_id": self.tenant_id, "user_id": self.user_id,
                "store": str(self.store), **({"timezone": self.timezone} if self.timezone else {})}

    def session(self, agent: str) -> SessionIdentity:
        agent = _identifier(agent, "agent ID")
        return SessionIdentity(tenant_id=self.tenant_id, user_id=self.user_id, agent_id=agent,
                               role="agent", source_trust_tier=int(TrustTier.VERIFIED),
                               session_id=f"{agent}-{uuid4().hex}")


def bound_proposal_owner(engine: object, tenant_id: str, branch: str) -> str:
    """Provider proposals on a claimed SQLite namespace inherit its owner, keeping their system actor."""
    from mnemosyne.sqlite_engine import SqliteEngine

    if isinstance(engine, SqliteEngine):
        with engine._source_operation(tenant_id, branch, writable=False):
            row = engine._connect(tenant_id).execute(
                "SELECT value FROM meta WHERE key = 'shared_profile_owner'"
            ).fetchone()
            if row:
                return row[0]
    return "system"


def _validate_existing_evidence_owners(conn: sqlite3.Connection, tenant: str, owner: str) -> None:
    """Prove the custody of old system-authored proposal chains without rewriting their evidence."""
    from mnemosyne.consolidation import PROVIDER_PROPOSAL_SOURCE_TYPE
    from mnemosyne.retrieval import derived_source_cids

    conflict = "Existing records in this tenant belong to another owner or have unverifiable ownership."
    foreign = conn.execute(
        "SELECT branch, cid, user_id, actor, source_type, source_identity, content, metadata, trust_tier, capability_tags "
        "FROM evidence WHERE tenant_id = ? AND user_id <> ? AND user_id <> ''",
        (tenant, owner),
    )
    dependencies = {}
    for row in foreign:
        if (row["user_id"] != "system" or row["actor"] != "system" or row["source_type"] != PROVIDER_PROPOSAL_SOURCE_TYPE
                or row["trust_tier"] != int(TrustTier.UNTRUSTED_EXTERNAL)):
            raise ValueError(conflict)
        try:
            tags = json.loads(row["capability_tags"])
            metadata = json.loads(row["metadata"])
            body = json.loads(row["content"]) if row["content"] else None
        except (TypeError, ValueError) as exc:
            raise ValueError(conflict) from exc
        proposal = metadata.get("provider_proposal") if isinstance(metadata, dict) else None
        sources, valid = derived_source_cids({"metadata": metadata})
        custody_tags = ("provider-proposal", "derived-proposal", "data-only", "no-write-authority")
        if not isinstance(tags, list) or any(tag not in tags for tag in custody_tags):
            raise ValueError(conflict)
        if not isinstance(proposal, dict) or not isinstance(body, dict) or not valid or not sources:
            raise ValueError(conflict)
        shared_fields = ("version", "role", "strategy", "response", "request", "source_identity", "input_cids")
        if (body.get("kind") != "provider_proposal" or body.get("version") != 1
                or not str(row["source_identity"]).startswith("provider-proposal:")
                or row["source_identity"] != body.get("source_identity")
                or any(key not in body or body[key] != proposal.get(key) for key in shared_fields)
                or body["input_cids"] != sources or metadata.get("source_evidence_cids") != sources):
            raise ValueError(conflict)
        dependencies[(row["branch"], row["cid"])] = [(row["branch"], cid) for cid in sources]

    # Each edge resolves in the same tenant and branch. A cycle has no attributable root.
    try:
        ordered = TopologicalSorter(dependencies).static_order()
        for branch, cid in ordered:
            if (branch, cid) in dependencies:
                continue
            parent = conn.execute("SELECT user_id FROM evidence WHERE tenant_id=? AND branch=? AND cid=?",
                                  (tenant, branch, cid)).fetchone()
            if not parent or parent[0] != owner:
                raise ValueError(conflict)
    except CycleError as exc:
        raise ValueError(conflict) from exc


def bind_sqlite_owner(store: Path, tenant_id: str, user_id: str) -> None:
    """Reserve a personal tenant for one owner, across processes and OAuth reconfiguration."""
    from mnemosyne.sqlite_engine import SqliteEngine

    tenant_id = _identifier(tenant_id, "tenant ID")
    user_id = _identifier(user_id, "owner ID")
    engine = SqliteEngine(store)
    try:
        conn = engine._connect(tenant_id)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value FROM meta WHERE key = 'shared_profile_owner'").fetchone()
            if row and row[0] != user_id:
                raise ValueError("This SQLite tenant belongs to another profile owner. Use a separate tenant.")
            if not row:
                # Pre-profile stores have no binding. Refuse to attach another person's
                # records before publishing a tenant through an owner connection.
                for table, column in (("evidence", "user_id"), ("assertions", "user_id"),
                                      ("working_memory", "user_id"), ("observations", "user_id"),
                                      ("knowledge_pages", "user_id"), ("documents", "owner_id"),
                                      ("preferences", "record")):
                    current = "json_extract(record, '$.user_id')" if column == "record" else column
                    if table == "evidence":
                        _validate_existing_evidence_owners(conn, tenant_id, user_id)
                    elif conn.execute(f"SELECT 1 FROM {table} WHERE {current} <> ? AND {current} <> '' LIMIT 1",
                                    (user_id,)).fetchone():
                        raise ValueError("Existing records in this tenant belong to another owner. "
                                         "Use its original owner ID or choose a dedicated tenant.")
                    # These live in this tenant's file, so legacy CLI/maintenance writers
                    # also respect an explicitly claimed personal namespace.
                    incoming = "json_extract(NEW.record, '$.user_id')" if column == "record" else f"NEW.{column}"
                    for op, event in (("insert", "INSERT"), ("update", f"UPDATE OF {column}")):
                        conn.execute(f"""
                            CREATE TRIGGER shared_owner_{table}_{op} BEFORE {event} ON {table}
                            WHEN {incoming} <> '' AND {incoming} <>
                                 (SELECT value FROM meta WHERE key = 'shared_profile_owner')
                            BEGIN SELECT RAISE(ABORT, 'shared profile owner mismatch'); END
                        """)
                conn.execute("INSERT INTO meta(key, value) VALUES ('shared_profile_owner', ?)", (user_id,))
    finally:
        engine.close()


def initialize_profile(path: Path, *, tenant: str | None = None, user: str | None = None,
                       store: Path | None = None, timezone: str | None = None) -> SharedProfile:
    """Create once, and only reuse an existing descriptor if explicit choices agree."""
    path = path.expanduser().resolve()
    if timezone is not None:
        _timezone(timezone, "--timezone")
    requested_store = store.expanduser().resolve() if store is not None else None
    if requested_store == path:
        raise ValueError("The profile file and SQLite directory need separate paths")
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with exclusive_file_lock(path.with_name(path.name + ".lock"), timeout=10):
        if path.exists():
            profile = SharedProfile.load(path)
            if (tenant is not None and tenant != profile.tenant_id
                    or user is not None and user != profile.user_id
                    or requested_store is not None and requested_store != profile.store):
                raise ValueError(f"The existing profile at {path} has a different owner or store. "
                                 "Choose a separate --profile file for another memory space.")
            bind_sqlite_owner(profile.store, profile.tenant_id, profile.user_id)
            if timezone is not None and timezone != profile.timezone:
                # The owner's zone changes when they move; it never changes who owns the store.
                profile = replace(profile, timezone=timezone)
                _atomic_write_bytes(path, (json.dumps(profile.as_dict(), indent=2) + "\n").encode("utf-8"))
            return profile
        profile = SharedProfile(
            _identifier(tenant if tenant is not None else "personal", "tenant ID"),
            _identifier(user if user is not None else "owner", "owner ID"),
            requested_store or path.parent / (path.stem + ".data") / "memory",
            timezone,
        )
        if profile.store.exists() and not profile.store.is_dir():
            raise ValueError(f"SQLite store must be a directory: {profile.store}")
        bind_sqlite_owner(profile.store, profile.tenant_id, profile.user_id)
        _atomic_write_bytes(path, (json.dumps(profile.as_dict(), indent=2) + "\n").encode("utf-8"))
        return profile


def _clear_profile_vectors(engine: object, tenant_id: str) -> None:
    """Drop the tenant's text vectors (media vectors keep their own space) in one transaction."""
    with engine.embedding_transaction(tenant_id) as conn:
        conn.execute("UPDATE evidence SET embedding = NULL WHERE tenant_id = ? "
                     "AND json_extract(metadata, '$.media_embedding') IS NULL", (tenant_id,))
        for table in ("assertions", "observations", "preferences", "knowledge_pages"):
            conn.execute(f"UPDATE {table} SET embedding = NULL WHERE tenant_id = ?", (tenant_id,))
        conn.execute("DELETE FROM embedding_cache WHERE tenant_id = ?", (tenant_id,))


def enable_semantic_embeddings(profile: SharedProfile, model: str, provider: object) -> dict:
    """Re-embed the owner's memories into ``provider``'s space and pin the store to that space."""
    from dataclasses import replace

    from mnemosyne.retrieval import EMBEDDING_SPACE_FILE, LocalSimilarityReranker, embedding_space_id
    from mnemosyne.retrieval_maintenance import maintain_retrieval_index
    from mnemosyne.sqlite_engine import SqliteEngine

    space = {"provider": "fastembed", "model": model, "dims": provider.dims,
             "space_id": embedding_space_id(provider)}
    bind_sqlite_owner(profile.store, profile.tenant_id, profile.user_id)
    engine = SqliteEngine(profile.store)
    try:
        engine.adapters = replace(engine.adapters, embedding=provider,
                                  reranker=LocalSimilarityReranker(embedding_provider=provider))
        # Pin before clearing, so writers in any other space stop before the old vectors go.
        _atomic_write_bytes(profile.store / EMBEDDING_SPACE_FILE, (json.dumps(space, indent=2) + "\n").encode("utf-8"))
        _clear_profile_vectors(engine, profile.tenant_id)
        counters = ("indexed", "assertions_indexed", "observations_indexed", "preferences_indexed",
                    "knowledge_pages_indexed")
        reembedded = 0
        while True:
            report = maintain_retrieval_index(engine, profile.tenant_id, profile.user_id, limit=100)
            count = sum(report[key] for key in counters)
            reembedded += count
            if not count:
                break
        return {"embedding_space": space, "reembedded": reembedded, "pending": report["pending"],
                "errors": len(report["errors"])}
    finally:
        engine.close()


def disable_semantic_embeddings(profile: SharedProfile) -> dict:
    """Return the store to keyword + hashing retrieval without leaving model vectors behind."""
    from mnemosyne.retrieval import EMBEDDING_SPACE_FILE
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = SqliteEngine(profile.store)
    try:
        _clear_profile_vectors(engine, profile.tenant_id)
    finally:
        engine.close()
    (profile.store / EMBEDDING_SPACE_FILE).unlink(missing_ok=True)
    return {"embedding_space": None}

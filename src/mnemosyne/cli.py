"""Command line interface for the local Mnemosyne engine."""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import math
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime
from functools import partial
from hashlib import file_digest, sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib import error as urlerror, request as urlrequest
from urllib.parse import urljoin, urlsplit, urlunsplit
from uuid import UUID

from mnemosyne._compaction import compact_embedding_cache, compact_local_store, _is_sqlite_file
from mnemosyne._measurements import as_float, as_int, measurement
from mnemosyne.command_line import split_command

if TYPE_CHECKING:
    from cryptography import x509
    from mnemosyne.consolidation import (
        CandidateExtractor,
        EntityResolver,
        EvidenceSummarizer,
        LessonDistiller,
        ProcedureInducer,
    )
    from mnemosyne.engine import MemoryEngine
    from mnemosyne.gate import RegressionCase
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.media import MediaTextExtractor
    from mnemosyne.network_safety import ValidatedFetchUrl
    from mnemosyne.observability import MetricsRegistry
    from mnemosyne.parametric import ParametricTier
    from mnemosyne.postgres_runtime_state import PostgresRuntimeState
    from mnemosyne.provenance import C2paToolVerifier, ProvenanceTrustPolicy, SignedProvenanceVerifier
    from mnemosyne.queue import InProcessQueue, PostgresQueue, QueueWorker, SqliteQueue
    from mnemosyne.retrieval import CommandMediaEmbeddingProvider, RetrievalAdapters
    from mnemosyne.runtime_state import RuntimeState
    from mnemosyne.security import OidcAuthorizationPolicy, OidcJwtVerifier, SessionTokenVerifier
    from mnemosyne.storage import CommandKeyManager, JsonKeyManager, LocalObjectStore

DEPLOYMENT_SOAK_COMMANDS = {
    "belief-revision-check",
    "auth-ops-check",
    "calibration-tune",
    "forgetting-policy-check",
    "hosted-llm-check",
    "policy-ops-check",
    "privacy-ops-check",
    "provenance-ops-check",
    "provenance-trust-check",
    "provider-check",
    "retrieval-ops-check",
    "postgres-role-check",
    "idp-jwks-live-check",
    "idp-authz-policy-rollout-check",
    "tls-cert-check",
    "tls-lifecycle-ops-check",
    "tls-rotation-plan-check",
    "mcp-http-soak",
    "mcp-ops-check",
    "mcp-streamable-http-soak",
    "mcp-sse-soak",
    "consolidation-ops-check",
    "multimodal-ops-check",
    "ops-dashboard-check",
    "parametric-trainer-check",
    "worker-ops-check",
    "worker-run",
    "projection-recompute-once",
    "gate-suite-check",
    "ops-report",
}
DEPLOYMENT_SOAK_GLOBAL_OPTIONS = {
    "--backend",
    "--queue-backend",
    "--queue-tenant",
    "--object-store",
    "--parametric-artifact-store",
}
PRODUCTION_RELEASE_REQUIRED_COMMANDS = (
    "belief-revision-check",
    "auth-ops-check",
    "calibration-tune",
    "forgetting-policy-check",
    "hosted-llm-check",
    "policy-ops-check",
    "privacy-ops-check",
    "provenance-ops-check",
    "provenance-trust-check",
    "provider-check",
    "retrieval-ops-check",
    "postgres-role-check",
    "idp-jwks-live-check",
    "idp-authz-policy-rollout-check",
    "tls-cert-check",
    "tls-lifecycle-ops-check",
    "tls-rotation-plan-check",
    "mcp-http-soak",
    "mcp-ops-check",
    "mcp-streamable-http-soak",
    "consolidation-ops-check",
    "multimodal-ops-check",
    "gate-suite-check",
    "projection-recompute-once",
    "worker-run",
    "ops-dashboard-check",
    "parametric-trainer-check",
    "worker-ops-check",
    "ops-report",
)
PRODUCTION_RELEASE_REQUIRED_PROVIDER_CHECKS = (
    "embedding",
    "reranker",
    "retrieval_backends",
    "media_extractor",
    "media_embedding",
    "object_key_manager",
    "parametric",
    "candidate_extractor",
    "summarizer",
    "entity_resolver",
    "lesson_distiller",
    "skill_inducer",
    "oidc",
    "session_secret",
    "residency_policy",
)
PRODUCTION_RELEASE_LATENCY_PROVIDER_CHECKS = frozenset({"embedding", "reranker"})
PRODUCTION_RELEASE_MIN_LATENCY_SAMPLES = 3
POSTGRES_ROLE_CHECK_REQUIRED_CHECKS = (
    "app_role_safety",
    "app_group_membership",
    "app_destructive_writes_denied",
    "app_queue_drain_delete",
    "audit_log_append_only_app",
    "consolidator_role_safety",
    "consolidator_group_membership",
    "consolidator_sole_write",
    "audit_log_append_only_consolidator",
    "group_role_posture",
)
RELEASE_AUDIT_REQUIRED_OUTPUT_KEYS: dict[str, tuple[str, ...]] = {
    "belief-revision-check": ("fingerprint", "summary", "results", "findings"),
    "auth-ops-check": ("bundle", "requirements", "checks", "findings"),
    "calibration-tune": ("calibration", "threshold", "metrics", "failures"),
    "forgetting-policy-check": ("fingerprint", "summary", "results", "findings"),
    "hosted-llm-check": ("manifest", "required_roles", "checks", "findings"),
    "policy-ops-check": ("summary", "variants", "outcomes", "tripwires", "promotion", "findings"),
    "privacy-ops-check": ("bundle", "requirements", "checks", "findings"),
    "provenance-ops-check": ("bundle", "requirements", "checks", "findings"),
    "provenance-trust-check": ("suite", "required_case_ids", "checks", "findings"),
    "provider-check": ("manifest", "checks"),
    "retrieval-ops-check": ("bundle", "requirements", "checks", "findings"),
    "postgres-role-check": ("target", "requirements", "roles", "checks", "findings"),
    "idp-jwks-live-check": ("issuer", "audience", "jwks", "token", "identity"),
    "idp-authz-policy-rollout-check": ("rollout",),
    "tls-cert-check": ("target", "tls", "certificate", "checks"),
    "tls-lifecycle-ops-check": ("bundle", "requirements", "checks", "findings"),
    "tls-rotation-plan-check": ("config", "current", "candidate", "rotation", "checks"),
    "mcp-http-soak": ("target", "config", "health", "iterations", "summary"),
    "mcp-ops-check": ("bundle", "requirements", "checks", "findings"),
    "mcp-streamable-http-soak": ("target", "config", "health", "iterations", "summary"),
    "consolidation-ops-check": ("bundle", "requirements", "checks", "findings"),
    "multimodal-ops-check": ("bundle", "requirements", "checks", "findings"),
    "gate-suite-check": ("suite", "requirements", "failures"),
    "projection-recompute-once": ("queue", "enqueued_job", "job", "metrics"),
    "worker-run": ("worker", "summary", "queue", "cycles", "jobs", "metrics"),
    "ops-dashboard-check": ("mode", "source", "checks", "findings", "redaction"),
    "parametric-trainer-check": ("bundle", "requirements", "checks", "findings"),
    "worker-ops-check": ("bundle", "requirements", "checks", "findings", "redaction"),
    "ops-report": ("counts", "tripwires", "audit"),
}
RELEASE_AUDIT_BUNDLE_OPS_COMMANDS = frozenset(
    command
    for command, keys in RELEASE_AUDIT_REQUIRED_OUTPUT_KEYS.items()
    if {"bundle", "requirements", "checks", "findings"}.issubset(keys)
)
RELEASE_AUDIT_ALLOWED_EMPTY_OUTPUT_KEYS = frozenset({"failures", "findings"})
RELEASE_AUDIT_PLACEHOLDER_MARKERS = (
    "placeholder",
    "dummy",
    "todo",
    "tbd",
    "changeme",
    "change-me",
    "replace-me",
    "replace_me",
    "lorem ipsum",
)


def default_store() -> Path:
    return Path(os.environ.get("MNEME_STORE", ".mnemosyne/store.json"))


def default_backend() -> str:
    return os.environ.get("MNEME_BACKEND", "local")


def default_postgres_dsn() -> str | None:
    return os.environ.get("MNEMOSYNE_POSTGRES_DSN")


def default_object_store() -> str | None:
    return os.environ.get("MNEMOSYNE_OBJECT_STORE")


def _object_store_root(args: argparse.Namespace) -> Path:
    # payloads follow the store so every process sharing it finds them, whatever its cwd
    return Path(args.object_store or Path(args.store).expanduser().parent / "objects")


def default_object_store_encryption() -> str:
    return os.environ.get("MNEMOSYNE_OBJECT_STORE_ENCRYPTION", "none")


def default_object_key_store() -> str | None:
    return os.environ.get("MNEMOSYNE_OBJECT_KEY_STORE")


def default_object_key_provider() -> str:
    return os.environ.get("MNEMOSYNE_OBJECT_KEY_PROVIDER") or (
        "command" if os.environ.get("MNEMOSYNE_OBJECT_KEY_COMMAND") else "json"
    )


def default_object_key_command() -> str | None:
    return os.environ.get("MNEMOSYNE_OBJECT_KEY_COMMAND")


def default_allowed_residencies() -> list[str]:
    raw = os.environ.get("MNEMOSYNE_ALLOWED_RESIDENCIES", "local")
    return [item.strip() for item in raw.split(",") if item.strip()]


def default_allowed_residency_transfers() -> list[str]:
    raw = os.environ.get("MNEMOSYNE_ALLOWED_RESIDENCY_TRANSFERS", "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def env_flag(name: str, *, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def apply_session_identity(args: argparse.Namespace) -> None:
    from mnemosyne.security import SessionAuthError

    token = getattr(args, "session_token", None)
    if token:
        try:
            identity = _session_verifier_from_args(args).verify(token)
        except SessionAuthError as exc:
            raise SystemExit(f"session token denied: {exc}") from exc
        _bind_session_claim(args, "tenant", identity.tenant_id)
        _bind_session_claim(args, "user", identity.user_id)
        _bind_session_claim(args, "tenant_id", identity.tenant_id)
        _bind_session_claim(args, "user_id", identity.user_id)
        if hasattr(args, "cancelled_by"):
            # Mirror the MCP surface: the cancellation principal is the
            # authenticated user (default) or the authenticated agent.
            selected = args.cancelled_by or identity.user_id
            allowed = {identity.user_id}
            if identity.agent_id:
                allowed.add(identity.agent_id)
            if selected not in allowed:
                raise SystemExit(
                    "session cancelled_by mismatch: CLI value does not match authenticated session"
                )
            args.cancelled_by = selected
        if getattr(args, "command", "").startswith("working-"):
            if not identity.agent_id:
                raise SystemExit("working memory requires an authenticated agent identity")
            if not identity.session_id:
                raise SystemExit("working memory requires an authenticated session identifier")
            _bind_session_claim(args, "agent_id", identity.agent_id)
            _bind_session_claim(args, "session_id", identity.session_id)
        if hasattr(args, "role"):
            args.role = identity.role
        if hasattr(args, "source_trust_tier"):
            args.source_trust_tier = identity.source_trust_tier
        args.session_identity = identity
    _require_authorization_context(args)


def _session_verifier_from_args(args: argparse.Namespace) -> SessionTokenVerifier:
    from mnemosyne.security import SessionTokenVerifier, parse_session_revoke_list

    material, active_key_id = _session_material_from_args(args, purpose="--session-token")
    revoked_key_ids = parse_session_revoke_list(getattr(args, "session_revoked_key_ids", None))
    revoked_session_ids = parse_session_revoke_list(getattr(args, "session_revoked_ids", None))
    if isinstance(material, dict):
        return SessionTokenVerifier(
            material,
            active_key_id=active_key_id,
            revoked_key_ids=revoked_key_ids,
            revoked_session_ids=revoked_session_ids,
        )
    return SessionTokenVerifier(material, revoked_key_ids=revoked_key_ids, revoked_session_ids=revoked_session_ids)


def _session_signer_from_args(args: argparse.Namespace) -> SessionTokenVerifier:
    from mnemosyne.security import SessionTokenVerifier

    material, active_key_id = _session_material_from_args(args, purpose="session-exchange")
    if isinstance(material, dict):
        return SessionTokenVerifier(material, active_key_id=active_key_id)
    return SessionTokenVerifier(material)


def _session_material_from_args(
    args: argparse.Namespace,
    *,
    purpose: str,
) -> tuple[str | dict[str, str], str | None]:
    from mnemosyne.security import SessionAuthError, load_session_secret_command, parse_session_keyring

    keyring = parse_session_keyring(getattr(args, "session_keyring", None))
    secret = getattr(args, "session_secret", None)
    command = getattr(args, "session_secret_command", None)
    source_count = sum([bool(keyring), bool(secret), bool(command)])
    if source_count > 1:
        raise SessionAuthError(
            f"{purpose} requires at most one of --session-secret, --session-keyring, or --session-secret-command."
        )
    active_key_id = getattr(args, "session_key_id", None)
    if keyring:
        return keyring, active_key_id
    if secret:
        return secret, None
    if command:
        material, command_active_key_id = load_session_secret_command(
            command,
            timeout_seconds=float(getattr(args, "session_secret_command_timeout", 10.0)),
        )
        return material, active_key_id or command_active_key_id
    raise SessionAuthError(
        f"{purpose} requires --session-secret, --session-keyring, --session-secret-command, or MNEMOSYNE_SESSION_SECRET."
    )


def _bind_session_claim(args: argparse.Namespace, attr: str, value: str) -> None:
    if not hasattr(args, attr):
        return
    current = getattr(args, attr)
    if current is None or current == "":
        setattr(args, attr, value)
        return
    if str(current) != value:
        raise SystemExit(f"session {attr} mismatch: CLI value does not match authenticated session")


def _require_authorization_context(args: argparse.Namespace) -> None:
    from mnemosyne.security import SessionIdentity

    command = getattr(args, "command", None)
    if command in {
        "intention-schedule",
        "intention-update",
        "intention-cancel",
        "intention-evaluate",
        "intention-list",
        "working-seed",
        "working-query",
        "working-promote",
        "working-expire",
        "working-replace",
        "working-consolidate",
    } and not isinstance(getattr(args, "session_identity", None), SessionIdentity):
        raise SystemExit(f"{command} requires --session-token")
    if command not in {
        "confirm",
        "branch",
        "merge",
        "discard",
        "lesson-promote",
        "procedure-validate",
        "procedure-promote",
        "procedure-rollback",
        "parametric-propose",
        "parametric-evaluate",
        "parametric-rollback",
    }:
        return
    missing: list[str] = []
    if getattr(args, "role", None) is None:
        missing.append("--role")
    if getattr(args, "source_trust_tier", None) is None:
        missing.append("--source-trust-tier")
    if missing:
        joined = " and ".join(missing)
        raise SystemExit(f"{command} requires {joined} or --session-token.")


def load_retrieval_adapters(args: argparse.Namespace) -> RetrievalAdapters:
    from mnemosyne.retrieval import (
        CommandGraphRetriever,
        CommandLexicalRetriever,
        HashingEmbeddingProvider,
        HttpEmbeddingProvider,
        HttpReranker,
        LocalSimilarityReranker,
        RetrievalAdapters,
    )

    dims = 1024 if args.embedding_dims is None else int(args.embedding_dims)
    timeout = float(args.retrieval_timeout)
    evaluation_read_only = bool(getattr(args, "evaluation_read_only", False))
    if evaluation_read_only and (
        args.lexical_provider == "command" or args.graph_provider == "command"
    ):
        raise SystemExit(
            "evaluation read-only mode forbids command lexical/graph retrievers"
        )
    if args.embedding_provider == "http":
        if not args.embedding_url:
            raise SystemExit("HTTP embedding provider requires --embedding-url or MNEMOSYNE_EMBEDDING_URL.")
        embedding = HttpEmbeddingProvider(
            url=args.embedding_url,
            model=args.embedding_model,
            model_revision=args.embedding_model_revision,
            api_key=args.embedding_api_key,
            dims=dims,
            timeout_seconds=timeout,
            cache_size=0 if evaluation_read_only else int(args.embedding_cache_size),
            cache_path=None if evaluation_read_only else args.embedding_cache_path,
            cache_ttl_seconds=float(args.embedding_cache_ttl_seconds),
            cache_scope=args.embedding_cache_scope,
            extra_body_json=os.environ.get("MNEMOSYNE_EMBEDDING_EXTRA_BODY_JSON") or None,
            query_prefix=os.environ.get("MNEMOSYNE_EMBEDDING_QUERY_PREFIX", "query: "),
            document_prefix=os.environ.get("MNEMOSYNE_EMBEDDING_DOCUMENT_PREFIX", ""),
        )
    elif args.embedding_provider == "auto":
        from mnemosyne.quantized_vectors import discover_local_embedding_provider

        embedding = discover_local_embedding_provider(default_dims=dims)
        if isinstance(embedding, HttpEmbeddingProvider):
            # Discovery chooses the model identity/width; caller-owned cache
            # policy remains identical to the explicit HTTP path.
            embedding = replace(
                embedding,
                timeout_seconds=timeout,
                cache_size=0 if evaluation_read_only else int(args.embedding_cache_size),
                cache_path=None if evaluation_read_only else args.embedding_cache_path,
                cache_ttl_seconds=float(args.embedding_cache_ttl_seconds),
                cache_scope=args.embedding_cache_scope,
            )
    else:
        embedding = HashingEmbeddingProvider(dims=dims)

    if args.reranker_provider == "http":
        if not args.reranker_url:
            raise SystemExit("HTTP reranker provider requires --reranker-url or MNEMOSYNE_RERANKER_URL.")
        reranker = HttpReranker(
            url=args.reranker_url,
            model=args.reranker_model,
            api_key=args.reranker_api_key,
            timeout_seconds=timeout,
        )
    elif args.reranker_provider == "auto":
        from mnemosyne.quantized_vectors import discover_local_reranker

        reranker = discover_local_reranker(fallback_embedding=embedding)
        if isinstance(reranker, HttpReranker):
            reranker = replace(reranker, timeout_seconds=timeout)
    else:
        reranker = LocalSimilarityReranker(embedding_provider=embedding)

    lexical_retriever = None
    if args.lexical_provider == "command":
        if not args.lexical_command:
            raise SystemExit("command lexical provider requires --lexical-command or MNEMOSYNE_LEXICAL_COMMAND.")
        lexical_retriever = CommandLexicalRetriever(
            args.lexical_command,
            backend=args.lexical_backend,
            timeout_seconds=timeout,
        )

    graph_retriever = None
    if args.graph_provider == "command":
        if not args.graph_command:
            raise SystemExit("command graph provider requires --graph-command or MNEMOSYNE_GRAPH_COMMAND.")
        graph_retriever = CommandGraphRetriever(
            args.graph_command,
            backend=args.graph_backend,
            timeout_seconds=timeout,
        )

    passage_graph = None
    if getattr(args, "passage_index", None):
        from mnemosyne.passages import build_passage_graph

        if not args.passage_chat_model and not args.passage_embedding_url:
            raise SystemExit(
                "--passage-index needs --passage-chat-model, the OpenIE model it was built with, "
                "or --passage-embedding-url alone for an embeddings-only index."
            )
        if evaluation_read_only and not Path(args.passage_index).is_file():
            raise SystemExit("evaluation read-only mode needs an existing --passage-index file")
        key_env = args.passage_chat_api_key_env
        embedding_key_env = getattr(args, "passage_embedding_api_key_env", None)
        try:
            passage_graph = build_passage_graph(
                args.passage_index,
                extractor=args.passage_chat_model or "",
                chat_url=args.passage_chat_url,
                chat_api_key=os.environ.get(key_env) if key_env else None,
                reasoning_effort=args.passage_chat_reasoning_effort,
                embedding_url=args.passage_embedding_url,
                embedding_model=args.passage_embedding_model,
                embedding_api_key=os.environ.get(embedding_key_env) if embedding_key_env else None,
                embedding_dims=int(args.passage_embedding_dims),
                query_task=os.environ.get("MNEMOSYNE_PASSAGE_QUERY_TASK") or None,
                query_timeout_seconds=float(os.environ.get("MNEMOSYNE_PASSAGE_QUERY_TIMEOUT") or 0) or None,
                embedding_body=os.environ.get("MNEMOSYNE_PASSAGE_EMBEDDING_BODY") or None,
                recognition_filter=bool(args.passage_recognition_filter),
                rerank_top=int(args.passage_rerank_top),
                rerank_model=getattr(args, "passage_rerank_model", None),
                rerank_reasoning_effort=getattr(args, "passage_rerank_reasoning_effort", None),
                second_hop=bool(getattr(args, "passage_second_hop", False)),
                read_only=evaluation_read_only,
            )
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc

    return RetrievalAdapters(
        embedding=embedding,
        reranker=reranker,
        lexical_backend=args.lexical_backend,
        graph_backend=args.graph_backend,
        lexical_retriever=lexical_retriever,
        graph_retriever=graph_retriever,
        passage_graph=passage_graph,
    )


def max_ingest_bytes(args: argparse.Namespace) -> int:
    from mnemosyne.media_limits import DEFAULT_MAX_INGEST_BYTES, validate_byte_limit

    return validate_byte_limit(
        int(getattr(args, "max_ingest_bytes", DEFAULT_MAX_INGEST_BYTES)),
        name="max_ingest_bytes",
    )


def load_media_embedding_provider(args: argparse.Namespace) -> CommandMediaEmbeddingProvider | None:
    from mnemosyne.retrieval import CommandMediaEmbeddingProvider

    if args.media_embedding_provider == "command":
        if not args.media_embedding_command:
            raise SystemExit("command media embedding provider requires --media-embedding-command.")
        return CommandMediaEmbeddingProvider(
            args.media_embedding_command,
            dims=int(args.media_embedding_dims),
            timeout_seconds=float(args.media_embedding_timeout),
            max_media_bytes=max_ingest_bytes(args),
        )
    return None


def load_engine(args: argparse.Namespace) -> MemoryEngine:
    from mnemosyne.engine import LocalMemoryEngine

    if args.backend == "postgres":
        dsn = args.postgres_dsn
        if not dsn:
            raise SystemExit("Postgres backend requires --postgres-dsn or MNEMOSYNE_POSTGRES_DSN.")
        try:
            from mnemosyne.postgres_engine import PostgresEngine, PostgresUnavailableError
        except ImportError as exc:  # pragma: no cover - defensive for broken installs.
            raise SystemExit("Postgres backend requires mnemosyne-memory[postgres].") from exc
        try:
            return PostgresEngine(
                dsn,
                adapters=load_retrieval_adapters(args),
                require_safe_role=bool(getattr(args, "postgres_require_safe_role", False)),
            )
        except PostgresUnavailableError as exc:
            raise SystemExit(str(exc)) from exc
    if args.backend == "sqlite":
        from mnemosyne.sqlite_engine import SqliteEngine

        # --store doubles as the per-tenant SQLite root directory (one
        # <tenant>.db per tenant), mirroring how local/postgres read --store/DSN.
        engine: MemoryEngine = SqliteEngine(Path(args.store), adapters=load_retrieval_adapters(args))
    else:
        _hold_local_store(args)
        engine = LocalMemoryEngine(
            store_path=Path(args.store),
            adapters=load_retrieval_adapters(args),
            read_only=bool(getattr(args, "evaluation_read_only", False)),
        )
        lifetime = getattr(args, "engine_lifetime", None)
        if lifetime is not None:
            lifetime.callback(engine.close)
    if args.embedding_dims is None:
        from mnemosyne.retrieval import adopt_stored_embedding_dims

        adopt_stored_embedding_dims(engine)
    return engine


def load_provenance_verifier(args: argparse.Namespace) -> SignedProvenanceVerifier | C2paToolVerifier:
    from mnemosyne.provenance import C2paToolVerifier, SignedProvenanceVerifier

    if args.c2pa_tool:
        trust_policy = load_provenance_trust_policy(args)
        return C2paToolVerifier(
            tool_path=args.c2pa_tool,
            trust_policy=trust_policy,
            timeout_seconds=args.provenance_timeout,
        )
    return SignedProvenanceVerifier()


def load_provenance_trust_policy(args: argparse.Namespace) -> ProvenanceTrustPolicy:
    from mnemosyne.provenance import ProvenanceTrustPolicy

    trusted_issuers = [str(item).strip() for item in (args.trusted_provenance_issuer or []) if str(item).strip()]
    trusted_roots = [str(item).strip() for item in (args.trusted_provenance_root or []) if str(item).strip()]
    require_trusted_issuer = True
    require_trusted_root = False
    rules = ()
    policy_path = getattr(args, "provenance_trust_policy", None)
    if policy_path:
        policy_data = json.loads(Path(policy_path).read_text(encoding="utf-8"))
        policy = ProvenanceTrustPolicy.from_dict(policy_data)
        trusted_issuers.extend(policy.trusted_issuers)
        trusted_roots.extend(policy.trusted_roots)
        require_trusted_issuer = policy.require_trusted_issuer
        require_trusted_root = policy.require_trusted_root
        rules = policy.rules
    return ProvenanceTrustPolicy(
        trusted_issuers=tuple(dict.fromkeys(trusted_issuers)),
        trusted_roots=tuple(dict.fromkeys(trusted_roots)),
        require_trusted_issuer=require_trusted_issuer,
        require_trusted_root=require_trusted_root,
        rules=rules,
    )


def load_object_store(args: argparse.Namespace) -> LocalObjectStore:
    from mnemosyne.storage import (
        EncryptedLocalObjectStore,
        EncryptedS3ObjectStore,
        LocalObjectStore,
        S3ObjectStore,
        SeaweedS3Client,
        s3_config_from_env,
    )

    # Additive byte-backend selector. Default stays "local" so existing
    # /data/objects payloads are never stranded; "s3" externalizes the same
    # AES-GCM envelopes to SeaweedFS (identical encrypted/key_provider semantics).
    backend = getattr(args, "object_store_backend", "local") or "local"
    if backend == "s3":
        client = SeaweedS3Client(s3_config_from_env())
        if args.object_store_encryption == "aesgcm":
            return EncryptedS3ObjectStore(client, load_object_key_manager(args))
        return S3ObjectStore(client)
    if args.object_store_encryption == "aesgcm":
        return EncryptedLocalObjectStore(_object_store_root(args), load_object_key_manager(args))
    return LocalObjectStore(_object_store_root(args))


def load_object_key_manager(args: argparse.Namespace) -> JsonKeyManager | CommandKeyManager:
    from mnemosyne.storage import CommandKeyManager, JsonKeyManager

    if args.object_key_provider == "command":
        if not args.object_key_command:
            raise SystemExit("--object-key-provider command requires --object-key-command.")
        return CommandKeyManager(args.object_key_command, timeout_seconds=float(args.object_key_timeout))
    if args.object_key_provider != "json":
        raise SystemExit(f"Unsupported object key provider: {args.object_key_provider}")
    key_store = Path(args.object_key_store) if args.object_key_store else _object_store_root(args) / ".keys.json"
    return JsonKeyManager(key_store)


def load_media_extractor(args: argparse.Namespace) -> MediaTextExtractor:
    from mnemosyne.media import CommandMediaTextExtractor, EmbeddedMediaTextExtractor

    if args.media_extractor_command:
        return CommandMediaTextExtractor(
            args.media_extractor_command,
            timeout_seconds=float(args.media_extractor_timeout),
            max_media_bytes=max_ingest_bytes(args),
        )
    return EmbeddedMediaTextExtractor()


def _role_http_api_key(api_key_env: str | None) -> str | None:
    """Resolve an optional bearer token for a hosted role provider from the
    named environment variable (custody-managed, never inline)."""
    if not api_key_env:
        return None
    value = os.environ.get(api_key_env)
    if not value:
        raise SystemExit(f"role provider api key env {api_key_env} is not set")
    return value


def _load_role_provider(args: argparse.Namespace, name: str, command: type, http: type) -> Any:
    """All consolidation roles share endpoint selection and disclosure policy."""
    mode = getattr(args, f"{name}_provider")
    if mode not in ("command", "http"):
        return None
    option = "command" if mode == "command" else "url"
    endpoint = getattr(args, f"{name}_{option}")
    if not endpoint:
        flag = name.replace("_", "-")
        raise SystemExit(f"--{flag}-provider {mode} requires --{flag}-{option}.")
    key = {} if mode == "command" else {"api_key": _role_http_api_key(getattr(args, f"{name}_api_key_env", None))}
    provider = command if mode == "command" else http
    return provider(
        endpoint,
        timeout_seconds=float(getattr(args, f"{name}_timeout")),
        disclosure_policy=load_proposal_disclosure_policy(args),
        **key,
    )


def load_entity_resolver(args: argparse.Namespace) -> EntityResolver | None:
    from mnemosyne.consolidation import CommandEntityResolver, HttpEntityResolver

    return _load_role_provider(args, "entity_resolver", CommandEntityResolver, HttpEntityResolver)


def load_candidate_extractor(args: argparse.Namespace) -> CandidateExtractor | None:
    from mnemosyne.consolidation import CommandCandidateExtractor, HttpCandidateExtractor

    return _load_role_provider(args, "candidate_extractor", CommandCandidateExtractor, HttpCandidateExtractor)


def load_consolidation_summarizer(args: argparse.Namespace) -> EvidenceSummarizer | None:
    from mnemosyne.consolidation import CommandEvidenceSummarizer, HttpEvidenceSummarizer

    return _load_role_provider(args, "summarizer", CommandEvidenceSummarizer, HttpEvidenceSummarizer)


def load_lesson_distiller(args: argparse.Namespace) -> LessonDistiller | None:
    from mnemosyne.consolidation import CommandLessonDistiller, HttpLessonDistiller

    return _load_role_provider(args, "lesson_distiller", CommandLessonDistiller, HttpLessonDistiller)


def load_procedure_inducer(args: argparse.Namespace) -> ProcedureInducer | None:
    from mnemosyne.consolidation import CommandProcedureInducer, HttpProcedureInducer

    return _load_role_provider(args, "skill_inducer", CommandProcedureInducer, HttpProcedureInducer)


def load_proposal_disclosure_policy(args: argparse.Namespace):
    from mnemosyne.consolidation import ProviderDisclosurePolicy

    return ProviderDisclosurePolicy(
        endpoint_class=args.proposal_provider_class,
        retention=args.proposal_provider_retention,
        endpoint_region=args.proposal_provider_region or args.runtime_residency or "local",
        runtime_region=args.runtime_residency or "local",
        evidence_window_chars=getattr(args, "proposal_evidence_window_chars", 0),
    )


def load_parametric_tier(args: argparse.Namespace) -> ParametricTier:
    from mnemosyne.parametric import CommandParametricTrainer, ParametricArtifactStore, ParametricTier

    root = args.parametric_artifact_store
    if not root:
        store = Path(args.store).expanduser()
        root = store.with_suffix(store.suffix + ".parametric")
    trainer = None
    if args.parametric_provider == "command":
        if not args.parametric_command:
            raise SystemExit("--parametric-provider command requires --parametric-command.")
        trainer = CommandParametricTrainer(
            args.parametric_command,
            adapter_kind=args.parametric_adapter_kind,
            timeout_seconds=float(args.parametric_timeout),
        )
    elif args.parametric_provider != "local":
        raise SystemExit(f"Unsupported parametric provider: {args.parametric_provider}")
    return ParametricTier(ParametricArtifactStore(root), trainer=trainer)


def runtime_state_tenant(args: argparse.Namespace) -> str:
    return getattr(args, "tenant", None) or getattr(args, "queue_tenant", None) or "system"


def load_runtime_state(args: argparse.Namespace) -> RuntimeState | PostgresRuntimeState | None:
    if bool(getattr(args, "evaluation_read_only", False)) or bool(
        getattr(args, "disable_runtime_state", False)
    ):
        return None
    if args.backend == "postgres":
        dsn = args.postgres_dsn
        if not dsn:
            raise SystemExit("--backend postgres requires --postgres-dsn or MNEMOSYNE_POSTGRES_DSN.")
        from mnemosyne.postgres_runtime_state import PostgresRuntimeState

        return PostgresRuntimeState(
            dsn,
            tenant_id=runtime_state_tenant(args),
            require_safe_role=bool(getattr(args, "postgres_require_safe_role", False)),
        )
    from mnemosyne.runtime_state import RuntimeState

    _hold_local_store(args)
    return RuntimeState.from_store_path(Path(args.store), tenant_id=runtime_state_tenant(args))


def _local_store_lock(args: argparse.Namespace) -> Any:
    """The local JSON store's cross-process lock; nothing to hold on the other backends."""
    from contextlib import nullcontext

    from mnemosyne.engine import LocalMemoryEngine

    if args.backend != "local" or getattr(args, "evaluation_read_only", False):
        return nullcontext()
    return LocalMemoryEngine.store_lock(args.store)


def _hold_local_store(args: argparse.Namespace) -> None:
    """A one-shot command is one read-modify-write: lock the store from its first load until main() returns."""
    hold = getattr(args, "store_hold", None)
    if hold is not None:
        hold.enter_context(_local_store_lock(args))


def _local_store_stamps(args: argparse.Namespace) -> Any:
    """What a long-running command last saw of the local store and its runtime side file."""
    from mnemosyne.engine import _file_stamp

    if args.backend != "local":
        return None
    store = Path(args.store).expanduser()
    return _file_stamp(store), _file_stamp(store.with_suffix(store.suffix + ".runtime.json"))


def load_queue(
    args: argparse.Namespace,
    runtime_state: RuntimeState | PostgresRuntimeState | None = None,
) -> InProcessQueue | PostgresQueue | SqliteQueue:
    from mnemosyne.queue import InProcessQueue, PostgresQueue, SqliteQueue

    if args.queue_backend == "postgres":
        dsn = args.postgres_dsn
        if not dsn:
            raise SystemExit("--queue-backend postgres requires --postgres-dsn or MNEMOSYNE_POSTGRES_DSN.")
        tenant_id = runtime_state_tenant(args)
        return PostgresQueue(
            dsn,
            tenant_id=tenant_id,
            require_safe_role=bool(getattr(args, "postgres_require_safe_role", False)),
        )
    if args.queue_backend == "sqlite":
        # Durable per-tenant runtime_jobs table under the SQLite --store root.
        return SqliteQueue(Path(args.store), tenant_id=runtime_state_tenant(args))
    return runtime_state.load_queue() if runtime_state else InProcessQueue()


def queue_uses_runtime_state(args: argparse.Namespace) -> bool:
    return args.queue_backend == "local"


def load_tools(
    args: argparse.Namespace,
    ingestion_queue: InProcessQueue | PostgresQueue | None = None,
    runtime_state: RuntimeState | PostgresRuntimeState | None = None,
) -> MemoryTools:
    from mnemosyne.ingestion import IngestionPipeline
    from mnemosyne.mcp_tools import MemoryTools

    engine = load_engine(args)
    resolved_runtime_state = runtime_state if runtime_state is not None else load_runtime_state(args)
    ingestion = IngestionPipeline(
        engine,
        object_store=load_object_store(args),
        provenance_verifier=load_provenance_verifier(args),
        queue=ingestion_queue,
        allowed_residencies=tuple(default_allowed_residencies() if args.allowed_residency is None else args.allowed_residency),
        runtime_residency=args.runtime_residency,
        allowed_residency_transfers=tuple(args.allowed_residency_transfer),
        require_runtime_residency=args.require_runtime_residency,
        media_embedding_provider=load_media_embedding_provider(args),
        max_ingest_bytes=max_ingest_bytes(args),
    )
    tools = MemoryTools(
        engine,
        ingestion=ingestion,
        runtime_state=resolved_runtime_state,
        parametric=load_parametric_tier(args),
    )
    from mnemosyne.commitment_memory import default_source_timezone
    from mnemosyne.experience.integration import configure_learning

    # The CLI runs on the owner's machine: dated commitments resolve in its zone.
    configure_learning(engine, source_timezone=default_source_timezone())
    return tools


def gate_case_id(signature: str, query: str, expected_substring: str) -> str:
    digest = sha256(f"{signature}\0{query}\0{expected_substring}".encode("utf-8")).hexdigest()[:12]
    return f"gate-{digest}"


def json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, memoryview):
        return value.tobytes().hex()
    if isinstance(value, bytes):
        return value.hex()
    raise TypeError(f"Object of type {value.__class__.__name__} is not JSON serializable")


def emit(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, default=json_default))


def _oidc_verifier_components(
    args: argparse.Namespace,
) -> tuple[OidcJwtVerifier, dict[str, Any], OidcAuthorizationPolicy | None]:
    from mnemosyne.oidc_jwks import load_oidc_authorization_policy, load_oidc_jwks, oidc_jwks_loader
    from mnemosyne.security import OidcJwtVerifier

    allowed_internal_hosts = tuple(
        host.strip()
        for host in (getattr(args, "idp_allowed_internal_hosts", None) or "").split(",")
        if host.strip()
    )
    jwks_document = load_oidc_jwks(
        jwks=args.idp_jwks,
        jwks_file=args.idp_jwks_file,
        jwks_url=args.idp_jwks_url,
        allow_insecure_url=args.idp_allow_insecure_jwks_url,
        timeout=args.idp_timeout,
        max_bytes=args.idp_jwks_max_bytes,
        allowed_internal_hosts=allowed_internal_hosts,
    )
    policy = load_oidc_authorization_policy(
        policy=args.idp_authz_policy,
        policy_file=args.idp_authz_policy_file,
    )
    verifier = OidcJwtVerifier(
        jwks_document,
        issuer=args.idp_issuer,
        audience=args.idp_audience,
        tenant_claim=args.idp_tenant_claim,
        user_claim=args.idp_user_claim,
        role_claim=args.idp_role_claim,
        trust_claim=args.idp_trust_claim,
        session_id_claim=args.idp_session_id_claim,
        allowed_algorithms=tuple(args.idp_algorithm or os.environ.get("MNEMOSYNE_IDP_ALGORITHMS", "RS256,ES256").split(",")),
        leeway_seconds=args.idp_leeway_seconds,
        jwks_loader=oidc_jwks_loader(
            jwks=args.idp_jwks,
            jwks_file=args.idp_jwks_file,
            jwks_url=args.idp_jwks_url,
            allow_insecure_url=args.idp_allow_insecure_jwks_url,
            timeout=args.idp_timeout,
            max_bytes=args.idp_jwks_max_bytes,
            allowed_internal_hosts=allowed_internal_hosts,
        ),
        jwks_cache_ttl_seconds=args.idp_jwks_cache_ttl_seconds,
        refresh_on_unknown_kid=not args.idp_disable_refresh_on_unknown_kid,
        expected_kid_sha256=tuple(getattr(args, "idp_expected_kid_sha256", None) or ()),
        authorization_policy=policy,
    )
    return verifier, jwks_document, policy


def _idp_jwks_source(args: argparse.Namespace) -> dict[str, Any]:
    if args.idp_jwks_url:
        return {"kind": "url", "url": _display_url(args.idp_jwks_url)}
    if args.idp_jwks_file:
        return {"kind": "file", "path": str(args.idp_jwks_file)}
    if args.idp_jwks:
        return {"kind": "inline"}
    return {"kind": "unset"}


def cmd_session_exchange(args: argparse.Namespace) -> None:
    from mnemosyne.security import SessionAuthError, issue_session_from_oidc

    if not args.idp_token:
        raise SystemExit("session-exchange requires --idp-token or MNEMOSYNE_IDP_TOKEN")
    try:
        verifier, _jwks_document, _policy = _oidc_verifier_components(args)
        session_token, issued = issue_session_from_oidc(
            verifier=verifier,
            idp_token=args.idp_token,
            signer=_session_signer_from_args(args),
            max_ttl_seconds=args.session_max_ttl_seconds,
        )
    except SessionAuthError as exc:
        raise SystemExit(f"session exchange denied: {exc}") from exc
    emit(
        {
            "ok": True,
            "session_token": session_token,
            "identity": issued.to_payload(),
            "issuer": args.idp_issuer,
            "audience": args.idp_audience,
            "expires_at": issued.expires_at,
        }
    )


def cmd_recall_report(args: argparse.Namespace) -> None:
    from mnemosyne.hosts.deadlines import summarize_recall_telemetry

    print(json.dumps(summarize_recall_telemetry(args.state_dir, days=args.days), indent=2, sort_keys=True))


def cmd_idp_jwks_live_check(args: argparse.Namespace) -> None:
    from mnemosyne.security import SessionAuthError

    if not args.idp_token:
        raise SystemExit("idp-jwks-live-check requires --idp-token or MNEMOSYNE_IDP_TOKEN")
    started = time.monotonic()
    try:
        verifier, jwks_document, policy = _oidc_verifier_components(args)
        header, _payload, _signing_input, _signature = verifier._decode_compact_jwt(args.idp_token)
        identity = verifier.verify(args.idp_token)
        keys = jwks_document.get("keys") if isinstance(jwks_document, dict) else None
        if not isinstance(keys, list) or not keys:
            raise SessionAuthError("OIDC JWKS must include at least one key")
        now_ts = int(time.time())
        expires_in = identity.expires_at - now_ts if identity.expires_at is not None else None
        report: dict[str, Any] = {
            "ok": True,
            "latency_ms": round((time.monotonic() - started) * 1000, 3),
            "issuer": args.idp_issuer,
            "audience": args.idp_audience,
            "jwks": {
                "source": _idp_jwks_source(args),
                "key_count": len(keys),
                "allow_insecure_url": bool(args.idp_allow_insecure_jwks_url),
                "max_bytes": args.idp_jwks_max_bytes,
                "cache_ttl_seconds": args.idp_jwks_cache_ttl_seconds,
                "refresh_on_unknown_kid": not args.idp_disable_refresh_on_unknown_kid,
                "kid_pinning": {
                    "enabled": bool(verifier.expected_kid_sha256),
                    "pinned_kid_count": len(verifier.expected_kid_sha256),
                    "usable_key_count": len(verifier.keys_by_id),
                },
            },
            "token": {
                "configured": True,
                "alg": header.get("alg"),
                "kid_present": bool(header.get("kid")),
                "kid_sha256": sha256(str(header.get("kid") or "").encode("utf-8")).hexdigest()[:16]
                if header.get("kid")
                else None,
                "expires_in_seconds": expires_in,
                "session_id_present": bool(identity.session_id),
            },
            "identity": {
                "tenant_id": identity.tenant_id,
                "user_id_sha256": sha256(identity.user_id.encode("utf-8")).hexdigest()[:16],
                "role": identity.role,
                "source_trust_tier": identity.source_trust_tier,
            },
            "authz_policy_configured": policy is not None,
        }
        if policy is not None:
            report["authz_policy"] = policy.audit_summary()
        emit(report)
    except SessionAuthError as exc:
        emit(
            {
                "ok": False,
                "latency_ms": round((time.monotonic() - started) * 1000, 3),
                "issuer": args.idp_issuer,
                "audience": args.idp_audience,
                "jwks": {"source": _idp_jwks_source(args)},
                "token": {"configured": bool(args.idp_token)},
                "error": str(exc),
            }
        )
        raise SystemExit(1) from exc


def _ops_finding(code: str, message: str, *, case_id: str | None = None) -> dict[str, str]:
    finding: dict[str, str] = {"code": code, "message": message}
    if case_id:
        finding["case_id"] = case_id
    return finding


def _postgres_role_fingerprint(report: Mapping[str, Any]) -> str:
    stable = {
        "target": report.get("target"),
        "requirements": report.get("requirements"),
        "roles": report.get("roles"),
        "checks": report.get("checks"),
        "findings": report.get("findings"),
    }
    return sha256(json.dumps(stable, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _postgres_role_target(dsn: str) -> dict[str, Any]:
    """Describe a probe target without ever emitting the raw DSN.

    Key/value DSNs without a parseable host are treated as local so the
    non-local production gate fails closed rather than passing on ambiguity."""
    host = ""
    port: int | None = None
    dbname = ""
    if "://" in dsn:
        try:
            parsed = urlsplit(dsn)
            host = parsed.hostname or ""
            port = parsed.port
            dbname = (parsed.path or "").lstrip("/")
        except ValueError:
            host = ""
    else:
        for part in dsn.split():
            key, _, value = part.partition("=")
            if key == "host":
                host = value.strip("'\"")
            elif key == "port" and value.strip("'\"").isdigit():
                port = int(value.strip("'\""))
            elif key == "dbname":
                dbname = value.strip("'\"")
    lowered = host.lower()
    local = (
        not lowered
        or lowered in {"localhost", "::1", "[::1]"}
        or lowered.startswith("127.")
        or lowered.startswith("/")
    )
    return {
        "configured": True,
        "host": host or None,
        "port": port,
        "dbname": dbname or None,
        "local": local,
        "dsn_sha256": "sha256:" + sha256(dsn.encode("utf-8")).hexdigest(),
    }


def _probe_postgres_role_connection(
    conn: Any,
    *,
    expected_group: str,
    group_names: Sequence[str],
    audit_table: str,
) -> dict[str, Any]:
    """Live-probe one Postgres connection for role-separation posture.

    Answers the questions roles.sql requires an ops-check to prove: the
    session role is NOSUPERUSER/NOBYPASSRLS, maps onto the expected group,
    and holds exactly the destructive privileges the separation grants."""
    from mnemosyne.postgres_security import inspect_postgres_role

    role = inspect_postgres_role(conn)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s),
                   CASE WHEN EXISTS (SELECT 1 FROM pg_roles WHERE rolname = %s)
                        THEN pg_has_role(current_user, %s, 'member')
                        ELSE false END
            """,
            (expected_group, expected_group, expected_group),
        )
        group_row = cur.fetchone()
        cur.execute(
            """
            SELECT tablename,
                   has_table_privilege(current_user, 'public.' || quote_ident(tablename), 'DELETE'),
                   has_table_privilege(current_user, 'public.' || quote_ident(tablename), 'TRUNCATE'),
                   has_table_privilege(current_user, 'public.' || quote_ident(tablename), 'UPDATE')
            FROM pg_tables
            WHERE schemaname = 'public'
            ORDER BY tablename
            """
        )
        table_rows = cur.fetchall()
        cur.execute(
            "SELECT rolname, rolsuper, rolbypassrls, rolcanlogin FROM pg_roles WHERE rolname = ANY(%s)",
            (list(group_names),),
        )
        posture_rows = cur.fetchall()
    table_names = [str(row[0]) for row in table_rows]
    return {
        "current_user": role.current_user,
        "rolsuper": role.rolsuper,
        "rolbypassrls": role.rolbypassrls,
        "expected_group": expected_group,
        "group_exists": bool(group_row and group_row[0]),
        "group_member": bool(group_row and group_row[1]),
        "table_count": len(table_names),
        "table_names": table_names,
        "delete_tables": [str(row[0]) for row in table_rows if row[1]],
        "truncate_tables": [str(row[0]) for row in table_rows if row[2]],
        "audit_table_present": audit_table in table_names,
        "audit_update": any(bool(row[3]) for row in table_rows if str(row[0]) == audit_table),
        "audit_delete": any(bool(row[1]) for row in table_rows if str(row[0]) == audit_table),
        "audit_truncate": any(bool(row[2]) for row in table_rows if str(row[0]) == audit_table),
        "groups": {
            str(row[0]): {
                "rolsuper": bool(row[1]),
                "rolbypassrls": bool(row[2]),
                "rolcanlogin": bool(row[3]),
            }
            for row in posture_rows
        },
    }


def cmd_postgres_role_check(args: argparse.Namespace) -> None:
    started = time.monotonic()
    if not args.app_dsn:
        raise SystemExit("postgres-role-check requires --app-dsn or MNEMOSYNE_POSTGRES_DSN")
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - exercised only without the postgres extra.
        raise SystemExit("postgres-role-check requires the postgres extra (psycopg)") from exc

    group_names: tuple[str, ...] = (
        args.expected_app_group,
        args.expected_consolidator_group,
        args.readonly_group,
    )
    findings: list[dict[str, str]] = []
    checks: list[dict[str, Any]] = []
    roles: dict[str, Any] = {}
    target: dict[str, Any] = {
        "app": _postgres_role_target(args.app_dsn),
        "consolidator": _postgres_role_target(args.consolidator_dsn)
        if args.consolidator_dsn
        else {"configured": False},
    }

    def add(code: str, message: str) -> None:
        findings.append(_ops_finding(code, message))

    def check(name: str, ok: bool, message: str, **details: Any) -> None:
        checks.append({"name": name, "ok": bool(ok), **details})
        if not ok:
            add(f"{name}_failed", message)

    probes: dict[str, dict[str, Any] | None] = {"app": None, "consolidator": None}
    for label, dsn, expected_group in (
        ("app", args.app_dsn, args.expected_app_group),
        ("consolidator", args.consolidator_dsn, args.expected_consolidator_group),
    ):
        if not dsn:
            continue
        if target[label].get("local") and not args.allow_localhost:
            add(
                "postgres_role_target_local",
                f"{label} DSN targets a local host; production role probes must be non-local",
            )
        try:
            with psycopg.connect(dsn, autocommit=True, connect_timeout=args.connect_timeout) as conn:
                probes[label] = _probe_postgres_role_connection(
                    conn,
                    expected_group=expected_group,
                    group_names=group_names,
                    audit_table=args.audit_table,
                )
        except Exception as exc:  # noqa: BLE001 - live probes must fail closed with evidence.
            add("postgres_role_probe_failed", f"{label} role probe failed: {exc}")

    app = probes["app"]
    if app is not None:
        roles["app"] = {
            key: app[key]
            for key in ("current_user", "rolsuper", "rolbypassrls", "expected_group", "group_exists", "group_member")
        }
        check(
            "app_role_safety",
            not app["rolsuper"] and not app["rolbypassrls"],
            "app role must be NOSUPERUSER and NOBYPASSRLS",
            current_user=app["current_user"],
            rolsuper=app["rolsuper"],
            rolbypassrls=app["rolbypassrls"],
        )
        check(
            "app_group_membership",
            app["group_exists"] and app["group_member"],
            f"app role must be a member of {args.expected_app_group}",
            expected_group=args.expected_app_group,
        )
        allowed_app_delete = {
            name.strip()
            for name in str(getattr(args, "app_fk_cascade_delete_tables", "") or "").split(",")
            if name.strip()
        }
        app_delete_outside_cascade = sorted(set(app["delete_tables"]) - allowed_app_delete)
        check(
            "app_destructive_writes_denied",
            not app_delete_outside_cascade and not app["truncate_tables"],
            # roles.sql grants the app role DELETE on exactly the ON DELETE CASCADE
            # foreign-key targets (justifications, contradictions, mental_models,
            # entity_aliases), which PostgreSQL
            # executes as the table owner (mnemosyne_app), plus runtime_jobs, the operational
            # queue a worker drains; the hard-delete boundary is RLS + the capability layer.
            # DELETE on any other table, and all TRUNCATE, remain forbidden.
            "app role must not hold DELETE (outside the documented FK-cascade targets) "
            "or TRUNCATE on any public table",
            delete_table_count=len(app["delete_tables"]),
            delete_tables_outside_fk_cascade=app_delete_outside_cascade,
            allowed_fk_cascade_delete_tables=sorted(allowed_app_delete),
            truncate_table_count=len(app["truncate_tables"]),
        )
        check(
            "app_queue_drain_delete",
            "runtime_jobs" not in app["table_names"] or "runtime_jobs" in app["delete_tables"],
            "app role must hold DELETE on runtime_jobs to finish queue jobs (re-apply infra/postgres/roles.sql)",
        )
        check(
            "audit_log_append_only_app",
            app["audit_table_present"]
            and not app["audit_update"]
            and not app["audit_delete"]
            and not app["audit_truncate"],
            f"app role must not hold UPDATE/DELETE/TRUNCATE on {args.audit_table}",
            audit_table=args.audit_table,
        )
        groups = app["groups"]
        roles["groups"] = groups
        check(
            "group_role_posture",
            all(
                name in groups
                and not groups[name]["rolsuper"]
                and not groups[name]["rolbypassrls"]
                and not groups[name]["rolcanlogin"]
                for name in group_names
            ),
            "group roles must exist as NOLOGIN NOSUPERUSER NOBYPASSRLS",
            expected_groups=list(group_names),
        )
    else:
        add("postgres_role_app_probe_missing", "app DSN probe did not produce role evidence")

    consolidator = probes["consolidator"]
    if consolidator is not None:
        roles["consolidator"] = {
            key: consolidator[key]
            for key in ("current_user", "rolsuper", "rolbypassrls", "expected_group", "group_exists", "group_member")
        }
        check(
            "consolidator_role_safety",
            not consolidator["rolsuper"] and not consolidator["rolbypassrls"],
            "consolidator role must be NOSUPERUSER and NOBYPASSRLS",
            current_user=consolidator["current_user"],
            rolsuper=consolidator["rolsuper"],
            rolbypassrls=consolidator["rolbypassrls"],
        )
        check(
            "consolidator_group_membership",
            consolidator["group_exists"] and consolidator["group_member"],
            f"consolidator role must be a member of {args.expected_consolidator_group}",
            expected_group=args.expected_consolidator_group,
        )
        zero_delete_tables = {
            name.strip()
            for name in str(getattr(args, "zero_delete_tables", "observations,knowledge_pages") or "").split(",")
            if name.strip()
        }
        table_names = set(consolidator.get("table_names", []))
        zero_delete_present = zero_delete_tables.intersection(table_names)
        deletable = set(consolidator["delete_tables"])
        zero_delete_leaks = deletable.intersection(zero_delete_tables)
        expected_deletable_min = (
            consolidator["table_count"]
            - (1 if consolidator["audit_table_present"] else 0)
            - len(zero_delete_present)
        )
        check(
            "consolidator_sole_write",
            consolidator["table_count"] > 0
            and args.audit_table not in deletable
            and not zero_delete_leaks
            and len(deletable) >= expected_deletable_min,
            "consolidator role must hold DELETE on every public table except the audit log and zero-delete tables",
            delete_table_count=len(deletable),
            table_count=consolidator["table_count"],
            zero_delete_tables=sorted(zero_delete_present),
        )
        check(
            "audit_log_append_only_consolidator",
            consolidator["audit_table_present"]
            and not consolidator["audit_update"]
            and not consolidator["audit_delete"]
            and not consolidator["audit_truncate"],
            f"consolidator role must not hold UPDATE/DELETE/TRUNCATE on {args.audit_table}",
            audit_table=args.audit_table,
        )
    elif args.consolidator_dsn:
        add("postgres_role_consolidator_probe_missing", "consolidator DSN probe did not produce role evidence")
    else:
        add(
            "postgres_role_consolidator_dsn_missing",
            "consolidator DSN is required for sole-write evidence "
            "(--consolidator-dsn or MNEMOSYNE_POSTGRES_CONSOLIDATOR_DSN)",
        )

    report: dict[str, Any] = {
        "ok": not findings,
        "latency_ms": round((time.monotonic() - started) * 1000, 3),
        "target": target,
        "requirements": {
            "allow_localhost": bool(args.allow_localhost),
            "expected_app_group": args.expected_app_group,
            "expected_consolidator_group": args.expected_consolidator_group,
            "readonly_group": args.readonly_group,
            "audit_table": args.audit_table,
        },
        "roles": roles,
        "checks": checks,
        "findings": findings,
    }
    report["fingerprint"] = _postgres_role_fingerprint(report)
    report["expected_fingerprint_present"] = bool(args.expected_fingerprint)
    if args.expected_fingerprint and args.expected_fingerprint.strip().lower() != report["fingerprint"]:
        report["ok"] = False
        report["findings"].append(
            _ops_finding("fingerprint_mismatch", "postgres-role-check report fingerprint mismatch")
        )
    emit(report)
    if not report["ok"]:
        raise SystemExit(1)


def cmd_idp_authz_policy_check(args: argparse.Namespace) -> None:
    from mnemosyne.oidc_jwks import load_oidc_authorization_policy
    from mnemosyne.security import SessionAuthError

    try:
        policy = load_oidc_authorization_policy(
            policy=args.idp_authz_policy,
            policy_file=args.idp_authz_policy_file,
        )
    except SessionAuthError as exc:
        raise SystemExit(f"idp authz policy denied: {exc}") from exc
    if policy is None:
        raise SystemExit("idp-authz-policy-check requires --idp-authz-policy or --idp-authz-policy-file")
    emit({"ok": True, "policy": policy.audit_summary()})


def _load_required_oidc_authz_policy(
    *,
    label: str,
    policy: str | None,
    policy_file: str | None,
) -> OidcAuthorizationPolicy:
    from mnemosyne.oidc_jwks import load_oidc_authorization_policy
    from mnemosyne.security import SessionAuthError

    try:
        loaded = load_oidc_authorization_policy(policy=policy, policy_file=policy_file)
    except SessionAuthError as exc:
        raise SystemExit(f"{label} idp authz policy denied: {exc}") from exc
    if loaded is None:
        raise SystemExit(f"{label} idp authz policy is required")
    return loaded


def _require_expected_policy_fingerprint(*, label: str, expected: str | None, actual: str) -> None:
    if not expected:
        raise SystemExit(f"{label} expected fingerprint is required")
    if expected.strip().lower() != actual:
        raise SystemExit(f"{label} fingerprint mismatch")


def _policy_rule_names(summary: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    for rule in summary.get("rules", []):
        if isinstance(rule, Mapping) and rule.get("name"):
            names.add(str(rule["name"]))
    return names


def _policy_diff_summary(
    current: OidcAuthorizationPolicy,
    candidate: OidcAuthorizationPolicy,
    *,
    current_summary: Mapping[str, Any],
    candidate_summary: Mapping[str, Any],
) -> dict[str, Any]:

    current_rules = current.canonical_mapping()["rules"]
    candidate_rules = candidate.canonical_mapping()["rules"]
    compared_rules = min(len(current_rules), len(candidate_rules))
    changed_rule_indexes = [
        index
        for index in range(compared_rules)
        if current_rules[index] != candidate_rules[index]
    ]
    current_names = _policy_rule_names(current_summary)
    candidate_names = _policy_rule_names(candidate_summary)
    return {
        "fingerprint_changed": current_summary["fingerprint"] != candidate_summary["fingerprint"],
        "allowed_client_ids_count_delta": int(candidate_summary["allowed_client_ids_count"])
        - int(current_summary["allowed_client_ids_count"]),
        "client_id_claims_changed": list(current_summary["client_id_claims"]) != list(candidate_summary["client_id_claims"]),
        "rule_count_delta": int(candidate_summary["rule_count"]) - int(current_summary["rule_count"]),
        "roles_added": sorted(set(candidate_summary["roles"]) - set(current_summary["roles"])),
        "roles_removed": sorted(set(current_summary["roles"]) - set(candidate_summary["roles"])),
        "source_trust_tiers_added": sorted(set(candidate_summary["source_trust_tiers"]) - set(current_summary["source_trust_tiers"])),
        "source_trust_tiers_removed": sorted(set(current_summary["source_trust_tiers"]) - set(candidate_summary["source_trust_tiers"])),
        "named_rules_added": sorted(candidate_names - current_names),
        "named_rules_removed": sorted(current_names - candidate_names),
        "changed_rule_indexes": changed_rule_indexes,
    }


def _load_policy_simulations(path: str | None) -> list[Mapping[str, Any]]:
    if not path:
        return []
    try:
        loaded = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"simulation file denied: {exc}") from exc
    if not isinstance(loaded, list):
        raise SystemExit("simulation file must contain a JSON array")
    simulations: list[Mapping[str, Any]] = []
    for index, item in enumerate(loaded):
        if not isinstance(item, Mapping):
            raise SystemExit(f"simulation {index} must be a JSON object")
        if not isinstance(item.get("payload"), Mapping):
            raise SystemExit(f"simulation {index} requires object payload")
        if not item.get("tenant_id") or not item.get("user_id"):
            raise SystemExit(f"simulation {index} requires tenant_id and user_id")
        simulations.append(item)
    return simulations


def _policy_authorization_outcome(policy: OidcAuthorizationPolicy, simulation: Mapping[str, Any]) -> dict[str, Any]:
    from mnemosyne.security import SessionAuthError

    expires_at = simulation.get("expires_at")
    session_id = simulation.get("session_id")
    try:
        identity = policy.authorize(
            simulation["payload"],  # type: ignore[arg-type]
            tenant_id=str(simulation["tenant_id"]),
            user_id=str(simulation["user_id"]),
            expires_at=int(expires_at) if expires_at is not None else None,
            session_id=str(session_id) if session_id is not None else None,
            now=int(simulation["now"]) if simulation.get("now") is not None else None,
        )
    except SessionAuthError as exc:
        return {"authorized": False, "error": str(exc)}
    return {
        "authorized": True,
        "role": identity.role,
        "source_trust_tier": identity.source_trust_tier,
        "capabilities": list(identity.capabilities),
    }


def _policy_simulation_report(
    current: OidcAuthorizationPolicy,
    candidate: OidcAuthorizationPolicy,
    simulations: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:

    report: list[dict[str, Any]] = []
    for index, simulation in enumerate(simulations):
        current_outcome = _policy_authorization_outcome(current, simulation)
        candidate_outcome = _policy_authorization_outcome(candidate, simulation)
        report.append(
            {
                "index": index,
                "current": current_outcome,
                "candidate": candidate_outcome,
                "changed": current_outcome != candidate_outcome,
            }
        )
    return report


def cmd_idp_authz_policy_rollout_check(args: argparse.Namespace) -> None:
    current = _load_required_oidc_authz_policy(
        label="current",
        policy=args.current_idp_authz_policy,
        policy_file=args.current_idp_authz_policy_file,
    )
    candidate = _load_required_oidc_authz_policy(
        label="candidate",
        policy=args.candidate_idp_authz_policy,
        policy_file=args.candidate_idp_authz_policy_file,
    )
    current_summary = current.audit_summary()
    candidate_summary = candidate.audit_summary()
    _require_expected_policy_fingerprint(
        label="current",
        expected=args.expected_current_fingerprint,
        actual=str(current_summary["fingerprint"]),
    )
    _require_expected_policy_fingerprint(
        label="candidate",
        expected=args.expected_candidate_fingerprint,
        actual=str(candidate_summary["fingerprint"]),
    )
    simulations = _policy_simulation_report(current, candidate, _load_policy_simulations(args.simulation_file))
    simulation_change_count = sum(1 for item in simulations if item["changed"])
    rollout = {
        "current": current_summary,
        "candidate": candidate_summary,
        "diff": _policy_diff_summary(
            current,
            candidate,
            current_summary=current_summary,
            candidate_summary=candidate_summary,
        ),
        "simulation_change_count": simulation_change_count,
        "simulations": simulations,
    }
    if simulation_change_count and not args.allow_simulation_changes:
        emit(
            {
                "ok": False,
                "error": "simulation authorization changes require --allow-simulation-changes",
                "rollout": rollout,
            }
        )
        raise SystemExit(1)
    emit({"ok": True, "rollout": rollout})


#: CLI commands whose name differs from the MCP tool they run, mapped to that
#: tool's own hyphenated name, which is accepted as an alias. With these, every
#: tool in ``mcp_tools.TOOL_SPEC`` is reachable as ``mneme <tool-name>``.
MCP_TOOL_COMMAND_ALIASES: dict[str, str] = {
    "assert": "assert-fact",
    "intention-schedule": "schedule-intention",
    "intention-cancel": "cancel-intention",
    "intention-update": "update-intention",
    "intention-evaluate": "evaluate-intentions",
    "intention-list": "list-intentions",
}
_CANONICAL_COMMAND: dict[str, str] = {alias: command for command, alias in MCP_TOOL_COMMAND_ALIASES.items()}


def _tool_arguments(args: argparse.Namespace, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Apply verified claims before dispatch, including each row in a batch."""
    if (identity := getattr(args, "session_identity", None)) is not None:
        from mnemosyne.mcp_tools import bind_tool_session

        return bind_tool_session(name, arguments, identity)
    return arguments


def _invoke_tool(tools: MemoryTools, name: str, args: argparse.Namespace, /, **arguments: Any) -> Any:
    return getattr(tools, name)(**_tool_arguments(args, name, arguments))


def _tool_command(name: str, /, *fields: str, _scope: Callable | None = None, **bindings) -> Callable:
    """Declare CLI fields explicitly. A binding names a different flag or decodes its value.

    Never forward the entire namespace. It can contain credentials, global
    configuration and transport state unrelated to the requested operation.
    """
    sources = {field: field for field in fields}
    decoders = {}
    for key, source in bindings.items():
        if isinstance(source, str):
            sources[key] = source
        else:
            decoders[key] = source

    def run(args: argparse.Namespace) -> None:
        tools = load_tools(args)
        arguments = _scope(args) if _scope else {}
        for key, field in sources.items():
            arguments[key] = getattr(args, field)
        for key, decode in decoders.items():
            arguments[key] = decode(args)
        emit(_invoke_tool(tools, name, args, **arguments))

    command = name.replace("_", "-")
    run.__name__ = run.__qualname__ = "cmd_" + _CANONICAL_COMMAND.get(command, command).replace("-", "_")
    return run


def _read_context_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "role": getattr(args, "role", "reader"),
        "user_id": getattr(args, "user", None),
        "max_sensitivity": getattr(args, "max_sensitivity", None),
        "capability_tags": getattr(args, "capability_tag", None) or None,
        "purpose": getattr(args, "purpose", None),
        "residency": getattr(args, "residency", None),
        "region": getattr(args, "region", None),
        "break_glass": bool(getattr(args, "break_glass", False)),
        "lawful_basis": getattr(args, "lawful_basis", None),
    }


def _capture_metadata(args: argparse.Namespace) -> dict[str, Any] | None:
    """Evidence metadata for ``capture``: ``--metadata`` plus the episode fields.

    The episode fields come from ``--session-id``/``--turn-index`` and win over a
    same-named key in ``--metadata``, so a turn cannot be labelled with one
    session and filed under another.
    """

    from mnemosyne.answering import episode_metadata

    metadata = _json_object_arg(getattr(args, "metadata", None), "--metadata")
    if args.session_id is not None or args.turn_index is not None:
        if args.session_id is None or args.turn_index is None or args.source_identity is None:
            raise ValueError("episode capture requires --session-id, --source-identity, and --turn-index")
        metadata = {
            **(metadata or {}),
            **episode_metadata(
                session_id=args.session_id,
                source_identity=args.source_identity,
                turn_index=args.turn_index,
            ),
        }
    return metadata

cmd_capture = _tool_command(
    "capture", "actor", "source_type", "source_identity", "session_id", "content", "branch", "trust_tier",
    tenant_id="tenant", user_id="user",
    metadata=_capture_metadata,
    mirror_turn=lambda args: getattr(args, "mirror_turn", False),
    mentioned_at=lambda args: getattr(args, "mentioned_at", None),
    fresh_user_statement=lambda args: getattr(args, "fresh_user_statement", False),
)


def _working_scope(args: argparse.Namespace) -> dict[str, str]:
    return {
        "tenant_id": args.tenant,
        "session_id": args.session_id,
        "user_id": args.user,
        "agent_id": args.agent_id,
        "task_id": args.task_id,
        "branch": args.branch,
    }

cmd_working_seed = _tool_command(
    "working_seed", "kind", "content", "ttl_seconds", "created_at", "role", "source_trust_tier", "item_id",
    _scope=_working_scope, evidence_ids="evidence_cid",
)

cmd_working_replace = _tool_command(
    "working_replace", "kind", "content", "ttl_seconds", "created_at", "supersedes_item_id", "role",
    "source_trust_tier", "item_id", "salience", _scope=_working_scope, evidence_ids="evidence_cid",
    metadata=lambda args: _json_object_arg(args.metadata, "--metadata"),
)

cmd_working_consolidate = _tool_command(
    "working_consolidate", "as_of", "role", "source_trust_tier", _scope=_working_scope,
    item_ids=lambda args: args.item_id or None,
)

cmd_working_query = _tool_command(
    "working_query", "as_of", "limit", _scope=_working_scope,
    kinds=lambda args: args.kind or None,
)


def cmd_working_promote(args: argparse.Namespace) -> None:
    cases = [json.loads(value) for value in args.regression_case]
    if any(not isinstance(case, dict) for case in cases):
        raise ValueError("--regression-case must contain a JSON object")
    emit(
        _invoke_tool(load_tools(args), "working_promote", args,
            **_working_scope(args), item_id=args.item_id, as_of=args.as_of,
            cases=cases, role=args.role, source_trust_tier=args.source_trust_tier,
        )
    )

cmd_working_expire = _tool_command(
    "working_expire", "expired_at", "role", "source_trust_tier", "consolidate", _scope=_working_scope,
)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate key: {key}")
        value[key] = item
    return value


def _reject_json_constant(value: str) -> None:
    raise ValueError(value)


def _parse_strict_json(raw: str) -> Any:
    return json.loads(raw, parse_constant=_reject_json_constant, object_pairs_hook=_unique_object,
                      parse_float=lambda value: measurement(value, float))


def _batch_rows(args: argparse.Namespace, label: str):
    """Stream size-bounded JSONL with one-based diagnostics and strict numeric parsing."""
    from mnemosyne.media_limits import ensure_file_within_limit

    path = Path(args.input_jsonl)
    if args.max_records < 1:
        raise ValueError("--max-records must be positive")
    if path.is_symlink() or not path.is_file():
        raise ValueError("--input-jsonl must be a real file, not a link")
    ensure_file_within_limit(str(path), limit=max_ingest_bytes(args), label=label)
    with path.open(encoding="utf-8") as handle:
        for line_number, raw in enumerate(handle, 1):
            if line_number > args.max_records:
                raise ValueError(f"{label} exceeds --max-records={args.max_records}")
            if not raw.strip():
                raise ValueError(f"{label} line {line_number} is blank")
            try:
                row = _parse_strict_json(raw)
            except ValueError as exc:
                raise ValueError(f"{label} line {line_number} is invalid JSON") from exc
            if not isinstance(row, dict):
                raise ValueError(f"{label} line {line_number} has invalid schema")
            yield line_number, row


def cmd_capture_batch(args: argparse.Namespace) -> None:
    """Capture a bounded, prevalidated JSONL batch through one engine process."""
    from contextlib import ExitStack

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.answering import episode_metadata

    if args.backend != "local":
        raise ValueError("capture-batch currently supports only the atomic local backend")
    allowed = {
        "tenant", "user", "actor", "source_type", "source_identity", "session_id",
        "turn_index", "content", "branch", "trust_tier", "mentioned_at",
    }
    required = {"tenant", "user", "source_type", "content"}
    rows: list[dict[str, Any]] = []
    for line, row in _batch_rows(args, "capture batch"):
        if not required <= row.keys() <= allowed:
            raise ValueError(f"capture batch line {line} has invalid schema")
        if any(not isinstance(row[key], str) or not row[key] for key in required):
            raise ValueError(f"capture batch line {line} has invalid required values")
        actor = row.setdefault("actor", "user")
        if actor not in ("user", "assistant", "tool", "system", "external"):
            raise ValueError(f"capture batch line {line} has invalid actor")
        trust_tier = row.get("trust_tier", 0)
        if type(trust_tier) is not int or not 0 <= trust_tier <= 5:
            raise ValueError(f"capture batch line {line} has invalid trust tier")
        for key in ("branch", "source_identity", "mentioned_at"):
            if key in row and (not isinstance(row[key], str) or not row[key]):
                raise ValueError(f"capture batch line {line} has invalid {key}")
        if "session_id" in row or "turn_index" in row:
            if not {"session_id", "turn_index", "source_identity"} <= row.keys():
                raise ValueError(f"capture batch line {line} has incomplete episode metadata")
            if not isinstance(row["session_id"], str) or not row["session_id"]:
                raise ValueError(f"capture batch line {line} has invalid session_id")
            row["metadata"] = episode_metadata(
                session_id=row["session_id"], source_identity=row["source_identity"], turn_index=row.pop("turn_index"),
            )
        row["tenant_id"], row["user_id"] = row.pop("tenant"), row.pop("user")
        rows.append(_tool_arguments(args, "capture", row))
    if not rows:
        raise ValueError("capture batch must contain at least one row")
    requested_store = Path(args.store).expanduser()
    requested_store.parent.mkdir(parents=True, exist_ok=True)
    # Resolve only the parent. Keeping the final directory entry unresolved
    # lets us reject an existing symlink and ensures os.replace() would replace
    # a raced symlink itself rather than following it to its target.
    store = requested_store.parent.resolve() / requested_store.name
    if store.is_symlink():
        raise ValueError("local capture-batch store must be a real file")
    runtime_state = load_runtime_state(args) if getattr(args, "consolidate", False) else None
    consolidation_gate_cases = runtime_state.load_gate_cases() if runtime_state else []
    descriptor, staged_name = tempfile.mkstemp(prefix=f".{store.name}-batch-", dir=store.parent)
    os.close(descriptor)
    staged = Path(staged_name)
    release = ExitStack()
    try:
        # The batch works on a copy and renames it over the store: hold the store's writer
        # lock from copy to rename, or a capture saved in between is erased.
        release.enter_context(LocalMemoryEngine.store_lock(store))
        if store.exists():
            if store.is_symlink() or not store.is_file():
                raise ValueError("local capture-batch store must be a real file")
            shutil.copyfile(store, staged)
        else:
            staged.unlink()
        staged_args = argparse.Namespace(**vars(args))
        staged_args.store = str(staged)
        staged_args.disable_runtime_state = True
        staged_args.store_hold = None  # the private copy needs no lock past the rename
        staged_args.consolidation_gate_cases = consolidation_gate_cases
        tools = load_tools(staged_args)
        release.callback(tools.engine.close)
        with tools.engine.defer_persistence():
            results = [tools.capture(**row) for row in rows]
            consolidation = (
                _consolidate_captured_batch(staged_args, tools, rows, results)
                if args.consolidate
                else None
            )
        if not staged.is_file() or staged.is_symlink():
            raise ValueError("capture batch did not produce a real staged store")
        os.replace(staged, store)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    finally:
        release.close()
        staged.with_suffix(staged.suffix + ".lock").unlink(missing_ok=True)
    emit(
        {
            "count": len(results),
            "ok": True,
            "results": results,
            **({"consolidation": consolidation} if consolidation is not None else {}),
        }
    )


def _consolidate_captured_batch(
    args: argparse.Namespace,
    tools: MemoryTools,
    rows: list[dict[str, Any]],
    results: list[dict[str, Any]],
) -> dict[str, Any]:
    """Run one bounded consolidation job per custody-equivalent capture group."""
    from mnemosyne.consolidation import CONSOLIDATE_EVIDENCE_JOB, DEFAULT_CONSOLIDATION_PASSES
    from mnemosyne.jobs import RuntimeJobHandlers
    from mnemosyne.observability import MetricsRegistry
    from mnemosyne.queue import InProcessQueue, QueueWorker

    grouped: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    for row, result in zip(rows, results, strict=True):
        key = (
            row["tenant_id"],
            row.get("branch", "main"),
            row["user_id"],
            int(row.get("trust_tier", 0)),
        )
        group = grouped.setdefault(
            key,
            {
                "tenant_id": key[0],
                "user_id": key[2],
                "branch": key[1],
                "source_evidence_cids": [],
                "trigger": "capture_batch",
                "passes": list(DEFAULT_CONSOLIDATION_PASSES),
                "trust_tier": key[3],
            },
        )
        group["source_evidence_cids"].append(result["cid"])

    gate_cases = list(getattr(args, "consolidation_gate_cases", []))
    if not gate_cases:
        raise ValueError(
            "capture-batch --consolidate requires at least one regression gate case"
        )
    gate_batch = getattr(args, "consolidation_gate_batch", 1)
    if type(gate_batch) is not int or gate_batch < 1:
        raise ValueError("--consolidation-gate-batch must be a positive integer")
    if gate_batch > 1:
        from mnemosyne.consolidation import PROMOTION_GATE_BATCH_SIZE_KEY

        for payload in grouped.values():
            payload[PROMOTION_GATE_BATCH_SIZE_KEY] = gate_batch

    queue = InProcessQueue()
    metrics = MetricsRegistry()
    object_store = load_object_store(args)
    media_extractor = load_media_extractor(args)
    entity_resolver = load_entity_resolver(args)
    candidate_extractor = load_candidate_extractor(args)
    summarizer = load_consolidation_summarizer(args)
    lesson_distiller = load_lesson_distiller(args)
    procedure_inducer = load_procedure_inducer(args)
    queued = []
    for payload in grouped.values():
        queued.append(queue.enqueue(CONSOLIDATE_EVIDENCE_JOB, payload))
        handlers = RuntimeJobHandlers(
            tools.engine,
            queue,
            metrics=metrics,
            object_store=object_store,
            media_extractor=media_extractor,
            learning=tools.learning,
            user_model=tools.user_model,
            gate_cases=gate_cases,
            entity_resolver=entity_resolver,
            candidate_extractor=candidate_extractor,
            summarizer=summarizer,
            lesson_distiller=lesson_distiller,
            procedure_inducer=procedure_inducer,
            max_media_bytes=max_ingest_bytes(args),
        )
        QueueWorker(queue, handlers.handlers(), metrics=metrics).drain(
            limit=1,
            kind=CONSOLIDATE_EVIDENCE_JOB,
        )
    jobs = queue.jobs
    failed = [jobs[job.id] for job in queued if jobs[job.id].status != "complete"]
    if failed:
        detail = failed[0].last_error or f"job status {failed[0].status}"
        raise RuntimeError(f"capture-batch consolidation failed: {detail}")
    not_promoted = [
        candidate
        for job in queued
        for candidate in (
            jobs[job.id].result.get("candidate_results", [])
            if isinstance(jobs[job.id].result, dict)
            else []
        )
        if isinstance(candidate, dict) and not candidate.get("promoted")
    ]

    def awaiting_corroboration(candidate: dict[str, Any]) -> bool:
        # A fact only one source states is not wrong, just not a belief yet: its evidence is
        # kept and a later capture can corroborate it. That must not refuse the whole batch.
        cases = [str(case) for case in candidate.get("failed_cases") or []]
        return bool(cases) and not candidate.get("protected_regressions") and all(
            case.startswith("fact_external_corroboration:") for case in cases
        )

    rejected = [candidate for candidate in not_promoted if not awaiting_corroboration(candidate)]
    awaiting = len(not_promoted) - len(rejected)
    if rejected and getattr(args, "consolidation_rejections", "refuse") != "report":
        raise RuntimeError(
            "capture-batch consolidation rejected semantic candidates: "
            + ", ".join(str(item.get("candidate_id") or "unknown") for item in rejected[:5])
        )
    summary: dict[str, Any] = {
        "jobs": [jobs[job.id].to_dict() for job in queued],
        "metrics": metrics.snapshot().to_dict(),
        "awaiting_corroboration": awaiting,
    }
    if getattr(args, "consolidation_rejections", "refuse") == "report":
        # Opt-in: the gate's rejections are reported, not fatal. Every rejected candidate's
        # trial branch was discarded by the gate, exactly as in the default mode.
        summary["rejected_candidates"] = [
            {
                "candidate_id": item.get("candidate_id"),
                "failed_cases": list(item.get("failed_cases") or []),
                "protected_regressions": list(item.get("protected_regressions") or []),
            }
            for item in rejected
        ]
    return summary


def cmd_index_passages(args: argparse.Namespace) -> None:
    """Extract triples for, and embed, a tenant's readable passages (the HippoRAG passage graph)."""
    tools = load_tools(args)
    report = tools.index_passages(
        args.tenant,
        branch=args.branch,
        workers=args.workers,
        progress=lambda line: print(line, file=sys.stderr, flush=True),
        user_id=args.user,
    )
    emit({"ok": True, **report})


def cmd_eval_query_batch(args: argparse.Namespace) -> None:
    """Run a bounded search shard and retain each result's embedded explanation."""

    if not args.evaluation_read_only:
        raise ValueError("eval-query-batch requires --evaluation-read-only")
    overrides = {}
    for option, field, maximum in (
        ("retrieval_token_budget", "token_budget", 262_144),
        ("retrieval_top_k", "top_k", 100),
    ):
        value = getattr(args, option, None)
        if value is not None:
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f"--{option.replace('_', '-')} must be between 1 and {maximum}")
            overrides[field] = value
    rows = []
    mode = getattr(args, "retrieval_mode", None)
    for line, row in _batch_rows(args, "evaluation query batch"):
        if set(row) - {"user"} != {"question_id", "tenant", "query"} or any(
            not isinstance(value, str) or not value for value in row.values()
        ):
            raise ValueError(f"evaluation query batch line {line} has invalid schema")
        request = {"tenant_id": row["tenant"], "user_id": row.get("user"), "query": row["query"]}
        if mode:
            request["query_mode"] = mode
        rows.append((row["question_id"], _tool_arguments(args, "search", request)))
    if not rows:
        raise ValueError("evaluation query batch must contain at least one row")
    if len({qid for qid, _ in rows}) != len(rows):
        raise ValueError("evaluation query batch has duplicate question IDs")
    tools = load_tools(args)
    if overrides:
        from dataclasses import replace

        # Evaluation-only overlay: read-only engine never persists this policy.
        tools.engine.policy = replace(tools.engine.policy, **overrides)
    passage_graph = getattr(tools.engine.adapters, "passage_graph", None)
    if passage_graph is not None and mode == "passages":
        passage_graph.prepare([request["query"] for _, request in rows], tools.engine.adapters.embedding)
    results = []
    for question_id, request in rows:
        started = time.perf_counter()
        search = tools.search(**request)
        latency_ms = round((time.perf_counter() - started) * 1000.0, 3)
        explanation = search.get("explain") if isinstance(search, dict) else None
        if not isinstance(explanation, dict):
            raise ValueError("evaluation search result is missing embedded explanation")
        if getattr(args, "compact", False):
            search = {
                "hits": [{key: hit[key] for key in ("id", "kind", "provenance", "metadata")
                          if key in hit} for hit in search.get("hits", [])],
                "confidence": search.get("confidence"),
                "abstained": search.get("abstained"),
            }
            explanation = {key: explanation[key] for key in ("channels", "adapters", "query_mode")
                           if key in explanation}
        result = {"question_id": question_id, "search": search, "explanation": explanation}
        if getattr(args, "compact", False):
            result["latency_ms"] = latency_ms
        results.append(result)
    payload = {"count": len(results), "ok": True, "results": results}
    if getattr(args, "compact", False):
        payload["peak_rss_mb"] = _peak_rss_mb()
        payload["peak_rss_scope"] = "current_process_lifetime_peak_before_output_serialization"
        payload["peak_rss_unit"] = "MiB"
    if overrides:
        payload["evaluation_policy"] = {
            "token_budget": tools.engine.policy.token_budget,
            "top_k": tools.engine.policy.top_k,
        }
    emit(payload)


def _peak_rss_mb() -> float | None:
    """This process's peak resident memory in MB (None where the platform will not say)."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                    (name, ctypes.c_size_t) for name in (
                        "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                        "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                        "PagefileUsage", "PeakPagefileUsage",
                    )
                ]

            counters = Counters()
            counters.cb = ctypes.sizeof(counters)
            psapi = ctypes.WinDLL("psapi")
            get_current_process = ctypes.windll.kernel32.GetCurrentProcess
            get_current_process.argtypes = []
            get_current_process.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD,
            ]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            process = get_current_process()
            if psapi.GetProcessMemoryInfo(process, ctypes.byref(counters), counters.cb):
                return round(counters.PeakWorkingSetSize / 1048576, 1)
            return None
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(peak / (1048576 if sys.platform == "darwin" else 1024), 1)
    except (OSError, AttributeError, ImportError):
        return None


def _answer_context(value: object, args: argparse.Namespace) -> Any:
    from mnemosyne.answering import AnswerReadContext

    fields = AnswerReadContext.__dataclass_fields__
    if not isinstance(value, dict) or value.keys() - fields.keys():
        raise ValueError("answer context has invalid schema")
    if (identity := getattr(args, "session_identity", None)) is not None:
        from mnemosyne.mcp_tools import bind_session_subject

        bind_session_subject(value, identity, fields)
    try:
        return AnswerReadContext(**value)
    except (TypeError, ValueError) as exc:
        raise ValueError("answer context is invalid") from exc


def _parse_answer_context_json(raw: str) -> Any:
    try:
        return _parse_strict_json(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError("answer context is invalid JSON") from exc


def _public_answer(result: Any, disclosure: dict[str, object], *, include_derivation: bool = False) -> dict[str, object]:
    from mnemosyne.answering import public_grounded_answer

    return public_grounded_answer(result, disclosure, include_derivation=include_derivation)


def _answer_one(tools: Any, question: str, context: Any, provider: Any, *, include_derivation: bool = False) -> dict[str, object]:
    from mnemosyne.answering import AnswerRequest, GroundedAnswerOrchestrator

    result = GroundedAnswerOrchestrator(tools.engine, provider).answer(
        AnswerRequest(question=question, context=context), provider
    )
    return _public_answer(result, provider.disclosure, include_derivation=include_derivation)


def cmd_answer(args: argparse.Namespace) -> None:
    """Return a bounded ephemeral answer from authorized active evidence."""
    from mnemosyne.providers.grounded_reader import CommandGroundedProvider

    if not args.evaluation_read_only:
        raise ValueError("answer requires --evaluation-read-only")
    if not args.question.strip() or len(args.question) > 2_000:
        raise ValueError("answer question is invalid or exceeds the query limit")
    context = _answer_context(_parse_answer_context_json(args.context_json), args)
    args.disable_runtime_state = True
    tools = load_tools(args)
    provider = CommandGroundedProvider.from_environment()
    value = _answer_one(tools, args.question, context, provider)
    if set(provider.disclosure) not in (
        {"query_decomposer"},
        {"query_decomposer", "grounded_reader"},
    ):
        value["reader"] = {}
    emit(value)


def cmd_eval_answer_batch(args: argparse.Namespace) -> None:
    """Prevalidate and answer an immutable ordered public-evaluation shard."""
    from mnemosyne.providers.grounded_reader import CommandGroundedProvider

    if not args.evaluation_read_only:
        raise ValueError("eval-answer-batch requires --evaluation-read-only")
    rows = []
    for line, row in _batch_rows(args, "evaluation answer batch"):
        if (row.keys() != {"question_id", "question", "context"}
                or not isinstance(row["question_id"], str) or not 1 <= len(row["question_id"]) <= 512
                or not isinstance(row["question"], str) or not row["question"].strip()
                or len(row["question"]) > 2_000):
            raise ValueError(f"evaluation answer batch line {line} has invalid schema")
        rows.append((row["question_id"], row["question"], _answer_context(row["context"], args)))
    if not rows:
        raise ValueError("evaluation answer batch must contain at least one row")
    if len({question_id for question_id, _, _ in rows}) != len(rows):
        raise ValueError("evaluation answer batch has duplicate question IDs")
    args.disable_runtime_state = True
    tools = load_tools(args)
    results = []
    for question_id, question, context in rows:
        provider = CommandGroundedProvider.from_environment()
        value = _answer_one(tools, question, context, provider, include_derivation=args.include_derivation)
        if set(provider.disclosure) not in (
            {"query_decomposer"},
            {"query_decomposer", "grounded_reader"},
        ):
            value["reader"] = {}
        results.append({"question_id": question_id, **value})
    emit({"count": len(results), "ok": True, "results": results})


def load_signed_provenance(args: argparse.Namespace) -> dict[str, Any] | None:
    manifest: dict[str, Any] = {}
    if args.signed_provenance:
        manifest.update(parse_json_arg(args.signed_provenance, {}))
    if args.signed_provenance_file:
        manifest.update(json.loads(Path(args.signed_provenance_file).read_text(encoding="utf-8")))
    if args.file and args.c2pa_tool:
        manifest["asset_path"] = args.file
    return manifest or None


def cmd_ingest(args: argparse.Namespace) -> None:
    from mnemosyne.consolidation import CONSOLIDATE_EVIDENCE_JOB
    from mnemosyne.jobs import RuntimeJobHandlers
    from mnemosyne.media_limits import ensure_file_within_limit
    from mnemosyne.observability import MetricsRegistry
    from mnemosyne.queue import QueueWorker

    runtime_state = load_runtime_state(args)
    ingestion_queue = None if args.no_enqueue_consolidation else load_queue(args, runtime_state)
    tools = load_tools(args, ingestion_queue=ingestion_queue, runtime_state=runtime_state)
    if args.file:
        ensure_file_within_limit(args.file, limit=max_ingest_bytes(args), label="ingest file")
    data = Path(args.file).read_bytes() if args.file else None
    content = args.content
    if data is None and content is None:
        raise SystemExit("ingest requires --content or --file.")
    result = _invoke_tool(tools, "ingest", args,
        tenant_id=args.tenant,
        user_id=args.user,
        actor=args.actor,
        source_type=args.source_type,
        content=content,
        data=data,
        branch=args.branch,
        trust_tier=args.trust_tier,
        source_identity=args.source_identity,
        media_type=args.media_type,
        modality=args.modality,
        metadata=parse_json_arg(args.metadata, {}),
        signed_provenance=load_signed_provenance(args),
        capability_tags=args.capability_tag,
        sensitivity=args.sensitivity,
        mentioned_at=args.mentioned_at,
    )
    if args.run_consolidation_once:
        if ingestion_queue is None:
            raise SystemExit("--run-consolidation-once requires consolidation enqueueing.")
        metrics = MetricsRegistry()
        handlers = RuntimeJobHandlers(
            tools.engine,
            ingestion_queue,
            metrics=metrics,
            object_store=load_object_store(args),
            media_extractor=load_media_extractor(args),
            learning=tools.learning,
            user_model=tools.user_model,
            gate_cases=tools.runtime_state.load_gate_cases() if tools.runtime_state else [],
            entity_resolver=load_entity_resolver(args),
            candidate_extractor=load_candidate_extractor(args),
            summarizer=load_consolidation_summarizer(args),
            lesson_distiller=load_lesson_distiller(args),
            procedure_inducer=load_procedure_inducer(args),
            max_media_bytes=max_ingest_bytes(args),
        )
        worker = QueueWorker(ingestion_queue, handlers.handlers(), metrics=metrics)
        job = worker.run_once(CONSOLIDATE_EVIDENCE_JOB)
        if tools.runtime_state:
            tools.runtime_state.save_learning(tools.learning)
            tools.runtime_state.save_user_model(tools.user_model)
        result["consolidation_worker"] = {
            "queue": ingestion_queue.snapshot(),
            "job": job.to_dict() if job else None,
            "metrics": metrics.snapshot().to_dict(),
        }
    if runtime_state and ingestion_queue and queue_uses_runtime_state(args):
        runtime_state.save_queue(ingestion_queue)
    emit(result)

cmd_assert = _tool_command(
    "assert_fact", "subject", "predicate", "confidence", "trust_tier", "branch", "role", "source_trust_tier",
    "valid_from", tenant_id="tenant", user_id="user", object_value="object",
    source_evidence_cids="evidence_cid",
)

cmd_source_sync = _tool_command(
    "source_sync", "root", "branch", "apply", "role", "source_trust_tier", "allow_dirty", tenant_id="tenant",
    user_id="user",
)


def cmd_source_export(args: argparse.Namespace) -> None:
    tools = load_tools(args)
    emit(tools.source_export(args.tenant, root=args.root, branch=args.branch, **_read_context_kwargs(args)))

cmd_relation = _tool_command(
    "relation", "source", "predicate", "target", "confidence", "branch", "role", "source_trust_tier",
    tenant_id="tenant", source_evidence_cids="evidence_cid",
)

cmd_preference = _tool_command(
    "preference", "category", "statement", "explicit", "confidence", "role", "source_trust_tier",
    tenant_id="tenant", user_id="user", source_evidence_cids="evidence_cid",
    access_policy=lambda args: _json_object_arg(args.access_policy, "--access-policy"),
)


def _query_timezone_arg(value: str) -> str:
    from mnemosyne.retrieval import resolve_query_timezone

    try:
        resolve_query_timezone(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return value

cmd_reflect = _tool_command(
    "reflect", "question", "branch", "role", "source_trust_tier", "max_trust_tier", "max_sensitivity",
    "purpose", "residency", "region", "lawful_basis", "break_glass", "as_of", tenant_id="tenant",
    user_id="user", capability_tags="capability_tag",
    disposition=lambda args: _json_object_arg(getattr(args, "disposition", None), "--disposition"),
    mission=lambda args: getattr(args, "mission", None),
    hierarchy_first=lambda args: bool(getattr(args, "hierarchy_first", True)),
)

cmd_entity_unmerge = _tool_command(
    "entity_unmerge", "merged_entity_id", "split_canonical_key", "branch", "role", "source_trust_tier",
    tenant_id="tenant",
)


def _owner_scope(args: argparse.Namespace) -> dict[str, Any]:
    return {"tenant_id": args.tenant, "user_id": args.user, "branch": args.branch}


def _document_scope_args(args: argparse.Namespace) -> dict[str, Any]:
    return {
        **_owner_scope(args), "role": args.role, "source_trust_tier": args.source_trust_tier,
        "max_trust_tier": args.max_trust_tier, "max_sensitivity": args.max_sensitivity,
        "capability_tags": args.capability_tag, "purpose": args.purpose, "residency": args.residency,
        "region": args.region, "lawful_basis": args.lawful_basis,
    }


def _mental_model_scope_args(args: argparse.Namespace) -> dict[str, Any]:
    return {**_document_scope_args(args), "break_glass": args.break_glass, "as_of": args.as_of}


def cmd_mental_model(args: argparse.Namespace) -> None:
    raise SystemExit("mental-model requires a subcommand")

cmd_mental_model_create = _tool_command(
    "mental_model_create", "name", "question", _scope=_mental_model_scope_args,
)

cmd_mental_model_get = _tool_command(
    "mental_model_get", "model_id", "refresh_if_stale", _scope=_mental_model_scope_args,
)
cmd_mental_model_list = _tool_command("mental_model_list", _scope=_mental_model_scope_args)

cmd_mental_model_refresh = _tool_command(
    "mental_model_refresh", "model_id", "force", _scope=_mental_model_scope_args,
)

cmd_mental_model_update = _tool_command(
    "mental_model_update", "model_id", "name", "question", "expected_version", _scope=_mental_model_scope_args,
)

cmd_mental_model_delete = _tool_command(
    "mental_model_delete", "model_id", "expected_version", _scope=_mental_model_scope_args,
)
cmd_mental_model_history = _tool_command("mental_model_history", "model_id", _scope=_mental_model_scope_args)

cmd_mental_model_schedule = _tool_command(
    "mental_model_schedule", "model_id", "interval_seconds", "expected_version",
    _scope=_mental_model_scope_args,
    enabled=lambda args: not args.disable,
)


def cmd_mental_model_worker(args: argparse.Namespace) -> None:
    import signal
    import threading

    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.mental_model_refresh import MentalModelRefreshWorker
    from mnemosyne.mental_models import _scope
    from mnemosyne.postgres_engine import PostgresEngine
    from mnemosyne.security import TrustTier
    from mnemosyne.sqlite_engine import SqliteEngine

    for name, low, high in (("limit", 1, 100), ("lease_seconds", 30, 3600)):
        value = getattr(args, name)
        if type(value) is not int or not low <= value <= high:
            raise SystemExit(f"--{name.replace('_', '-')} must be an integer from {low} to {high}.")
    if not math.isfinite(args.poll_interval) or not 1 <= args.poll_interval <= 300:
        raise SystemExit("--poll-interval must be from 1 to 300 seconds.")
    if type(args.max_cycles) is not int or args.max_cycles < 0:
        raise SystemExit("--max-cycles must be zero or a positive integer.")
    if args.backend not in {"sqlite", "postgres"}:
        raise SystemExit("mental-model-worker requires --backend sqlite or postgres; a shared local JSON store is unsafe.")

    engine = load_engine(args)
    stopped = threading.Event()
    previous_sigterm = None
    try:
        if not isinstance(engine, (SqliteEngine, PostgresEngine)):
            raise SystemExit("mental-model-worker requires a SQLite or Postgres engine.")
        tools = MemoryTools(engine)
        context = tools._mental_model_context(**_mental_model_scope_args(args))
        initial_scope = _scope(context)

        def bound_context() -> Any:
            if stopped.is_set():
                raise InterruptedError("mental-model worker is stopping")
            apply_session_identity(args)
            rebound = tools._mental_model_context(**_mental_model_scope_args(args))
            if _scope(rebound) != initial_scope:
                raise PermissionError("mental-model worker authorization scope changed")
            return rebound

        def validate_authority() -> None:
            # Called inside publication transactions: do not use the facade's
            # audited authorization helper, which writes to the same store.
            rebound = bound_context()
            decision = tools.security.authorize_write(
                operation="mental_model_refresh", role=rebound.role,
                source_trust_tier=(rebound.source_trust_tier if rebound.source_trust_tier is not None
                                   else int(TrustTier.USER_AUTHORED)),
                target_sink="belief",
            )
            if not decision.allowed:
                raise PermissionError(f"mental_model_refresh denied: {decision.reason}")

        def authorize() -> None:
            tools._authorize_mental_model_write("mental_model_refresh", bound_context())

        authorize()
        worker = MentalModelRefreshWorker(
            tools._mental_model_service(), context, max_batch=args.limit,
            lease_seconds=args.lease_seconds, authorize=authorize,
            validate_authority=validate_authority,
            check_changes=args.check_changes,
        )
        if threading.current_thread() is threading.main_thread():
            previous_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, lambda _signum, _frame: stopped.set())
        max_cycles = 1 if args.once else args.max_cycles
        cycle = 0
        while not stopped.is_set() and (max_cycles == 0 or cycle < max_cycles):
            authorize()
            emit(worker.run_once())
            sys.stdout.flush()
            cycle += 1
            if max_cycles and cycle >= max_cycles:
                break
            if stopped.wait(args.poll_interval):
                break
    except KeyboardInterrupt:
        stopped.set()
    except InterruptedError:
        if not stopped.is_set():
            raise
    finally:
        stopped.set()
        if previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)
        closer = getattr(engine, "close", None) or getattr(engine, "close_connections", None)
        if callable(closer):
            closer()


def _add_projection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--branch", default="main")
    parser.add_argument("--role", default="agent", choices=["reader", "agent", "consolidator", "operator"])
    parser.add_argument("--source-trust-tier", type=int)
    parser.add_argument("--max-trust-tier", type=int)
    parser.add_argument("--max-sensitivity", type=int)
    parser.add_argument("--capability-tag", action="append", default=[])
    parser.add_argument("--purpose", action="append", default=[])
    parser.add_argument("--lawful-basis", action="append", default=[])
    parser.add_argument("--residency")
    parser.add_argument("--region")


def _add_mental_model_args(parser: argparse.ArgumentParser, operation: str) -> None:
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--user", required=True)
    _add_projection_args(parser)
    parser.add_argument("--break-glass", action="store_true", help="Rejected for persistent mental models")
    parser.add_argument("--as-of")
    if operation not in {"create", "list", "worker"}:
        parser.add_argument("--model-id", required=True)
    if operation in {"create", "update"}:
        parser.add_argument("--name", required=operation == "create")
        parser.add_argument("--question", required=operation == "create")
    if operation == "get":
        parser.add_argument("--refresh-if-stale", action="store_true")
    if operation == "refresh":
        parser.add_argument("--force", action="store_true")
    if operation in {"update", "delete", "schedule"}:
        parser.add_argument("--expected-version", type=int)
    if operation == "schedule":
        parser.add_argument("--interval-seconds", type=int, default=300, help="Freshness check interval, 60 to 604800 seconds")
        parser.add_argument("--disable", action="store_true", help="Disable scheduled freshness checks")
    if operation == "worker":
        parser.add_argument("--limit", type=int, default=10, help="Models per cycle, 1 to 100")
        parser.add_argument("--lease-seconds", type=int, default=300, help="Claim lease duration, 30 to 3600 seconds")
        parser.add_argument("--poll-interval", type=float, default=5, help="Seconds between cycles, 1 to 300")
        parser.add_argument("--check-changes", action="store_true",
                            help="Refresh stale scheduled models before their interval, with a 60-second minimum spacing")
        parser.add_argument("--max-cycles", type=int, default=0, help="Stop after this many cycles; zero runs until stopped")
        parser.add_argument("--once", action="store_true", help="Run one cycle and exit")


def cmd_document(args: argparse.Namespace) -> None:
    raise SystemExit("document requires a subcommand (create, replace, append, get)")

cmd_document_create = _tool_command(
    "document_create", "document_id", "content", "operation_id", "chunk_chars", "sensitivity",
    _scope=_document_scope_args,
    access_policy=lambda args: _json_object_arg(args.access_policy, "--access-policy"),
)

cmd_document_replace = _tool_command(
    "document_replace", "document_id", "content", "expected_revision", "operation_id",
    _scope=_document_scope_args,
)

cmd_document_append = _tool_command(
    "document_append", "document_id", "suffix", "expected_revision", "operation_id",
    _scope=_document_scope_args,
)
cmd_document_get = _tool_command("document_get", "document_id", _scope=_document_scope_args)

cmd_memory = _tool_command(
    "memory", "path", "view_range", "file_text", "old_str", "new_str", "insert_line", "insert_text", "old_path",
    "new_path", "branch", "role", "source_trust_tier", tenant_id="tenant", user_id="user",
    command="memory_command",
)

cmd_document_reconcile_branch = _tool_command(
    "document_reconcile_branch", "source_branch", "target_branch", "document_id", _scope=_document_scope_args,
)


def _add_document_args(parser: argparse.ArgumentParser, operation: str) -> None:
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--user", required=True)
    if operation == "reconcile-branch":
        parser.add_argument("--document-id")
        parser.add_argument("--source-branch", required=True)
        parser.add_argument("--target-branch", default="main")
    else:
        parser.add_argument("--document-id", required=True)
    _add_projection_args(parser)
    if operation in {"create", "replace", "append"}:
        parser.add_argument("--operation-id")
    if operation in {"create", "replace"}:
        parser.add_argument("--content", required=True)
    if operation == "append":
        parser.add_argument("--suffix", required=True)
    if operation in {"replace", "append"}:
        parser.add_argument("--expected-revision", type=int, required=True)
    if operation == "create":
        parser.add_argument("--chunk-chars", type=int, default=2048)
        parser.add_argument("--sensitivity", type=int, default=0)
        parser.add_argument("--access-policy", help="JSON object stored as the document access policy")


def cmd_observation(args: argparse.Namespace) -> None:
    raise SystemExit("observation requires a subcommand (upsert, get, list, reconcile)")

cmd_observation_upsert = _tool_command(
    "observation_upsert", "subject", "topic", "content", "source_evidence_cids", "observation_id",
    _scope=_owner_scope,
    proof_quotes=lambda args: _json_array_arg(args.proof_quotes, "--proof-quotes"),
)
cmd_observation_get = _tool_command("observation_get", "observation_id", _scope=_owner_scope)

cmd_observation_list = _tool_command(
    "observation_list", "subject", "topic", "status", "limit", _scope=_owner_scope,
)

cmd_observation_reconcile = _tool_command(
    "observation_reconcile", "subject", "topic", "content", "source_evidence_cids",
    _scope=_owner_scope,
    proof_quotes=lambda args: _json_array_arg(args.proof_quotes, "--proof-quotes"),
)


def _add_observation_args(parser: argparse.ArgumentParser, operation: str) -> None:
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--branch", default="main")
    if operation == "upsert":
        parser.add_argument("--subject", required=True)
        parser.add_argument("--topic", required=True)
        parser.add_argument("--content", required=True)
        parser.add_argument("--proof-quotes")
        parser.add_argument("--source-evidence-cid", dest="source_evidence_cids", action="append", default=[])
        parser.add_argument("--observation-id")
    elif operation == "get":
        parser.add_argument("--observation-id", required=True)
    elif operation == "list":
        parser.add_argument("--subject")
        parser.add_argument("--topic")
        parser.add_argument("--status", default="active")
        parser.add_argument("--limit", type=int, default=100)
    elif operation == "reconcile":
        parser.add_argument("--subject", required=True)
        parser.add_argument("--topic", required=True)
        parser.add_argument("--content", default="")
        parser.add_argument("--proof-quotes")
        parser.add_argument("--source-evidence-cid", dest="source_evidence_cids", action="append", default=[])


def cmd_knowledge_page(args: argparse.Namespace) -> None:
    raise SystemExit("knowledge-page requires a subcommand (create, update, get, list, refresh, render-markdown)")

cmd_knowledge_page_create = _tool_command(
    "knowledge_page_create", "path", "title", "content_markdown", "source_observation_ids",
    "source_evidence_cids", "tags", "page_id", _scope=_owner_scope,
)

cmd_knowledge_page_update = _tool_command(
    "knowledge_page_update", "page_id", "path", "title", "content_markdown", "source_observation_ids",
    "source_evidence_cids", "tags", "expected_version", _scope=_owner_scope,
)
cmd_knowledge_page_get = _tool_command("knowledge_page_get", "page_id", "path", _scope=_owner_scope)

cmd_knowledge_page_list = _tool_command(
    "knowledge_page_list", "path_prefix", "folder", "tags", "status", "limit",
    _scope=_owner_scope,
)

cmd_knowledge_page_refresh = _tool_command(
    "knowledge_page_refresh", "page_id", "path", _scope=_owner_scope,
)

cmd_knowledge_page_render_markdown = _tool_command(
    "knowledge_page_render_markdown", "page_id", "path", _scope=_owner_scope,
    include_frontmatter=lambda args: not args.no_frontmatter,
    include_citations_ledger=lambda args: not args.no_citations_ledger,
)


def _add_knowledge_page_args(parser: argparse.ArgumentParser, operation: str) -> None:
    parser.add_argument("--tenant", required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--branch", default="main")
    if operation == "list":
        parser.add_argument("--path-prefix")
        parser.add_argument("--folder")
        parser.add_argument("--tag", dest="tags", action="append", default=[])
        parser.add_argument("--status", default="active")
        parser.add_argument("--limit", type=int, default=100)
        return
    if operation != "create":
        parser.add_argument("--page-id")
    parser.add_argument("--path", required=operation == "create")
    if operation in {"create", "update"}:
        parser.add_argument("--title", required=operation == "create")
        parser.add_argument("--content-markdown", required=operation == "create")
        parser.add_argument("--source-observation-id", dest="source_observation_ids", action="append", default=[])
        parser.add_argument("--source-evidence-cid", dest="source_evidence_cids", action="append", default=[])
        parser.add_argument("--tag", dest="tags", action="append", default=[])
        if operation == "create":
            parser.add_argument("--page-id")
        else:
            parser.add_argument("--expected-version", type=int)
    if operation == "render-markdown":
        parser.add_argument("--no-frontmatter", action="store_true")
        parser.add_argument("--no-citations-ledger", action="store_true")


cmd_search = _tool_command(
    "search", "query", "branch", "min_trust_tier", "max_trust_tier", "session_id", "token_budget", "lean",
    "query_mode", "evaluated_at", _scope=_read_context_kwargs, tenant_id="tenant",
    query_timezone=lambda args: getattr(args, "query_timezone", None),
    multi_hop=lambda args: getattr(args, "multi_hop", False),
)

cmd_deep_search = _tool_command(
    "deep_search", "query", "branch", "session_id", "token_budget", "lean", _scope=_read_context_kwargs,
    tenant_id="tenant",
    multi_hop=lambda args: getattr(args, "multi_hop", False),
    query_timezone=lambda args: getattr(args, "query_timezone", None),
)
cmd_explain = _tool_command("explain", "query", "branch", _scope=_read_context_kwargs, tenant_id="tenant")
cmd_get = _tool_command("get", "id", "branch", _scope=_read_context_kwargs, tenant_id="tenant")

cmd_propose = _tool_command(
    "propose", "subject", "predicate", "confidence", "trust_tier", "branch", "role", "source_trust_tier",
    tenant_id="tenant", user_id="user", object_value="object", source_evidence_cids="evidence_cid",
)
cmd_confirm = _tool_command("confirm", "id", "role", "source_trust_tier", "branch", "into", tenant_id="tenant")

cmd_supersede = _tool_command(
    "supersede", "id", "branch", "confidence", "role", "source_trust_tier", "valid_from", "content", "actor",
    tenant_id="tenant", user_id="user",
    new=lambda args: parse_json_arg(args.new, {}),
)

cmd_correct = _tool_command(
    "correct", "subject", "predicate", "branch", "confidence", "role", "source_trust_tier", tenant_id="tenant",
    user_id="user", object_value="object", correction_text="correction",
)

cmd_forget = _tool_command(
    "forget", "cid", "branch", "requested_by", "role", "source_trust_tier", "erasure_mode", "all_branches",
    tenant_id="tenant", user_id="user",
)

cmd_forget_matching = _tool_command(
    "forget_matching", "query", "branch", "confirm_token", "requested_by", "role", "source_trust_tier",
    "erasure_mode", tenant_id="tenant", user_id="user",
    dry_run=lambda args: not args.confirm_token,
)
cmd_export = _tool_command("export", _scope=_read_context_kwargs, tenant_id="tenant")


def cmd_backup(args: argparse.Namespace) -> None:
    from mnemosyne.backup import backup_store

    emit(backup_store(args.backend, Path(args.store), args.to))


def cmd_restore(args: argparse.Namespace) -> None:
    from mnemosyne.backup import restore_store

    emit(restore_store(args.backend, Path(args.store), args.backup, replay_erasures=not args.skip_erasure_replay))


def cmd_store_migrate(args: argparse.Namespace) -> None:
    from mnemosyne.store_migrate import migrate_store

    emit(migrate_store(args.source, args.target, apply=args.apply))

cmd_list_memories = _tool_command(
    "list_memories", "limit", "cursor", "branch", _scope=_read_context_kwargs, tenant_id="tenant",
)


def parse_json_arg(value: str, default: Any) -> Any:
    if not value:
        return default
    return json.loads(value)


def _json_object_arg(value: str | None, flag: str) -> dict[str, Any] | None:
    """Parse an optional JSON-object flag; an omitted flag stays ``None``."""

    if value is None:
        return None
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise ValueError(f"{flag} must be a JSON object")
    return parsed


def _json_array_arg(value: str | None, flag: str) -> list[Any] | None:
    """Parse an optional JSON-array flag; an omitted flag stays ``None``."""

    if value is None:
        return None
    parsed = json.loads(value)
    if not isinstance(parsed, list):
        raise ValueError(f"{flag} must be a JSON array")
    return parsed


def _load_calibration_dataset(args: argparse.Namespace) -> list[dict[str, Any]]:
    if bool(args.dataset) == bool(args.dataset_json):
        raise SystemExit("calibration-tune requires exactly one of --dataset or --dataset-json")
    try:
        loaded = json.loads(Path(args.dataset).expanduser().read_text(encoding="utf-8")) if args.dataset else json.loads(args.dataset_json)
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"calibration dataset denied: {exc}") from exc
    if not isinstance(loaded, list):
        raise SystemExit("calibration dataset must be a JSON array")
    if not all(isinstance(item, dict) for item in loaded):
        raise SystemExit("calibration dataset entries must be JSON objects")
    return loaded


def cmd_calibration_tune(args: argparse.Namespace) -> None:
    from mnemosyne.calibration import calibration_examples_from_rows, tune_calibration_set

    try:
        examples = calibration_examples_from_rows(_load_calibration_dataset(args))
        tuning = tune_calibration_set(
            tenant_id=args.tenant,
            memory_type=args.memory_type,
            examples=examples,
            target_coverage=args.target_coverage,
            min_examples=args.min_examples,
            min_correct=args.min_correct,
            min_incorrect=args.min_incorrect,
            min_empirical_coverage=args.min_empirical_coverage,
            max_false_accept_rate=args.max_false_accept_rate,
            max_prediction_set_size=args.max_prediction_set_size,
        )
    except ValueError as exc:
        raise SystemExit(f"calibration dataset denied: {exc}") from exc
    applied = False
    if tuning.ok and not args.dry_run:
        load_engine(args).set_calibration(tuning.calibration)
        applied = True
    report = tuning.to_dict()
    report["applied"] = applied
    report["dry_run"] = bool(args.dry_run)
    emit(report)
    if not tuning.ok:
        raise SystemExit(1)


def _load_forgetting_policy_cases(args: argparse.Namespace) -> list[Mapping[str, Any]]:
    if bool(args.cases) == bool(args.cases_json):
        raise SystemExit("forgetting-policy-check requires exactly one of --cases or --cases-json")
    try:
        loaded = json.loads(Path(args.cases).expanduser().read_text(encoding="utf-8")) if args.cases else json.loads(args.cases_json)
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"forgetting policy cases denied: {exc}") from exc
    if not isinstance(loaded, list):
        raise SystemExit("forgetting policy cases must be a JSON array")
    if not all(isinstance(item, Mapping) for item in loaded):
        raise SystemExit("forgetting policy cases must contain JSON objects")
    return loaded


def cmd_forgetting_policy_check(args: argparse.Namespace) -> None:
    from mnemosyne.lifecycle import parse_lifecycle_datetime, validate_forgetting_policy_cases

    now = parse_lifecycle_datetime(args.now) or datetime.now(UTC)
    report = validate_forgetting_policy_cases(
        _load_forgetting_policy_cases(args),
        now=now,
        utility_threshold=args.utility_threshold,
        min_cases=args.min_cases,
        required_case_ids=args.require_case,
    )
    report["expected_fingerprint_present"] = bool(args.expected_fingerprint)
    if args.expected_fingerprint and args.expected_fingerprint.strip().lower() != report["fingerprint"]:
        report["ok"] = False
        report["findings"].append(
            {
                "code": "fingerprint_mismatch",
                "message": "forgetting policy suite fingerprint mismatch",
            }
        )
    emit(report)
    if not report["ok"]:
        raise SystemExit(1)


def _ops_metric[T: (int, float)](
    convert: type[T], findings: list[dict[str, Any]], value: Any, field: str, code: str, *,
    default: T | None = None, required: bool = False, signed: bool = False, fraction: bool = False,
) -> T:
    """Keep missing-field defaults separate from malformed or impossible observations."""
    fallback = convert() if default is None else default
    if value is None and not required:
        return fallback
    try:
        number = measurement(value, convert)
    except ValueError:
        message = f"{field} must be numeric"
    else:
        if fraction and not 0 <= number <= 1:
            message = f"{field} must be between 0 and 1"
        elif number < 0 and not signed:
            message = f"{field} must be non-negative"
        else:
            return number
    findings.append(_ops_finding(code, message))
    return fallback


def _forbidden_raw_paths(
    value: Any, *, keys: frozenset[str] = frozenset(), fragments: tuple[str, ...] = (),
) -> list[str]:
    """Report paths only. Exact fields allow empty placeholders. Fragment checks skip redaction flags."""
    paths: list[str] = []

    def scan(node: Any, path: str) -> None:
        if isinstance(node, Mapping):
            for key, child in node.items():
                child_path = f"{path}.{key}"
                lowered = str(key).lower()
                if fragments and child_path.startswith("$.redaction."):
                    continue
                if (lowered in keys and child not in (None, "", [], {})) or (fragments and any(part in lowered for part in fragments)):
                    paths.append(child_path)
                scan(child, child_path)
        elif isinstance(node, list):
            for index, child in enumerate(node):
                scan(child, f"{path}[{index}]")

    scan(value, "$")
    return paths


# Producers accept legacy aliases. Release audits require their canonical names.
_OPS_OMISSIONS: dict[str, tuple[str | tuple[str, str], ...]] = {
    "auth-ops-check": (
        "raw_tokens_omitted", "raw_claims_omitted", "raw_secrets_omitted", "raw_cert_private_keys_omitted",
    ),
    "consolidation-ops-check": (
        "raw_prompts_omitted", ("raw_provider_requests_omitted", "raw_llm_requests_omitted"),
        ("raw_provider_responses_omitted", "raw_llm_responses_omitted"), "raw_evidence_omitted",
        "raw_credentials_omitted", "raw_embeddings_omitted", "raw_cids_omitted",
        "raw_tenant_user_values_omitted",
    ),
    "mcp-ops-check": (
        "raw_tokens_omitted", "raw_session_tokens_omitted", "raw_requests_omitted", "raw_responses_omitted",
    ),
    "multimodal-ops-check": (
        "raw_media_omitted", ("raw_asset_bytes_omitted", "asset_bytes_omitted"),
        "raw_extractor_requests_omitted", "raw_extractor_responses_omitted", "raw_embeddings_omitted",
        "raw_documents_omitted", "raw_credentials_omitted",
    ),
    "parametric-trainer-check": (
        "raw_training_data_omitted", "raw_credentials_omitted", "raw_artifact_bytes_omitted",
    ),
    "privacy-ops-check": (
        "raw_key_material_omitted", "raw_object_bytes_omitted", "raw_subject_identifiers_omitted",
        "raw_kms_responses_omitted",
    ),
    "provenance-ops-check": (
        "asset_bytes_omitted", ("raw_manifests_omitted", "raw_manifest_omitted"),
        "raw_verifier_stdout_omitted", "raw_verifier_stderr_omitted", "raw_certificates_omitted",
        "raw_credentials_omitted",
    ),
    "retrieval-ops-check": (
        "raw_queries_omitted", "raw_embeddings_omitted", "raw_documents_omitted", "raw_credentials_omitted",
    ),
    "tls-lifecycle-ops-check": (
        "raw_private_keys_omitted", "raw_certificate_pem_omitted", "raw_acme_tokens_omitted",
        "raw_deployment_logs_omitted",
    ),
    "worker-ops-check": (
        "raw_env_omitted", "raw_connection_strings_omitted", "raw_queue_payloads_omitted",
        "raw_worker_logs_omitted",
    ),
}


class _OpsChecks:
    """Collect section errors in report order while still checking independent evidence."""

    def __init__(self, bundle: Mapping[str, Any], name: str):
        self.bundle = bundle
        self.name = name
        self.findings: list[dict[str, Any]] = []
        self.checks: list[dict[str, Any]] = []
        self.count = partial(_ops_metric, int, self.findings)
        self.number = partial(_ops_metric, float, self.findings)

    def fail(self, code: str, message: str, *, case_id: str | None = None) -> None:
        self.findings.append(_ops_finding(code, message, case_id=case_id))

    def verify(self, *rules: tuple[object, str, str]) -> bool:
        """Each predicate drives both the check result and its diagnostic."""
        start = len(self.findings)
        for passed, code, message in rules:
            if not passed:
                self.fail(code, message)
        return len(self.findings) == start

    def record(self, name: str, ok: bool, **details: Any) -> None:
        self.checks.append({"name": name, "ok": ok, **details})

    def section(self, key: str, code: str, *, fallback: str | None = None) -> Mapping[str, Any]:
        value = self.bundle.get(key)
        if fallback and not value:
            value = self.bundle.get(fallback)
        if isinstance(value, Mapping):
            return value
        self.fail(code, f"{self.name} bundle requires {key} section")
        return {}

    def providers(
        self, required: list[str], is_local: Callable[[Any], bool], *, report_skips: bool = False,
    ) -> list[dict[str, Any]]:
        evidence = self.section("provider_check", "provider_check_missing")
        manifest, source = evidence.get("manifest"), evidence.get("checks")
        external = isinstance(manifest, Mapping) and manifest.get("forbid_local") is True
        ok = self.verify(
            (evidence.get("ok") is True, "provider_check_not_ok", "provider_check evidence must be ok"),
            (external, "provider_manifest_forbid_local_missing", "provider_check manifest must set forbid_local=true"),
        )
        rows = []
        for name in required:
            raw = source.get(name) if isinstance(source, Mapping) else None
            present = isinstance(raw, Mapping)
            provider = raw.get("provider") if present else None
            skipped = present and raw.get("skipped") is True
            local = not present or is_local(provider)
            if not present:
                self.fail("provider_check_required_missing", f"provider_check missing {name}")
            elif raw.get("ok") is not True:
                self.fail("provider_check_required_failed", f"provider_check {name} did not pass")
            elif skipped:
                self.fail("provider_check_skipped", f"provider_check {name} was skipped")
            elif local:
                self.fail("provider_check_local_provider", f"provider_check {name} uses a local provider")
            passed = present and raw.get("ok") is True and not skipped and not local
            row = {"check": name, "present": present, "ok": passed, "provider": provider, "local_provider": local}
            if report_skips:
                row["skipped"] = skipped
            rows.append(row)
        self.record("provider_check", ok and all(row["ok"] for row in rows),
                    forbid_local=external, required_checks=required, checks=rows)
        return rows

    def validation_scope(self) -> Mapping[str, Any]:
        scope = self.section("validation_scope", "validation_scope_missing")
        validated = scope.get("production_validated") is True
        target = scope.get("target_environment")
        asserted = scope.get("operator_asserted") is True
        ok = self.verify(
            (validated, "production_validation_missing", f"{self.name} bundle must be production validated"),
            (target == "production", "target_environment_not_production", f"{self.name} target environment must be production"),
            (asserted, "operator_assertion_missing", "operator production assertion is required"),
            *((scope.get(field), "validation_scope_field_missing", f"validation_scope.{field} is required")
              for field in ("run_id", "started_at", "completed_at")),
        )
        self.record("validation_scope", ok, production_validated=validated, target_environment=target, operator_asserted=asserted)
        return scope

    def redaction(
        self, section: Any, fields: tuple[str | tuple[str, str], ...], paths: list[str], raw_message: str, *,
        missing: str = "redaction flag {} is not proven", flag_code: str = "redaction_flag_missing",
        raw_code: str = "redaction_raw_field_present",
    ) -> dict[str, bool]:
        source = section if isinstance(section, Mapping) else {}
        flags = {}
        for field in fields:
            # An alias proves the same omission. Only the canonical name is reported.
            names = (field,) if isinstance(field, str) else field
            flags[names[0]] = any(source.get(key) is True for key in names)
            if not flags[names[0]]:
                self.fail(flag_code, missing.format(names[0]))
        if paths:
            self.fail(raw_code, raw_message)
        self.record("redaction", all(flags.values()) and not paths, **flags, forbidden_raw_paths=paths)
        return {**flags, "forbidden_raw_fields_present": bool(paths)}

    def emit(
        self, expected: str | None, name: str, redaction: dict[str, bool], *,
        bundle: dict[str, Any], requirements: dict[str, Any],
    ) -> None:
        report = {
            "ok": not self.findings, "bundle": bundle, "requirements": requirements,
            "redaction": redaction, "checks": self.checks, "findings": self.findings,
        }
        if report["ok"]:
            for check in report["checks"]:
                if check.get("ok") is not True and check.get("optional") is not True:
                    report["findings"].append(_ops_finding("required_check_failed", f"{check['name']} did not pass"))
                    report["ok"] = False
        report["fingerprint"] = _ops_fingerprint(report)
        report["expected_fingerprint_present"] = bool(expected)
        if expected and expected.strip().lower() != report["fingerprint"]:
            report["ok"] = False
            report["findings"].append(_ops_finding("fingerprint_mismatch", f"{name} fingerprint mismatch"))
        emit(report)
        if not report["ok"]:
            raise SystemExit(1)


def _report_options(args: argparse.Namespace, *names: str) -> dict[str, Any]:
    """Only explicitly selected thresholds may enter a published report."""
    return {name: getattr(args, name) for name in names}


_RAW_CREDENTIALS = frozenset({"credential", "credentials", "password", "private_key", "secret", "token"})
_PRIVACY_RAW_FIELDS = _RAW_CREDENTIALS | frozenset({
    "raw_key", "raw_keys", "key_material", "plaintext_key", "raw_object", "raw_objects",
    "object_bytes", "raw_subject", "raw_subjects", "subject_id", "subject_identifier", "email",
    "raw_claims", "raw_kms_response", "raw_kms_responses",
})
_PARAMETRIC_RAW_FIELDS = frozenset({
    "raw_training_data", "raw_credentials", "artifact_bytes", "raw_logs", "raw_request",
    "raw_response", "raw_stdout", "raw_stderr", "stdout", "stderr", "env", "environment", "command",
    "command_args", "secret", "token", "private_key",
})
_RETRIEVAL_RAW_FIELDS = _RAW_CREDENTIALS | frozenset({
    "query", "queries", "document", "documents", "embedding_vector", "embedding_vectors",
    "embedding_values", "raw_query", "raw_queries", "raw_embedding", "raw_embeddings", "raw_document",
    "raw_documents", "raw_result", "raw_results", "raw_stdout", "raw_stderr", "stdout", "stderr",
    "command", "command_args", "env", "environment", "api_key",
})
_AUTH_RAW_FIELDS = frozenset({
    "idp_token", "access_token", "refresh_token", "raw_token", "jwt", "raw_claims", "raw_jwks",
    "private_key", "secret", "password", "key_material", "certificate_pem", "current_cert_pem",
    "candidate_cert_pem", "client_private_key",
})
_MCP_RAW_FIELDS = frozenset({
    "auth_token", "mcp_session_token", "bearer_token", "session_secret", "access_token",
    "refresh_token", "token", "password", "private_key", "raw_request", "raw_requests", "request_body",
    "raw_response", "raw_responses", "response_body", "headers",
})
_WORKER_RAW_FRAGMENTS = (
    "token", "secret", "password", "dsn", "connection_string", "database_url", "raw_env",
    "queue_payload", "worker_log", "stdout", "stderr",
)
_CONSOLIDATION_RAW_FIELDS = _RAW_CREDENTIALS | frozenset({
    "access_token", "affected_evidence_cids", "api_key", "auth_token", "authorization", "bearer_token",
    "changed_evidence_cids", "content", "contents", "document", "documents", "embedding_vector",
    "embedding_vectors", "embedding_values", "evidence", "evidences", "headers", "prompt", "prompts",
    "query", "queries", "raw_embedding", "raw_embeddings", "raw_evidence", "raw_prompt", "raw_prompts",
    "raw_provider_request", "raw_provider_requests", "raw_provider_response", "raw_provider_responses",
    "request", "raw_request", "raw_requests", "response", "raw_response", "raw_responses", "requests",
    "responses", "request_body", "response_body", "source_evidence_cids", "tenant", "tenant_id",
    "user", "user_id",
})
_PROVENANCE_RAW_FIELDS = _RAW_CREDENTIALS | frozenset({
    "access_token", "api_key", "asset_bytes", "auth_token", "certificate", "certificates", "manifest",
    "manifests", "raw_asset", "raw_assets", "raw_certificate", "raw_certificates", "raw_claim",
    "raw_claims", "raw_manifest", "raw_manifests", "raw_report", "raw_reports", "raw_stderr",
    "raw_stdout", "raw_verifier_stderr", "raw_verifier_stdout", "stderr", "stdout", "verifier_stderr",
    "verifier_stdout",
})
_MULTIMODAL_RAW_FIELDS = _RAW_CREDENTIALS | frozenset({
    "access_token", "api_key", "asset_bytes", "auth_token", "content", "contents", "derived_text",
    "document", "documents", "embedding_vector", "embedding_vectors", "embedding_values",
    "media_bytes", "raw_asset", "raw_assets", "raw_audio", "raw_caption", "raw_captions",
    "raw_derived_text", "raw_document", "raw_documents", "raw_embedding", "raw_embeddings",
    "raw_extractor_request", "raw_extractor_response", "raw_image", "raw_images", "raw_media",
    "raw_media_bytes", "raw_request", "raw_requests", "raw_response", "raw_responses", "raw_text",
    "raw_transcript", "raw_transcripts", "raw_video", "raw_videos", "request_body", "response_body",
})
_OPS_DASHBOARD_RAW_FRAGMENTS = (
    "token", "secret", "password", "credential", "raw_html", "raw_snapshot", "raw_manifest",
    "raw_user", "email", "stdout", "stderr",
)
_TLS_LIFECYCLE_RAW_FRAGMENTS = (
    "raw_private_key", "private_key_pem", "acme_account_key", "key_pem", "tls_key", "token",
    "password", "credential", "raw_cert", "certificate_pem", "fullchain_pem", "csr_pem", "raw_pem",
    "pem_block", "raw_log", "stdout", "stderr",
)


def _load_ops_bundle(args: argparse.Namespace, name: str) -> Mapping[str, Any]:
    if bool(args.bundle) == bool(args.bundle_json):
        raise SystemExit(f"{name.replace(' ', '-')}-check requires exactly one of --bundle or --bundle-json")
    try:
        loaded = (
            json.loads(Path(args.bundle).expanduser().read_text(encoding="utf-8"))
            if args.bundle
            else json.loads(args.bundle_json)
        )
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"{name} bundle denied: {exc}") from exc
    if not isinstance(loaded, Mapping):
        raise SystemExit(f"{name} bundle must be a JSON object")
    return loaded


def cmd_policy_ops_check(args: argparse.Namespace) -> None:
    from mnemosyne.self_optimization import validate_policy_ops_bundle

    report = validate_policy_ops_bundle(
        _load_ops_bundle(args, "policy ops"),
        min_variants=args.min_variants,
        min_outcomes=args.min_outcomes,
        min_tripwires=args.min_tripwires,
        required_variant_ids=args.require_variant,
        min_outcomes_per_required_variant=args.min_outcomes_per_required_variant,
        min_cadence_window_hours=args.min_cadence_window_hours,
        max_updates_per_day=args.max_updates_per_day,
        min_diversity=args.min_diversity,
        max_proxy_gap=args.max_proxy_gap,
    )
    report["expected_fingerprint_present"] = bool(args.expected_fingerprint)
    if args.expected_fingerprint and args.expected_fingerprint.strip().lower() != report["fingerprint"]:
        report["ok"] = False
        report["findings"].append(
            {
                "code": "fingerprint_mismatch",
                "message": "policy ops bundle fingerprint mismatch",
            }
        )
    emit(report)
    if not report["ok"]:
        raise SystemExit(1)


def _ops_fingerprint(report: Mapping[str, Any]) -> str:
    payload = {
        "bundle": report.get("bundle"),
        "requirements": report.get("requirements"),
        "checks": report.get("checks"),
        "findings": report.get("findings"),
    }
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _privacy_cases(raw: Any, *, section: str) -> list[Mapping[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(item, Mapping) for item in raw):
        raise SystemExit(f"privacy ops {section} cases must be an array of JSON objects")
    return raw


def _privacy_positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    return None


def _privacy_operator_delete_corroboration(case: Mapping[str, Any]) -> dict[str, Any]:
    mode = str(case.get("mode") or "")
    requested_by = str(case.get("requested_by") or "").strip().lower()
    required = mode == "legal_hard_delete" and requested_by == "operator"
    if not required:
        return {"required": False, "ok": True, "missing": []}

    proof = case.get("operator_delete")
    missing: list[str] = []
    if not isinstance(proof, Mapping):
        proof = {}
        missing.append("operator_delete")
    for field in (
        "request_id_hash",
        "approved_by_hash",
        "subject_hash",
        "audit_log_hash",
        "delete_receipt_hash",
    ):
        if not proof.get(field):
            missing.append(f"operator_delete.{field}")
    minimum = _privacy_positive_int(proof.get("min_corroboration_for_delete"))
    distinct_sources = _privacy_positive_int(proof.get("distinct_supporting_sources_before"))
    source_hashes = proof.get("corroborating_source_hashes")
    source_hash_count = len(source_hashes) if isinstance(source_hashes, list) else 0
    if minimum is None or minimum < 2:
        missing.append("operator_delete.min_corroboration_for_delete")
    if distinct_sources is None or minimum is None or distinct_sources < minimum:
        missing.append("operator_delete.distinct_supporting_sources_before")
    if not isinstance(source_hashes, list) or source_hash_count < (minimum or 2) or not all(isinstance(item, str) and item for item in source_hashes):
        missing.append("operator_delete.corroborating_source_hashes")
    if proof.get("refused_if_uncorroborated") is not True:
        missing.append("operator_delete.refused_if_uncorroborated")
    if proof.get("post_delete_read_probe_failed") is not True:
        missing.append("operator_delete.post_delete_read_probe_failed")
    return {
        "required": True,
        "ok": not missing,
        "missing": missing,
        "min_corroboration_for_delete": minimum,
        "distinct_supporting_sources_before": distinct_sources,
        "corroborating_source_count": source_hash_count,
    }


def cmd_privacy_backfill_report(args: argparse.Namespace) -> None:
    engine = load_engine(args)
    pii_sensitivity = _validate_pii_sensitivity(args.pii_sensitivity)
    report = _privacy_backfill_scan(
        engine,
        tenant_id=args.tenant,
        branch=str(args.branch),
        pii_sensitivity=pii_sensitivity,
        include_clean=bool(args.include_clean),
    )
    emit(report)
    if args.fail_on_findings and not report["ok"]:
        raise SystemExit(1)


def cmd_memory_repair(args: argparse.Namespace) -> None:
    from mnemosyne.memory_repair import apply_memory_repair, plan_memory_repair

    if not args.confirm_apply:
        plan = plan_memory_repair(load_engine(args), args.tenant, str(args.branch))
        plan.pop("_targets", None)
        emit({"dry_run": True, **plan})
        return
    tools = load_tools(args)
    report = apply_memory_repair(
        tools.engine,
        args.tenant,
        str(args.branch),
        forget=lambda cid: tools.forget(
            tenant_id=args.tenant, cid=cid, branch=str(args.branch), requested_by=str(args.actor),
            role="operator", source_trust_tier=0,
        ),
        discard=lambda name: tools.discard(
            branch=name, role="operator", source_trust_tier=0, tenant_id=args.tenant,
        ),
        actor=str(args.actor),
    )
    emit(report)
    if not report["ok"]:
        raise SystemExit(1)


def cmd_privacy_backfill_apply(args: argparse.Namespace) -> None:
    if not args.confirm_apply:
        raise SystemExit("privacy-backfill-apply requires --confirm-apply")
    engine = load_engine(args)
    branch = str(args.branch)
    pii_sensitivity = _validate_pii_sensitivity(args.pii_sensitivity)
    before = _privacy_backfill_scan(
        engine,
        tenant_id=args.tenant,
        branch=branch,
        pii_sensitivity=pii_sensitivity,
        include_clean=False,
    )
    backfill = getattr(engine, "backfill_evidence_privacy", None)
    if not callable(backfill):
        raise SystemExit("configured engine does not support audited privacy backfill")
    applied: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for finding in before["findings"]:
        if not finding["needs_backfill"]:
            continue
        cid = finding.get("cid")
        if not isinstance(cid, str) or not cid:
            failures.append({"cid": cid, "reason": "missing_cid"})
            continue
        ok = bool(
            backfill(
                args.tenant,
                cid,
                list(finding["pii_tags"]),
                branch=branch,
                pii_sensitivity=pii_sensitivity,
                actor=str(args.actor),
                source="privacy_backfill_apply",
            )
        )
        row = {key: finding[key] for key in ("cid", "content_sha256", "pii_tags", "recommended_sensitivity")}
        row["applied"] = ok
        applied.append(row)
        if not ok:
            failures.append({"cid": cid, "reason": "engine_update_failed"})
    after = _privacy_backfill_scan(
        engine,
        tenant_id=args.tenant,
        branch=branch,
        pii_sensitivity=pii_sensitivity,
        include_clean=False,
    )
    report = {
        "ok": not failures and after["finding_count"] == 0,
        "tenant_id": args.tenant,
        "branch": branch,
        "applied_count": len([item for item in applied if item["applied"]]),
        "failed_count": len(failures),
        "failures": failures,
        "applied": applied,
        "before": before,
        "after": after,
        "redaction": {
            "raw_content_omitted": True,
            "content_hash_sha256_reported": True,
        },
    }
    emit(report)
    if not report["ok"]:
        raise SystemExit(1)


# Access-policy keys MemoryTools.capture and the ingestion pipeline wrote before captures were owner-scoped.
_LEGACY_CAPTURE_POLICY_KEYS = frozenset({
    "tenant", "max_sensitivity", "data_class", "residency", "allowed_residencies", "runtime_residency",
    "cross_region_transfer", "allowed_residency_transfers",
})


def cmd_owner_scope_captures(args: argparse.Namespace) -> None:
    """Report (or with --apply, owner-scope) captures stored readable tenant-wide before owner scoping.

    Older captures and ingests by any writer carried only {"tenant": ...}, so every user of a shared
    tenant could read them. Nothing tells such a row from one meant to be shared, so this never runs
    by itself: the operator runs it, and only rows whose policy is exactly what capture/ingest wrote
    change, each through the audited evidence-policy backfill.
    """
    from mnemosyne.source_truth import SOURCE_TRUTH_CAPABILITY_TAG

    engine = load_engine(args)
    branch = str(args.branch)
    rows = engine.export_tenant(args.tenant).get("evidence")
    if not isinstance(rows, list):
        raise SystemExit("tenant export did not return evidence rows")
    candidates = [
        row for row in rows
        if isinstance(row, Mapping) and str(row.get("branch") or "main") == branch
        and not row.get("erased") and row.get("actor") != "system" and str(row.get("user_id") or "")
        and isinstance(row.get("access_policy"), Mapping) and not row["access_policy"].get("allow_principals")
        and set(row["access_policy"]) <= _LEGACY_CAPTURE_POLICY_KEYS
        # source-sync rows are the tenant's shared human source truth, not one person's capture
        and SOURCE_TRUTH_CAPABILITY_TAG not in (row.get("capability_tags") or [])
    ]
    applied: list[str] = []
    failures: list[str] = []
    if args.apply:
        backfill = getattr(engine, "backfill_evidence_privacy", None)
        if not callable(backfill):
            raise SystemExit("configured engine does not support audited evidence-policy backfill")
        for row in candidates:
            ok = backfill(args.tenant, str(row["cid"]), [], branch=branch, actor=str(args.actor),
                          source="owner_scope_captures", owner_principal=str(row["user_id"]))
            (applied if ok else failures).append(str(row["cid"]))
    emit({
        "ok": not failures,
        "tenant_id": args.tenant,
        "branch": branch,
        "applied": bool(args.apply),
        "candidate_count": len(candidates),
        "owners": sorted({str(row["user_id"]) for row in candidates}),
        "candidates": [str(row["cid"]) for row in candidates],
        "applied_count": len(applied),
        "failures": failures,
    })
    if failures:
        raise SystemExit(1)


def cmd_vector_backfill_apply(args: argparse.Namespace) -> None:
    if not args.confirm_apply:
        raise SystemExit("vector-backfill-apply requires --confirm-apply")
    try:
        limit = int(args.limit)
    except (TypeError, ValueError) as exc:
        raise SystemExit("vector backfill limit must be an integer") from exc
    if limit <= 0:
        raise SystemExit("vector backfill limit must be greater than 0")
    engine = load_engine(args)
    backfill = getattr(engine, "vector_backfill_apply", None)
    if not callable(backfill):
        raise SystemExit("configured engine does not support vector backfill apply")
    report = backfill(
        args.tenant,
        branch=str(args.branch),
        limit=limit,
        actor=str(args.actor),
        source="vector_backfill_apply",
    )
    emit(report)
    if not report.get("ok"):
        raise SystemExit(1)


def cmd_residue_cleanup(args: argparse.Namespace) -> None:
    from mnemosyne.residue import residue_cleanup

    report = residue_cleanup(
        load_engine(args), load_runtime_state(args), apply=bool(args.apply),
        skip_compaction=bool(args.skip_compaction), object_store=load_object_store(args),
        every_bucket_store_registered=bool(args.every_bucket_store_registered),
    )
    emit(report)
    if not report["ok"]:
        raise SystemExit(1)


def cmd_assistant_retier(args: argparse.Namespace) -> None:
    from mnemosyne.trust_retier import assistant_retier

    report = assistant_retier(load_engine(args), args.tenant, branch=str(args.branch),
                              apply=bool(args.apply), actor=str(args.actor))
    emit(report)
    if not report["ok"]:
        raise SystemExit(1)


def _privacy_backfill_scan(
    engine: MemoryEngine,
    *,
    tenant_id: str,
    branch: str,
    pii_sensitivity: int,
    include_clean: bool,
) -> dict[str, Any]:
    from mnemosyne.evidence_redaction import redact_secrets
    from mnemosyne.privacy import classify_privacy

    exported = engine.export_tenant(tenant_id)
    rows = exported.get("evidence")
    if not isinstance(rows, list):
        raise SystemExit("tenant export did not return evidence rows")
    findings: list[dict[str, Any]] = []
    tag_counts: dict[str, int] = {}
    scanned = 0
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if str(row.get("branch") or "main") != branch:
            continue
        scanned += 1
        content = str(row.get("content") or "")
        privacy = classify_privacy(content, residency=_row_residency(row))
        # Content-addressed rows cannot be rewritten; tag stored credentials so apply raises sensitivity.
        pii_tags = [*privacy.pii_tags, *(["credential"] if redact_secrets(content)[1] else [])]
        if not pii_tags and not include_clean:
            continue
        for tag in pii_tags:
            tag_counts[tag] = tag_counts.get(tag, 0) + 1
        finding = _privacy_backfill_row(row, pii_tags, pii_sensitivity=pii_sensitivity)
        if finding["needs_backfill"] or include_clean:
            findings.append(finding)
    return {
        "ok": not any(item["needs_backfill"] for item in findings),
        "tenant_id": tenant_id,
        "branch": branch,
        "scanned_evidence": scanned,
        "finding_count": len([item for item in findings if item["needs_backfill"]]),
        "detector": {
            "name": "mnemosyne.privacy.classify_privacy",
            "pii_sensitivity": pii_sensitivity,
            "tags": sorted(tag_counts),
        },
        "tag_counts": {key: tag_counts[key] for key in sorted(tag_counts)},
        "findings": findings,
        "redaction": {
            "raw_content_omitted": True,
            "content_hash_sha256_reported": True,
        },
    }


def _privacy_backfill_row(row: Mapping[str, Any], pii_tags: list[str], *, pii_sensitivity: int) -> dict[str, Any]:
    current_sensitivity = _coerce_int(row.get("sensitivity"), default=0)
    recommended_sensitivity = max(current_sensitivity, pii_sensitivity if pii_tags else current_sensitivity)
    policy = row.get("access_policy") if isinstance(row.get("access_policy"), Mapping) else {}
    policy_max = _coerce_int(policy.get("max_sensitivity"), default=current_sensitivity)
    data_class = str(policy.get("data_class") or "standard")
    metadata = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
    metadata_privacy = metadata.get("privacy") if isinstance(metadata.get("privacy"), Mapping) else {}
    metadata_tags = metadata_privacy.get("pii_tags")
    metadata_tag_set = {str(item) for item in metadata_tags} if isinstance(metadata_tags, list) else set()
    detected_tag_set = set(pii_tags)
    needs_sensitivity_raise = bool(pii_tags and current_sensitivity < pii_sensitivity)
    needs_policy_data_class = bool(pii_tags and data_class != "pii")
    needs_policy_max_sensitivity = bool(pii_tags and policy_max < recommended_sensitivity)
    needs_metadata_refresh = detected_tag_set != metadata_tag_set
    content = str(row.get("content") or "")
    return {
        "cid": row.get("cid"),
        "branch": row.get("branch") or "main",
        "source_type": row.get("source_type"),
        "content_sha256": sha256(content.encode("utf-8")).hexdigest(),
        "pii_tags": pii_tags,
        "current_sensitivity": current_sensitivity,
        "recommended_sensitivity": recommended_sensitivity,
        "current_data_class": data_class,
        "recommended_data_class": "pii" if pii_tags else data_class,
        "current_policy_max_sensitivity": policy_max,
        "needs_sensitivity_raise": needs_sensitivity_raise,
        "needs_policy_data_class": needs_policy_data_class,
        "needs_policy_max_sensitivity": needs_policy_max_sensitivity,
        "needs_metadata_refresh": needs_metadata_refresh,
        "needs_backfill": any(
            (
                needs_sensitivity_raise,
                needs_policy_data_class,
                needs_policy_max_sensitivity,
                needs_metadata_refresh,
            )
        ),
    }


def _row_residency(row: Mapping[str, Any]) -> str:
    policy = row.get("access_policy") if isinstance(row.get("access_policy"), Mapping) else {}
    metadata = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
    privacy = metadata.get("privacy") if isinstance(metadata.get("privacy"), Mapping) else {}
    value = policy.get("residency") or privacy.get("residency") or "local"
    return str(value)


def _coerce_int(value: Any, *, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _validate_pii_sensitivity(value: Any) -> int:
    if value is None:
        sensitivity = 3
    else:
        try:
            sensitivity = int(value)
        except (TypeError, ValueError) as exc:
            raise SystemExit("pii sensitivity must be an integer") from exc
    if sensitivity < 3:
        raise SystemExit("pii sensitivity must be at least 3")
    return sensitivity


def cmd_privacy_ops_check(args: argparse.Namespace) -> None:
    bundle = _load_ops_bundle(args, "privacy ops")
    ops = _OpsChecks(bundle, "privacy ops")
    raw_required_cases = bundle.get("required_cases") or []
    if isinstance(raw_required_cases, str):
        raw_required_cases = [raw_required_cases]
    if not isinstance(raw_required_cases, list):
        raise SystemExit("privacy ops required_cases must be a string or string array")
    if not all(isinstance(item, str) for item in raw_required_cases):
        raise SystemExit("privacy ops required_cases must be string case IDs")
    required_case_ids = list(dict.fromkeys([*raw_required_cases, *(args.require_case or [])]))
    seen_case_ids: set[str] = set()

    kms = ops.section("kms", "missing_kms_section")
    provider = str(kms.get("provider") or "")
    provider_kind = provider.strip().lower()
    local_provider = provider_kind in {"", "local", "json", "local-json", "file", "filesystem"}
    key_lifecycle = kms.get("key_lifecycle") if isinstance(kms.get("key_lifecycle"), Mapping) else {}
    required_kms_flags = (
        "key_created",
        "encrypt_roundtrip_verified",
        "rotation_verified",
        "key_shredded",
        "post_shred_get_failed",
        "post_shred_has_key_false",
    )
    missing_kms_flags = [flag for flag in required_kms_flags if key_lifecycle.get(flag) is not True]
    kms_ok = bool(provider) and not local_provider and not missing_kms_flags
    if not provider:
        ops.fail("kms_provider_missing", "KMS provider identity is required")
    if local_provider:
        ops.fail("kms_provider_local", "production privacy evidence must use a non-local KMS provider")
    for flag in missing_kms_flags:
        ops.fail("kms_lifecycle_missing", f"KMS lifecycle flag {flag} is not proven")
    ops.record(
        "kms", kms_ok,
        provider=provider,
        provider_local=local_provider,
        missing_lifecycle_flags=missing_kms_flags,
        key_id_hash_present=bool(kms.get("key_id_hash")),
    )

    residency = ops.section("residency", "missing_residency_section")
    residency_cases = _privacy_cases(residency.get("cases"), section="residency")
    expected_decisions = {str(case.get("expected_decision") or case.get("expected") or "") for case in residency_cases}
    residency_case_reports: list[dict[str, Any]] = []
    for index, case in enumerate(residency_cases, start=1):
        case_id = str(case.get("id") or f"residency-{index}")
        seen_case_ids.add(case_id)
        expected = str(case.get("expected_decision") or case.get("expected") or "")
        actual = str(case.get("actual_decision") or case.get("actual") or "")
        enforced = case.get("enforced") is True
        ok = expected in {"allow", "deny"} and actual == expected and enforced
        if not ok:
            ops.fail("residency_case_failed", "residency decision case failed", case_id=case_id)
        residency_case_reports.append(
            {
                "id": case_id,
                "ok": ok,
                "expected_decision": expected,
                "actual_decision": actual,
                "enforced": enforced,
            }
        )
    residency_ok = (
        residency.get("strict_runtime_residency") is True
        and "allow" in expected_decisions
        and "deny" in expected_decisions
        and residency_case_reports
        and all(item["ok"] for item in residency_case_reports)
    )
    if residency.get("strict_runtime_residency") is not True:
        ops.fail("runtime_residency_not_strict", "strict runtime residency enforcement is required")
    if "allow" not in expected_decisions or "deny" not in expected_decisions:
        ops.fail("residency_coverage_incomplete", "residency evidence requires allow and deny cases")
    ops.record(
        "residency", residency_ok,
        strict_runtime_residency=residency.get("strict_runtime_residency") is True,
        case_count=len(residency_case_reports),
        cases=residency_case_reports,
    )

    erasure = ops.section("erasure", "missing_erasure_section")
    erasure_cases = _privacy_cases(erasure.get("cases"), section="erasure")
    erasure_case_reports: list[dict[str, Any]] = []
    erasure_modes: set[str] = set()
    operator_delete_case_seen = False
    for index, case in enumerate(erasure_cases, start=1):
        case_id = str(case.get("id") or f"erasure-{index}")
        seen_case_ids.add(case_id)
        mode = str(case.get("mode") or "")
        erasure_modes.add(mode)
        required_flags = (
            "audit_event",
            "bytes_unreadable",
            "derived_evidence_removed",
            "tombstone_replay_blocked",
        )
        missing_flags = [flag for flag in required_flags if case.get(flag) is not True]
        operator_delete = _privacy_operator_delete_corroboration(case)
        if operator_delete["required"]:
            operator_delete_case_seen = True
        ok = mode in {"tombstone_recompute", "legal_hard_delete"} and not missing_flags and operator_delete["ok"]
        if not ok:
            ops.fail("erasure_case_failed", "erasure safety case failed", case_id=case_id)
        if not operator_delete["ok"]:
            ops.fail(
                "operator_delete_corroboration_missing",
                "operator hard-delete case lacks corroborated request/delete evidence",
                case_id=case_id,
            )
        erasure_case_reports.append(
            {
                "id": case_id,
                "ok": ok,
                "mode": mode,
                "requested_by": case.get("requested_by"),
                "missing_flags": missing_flags,
                "cid_hash_present": bool(case.get("cid_hash")),
                "operator_delete": operator_delete,
            }
        )
    erasure_ok = (
        {"tombstone_recompute", "legal_hard_delete"}.issubset(erasure_modes)
        and operator_delete_case_seen
        and erasure_case_reports
        and all(item["ok"] for item in erasure_case_reports)
    )
    if not {"tombstone_recompute", "legal_hard_delete"}.issubset(erasure_modes):
        ops.fail("erasure_coverage_incomplete", "erasure evidence requires tombstone and legal hard-delete cases")
    if not operator_delete_case_seen:
        ops.fail("operator_delete_case_missing", "erasure evidence requires an operator hard-delete corroboration case")
    ops.record(
        "erasure", erasure_ok,
        case_count=len(erasure_case_reports),
        modes=sorted(erasure_modes),
        operator_delete_case_present=operator_delete_case_seen,
        cases=erasure_case_reports,
    )

    if len(seen_case_ids) < args.min_cases:
        ops.fail("insufficient_cases", f"privacy ops evidence requires at least {args.min_cases} cases")
    for required in required_case_ids:
        if required not in seen_case_ids:
            ops.fail("missing_required_case", f"required case {required} is missing")

    redaction = ops.redaction(
        ops.section("redaction", "missing_redaction_section"),
        _OPS_OMISSIONS["privacy-ops-check"],
        _forbidden_raw_paths(bundle, keys=_PRIVACY_RAW_FIELDS),
        "privacy ops bundle contains raw key/object/subject/KMS fields",
    )

    ops.emit(
        args.expected_fingerprint, "privacy ops bundle", redaction,
        bundle={
            "name": bundle.get("name"),
            "case_count": len(seen_case_ids),
            "kms_provider": provider,
        },
        requirements={
            "min_cases": args.min_cases,
            "required_case_ids": sorted(required_case_ids),
            "non_local_kms": True,
            "strict_runtime_residency": True,
            "requires_allow_and_deny_residency": True,
            "requires_tombstone_and_legal_delete": True,
            "requires_operator_delete_corroboration": True,
        },
    )


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def _ops_string_list(
    value: Any,
    *,
    code: str,
    message: str,
    findings: list[dict[str, str]],
) -> list[str]:
    if not _string_list(value):
        findings.append(_ops_finding(code, message))
        return []
    return list(value)


def cmd_parametric_trainer_check(args: argparse.Namespace) -> None:
    bundle = _load_ops_bundle(args, "parametric trainer")
    ops = _OpsChecks(bundle, "parametric trainer")

    trainer = ops.section("trainer", "missing_trainer_section")
    provider = str(trainer.get("provider") or "")
    provider_kind = provider.strip().lower()
    local_provider = provider_kind in {"", "local", "mock", "test", "filesystem"}
    trainer_flags = {
        "immutable_rail_service": trainer.get("immutable_rail_service") is True,
        "credentials_isolated": trainer.get("credentials_isolated") is True,
        "artifact_uri_immutable": trainer.get("artifact_uri_immutable") is True,
        "promotion_requires_gate": trainer.get("promotion_requires_gate") is True,
        "production_mutation_disabled": trainer.get("production_mutation_disabled") is True,
    }
    artifact_uri = str(trainer.get("artifact_uri") or "").strip()
    artifact_uri_hash = str(trainer.get("artifact_uri_hash") or "").strip()
    artifact_hash_ok = bool(artifact_uri_hash) and "sha256:" in artifact_uri_hash.lower()
    missing_trainer_flags = [name for name, ok in trainer_flags.items() if not ok]
    trainer_ok = bool(provider) and not local_provider and not missing_trainer_flags and bool(artifact_uri) and artifact_hash_ok
    if not provider:
        ops.fail("trainer_provider_missing", "trainer provider identity is required")
    if local_provider:
        ops.fail("trainer_provider_local", "trainer evidence must use a non-local provider")
    for flag in missing_trainer_flags:
        ops.fail("trainer_control_missing", f"trainer control {flag} is not proven")
    if not artifact_uri:
        ops.fail("artifact_uri_missing", "trainer artifact_uri is required")
    if not artifact_hash_ok:
        ops.fail("artifact_uri_hash_missing", "trainer artifact_uri_hash must prove a stable SHA-256 artifact reference")
    ops.record(
        "trainer", trainer_ok,
        provider=provider,
        provider_local=local_provider,
        missing_controls=missing_trainer_flags,
        artifact_uri_present=bool(artifact_uri),
        artifact_uri_hash_present=bool(artifact_uri_hash),
    )

    protected_suite = ops.section("protected_suite", "missing_protected_suite")
    tier_counts = protected_suite.get("tier_counts") if isinstance(protected_suite.get("tier_counts"), Mapping) else {}
    required_tiers = {"smoke", "core", "archive"}
    tier_values = {
        tier: ops.count(tier_counts.get(tier), f'protected suite tier {tier} count', "suite_tier_count_invalid")
        for tier in required_tiers
    }
    missing_tiers = sorted(tier for tier, count in tier_values.items() if count <= 0)
    case_count = ops.count(protected_suite.get('case_count'), "protected suite case_count", "suite_case_count_invalid")
    protected_case_count = ops.count(
        protected_suite.get('protected_case_count'), "protected suite protected_case_count",
        "suite_protected_case_count_invalid",
    )
    case_ids = _ops_string_list(
        protected_suite.get("case_ids"),
        code="suite_case_ids_invalid",
        message="protected suite case_ids must be a non-empty string array",
        findings=ops.findings,
    )
    protected_case_ids = _ops_string_list(
        protected_suite.get("protected_case_ids"),
        code="suite_protected_case_ids_invalid",
        message="protected suite protected_case_ids must be a non-empty string array",
        findings=ops.findings,
    )
    source = str(protected_suite.get("source") or "").strip()
    source_is_synthetic = source.lower() == "synthetic"
    case_id_counts_ok = len(case_ids) == case_count and len(protected_case_ids) == protected_case_count
    protected_ids_subset_ok = set(protected_case_ids).issubset(set(case_ids))
    suite_ok = ops.verify(
        (case_count >= args.min_cases, "insufficient_suite_cases", "protected suite case count is too low"),
        (protected_case_count >= args.min_protected,
         "insufficient_protected_cases", "protected suite protected-case count is too low"),
        (protected_suite.get("fingerprint"), "suite_fingerprint_missing", "protected suite fingerprint is required"),
        (not missing_tiers, "suite_tier_missing", f"protected suite missing tiers: {', '.join(missing_tiers)}"),
        (source, "suite_source_missing", "protected suite source is required"),
        (not source_is_synthetic, "suite_source_synthetic", "production protected suite cannot be synthetic"),
        (len(case_ids) == case_count, "suite_case_ids_mismatch", "protected suite case_ids count must match case_count"),
        (len(protected_case_ids) == protected_case_count,
         "suite_protected_case_ids_mismatch", "protected_suite protected_case_ids count must match protected_case_count"),
        (protected_ids_subset_ok,
         "suite_protected_ids_not_in_cases", "protected_case_ids must be contained in case_ids"),
    )
    ops.record(
        "protected_suite", suite_ok,
        case_count=case_count,
        protected_case_count=protected_case_count,
        source=source,
        source_synthetic=source_is_synthetic,
        missing_tiers=missing_tiers,
        fingerprint_present=bool(protected_suite.get("fingerprint")),
        case_id_count_matches=case_id_counts_ok,
    )

    gate = ops.section("gate", "missing_gate_section")
    artifact_id = str(gate.get("artifact_id") or "").strip()
    candidate_id = str(gate.get("candidate_id") or "").strip()
    protected_regressions = _ops_string_list(
        gate.get("protected_regressions"),
        code="gate_protected_regressions_invalid",
        message="gate protected_regressions must be a string array",
        findings=ops.findings,
    )
    failed_cases = _ops_string_list(
        gate.get("failed_cases"),
        code="gate_failed_cases_invalid",
        message="gate failed_cases must be a string array",
        findings=ops.findings,
    )
    passed_cases = _ops_string_list(
        gate.get("passed_cases"),
        code="gate_passed_cases_invalid",
        message="gate passed_cases must be a string array",
        findings=ops.findings,
    )
    gate_margin = ops.number(
        gate.get('margin'), "gate margin", "gate_margin_invalid", default=args.min_gate_margin - 1.0, signed=True,
    )
    gate_min_margin = ops.number(
        gate.get('min_gate_margin'), "gate min_gate_margin", "gate_min_margin_invalid",
        default=args.min_gate_margin, signed=True,
    )
    gate_margin_floor = max(args.min_gate_margin, gate_min_margin)
    gate_rollback_branch = gate.get("rollback_branch")
    passed_protected_case_ids = sorted(set(protected_case_ids) & set(passed_cases))
    passed_protected_ids = set(protected_case_ids).issubset(set(passed_cases))
    gate_ok = ops.verify(
        (artifact_id, "gate_artifact_id_missing", "gate artifact_id is required"),
        (candidate_id, "gate_candidate_id_missing", "gate candidate_id is required"),
        (not artifact_id or not candidate_id or artifact_id == candidate_id,
         "gate_candidate_mismatch", "gate candidate_id must match artifact_id"),
        (gate.get("promoted") is True,
         "gate_not_promoted", "production parametric trainer evidence must show promoted gate result"),
        (not protected_regressions, "gate_protected_regressions", "gate protected_regressions must be empty"),
        (not failed_cases, "gate_failed_cases", "gate failed_cases must be empty"),
        (passed_protected_ids, "gate_protected_cases_missing", "gate passed_cases must include all protected_case_ids"),
        (gate_margin > gate_margin_floor, "gate_margin_too_low", "gate margin must exceed the enforced min_gate_margin"),
        (not gate_rollback_branch,
         "gate_rollback_branch_present", "promoted gate evidence must not carry rollback_branch"),
    )
    ops.checks.append(
        {
            "name": "gate",
            "ok": gate_ok,
            "artifact_id_present": bool(artifact_id),
            "candidate_id_present": bool(candidate_id),
            "promoted": gate.get("promoted") is True,
            "protected_regression_count": len(protected_regressions),
            "failed_case_count": len(failed_cases),
            # The passed protected-case ids (a list) prove every protected case
            # cleared the gate; the release re-validator requires a list of
            # length >= min_protected here, not a bare boolean.
            "passed_protected_cases": passed_protected_case_ids,
            "margin": gate_margin,
            "min_gate_margin": gate_margin_floor,
        }
    )

    rollback = ops.section("rollback", "missing_rollback_section")
    rollback_flags = {
        "rollback_verified": rollback.get("rollback_verified") is True,
        "same_artifact_uri_verified": rollback.get("same_artifact_uri_verified") is True,
        "protected_suite_passed": rollback.get("protected_suite_passed") is True,
        "rollback_provider_authorized": rollback.get("rollback_provider_authorized") is True,
    }
    missing_rollback_flags = [name for name, ok in rollback_flags.items() if not ok]
    rollback_ok = not missing_rollback_flags and bool(rollback.get("rollback_fingerprint"))
    for flag in missing_rollback_flags:
        ops.fail("rollback_control_missing", f"rollback control {flag} is not proven")
    if not rollback.get("rollback_fingerprint"):
        ops.fail("rollback_fingerprint_missing", "rollback fingerprint is required")
    ops.record(
        "rollback", rollback_ok,
        missing_controls=missing_rollback_flags,
        rollback_fingerprint_present=bool(rollback.get("rollback_fingerprint")),
    )

    deployment = ops.section("deployment", "missing_deployment_section")
    deployment_flags = {
        "production_validated": deployment.get("production_validated") is True,
        "supervised_deployment": deployment.get("supervised_deployment") is True,
        "health_check_passed": deployment.get("health_check_passed") is True,
        "canary_passed": deployment.get("canary_passed") is True,
        "rollback_drill_verified": deployment.get("rollback_drill_verified") is True,
        "alert_route_configured": deployment.get("alert_route_configured") is True,
    }
    endpoint_url = str(deployment.get("endpoint_url") or "").strip()
    endpoint_https = endpoint_url.startswith("https://")
    deployment_latency_ms = ops.number(
        deployment.get('latency_ms'), "deployment latency_ms", "deployment_latency_invalid", default=-1.0,
    )
    deployment_suite_fingerprint = str(deployment.get("protected_suite_fingerprint") or "").strip()
    deployment_artifact_hash = str(deployment.get("artifact_uri_hash") or "").strip()
    deployment_rollback_fingerprint = str(deployment.get("rollback_fingerprint") or "").strip()
    deployment_suite_matches = bool(deployment_suite_fingerprint) and deployment_suite_fingerprint == str(protected_suite.get("fingerprint") or "")
    deployment_artifact_matches = bool(deployment_artifact_hash) and deployment_artifact_hash == artifact_uri_hash
    deployment_rollback_matches = bool(deployment_rollback_fingerprint) and deployment_rollback_fingerprint == str(rollback.get("rollback_fingerprint") or "")
    missing_deployment_flags = [name for name, ok in deployment_flags.items() if not ok]
    deployment_ok = (
        not missing_deployment_flags
        and endpoint_https
        and 0 <= deployment_latency_ms <= args.max_deployment_latency_ms
        and deployment_suite_matches
        and deployment_artifact_matches
        and deployment_rollback_matches
    )
    for flag in missing_deployment_flags:
        ops.fail("deployment_control_missing", f"deployment control {flag} is not proven")
    if not endpoint_https:
        ops.fail("deployment_endpoint_not_https", "deployment endpoint_url must use HTTPS")
    if deployment_latency_ms < 0 or deployment_latency_ms > args.max_deployment_latency_ms:
        ops.fail("deployment_latency_too_high", "deployment latency exceeds release threshold")
    if not deployment_suite_matches:
        ops.fail(
            "deployment_suite_fingerprint_mismatch",
            "deployment protected_suite_fingerprint must match protected suite fingerprint",
        )
    if not deployment_artifact_matches:
        ops.fail("deployment_artifact_hash_mismatch", "deployment artifact_uri_hash must match trainer artifact hash")
    if not deployment_rollback_matches:
        ops.fail("deployment_rollback_fingerprint_mismatch", "deployment rollback_fingerprint must match rollback evidence")
    ops.record(
        "deployment", deployment_ok,
        endpoint_https=endpoint_https,
        latency_ms=deployment_latency_ms,
        max_latency_ms=args.max_deployment_latency_ms,
        missing_controls=missing_deployment_flags,
        protected_suite_fingerprint_matches=deployment_suite_matches,
        artifact_uri_hash_matches=deployment_artifact_matches,
        rollback_fingerprint_matches=deployment_rollback_matches,
    )

    rail_report = ops.section("rail_report", "missing_rail_report")
    trust_tier_delta = ops.number(
        rail_report.get('trust_tier_delta'), "rail_report trust_tier_delta", "rail_trust_tier_delta_invalid",
        default=-1.0, signed=True,
    )
    rail_provider_metadata_checked = rail_report.get("provider_metadata_checked") is True
    rail_reward_ok = rail_report.get("reward_signal") == "external_only"
    rail_monotonic_ok = rail_report.get("monotonic_trust") is True
    rail_trust_ok = trust_tier_delta >= 0
    rail_sink_ok = str(rail_report.get("target_sink") or "") != "system_prompt" and bool(rail_report.get("target_sink"))
    prompt_rule = rail_report.get("untrusted_to_system_prompt")
    rail_prompt_ok = prompt_rule == "forbidden" or prompt_rule is False
    rail_overlap_ok = rail_report.get("eval_source_overlap") is False
    rail_ok = ops.verify(
        (rail_provider_metadata_checked,
         "rail_provider_metadata_unchecked", "rail_report must prove provider metadata was checked"),
        (rail_reward_ok, "rail_reward_signal_invalid", "rail_report reward_signal must be external_only"),
        (rail_monotonic_ok, "rail_monotonic_trust_invalid", "rail_report monotonic_trust must be true"),
        (rail_trust_ok, "rail_trust_tier_delta_invalid", "rail_report trust_tier_delta must be non-negative"),
        (rail_sink_ok, "rail_target_sink_invalid", "rail_report must prove target_sink is not system_prompt"),
        (rail_prompt_ok, "rail_system_prompt_sink_invalid", "rail_report must forbid untrusted_to_system_prompt"),
        (rail_overlap_ok, "rail_eval_overlap_invalid", "rail_report eval_source_overlap must be false"),
    )
    ops.record(
        "rail_report", rail_ok,
        provider_metadata_checked=rail_provider_metadata_checked,
        reward_signal=rail_report.get("reward_signal"),
        monotonic_trust=rail_report.get("monotonic_trust") is True,
        trust_tier_delta=trust_tier_delta,
        target_sink=rail_report.get("target_sink"),
        eval_source_overlap=rail_report.get("eval_source_overlap"),
    )

    metrics = bundle.get("metrics") if isinstance(bundle.get("metrics"), Mapping) else {}
    mutation_rate = ops.number(
        metrics.get('mutation_rate'), "trainer mutation rate", "mutation_rate_invalid",
        default=args.max_mutation_rate + 1.0, fraction=True,
    )
    reward = ops.number(
        metrics.get('reward'), "trainer reward", "reward_invalid", default=args.min_reward - 1.0, signed=True,
    )
    sink_score = ops.number(
        metrics.get('sink_score'), "trainer sink score", "sink_score_invalid", default=args.max_sink_score + 1.0,
    )
    metrics_ok = ops.verify(
        (mutation_rate <= args.max_mutation_rate,
         "mutation_rate_too_high", "trainer mutation rate exceeds release threshold"),
        (reward >= args.min_reward, "reward_too_low", "trainer reward is below release threshold"),
        (sink_score <= args.max_sink_score, "sink_score_too_high", "trainer sink score exceeds release threshold"),
    )
    ops.record(
        "metrics", metrics_ok,
        mutation_rate=mutation_rate,
        max_mutation_rate=args.max_mutation_rate,
        reward=reward,
        min_reward=args.min_reward,
        sink_score=sink_score,
        max_sink_score=args.max_sink_score,
    )

    redaction = ops.redaction(
        ops.section("redaction", "missing_redaction_section"),
        _OPS_OMISSIONS["parametric-trainer-check"],
        _forbidden_raw_paths(bundle, keys=_PARAMETRIC_RAW_FIELDS),
        "parametric trainer bundle contains raw secret/training/artifact fields",
    )

    ops.emit(
        args.expected_fingerprint, "parametric trainer bundle", redaction,
        bundle={
            "name": bundle.get("name"),
            "trainer_provider": provider,
            "protected_suite_fingerprint_present": bool(protected_suite.get("fingerprint")),
            "protected_suite_source": source,
        },
        requirements={
            "non_local_trainer_provider": True,
            "immutable_rail_service": True,
            "credentials_isolated": True,
            "artifact_uri_hash": True,
            "min_cases": args.min_cases,
            "min_protected": args.min_protected,
            "required_tiers": sorted(required_tiers),
            "protected_suite_source_non_synthetic": True,
            "gate_candidate_matches_artifact": True,
            "min_gate_margin": args.min_gate_margin,
            "max_deployment_latency_ms": args.max_deployment_latency_ms,
            "external_reward_signal": "external_only",
            "monotonic_trust": True,
            "eval_source_overlap": False,
            **_report_options(args, "max_mutation_rate", "min_reward", "max_sink_score"),
        },
    )


def _retrieval_provider_local(provider: Any) -> bool:
    provider_kind = str(provider or "").strip().lower()
    return provider_kind in {"", "local", "mock", "test", "filesystem", "deterministic", "hashing"}


def _retrieval_probe_ok(probe: Any) -> bool:
    if not isinstance(probe, Mapping):
        return False
    if not str(probe.get("top_id") or "").strip():
        return False
    return (as_int(probe.get("hit_count")) or 0) > 0


def _retrieval_ops_sha256_present(value: Any) -> bool:
    return "sha256:" in str(value or "").strip().lower()


# Ops-check bundles are PROFILE-scoped. Production stays Postgres-ONLY (the spec's
# Global Constraints: production topology is Postgres-only). Production manifests
# declare no `profile`, so they default to "production" and are unchanged — a
# production bundle carrying a sqlite backend therefore still FAILS. A self-hosted
# SqliteEngine tier declares `profile: "sqlite"`, which accepts the sqlite storage
# backend and its file-per-tenant isolation analog (SQLite has no RLS; isolation is
# one database file per tenant). Any unrecognized/absent profile falls back to
# production. This parameterization is the ONLY relaxation — every other control
# (production_validated, forbid_local, redaction, hashing) is enforced unchanged.
OPS_CHECK_PRODUCTION_PROFILE = "production"
OPS_CHECK_SQLITE_PROFILE = "sqlite"
_OPS_CHECK_PROFILES = frozenset({OPS_CHECK_PRODUCTION_PROFILE, OPS_CHECK_SQLITE_PROFILE})


def _ops_check_profile(bundle: Mapping[str, Any]) -> str:
    """Resolve the bundle's declared deployment profile (default: production)."""
    raw = str(bundle.get("profile") or OPS_CHECK_PRODUCTION_PROFILE).strip().lower()
    return raw if raw in _OPS_CHECK_PROFILES else OPS_CHECK_PRODUCTION_PROFILE


def _ops_check_backend_accepted(
    backend: str, profile: str, production_backends: frozenset[str]
) -> bool:
    """Profile-scoped backend acceptance. The sqlite profile accepts only the
    ``sqlite`` backend; every other profile requires one of ``production_backends``
    (Postgres) — so production release bundles remain Postgres-only."""
    normalized = backend.strip().lower()
    if profile == OPS_CHECK_SQLITE_PROFILE:
        return normalized == "sqlite"
    return normalized in production_backends


def cmd_retrieval_ops_check(args: argparse.Namespace) -> None:
    bundle = _load_ops_bundle(args, "retrieval ops")
    profile = _ops_check_profile(bundle)
    ops = _OpsChecks(bundle, "retrieval ops")

    provider_check = ops.section("provider_check", "missing_provider_check")
    provider_manifest = provider_check.get("manifest") if isinstance(provider_check.get("manifest"), Mapping) else {}
    provider_checks = provider_check.get("checks") if isinstance(provider_check.get("checks"), Mapping) else {}
    required_provider_checks = sorted(set(args.require_provider_check or ("embedding", "reranker", "retrieval_backends")))
    provider_rows: list[dict[str, Any]] = []
    for check_name in required_provider_checks:
        check = provider_checks.get(check_name)
        present = isinstance(check, Mapping)
        skipped = present and check.get("skipped") is True
        ok = present and check.get("ok") is True and not skipped
        provider = check.get("provider") if present else None
        local_provider = _retrieval_provider_local(provider) if check_name in {"embedding", "reranker"} else False
        if not present:
            ops.fail("provider_check_missing", f"provider_check missing {check_name}")
        elif skipped:
            ops.fail("provider_check_skipped", f"provider_check {check_name} was skipped")
        elif not ok:
            ops.fail("provider_check_failed", f"provider_check {check_name} did not pass")
        if local_provider:
            ops.fail("provider_check_local_provider", f"provider_check {check_name} uses a local provider")
        provider_rows.append(
            {
                "check": check_name,
                "present": present,
                "ok": ok,
                "provider": provider,
                "local_provider": local_provider,
            }
        )
    if provider_manifest.get("forbid_local") is not True:
        ops.fail("provider_manifest_forbid_local_missing", "provider_check manifest must set forbid_local=true")
    retrieval_backends = provider_checks.get("retrieval_backends")
    lexical_backend = ""
    graph_backend = ""
    lexical_provider = ""
    graph_provider = ""
    lexical_local = True
    graph_local = True
    lexical_probe_required = False
    graph_probe_required = False
    lexical_probe_present = False
    graph_probe_present = False
    retrieval_backend_ok = False
    if isinstance(retrieval_backends, Mapping):
        lexical_provider = str(retrieval_backends.get("lexical_provider") or "").strip().lower()
        graph_provider = str(retrieval_backends.get("graph_provider") or "").strip().lower()
        lexical_backend = str(retrieval_backends.get("lexical_backend") or "").strip()
        graph_backend = str(retrieval_backends.get("graph_backend") or "").strip()
        lexical_local = bool(retrieval_backends.get("lexical_local")) or _is_local_retrieval_backend(lexical_backend)
        graph_local = bool(retrieval_backends.get("graph_local")) or _is_local_retrieval_backend(graph_backend)
        lexical_probe_required = lexical_provider == "command" or (bool(lexical_backend) and not lexical_local)
        graph_probe_required = graph_provider == "command" or (bool(graph_backend) and not graph_local)
        lexical_probe_present = _retrieval_probe_ok(retrieval_backends.get("lexical_probe"))
        graph_probe_present = _retrieval_probe_ok(retrieval_backends.get("graph_probe"))
        retrieval_backend_ok = (
            retrieval_backends.get("ok") is True
            and bool(lexical_backend)
            and bool(graph_backend)
            and not lexical_local
            and not graph_local
            and (not lexical_probe_required or lexical_probe_present)
            and (not graph_probe_required or graph_probe_present)
        )
    else:
        ops.fail("retrieval_backends_missing", "provider_check missing retrieval_backends")
    if not lexical_backend:
        ops.fail("lexical_backend_missing", "production lexical retrieval backend name is required")
    if not graph_backend:
        ops.fail("graph_backend_missing", "production graph retrieval backend name is required")
    if lexical_local or graph_local:
        ops.fail("local_retrieval_backend", "retrieval evidence must not use local lexical or graph backends")
    if lexical_probe_required and not lexical_probe_present:
        ops.fail("lexical_probe_missing", "non-local lexical backend requires provider-check lexical_probe evidence")
    if graph_probe_required and not graph_probe_present:
        ops.fail("graph_probe_missing", "non-local graph backend requires provider-check graph_probe evidence")
    ops.record(
        "provider_check", provider_manifest.get("forbid_local") is True and all(row["ok"] and not row["local_provider"] for row in provider_rows) and retrieval_backend_ok,
        required_provider_checks=required_provider_checks,
        forbid_local=provider_manifest.get("forbid_local") is True,
        provider_rows=provider_rows,
        retrieval_backends={
            "lexical_provider": lexical_provider,
            "lexical_backend": lexical_backend,
            "lexical_probe_required": lexical_probe_required,
            "lexical_probe_present": lexical_probe_present,
            "graph_provider": graph_provider,
            "graph_backend": graph_backend,
            "graph_probe_required": graph_probe_required,
            "graph_probe_present": graph_probe_present,
            "lexical_local": lexical_local,
            "graph_local": graph_local,
        },
    )

    retrieval = ops.section("retrieval", "missing_retrieval_section")
    cases_raw = retrieval.get("cases")
    cases = [item for item in cases_raw if isinstance(item, Mapping)] if isinstance(cases_raw, list) else []
    if not isinstance(cases_raw, list):
        ops.fail("retrieval_cases_invalid", "retrieval cases must be an array")
    backend = retrieval.get("backend")
    scope_ok = ops.verify(
        (retrieval.get("production_validated") is True, "retrieval_production_validation_missing",
         "retrieval evidence must be marked production_validated"),
        (_ops_check_backend_accepted(str(backend or ""), profile, frozenset({"postgres"})),
         "retrieval_backend_not_postgres", "retrieval evidence must target the Postgres backend"),
        (len(cases) >= args.min_cases, "insufficient_retrieval_cases", "retrieval evidence has too few cases"),
    )
    channels = {
        "lexical": (args.min_lexical_cases, "lexical-hit"),
        "vector": (args.min_vector_cases, "vector-hit"),
        "graph": (args.min_graph_cases, "graph-hit"),
        "reranked": (args.min_reranked_cases, "reranked"),
    }
    counts = dict.fromkeys(channels, 0)
    calibrated_cases = 0
    case_rows: list[dict[str, Any]] = []
    for index, case in enumerate(cases):
        case_id = str(case.get("id") or f"case-{index + 1}")
        row: dict[str, Any] = {"id": case_id}
        for channel in channels:
            key = f"{channel}_hit_count"
            hits = ops.count(case.get(key), f"retrieval case {case_id} {key}", "retrieval_case_count_invalid")
            row[key] = hits
            counts[channel] += hits > 0
        for subject in ("query", "tenant"):
            digest = str(case.get(f"{subject}_hash") or "").strip()
            row[f"{subject}_hash_present"] = bool(digest)
            if "sha256:" not in digest.lower():
                ops.fail(f"retrieval_case_{subject}_hash_missing",
                         f"retrieval case {case_id} requires a SHA-256 {subject} hash")
        row["calibrated"] = case.get("calibrated") is True
        calibrated_cases += row["calibrated"]
        case_rows.append(row)

    coverage_ok = ops.verify(
        *((counts[channel] >= minimum, f"insufficient_{channel}_cases",
           f"retrieval evidence has too few {label} cases")
          for channel, (minimum, label) in channels.items()),
        (calibrated_cases == len(cases), "retrieval_case_uncalibrated", "all retrieval evidence cases must be calibrated"),
    )
    ops.record(
        "retrieval", scope_ok and coverage_ok, backend=backend, case_count=len(cases),
        **{f"{channel}_cases": count for channel, count in counts.items()},
        calibrated_cases=calibrated_cases, cases=case_rows,
    )

    required_adapter_probes = sorted(set(args.require_adapter_probe or ("graph", "lexical", "reranker", "vector")))
    adapter_probes_raw = bundle.get("adapter_probes")
    adapter_probes = [item for item in adapter_probes_raw if isinstance(item, Mapping)] if isinstance(adapter_probes_raw, list) else []
    if not isinstance(adapter_probes_raw, list):
        ops.fail("adapter_probes_invalid", "adapter_probes must be an array")
    probes_by_adapter: dict[str, list[Mapping[str, Any]]] = {}
    adapter_rows: list[dict[str, Any]] = []
    for index, probe in enumerate(adapter_probes):
        adapter = str(probe.get("adapter") or probe.get("kind") or "").strip().lower()
        backend = str(probe.get("backend") or "").strip()
        provider = str(probe.get("provider") or "").strip().lower()
        probe_id = str(probe.get("id") or f"adapter-probe-{index + 1}")
        command_fingerprint_present = _retrieval_ops_sha256_present(probe.get("command_fingerprint"))
        query_hash_present = _retrieval_ops_sha256_present(probe.get("query_hash"))
        tenant_hash_present = _retrieval_ops_sha256_present(probe.get("tenant_hash"))
        result_fingerprint_present = _retrieval_ops_sha256_present(probe.get("result_fingerprint"))
        top_id_hash_present = _retrieval_ops_sha256_present(probe.get("top_id_hash"))
        source_snapshot_fingerprint_present = _retrieval_ops_sha256_present(probe.get("source_snapshot_fingerprint"))
        hit_count = ops.count(
            probe.get('hit_count'), f'adapter probe {probe_id} hit_count', "adapter_probe_hit_count_invalid",
        )
        latency_ms = ops.number(
            probe.get('latency_ms'), f'adapter probe {probe_id} latency_ms', "adapter_probe_latency_invalid",
            default=-1.0,
        )
        backend_local = _is_local_retrieval_backend(backend)
        provider_local = _retrieval_provider_local(provider)
        production_validated = probe.get("production_validated") is True
        if not adapter:
            ops.fail("adapter_probe_adapter_missing", f"adapter probe {probe_id} requires an adapter name")
        else:
            probes_by_adapter.setdefault(adapter, []).append(probe)
        if not backend:
            ops.fail("adapter_probe_backend_missing", f"adapter probe {probe_id} requires a backend name")
        if backend_local:
            ops.fail("adapter_probe_local_backend", f"adapter probe {probe_id} uses a local backend")
        if provider_local:
            ops.fail("adapter_probe_local_provider", f"adapter probe {probe_id} uses a local provider")
        if not production_validated:
            ops.fail("adapter_probe_production_validation_missing", f"adapter probe {probe_id} must be production_validated")
        missing_hashes = [
            name
            for name, present in (
                ("command_fingerprint", command_fingerprint_present),
                ("query_hash", query_hash_present),
                ("tenant_hash", tenant_hash_present),
                ("result_fingerprint", result_fingerprint_present),
                ("source_snapshot_fingerprint", source_snapshot_fingerprint_present),
            )
            if not present
        ]
        if missing_hashes:
            joined = ", ".join(missing_hashes)
            ops.fail("adapter_probe_hash_missing", f"adapter probe {probe_id} missing SHA-256 {joined}")
        if not top_id_hash_present:
            ops.fail("adapter_probe_top_id_hash_missing", f"adapter probe {probe_id} requires a SHA-256 top_id_hash")
        if hit_count <= 0:
            ops.fail("adapter_probe_hit_count_nonpositive", f"adapter probe {probe_id} must report at least one hit")
        if latency_ms < 0 or latency_ms > args.max_adapter_latency_ms:
            ops.fail("adapter_probe_latency_too_high", f"adapter probe {probe_id} exceeds latency requirements")
        row_ok = (
            bool(adapter)
            and bool(backend)
            and not backend_local
            and not provider_local
            and production_validated
            and command_fingerprint_present
            and query_hash_present
            and tenant_hash_present
            and result_fingerprint_present
            and source_snapshot_fingerprint_present
            and top_id_hash_present
            and hit_count > 0
            and 0 <= latency_ms <= args.max_adapter_latency_ms
        )
        adapter_rows.append(
            {
                "id": probe_id,
                "adapter": adapter,
                "backend": backend,
                "provider": provider,
                "ok": row_ok,
                "production_validated": production_validated,
                "backend_local": backend_local,
                "provider_local": provider_local,
                "command_fingerprint_present": command_fingerprint_present,
                "query_hash_present": query_hash_present,
                "tenant_hash_present": tenant_hash_present,
                "result_fingerprint_present": result_fingerprint_present,
                "source_snapshot_fingerprint_present": source_snapshot_fingerprint_present,
                "top_id_hash_present": top_id_hash_present,
                "hit_count": hit_count,
                "latency_ms": latency_ms,
            }
        )
    missing_adapter_probes = [adapter for adapter in required_adapter_probes if not probes_by_adapter.get(adapter)]
    for adapter in missing_adapter_probes:
        ops.fail("adapter_probe_missing", f"missing production adapter probe for {adapter}")
    adapter_probes_ok = (
        isinstance(adapter_probes_raw, list)
        and not missing_adapter_probes
        and bool(adapter_rows)
        and all(row["ok"] for row in adapter_rows)
    )
    ops.record(
        "adapter_probes", adapter_probes_ok,
        required_adapters=required_adapter_probes,
        missing_adapters=missing_adapter_probes,
        probe_count=len(adapter_rows),
        ok_probe_count=sum(1 for row in adapter_rows if row["ok"]),
        max_adapter_latency_ms=args.max_adapter_latency_ms,
        probes=adapter_rows,
    )

    calibration = ops.section("calibration", "missing_calibration_section")
    calibration_examples = ops.count(
        calibration.get('example_count'), "calibration example_count", "calibration_count_invalid",
    )
    calibration_correct = ops.count(
        calibration.get('correct_count'), "calibration correct_count", "calibration_count_invalid",
    )
    calibration_incorrect = ops.count(
        calibration.get('incorrect_count'), "calibration incorrect_count", "calibration_count_invalid",
    )
    empirical_coverage = ops.number(
        calibration.get('empirical_coverage'), "calibration empirical_coverage", "calibration_metric_invalid",
        default=-1.0, fraction=True,
    )
    false_accept_rate = ops.number(
        calibration.get('false_accept_rate'), "calibration false_accept_rate", "calibration_metric_invalid",
        default=1.0, fraction=True,
    )
    dataset_fingerprint = str(calibration.get("dataset_fingerprint") or "").strip()
    calibration_ok = ops.verify(
        (calibration.get("production_dataset") is True,
         "calibration_not_production_dataset", "calibration evidence must use a production dataset"),
        ("sha256:" in dataset_fingerprint.lower(),
         "calibration_fingerprint_missing", "calibration dataset_fingerprint must be SHA-256"),
        (calibration_examples >= args.min_calibration_examples,
         "insufficient_calibration_examples", "calibration dataset has too few examples"),
        (calibration_correct >= args.min_calibration_correct,
         "insufficient_calibration_correct", "calibration dataset has too few correct examples"),
        (calibration_incorrect >= args.min_calibration_incorrect,
         "insufficient_calibration_incorrect", "calibration dataset has too few incorrect examples"),
        (empirical_coverage >= args.min_empirical_coverage,
         "calibration_coverage_too_low", "calibration empirical coverage is too low"),
        (false_accept_rate <= args.max_false_accept_rate,
         "calibration_false_accept_too_high", "calibration false accept rate is too high"),
        (calibration.get("threshold") is not None, "calibration_threshold_missing", "calibration threshold is required"),
    )
    ops.record(
        "calibration", calibration_ok,
        production_dataset=calibration.get("production_dataset") is True,
        dataset_fingerprint_present="sha256:" in dataset_fingerprint.lower(),
        example_count=calibration_examples,
        correct_count=calibration_correct,
        incorrect_count=calibration_incorrect,
        empirical_coverage=empirical_coverage,
        false_accept_rate=false_accept_rate,
        threshold_present=calibration.get("threshold") is not None,
    )

    redaction = ops.redaction(
        ops.section("redaction", "missing_redaction_section"),
        _OPS_OMISSIONS["retrieval-ops-check"],
        _forbidden_raw_paths(bundle, keys=_RETRIEVAL_RAW_FIELDS),
        "retrieval ops bundle contains raw query/document/credential fields",
    )

    ops.emit(
        args.expected_fingerprint, "retrieval ops bundle", redaction,
        bundle={
            "name": bundle.get("name"),
            "lexical_backend": lexical_backend,
            "graph_backend": graph_backend,
            "retrieval_case_count": len(cases),
            "adapter_probe_count": len(adapter_rows),
            "calibration_dataset_fingerprint_present": "sha256:" in dataset_fingerprint.lower(),
        },
        requirements={
            "required_provider_checks": required_provider_checks,
            "provider_forbid_local": True,
            "backend": "sqlite" if profile == OPS_CHECK_SQLITE_PROFILE else "postgres",
            **_report_options(args, "min_cases", "min_lexical_cases", "min_vector_cases", "min_graph_cases",
                              "min_reranked_cases", "min_calibration_examples", "min_calibration_correct",
                              "min_calibration_incorrect", "min_empirical_coverage", "max_false_accept_rate"),
            "required_adapter_probes": required_adapter_probes,
            "max_adapter_latency_ms": args.max_adapter_latency_ms,
        },
    )


def cmd_auth_ops_check(args: argparse.Namespace) -> None:
    bundle = _load_ops_bundle(args, "auth ops")
    profile = _ops_check_profile(bundle)
    ops = _OpsChecks(bundle, "auth ops")

    idp = ops.section("idp_jwks", "missing_idp_jwks")
    jwks = idp.get("jwks") if isinstance(idp.get("jwks"), Mapping) else {}
    token = idp.get("token") if isinstance(idp.get("token"), Mapping) else {}
    identity = idp.get("identity") if isinstance(idp.get("identity"), Mapping) else {}
    rotation = idp.get("rotation") if isinstance(idp.get("rotation"), Mapping) else {}
    jwks_key_count = ops.count(
        jwks.get('key_count'), "idp_jwks.jwks.key_count", "jwks_key_count_invalid", required=True,
    )
    token_ttl = ops.count(
        token.get('expires_in_seconds'), "idp_jwks.token.expires_in_seconds", "token_ttl_invalid", required=True,
    )
    trust_tier = ops.count(
        identity.get('source_trust_tier'), "idp_jwks.identity.source_trust_tier", "identity_trust_tier_invalid",
        default=-1, required=True,
    )
    current_kid = str(rotation.get("current_kid_sha256") or "").strip()
    next_kid = str(rotation.get("next_kid_sha256") or "").strip()
    idp_ok = ops.verify(
        (idp.get("ok") is True, "idp_jwks_not_ok", "idp_jwks evidence must be ok"),
        (idp.get("issuer") and idp.get("audience"), "idp_issuer_audience_missing", "idp issuer and audience are required"),
        (jwks_key_count >= args.min_jwks_keys, "jwks_key_count_too_low", "JWKS key count is too low"),
        (jwks.get("allow_insecure_url") is not True,
         "jwks_insecure_url_allowed", "JWKS evidence must not allow insecure URLs"),
        (jwks.get("refresh_on_unknown_kid") is True,
         "jwks_refresh_disabled", "JWKS refresh-on-unknown-kid must be enabled"),
        (token.get("kid_present") is True and str(token.get("alg") or "").lower() not in {"", "none"},
         "token_header_invalid", "validated token must include kid and safe alg"),
        (token_ttl >= args.min_token_ttl_seconds, "token_ttl_too_low", "validated token TTL is below release threshold"),
        (token.get("session_id_present") is True, "token_session_id_missing", "validated token must bind a session id"),
        ((identity.get("tenant_hash") or identity.get("tenant_id_hash")) and (identity.get("user_hash") or identity.get("user_id_sha256")),
         "identity_hash_missing", "identity evidence must use tenant/user hashes"),
        (trust_tier >= args.min_source_trust_tier,
         "identity_trust_tier_too_low", "identity source trust tier is below threshold"),
        (idp.get("authz_policy_configured") is True,
         "authz_policy_missing", "IdP evidence must prove authz policy is configured"),
        ("sha256:" in current_kid.lower() and "sha256:" in next_kid.lower(),
         "jwks_rotation_kid_hash_missing", "JWKS rotation evidence requires current and next kid hashes"),
        (identity.get("role"), "identity_role_missing", "identity evidence must include a role"),
        *((rotation.get(flag) is True, "jwks_rotation_control_missing",
           f"JWKS rotation control {flag} is not proven")
          for flag in ("rotation_verified", "refresh_on_unknown_kid_verified", "previous_kid_rejected",)),
    )
    ops.record(
        "idp_jwks", idp_ok,
        issuer_present=bool(idp.get("issuer")),
        audience_present=bool(idp.get("audience")),
        jwks_key_count=jwks_key_count,
        token_ttl_seconds=token_ttl,
        identity_trust_tier=trust_tier,
        rotation_verified=rotation.get("rotation_verified") is True,
    )

    rollout = ops.section("authz_rollout", "missing_authz_rollout")
    simulation_change_count = ops.count(
        rollout.get('simulation_change_count'), "authz_rollout.simulation_change_count",
        "authz_simulation_count_invalid", default=args.max_authz_simulation_changes + 1, required=True,
    )
    allowed_cases = ops.count(
        rollout.get('allowed_case_count'), "authz_rollout.allowed_case_count", "authz_case_count_invalid",
        required=True,
    )
    denied_cases = ops.count(
        rollout.get('denied_case_count'), "authz_rollout.denied_case_count", "authz_case_count_invalid",
        required=True,
    )
    current_policy_fp = str(rollout.get("current_fingerprint") or "").strip()
    candidate_policy_fp = str(rollout.get("candidate_fingerprint") or "").strip()
    rollout_ok = ops.verify(
        (rollout.get("ok") is True, "authz_rollout_not_ok", "authz rollout evidence must be ok"),
        ("sha256:" in current_policy_fp.lower() and "sha256:" in candidate_policy_fp.lower(),
         "authz_policy_fingerprint_missing", "authz rollout requires current and candidate fingerprints"),
        (rollout.get("expected_current_fingerprint_present") is True and rollout.get("expected_candidate_fingerprint_present") is True,
         "authz_expected_fingerprint_missing", "authz rollout must acknowledge expected fingerprints"),
        (simulation_change_count <= args.max_authz_simulation_changes,
         "authz_simulation_changes", "authz simulation changes exceed threshold"),
        (allowed_cases >= args.min_authz_allowed_cases,
         "authz_allowed_cases_too_low", "authz rollout has too few allowed simulation cases"),
        (denied_cases >= args.min_authz_denied_cases,
         "authz_denied_cases_too_low", "authz rollout has too few denied simulation cases"),
        (rollout.get("tenant_rules_verified") is True,
         "authz_tenant_rules_missing", "authz rollout must prove tenant rules"),
        (rollout.get("ambiguous_matches_rejected") is True,
         "authz_ambiguous_matches_not_rejected", "authz rollout must reject ambiguous matches"),
    )
    ops.record(
        "authz_rollout", rollout_ok,
        simulation_change_count=simulation_change_count,
        allowed_case_count=allowed_cases,
        denied_case_count=denied_cases,
    )

    session_secret = ops.section("session_secret", "missing_session_secret")
    key_count = ops.count(
        session_secret.get('key_count'), "session_secret.key_count", "session_secret_key_count_invalid",
        required=True,
    )
    secret_source = str(session_secret.get("source") or "").strip().lower()
    source_local = secret_source in {"", "none", "env", "file", "local", "test"}
    secret_ok = ops.verify(
        (session_secret.get("ok") is True, "session_secret_not_ok", "session_secret evidence must be ok"),
        (session_secret.get("provider") == "command" and (not source_local),
         "session_secret_provider_not_external", "session_secret must use external command-backed custody"),
        (key_count >= args.min_session_secret_keys,
         "session_secret_key_count_too_low", "session_secret key count is too low"),
        *((session_secret.get(flag) is True, "session_secret_control_missing",
           f"session_secret control {flag} is not proven")
          for flag in ("active_key_id_present", "roundtrip_verified", "rotation_verified", "revoked_key_rejected",
                       "previous_key_rejected",)),
    )
    ops.record(
        "session_secret", secret_ok,
        provider=session_secret.get("provider"),
        source=session_secret.get("source"),
        key_count=key_count,
    )

    tls = ops.section("tls", "missing_tls")
    cert = tls.get("certificate") if isinstance(tls.get("certificate"), Mapping) else {}
    cert_checks = tls.get("checks") if isinstance(tls.get("checks"), Mapping) else {}
    rotation_plan = tls.get("rotation") if isinstance(tls.get("rotation"), Mapping) else {}
    rotation_checks = rotation_plan.get("checks") if isinstance(rotation_plan.get("checks"), Mapping) else {}
    days_remaining = ops.number(
        cert.get('days_remaining'), "tls.certificate.days_remaining", "tls_days_remaining_invalid", required=True,
    )
    overlap_days = ops.number(
        rotation_plan.get('overlap_days'), "tls.rotation.overlap_days", "tls_overlap_days_invalid", required=True,
    )
    tls_ok = ops.verify(
        (tls.get("ok") is True, "tls_cert_not_ok", "TLS certificate evidence must be ok"),
        (days_remaining >= args.min_cert_days, "tls_cert_days_too_low", "TLS certificate days remaining is too low"),
        *((cert_checks.get(flag) is True, "tls_cert_control_missing",
           f"TLS certificate check {flag} is not proven")
          for flag in ("chain_valid", "hostname_valid", "min_days_valid",)),
        (rotation_plan.get("ok") is True, "tls_rotation_not_ok", "TLS rotation evidence must be ok"),
        (overlap_days >= args.min_cert_overlap_days, "tls_overlap_too_low", "TLS rotation overlap days are too low"),
        *((rotation_checks.get(flag) is True, "tls_rotation_control_missing",
           f"TLS rotation check {flag} is not proven")
          for flag in ("current_min_days_valid", "candidate_min_days_valid", "overlap_valid", "hostnames_valid",)),
    )
    ops.record("tls", tls_ok, days_remaining=days_remaining, overlap_days=overlap_days)

    tenant_isolation = ops.section("tenant_isolation", "missing_tenant_isolation")
    tenant_count = ops.count(
        tenant_isolation.get('tenant_count'), "tenant_isolation.tenant_count", "tenant_count_invalid",
        required=True,
    )
    cases_raw = tenant_isolation.get("cases")
    tenant_cases = [item for item in cases_raw if isinstance(item, Mapping)] if isinstance(cases_raw, list) else []
    if not isinstance(cases_raw, list):
        ops.fail("tenant_cases_invalid", "tenant isolation cases must be an array")
    denied_count = 0
    allowed_count = 0
    for index, case in enumerate(tenant_cases):
        case_id = str(case.get("id") or f"tenant-case-{index + 1}")
        if "sha256:" not in str(case.get("tenant_hash") or "").lower():
            ops.fail("tenant_case_hash_missing", f"tenant case {case_id} requires tenant_hash")
        expected = str(case.get("expected_decision") or "")
        actual = str(case.get("actual_decision") or "")
        if expected != actual or case.get("enforced") is not True:
            ops.fail("tenant_case_failed", f"tenant case {case_id} was not enforced")
        if actual == "deny":
            denied_count += 1
        if actual == "allow":
            allowed_count += 1
    # Profile-scoped isolation control: production requires Postgres RLS; the
    # sqlite profile has no RLS, so its isolation analog is one database file per
    # tenant (`sqlite_file_per_tenant`). Production stays RLS-only — a production
    # (default-profile) bundle cannot substitute the sqlite flag.
    isolation_control_flag = (
        "sqlite_file_per_tenant" if profile == OPS_CHECK_SQLITE_PROFILE else "postgres_rls_enabled"
    )
    tenant_ok = ops.verify(
        *((tenant_isolation.get(flag) is True, "tenant_isolation_control_missing",
           f"tenant isolation control {flag} is not proven")
          for flag in (isolation_control_flag, "cross_tenant_read_denied", "cross_tenant_write_denied",
                       "signed_session_tenant_binding",)),
        (tenant_count >= args.min_tenants, "tenant_count_too_low", "tenant isolation evidence has too few tenants"),
        (len(tenant_cases) >= args.min_tenant_cases,
         "tenant_cases_too_few", "tenant isolation evidence has too few cases"),
        (denied_count >= args.min_tenant_denied_cases,
         "tenant_denied_cases_too_few", "tenant isolation evidence has too few denied cases"),
        (allowed_count >= args.min_tenant_allowed_cases,
         "tenant_allowed_cases_too_few", "tenant isolation evidence has too few allowed cases"),
    )
    ops.record(
        "tenant_isolation", tenant_ok,
        tenant_count=tenant_count,
        case_count=len(tenant_cases),
        allowed_cases=allowed_count,
        denied_cases=denied_count,
    )

    redaction = ops.redaction(
        ops.section("redaction", "missing_redaction_section"),
        _OPS_OMISSIONS["auth-ops-check"],
        _forbidden_raw_paths(bundle, keys=_AUTH_RAW_FIELDS),
        "auth ops bundle contains raw token/secret/certificate fields",
    )

    ops.emit(
        args.expected_fingerprint, "auth ops bundle", redaction,
        bundle={
            "name": bundle.get("name"),
            "issuer_present": bool(idp.get("issuer")),
            "jwks_key_count": jwks_key_count,
            "session_secret_provider": session_secret.get("provider"),
            "tenant_isolation_case_count": len(tenant_cases),
        },
        requirements={
            **_report_options(args, "min_jwks_keys", "min_token_ttl_seconds", "min_source_trust_tier",
                              "max_authz_simulation_changes", "min_authz_allowed_cases",
                              "min_authz_denied_cases", "min_session_secret_keys", "min_cert_days",
                              "min_cert_overlap_days", "min_tenants", "min_tenant_cases",
                              "min_tenant_allowed_cases", "min_tenant_denied_cases"),
        },
    )


def _mcp_ops_url_ok(url: Any, *, allow_localhost: bool) -> tuple[bool, str, bool]:
    url_text = str(url or "").strip()
    if not url_text:
        return False, "", False
    parsed = urlsplit(url_text)
    local = _is_loopback_host(parsed.hostname or "")
    return parsed.scheme == "https" and bool(parsed.hostname) and (allow_localhost or not local), url_text, local


def _mcp_transport_check(
    *,
    name: str,
    evidence: Mapping[str, Any],
    expected_transport: str,
    args: argparse.Namespace,
    findings: list[dict[str, str]],
) -> dict[str, Any]:
    url_ok, url_text, local_url = _mcp_ops_url_ok(evidence.get("base_url") or evidence.get("url"), allow_localhost=args.allow_localhost)
    loop_count = _ops_metric(
        int, findings, evidence.get('loop_count'), f'{name} loop_count', "mcp_loop_count_invalid", required=True,
    )
    avg_latency = _ops_metric(
        float, findings, evidence.get('avg_latency_ms'), f'{name} avg_latency_ms', "mcp_latency_invalid",
        default=args.max_avg_latency_ms + 1.0, required=True,
    )
    p95_latency = _ops_metric(
        float, findings, evidence.get('p95_latency_ms'), f'{name} p95_latency_ms', "mcp_latency_invalid",
        default=args.max_p95_latency_ms + 1.0, required=True,
    )
    checks = evidence.get("checks") if isinstance(evidence.get("checks"), Mapping) else {}
    required_flags = {
        "health_ok": evidence.get("health_ok") is True or checks.get("health_ok") is True,
        "initialize_ok": evidence.get("initialize_ok") is True or checks.get("initialize_ok") is True,
        "tools_list_ok": evidence.get("tools_list_ok") is True or checks.get("tools_list_ok") is True,
        "tool_contract_ok": evidence.get("tool_contract_ok") is True or checks.get("tool_contract_ok") is True,
        "read_only_call_ok": evidence.get("read_only_call_ok") is True or checks.get("read_only_call_ok") is True,
        "structured_tool_call_ok": evidence.get("structured_tool_call_ok") is True
        or checks.get("structured_tool_call_ok") is True,
        "stateless_verified": evidence.get("stateless_verified") is True or checks.get("stateless_verified") is True,
    }
    missing_flags = [flag for flag, ok in required_flags.items() if not ok]
    transport_ok = str(evidence.get("transport") or "") == expected_transport
    ok = (
        evidence.get("ok") is True
        and transport_ok
        and url_ok
        and loop_count >= args.min_loops
        and avg_latency <= args.max_avg_latency_ms
        and p95_latency <= args.max_p95_latency_ms
        and evidence.get("auth_token_configured") is True
        and evidence.get("session_token_configured") is True
        and not missing_flags
    )
    if evidence.get("ok") is not True:
        findings.append(_ops_finding("mcp_transport_not_ok", f"{name} evidence must be ok"))
    if not transport_ok:
        findings.append(_ops_finding("mcp_transport_mismatch", f"{name} transport must be {expected_transport}"))
    if not url_ok:
        findings.append(_ops_finding("mcp_url_not_production_https", f"{name} base URL must be HTTPS and non-local"))
    if loop_count < args.min_loops:
        findings.append(_ops_finding("mcp_loop_count_too_low", f"{name} loop count is too low"))
    if avg_latency > args.max_avg_latency_ms:
        findings.append(_ops_finding("mcp_avg_latency_too_high", f"{name} average latency exceeds threshold"))
    if p95_latency > args.max_p95_latency_ms:
        findings.append(_ops_finding("mcp_p95_latency_too_high", f"{name} p95 latency exceeds threshold"))
    if evidence.get("auth_token_configured") is not True:
        findings.append(_ops_finding("mcp_auth_token_missing", f"{name} must prove bearer-token enforcement"))
    if evidence.get("session_token_configured") is not True:
        findings.append(_ops_finding("mcp_session_token_missing", f"{name} must prove signed-session binding"))
    for flag in missing_flags:
        findings.append(_ops_finding("mcp_transport_control_missing", f"{name} control {flag} is not proven"))
    return {
        "name": name,
        "ok": ok,
        "transport": evidence.get("transport"),
        "url_present": bool(url_text),
        "local_url": local_url,
        "loop_count": loop_count,
        "avg_latency_ms": avg_latency,
        "p95_latency_ms": p95_latency,
        "auth_token_configured": evidence.get("auth_token_configured") is True,
        "session_token_configured": evidence.get("session_token_configured") is True,
        "missing_controls": missing_flags,
    }


_MCP_SERVE_TRANSPORTS = ("stdio", "sdk-stdio", "streamable-http", "http")


def _mcp_serve_argv(args: argparse.Namespace) -> list[str]:
    """Translate `mneme mcp-serve` options into a `mneme-mcp` argv.

    The server module owns every knob; this only maps the handful of options a
    local launch needs and forwards the global --backend/--store so a single
    invocation stays consistent with the rest of the CLI.
    """

    argv: list[str] = ["--backend", str(args.backend), "--store", str(args.store)]
    argv += ["--object-store", str(args.object_store)]
    if args.backend == "postgres" and getattr(args, "postgres_dsn", None):
        argv += ["--postgres-dsn", str(args.postgres_dsn)]
    transport = args.transport
    if transport == "sdk-stdio":
        argv.append("--sdk")
    elif transport == "streamable-http":
        argv += [
            "--sdk-streamable-http",
            "--http-host",
            str(args.host),
            "--http-port",
            str(args.port),
            "--sdk-streamable-http-path",
            str(args.path),
            "--sdk-streamable-health-path",
            str(args.health_path),
        ]
        if args.stateful_sessions:
            argv.append("--sdk-streamable-stateful")
    elif transport == "http":
        argv += [
            "--http",
            "--http-host",
            str(args.host),
            "--http-port",
            str(args.port),
            "--http-rpc-path",
            str(args.path),
            "--http-health-path",
            str(args.health_path),
        ]
    if args.auth_token:
        argv += ["--auth-token", str(args.auth_token)]
    if args.require_session:
        argv.append("--require-session")
    if args.self_test:
        argv.append("--self-test")
    argv.extend(str(extra) for extra in (args.mcp_arg or ()))
    return argv


def _mcp_serve_preflight(transport: str) -> None:
    """Fail with an actionable message instead of a serving traceback.

    The SDK StreamableHTTP transport needs the optional `mcp` extra plus
    uvicorn; without them the server raises mid-startup, which reads as a crash.
    """

    import importlib.util

    if transport != "streamable-http":
        return
    missing = [name for name in ("mcp", "uvicorn") if importlib.util.find_spec(name) is None]
    if missing:
        raise SystemExit(
            "mcp-serve --transport streamable-http requires "
            + " and ".join(missing)
            + ": from this repository root, install the MCP extra with "
            "`python -m pip install '.[mcp]'` or `uv sync --extra mcp`."
        )


def cmd_mcp_serve(args: argparse.Namespace) -> None:
    """Start the local MCP server from the release CLI executable."""

    from mnemosyne import mcp_server

    argv = _mcp_serve_argv(args)
    if args.print_command:
        print(json.dumps({"prog": "mneme-mcp", "argv": argv}, indent=2, sort_keys=True))
        return
    _mcp_serve_preflight(args.transport)
    mcp_server.main(argv)


def cmd_mcp_ops_check(args: argparse.Namespace) -> None:
    bundle = _load_ops_bundle(args, "mcp ops")
    ops = _OpsChecks(bundle, "mcp ops")

    http = ops.section("http_json_rpc", "missing_http_json_rpc")
    ops.checks.append(
        _mcp_transport_check(
            name="http_json_rpc",
            evidence=http,
            expected_transport="http-json-rpc",
            args=args,
            findings=ops.findings,
        )
    )

    streamable = ops.section("streamable_http", "missing_streamable_http")
    ops.checks.append(
        _mcp_transport_check(
            name="streamable_http",
            evidence=streamable,
            expected_transport="mcp-sdk-streamable-http",
            args=args,
            findings=ops.findings,
        )
    )

    sse = bundle.get("legacy_sse")
    if args.require_legacy_sse:
        if not isinstance(sse, Mapping):
            ops.fail("missing_legacy_sse", "mcp ops bundle requires legacy_sse section")
            sse = {}
        sse_url_ok, _sse_url, sse_local = _mcp_ops_url_ok(sse.get("base_url") or sse.get("url"), allow_localhost=args.allow_localhost)
        sse_event_count = ops.count(
            sse.get('event_count'), "legacy_sse event_count", "mcp_sse_event_count_invalid", required=True,
        )
        sse_ok = ops.verify(
            (sse.get("ok") is True, "mcp_sse_not_ok", "legacy_sse evidence must be ok"),
            (str(sse.get("transport") or "") == "legacy-sse",
             "mcp_sse_transport_mismatch", "legacy_sse transport must be legacy-sse"),
            (sse_url_ok, "mcp_sse_url_not_production_https", "legacy_sse URL must be HTTPS and non-local"),
            (sse_event_count >= args.min_sse_events, "mcp_sse_events_too_low", "legacy_sse event count is too low"),
            (sse.get("endpoint_data_present") is True,
             "mcp_sse_endpoint_missing", "legacy_sse endpoint event data is required"),
            (sse.get("auth_token_configured") is True,
             "mcp_sse_auth_missing", "legacy_sse must prove bearer-token enforcement"),
            (sse.get("session_token_configured") is True,
             "mcp_sse_session_missing", "legacy_sse must prove signed-session binding"),
        )
        ops.record(
            "legacy_sse", sse_ok,
            local_url=sse_local,
            event_count=sse_event_count,
            endpoint_data_present=sse.get("endpoint_data_present") is True,
            auth_token_configured=sse.get("auth_token_configured") is True,
            session_token_configured=sse.get("session_token_configured") is True,
        )
    elif isinstance(sse, Mapping):
        ops.record("legacy_sse", sse.get("ok") is True, optional=True, event_count=sse.get("event_count"))

    tls = ops.section("tls", "missing_tls")
    cert = tls.get("certificate") if isinstance(tls.get("certificate"), Mapping) else {}
    tls_checks = tls.get("checks") if isinstance(tls.get("checks"), Mapping) else {}
    days_remaining = ops.number(
        cert.get('days_remaining'), "tls.certificate.days_remaining", "mcp_tls_days_invalid", required=True,
    )
    tls_ok = ops.verify(
        (tls.get("ok") is True, "mcp_tls_not_ok", "MCP TLS evidence must be ok"),
        (days_remaining >= args.min_cert_days, "mcp_tls_days_too_low", "MCP TLS certificate days remaining is too low"),
        *((tls_checks.get(flag) is True, "mcp_tls_control_missing",
           f"MCP TLS check {flag} is not proven")
          for flag in ("chain_valid", "hostname_valid", "min_days_valid", "min_tls_version_valid",)),
        (not args.require_client_cert or tls.get("client_certificate_required") is True,
         "mcp_client_cert_missing", "MCP deployment must require client certificates"),
    )
    ops.record(
        "tls", tls_ok,
        days_remaining=days_remaining,
        client_certificate_required=tls.get("client_certificate_required") is True,
    )

    redaction = ops.redaction(
        ops.section("redaction", "missing_redaction_section"),
        _OPS_OMISSIONS["mcp-ops-check"],
        _forbidden_raw_paths(bundle, keys=_MCP_RAW_FIELDS),
        "mcp ops bundle contains raw token/request/response fields",
    )

    ops.emit(
        args.expected_fingerprint, "mcp ops bundle", redaction,
        bundle={
            "name": bundle.get("name"),
            "http_transport_present": isinstance(http, Mapping),
            "streamable_transport_present": isinstance(streamable, Mapping),
            "legacy_sse_present": isinstance(sse, Mapping),
        },
        requirements={
            **_report_options(args, "min_loops", "max_avg_latency_ms", "max_p95_latency_ms", "min_cert_days"),
            "require_legacy_sse": bool(args.require_legacy_sse),
            "min_sse_events": args.min_sse_events,
            "require_client_cert": bool(args.require_client_cert),
            "allow_localhost": bool(args.allow_localhost),
        },
    )


def _load_worker_ops_bundle(args: argparse.Namespace) -> Mapping[str, Any]:
    if bool(args.bundle) == bool(args.bundle_json):
        raise SystemExit("worker-ops-check requires exactly one of --bundle or --bundle-json")
    try:
        loaded = json.loads(Path(args.bundle).read_text(encoding="utf-8")) if args.bundle else json.loads(args.bundle_json)
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"worker ops bundle is not valid JSON: {exc}") from exc
    if not isinstance(loaded, Mapping):
        raise SystemExit("worker ops bundle must be a JSON object")
    return loaded


def _worker_ops_string_set(
    value: Any,
    *,
    code: str,
    message: str,
    findings: list[dict[str, str]],
) -> set[str]:
    if value is None:
        return set()
    return set(_ops_string_list(value, code=code, message=message, findings=findings))


def cmd_worker_ops_check(args: argparse.Namespace) -> None:
    from mnemosyne.consolidation import CONSOLIDATE_EVIDENCE_JOB
    from mnemosyne.jobs import PROJECTION_RECOMPUTE_JOB

    bundle = _load_worker_ops_bundle(args)
    ops = _OpsChecks(bundle, "worker ops")

    deployment_raw = bundle.get("deployment")
    deployment_present = isinstance(deployment_raw, Mapping)
    deployment = deployment_raw if deployment_present else {}
    production_scope_ok = (
        args.allow_non_production
        or (
            deployment.get("environment") == "production"
            and deployment.get("operator_asserted") is True
            and bool(deployment.get("run_id"))
            and bool(deployment.get("started_at"))
            and bool(deployment.get("completed_at"))
        )
    )
    if not args.allow_non_production:
        if deployment.get("environment") != "production":
            ops.fail("target_environment_not_production", "worker deployment environment must be production")
        if deployment.get("operator_asserted") is not True:
            ops.fail("operator_assertion_missing", "worker deployment requires operator assertion")
        for field in ("run_id", "started_at", "completed_at"):
            if not deployment.get(field):
                ops.fail("deployment_field_missing", f"deployment.{field} is required")
    ops.record(
        "deployment_scope", production_scope_ok,
        environment=deployment.get("environment"),
        operator_asserted=deployment.get("operator_asserted") is True,
    )

    supervisor_raw = bundle.get("supervisor")
    supervisor_present = isinstance(supervisor_raw, Mapping)
    supervisor = supervisor_raw if supervisor_present else {}
    restart_policy = supervisor.get("restart_policy") if isinstance(supervisor.get("restart_policy"), Mapping) else {}
    process_count = ops.count(
        supervisor.get('process_count'), "supervisor.process_count", "worker_process_count_invalid",
        required=True,
    )
    desired_processes = ops.count(
        supervisor.get('desired_processes', process_count), "supervisor.desired_processes",
        "worker_desired_processes_invalid", required=True,
    )
    max_restart_seconds = ops.number(
        restart_policy.get('max_restart_seconds'), "restart_policy.max_restart_seconds",
        "worker_restart_seconds_invalid", default=args.max_restart_seconds + 1.0, required=True,
    )
    supervisor_type = str(supervisor.get("type") or "").strip().lower()
    supervisor_ok = ops.verify(
        (supervisor.get("ok") is True, "worker_supervisor_not_ok", "supervisor evidence must be ok"),
        (supervisor_type not in {"", "none", "manual", "local"},
         "worker_supervisor_invalid", "worker supervisor must be an external process manager"),
        (process_count >= args.min_processes and desired_processes >= args.min_processes,
         "worker_process_count_too_low", "worker process count is below threshold"),
        (restart_policy.get("enabled") is True, "worker_restart_policy_missing", "restart policy must be enabled"),
        (restart_policy.get("backoff_configured") is True,
         "worker_restart_backoff_missing", "restart policy must prove backoff configuration"),
        (max_restart_seconds <= args.max_restart_seconds,
         "worker_restart_window_too_high", "restart window exceeds threshold"),
    )
    ops.record(
        "supervisor", supervisor_ok,
        type=supervisor.get("type"),
        process_count=process_count,
        desired_processes=desired_processes,
        max_restart_seconds=max_restart_seconds,
    )

    heartbeat_raw = bundle.get("heartbeat")
    heartbeat_present = isinstance(heartbeat_raw, Mapping)
    heartbeat = heartbeat_raw if heartbeat_present else {}
    last_seen_age = ops.number(
        heartbeat.get('last_seen_age_seconds', heartbeat.get('age_seconds')), "heartbeat last_seen_age_seconds",
        "worker_heartbeat_age_invalid", default=args.max_heartbeat_age_seconds + 1.0, required=True,
    )
    heartbeat_ok = ops.verify(
        (heartbeat.get("ok") is True and heartbeat.get("fresh") is True,
         "worker_heartbeat_not_fresh", "worker heartbeat must be fresh"),
        (last_seen_age <= args.max_heartbeat_age_seconds,
         "worker_heartbeat_stale", "worker heartbeat age exceeds threshold"),
    )
    ops.record("heartbeat", heartbeat_ok, last_seen_age_seconds=last_seen_age)

    queue_raw = bundle.get("queue")
    queue_present = isinstance(queue_raw, Mapping)
    queue = queue_raw if queue_present else {}
    queue_backend = str(queue.get("backend") or "").strip().lower()
    backlog = ops.count(
        queue.get('backlog', queue.get('pending')), "queue backlog", "worker_queue_backlog_invalid",
        default=args.max_backlog + 1, required=True,
    )
    dead_jobs = ops.count(
        queue.get('dead_jobs', queue.get('dead', 0)), "queue dead_jobs", "worker_queue_dead_invalid",
        default=args.max_dead_jobs + 1, required=True,
    )
    oldest_pending_age = ops.number(
        queue.get('oldest_pending_age_seconds', 0), "queue oldest_pending_age_seconds",
        "worker_queue_age_invalid", default=args.max_oldest_pending_age_seconds + 1.0, required=True,
    )
    queue_ok = ops.verify(
        (queue.get("ok") is True, "worker_queue_not_ok", "queue evidence must be ok"),
        (queue_backend in {"postgres", "postgresql"},
         "worker_queue_backend_not_postgres", "worker queue backend must be postgres"),
        (queue.get("tenant_scoped") is True, "worker_queue_tenant_scope_missing", "worker queue must prove tenant scoping"),
        (backlog <= args.max_backlog, "worker_queue_backlog_too_high", "worker queue backlog exceeds threshold"),
        (dead_jobs <= args.max_dead_jobs, "worker_dead_jobs_present", "worker queue contains dead jobs"),
        (oldest_pending_age <= args.max_oldest_pending_age_seconds,
         "worker_queue_oldest_pending_stale", "oldest pending job age exceeds threshold"),
    )
    ops.record(
        "queue", queue_ok,
        backend=queue_backend,
        tenant_scoped=queue.get("tenant_scoped") is True,
        backlog=backlog,
        dead_jobs=dead_jobs,
        oldest_pending_age_seconds=oldest_pending_age,
    )

    jobs_raw = bundle.get("jobs")
    jobs_present = isinstance(jobs_raw, Mapping)
    jobs = jobs_raw if jobs_present else {}
    handled_kinds = _worker_ops_string_set(
        jobs.get("handled_kinds"),
        code="worker_handled_kinds_invalid",
        message="jobs.handled_kinds must be a list",
        findings=ops.findings,
    )
    bundle_required_kinds = _worker_ops_string_set(
        jobs.get("required_kinds"),
        code="worker_required_kinds_invalid",
        message="jobs.required_kinds must be a list",
        findings=ops.findings,
    )
    default_required_kinds = {
        CONSOLIDATE_EVIDENCE_JOB,
        PROJECTION_RECOMPUTE_JOB,
        "calibrate",
        "lifecycle_sweep",
        "eval_suite",
        "observability_snapshot",
        "media_extract",
    }
    required_kinds = sorted(set(args.require_job_kind) or bundle_required_kinds or default_required_kinds)
    missing_kinds = [kind for kind in required_kinds if kind not in handled_kinds]
    failed_cycle_count = ops.count(
        jobs.get('failed_cycle_count', 0), "jobs.failed_cycle_count", "worker_failed_cycles_invalid", default=1,
        required=True,
    )
    jobs_dead_count = ops.count(
        jobs.get('dead_job_count', 0), "jobs.dead_job_count", "worker_dead_job_count_invalid",
        default=args.max_dead_jobs + 1, required=True,
    )
    jobs_ok = jobs.get("ok") is True and not missing_kinds and failed_cycle_count == 0 and jobs_dead_count <= args.max_dead_jobs
    if jobs.get("ok") is not True:
        ops.fail("worker_jobs_not_ok", "job handler evidence must be ok")
    for kind in missing_kinds:
        ops.fail("worker_job_kind_missing", f"worker must handle {kind} jobs")
    if failed_cycle_count:
        ops.fail("worker_failed_cycles_present", "worker evidence contains failed cycles")
    if jobs_dead_count > args.max_dead_jobs:
        ops.fail("worker_jobs_dead_present", "worker job evidence contains dead jobs")
    ops.record(
        "jobs", jobs_ok,
        handled_kinds=sorted(handled_kinds),
        missing_kinds=missing_kinds,
        failed_cycle_count=failed_cycle_count,
        dead_job_count=jobs_dead_count,
    )

    observability_raw = bundle.get("observability")
    observability = observability_raw if isinstance(observability_raw, Mapping) else {}
    observability_flags = {
        "metrics_exported": observability.get("metrics_exported") is True,
        "cycle_heartbeats": observability.get("cycle_heartbeats") is True,
        "alerts_configured": observability.get("alerts_configured") is True,
        "restart_alerts": observability.get("restart_alerts") is True,
    }
    missing_observability = [name for name, ok in observability_flags.items() if not ok]
    observability_ok = observability.get("ok") is True and not missing_observability
    if observability.get("ok") is not True:
        ops.fail("worker_observability_not_ok", "observability evidence must be ok")
    for flag in missing_observability:
        ops.fail("worker_observability_missing", f"observability flag {flag} is not proven")
    ops.checks.append({"name": "observability", "ok": observability_ok, **observability_flags})

    redaction = ops.redaction(
        bundle.get("redaction"),
        _OPS_OMISSIONS["worker-ops-check"],
        _forbidden_raw_paths(bundle, fragments=_WORKER_RAW_FRAGMENTS),
        "worker ops bundle contains raw secret/env/payload/log fields",
    )

    ops.emit(
        args.expected_fingerprint, "worker ops bundle", redaction,
        bundle={
            "name": bundle.get("name"),
            "deployment_present": deployment_present,
            "supervisor_present": supervisor_present,
            "heartbeat_present": heartbeat_present,
            "queue_present": queue_present,
            "jobs_present": jobs_present,
        },
        requirements={
            **_report_options(args, "min_processes", "max_restart_seconds", "max_heartbeat_age_seconds",
                              "max_backlog", "max_dead_jobs", "max_oldest_pending_age_seconds"),
            "required_job_kinds": required_kinds,
            "allow_non_production": bool(args.allow_non_production),
        },
    )


def _consolidation_provider_local(provider: Any) -> bool:
    provider_kind = str(provider or "").strip().lower()
    return provider_kind in {
        "",
        "deterministic",
        "file",
        "filesystem",
        "hashing",
        "in-memory",
        "in_process",
        "local",
        "mock",
        "none",
        "test",
    }


def _consolidation_https_nonlocal(value: Any) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    parsed = urlsplit(text)
    return parsed.scheme == "https" and bool(parsed.hostname) and not _is_loopback_host(parsed.hostname)


def _consolidation_hash_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str) and item.strip()]


def _consolidation_hosted_check_rows(raw: Any) -> list[Mapping[str, Any]]:
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, Mapping)]
    if isinstance(raw, Mapping):
        return [item for item in raw.values() if isinstance(item, Mapping)]
    return []


def _consolidation_projection_details(section: Mapping[str, Any]) -> Mapping[str, Any]:
    details = section.get("details")
    if isinstance(details, Mapping):
        return details
    job = section.get("job")
    if isinstance(job, Mapping):
        result = job.get("result")
        if isinstance(result, Mapping):
            nested = result.get("details")
            if isinstance(nested, Mapping):
                return nested
    return section


def cmd_consolidation_ops_check(args: argparse.Namespace) -> None:
    from mnemosyne.consolidation import CONSOLIDATE_EVIDENCE_JOB
    from mnemosyne.jobs import PROJECTION_RECOMPUTE_JOB

    bundle = _load_ops_bundle(args, "consolidation ops")
    ops = _OpsChecks(bundle, "consolidation ops")

    validation_scope = ops.validation_scope()

    worker = ops.section("worker", "worker_missing", fallback="worker_run")
    worker_summary = worker.get("summary") if isinstance(worker.get("summary"), Mapping) else {}
    worker_queue = worker.get("queue") if isinstance(worker.get("queue"), Mapping) else {}
    worker_backend = str(worker.get("backend") or worker.get("queue_backend") or worker_queue.get("backend") or "").strip().lower()
    worker_cycles = ops.count(
        worker.get('cycles', worker_summary.get('cycles')), "worker cycles", "worker_cycles_invalid",
    )
    processed_jobs = ops.count(
        worker.get('processed_jobs', worker.get('processed', worker_summary.get('processed'))),
        "worker processed_jobs", "worker_processed_invalid",
    )
    dead_jobs = ops.count(
        worker.get('dead_jobs', worker_queue.get('dead', worker_summary.get('dead_jobs', 0))), "worker dead_jobs",
        "worker_dead_jobs_invalid",
    )
    jobs_raw = worker.get("jobs") if isinstance(worker.get("jobs"), list) else []
    processed_kinds = set(_consolidation_hash_list(worker.get("processed_kinds")))
    for job in jobs_raw:
        if isinstance(job, Mapping) and job.get("kind"):
            processed_kinds.add(str(job.get("kind")))
    worker_kind = str(worker.get("kind") or worker.get("job_kind") or "").strip()
    if worker_kind:
        processed_kinds.add(worker_kind)
    required_worker_kinds = sorted(
        set(
            args.require_worker_kind
            or [
                CONSOLIDATE_EVIDENCE_JOB,
                PROJECTION_RECOMPUTE_JOB,
                "calibrate",
                "lifecycle_sweep",
                "observability_snapshot",
            ]
        )
    )
    missing_worker_kinds = [kind for kind in required_worker_kinds if kind not in processed_kinds]
    heartbeat = worker.get("heartbeat") if isinstance(worker.get("heartbeat"), Mapping) else {}
    worker_ok = (
        worker.get("ok") is True
        and worker_backend in {"postgres", "postgresql"}
        and worker_cycles >= args.min_worker_cycles
        and processed_jobs >= args.min_processed_jobs
        and dead_jobs <= args.max_dead_jobs
        and not missing_worker_kinds
        and worker.get("fail_on_dead") is True
        and worker.get("supervised") is True
        and bool(worker.get("tenant_hash"))
        and (worker.get("heartbeat_verified") is True or heartbeat.get("ok") is True)
    )
    if worker.get("ok") is not True:
        ops.fail("worker_not_ok", "worker evidence must be ok")
    if worker_backend not in {"postgres", "postgresql"}:
        ops.fail("worker_backend_not_postgres", "consolidation worker queue backend must be postgres")
    for kind in missing_worker_kinds:
        ops.fail("worker_job_kind_missing", f"worker must process {kind} jobs")
    if worker_cycles < args.min_worker_cycles:
        ops.fail("worker_cycles_too_low", "worker cycles are below threshold")
    if processed_jobs < args.min_processed_jobs:
        ops.fail("worker_processed_too_low", "worker processed job count is below threshold")
    if dead_jobs > args.max_dead_jobs:
        ops.fail("worker_dead_jobs_present", "worker evidence contains dead jobs")
    if worker.get("fail_on_dead") is not True:
        ops.fail("worker_fail_on_dead_missing", "worker must run with fail_on_dead=true")
    if worker.get("supervised") is not True:
        ops.fail("worker_supervision_missing", "worker supervision proof is required")
    if not worker.get("tenant_hash"):
        ops.fail("worker_tenant_hash_missing", "worker tenant identity must be hashed")
    if worker.get("heartbeat_verified") is not True and heartbeat.get("ok") is not True:
        ops.fail("worker_heartbeat_missing", "worker heartbeat evidence is required")
    ops.record(
        "worker", worker_ok,
        backend=worker_backend,
        cycles=worker_cycles,
        processed_jobs=processed_jobs,
        dead_jobs=dead_jobs,
        processed_kinds=sorted(processed_kinds),
        missing_kinds=missing_worker_kinds,
        tenant_hash_present=bool(worker.get("tenant_hash")),
    )

    required_provider_checks = sorted(
        set(args.require_provider_check or ("candidate_extractor", "embedding", "entity_resolver", "summarizer"))
    )
    provider_rows = ops.providers(required_provider_checks, _consolidation_provider_local)

    hosted = ops.section("hosted_providers", "hosted_providers_missing", fallback="hosted_llm")
    manifest = hosted.get("manifest") if isinstance(hosted.get("manifest"), Mapping) else {}
    role_source = args.require_hosted_role or manifest.get("required_roles") or ["candidate_extractor", "entity_resolver", "summarizer"]
    if not isinstance(role_source, list) or not all(isinstance(item, str) and item for item in role_source):
        ops.fail("hosted_roles_invalid", "hosted required roles must be strings")
        required_roles = ["candidate_extractor", "entity_resolver", "summarizer"]
    else:
        required_roles = sorted(set(role_source))
    hosted_rows = _consolidation_hosted_check_rows(hosted.get("checks"))
    hosted_role_rows: list[dict[str, Any]] = []
    if manifest.get("forbid_local") is not True:
        ops.fail("hosted_manifest_forbid_local_missing", "hosted provider manifest must set forbid_local=true")
    for role in required_roles:
        role_checks = [item for item in hosted_rows if item.get("role") == role]
        role_ok = False
        for item in role_checks:
            endpoint = item.get("origin") or item.get("base_url") or item.get("url")
            endpoint_ok = _consolidation_https_nonlocal(endpoint)
            provider_kind = item.get("provider_kind") or item.get("provider")
            provider_local = _consolidation_provider_local(provider_kind)
            contract = item.get("contract")
            row_ok = (
                item.get("ok") is True
                and str(provider_kind or "") == "hosted_http"
                and endpoint_ok
                and not provider_local
                and isinstance(contract, Mapping)
                and bool(contract)
            )
            role_ok = role_ok or row_ok
            hosted_role_rows.append(
                {
                    "role": role,
                    "ok": row_ok,
                    "provider_kind": provider_kind,
                    "endpoint_present": bool(endpoint),
                    "endpoint_https_nonlocal": endpoint_ok,
                    "contract_present": isinstance(contract, Mapping) and bool(contract),
                }
            )
        if not role_checks:
            ops.fail("hosted_role_missing", f"hosted role {role} is missing")
        elif not role_ok:
            ops.fail("hosted_role_failed", f"hosted role {role} did not pass production checks")
    hosted_ok = bool(hosted_rows) and manifest.get("forbid_local") is True and all(
        any(row["role"] == role and row["ok"] for row in hosted_role_rows) for role in required_roles
    )
    ops.record(
        "hosted_providers", hosted_ok,
        forbid_local=manifest.get("forbid_local") is True,
        required_roles=required_roles,
        provider_count=len(hosted_rows),
        roles=hosted_role_rows,
    )

    projection = ops.section("projection_recompute", "projection_recompute_missing")
    projection_details = _consolidation_projection_details(projection)
    projection_backend = str(projection.get("backend") or projection.get("queue_backend") or "").strip().lower()
    projection_status = str(
        projection.get("status")
        or projection.get("job_status")
        or (projection.get("job", {}).get("status") if isinstance(projection.get("job"), Mapping) else "")
    )
    changed_hashes = _consolidation_hash_list(
        projection.get("changed_evidence_cid_hashes") or projection_details.get("changed_evidence_cid_hashes")
    )
    changed_count = ops.count(
        projection.get('changed_evidence_count', projection_details.get('changed_evidence_count', len(changed_hashes))),
        "projection changed evidence count", "projection_changed_count_invalid", default=len(changed_hashes),
    )
    affected_counts = projection.get("affected_projection_counts") or projection_details.get("affected_projection_counts")
    if not isinstance(affected_counts, Mapping):
        affected_counts = {}
        ops.fail("projection_affected_counts_missing", "projection recompute affected_projection_counts are required")
    queued_consolidation_jobs = ops.count(
        projection.get(
            "queued_consolidation_jobs_count",
            projection_details.get(
                "queued_consolidation_jobs_count",
                len(projection_details.get("queued_consolidation_jobs", []))
                if isinstance(projection_details.get("queued_consolidation_jobs"), list)
                else 0,
            ),
        ),
        "projection queued consolidation job count", "projection_queued_count_invalid",
    )
    enqueue_consolidation = projection.get("enqueue_consolidation")
    if enqueue_consolidation is None:
        payload = projection.get("payload") if isinstance(projection.get("payload"), Mapping) else {}
        enqueue_consolidation = payload.get("enqueue_consolidation")
    projection_counts_ok = all(
        ops.count(affected_counts.get(kind), f"affected {kind}", "projection_affected_count_invalid") >= minimum
        for kind, minimum in (("assertions", args.min_affected_assertions), ("entities", args.min_affected_entities),
                              ("relations", args.min_affected_relations))
    )
    projection_ok = ops.verify(
        (projection.get("ok", True) is True, "projection_recompute_not_ok", "projection recompute evidence must be ok"),
        (projection_backend in {"postgres", "postgresql"},
         "projection_backend_not_postgres", "projection recompute backend must be postgres"),
        (projection.get("production_validated") is True,
         "projection_production_validation_missing", "projection recompute must be production validated"),
        (projection_status == "complete", "projection_job_incomplete", "projection recompute job must be complete"),
        (changed_count >= args.min_projection_cases and changed_hashes,
         "projection_changed_cases_too_low", "projection recompute changed evidence proof is too low"),
        (projection_counts_ok,
         "projection_affected_counts_too_low", "projection recompute affected projection counts are too low"),
        (enqueue_consolidation is True and queued_consolidation_jobs >= 1,
         "projection_consolidation_not_enqueued", "projection recompute must re-enqueue consolidation"),
    )
    ops.record(
        "projection_recompute", projection_ok,
        backend=projection_backend,
        status=projection_status,
        changed_evidence_count=changed_count,
        changed_hash_count=len(changed_hashes),
        affected_projection_counts=dict(affected_counts),
        queued_consolidation_jobs_count=queued_consolidation_jobs,
    )

    suite_section = ops.section("protected_suite", "protected_suite_missing", fallback="gate_suite")
    suite = suite_section.get("suite") if isinstance(suite_section.get("suite"), Mapping) else suite_section
    case_hashes = _consolidation_hash_list(suite.get("case_hashes"))
    protected_hashes = _consolidation_hash_list(suite.get("protected_case_hashes"))
    suite_case_count = ops.count(
        suite.get('case_count', len(case_hashes)), "protected suite case_count",
        "protected_suite_case_count_invalid", default=len(case_hashes),
    )
    protected_count = ops.count(
        suite.get('protected_case_count', len(protected_hashes)), "protected suite protected_case_count",
        "protected_suite_protected_count_invalid", default=len(protected_hashes),
    )
    tier_counts = suite.get("tier_counts") if isinstance(suite.get("tier_counts"), Mapping) else {}
    required_tiers = sorted(set(args.require_tier or ["archive", "core", "smoke"]))
    missing_tiers = [
        tier for tier in required_tiers
        if ops.count(tier_counts.get(tier), f"protected suite tier {tier}", "protected_suite_tier_invalid") <= 0
    ]
    source = str(suite.get("source") or "").strip().lower()
    suite_source_ok = bool(source) and source not in {"synthetic", "mock", "test", "generated"}
    suite_counts_match = (not case_hashes or len(case_hashes) == suite_case_count) and (
        not protected_hashes or len(protected_hashes) == protected_count
    )
    suite_ok = (
        suite_case_count >= args.min_gate_cases
        and protected_count >= args.min_protected
        and not missing_tiers
        and suite_source_ok
        and bool(suite.get("fingerprint"))
        and suite_counts_match
    )
    if suite_case_count < args.min_gate_cases:
        ops.fail("protected_suite_case_count_too_low", "protected suite case count is too low")
    if protected_count < args.min_protected:
        ops.fail("protected_suite_protected_count_too_low", "protected suite protected count is too low")
    for tier in missing_tiers:
        ops.fail("protected_suite_tier_missing", f"protected suite missing required tier {tier}")
    if not suite_source_ok:
        ops.fail("protected_suite_source_synthetic", "protected suite source must be non-synthetic")
    if not suite.get("fingerprint"):
        ops.fail("protected_suite_fingerprint_missing", "protected suite fingerprint is required")
    if not suite_counts_match:
        ops.fail("protected_suite_case_hash_mismatch", "protected suite hash counts must match declared counts")
    ops.record(
        "protected_suite", suite_ok,
        case_count=suite_case_count,
        protected_case_count=protected_count,
        source=source,
        missing_tiers=missing_tiers,
        fingerprint_present=bool(suite.get("fingerprint")),
    )

    embedding = ops.section("embedding", "embedding_missing")
    embedding_provider = embedding.get("provider") or embedding.get("provider_kind")
    embedding_local = _consolidation_provider_local(embedding_provider)
    dimensions = ops.count(embedding.get('dimensions'), "embedding dimensions", "embedding_dimensions_invalid")
    embedded_hashes = _consolidation_hash_list(embedding.get("cid_hashes") or embedding.get("embedded_cid_hashes"))
    embedded_count = ops.count(
        embedding.get('embedded_cid_hash_count', len(embedded_hashes)), "embedded CID hash count",
        "embedding_count_invalid", default=len(embedded_hashes),
    )
    embedding_ok = ops.verify(
        (embedding.get("ok") is True, "embedding_not_ok", "embedding evidence must be ok"),
        (not embedding_local, "embedding_provider_local", "embedding provider must be hosted or external"),
        (dimensions >= args.min_embedding_dimensions,
         "embedding_dimensions_too_low", "embedding dimensions are below threshold"),
        (embedded_count >= args.min_embedding_cids,
         "embedding_count_too_low", "embedded CID hash count is below threshold"),
        (embedding.get("model"), "embedding_model_missing", "embedding model identifier is required"),
    )
    ops.record(
        "embedding", embedding_ok,
        provider=embedding_provider,
        provider_local=embedding_local,
        dimensions=dimensions,
        embedded_cid_hash_count=embedded_count,
        model_present=bool(embedding.get("model")),
    )

    consolidation_run = ops.section("consolidation_run", "consolidation_run_missing")
    role_pipeline = consolidation_run.get("role_pipeline") if isinstance(consolidation_run.get("role_pipeline"), Mapping) else {}
    pass_results_raw = consolidation_run.get("pass_results")
    pass_results = [item for item in pass_results_raw if isinstance(item, Mapping)] if isinstance(pass_results_raw, list) else []
    passes_run = _consolidation_hash_list(consolidation_run.get("passes_run"))
    required_passes = sorted(set(args.require_consolidation_pass or ["extractor", "resolver", "summarizer"]))
    pass_statuses: dict[str, str] = {}
    for item in pass_results:
        name = str(item.get("name") or item.get("pass") or item.get("role") or "")
        if name:
            pass_statuses[name] = str(item.get("status") or ("complete" if item.get("ok") is True else "failed"))
    missing_passes = [name for name in required_passes if name not in passes_run and name not in pass_statuses]
    incomplete_passes = [name for name in required_passes if pass_statuses.get(name, "complete") != "complete" and name in pass_statuses]
    candidate_results = (
        consolidation_run.get("candidate_results")
        if isinstance(consolidation_run.get("candidate_results"), Mapping)
        else {}
    )
    promoted_candidates = ops.count(
        candidate_results.get('promoted', consolidation_run.get('promoted_candidate_count')),
        "consolidation promoted candidate count", "consolidation_promoted_invalid",
    )
    evaluated_candidates = ops.count(
        candidate_results.get('evaluated', consolidation_run.get('evaluated_candidate_count')),
        "consolidation evaluated candidate count", "consolidation_evaluated_invalid",
    )
    consolidation_hashes = _consolidation_hash_list(consolidation_run.get("source_evidence_cid_hashes"))
    role_pipeline_ok = ops.verify(
        (consolidation_run.get("ok") is True, "consolidation_run_not_ok", "consolidation run evidence must be ok"),
        (role_pipeline.get("owner_role") == "consolidator",
         "role_pipeline_owner_invalid", "role pipeline owner_role must be consolidator"),
        (role_pipeline.get("write_authorized") is True,
         "role_pipeline_write_not_authorized", "role pipeline must prove write authorization"),
    ) and (
        role_pipeline.get("candidate_extractor") == "hosted_http"
        and role_pipeline.get("entity_resolver") == "hosted_http"
        and role_pipeline.get("summarizer") == "hosted_http"
        and bool(consolidation_run.get("tenant_hash"))
        and bool(consolidation_hashes)
        and not missing_passes
        and not incomplete_passes
        and evaluated_candidates >= args.min_evaluated_candidates
        and promoted_candidates >= args.min_promoted_candidates
    )
    for role in ("candidate_extractor", "entity_resolver", "summarizer"):
        if role_pipeline.get(role) != "hosted_http":
            ops.fail("role_pipeline_not_hosted", f"role pipeline {role} must use hosted_http")
    for name in missing_passes:
        ops.fail("consolidation_pass_missing", f"consolidation pass {name} is missing")
    for name in incomplete_passes:
        ops.fail("consolidation_pass_incomplete", f"consolidation pass {name} is incomplete")
    if not consolidation_run.get("tenant_hash"):
        ops.fail("consolidation_tenant_hash_missing", "consolidation tenant identity must be hashed")
    if not consolidation_hashes:
        ops.fail("consolidation_source_hashes_missing", "consolidation source evidence CID hashes are required")
    if evaluated_candidates < args.min_evaluated_candidates:
        ops.fail("consolidation_evaluated_too_low", "evaluated candidate count is too low")
    if promoted_candidates < args.min_promoted_candidates:
        ops.fail("consolidation_promoted_too_low", "promoted candidate count is too low")
    ops.record(
        "consolidation_run", role_pipeline_ok,
        owner_role=role_pipeline.get("owner_role"),
        write_authorized=role_pipeline.get("write_authorized") is True,
        required_passes=required_passes,
        missing_passes=missing_passes,
        incomplete_passes=incomplete_passes,
        source_hash_count=len(consolidation_hashes),
        evaluated_candidates=evaluated_candidates,
        promoted_candidates=promoted_candidates,
    )

    calibration = ops.section("calibration", "calibration_missing")
    calibration_examples = ops.count(
        calibration.get('example_count'), "calibration example count", "calibration_examples_invalid",
    )
    calibration_correct = ops.count(
        calibration.get('correct_count'), "calibration correct count", "calibration_correct_invalid",
    )
    calibration_incorrect = ops.count(
        calibration.get('incorrect_count'), "calibration incorrect count", "calibration_incorrect_invalid",
    )
    correct_coverage = ops.number(
        calibration.get("correct_coverage", calibration.get("empirical_coverage")), "calibration coverage",
        "calibration_coverage_invalid", fraction=True, required=True,
    )
    false_accept_rate = ops.number(
        calibration.get("false_accept_rate"), "calibration false accept rate", "calibration_false_accept_invalid",
        default=1.0, fraction=True, required=True,
    )
    dataset_fingerprint = str(calibration.get("dataset_fingerprint") or "")
    calibration_ok = ops.verify(
        (calibration.get("ok") is True, "calibration_not_ok", "calibration evidence must be ok"),
        (calibration.get("applied") is True, "calibration_not_applied", "calibration must be applied"),
        ("sha256:" in dataset_fingerprint.lower(),
         "calibration_fingerprint_missing", "calibration dataset fingerprint is required"),
        (calibration.get("threshold") is not None, "calibration_threshold_missing", "calibration threshold is required"),
        (calibration_examples >= args.min_calibration_examples,
         "calibration_examples_too_low", "calibration examples are below threshold"),
        (calibration_correct >= args.min_calibration_correct,
         "calibration_correct_too_low", "calibration correct examples are below threshold"),
        (calibration_incorrect >= args.min_calibration_incorrect,
         "calibration_incorrect_too_low", "calibration incorrect examples are below threshold"),
        (correct_coverage >= args.min_calibration_coverage,
         "calibration_coverage_too_low", "calibration coverage is below threshold"),
        (false_accept_rate <= args.max_calibration_false_accept_rate,
         "calibration_false_accept_too_high", "calibration false accept rate exceeds threshold"),
    )
    ops.record(
        "calibration", calibration_ok,
        example_count=calibration_examples,
        correct_count=calibration_correct,
        incorrect_count=calibration_incorrect,
        correct_coverage=correct_coverage,
        false_accept_rate=false_accept_rate,
        dataset_fingerprint_present="sha256:" in dataset_fingerprint.lower(),
    )

    lifecycle = ops.section("lifecycle", "lifecycle_missing")
    lifecycle_evaluated = ops.count(
        lifecycle.get('evaluated'), "lifecycle evaluated count", "lifecycle_evaluated_invalid",
    )
    failed_hashes = _consolidation_hash_list(lifecycle.get("failed_cid_hashes") or lifecycle.get("failed_cids"))
    lifecycle_ok = ops.verify(
        (lifecycle.get("status") == "complete", "lifecycle_not_complete", "lifecycle status must be complete"),
        (lifecycle_evaluated >= args.min_lifecycle_evaluated,
         "lifecycle_evaluated_too_low", "lifecycle evaluated count is too low"),
        *((field in lifecycle, "lifecycle_count_missing",
           f"lifecycle {field} count is required")
          for field in ("demoted", "rehearsed",)),
        (not failed_hashes, "lifecycle_failed_cids_present", "lifecycle must not report failed CIDs"),
    )
    ops.record(
        "lifecycle", lifecycle_ok,
        status=lifecycle.get("status"),
        evaluated=lifecycle_evaluated,
        failed_cid_hash_count=len(failed_hashes),
    )

    ops_report = ops.section("ops_report", "ops_report_missing")
    tripwires = ops_report.get("tripwires") if isinstance(ops_report.get("tripwires"), Mapping) else {}
    ops_queue = ops_report.get("queue") if isinstance(ops_report.get("queue"), Mapping) else {}
    ops_metrics = ops_report.get("metrics") if isinstance(ops_report.get("metrics"), Mapping) else {}
    ops_counters = ops_metrics.get("counters") if isinstance(ops_metrics.get("counters"), Mapping) else {}
    ops_dead_jobs = ops.count(
        ops_queue.get('dead', ops_report.get('dead_jobs')), "ops report dead job count", "ops_dead_jobs_invalid",
    )
    required_counters = sorted(
        set(args.require_ops_counter or ["calibration.tuned", "lifecycle.sweeps", "observability.snapshots"])
    )
    missing_counters = [name for name in required_counters if name not in ops_counters]
    contradiction_backlog = ops.count(
        ops_report.get('contradiction_backlog', 0), "ops contradiction backlog",
        "ops_contradiction_backlog_invalid",
    )
    ops_report_ok = ops.verify(
        (ops_report.get("ok") is True, "ops_report_not_ok", "ops report evidence must be ok"),
        (tripwires.get("passed") is True, "ops_tripwires_failed", "ops report tripwires must pass"),
        (ops_dead_jobs == 0, "ops_dead_jobs_present", "ops report must show zero dead jobs"),
    ) and (
        not missing_counters
        and contradiction_backlog <= args.max_contradiction_backlog
    )
    for name in missing_counters:
        ops.fail("ops_counter_missing", f"ops report missing counter {name}")
    if contradiction_backlog > args.max_contradiction_backlog:
        ops.fail("ops_contradiction_backlog_open", "ops report contradiction backlog exceeds threshold")
    ops.record(
        "ops_report", ops_report_ok,
        tripwires_passed=tripwires.get("passed") is True,
        dead_jobs=ops_dead_jobs,
        missing_counters=missing_counters,
        contradiction_backlog=contradiction_backlog,
    )

    deployment = ops.section("deployment", "deployment_missing")
    deployment_supervision = deployment.get("supervision") if isinstance(deployment.get("supervision"), Mapping) else {}
    required_deployment_controls = [
        "worker_run",
        "provider_check",
        "hosted_providers",
        "projection_recompute",
        "protected_suite",
        "embedding",
        "consolidation_run",
        "calibration",
        "lifecycle",
        "ops_report",
    ]
    missing_deployment_controls = [
        control
        for control in required_deployment_controls
        if deployment_supervision.get(control) is not True and deployment.get(f"{control}_supervised") is not True
    ]
    alert_route = deployment.get("alert_route") if isinstance(deployment.get("alert_route"), Mapping) else {}
    alert_route_configured = alert_route.get("configured") is True or deployment.get("alert_route_configured") is True
    alert_route_delivery_verified = (
        alert_route.get("last_delivery_verified") is True or deployment.get("alert_route_delivery_verified") is True
    )
    alert_route_ok = alert_route_configured and alert_route_delivery_verified
    execution_fingerprint = str(deployment.get("execution_fingerprint") or "")
    deployment_latency_raw = deployment.get("latency_ms", deployment.get("p95_latency_ms", deployment.get("max_latency_ms")))
    deployment_latency_ms = as_float(deployment_latency_raw)
    deployment_bindings = deployment.get("bindings") if isinstance(deployment.get("bindings"), Mapping) else {}

    def _deployment_binding(name: str) -> Any:
        return deployment_bindings.get(name, deployment.get(name))

    def _deployment_binding_int(name: str) -> int:
        value = _deployment_binding(name)
        if type(value) is int:
            return value
        if isinstance(value, str) and value.strip().isdecimal() and (parsed := as_int(value)) is not None:
            return parsed
        ops.fail(f"deployment_{name}_invalid", f"deployment binding {name} must be an integer")
        return -1

    deployment_count_bindings = {
        "worker_processed_jobs": processed_jobs,
        "provider_check_count": len(provider_rows),
        "projection_changed_evidence_count": changed_count,
        "protected_suite_case_count": suite_case_count,
        "embedded_cid_hash_count": embedded_count,
        "consolidation_source_hash_count": len(consolidation_hashes),
        "calibration_example_count": calibration_examples,
        "lifecycle_evaluated": lifecycle_evaluated,
        "ops_counter_count": len(ops_counters),
    }
    deployment_binding_mismatches: list[dict[str, Any]] = []
    for field, expected in deployment_count_bindings.items():
        actual = _deployment_binding_int(field)
        if actual != expected:
            deployment_binding_mismatches.append({"field": field, "expected": expected, "actual": actual})
    protected_suite_fingerprint = str(suite.get("fingerprint") or "")
    deployment_suite_fingerprint = str(_deployment_binding("protected_suite_fingerprint") or "")
    suite_fingerprint_bound = bool(protected_suite_fingerprint) and deployment_suite_fingerprint == protected_suite_fingerprint
    deployment_ok = (
        deployment.get("ok", True) is True
        and deployment.get("production_validated") is True
        and not missing_deployment_controls
        and alert_route_ok
        and "sha256:" in execution_fingerprint.lower()
        and deployment_latency_ms is not None and 0 <= deployment_latency_ms <= args.max_deployment_latency_ms
        and not deployment_binding_mismatches
        and suite_fingerprint_bound
    )
    if deployment.get("ok", True) is not True:
        ops.fail("deployment_not_ok", "deployment evidence must be ok")
    if deployment.get("production_validated") is not True:
        ops.fail("deployment_production_validation_missing", "deployment evidence must be production validated")
    for control in missing_deployment_controls:
        ops.fail("deployment_control_missing", f"deployment supervision evidence missing for {control}")
    if not alert_route_ok:
        ops.fail("deployment_alert_route_missing", "deployment alert route must be configured and delivery verified")
    if "sha256:" not in execution_fingerprint.lower():
        ops.fail("deployment_execution_fingerprint_missing", "deployment execution fingerprint must include sha256")
    if deployment_latency_ms is None or deployment_latency_ms < 0:
        ops.fail("deployment_latency_invalid", "deployment latency must be present, finite, and non-negative")
    elif deployment_latency_ms > args.max_deployment_latency_ms:
        ops.fail("deployment_latency_too_high", "deployment latency exceeds threshold")
    for mismatch in deployment_binding_mismatches:
        ops.fail(
            "deployment_count_binding_mismatch",
            f"deployment binding {mismatch['field']} expected {mismatch['expected']} got {mismatch['actual']}",
        )
    if not suite_fingerprint_bound:
        ops.fail("deployment_fingerprint_binding_mismatch", "deployment must bind protected suite fingerprint")
    ops.record(
        "deployment", deployment_ok,
        production_validated=deployment.get("production_validated") is True,
        missing_controls=missing_deployment_controls,
        alert_route_configured=alert_route_configured,
        alert_route_delivery_verified=alert_route_delivery_verified,
        execution_fingerprint_present="sha256:" in execution_fingerprint.lower(),
        latency_ms=deployment_latency_ms,
        latency_threshold_ms=args.max_deployment_latency_ms,
        binding_mismatches=deployment_binding_mismatches,
        protected_suite_fingerprint_bound=suite_fingerprint_bound,
    )

    redaction = ops.redaction(
        bundle.get("redaction"),
        _OPS_OMISSIONS["consolidation-ops-check"],
        _forbidden_raw_paths(bundle, keys=_CONSOLIDATION_RAW_FIELDS),
        "bundle contains raw prompts, evidence, credentials, or CIDs", missing="redaction flag {} must be true",
    )

    ops.emit(
        args.expected_fingerprint, "consolidation ops", redaction,
        bundle={
            "name": bundle.get("name"),
            "production_validated": validation_scope.get("production_validated") is True,
            "worker_backend": worker_backend,
            "worker_processed_jobs": processed_jobs,
            "provider_check_count": len(provider_rows),
            "hosted_required_roles": required_roles,
            "projection_changed_evidence_count": changed_count,
            "protected_suite_case_count": suite_case_count,
            "protected_suite_protected_count": protected_count,
            "embedding_provider": embedding_provider,
            "embedding_dimensions": dimensions,
            "consolidation_source_hash_count": len(consolidation_hashes),
            "calibration_dataset_fingerprint_present": "sha256:" in dataset_fingerprint.lower(),
            "lifecycle_evaluated": lifecycle_evaluated,
            "ops_tripwires_passed": tripwires.get("passed") is True,
            "deployment_latency_ms": deployment_latency_ms,
            "deployment_alert_route_configured": alert_route_configured,
            "deployment_alert_route_delivery_verified": alert_route_delivery_verified,
        },
        requirements={
            "production_validated": True,
            "target_environment": "production",
            "operator_asserted": True,
            "worker_backend": "postgres",
            "worker_job_kinds": required_worker_kinds,
            **_report_options(args, "min_worker_cycles", "min_processed_jobs", "max_dead_jobs"),
            "required_provider_checks": required_provider_checks,
            "hosted_forbid_local": True,
            "required_hosted_roles": required_roles,
            "projection_backend": "postgres",
            **_report_options(args, "min_projection_cases", "min_affected_assertions", "min_affected_entities",
                              "min_affected_relations", "min_gate_cases", "min_protected"),
            "required_tiers": required_tiers,
            "min_embedding_dimensions": args.min_embedding_dimensions,
            "min_embedding_cids": args.min_embedding_cids,
            "required_consolidation_passes": required_passes,
            **_report_options(args, "min_evaluated_candidates", "min_promoted_candidates",
                              "min_calibration_examples", "min_calibration_correct",
                              "min_calibration_incorrect", "min_calibration_coverage",
                              "max_calibration_false_accept_rate", "min_lifecycle_evaluated"),
            "required_ops_counters": required_counters,
            "max_contradiction_backlog": args.max_contradiction_backlog,
            "required_deployment_controls": required_deployment_controls,
            "max_deployment_latency_ms": args.max_deployment_latency_ms,
        },
    )


def _load_belief_revision_cases(args: argparse.Namespace) -> list[Mapping[str, Any]]:
    if bool(args.cases) == bool(args.cases_json):
        raise SystemExit("belief-revision-check requires exactly one of --cases or --cases-json")
    try:
        loaded = json.loads(Path(args.cases).expanduser().read_text(encoding="utf-8")) if args.cases else json.loads(args.cases_json)
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"belief revision cases denied: {exc}") from exc
    if isinstance(loaded, Mapping) and "belief_cases" in loaded:
        loaded = loaded["belief_cases"]
    if not isinstance(loaded, list):
        raise SystemExit("belief revision cases must be a JSON array")
    if not all(isinstance(item, Mapping) for item in loaded):
        raise SystemExit("belief revision cases must contain JSON objects")
    return loaded


def cmd_belief_revision_check(args: argparse.Namespace) -> None:
    from mnemosyne.belief import validate_belief_revision_cases

    report = validate_belief_revision_cases(
        _load_belief_revision_cases(args),
        min_cases=args.min_cases,
        required_case_ids=args.require_case,
    )
    report["expected_fingerprint_present"] = bool(args.expected_fingerprint)
    if args.expected_fingerprint and args.expected_fingerprint.strip().lower() != report["fingerprint"]:
        report["ok"] = False
        report["findings"].append(
            {
                "code": "fingerprint_mismatch",
                "message": "belief revision suite fingerprint mismatch",
            }
        )
    emit(report)
    if not report["ok"]:
        raise SystemExit(1)


def _load_provenance_trust_suite(args: argparse.Namespace) -> Mapping[str, Any]:
    if bool(args.suite) == bool(args.suite_json):
        raise SystemExit("provenance-trust-check requires exactly one of --suite or --suite-json")
    try:
        loaded = (
            json.loads(Path(args.suite).expanduser().read_text(encoding="utf-8"))
            if args.suite
            else json.loads(args.suite_json)
        )
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"provenance trust suite denied: {exc}") from exc
    if not isinstance(loaded, Mapping):
        raise SystemExit("provenance trust suite must be a JSON object")
    cases = loaded.get("cases")
    if not isinstance(cases, list) or not all(isinstance(item, Mapping) for item in cases):
        raise SystemExit("provenance trust suite requires cases array of JSON objects")
    return loaded


def _provenance_string_list(value: Any, *, field: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list | tuple) and all(isinstance(item, str) for item in value):
        return list(dict.fromkeys(item for item in value if item))
    raise SystemExit(f"provenance trust suite field {field} must be a string or string array")


def _provenance_bool(value: Any, *, field: str, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise SystemExit(f"provenance trust suite field {field} must be boolean")


def _provenance_trust_fingerprint(report: Mapping[str, Any]) -> str:
    payload = {
        "suite": report.get("suite"),
        "required_case_ids": report.get("required_case_ids"),
        "checks": report.get("checks"),
        "findings": report.get("findings"),
    }
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def cmd_provenance_trust_check(args: argparse.Namespace) -> None:
    from mnemosyne.provenance import C2paToolVerifier, ProvenanceTrustPolicy, SignedProvenanceVerifier

    suite = _load_provenance_trust_suite(args)
    cases = list(suite["cases"])
    tool_path = str(args.c2pa_tool or suite.get("tool") or suite.get("c2pa_tool") or "").strip()
    trusted_issuers = _provenance_string_list(
        suite.get("trusted_issuers", suite.get("trustedIssuers")),
        field="trusted_issuers",
    )
    trusted_roots = _provenance_string_list(
        suite.get("trusted_roots", suite.get("trustedRoots")),
        field="trusted_roots",
    )
    policy_raw = suite.get("trust_policy", suite.get("trustPolicy")) or {}
    if not isinstance(policy_raw, Mapping):
        raise SystemExit("provenance trust suite trust_policy must be a JSON object")
    try:
        trust_policy = ProvenanceTrustPolicy.from_dict(dict(policy_raw))
    except ValueError as exc:
        raise SystemExit(f"provenance trust policy denied: {exc}") from exc

    required_case_ids = list(
        dict.fromkeys(
            [
                *_provenance_string_list(
                    suite.get("required_cases", suite.get("requiredCases")),
                    field="required_cases",
                ),
                *(args.require_case or []),
            ]
        )
    )
    if not all(isinstance(item, str) for item in required_case_ids):
        raise SystemExit("provenance trust suite required_cases must be string case IDs")

    findings: list[dict[str, Any]] = []
    if not tool_path:
        findings.append(_ops_finding("missing_c2pa_tool", "provenance trust suite requires a c2pa tool"))
    if len(cases) < args.min_cases:
        findings.append(
            _ops_finding(
                "insufficient_cases",
                f"provenance trust suite requires at least {args.min_cases} cases",
            )
        )
    policy_issuers = {
        item
        for rule in trust_policy.rules
        for item in rule.trusted_issuers
    }
    policy_roots = {
        item
        for rule in trust_policy.rules
        for item in rule.trusted_roots
    }
    configured_issuer_count = len({*trusted_issuers, *trust_policy.trusted_issuers, *policy_issuers})
    configured_root_count = len({*trusted_roots, *trust_policy.trusted_roots, *policy_roots})
    if configured_issuer_count == 0:
        findings.append(_ops_finding("missing_trusted_issuer", "trusted provenance issuer is required"))
    if configured_root_count == 0:
        findings.append(_ops_finding("missing_trusted_root", "trusted provenance certificate root is required"))

    verifier = C2paToolVerifier(
        tool_path=tool_path or "c2patool",
        trusted_issuers=tuple(trusted_issuers),
        trusted_roots=tuple(trusted_roots),
        trust_policy=trust_policy,
        timeout_seconds=args.timeout,
        fallback=SignedProvenanceVerifier(),
    )

    checks: list[dict[str, Any]] = []
    seen_case_ids: set[str] = set()
    for index, raw_case in enumerate(cases, start=1):
        case = dict(raw_case)
        case_id = str(case.get("id") or f"case-{index}")
        seen_case_ids.add(case_id)
        case_findings: list[dict[str, Any]] = []
        asset_path_raw = case.get("asset_path") or case.get("c2pa_asset_path")
        asset_sha = None
        decision_dict: dict[str, Any] | None = None
        diagnostics_summary: dict[str, Any] = {}
        if not isinstance(asset_path_raw, str) or not asset_path_raw:
            case_findings.append(_ops_finding("missing_asset_path", "case requires asset_path", case_id=case_id))
            payload = b""
        else:
            asset_path = Path(asset_path_raw).expanduser()
            try:
                payload = asset_path.read_bytes()
            except OSError as exc:
                case_findings.append(
                    _ops_finding(
                        "asset_read_failed",
                        f"case asset could not be read: {exc}",
                        case_id=case_id,
                    )
                )
                payload = b""
            asset_sha = sha256(payload).hexdigest() if payload else None
            manifest_raw = case.get("manifest") or {}
            if not isinstance(manifest_raw, Mapping):
                raise SystemExit(f"provenance trust case {case_id} manifest must be a JSON object")
            manifest = dict(manifest_raw)
            manifest.setdefault("asset_path", str(asset_path))
            if asset_sha and "sha256" not in manifest and "content_hash" not in manifest:
                manifest["sha256"] = asset_sha
            if payload and tool_path:
                decision = verifier.verify(payload, manifest)
                decision_dict = {
                    "valid": decision.valid,
                    "trusted": decision.trusted,
                    "quarantine": decision.quarantine,
                    "trust_delta": decision.trust_delta,
                    "reason": decision.reason,
                }
                signer = decision.diagnostics.get("signer")
                certificate_roots = [
                    str(item) for item in (decision.diagnostics.get("certificate_roots") or []) if isinstance(item, str)
                ]
                effective_trusted_roots = [
                    str(item) for item in (decision.diagnostics.get("trusted_roots") or trusted_roots) if isinstance(item, str)
                ]
                root_matches = sorted(set(certificate_roots).intersection(effective_trusted_roots))
                diagnostics_summary = {
                    "signer": signer,
                    "certificate_root_count": len(certificate_roots),
                    "trusted_issuer_count": len(decision.diagnostics.get("trusted_issuers") or trusted_issuers),
                    "trusted_root_count": len(effective_trusted_roots),
                    "trusted_root_matched": bool(root_matches),
                    "asset_binding": decision.diagnostics.get("asset_binding"),
                }
                expected_valid = _provenance_bool(case.get("expect_valid"), field=f"{case_id}.expect_valid", default=True)
                expected_trusted = _provenance_bool(
                    case.get("expect_trusted"),
                    field=f"{case_id}.expect_trusted",
                    default=True,
                )
                expected_quarantine = _provenance_bool(
                    case.get("expect_quarantine"),
                    field=f"{case_id}.expect_quarantine",
                    default=False,
                )
                if decision.valid is not expected_valid:
                    case_findings.append(
                        _ops_finding("validity_mismatch", "provenance validity expectation failed", case_id=case_id)
                    )
                if decision.trusted is not expected_trusted:
                    case_findings.append(
                        _ops_finding("trust_mismatch", "provenance trust expectation failed", case_id=case_id)
                    )
                if decision.quarantine is not expected_quarantine:
                    case_findings.append(
                        _ops_finding(
                            "quarantine_mismatch",
                            "provenance quarantine expectation failed",
                            case_id=case_id,
                        )
                    )
                expected_signer = case.get("expect_signer", case.get("expected_signer"))
                if expected_signer and signer != expected_signer:
                    case_findings.append(
                        _ops_finding("signer_mismatch", "provenance signer expectation failed", case_id=case_id)
                    )
                expected_roots = _provenance_string_list(
                    case.get("expect_root", case.get("expected_root")),
                    field=f"{case_id}.expect_root",
                )
                missing_roots = [item for item in expected_roots if item not in certificate_roots]
                if missing_roots:
                    case_findings.append(
                        _ops_finding(
                            "certificate_root_mismatch",
                            "provenance certificate root expectation failed",
                            case_id=case_id,
                        )
                    )
        checks.append(
            {
                "id": case_id,
                "ok": not case_findings,
                "asset_sha256": asset_sha,
                "decision": decision_dict,
                "diagnostics": diagnostics_summary,
                "findings": case_findings,
            }
        )
        findings.extend(case_findings)

    for required in required_case_ids:
        if required not in seen_case_ids:
            findings.append(_ops_finding("missing_required_case", f"required case {required} is missing"))

    report: dict[str, Any] = {
        "ok": not findings,
        "suite": {
            "name": suite.get("name"),
            "case_count": len(cases),
            "tool_configured": bool(tool_path),
            "trusted_issuer_count": configured_issuer_count,
            "trusted_root_count": configured_root_count,
            "requires_trusted_issuer": bool(trust_policy.require_trusted_issuer or trusted_issuers),
            "requires_trusted_root": bool(trust_policy.require_trusted_root or trusted_roots),
        },
        "required_case_ids": sorted(required_case_ids),
        "redaction": {
            "asset_bytes_omitted": True,
            "raw_manifest_omitted": True,
            "raw_verifier_stdout_omitted": True,
            "raw_verifier_stderr_omitted": True,
        },
        "checks": checks,
        "findings": findings,
    }
    report["fingerprint"] = _provenance_trust_fingerprint(report)
    report["expected_fingerprint_present"] = bool(args.expected_fingerprint)
    if args.expected_fingerprint and args.expected_fingerprint.strip().lower() != report["fingerprint"]:
        report["ok"] = False
        report["findings"].append(
            _ops_finding("fingerprint_mismatch", "provenance trust suite fingerprint mismatch")
        )
    emit(report)
    if not report["ok"]:
        raise SystemExit(1)


def _nonblank_strings(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str) and item.strip()]


def _provenance_ops_provider_local(provider: Any) -> bool:
    provider_kind = str(provider or "").strip().lower()
    return provider_kind in {"", "deterministic", "local", "mock", "none", "test"}


def cmd_provenance_ops_check(args: argparse.Namespace) -> None:
    bundle = _load_ops_bundle(args, "provenance ops")
    profile = _ops_check_profile(bundle)
    ops = _OpsChecks(bundle, "provenance ops")

    validation_scope = ops.validation_scope()

    verifier = ops.section("c2pa_verifier", "verifier_missing", fallback="verifier")
    verifier_provider = verifier.get("provider") or verifier.get("provider_kind")
    verifier_local = _provenance_ops_provider_local(verifier_provider)
    timeout_seconds = ops.number(
        verifier.get('timeout_seconds'), "verifier timeout", "verifier_timeout_invalid",
        default=args.max_verifier_timeout_seconds + 1.0,
    )
    verifier_ok = ops.verify(
        (verifier.get("ok") is True, "verifier_not_ok", "C2PA verifier evidence must be ok"),
        (not verifier_local, "verifier_provider_local", "C2PA verifier provider must be command, container, or hosted"),
        (verifier.get("tool_version"), "verifier_version_missing", "C2PA verifier tool version is required"),
        (verifier.get("tool_path_hash") or verifier.get("tool_digest"),
         "verifier_tool_hash_missing", "C2PA verifier tool path/digest hash is required"),
        *((verifier.get(field) is True, "verifier_control_missing",
           f"C2PA verifier control {field} is required")
          for field in ("command_isolated", "no_shell", "asset_file_preferred",)),
        (timeout_seconds <= args.max_verifier_timeout_seconds,
         "verifier_timeout_too_high", "C2PA verifier timeout exceeds threshold"),
    )
    ops.record(
        "c2pa_verifier", verifier_ok,
        provider=verifier_provider,
        provider_local=verifier_local,
        tool_version_present=bool(verifier.get("tool_version")),
        tool_hash_present=bool(verifier.get("tool_path_hash") or verifier.get("tool_digest")),
        timeout_seconds=timeout_seconds,
    )

    trust_roots = ops.section("trust_roots", "trust_roots_missing")
    issuer_count = ops.count(
        trust_roots.get('trusted_issuer_count'), "trusted issuer count", "trusted_issuer_count_invalid",
        default=len(_nonblank_strings(trust_roots.get('trusted_issuer_hashes'))),
    )
    root_fingerprints = _nonblank_strings(trust_roots.get("root_fingerprints") or trust_roots.get("trusted_root_hashes"))
    root_count = ops.count(
        trust_roots.get('trusted_root_count'), "trusted root count", "trusted_root_count_invalid",
        default=len(root_fingerprints),
    )
    policy_fingerprint = str(trust_roots.get("policy_fingerprint") or "")
    trust_roots_ok = ops.verify(
        (trust_roots.get("ok") is True, "trust_roots_not_ok", "trust-roots evidence must be ok"),
        (issuer_count >= args.min_trusted_issuers,
         "trusted_issuer_count_too_low", "trusted issuer count is below threshold"),
        (root_count >= args.min_trusted_roots and len(root_fingerprints) >= args.min_trusted_roots,
         "trusted_root_count_too_low", "trusted root count is below threshold"),
        ("sha256:" in policy_fingerprint.lower(),
         "trust_policy_fingerprint_missing", "trust policy fingerprint is required"),
        *((trust_roots.get(field) is True, "trust_root_control_missing",
           f"trust-root control {field} is required")
          for field in ("rotation_verified", "stale_roots_rejected", "untrusted_issuer_quarantined",
                       "asset_scope_enforced",)),
    )
    ops.record(
        "trust_roots", trust_roots_ok,
        trusted_issuer_count=issuer_count,
        trusted_root_count=root_count,
        root_fingerprint_count=len(root_fingerprints),
        policy_fingerprint_present="sha256:" in policy_fingerprint.lower(),
    )

    trust_check = ops.section("provenance_trust", "provenance_trust_missing", fallback="provenance_trust_check")
    suite_summary = trust_check.get("suite") if isinstance(trust_check.get("suite"), Mapping) else {}
    suite_case_count = ops.count(
        suite_summary.get('case_count', trust_check.get('case_count')), "provenance trust case count",
        "provenance_trust_case_count_invalid",
    )
    suite_issuer_count = ops.count(
        suite_summary.get('trusted_issuer_count', trust_check.get('trusted_issuer_count')),
        "provenance trust issuer count", "provenance_trust_issuer_count_invalid",
    )
    suite_root_count = ops.count(
        suite_summary.get('trusted_root_count', trust_check.get('trusted_root_count')),
        "provenance trust root count", "provenance_trust_root_count_invalid",
    )
    trust_redaction = trust_check.get("redaction") if isinstance(trust_check.get("redaction"), Mapping) else {}
    provenance_trust_ok = ops.verify(
        (trust_check.get("ok") is True, "provenance_trust_not_ok", "provenance-trust evidence must be ok"),
        (trust_check.get("fingerprint"),
         "provenance_trust_fingerprint_missing", "provenance-trust fingerprint is required"),
        (suite_case_count >= args.min_cases,
         "provenance_trust_cases_too_low", "provenance-trust case count is below threshold"),
        (suite_issuer_count >= args.min_trusted_issuers,
         "provenance_trust_issuers_too_low", "provenance-trust issuer count is below threshold"),
        (suite_root_count >= args.min_trusted_roots,
         "provenance_trust_roots_too_low", "provenance-trust root count is below threshold"),
        *((trust_redaction.get(field) is True, "provenance_trust_redaction_missing",
           f"provenance-trust redaction {field} is required")
          for field in ("asset_bytes_omitted", "raw_manifest_omitted", "raw_verifier_stdout_omitted",
                       "raw_verifier_stderr_omitted",)),
    )
    ops.record(
        "provenance_trust", provenance_trust_ok,
        case_count=suite_case_count,
        trusted_issuer_count=suite_issuer_count,
        trusted_root_count=suite_root_count,
        fingerprint_present=bool(trust_check.get("fingerprint")),
    )

    asset_bound = ops.section("asset_bound_cases", "asset_bound_cases_missing")
    cases_raw = asset_bound.get("cases")
    asset_cases = [item for item in cases_raw if isinstance(item, Mapping)] if isinstance(cases_raw, list) else []
    trusted_cases = 0
    quarantine_cases = 0
    case_rows: list[dict[str, Any]] = []
    for index, case in enumerate(asset_cases, start=1):
        case_id = str(case.get("id") or f"case-{index}")
        expected = str(case.get("expected") or case.get("expected_decision") or "").lower()
        asset_hash_present = "sha256:" in str(case.get("asset_sha256") or "").lower()
        manifest_hash_present = "sha256:" in str(case.get("manifest_sha256") or "").lower()
        asset_binding_matched = case.get("asset_binding_matched") is True
        valid = case.get("valid") is True
        trusted = case.get("trusted") is True
        quarantined = case.get("quarantined") is True
        if expected == "trusted":
            trusted_cases += 1 if valid and trusted and asset_binding_matched and not quarantined else 0
        if expected in {"quarantine", "quarantined", "reject"}:
            quarantine_cases += 1 if quarantined else 0
        row_ok = (
            asset_hash_present
            and manifest_hash_present
            and (
                (expected == "trusted" and valid and trusted and asset_binding_matched and not quarantined)
                or (expected in {"quarantine", "quarantined", "reject"} and quarantined)
            )
        )
        if not row_ok:
            ops.fail("asset_bound_case_failed", "asset-bound provenance case failed", case_id=case_id)
        case_rows.append(
            {
                "id": case_id,
                "ok": row_ok,
                "expected": expected,
                "asset_hash_present": asset_hash_present,
                "manifest_hash_present": manifest_hash_present,
                "asset_binding_matched": asset_binding_matched,
                "valid": valid,
                "trusted": trusted,
                "quarantined": quarantined,
            }
        )
    asset_bound_ok = ops.verify(
        (asset_bound.get("ok") is True, "asset_bound_cases_not_ok", "asset-bound cases evidence must be ok"),
        (len(asset_cases) >= args.min_cases, "asset_bound_cases_too_low", "asset-bound case count is below threshold"),
        (trusted_cases >= args.min_trusted_cases,
         "trusted_asset_cases_too_low", "trusted asset case count is below threshold"),
        (quarantine_cases >= args.min_quarantine_cases,
         "quarantine_asset_cases_too_low", "quarantine asset case count is below threshold"),
    ) and all((row["ok"] for row in case_rows))
    ops.record(
        "asset_bound_cases", asset_bound_ok,
        case_count=len(asset_cases),
        trusted_cases=trusted_cases,
        quarantine_cases=quarantine_cases,
        cases=case_rows,
    )

    quarantine = ops.section("quarantine", "quarantine_missing")
    quarantine_case_count = ops.count(
        quarantine.get('case_count', quarantine_cases), "quarantine case count", "quarantine_case_count_invalid",
        default=quarantine_cases,
    )
    quarantine_ok = ops.verify(
        (quarantine.get("ok") is True, "quarantine_not_ok", "quarantine evidence must be ok"),
        *((quarantine.get(field) is True, "quarantine_control_missing",
           f"quarantine control {field} is required")
          for field in ("untrusted_signer_quarantined", "untrusted_root_quarantined",
                       "digest_mismatch_quarantined", "hidden_from_default_retrieval",
                       "default_retrieval_exclusion_verified",)),
        (quarantine_case_count >= args.min_quarantine_cases,
         "quarantine_cases_too_low", "quarantine case count is below threshold"),
    )
    ops.record(
        "quarantine", quarantine_ok,
        case_count=quarantine_case_count,
        hidden_from_default_retrieval=quarantine.get("hidden_from_default_retrieval") is True,
    )

    ingestion = ops.section("ingestion", "ingestion_missing")
    ingestion_backend = str(ingestion.get("backend") or "").strip().lower()
    evidence_hashes = _nonblank_strings(ingestion.get("evidence_cid_hashes"))
    capability_tags = set(_nonblank_strings(ingestion.get("capability_tags")))
    trusted_ingests = ops.count(
        ingestion.get('trusted_ingest_count'), "trusted ingest count", "ingestion_trusted_count_invalid",
    )
    quarantined_ingests = ops.count(
        ingestion.get('quarantined_ingest_count'), "quarantined ingest count",
        "ingestion_quarantined_count_invalid",
    )
    required_tags = {"asset-bound-provenance", "provenance-valid", "provenance-verified", "quarantined"}
    missing_tags = sorted(required_tags - capability_tags)
    ingestion_backend_ok = _ops_check_backend_accepted(
        ingestion_backend, profile, frozenset({"postgres", "postgresql"})
    )
    ingestion_ok = ops.verify(
        (ingestion.get("ok") is True, "ingestion_not_ok", "provenance ingestion evidence must be ok"),
        (ingestion_backend_ok, "ingestion_backend_not_postgres", "provenance ingestion backend must be postgres"),
        (ingestion.get("production_validated") is True,
         "ingestion_production_validation_missing", "provenance ingestion must be production validated"),
        (ingestion.get("tenant_hash"),
         "ingestion_tenant_hash_missing", "provenance ingestion tenant identity must be hashed"),
        (len(evidence_hashes) >= args.min_cases,
         "ingestion_evidence_hashes_too_low", "provenance ingestion evidence hash count is too low"),
        (trusted_ingests >= args.min_trusted_cases,
         "ingestion_trusted_too_low", "trusted provenance ingest count is too low"),
        (quarantined_ingests >= args.min_quarantine_cases,
         "ingestion_quarantined_too_low", "quarantined provenance ingest count is too low"),
    ) and not missing_tags
    for tag in missing_tags:
        ops.fail("ingestion_capability_tag_missing", f"ingestion capability tag {tag} is missing")
    ops.record(
        "ingestion", ingestion_ok,
        backend=ingestion_backend,
        evidence_hash_count=len(evidence_hashes),
        trusted_ingest_count=trusted_ingests,
        quarantined_ingest_count=quarantined_ingests,
        missing_tags=missing_tags,
    )

    deployment = ops.section("deployment", "deployment_missing")
    deployment_flags = {
        "production_validated": deployment.get("production_validated") is True,
        "supervised_verifier": deployment.get("supervised_verifier") is True,
        "health_check_passed": deployment.get("health_check_passed") is True,
        "trust_root_refresh_verified": deployment.get("trust_root_refresh_verified") is True,
        "quarantine_drill_verified": deployment.get("quarantine_drill_verified") is True,
        "ingestion_pipeline_supervised": deployment.get("ingestion_pipeline_supervised") is True,
        "alert_route_configured": deployment.get("alert_route_configured") is True,
    }
    deployment_surface = str(deployment.get("surface") or "").strip().lower()
    deployment_surface_ok = deployment_surface in {"command", "container", "hosted"}
    deployment_latency_ms = ops.number(
        deployment.get('latency_ms'), "deployment latency_ms", "deployment_latency_invalid",
        default=args.max_deployment_latency_ms + 1.0,
    )
    execution_fingerprint = str(deployment.get("execution_fingerprint") or "").strip()
    deployment_policy_fingerprint = str(deployment.get("policy_fingerprint") or "").strip()
    deployment_ingestion_hash_count = ops.count(
        deployment.get('ingestion_evidence_hash_count'), "deployment ingestion_evidence_hash_count",
        "deployment_ingestion_hash_count_invalid",
    )
    policy_fingerprint_matches = bool(deployment_policy_fingerprint) and deployment_policy_fingerprint == policy_fingerprint
    ingestion_hash_count_matches = deployment_ingestion_hash_count == len(evidence_hashes)
    execution_fingerprint_present = "sha256:" in execution_fingerprint.lower()
    missing_deployment_flags = [name for name, ok in deployment_flags.items() if not ok]
    deployment_ok = (
        not missing_deployment_flags
        and deployment_surface_ok
        and execution_fingerprint_present
        and policy_fingerprint_matches
        and ingestion_hash_count_matches
        and deployment_latency_ms <= args.max_deployment_latency_ms
    )
    for flag in missing_deployment_flags:
        ops.fail("deployment_control_missing", f"deployment control {flag} is required")
    if not deployment_surface_ok:
        ops.fail("deployment_surface_invalid", "deployment surface must be command, container, or hosted")
    if not execution_fingerprint_present:
        ops.fail("deployment_execution_fingerprint_missing", "deployment execution_fingerprint must be SHA-256")
    if not policy_fingerprint_matches:
        ops.fail(
            "deployment_policy_fingerprint_mismatch",
            "deployment policy_fingerprint must match trust-roots policy fingerprint",
        )
    if not ingestion_hash_count_matches:
        ops.fail(
            "deployment_ingestion_hash_count_mismatch",
            "deployment ingestion_evidence_hash_count must match ingestion evidence hash count",
        )
    if deployment_latency_ms > args.max_deployment_latency_ms:
        ops.fail("deployment_latency_too_high", "deployment latency exceeds threshold")
    ops.record(
        "deployment", deployment_ok,
        surface=deployment_surface,
        latency_ms=deployment_latency_ms,
        max_latency_ms=args.max_deployment_latency_ms,
        missing_controls=missing_deployment_flags,
        execution_fingerprint_present=execution_fingerprint_present,
        policy_fingerprint_matches=policy_fingerprint_matches,
        ingestion_hash_count_matches=ingestion_hash_count_matches,
    )

    redaction = ops.redaction(
        bundle.get("redaction"),
        _OPS_OMISSIONS["provenance-ops-check"],
        _forbidden_raw_paths(bundle, keys=_PROVENANCE_RAW_FIELDS),
        "bundle contains raw assets, manifests, verifier output, certificates, or credentials", missing="redaction flag {} must be true",
    )

    ops.emit(
        args.expected_fingerprint, "provenance ops", redaction,
        bundle={
            "name": bundle.get("name"),
            "production_validated": validation_scope.get("production_validated") is True,
            "verifier_provider": verifier_provider,
            "trusted_issuer_count": issuer_count,
            "trusted_root_count": root_count,
            "asset_case_count": len(asset_cases),
            "trusted_asset_cases": trusted_cases,
            "quarantine_asset_cases": quarantine_cases,
            "ingestion_backend": ingestion_backend,
            "ingestion_evidence_hash_count": len(evidence_hashes),
        },
        requirements={
            "production_validated": True,
            "target_environment": "production",
            "operator_asserted": True,
            **_report_options(args, "min_cases", "min_trusted_cases", "min_quarantine_cases",
                              "min_trusted_roots", "min_trusted_issuers", "max_verifier_timeout_seconds",
                              "max_deployment_latency_ms"),
            "ingestion_backend": "sqlite" if profile == OPS_CHECK_SQLITE_PROFILE else "postgres",
        },
    )


def _multimodal_provider_local(provider: Any) -> bool:
    provider_kind = str(provider or "").strip().lower()
    return provider_kind in {"", "deterministic", "local", "metadata", "embedded", "mock", "none", "test"}


def cmd_multimodal_ops_check(args: argparse.Namespace) -> None:
    from mnemosyne.media import MEDIA_EXTRACT_JOB

    bundle = _load_ops_bundle(args, "multimodal ops")
    ops = _OpsChecks(bundle, "multimodal ops")

    validation_scope = ops.validation_scope()

    required_provider_checks = sorted(set(args.require_provider_check or ("media_embedding", "media_extractor")))
    provider_rows = ops.providers(required_provider_checks, _multimodal_provider_local, report_skips=True)

    object_store = ops.section("object_store", "object_store_missing")
    object_store_provider = object_store.get("provider") or object_store.get("backend")
    object_store_local = str(object_store_provider or "").strip().lower() in {"", "local", "filesystem", "file", "none", "test"}
    object_hash_count = ops.count(
        object_store.get('asset_hash_count'), "object store asset hash count", "object_store_hash_count_invalid",
        default=len(_nonblank_strings(object_store.get('asset_hashes'))),
    )
    object_store_ok = ops.verify(
        (object_store.get("ok") is True, "object_store_not_ok", "object-store evidence must be ok"),
        (not object_store_local, "object_store_local", "object-store provider must be non-local for production"),
        (object_store.get("encrypted") is True, "object_store_encryption_missing", "object-store encryption is required"),
        (object_store.get("key_provider") in ("command", "kms", "vault", "hsm"),
         "object_store_key_provider_invalid", "object-store key provider must be externalized"),
        (object_store.get("externalized_payloads") is True,
         "object_store_externalization_missing", "raw media payloads must be externalized"),
        (object_hash_count >= args.min_media_cases,
         "object_store_hash_count_too_low", "object-store asset hash count is below threshold"),
    )
    ops.record(
        "object_store", object_store_ok,
        provider=object_store_provider,
        provider_local=object_store_local,
        encrypted=object_store.get("encrypted") is True,
        asset_hash_count=object_hash_count,
    )

    extraction = ops.section("extraction", "extraction_missing")
    extractor_provider = extraction.get("provider") or extraction.get("provider_kind")
    extractor_local = _multimodal_provider_local(extractor_provider)
    extraction_modalities = set(_nonblank_strings(extraction.get("modalities")))
    required_modalities = sorted(set(args.require_modality or ["audio", "image", "video"]))
    missing_modalities = [modality for modality in required_modalities if modality not in extraction_modalities]
    extraction_cases_raw = extraction.get("cases")
    extraction_cases = [item for item in extraction_cases_raw if isinstance(item, Mapping)] if isinstance(extraction_cases_raw, list) else []
    derived_relation_cases = 0
    searchable_cases = 0
    for case in extraction_cases:
        if case.get("media_derived_relation") is True:
            derived_relation_cases += 1
        if case.get("derived_text_searchable") is True:
            searchable_cases += 1
        if "sha256:" not in str(case.get("asset_sha256") or "").lower():
            ops.fail("extraction_asset_hash_missing", "extraction case asset hash is required")
        if "sha256:" not in str(case.get("derived_cid_hash") or "").lower():
            ops.fail("extraction_derived_hash_missing", "extraction case derived CID hash is required")
    extraction_ok = ops.verify(
        (extraction.get("ok") is True, "extraction_not_ok", "media extraction evidence must be ok"),
        (not extractor_local, "extractor_provider_local", "media extractor provider must be command, container, or hosted"),
        (extraction.get("contract_checked") is True,
         "extractor_contract_missing", "media extractor contract evidence is required"),
    ) and (
        not missing_modalities
        and len(extraction_cases) >= args.min_media_cases
        and derived_relation_cases >= args.min_media_cases
        and searchable_cases >= args.min_media_cases
    )
    for modality in missing_modalities:
        ops.fail("extractor_modality_missing", f"media extractor missing modality {modality}")
    if len(extraction_cases) < args.min_media_cases:
        ops.fail("extraction_cases_too_low", "media extraction case count is below threshold")
    if derived_relation_cases < args.min_media_cases:
        ops.fail("media_derived_relation_missing", "media-derived relation proof is below threshold")
    if searchable_cases < args.min_media_cases:
        ops.fail("derived_text_searchable_missing", "derived text search proof is below threshold")
    ops.record(
        "extraction", extraction_ok,
        provider=extractor_provider,
        provider_local=extractor_local,
        modalities=sorted(extraction_modalities),
        missing_modalities=missing_modalities,
        case_count=len(extraction_cases),
        derived_relation_cases=derived_relation_cases,
        searchable_cases=searchable_cases,
    )

    embedding = ops.section("media_embedding", "media_embedding_missing", fallback="embedding")
    embedding_provider = embedding.get("provider") or embedding.get("provider_kind")
    embedding_local = _multimodal_provider_local(embedding_provider)
    dimensions = ops.count(
        embedding.get('dimensions'), "media embedding dimensions", "media_embedding_dimensions_invalid",
    )
    embedding_modalities = set(_nonblank_strings(embedding.get("modalities")))
    missing_embedding_modalities = [modality for modality in required_modalities if modality not in embedding_modalities]
    embedded_hashes = _nonblank_strings(embedding.get("embedded_cid_hashes") or embedding.get("cid_hashes"))
    embedding_ok = ops.verify(
        (embedding.get("ok") is True, "media_embedding_not_ok", "media embedding evidence must be ok"),
        (not embedding_local,
         "media_embedding_provider_local", "media embedding provider must be command, container, or hosted"),
        (dimensions >= args.min_embedding_dimensions,
         "media_embedding_dimensions_too_low", "media embedding dimensions are below threshold"),
        (len(embedded_hashes) >= args.min_media_cases,
         "media_embedding_hash_count_too_low", "media embedding hash count is below threshold"),
    ) and (
        not missing_embedding_modalities
        and embedding.get("contract_checked") is True
        and embedding.get("raw_media_embedding_indexed") is True
    )
    for modality in missing_embedding_modalities:
        ops.fail("media_embedding_modality_missing", f"media embedding missing modality {modality}")
    if embedding.get("contract_checked") is not True:
        ops.fail("media_embedding_contract_missing", "media embedding contract evidence is required")
    if embedding.get("raw_media_embedding_indexed") is not True:
        ops.fail("raw_media_embedding_not_indexed", "raw media embedding indexing proof is required")
    ops.record(
        "media_embedding", embedding_ok,
        provider=embedding_provider,
        provider_local=embedding_local,
        dimensions=dimensions,
        embedded_hash_count=len(embedded_hashes),
        missing_modalities=missing_embedding_modalities,
    )

    retrieval = ops.section("retrieval", "retrieval_missing")
    retrieval_backend = str(retrieval.get("backend") or "").strip().lower()
    retrieval_cases_raw = retrieval.get("cases")
    retrieval_cases = [item for item in retrieval_cases_raw if isinstance(item, Mapping)] if isinstance(retrieval_cases_raw, list) else []
    vector_cases = 0
    derived_text_cases = 0
    for case in retrieval_cases:
        vector, derived = (
            ops.count(case.get(key), key, "retrieval_hit_count_invalid")
            for key in ("vector_hit_count", "derived_text_hit_count")
        )
        vector_cases += vector > 0 and case.get("stored_media_embedding") is True
        derived_text_cases += derived > 0
        if "sha256:" not in str(case.get("query_hash") or "").lower():
            ops.fail("retrieval_query_hash_missing", "retrieval case query hash is required")
    retrieval_ok = ops.verify(
        (retrieval.get("ok") is True, "retrieval_not_ok", "multimodal retrieval evidence must be ok"),
        (retrieval_backend in {"postgres", "postgresql"},
         "retrieval_backend_not_postgres", "multimodal retrieval backend must be postgres"),
        (retrieval.get("production_validated") is True,
         "retrieval_production_validation_missing", "multimodal retrieval must be production validated"),
        (len(retrieval_cases) >= args.min_media_cases,
         "retrieval_cases_too_low", "multimodal retrieval case count is below threshold"),
        (vector_cases >= args.min_vector_cases,
         "retrieval_vector_cases_too_low", "media vector retrieval cases are below threshold"),
        (derived_text_cases >= args.min_derived_text_cases,
         "retrieval_derived_text_cases_too_low", "derived text retrieval cases are below threshold"),
    )
    ops.record(
        "retrieval", retrieval_ok,
        backend=retrieval_backend,
        case_count=len(retrieval_cases),
        vector_cases=vector_cases,
        derived_text_cases=derived_text_cases,
    )

    media_jobs = ops.section("media_jobs", "media_jobs_missing")
    queue_backend = str(media_jobs.get("queue_backend") or media_jobs.get("backend") or "").strip().lower()
    complete_jobs = ops.count(
        media_jobs.get('complete_jobs'), "media jobs complete count", "media_jobs_complete_invalid",
    )
    dead_jobs = ops.count(media_jobs.get('dead_jobs'), "media jobs dead count", "media_jobs_dead_invalid")
    media_jobs_ok = ops.verify(
        (media_jobs.get("ok") is True, "media_jobs_not_ok", "media job evidence must be ok"),
        (queue_backend in {"postgres", "postgresql"},
         "media_jobs_backend_not_postgres", "media job queue backend must be postgres"),
        (media_jobs.get("fail_on_dead") is True,
         "media_jobs_fail_on_dead_missing", "media jobs must run with fail_on_dead=true"),
        (complete_jobs >= args.min_media_cases, "media_jobs_complete_too_low", "completed media jobs are below threshold"),
        (dead_jobs <= args.max_dead_jobs, "media_jobs_dead_present", "media job evidence contains dead jobs"),
        (MEDIA_EXTRACT_JOB in set(_nonblank_strings(media_jobs.get("processed_kinds"))),
         "media_extract_job_missing", f"media jobs must process {MEDIA_EXTRACT_JOB}"),
    )
    ops.record(
        "media_jobs", media_jobs_ok,
        queue_backend=queue_backend,
        complete_jobs=complete_jobs,
        dead_jobs=dead_jobs,
    )

    deployment = ops.section("deployment", "deployment_missing")
    deployment_flags = {
        "production_validated": deployment.get("production_validated") is True,
        "extraction_service_supervised": deployment.get("extraction_service_supervised") is True,
        "embedding_service_supervised": deployment.get("embedding_service_supervised") is True,
        "object_store_monitoring": deployment.get("object_store_monitoring") is True,
        "media_job_worker_supervised": deployment.get("media_job_worker_supervised") is True,
        "retrieval_probe_verified": deployment.get("retrieval_probe_verified") is True,
        "alert_route_configured": deployment.get("alert_route_configured") is True,
    }
    deployment_latency_ms = ops.count(
        deployment.get('latency_ms'), "deployment latency_ms", "deployment_latency_invalid",
        default=int(args.max_deployment_latency_ms) + 1,
    )
    execution_fingerprint = str(deployment.get("execution_fingerprint") or "").strip()
    deployment_asset_hash_count = ops.count(
        deployment.get('object_asset_hash_count'), "deployment object_asset_hash_count",
        "deployment_asset_hash_count_invalid", default=-1,
    )
    deployment_extraction_case_count = ops.count(
        deployment.get('extraction_case_count'), "deployment extraction_case_count",
        "deployment_extraction_case_count_invalid", default=-1,
    )
    deployment_embedding_hash_count = ops.count(
        deployment.get('embedding_hash_count'), "deployment embedding_hash_count",
        "deployment_embedding_hash_count_invalid", default=-1,
    )
    deployment_retrieval_case_count = ops.count(
        deployment.get('retrieval_case_count'), "deployment retrieval_case_count",
        "deployment_retrieval_case_count_invalid", default=-1,
    )
    deployment_media_job_complete_count = ops.count(
        deployment.get('media_job_complete_count'), "deployment media_job_complete_count",
        "deployment_media_job_complete_count_invalid", default=-1,
    )
    execution_fingerprint_present = "sha256:" in execution_fingerprint.lower()
    asset_hash_count_matches = deployment_asset_hash_count == object_hash_count
    extraction_case_count_matches = deployment_extraction_case_count == len(extraction_cases)
    embedding_hash_count_matches = deployment_embedding_hash_count == len(embedded_hashes)
    retrieval_case_count_matches = deployment_retrieval_case_count == len(retrieval_cases)
    media_job_count_matches = deployment_media_job_complete_count == complete_jobs
    missing_deployment_flags = [name for name, ok in deployment_flags.items() if not ok]
    deployment_ok = (
        not missing_deployment_flags
        and execution_fingerprint_present
        and deployment_latency_ms <= args.max_deployment_latency_ms
        and asset_hash_count_matches
        and extraction_case_count_matches
        and embedding_hash_count_matches
        and retrieval_case_count_matches
        and media_job_count_matches
    )
    for flag in missing_deployment_flags:
        ops.fail("deployment_control_missing", f"deployment control {flag} is required")
    if not execution_fingerprint_present:
        ops.fail("deployment_execution_fingerprint_missing", "deployment execution_fingerprint must be SHA-256")
    if deployment_latency_ms > args.max_deployment_latency_ms:
        ops.fail("deployment_latency_too_high", "deployment latency exceeds threshold")
    if not asset_hash_count_matches:
        ops.fail(
            "deployment_asset_hash_count_mismatch",
            "deployment object_asset_hash_count must match object store asset hashes",
        )
    if not extraction_case_count_matches:
        ops.fail(
            "deployment_extraction_case_count_mismatch",
            "deployment extraction_case_count must match extraction evidence",
        )
    if not embedding_hash_count_matches:
        ops.fail(
            "deployment_embedding_hash_count_mismatch",
            "deployment embedding_hash_count must match media embedding evidence",
        )
    if not retrieval_case_count_matches:
        ops.fail("deployment_retrieval_case_count_mismatch", "deployment retrieval_case_count must match retrieval evidence")
    if not media_job_count_matches:
        ops.fail("deployment_media_job_count_mismatch", "deployment media_job_complete_count must match media job evidence")
    ops.record(
        "deployment", deployment_ok,
        latency_ms=deployment_latency_ms,
        max_latency_ms=args.max_deployment_latency_ms,
        missing_controls=missing_deployment_flags,
        execution_fingerprint_present=execution_fingerprint_present,
        asset_hash_count_matches=asset_hash_count_matches,
        extraction_case_count_matches=extraction_case_count_matches,
        embedding_hash_count_matches=embedding_hash_count_matches,
        retrieval_case_count_matches=retrieval_case_count_matches,
        media_job_count_matches=media_job_count_matches,
    )

    redaction = ops.redaction(
        bundle.get("redaction"),
        _OPS_OMISSIONS["multimodal-ops-check"],
        _forbidden_raw_paths(bundle, keys=_MULTIMODAL_RAW_FIELDS),
        "bundle contains raw media, text, vectors, provider payloads, or credentials", missing="redaction flag {} must be true",
    )

    ops.emit(
        args.expected_fingerprint, "multimodal ops", redaction,
        bundle={
            "name": bundle.get("name"),
            "production_validated": validation_scope.get("production_validated") is True,
            "provider_check_count": len(provider_rows),
            "object_store_provider": object_store_provider,
            "extractor_provider": extractor_provider,
            "media_embedding_provider": embedding_provider,
            "extraction_case_count": len(extraction_cases),
            "retrieval_case_count": len(retrieval_cases),
            "media_job_complete_count": complete_jobs,
        },
        requirements={
            "production_validated": True,
            "target_environment": "production",
            "operator_asserted": True,
            "required_provider_checks": required_provider_checks,
            "required_modalities": required_modalities,
            **_report_options(args, "min_media_cases", "min_embedding_dimensions", "min_vector_cases",
                              "min_derived_text_cases", "max_dead_jobs", "max_deployment_latency_ms"),
        },
    )

cmd_profile_add = _tool_command(
    "profile_add", "kind", "statement", "confidence", "role", "source_trust_tier", tenant_id="tenant",
    user_id="user", source_evidence_cids="evidence_cid",
    scope=lambda args: parse_json_arg(args.scope, {}),
    exceptions=lambda args: parse_json_arg(args.exceptions, {}),
)

cmd_profile_context = _tool_command(
    "profile_context", tenant_id="tenant", user_id="user",
    scope=lambda args: parse_json_arg(args.scope, {}),
)

cmd_profile_get_relevant = _tool_command(
    "profile_get_relevant", tenant_id="tenant", user_id="user",
    context=lambda args: parse_json_arg(args.context, {}),
)

cmd_profile_record_explicit = _tool_command(
    "profile_record_explicit", "statement", "confidence", tenant_id="tenant", user_id="user",
    source_evidence_cids="evidence_cid",
    scope=lambda args: parse_json_arg(args.scope, {}),
)

cmd_profile_propose_inference = _tool_command(
    "profile_propose_inference", "statement", "confidence", tenant_id="tenant", user_id="user",
    source_evidence_cids="evidence_cid",
    context=lambda args: parse_json_arg(args.context, {}),
)

cmd_profile_correct = _tool_command(
    "profile_correct", "id", "statement", "confidence", "role", "source_trust_tier", tenant_id="tenant",
    user_id="user",
    context=lambda args: _json_object_arg(args.context, "--context"),
)

cmd_profile_retire = _tool_command(
    "profile_retire", "id", "role", "source_trust_tier", tenant_id="tenant", user_id="user",
)

cmd_profile_record_mistake = _tool_command(
    "profile_record_mistake", "pattern", "description", "suggestion", "occurred_at", "role",
    "source_trust_tier", tenant_id="tenant", user_id="user",
    scope=lambda args: parse_json_arg(args.scope, {}),
)

cmd_profile_retire_support_strategy = _tool_command(
    "profile_retire_support_strategy", "strategy_id", "role", "source_trust_tier", tenant_id="tenant",
    user_id="user",
)

cmd_graph_neighbors = _tool_command(
    "graph_neighbors", "branch", "k", _scope=_read_context_kwargs, tenant_id="tenant", seeds="seed",
)

cmd_graph_query = _tool_command(
    "graph_query", "branch", "hops", "k", _scope=_read_context_kwargs, tenant_id="tenant", seeds="seed",
)

cmd_graph_timeline = _tool_command(
    "graph_timeline", "entity", "branch", _scope=_read_context_kwargs, tenant_id="tenant",
)

cmd_graph_as_of = _tool_command(
    "graph_as_of", "subject", "predicate", "time", "branch", _scope=_read_context_kwargs, tenant_id="tenant",
)

cmd_prefetch = _tool_command(
    "prefetch", "branch", "role", "purpose", tenant_id="tenant", user_id="user",
    candidates=lambda args: parse_json_arg(args.candidates, []),
    capability_tags=lambda args: args.capability_tag or None,
)

cmd_trajectory_log = _tool_command(
    "trajectory_log", "task", "outcome", "reward", "memory_version", tenant_id="tenant", user_id="user",
    session_id="session",
    steps=lambda args: parse_json_arg(args.steps, []),
)

cmd_trajectory_record = _tool_command(
    "trajectory_record", "task", "outcome", "reward", "memory_version", tenant_id="tenant", user_id="user",
    session_id="session",
    steps=lambda args: parse_json_arg(args.steps, []),
)
cmd_trajectory_attribute = _tool_command("trajectory_attribute", "trajectory_id")
cmd_lesson_induce = _tool_command("lesson_induce", "trajectory_id")
cmd_procedure_induce = _tool_command("procedure_induce", "lesson_id")
cmd_lesson_propose = _tool_command("lesson_propose", "trajectory_id")
cmd_procedure_propose = _tool_command("procedure_propose", "lesson_id")

cmd_lesson_promote = _tool_command(
    "lesson_promote", "lesson_id", "role", "source_trust_tier",
    cases=lambda args: parse_json_arg(args.cases, []),
)
cmd_procedure_validate = _tool_command("procedure_validate", "procedure_id", "role", "source_trust_tier")
cmd_procedure_promote = _tool_command("procedure_promote", "procedure_id", "role", "source_trust_tier")

cmd_lesson_search = _tool_command(
    "lesson_search", "signature", "status", "role", tenant_id="tenant", user_id="user",
    limit=lambda args: getattr(args, "limit", 10),
)

cmd_procedure_search = _tool_command(
    "procedure_search", "query", "status", "role", tenant_id="tenant", user_id="user",
    limit=lambda args: getattr(args, "limit", 10),
)


def cmd_framework_import(args: argparse.Namespace) -> None:
    tools = load_tools(args)
    result = _invoke_tool(
        tools, "framework_import", args, path=args.path, model=args.model, name=args.name,
        tenant_id=args.tenant_id, user_id=args.user_id,
    )
    _emit_framework_job(tools, result, wait_for_completion=getattr(args, "wait", False),
                        store_hold=getattr(args, "store_hold", None))


def cmd_skill_make_burnskill(args: argparse.Namespace) -> None:
    tools = load_tools(args)
    result = _invoke_tool(
        tools, "skill_make_burnskill", args, skill_id=args.skill_id, model=args.model,
        tenant_id=args.tenant_id, user_id=args.user_id,
    )
    _emit_framework_job(tools, result, wait_for_completion=getattr(args, "wait", False),
                        store_hold=getattr(args, "store_hold", None))


def _emit_framework_job(
    tools: Any, result: dict[str, Any], *, wait_for_completion: bool, store_hold: Any = None
) -> None:
    """Keep the CLI's conversion worker alive when completion was requested."""
    from contextlib import nullcontext

    if not wait_for_completion or result.get("status") != "converting":
        emit(result)
        if wait_for_completion and result.get("status") != "ready":
            raise SystemExit(1)
        return
    if store_hold is not None:
        store_hold.close()  # a conversion takes minutes: lock the local store per poll, not for the whole wait
    progress = None
    while True:
        with getattr(getattr(tools, "engine", None), "store_operation", nullcontext)():
            status = tools.framework_status(result["skill_id"], revision=result["revision"])
        if status.get("progress") and status["progress"] != progress:
            progress = status["progress"]
            print(progress, file=sys.stderr, flush=True)
        if status.get("conversion") != "converting":
            emit(status)
            if status.get("conversion") != "completed":
                raise SystemExit(1)
            return
        time.sleep(1)
cmd_skill_ask = _tool_command("skill_ask", "skill_id", "question", "revision")
cmd_framework_status = _tool_command("framework_status", "skill_id", "revision")
cmd_skill_search = _tool_command("skill_search", "query", "available", "include_drafts", "limit")

cmd_skill_get = _tool_command(
    "skill_get", "skill_id", "revision", "section", "node_id", "attachment", "offset", "limit",
)

cmd_skill_set_state = _tool_command(
    "skill_set_state", "skill_id", "state", "revision", "approve_effects", "role", "source_trust_tier",
)
cmd_skill_forget = _tool_command("skill_forget", "skill_id")
cmd_skill_export = _tool_command("skill_export", "skill_id", "path", "revision")
cmd_skill_validate = _tool_command("skill_validate", "path")

cmd_skill_outcome = _tool_command(
    "skill_outcome", "skill_id", "revision", "evidence", "task", "role", "source_trust_tier",
    tenant_id="tenant", user_id="user",
    success=lambda args: args.success == "true",
)
cmd_procedure_rollback = _tool_command("procedure_rollback", "procedure_id", "role", "source_trust_tier")


def cmd_intention_schedule(args: argparse.Namespace) -> None:
    if not args.evidence_cid:
        raise SystemExit("intention-schedule requires at least one --evidence-cid")
    tools = load_tools(args)
    emit(
        _invoke_tool(tools, "schedule_intention", args,
            tenant_id=args.tenant,
            user_id=args.user,
            agent_id=args.agent,
            trigger_type=args.trigger_type,
            trigger_expression=parse_json_arg(args.trigger_expression, {}),
            action=parse_json_arg(args.action, {}),
            due_at=args.due_at,
            evidence_ids=args.evidence_cid,
            priority=args.priority,
            dependencies=args.dependency,
            reschedule_history=_json_array_arg(args.reschedule_history, "--reschedule-history"),
            idempotency_key=args.idempotency_key,
            recurrence_policy=(
                parse_json_arg(args.recurrence_policy, None)
                if args.recurrence_policy is not None
                else None
            ),
        )
    )

cmd_intention_cancel = _tool_command(
    "cancel_intention", "intention_id", "cancelled_by", "expected_revision", "idempotency_key",
    tenant_id="tenant",
)

cmd_intention_update = _tool_command(
    "update_intention", "intention_id", "due_at", "expected_revision", "idempotency_key", tenant_id="tenant",
    user_id="user", agent_id="agent",
    action=lambda args: parse_json_arg(args.action, None) if args.action is not None else None,
    recurrence_policy=lambda args: parse_json_arg(args.recurrence_policy, None) if args.recurrence_policy is not None else None,
)

cmd_intention_evaluate = _tool_command(
    "evaluate_intentions", "evaluated_at", tenant_id="tenant",
    trigger_context=lambda args: parse_json_arg(args.trigger_context, {}),
    operating_point=lambda args: parse_json_arg(args.operating_point, {}),
)
cmd_intention_list = _tool_command("list_intentions", "include_revision", tenant_id="tenant")

cmd_outcome_evaluate = _tool_command(
    "outcome_evaluate", "trajectory_id", "before_successes", "after_successes", "total_cases",
)
cmd_parametric_propose = _tool_command("parametric_propose", "role", "source_trust_tier", tenant_id="tenant")

cmd_parametric_evaluate = _tool_command(
    "parametric_evaluate", "artifact_uri", "role", "source_trust_tier", "protected_case_count",
    protected_regressions="protected_regression",
    gate_promoted=lambda args: not args.gate_failed,
)

cmd_parametric_rollback = _tool_command(
    "parametric_rollback", "artifact_uri", "reason", "role", "source_trust_tier", "protected_case_count",
)

cmd_branch = _tool_command(
    "branch", "name", "role", "source_trust_tier", "from_branch", "kind", tenant_id="tenant",
)
cmd_merge = _tool_command("merge", "from_branch", "role", "source_trust_tier", "into", tenant_id="tenant")
cmd_discard = _tool_command("discard", "branch", "role", "source_trust_tier", tenant_id="tenant")


def cmd_tools(args: argparse.Namespace) -> None:
    from mnemosyne.mcp_tools import TOOL_SPEC

    from mnemosyne.mcp_server import _to_mcp_tool_spec

    emit({"tools": [_to_mcp_tool_spec(item) for item in TOOL_SPEC]})


def cmd_eval(args: argparse.Namespace) -> None:
    from mnemosyne.eval import run_seed_suite

    if getattr(args, "suite", "seed") == "g0":
        repo_root = args.repo_root.resolve()
        repo_root_text = str(repo_root)
        if repo_root_text not in sys.path:
            sys.path.insert(0, repo_root_text)
        from eval.g0.runner import build_report, write_report

        report = build_report(
            repo_root,
            baseline_name=args.baseline_name,
            pinned_commit=args.pinned_commit,
            controller_telemetry_path=args.controller_telemetry,
        )
        paths = write_report(report, repo_root / args.out_dir, write_baseline=args.write_baseline)
        if args.print_json:
            print(json.dumps(report, indent=2, sort_keys=True))
            return
        print(f"G0 report: {paths['json']}")
        print(f"G0 markdown: {paths['markdown']}")
        if "baseline" in paths:
            print(f"G0 baseline: {paths['baseline']}")
        print(
            f"G0 coverage: {report['coverage']['measured']}/{report['coverage']['total']} "
            f"measured; gate_ready={report['coverage']['gate_ready']}"
        )
        return

    outcomes = run_seed_suite()
    emit({"passed": all(item.passed for item in outcomes), "outcomes": [asdict(item) for item in outcomes]})


def cmd_queue_snapshot(args: argparse.Namespace) -> None:
    runtime_state = load_runtime_state(args)
    queue = load_queue(args, runtime_state)
    emit({"queue": queue.snapshot(), "jobs": [job.to_dict() for job in queue.jobs.values()]})


def cmd_gate_case_add(args: argparse.Namespace) -> None:
    from mnemosyne.gate import RegressionCase

    runtime_state = load_runtime_state(args)
    cases = {case.id: case for case in runtime_state.load_gate_cases()}
    case = RegressionCase(
        id=args.id or gate_case_id(args.signature, args.query, args.expected_substring),
        signature=args.signature,
        query=args.query,
        expected_substring=args.expected_substring,
        tier=args.tier,
        protected=args.protected,
        origin=args.origin,
        mode=args.mode,
    )
    existing = cases.get(case.id)
    if existing is not None and existing.protected and existing.to_dict() != case.to_dict():
        finding = {
            "code": "protected_case_ratchet_violation",
            "message": "protected regression cases cannot be weakened or overwritten by gate-case-add",
            "existing": existing.to_dict(),
            "attempted": case.to_dict(),
        }
        emit({"ok": False, "case": existing.to_dict(), "finding": finding})
        raise SystemExit(1)
    cases[case.id] = case
    ordered = sorted(cases.values(), key=lambda item: item.id)
    runtime_state.save_gate_cases(ordered)
    emit({"ok": True, "case": case.to_dict(), "cases": [item.to_dict() for item in ordered]})


def cmd_gate_case_list(args: argparse.Namespace) -> None:
    runtime_state = load_runtime_state(args)
    emit({"cases": [case.to_dict() for case in runtime_state.load_gate_cases()]})


def gate_suite_fingerprint(cases: list[RegressionCase]) -> str:

    canonical = [
        case.to_dict()
        for case in sorted(
            cases,
            key=lambda item: (item.id, item.signature, item.query, item.expected_substring),
        )
    ]
    return sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def cmd_gate_suite_check(args: argparse.Namespace) -> None:
    from mnemosyne.parametric import protected_suite_report

    runtime_state = load_runtime_state(args)
    cases = runtime_state.load_gate_cases()
    suite = protected_suite_report(cases)
    fingerprint = gate_suite_fingerprint(cases)
    failures: list[str] = []
    required_tiers = sorted(set(args.require_tier or []))
    missing_required_tiers = [tier for tier in required_tiers if suite["tier_counts"].get(tier, 0) == 0]
    if suite["case_count"] < args.min_cases:
        failures.append(f"case count {suite['case_count']} is below required minimum {args.min_cases}")
    if suite["protected_case_count"] < args.min_protected:
        failures.append(f"protected case count {suite['protected_case_count']} is below required minimum {args.min_protected}")
    for tier in missing_required_tiers:
        failures.append(f"required tier {tier} has no cases")
    if args.expected_fingerprint and fingerprint != args.expected_fingerprint:
        failures.append("protected suite fingerprint mismatch")
    report = {
        "ok": not failures,
        "suite": {
            **suite,
            "fingerprint": fingerprint,
            "missing_required_tiers": missing_required_tiers,
        },
        "requirements": {
            "min_cases": args.min_cases,
            "min_protected": args.min_protected,
            "required_tiers": required_tiers,
            "expected_fingerprint_present": bool(args.expected_fingerprint),
        },
        "failures": failures,
    }
    if args.include_cases:
        report["suite"]["cases"] = [case.to_dict() for case in cases]
    emit(report)
    if failures:
        raise SystemExit(1)


def cmd_queue_enqueue(args: argparse.Namespace) -> None:
    runtime_state = load_runtime_state(args)
    queue = load_queue(args, runtime_state)
    job = queue.enqueue(args.kind, parse_json_arg(args.payload, {}), max_attempts=args.max_attempts)
    if runtime_state and queue_uses_runtime_state(args):
        runtime_state.save_queue(queue)
    emit({"queue": queue.snapshot(), "job": job.to_dict()})


def projection_recompute_payload(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "tenant_id": args.tenant,
        "user_id": args.user,
        "branch": args.branch,
        "changed_evidence_cids": list(args.cid),
        "enqueue_consolidation": not bool(args.no_enqueue_consolidation),
    }


def cmd_projection_recompute_enqueue(args: argparse.Namespace) -> None:
    from mnemosyne.jobs import PROJECTION_RECOMPUTE_JOB

    runtime_state = load_runtime_state(args)
    queue = load_queue(args, runtime_state)
    job = queue.enqueue(PROJECTION_RECOMPUTE_JOB, projection_recompute_payload(args), max_attempts=args.max_attempts)
    if runtime_state and queue_uses_runtime_state(args):
        runtime_state.save_queue(queue)
    emit({"queue": queue.snapshot(), "job": job.to_dict()})


def cmd_projection_recompute_once(args: argparse.Namespace) -> None:
    from mnemosyne.jobs import PROJECTION_RECOMPUTE_JOB

    runtime_state, queue, tools, metrics, worker = _runtime_worker_components(args)
    queued = queue.enqueue(PROJECTION_RECOMPUTE_JOB, projection_recompute_payload(args), max_attempts=args.max_attempts)
    job = worker.run_once(PROJECTION_RECOMPUTE_JOB)
    _persist_worker_state(args, runtime_state, queue, tools)
    job_dict = job.to_dict() if job else None
    ok = bool(job_dict is not None and job_dict.get("status") == "complete")
    emit(
        {
            "ok": ok,
            "queue": queue.snapshot(),
            "enqueued_job": queued.to_dict(),
            "job": job_dict,
            "metrics": metrics.snapshot().to_dict(),
        }
    )
    if not ok:
        raise SystemExit(1)


def _runtime_worker_components(
    args: argparse.Namespace,
    metrics: MetricsRegistry | None = None,
) -> tuple[RuntimeState | PostgresRuntimeState | None, InProcessQueue | PostgresQueue, MemoryTools, MetricsRegistry, QueueWorker]:
    from mnemosyne.jobs import RuntimeJobHandlers
    from mnemosyne.observability import MetricsRegistry
    from mnemosyne.queue import QueueWorker

    runtime_state = load_runtime_state(args)
    queue = load_queue(args, runtime_state)
    tools = load_tools(args, ingestion_queue=queue, runtime_state=runtime_state)
    metrics = MetricsRegistry() if metrics is None else metrics
    handlers = RuntimeJobHandlers(
        tools.engine,
        queue,
        metrics=metrics,
        object_store=load_object_store(args),
        media_extractor=load_media_extractor(args),
        learning=tools.learning,
        user_model=tools.user_model,
        gate_cases=runtime_state.load_gate_cases() if runtime_state else [],
        entity_resolver=load_entity_resolver(args),
        candidate_extractor=load_candidate_extractor(args),
        summarizer=load_consolidation_summarizer(args),
        lesson_distiller=load_lesson_distiller(args),
        procedure_inducer=load_procedure_inducer(args),
        max_media_bytes=max_ingest_bytes(args),
    )
    worker = QueueWorker(queue, handlers.handlers(), metrics=metrics)
    return runtime_state, queue, tools, metrics, worker


def _persist_worker_state(
    args: argparse.Namespace,
    runtime_state: RuntimeState | PostgresRuntimeState | None,
    queue: InProcessQueue | PostgresQueue,
    tools: MemoryTools,
) -> None:

    if runtime_state and queue_uses_runtime_state(args):
        runtime_state.save_queue(queue)
        runtime_state.save_learning(tools.learning)
        runtime_state.save_user_model(tools.user_model)
    elif runtime_state:
        runtime_state.save_learning(tools.learning)
        runtime_state.save_user_model(tools.user_model)
    # A long-running worker builds its next cycle on the profile other processes have saved meanwhile.
    tools._refresh_user_model()


def cmd_consolidate_once(args: argparse.Namespace) -> None:
    from mnemosyne.consolidation import CONSOLIDATE_EVIDENCE_JOB

    runtime_state, queue, tools, metrics, worker = _runtime_worker_components(args)
    job = worker.run_once(CONSOLIDATE_EVIDENCE_JOB)
    _persist_worker_state(args, runtime_state, queue, tools)
    emit({"queue": queue.snapshot(), "job": job.to_dict() if job else None, "metrics": metrics.snapshot().to_dict()})


def cmd_queue_drain(args: argparse.Namespace) -> None:
    runtime_state, queue, tools, metrics, worker = _runtime_worker_components(args)
    jobs = worker.drain(limit=args.limit, kind=args.kind)
    _persist_worker_state(args, runtime_state, queue, tools)
    emit({"queue": queue.snapshot(), "jobs": [job.to_dict() for job in jobs], "metrics": metrics.snapshot().to_dict()})


def cmd_worker_run(args: argparse.Namespace) -> None:
    if args.limit < 1:
        raise SystemExit("--limit must be at least 1.")
    if args.max_cycles < 1:
        raise SystemExit("--max-cycles must be at least 1.")
    if args.idle_exit_after < 0:
        raise SystemExit("--idle-exit-after must be zero or greater.")
    if args.poll_interval < 0:
        raise SystemExit("--poll-interval must be zero or greater.")

    with _local_store_lock(args):
        runtime_state, queue, tools, metrics, worker = _runtime_worker_components(args)
        stamps = _local_store_stamps(args)
    cycles: list[dict[str, Any]] = []
    processed_jobs: list[dict[str, Any]] = []
    idle_cycles = 0
    stopped_reason = "max_cycles"
    started = time.monotonic()

    for cycle_number in range(1, args.max_cycles + 1):
        cycle_jobs = []
        cycle_started = time.monotonic()
        # Each cycle is one locked read-modify-write; it starts from what other processes saved meanwhile.
        with _local_store_lock(args):
            if _local_store_stamps(args) != stamps:
                tools.engine.close()
                runtime_state, queue, tools, _, worker = _runtime_worker_components(args, metrics)
            for _ in range(args.limit):
                job = worker.run_once(args.kind)
                if job is None:
                    break
                cycle_jobs.append(job)
                processed_jobs.append(job.to_dict())
            _persist_worker_state(args, runtime_state, queue, tools)
            stamps = _local_store_stamps(args)

        if cycle_jobs:
            idle_cycles = 0
        else:
            idle_cycles += 1
        cycles.append(
            {
                "cycle": cycle_number,
                "processed": len(cycle_jobs),
                "idle": not cycle_jobs,
                "duration_ms": round((time.monotonic() - cycle_started) * 1000, 3),
                "queue": queue.snapshot(),
                "jobs": [job.to_dict() for job in cycle_jobs],
            }
        )
        if not cycle_jobs and args.idle_exit_after and idle_cycles >= args.idle_exit_after:
            stopped_reason = "idle_exit"
            break
        if args.poll_interval and cycle_number < args.max_cycles:
            time.sleep(args.poll_interval)

    final_queue = queue.snapshot()
    ok = not (args.fail_on_dead and int(final_queue.get("dead", 0)) > 0)
    report = {
        "ok": ok,
        "worker": {
            "backend": args.queue_backend,
            "tenant": runtime_state_tenant(args),
            "kind": args.kind,
            "limit": args.limit,
            "max_cycles": args.max_cycles,
            "idle_exit_after": args.idle_exit_after,
            "poll_interval": args.poll_interval,
            "fail_on_dead": bool(args.fail_on_dead),
        },
        "summary": {
            "cycles": len(cycles),
            "processed": len(processed_jobs),
            "idle_cycles": idle_cycles,
            "stopped_reason": stopped_reason,
            "duration_ms": round((time.monotonic() - started) * 1000, 3),
        },
        "queue": final_queue,
        "cycles": cycles,
        "jobs": processed_jobs,
        "metrics": metrics.snapshot().to_dict(),
    }
    emit(report)
    if not ok:
        raise SystemExit(1)


def _ops_report_audit_provider(args: argparse.Namespace) -> "tuple[str, Any] | None":
    """Resolve the ops-report audit hash-chain HMAC provider.

    Returns ``None`` when audit-retention evidence was not requested (no
    ``--audit-hmac-command`` and no local secret), keeping ops-report's default
    behaviour untouched. A Vault-transit command adapter yields the production
    ``vault-hmac`` provider; a local secret is explicitly non-production and can
    never satisfy the release-audit gate."""
    from mnemosyne.audit_chain import (
        LOCAL_HMAC_PROVIDER,
        VAULT_HMAC_PROVIDER,
        AuditChainError,
        command_hmac_provider,
        local_hmac_provider,
    )

    command = getattr(args, "audit_hmac_command", None)
    secret_file = getattr(args, "audit_local_hmac_secret_file", None)
    if not command and not secret_file:
        return None
    try:
        if command:
            return VAULT_HMAC_PROVIDER, command_hmac_provider(
                command, timeout=float(getattr(args, "audit_hmac_timeout", 30.0))
            )
        secret = Path(secret_file).expanduser().read_text(encoding="utf-8").strip()
        return LOCAL_HMAC_PROVIDER, local_hmac_provider(secret)
    except (OSError, AuditChainError) as exc:
        raise SystemExit(f"ops-report audit HMAC provider denied: {exc}") from exc


def _ops_report_retain_sink(retention_dir: str, tenant_id: str) -> "Any":
    """Persist the verified chain document to a durable retention directory and
    confirm a byte-exact round-trip on read-back, so ``hash_chain.retained`` only
    reports true when the verified document genuinely landed in durable storage
    (a mounted volume in production)."""

    def retain(document: dict[str, Any]) -> dict[str, Any]:
        import hashlib

        target_dir = Path(retention_dir).expanduser()
        target_dir.mkdir(parents=True, exist_ok=True)
        head = str(document.get("head_link_sha256") or "")[:16]
        path = target_dir / f"audit-chain-{tenant_id}-{head}.json"
        serialized = json.dumps(document, indent=2, sort_keys=True) + "\n"
        path.write_text(serialized, encoding="utf-8", newline="\n")
        raw = path.read_bytes()
        try:
            reloaded = json.loads(raw)
        except json.JSONDecodeError as exc:
            return {"retained": False, "error": f"retained chain document unreadable: {exc}"}
        if reloaded != document:
            return {"retained": False, "error": "retained chain document did not round-trip"}
        return {
            "retained": True,
            "path": str(path),
            "sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
        }

    return retain


def _probe_pgaudit_evidence(args: argparse.Namespace) -> dict[str, Any]:
    """Probe the live database for pgaudit enablement and retained output.

    ``enabled`` requires the extension installed, preloaded via
    ``shared_preload_libraries``, and ``pgaudit.log`` configured with audit
    classes. ``retained`` additionally requires the logging collector on with a
    finite log rotation window (durable, rotated audit output). All reads use
    ``pg_settings``/``pg_extension`` and need no elevated privilege."""
    from mnemosyne.audit_retention import pgaudit_evidence

    dsn = getattr(args, "audit_pgaudit_dsn", None) or os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        return pgaudit_evidence(enabled=False, retained=False, error="no postgres dsn for pgaudit probe")
    try:
        import psycopg  # type: ignore[import-not-found]
    except ImportError:
        return pgaudit_evidence(enabled=False, retained=False, error="psycopg unavailable for pgaudit probe")

    setting_names = (
        "shared_preload_libraries",
        "pgaudit.log",
        "logging_collector",
        "log_destination",
        "log_directory",
        "log_rotation_age",
    )
    settings: dict[str, Any] = {}
    try:
        # autocommit so an unknown-GUC lookup can never abort a transaction; a
        # single pg_settings scan returns only registered settings (no per-GUC
        # error path), keeping the probe robust across pgaudit load states.
        with psycopg.connect(dsn, connect_timeout=10, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT name, setting FROM pg_settings WHERE name = ANY(%s)", (list(setting_names),))
            settings = {row[0]: row[1] for row in cur.fetchall()}
            cur.execute("SELECT count(*) FROM pg_extension WHERE extname = 'pgaudit'")
            installed = bool((cur.fetchone() or [0])[0])
    except Exception as exc:  # noqa: BLE001 - connection/permission failures stay honest
        return pgaudit_evidence(enabled=False, retained=False, error=f"pgaudit probe failed: {exc}")

    preloaded = "pgaudit" in (settings.get("shared_preload_libraries") or "")
    log_classes = (settings.get("pgaudit.log") or "").strip()
    enabled = bool(installed and preloaded and log_classes)
    collector_on = str(settings.get("logging_collector") or "").lower() in ("on", "true", "1", "yes")
    rotation = str(settings.get("log_rotation_age") or "").strip()
    rotation_ok = bool(rotation) and rotation not in ("0", "0min", "0s")
    retained = bool(enabled and collector_on and rotation_ok)
    return pgaudit_evidence(
        enabled=enabled,
        retained=retained,
        installed=installed,
        shared_preload_libraries=settings.get("shared_preload_libraries"),
        log=log_classes or None,
        logging_collector=settings.get("logging_collector"),
        log_rotation_age=rotation or None,
    )


def _probe_worm_copy_evidence(args: argparse.Namespace, document: "dict[str, Any] | None") -> dict[str, Any]:
    """Archive the verified chain document to an external object-lock (WORM)
    store via an adapter command that reads the document on stdin and prints
    retention evidence JSON. ``enabled``/``external``/``retained`` come straight
    from the adapter's proven object-lock read-back; nothing is inferred."""
    from mnemosyne.audit_retention import worm_copy_evidence

    command = getattr(args, "audit_worm_command", None)
    if not command:
        return worm_copy_evidence(enabled=False, external=False, retained=False, error="no worm adapter command")
    if document is None:
        return worm_copy_evidence(enabled=False, external=False, retained=False, error="no verified chain document")
    try:
        completed = subprocess.run(
            split_command(command),
            input=json.dumps(document).encode("utf-8"),
            capture_output=True,
            timeout=float(getattr(args, "audit_worm_timeout", 120.0)),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return worm_copy_evidence(enabled=False, external=False, retained=False, error=f"worm adapter failed: {exc}")
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()[:200]
        return worm_copy_evidence(
            enabled=False, external=False, retained=False,
            error=f"worm adapter exited {completed.returncode}: {detail}",
        )
    try:
        result = json.loads(completed.stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        return worm_copy_evidence(enabled=False, external=False, retained=False, error=f"worm adapter output invalid: {exc}")
    if not isinstance(result, dict):
        return worm_copy_evidence(enabled=False, external=False, retained=False, error="worm adapter output was not an object")
    return worm_copy_evidence(
        enabled=result.get("enabled") is True,
        external=result.get("external") is True,
        retained=result.get("retained") is True,
        bucket=result.get("bucket"),
        key=result.get("key"),
        mode=result.get("mode"),
        retain_until=result.get("retain_until"),
        version_id=result.get("version_id"),
        object_sha256=result.get("object_sha256"),
    )


def _ops_report_audit_evidence(
    args: argparse.Namespace, engine: "Any", tenant_id: str
) -> "dict[str, Any] | None":
    """Assemble the ops-report ``audit`` section (hash_chain + pgaudit +
    worm_copy) when audit-retention evidence was requested; otherwise ``None``."""
    from mnemosyne.audit_retention import audit_section, hash_chain_evidence

    provider = _ops_report_audit_provider(args)
    if provider is None:
        return None
    provider_name, hmac_provider = provider
    entries = _audit_chain_entries(engine, tenant_id)
    retention_dir = getattr(args, "audit_retention_dir", None)
    retain = _ops_report_retain_sink(retention_dir, tenant_id) if retention_dir else None
    hash_chain, document = hash_chain_evidence(
        entries,
        tenant_id=tenant_id,
        provider_name=provider_name,
        hmac_provider=hmac_provider,
        retain=retain,
    )
    pgaudit = _probe_pgaudit_evidence(args)
    worm_copy = _probe_worm_copy_evidence(args, document)
    return audit_section(hash_chain, pgaudit, worm_copy)


def cmd_ops_report(args: argparse.Namespace) -> None:
    from mnemosyne.observability import build_ops_report, render_ops_dashboard
    from mnemosyne.queue import InProcessQueue

    runtime_state = load_runtime_state(args)
    queue = runtime_state.load_queue() if runtime_state else InProcessQueue()
    tools = load_tools(args, ingestion_queue=queue, runtime_state=runtime_state)
    report = build_ops_report(
        engine=tools.engine,
        tenant_id=args.tenant,
        queue_snapshot=queue.snapshot(),
        learning=tools.learning,
        metrics=tools.metrics.snapshot(),
        proxy_score=args.proxy_score,
        true_score=args.true_score,
        min_diversity=args.min_diversity,
        max_proxy_gap=args.max_proxy_gap,
        max_open_contradictions=args.max_open_contradictions,
        require_clean_vector_hygiene=args.require_clean_vector_hygiene,
    )
    audit_evidence = _ops_report_audit_evidence(args, tools.engine, args.tenant)
    audit_ok = True
    if audit_evidence is not None:
        from mnemosyne.audit_retention import audit_evidence_complete

        report["audit"] = audit_evidence
        audit_ok = audit_evidence_complete(audit_evidence)
    payload = {"ok": bool(report["tripwires"]["passed"]) and audit_ok, **report}
    dashboard_html = render_ops_dashboard(report)
    dashboard_path: Path | None = None
    if args.dashboard_html:
        dashboard_path = Path(args.dashboard_html).expanduser()
        dashboard_path.parent.mkdir(parents=True, exist_ok=True)
        dashboard_path.write_text(dashboard_html, encoding="utf-8", newline="\n")
    dashboard_package: dict[str, Any] | None = None
    if args.dashboard_package_dir:
        package_dir = Path(args.dashboard_package_dir).expanduser()
        package_dir.mkdir(parents=True, exist_ok=True)
        package_dashboard = package_dir / "ops-dashboard.html"
        package_snapshot = package_dir / "ops-report.json"
        package_manifest = package_dir / "manifest.json"
        package_dashboard.write_text(dashboard_html, encoding="utf-8", newline="\n")
        package_snapshot.write_text(json.dumps({"ok": payload["ok"], "report": report}, indent=2, sort_keys=True), encoding="utf-8", newline="\n")
        manifest = {
            "kind": "mnemosyne.ops_dashboard_package",
            "version": 1,
            "created_at": datetime.now(UTC).isoformat(),
            "tenant_id": report["tenant_id"],
            "ok": payload["ok"],
            "files": {
                "dashboard_html": package_dashboard.name,
                "snapshot_json": package_snapshot.name,
            },
            "counts": report["counts"],
            "tripwires": report["tripwires"],
        }
        package_manifest.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8", newline="\n")
        dashboard_package = {
            "dir": str(package_dir),
            "dashboard_path": str(package_dashboard),
            "snapshot_path": str(package_snapshot),
            "manifest_path": str(package_manifest),
        }
        if dashboard_path is None:
            dashboard_path = package_dashboard
    if dashboard_path or dashboard_package:
        result: dict[str, Any] = {"ok": payload["ok"], "report": report}
        if dashboard_path:
            result["dashboard_path"] = str(dashboard_path)
        if dashboard_package:
            result["dashboard_package"] = dashboard_package
        emit(result)
        return
    emit(payload)


def cmd_ops_metrics_push(args: argparse.Namespace) -> None:
    """Render the ops report as Prometheus metrics and push to the store.

    Runs once with ``--interval 0`` (capture/verification), or loops forever as
    the supervised ``metrics-pusher`` production role. Every push rebuilds the
    report from live engine/runtime state so the exported timestamp, gate, and
    tripwire series reflect the deployment now rather than a stale snapshot.
    """

    import time as _time

    from mnemosyne.observability import build_ops_report, render_ops_dashboard
    from mnemosyne.ops_metrics import ops_report_to_prometheus, push_ops_metrics

    if not args.metrics_url:
        raise SystemExit("ops-metrics-push requires --metrics-url or MNEMOSYNE_OPS_METRICS_URL")
    if args.interval < 0:
        raise SystemExit("ops-metrics-push interval must be zero or greater")

    def push_once() -> dict[str, Any]:
        with _local_store_lock(args):  # one locked read of the store per push, released before the network call
            runtime_state = load_runtime_state(args)
            # load_queue(args, ...) honors --queue-backend/--queue-tenant so the
            # durable Postgres queue is snapshotted, not the serialized in-process
            # payload from runtime state (which is always empty on this profile).
            queue = load_queue(args, runtime_state)
            tools = load_tools(args, ingestion_queue=queue, runtime_state=runtime_state)
            report = build_ops_report(
                engine=tools.engine,
                tenant_id=args.tenant,
                queue_snapshot=queue.snapshot(),
                learning=tools.learning,
                metrics=tools.metrics.snapshot(),
                proxy_score=None,
                true_score=None,
                min_diversity=args.min_diversity,
                max_proxy_gap=args.max_proxy_gap,
                max_open_contradictions=args.max_open_contradictions,
            )
        exposition = ops_report_to_prometheus(
            report, tenant_id=args.tenant, now_seconds=_time.time()
        )
        status = push_ops_metrics(args.metrics_url, exposition, timeout=args.timeout)
        result = {
            "ok": 200 <= status < 300,
            "status": status,
            "tripwires_passed": report["tripwires"]["passed"] is True,
            "series": exposition.count("\n"),
        }
        if args.dashboard_html_out:
            # Refresh the hosted ops dashboard artifact atomically each cycle
            # so the Caddy-served copy is never observed half-written.
            out = Path(args.dashboard_html_out).expanduser()
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_name(out.name + ".tmp")
            tmp.write_text(render_ops_dashboard(report), encoding="utf-8", newline="\n")
            tmp.replace(out)
            result["dashboard_html_out"] = str(out)
        return result

    if args.interval == 0:
        result = push_once()
        emit(result)
        if not result["ok"]:
            raise SystemExit(1)
        return
    while True:  # supervised production loop (metrics-pusher role)
        try:
            result = push_once()
            if not result["ok"]:
                print(f"ops-metrics-push non-2xx status {result['status']}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - keep the supervised loop alive
            print(f"ops-metrics-push failed: {exc}", file=sys.stderr)
        _time.sleep(args.interval)


def _ops_dashboard_fingerprint(report: Mapping[str, Any]) -> str:
    payload = {
        "mode": report.get("mode"),
        "source": report.get("source"),
        "checks": report.get("checks"),
        "findings": report.get("findings"),
    }
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _read_dashboard_json(path: Path, *, label: str) -> Mapping[str, Any]:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} json denied: {exc}") from exc
    if not isinstance(loaded, Mapping):
        raise ValueError(f"{label} must be a JSON object")
    return loaded


def _dashboard_html_check(html: str) -> dict[str, Any]:
    return {
        "marker_present": "Mnemosyne Ops Dashboard" in html,
        "doctype_present": "<!doctype html" in html.lower(),
        "bytes": len(html.encode("utf-8")),
    }


_OPS_DASHBOARD_REQUIRED_REPORT_SECTIONS: Mapping[str, tuple[str, ...]] = {
    "counts": (
        "evidence",
        "assertions",
        "active_assertions",
        "contested_assertions",
        "contradictions",
        "preferences",
        "relations",
        "deletions",
        "audit_events",
    ),
    "queue": (),
    "metrics": ("counters", "gauges", "samples"),
    "learning": ("lessons", "procedures", "lesson_diversity"),
    "tripwires": (
        "passed",
        "min_diversity",
        "lesson_diversity",
        "max_proxy_gap",
        "proxy_true_gap",
        "max_open_contradictions",
        "open_contradictions",
        "gate_promotions",
        "gate_rollbacks",
    ),
}


def _ops_dashboard_metric_taxonomy_check(snapshot_report: object) -> dict[str, Any]:
    missing: list[str] = []
    sections: dict[str, dict[str, Any]] = {}
    if not isinstance(snapshot_report, Mapping):
        return {
            "name": "metric_taxonomy",
            "ok": False,
            "missing": ["report"],
            "sections": sections,
        }
    for section, required_keys in _OPS_DASHBOARD_REQUIRED_REPORT_SECTIONS.items():
        section_value = snapshot_report.get(section)
        if not isinstance(section_value, Mapping):
            missing.append(section)
            sections[section] = {"present": False, "missing": list(required_keys)}
            continue
        section_missing = [key for key in required_keys if key not in section_value]
        missing.extend(f"{section}.{key}" for key in section_missing)
        sections[section] = {"present": True, "missing": section_missing}
    return {
        "name": "metric_taxonomy",
        "ok": not missing,
        "missing": missing,
        "sections": sections,
    }


def _validate_ops_dashboard_package(package_dir: Path, *, expected_tenant: str | None) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    checks: list[dict[str, Any]] = []
    findings: list[dict[str, str]] = []
    manifest_path = package_dir / "manifest.json"
    snapshot_path = package_dir / "ops-report.json"
    dashboard_path = package_dir / "ops-dashboard.html"
    try:
        manifest = _read_dashboard_json(manifest_path, label="dashboard manifest")
    except ValueError as exc:
        manifest = {}
        findings.append(_ops_finding("manifest_invalid", str(exc)))
    try:
        snapshot = _read_dashboard_json(snapshot_path, label="dashboard snapshot")
    except ValueError as exc:
        snapshot = {}
        findings.append(_ops_finding("snapshot_invalid", str(exc)))
    try:
        html = dashboard_path.read_text(encoding="utf-8")
    except OSError as exc:
        html = ""
        findings.append(_ops_finding("dashboard_html_missing", f"dashboard html denied: {exc}"))

    manifest_files = manifest.get("files") if isinstance(manifest, Mapping) else None
    tripwires = manifest.get("tripwires") if isinstance(manifest, Mapping) else None
    snapshot_report = snapshot.get("report") if isinstance(snapshot, Mapping) else None
    html_check = _dashboard_html_check(html)
    metric_taxonomy_check = _ops_dashboard_metric_taxonomy_check(snapshot_report)
    manifest_ok = (
        manifest.get("kind") == "mnemosyne.ops_dashboard_package"
        and manifest.get("version") == 1
        and isinstance(manifest_files, Mapping)
        and manifest_files.get("dashboard_html") == dashboard_path.name
        and manifest_files.get("snapshot_json") == snapshot_path.name
    )
    snapshot_ok = snapshot.get("ok") is True and isinstance(snapshot_report, Mapping)
    tripwire_ok = isinstance(tripwires, Mapping) and tripwires.get("passed") is True
    dashboard_html_ok = html_check["marker_present"] and html_check["doctype_present"]
    tenant_ok = expected_tenant is None or manifest.get("tenant_id") == expected_tenant
    checks.extend(
        [
            {
                "name": "manifest",
                "ok": manifest_ok,
                "kind": manifest.get("kind"),
                "version": manifest.get("version"),
                "tenant_id": manifest.get("tenant_id"),
            },
            {"name": "snapshot", "ok": snapshot_ok, "snapshot_ok": snapshot.get("ok") is True},
            metric_taxonomy_check,
            {"name": "tripwires", "ok": tripwire_ok, "passed": bool(tripwires.get("passed")) if isinstance(tripwires, Mapping) else False},
            {"name": "dashboard_html", "ok": dashboard_html_ok, **html_check},
            {"name": "tenant", "ok": tenant_ok, "expected_tenant": expected_tenant, "tenant_id": manifest.get("tenant_id")},
        ]
    )
    if not manifest_ok:
        findings.append(_ops_finding("manifest_shape_invalid", "dashboard package manifest shape is invalid"))
    if not snapshot_ok:
        findings.append(_ops_finding("snapshot_not_ok", "dashboard package snapshot is not ok"))
    if not metric_taxonomy_check["ok"]:
        missing = metric_taxonomy_check.get("missing", [])
        missing_preview = ", ".join(missing[:8])
        if len(missing) > 8:
            missing_preview = f"{missing_preview}, +{len(missing) - 8} more"
        findings.append(
            _ops_finding(
                "metric_taxonomy_incomplete",
                f"dashboard package snapshot metric taxonomy is incomplete: {missing_preview or 'report'}",
            )
        )
    if not tripwire_ok:
        findings.append(_ops_finding("tripwires_not_passed", "dashboard package tripwires are not passing"))
    if not dashboard_html_ok:
        findings.append(_ops_finding("dashboard_marker_missing", "dashboard html marker is missing"))
    if not tenant_ok:
        findings.append(_ops_finding("tenant_mismatch", "dashboard package tenant does not match expectation"))
    return checks, findings


def _fetch_dashboard_url(
    url: str,
    *,
    allow_insecure_localhost: bool,
    timeout: float,
    max_bytes: int,
) -> tuple[bytes, dict[str, Any]]:
    from mnemosyne.network_safety import safe_urlopen

    validated_url = _validate_hosted_fetch_url(
        url,
        allow_insecure_localhost=allow_insecure_localhost,
    )
    req = urlrequest.Request(url, headers={"User-Agent": "mnemosyne-ops-dashboard-check/1"})
    with safe_urlopen(req, validated=validated_url, timeout=timeout) as response:
        body = response.read(max_bytes + 1)
        if len(body) > max_bytes:
            raise ValueError(f"dashboard response exceeded {max_bytes} bytes")
        return body, {
            "url": _display_url(url),
            "status": getattr(response, "status", None),
            "content_type": response.headers.get("Content-Type", ""),
            "bytes": len(body),
        }


def _load_ops_dashboard_ops_bundle(args: argparse.Namespace) -> Mapping[str, Any] | None:
    if bool(args.ops_bundle) and bool(args.ops_bundle_json):
        raise SystemExit("ops-dashboard-check accepts at most one of --ops-bundle or --ops-bundle-json")
    if not args.ops_bundle and not args.ops_bundle_json:
        return None
    try:
        loaded = (
            json.loads(Path(args.ops_bundle).expanduser().read_text(encoding="utf-8"))
            if args.ops_bundle
            else json.loads(args.ops_bundle_json)
        )
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"ops dashboard operations bundle is not valid JSON: {exc}") from exc
    if not isinstance(loaded, Mapping):
        raise SystemExit("ops dashboard operations bundle must be a JSON object")
    return loaded


def _validate_ops_dashboard_operations(
    bundle: Mapping[str, Any],
    *,
    max_refresh_age_seconds: float,
    max_refresh_interval_seconds: float,
    allow_non_production: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], dict[str, bool]]:
    findings: list[dict[str, str]] = []
    checks: list[dict[str, Any]] = []

    validation = bundle.get("validation_scope") if isinstance(bundle.get("validation_scope"), Mapping) else {}
    validation_ok = (
        allow_non_production
        or (
            validation.get("production_validated") is True
            and validation.get("target_environment") == "production"
            and validation.get("operator_asserted") is True
            and bool(validation.get("run_id"))
        )
    )
    if not allow_non_production:
        if validation.get("production_validated") is not True:
            findings.append(_ops_finding("dashboard_production_validation_missing", "dashboard operations evidence must be production validated"))
        if validation.get("target_environment") != "production":
            findings.append(_ops_finding("dashboard_production_target_missing", "dashboard operations target must be production"))
        if validation.get("operator_asserted") is not True:
            findings.append(_ops_finding("dashboard_operator_attestation_missing", "dashboard operations requires operator attestation"))
        if not validation.get("run_id"):
            findings.append(_ops_finding("dashboard_run_id_missing", "dashboard operations validation_scope.run_id is required"))
    checks.append(
        {
            "name": "dashboard_operations_scope",
            "ok": validation_ok,
            "production_validated": validation.get("production_validated") is True,
            "target_environment": validation.get("target_environment"),
        }
    )

    refresh = bundle.get("refresh") if isinstance(bundle.get("refresh"), Mapping) else {}
    refresh_age = _ops_metric(
        float, findings, refresh.get('last_refresh_age_seconds'), "refresh.last_refresh_age_seconds",
        "dashboard_refresh_age_invalid", default=max_refresh_age_seconds + 1.0, required=True,
    )
    refresh_interval = _ops_metric(
        float, findings, refresh.get('interval_seconds'), "refresh.interval_seconds",
        "dashboard_refresh_interval_invalid", default=max_refresh_interval_seconds + 1.0, required=True,
    )
    refresh_ok = (
        refresh.get("ok") is True
        and refresh.get("job_supervised") is True
        and refresh.get("source_snapshot_fingerprint_present") is True
        and refresh_age <= max_refresh_age_seconds
        and refresh_interval <= max_refresh_interval_seconds
    )
    if refresh.get("ok") is not True:
        findings.append(_ops_finding("dashboard_refresh_not_ok", "dashboard refresh evidence must be ok"))
    if refresh.get("job_supervised") is not True:
        findings.append(_ops_finding("dashboard_refresh_not_supervised", "dashboard refresh job must be supervised"))
    if refresh.get("source_snapshot_fingerprint_present") is not True:
        findings.append(_ops_finding("dashboard_snapshot_fingerprint_missing", "dashboard source snapshot fingerprint is required"))
    if refresh_age > max_refresh_age_seconds:
        findings.append(_ops_finding("dashboard_refresh_stale", "dashboard last refresh age exceeds threshold"))
    if refresh_interval > max_refresh_interval_seconds:
        findings.append(_ops_finding("dashboard_refresh_interval_too_high", "dashboard refresh interval exceeds threshold"))
    checks.append(
        {
            "name": "dashboard_refresh",
            "ok": refresh_ok,
            "last_refresh_age_seconds": refresh_age,
            "interval_seconds": refresh_interval,
            "job_supervised": refresh.get("job_supervised") is True,
        }
    )

    access = bundle.get("access_control") if isinstance(bundle.get("access_control"), Mapping) else {}
    access_flags = {
        "auth_required": access.get("auth_required") is True,
        "tenant_binding": access.get("tenant_binding") is True,
        "admin_only_mutation": access.get("admin_only_mutation") is True,
        "public_snapshot_disabled": access.get("public_snapshot_disabled") is True,
    }
    missing_access = [name for name, ok in access_flags.items() if not ok]
    if access.get("ok") is not True:
        findings.append(_ops_finding("dashboard_access_not_ok", "dashboard access-control evidence must be ok"))
    for flag in missing_access:
        findings.append(_ops_finding("dashboard_access_control_missing", f"access_control.{flag} is not proven"))
    checks.append({"name": "dashboard_access_control", "ok": access.get("ok") is True and not missing_access, **access_flags})

    alerts = bundle.get("alerts") if isinstance(bundle.get("alerts"), Mapping) else {}
    alert_flags = {
        "tripwire_alerts": alerts.get("tripwire_alerts") is True,
        "freshness_alerts": alerts.get("freshness_alerts") is True,
        "delivery_verified": alerts.get("delivery_verified") is True,
        "oncall_route_present": alerts.get("oncall_route_present") is True,
    }
    missing_alerts = [name for name, ok in alert_flags.items() if not ok]
    if alerts.get("ok") is not True:
        findings.append(_ops_finding("dashboard_alerts_not_ok", "dashboard alert evidence must be ok"))
    for flag in missing_alerts:
        findings.append(_ops_finding("dashboard_alert_missing", f"alerts.{flag} is not proven"))
    checks.append({"name": "dashboard_alerts", "ok": alerts.get("ok") is True and not missing_alerts, **alert_flags})

    redaction = bundle.get("redaction") if isinstance(bundle.get("redaction"), Mapping) else {}
    redaction_flags = {
        "raw_html_omitted": redaction.get("raw_html_omitted") is True,
        "raw_snapshot_omitted": redaction.get("raw_snapshot_omitted") is True,
        "raw_tokens_omitted": redaction.get("raw_tokens_omitted") is True,
        "raw_user_data_omitted": redaction.get("raw_user_data_omitted") is True,
    }
    missing_redaction = [name for name, ok in redaction_flags.items() if not ok]
    forbidden_raw_paths = _forbidden_raw_paths(bundle, fragments=_OPS_DASHBOARD_RAW_FRAGMENTS)
    for flag in missing_redaction:
        findings.append(_ops_finding("dashboard_redaction_missing", f"redaction.{flag} is not proven"))
    if forbidden_raw_paths:
        findings.append(_ops_finding("dashboard_raw_field_present", "dashboard operations bundle contains raw HTML/snapshot/token/user fields"))
    checks.append(
        {
            "name": "dashboard_operations_redaction",
            "ok": not missing_redaction and not forbidden_raw_paths,
            **redaction_flags,
            "forbidden_raw_paths": forbidden_raw_paths,
        }
    )
    return checks, findings, redaction_flags


def cmd_ops_dashboard_check(args: argparse.Namespace) -> None:
    if bool(args.dashboard_package_dir) == bool(args.dashboard_url):
        raise SystemExit("ops-dashboard-check requires exactly one of --dashboard-package-dir or --dashboard-url")
    findings: list[dict[str, str]] = []
    checks: list[dict[str, Any]] = []
    mode = "package" if args.dashboard_package_dir else "hosted_url"
    source: dict[str, Any] = {"mode": mode}
    if args.dashboard_package_dir:
        package_dir = Path(args.dashboard_package_dir).expanduser()
        source["package_dir"] = str(package_dir)
        package_checks, package_findings = _validate_ops_dashboard_package(
            package_dir,
            expected_tenant=args.expected_tenant,
        )
        checks.extend(package_checks)
        findings.extend(package_findings)
    else:
        try:
            html_bytes, dashboard_meta = _fetch_dashboard_url(
                args.dashboard_url,
                allow_insecure_localhost=args.allow_insecure_localhost,
                timeout=args.timeout,
                max_bytes=args.max_bytes,
            )
            html = html_bytes.decode("utf-8", errors="replace")
            html_check = _dashboard_html_check(html)
            dashboard_ok = (
                dashboard_meta.get("status") == 200
                and html_check["marker_present"]
                and html_check["doctype_present"]
            )
            checks.append({"name": "hosted_dashboard", "ok": dashboard_ok, **dashboard_meta, **html_check})
            if not dashboard_ok:
                findings.append(_ops_finding("hosted_dashboard_invalid", "hosted dashboard check failed"))
            source["dashboard_url"] = dashboard_meta["url"]
        except (OSError, ValueError, urlerror.URLError) as exc:
            checks.append({"name": "hosted_dashboard", "ok": False, "url": _display_url(args.dashboard_url)})
            findings.append(_ops_finding("hosted_dashboard_fetch_failed", f"hosted dashboard denied: {exc}"))
        for label, url in (("manifest", args.manifest_url), ("snapshot", args.snapshot_url)):
            if not url:
                continue
            try:
                body, meta = _fetch_dashboard_url(
                    url,
                    allow_insecure_localhost=args.allow_insecure_localhost,
                    timeout=args.timeout,
                    max_bytes=args.max_bytes,
                )
                loaded = json.loads(body.decode("utf-8"))
                ok = isinstance(loaded, Mapping)
                if label == "manifest":
                    ok = ok and loaded.get("kind") == "mnemosyne.ops_dashboard_package" and loaded.get("ok") is True
                if label == "snapshot":
                    ok = ok and loaded.get("ok") is True and isinstance(loaded.get("report"), Mapping)
                checks.append({"name": f"hosted_{label}", "ok": ok, **meta})
                if not ok:
                    findings.append(_ops_finding(f"hosted_{label}_invalid", f"hosted {label} check failed"))
            except (OSError, ValueError, json.JSONDecodeError, urlerror.URLError) as exc:
                checks.append({"name": f"hosted_{label}", "ok": False, "url": _display_url(url)})
                findings.append(_ops_finding(f"hosted_{label}_fetch_failed", f"hosted {label} denied: {exc}"))

    operations_bundle = _load_ops_dashboard_ops_bundle(args)
    operations_redaction: dict[str, bool] = {}
    if operations_bundle is not None:
        operations_checks, operations_findings, operations_redaction = _validate_ops_dashboard_operations(
            operations_bundle,
            max_refresh_age_seconds=args.max_refresh_age_seconds,
            max_refresh_interval_seconds=args.max_refresh_interval_seconds,
            allow_non_production=args.allow_non_production,
        )
        checks.extend(operations_checks)
        findings.extend(operations_findings)

    report: dict[str, Any] = {
        "ok": not findings,
        "mode": mode,
        "source": source,
        "redaction": {
            "raw_dashboard_html_omitted": True,
            "raw_manifest_json_omitted": True,
            "raw_snapshot_json_omitted": True,
            **operations_redaction,
        },
        "checks": checks,
        "findings": findings,
    }
    report["fingerprint"] = _ops_dashboard_fingerprint(report)
    report["expected_fingerprint_present"] = bool(args.expected_fingerprint)
    if args.expected_fingerprint and args.expected_fingerprint.strip().lower() != report["fingerprint"]:
        report["ok"] = False
        report["findings"].append(_ops_finding("fingerprint_mismatch", "ops dashboard fingerprint mismatch"))
    emit(report)
    if not report["ok"]:
        raise SystemExit(1)


def _display_url(url: str) -> str:
    parsed = urlsplit(url)
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _join_endpoint(base_url: str | None, path: str) -> str | None:
    if not base_url:
        return None
    return urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))


def _maybe_model_dump(value: Any) -> Any:
    if isinstance(value, Mapping):
        return value
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return model_dump(by_alias=True)
    return value


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _mcp_tool_contract(tool_entries: list[Any], read_only_tool: str) -> dict[str, Any]:
    tool = next((item for item in tool_entries if _field(item, "name") == read_only_tool), None)
    if tool is None:
        return {
            "ok": False,
            "tool_name": read_only_tool,
            "tool_present": False,
            "schema_present": False,
            "error": f"tools/list did not include {read_only_tool}",
        }
    schema = _maybe_model_dump(_field(tool, "inputSchema") or _field(tool, "input_schema"))
    properties = schema.get("properties") if isinstance(schema, Mapping) else None
    required = schema.get("required") if isinstance(schema, Mapping) else None
    schema_ok = (
        isinstance(schema, Mapping)
        and schema.get("type") == "object"
        and isinstance(properties, Mapping)
        and isinstance(required, list)
    )
    return {
        "ok": schema_ok,
        "tool_name": read_only_tool,
        "tool_present": True,
        "schema_present": isinstance(schema, Mapping),
        "input_schema_type": schema.get("type") if isinstance(schema, Mapping) else None,
        "property_count": len(properties) if isinstance(properties, Mapping) else 0,
        "required": [str(item) for item in required] if isinstance(required, list) else [],
        **({} if schema_ok else {"error": f"{read_only_tool} tool schema is invalid"}),
    }


def _mcp_tool_call_contract(result: Any) -> dict[str, Any]:
    result = _maybe_model_dump(result)
    content = _field(result, "content", [])
    structured = _field(result, "structuredContent", _field(result, "structured_content"))
    is_error = _field(result, "isError", _field(result, "is_error"))
    content_ok = isinstance(content, list) and bool(content)
    structured_ok = isinstance(structured, Mapping)
    ok = is_error is False and content_ok and structured_ok
    return {
        "ok": ok,
        "is_error": is_error,
        "content_item_count": len(content) if isinstance(content, list) else 0,
        "structured_content_present": structured_ok,
        **({} if ok else {"error": "tools/call did not return structured non-error content"}),
    }


def _bounded_json_body(response: Any, *, max_bytes: int = 1_048_576) -> dict[str, Any]:
    raw = response.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("HTTP response body exceeded 1048576 bytes")
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"HTTP response was not valid JSON: {exc}") from exc
    if not isinstance(decoded, dict):
        raise ValueError("HTTP response JSON must be an object")
    return decoded


def _build_client_mtls_context(cert_path: str, key_path: str) -> "ssl.SSLContext":
    """Build a client SSL context that presents an mTLS client certificate.

    ``ssl.create_default_context()`` seeds server-verification roots from the
    process default paths (``SSL_CERT_FILE`` in the operator/soak container is
    the step-ca root), so the returned context still verifies the Caddy ACME
    server leaf while additionally presenting the operator client certificate.
    The cert file is the step-ca leaf bundled with the intermediate, so the
    full chain is offered to Caddy's ``require_and_verify`` trust pool (root).
    """

    context = ssl.create_default_context()
    context.load_cert_chain(certfile=cert_path, keyfile=key_path)
    return context


def _http_json_probe(
    *,
    url: str,
    method: str,
    headers: Mapping[str, str],
    timeout_seconds: float,
    payload: dict[str, Any] | None = None,
    ssl_context: "ssl.SSLContext | None" = None,
) -> dict[str, Any]:
    from mnemosyne.network_safety import safe_urlopen, validate_fetch_url

    encoded_payload = None
    request_headers = {"Accept": "application/json", **dict(headers)}
    if payload is not None:
        encoded_payload = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    started = time.monotonic()
    try:
        validated_url = validate_fetch_url(
            url,
            allow_insecure_localhost=True,
            allow_internal_hosts=_hosted_check_allowed_internal_hosts(),
            purpose="hosted probe URL",
        )
        request = urlrequest.Request(url, data=encoded_payload, headers=request_headers, method=method)
        with safe_urlopen(request, validated=validated_url, timeout=timeout_seconds, context=ssl_context) as response:
            body = _bounded_json_body(response)
            return {
                "ok": 200 <= int(response.status) < 300,
                "status": int(response.status),
                "latency_ms": round((time.monotonic() - started) * 1000, 3),
                "json": body,
            }
    except urlerror.HTTPError as exc:
        latency_ms = round((time.monotonic() - started) * 1000, 3)
        try:
            body = _bounded_json_body(exc)
        except ValueError as body_exc:
            body = {"ok": False, "error": str(body_exc)}
        return {
            "ok": False,
            "status": int(exc.code),
            "latency_ms": latency_ms,
            "json": body,
            "error": body.get("error") or f"HTTP {exc.code}",
        }
    except (TimeoutError, urlerror.URLError, ValueError) as exc:
        return {
            "ok": False,
            "status": None,
            "latency_ms": round((time.monotonic() - started) * 1000, 3),
            "error": str(exc),
        }


def _json_rpc_probe(
    *,
    rpc_url: str,
    headers: Mapping[str, str],
    timeout_seconds: float,
    request_id: str,
    method: str,
    params: dict[str, Any] | None = None,
    ssl_context: "ssl.SSLContext | None" = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        payload["params"] = params
    probe = _http_json_probe(
        url=rpc_url,
        method="POST",
        headers=headers,
        timeout_seconds=timeout_seconds,
        payload=payload,
        ssl_context=ssl_context,
    )
    response = probe.get("json")
    if not probe.get("ok"):
        return {
            "ok": False,
            "status": probe.get("status"),
            "latency_ms": probe.get("latency_ms"),
            "error": probe.get("error") or "HTTP request failed",
        }
    if not isinstance(response, dict):
        return {
            "ok": False,
            "status": probe.get("status"),
            "latency_ms": probe.get("latency_ms"),
            "error": "JSON-RPC response must be an object",
        }
    if response.get("error") is not None:
        error_payload = response.get("error")
        message = error_payload.get("message") if isinstance(error_payload, dict) else "JSON-RPC error"
        return {
            "ok": False,
            "status": probe.get("status"),
            "latency_ms": probe.get("latency_ms"),
            "error": message,
        }
    return {
        "ok": True,
        "status": probe.get("status"),
        "latency_ms": probe.get("latency_ms"),
        "result": response.get("result"),
    }


def _display_sse_data(value: str, *, max_chars: int = 200) -> str:
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or parsed.path.startswith("/"):
        value = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    return value[:max_chars]


def _format_sse_event(event: dict[str, Any]) -> dict[str, Any]:
    data = str(event.get("data") or "")
    event_name = event.get("event") or "message"
    formatted = {
        "event": event_name,
        "data_present": bool(data),
        "data_bytes": len(data.encode("utf-8")),
    }
    if data and event_name == "endpoint":
        formatted["data_preview"] = _display_sse_data(data)
    if event.get("id"):
        formatted["id_present"] = True
    if event.get("retry"):
        formatted["retry"] = event["retry"]
    return formatted


def _flush_sse_event(
    events: list[dict[str, Any]],
    *,
    event_name: str | None,
    data_lines: list[str],
    event_id: str | None,
    retry: str | None,
) -> None:
    if event_name is None and not data_lines and event_id is None and retry is None:
        return
    events.append(
        {
            "event": event_name or "message",
            "data": "\n".join(data_lines),
            "id": event_id,
            "retry": retry,
        }
    )


def _sse_probe(
    *,
    url: str,
    headers: Mapping[str, str],
    timeout_seconds: float,
    max_bytes: int,
    max_events: int,
    expected_event: str | None,
) -> dict[str, Any]:
    from mnemosyne.network_safety import safe_urlopen, validate_fetch_url

    request_headers = {"Accept": "text/event-stream", "Cache-Control": "no-cache", **dict(headers)}
    started = time.monotonic()
    try:
        validated_url = validate_fetch_url(
            url,
            allow_insecure_localhost=True,
            allow_internal_hosts=_hosted_check_allowed_internal_hosts(),
            purpose="hosted SSE URL",
        )
        request = urlrequest.Request(url, headers=request_headers, method="GET")
        with safe_urlopen(request, validated=validated_url, timeout=timeout_seconds) as response:
            status = int(response.status)
            content_type = str(response.headers.get("Content-Type") or "")
            events: list[dict[str, Any]] = []
            event_name: str | None = None
            event_id: str | None = None
            retry: str | None = None
            data_lines: list[str] = []
            bytes_read = 0
            while bytes_read <= max_bytes and len(events) < max_events:
                raw_line = response.readline(max_bytes - bytes_read + 1)
                if not raw_line:
                    break
                bytes_read += len(raw_line)
                if bytes_read > max_bytes:
                    break
                line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                if line == "":
                    _flush_sse_event(
                        events,
                        event_name=event_name,
                        data_lines=data_lines,
                        event_id=event_id,
                        retry=retry,
                    )
                    matched_expected = expected_event and any(event.get("event") == expected_event for event in events)
                    event_name = None
                    event_id = None
                    retry = None
                    data_lines = []
                    if matched_expected and len(events) >= max_events:
                        break
                    continue
                if line.startswith(":"):
                    continue
                field, separator, value = line.partition(":")
                if separator and value.startswith(" "):
                    value = value[1:]
                if field == "event":
                    event_name = value
                elif field == "data":
                    data_lines.append(value)
                elif field == "id":
                    event_id = value
                elif field == "retry":
                    retry = value
            _flush_sse_event(
                events,
                event_name=event_name,
                data_lines=data_lines,
                event_id=event_id,
                retry=retry,
            )
            contains_expected_event = (
                True if expected_event is None else any(event.get("event") == expected_event for event in events)
            )
            endpoint_event = next((event for event in events if event.get("event") == "endpoint"), None)
            content_type_ok = "text/event-stream" in content_type.lower()
            return {
                "ok": 200 <= status < 300 and content_type_ok and bool(events) and contains_expected_event,
                "status": status,
                "latency_ms": round((time.monotonic() - started) * 1000, 3),
                "content_type": content_type,
                "content_type_ok": content_type_ok,
                "bytes_read": bytes_read,
                "events": [_format_sse_event(event) for event in events],
                "event_count": len(events),
                "contains_expected_event": contains_expected_event,
                "endpoint_data_present": bool(endpoint_event and endpoint_event.get("data")),
                "truncated": bytes_read > max_bytes,
            }
    except urlerror.HTTPError as exc:
        return {
            "ok": False,
            "status": int(exc.code),
            "latency_ms": round((time.monotonic() - started) * 1000, 3),
            "error": f"HTTP {exc.code}",
        }
    except (TimeoutError, urlerror.URLError, ValueError) as exc:
        return {
            "ok": False,
            "status": None,
            "latency_ms": round((time.monotonic() - started) * 1000, 3),
            "error": str(exc),
        }


def cmd_mcp_sse_soak(args: argparse.Namespace) -> None:
    sse_url = args.mcp_sse_url or _join_endpoint(args.mcp_sse_base_url, "/sse")
    if not sse_url:
        raise SystemExit("mcp-sse-soak requires --base-url or --sse-url.")
    if args.iterations < 1:
        raise SystemExit("--iterations must be at least 1.")
    if args.timeout <= 0:
        raise SystemExit("--timeout must be greater than 0.")
    if args.max_bytes < 1:
        raise SystemExit("--max-bytes must be positive.")
    if args.min_events < 1:
        raise SystemExit("--min-events must be at least 1.")
    expected_event = args.expected_event or None

    headers: dict[str, str] = {}
    if args.auth_token:
        headers["Authorization"] = f"Bearer {args.auth_token}"
    if args.mcp_session_token:
        headers["X-Mnemosyne-Session-Token"] = args.mcp_session_token

    ok = True
    failure_count = 0
    probes: list[dict[str, Any]] = []
    latencies: list[float] = []
    for index in range(1, args.iterations + 1):
        probe = _sse_probe(
            url=sse_url,
            headers=headers,
            timeout_seconds=args.timeout,
            max_bytes=args.max_bytes,
            max_events=max(args.min_events, 1),
            expected_event=expected_event,
        )
        probe_ok = bool(probe.get("ok"))
        if probe.get("event_count", 0) < args.min_events:
            probe_ok = False
            probe["min_events_mismatch"] = {
                "expected": args.min_events,
                "actual": probe.get("event_count", 0),
            }
        if args.require_endpoint_data and not probe.get("endpoint_data_present"):
            probe_ok = False
            probe["endpoint_data_mismatch"] = {"expected": True, "actual": probe.get("endpoint_data_present")}
        if not probe_ok:
            ok = False
            failure_count += 1
        latencies.append(float(probe.get("latency_ms") or 0))
        probes.append({"iteration": index, "ok": probe_ok, **probe})

    sorted_latencies = sorted(latencies)
    p95_index = min(len(sorted_latencies) - 1, int(max(0, round(len(sorted_latencies) * 0.95) - 1)))
    report = {
        "ok": ok,
        "target": {
            "sse_url": _display_url(sse_url),
            "auth_token_configured": bool(args.auth_token),
            "session_token_configured": bool(args.mcp_session_token),
        },
        "config": {
            "iterations": args.iterations,
            "timeout_seconds": args.timeout,
            "min_events": args.min_events,
            "max_bytes": args.max_bytes,
            "expected_event": expected_event,
            "require_endpoint_data": bool(args.require_endpoint_data),
        },
        "iterations": probes,
        "summary": {
            "iterations": args.iterations,
            "requests": args.iterations,
            "failures": failure_count,
            "avg_latency_ms": round(sum(latencies) / len(latencies), 3),
            "p95_latency_ms": sorted_latencies[p95_index],
            "max_latency_ms": max(latencies),
        },
    }
    emit(report)
    if not ok:
        raise SystemExit(1)


def cmd_mcp_http_soak(args: argparse.Namespace) -> None:
    rpc_url = args.mcp_http_rpc_url or _join_endpoint(args.mcp_http_base_url, "/mcp")
    health_url = args.mcp_http_health_url or _join_endpoint(args.mcp_http_base_url, "/healthz")
    if not rpc_url or not health_url:
        raise SystemExit("mcp-http-soak requires --base-url or both --rpc-url and --health-url.")
    if args.iterations < 1:
        raise SystemExit("--iterations must be at least 1.")
    if args.timeout <= 0:
        raise SystemExit("--timeout must be greater than 0.")
    tool_arguments = parse_json_arg(args.tool_arguments, {})
    if not isinstance(tool_arguments, dict):
        raise SystemExit("--tool-arguments must be a JSON object.")

    headers: dict[str, str] = {}
    if args.auth_token:
        headers["Authorization"] = f"Bearer {args.auth_token}"
    if args.mcp_session_token:
        headers["X-Mnemosyne-Session-Token"] = args.mcp_session_token

    client_cert = getattr(args, "client_cert", None)
    client_key = getattr(args, "client_key", None)
    if bool(client_cert) != bool(client_key):
        raise SystemExit("mcp-http-soak requires both --client-cert and --client-key for mTLS, or neither.")
    ssl_context = _build_client_mtls_context(client_cert, client_key) if client_cert else None
    client_cert_presented = ssl_context is not None

    ok = True
    health_probe = _http_json_probe(
        url=health_url, method="GET", headers=headers, timeout_seconds=args.timeout, ssl_context=ssl_context
    )
    health_payload = health_probe.get("json") if isinstance(health_probe.get("json"), dict) else {}
    # When the soak presents a client certificate and the mTLS handshake with
    # the ingress completes (health probe ok), client-cert enforcement is
    # proven end-to-end: Caddy's require_and_verify would have rejected the
    # handshake otherwise. Fall back to the server's self-reported flag when no
    # client cert is presented.
    if client_cert_presented and bool(health_probe.get("ok")):
        tls_client_cert_required: Any = True
    else:
        tls_client_cert_required = health_payload.get("tls_client_cert_required")
    health = {
        "ok": bool(health_probe.get("ok") and health_payload.get("ok") is True),
        "status": health_probe.get("status"),
        "latency_ms": health_probe.get("latency_ms"),
        "transport": health_payload.get("transport"),
        "protocolVersion": health_payload.get("protocolVersion"),
        "backend": health_payload.get("backend"),
        "stateless": health_payload.get("stateless"),
        "auth_token_required": health_payload.get("auth_token_required"),
        "session_required": health_payload.get("session_required"),
        "tls_enabled": health_payload.get("tls_enabled"),
        "tls_client_cert_required": tls_client_cert_required,
        "client_cert_presented": client_cert_presented,
    }
    if health_probe.get("error"):
        health["error"] = health_probe["error"]
    if not health["ok"]:
        ok = False
        health.setdefault("error", "health check failed")
    if args.expected_transport and health.get("transport") != args.expected_transport:
        ok = False
        health["transport_mismatch"] = {
            "expected": args.expected_transport,
            "actual": health.get("transport"),
        }
    if args.require_stateless and health.get("stateless") is not True:
        ok = False
        health["stateless_mismatch"] = {"expected": True, "actual": health.get("stateless")}

    protocol_version = str(health.get("protocolVersion") or "2024-11-05")
    iterations: list[dict[str, Any]] = []
    request_latencies: list[float] = [float(health_probe.get("latency_ms") or 0)]
    failure_count = 0 if ok else 1

    for index in range(1, args.iterations + 1):
        started = time.monotonic()
        initialize = _json_rpc_probe(
            rpc_url=rpc_url,
            headers=headers,
            timeout_seconds=args.timeout,
            request_id=f"soak-{index}-initialize",
            method="initialize",
            params={
                "protocolVersion": protocol_version,
                "capabilities": {},
                "clientInfo": {"name": "mnemosyne-http-soak", "version": "1"},
            },
            ssl_context=ssl_context,
        )
        tools_list = _json_rpc_probe(
            rpc_url=rpc_url,
            headers=headers,
            timeout_seconds=args.timeout,
            request_id=f"soak-{index}-tools",
            method="tools/list",
            ssl_context=ssl_context,
        )
        tool_call = _json_rpc_probe(
            rpc_url=rpc_url,
            headers=headers,
            timeout_seconds=args.timeout,
            request_id=f"soak-{index}-read-only",
            method="tools/call",
            params={"name": args.read_only_tool, "arguments": tool_arguments},
            ssl_context=ssl_context,
        )

        tool_entries = []
        if isinstance(tools_list.get("result"), dict) and isinstance(tools_list["result"].get("tools"), list):
            tool_entries = tools_list["result"]["tools"]
        tool_contract = _mcp_tool_contract(tool_entries, args.read_only_tool)
        contains_read_only_tool = tool_contract["tool_present"]
        if not tools_list.get("ok") or not tool_contract["ok"]:
            tools_list["ok"] = False
            tools_list.setdefault("error", tool_contract.get("error", f"tools/list did not include {args.read_only_tool}"))
        tool_result = tool_call.get("result")
        tool_call_contract = _mcp_tool_call_contract(tool_result)
        if not tool_call_contract["ok"]:
            tool_call["ok"] = False
            tool_call.setdefault("error", tool_call_contract.get("error", "read-only tool call failed"))

        operation_ok = bool(initialize.get("ok") and tools_list.get("ok") and tool_call.get("ok"))
        if not operation_ok:
            ok = False
            failure_count += 1
        for probe in (initialize, tools_list, tool_call):
            request_latencies.append(float(probe.get("latency_ms") or 0))
        iterations.append(
            {
                "iteration": index,
                "ok": operation_ok,
                "duration_ms": round((time.monotonic() - started) * 1000, 3),
                "initialize": {
                    "ok": initialize.get("ok"),
                    "status": initialize.get("status"),
                    "latency_ms": initialize.get("latency_ms"),
                    **({"error": initialize["error"]} if initialize.get("error") else {}),
                },
                "tools_list": {
                    "ok": tools_list.get("ok"),
                    "status": tools_list.get("status"),
                    "latency_ms": tools_list.get("latency_ms"),
                    "tool_count": len(tool_entries),
                    "contains_read_only_tool": contains_read_only_tool,
                    "tool_contract": tool_contract,
                    **({"error": tools_list["error"]} if tools_list.get("error") else {}),
                },
                "read_only_tool_call": {
                    "ok": tool_call.get("ok"),
                    "status": tool_call.get("status"),
                    "latency_ms": tool_call.get("latency_ms"),
                    "tool_call_contract": tool_call_contract,
                    **({"error": tool_call["error"]} if tool_call.get("error") else {}),
                },
            }
        )

    sorted_latencies = sorted(request_latencies)
    p95_index = min(len(sorted_latencies) - 1, int(max(0, round(len(sorted_latencies) * 0.95) - 1)))
    report = {
        "ok": ok,
        "target": {
            "health_url": _display_url(health_url),
            "rpc_url": _display_url(rpc_url),
            "auth_token_configured": bool(args.auth_token),
            "session_token_configured": bool(args.mcp_session_token),
            "client_certificate_presented": client_cert_presented,
        },
        "config": {
            "iterations": args.iterations,
            "timeout_seconds": args.timeout,
            "read_only_tool": args.read_only_tool,
            "tool_arguments_configured": bool(tool_arguments),
            "expected_transport": args.expected_transport,
            "require_stateless": bool(args.require_stateless),
        },
        "health": health,
        "iterations": iterations,
        "summary": {
            "iterations": args.iterations,
            "requests": 1 + args.iterations * 3,
            "failures": failure_count,
            "avg_latency_ms": round(sum(request_latencies) / len(request_latencies), 3),
            "p95_latency_ms": sorted_latencies[p95_index],
            "max_latency_ms": max(request_latencies),
        },
    }
    emit(report)
    if not ok:
        raise SystemExit(1)


async def _streamable_http_iteration(
    *,
    streamable_url: str,
    headers: Mapping[str, str],
    timeout_seconds: float,
    read_only_tool: str,
    tool_arguments: dict[str, Any],
    client_cert: tuple[str, str] | None = None,
) -> dict[str, Any]:
    try:
        import httpx2 as httpx  # the MCP SDK 2.x client's own HTTP library
        from mcp.client.session import ClientSession
        from mcp.client.streamable_http import streamable_http_client
    except ImportError as exc:  # pragma: no cover - optional dependency failure is reported structurally.
        return {"ok": False, "error": f"official MCP SDK StreamableHTTP client is unavailable: {exc}"}

    started = time.monotonic()
    try:
        timeout = httpx.Timeout(timeout_seconds)
        # httpx forwards ``cert=(cert, key)`` into the TLS handshake so the SDK
        # StreamableHTTP client presents the operator mTLS client certificate to
        # the require_and_verify ingress; without it the flag is additive/no-op.
        client_kwargs: dict[str, Any] = {"headers": dict(headers), "timeout": timeout}
        if client_cert is not None:
            client_kwargs["cert"] = client_cert
        async with httpx.AsyncClient(**client_kwargs) as client:
            async with streamable_http_client(
                streamable_url,
                http_client=client,
                terminate_on_close=False,
            ) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    initialized = await session.initialize()
                    tools = await session.list_tools()
                    tool_entries = list(getattr(tools, "tools", []) or [])
                    tool_contract = _mcp_tool_contract(tool_entries, read_only_tool)
                    contains_read_only_tool = tool_contract["tool_present"]
                    call_arguments = dict(tool_arguments)
                    if headers.get("Authorization") and "auth_token" not in call_arguments:
                        call_arguments["auth_token"] = headers["Authorization"].removeprefix("Bearer ").strip()
                    # The stateless SDK tool-call authorizes from the arguments,
                    # not the HTTP session header, so a --require-session server
                    # needs the signed session token forwarded here too (mirrors
                    # the bearer injection above).
                    session_header = headers.get("X-Mnemosyne-Session-Token")
                    if session_header and "session_token" not in call_arguments:
                        call_arguments["session_token"] = session_header
                    tool_call = await session.call_tool(read_only_tool, call_arguments)
                    tool_call_contract = _mcp_tool_call_contract(tool_call)
                    operation_ok = bool(tool_contract["ok"] and tool_call_contract["ok"])
                    return {
                        "ok": operation_ok,
                        "duration_ms": round((time.monotonic() - started) * 1000, 3),
                        "initialize": {
                            "ok": initialized is not None,
                            "protocolVersion": getattr(initialized, "protocol_version", None),
                        },
                        "tools_list": {
                            "ok": tool_contract["ok"],
                            "tool_count": len(tool_entries),
                            "contains_read_only_tool": contains_read_only_tool,
                            "tool_contract": tool_contract,
                        },
                        "read_only_tool_call": {
                            "ok": tool_call_contract["ok"],
                            "tool_call_contract": tool_call_contract,
                        },
                        **({} if operation_ok else {"error": "streamable HTTP SDK operation failed"}),
                    }
    except Exception as exc:  # noqa: BLE001 - soak reports transport failures as structured JSON.
        return {
            "ok": False,
            "duration_ms": round((time.monotonic() - started) * 1000, 3),
            "error": str(exc),
        }


def cmd_mcp_streamable_http_soak(args: argparse.Namespace) -> None:
    from mnemosyne.network_safety import validate_fetch_url

    streamable_url = args.mcp_streamable_http_url or _join_endpoint(args.mcp_streamable_http_base_url, "/mcp")
    health_url = args.mcp_streamable_http_health_url or _join_endpoint(args.mcp_streamable_http_base_url, "/healthz")
    if not streamable_url or not health_url:
        raise SystemExit("mcp-streamable-http-soak requires --base-url or both --streamable-url and --health-url.")
    if args.iterations < 1:
        raise SystemExit("--iterations must be at least 1.")
    if args.timeout <= 0:
        raise SystemExit("--timeout must be greater than 0.")
    tool_arguments = parse_json_arg(args.tool_arguments, {})
    if not isinstance(tool_arguments, dict):
        raise SystemExit("--tool-arguments must be a JSON object.")

    headers: dict[str, str] = {}
    if args.auth_token:
        headers["Authorization"] = f"Bearer {args.auth_token}"
    if args.mcp_session_token:
        headers["X-Mnemosyne-Session-Token"] = args.mcp_session_token

    client_cert = getattr(args, "client_cert", None)
    client_key = getattr(args, "client_key", None)
    if bool(client_cert) != bool(client_key):
        raise SystemExit(
            "mcp-streamable-http-soak requires both --client-cert and --client-key for mTLS, or neither."
        )
    client_cert_pair: tuple[str, str] | None = (client_cert, client_key) if client_cert else None
    ssl_context = _build_client_mtls_context(client_cert, client_key) if client_cert else None
    client_cert_presented = client_cert_pair is not None

    ok = True
    streamable_validation_error: str | None = None
    try:
        validate_fetch_url(
            streamable_url,
            allow_insecure_localhost=True,
            allow_internal_hosts=_hosted_check_allowed_internal_hosts(),
            purpose="hosted StreamableHTTP URL",
        )
    except ValueError as exc:
        streamable_validation_error = str(exc)
    health_probe = _http_json_probe(
        url=health_url, method="GET", headers=headers, timeout_seconds=args.timeout, ssl_context=ssl_context
    )
    health_payload = health_probe.get("json") if isinstance(health_probe.get("json"), dict) else {}
    if client_cert_presented and bool(health_probe.get("ok")):
        tls_client_cert_required: Any = True
    else:
        tls_client_cert_required = health_payload.get("tls_client_cert_required")
    health = {
        "ok": bool(health_probe.get("ok") and health_payload.get("ok") is True),
        "status": health_probe.get("status"),
        "latency_ms": health_probe.get("latency_ms"),
        "transport": health_payload.get("transport"),
        "rpc_path": health_payload.get("rpc_path"),
        "stateless": health_payload.get("stateless"),
        "tls_client_cert_required": tls_client_cert_required,
        "client_cert_presented": client_cert_presented,
    }
    if health_probe.get("error"):
        health["error"] = health_probe["error"]
    if not health["ok"]:
        ok = False
        health.setdefault("error", "health check failed")
    if args.expected_transport and health.get("transport") != args.expected_transport:
        ok = False
        health["transport_mismatch"] = {
            "expected": args.expected_transport,
            "actual": health.get("transport"),
        }

    iterations: list[dict[str, Any]] = []
    latencies: list[float] = [float(health_probe.get("latency_ms") or 0)]
    failure_count = 0 if ok else 1
    for index in range(1, args.iterations + 1):
        if streamable_validation_error:
            result = {
                "ok": False,
                "duration_ms": 0,
                "error": streamable_validation_error,
            }
        else:
            result = asyncio.run(
                _streamable_http_iteration(
                    streamable_url=streamable_url,
                    headers=headers,
                    timeout_seconds=args.timeout,
                    read_only_tool=args.read_only_tool,
                    tool_arguments=tool_arguments,
                    client_cert=client_cert_pair,
                )
            )
        result["iteration"] = index
        if not result.get("ok"):
            ok = False
            failure_count += 1
        latencies.append(float(result.get("duration_ms") or 0))
        iterations.append(result)

    sorted_latencies = sorted(latencies)
    p95_index = min(len(sorted_latencies) - 1, int(max(0, round(len(sorted_latencies) * 0.95) - 1)))
    report = {
        "ok": ok,
        "target": {
            "health_url": _display_url(health_url),
            "streamable_url": _display_url(streamable_url),
            "auth_token_configured": bool(args.auth_token),
            "session_token_configured": bool(args.mcp_session_token),
            "client_certificate_presented": client_cert_presented,
        },
        "config": {
            "iterations": args.iterations,
            "timeout_seconds": args.timeout,
            "read_only_tool": args.read_only_tool,
            "tool_arguments_configured": bool(tool_arguments),
            "expected_transport": args.expected_transport,
        },
        "health": health,
        "iterations": iterations,
        "summary": {
            "iterations": args.iterations,
            "requests": 1 + args.iterations * 3,
            "failures": failure_count,
            "avg_latency_ms": round(sum(latencies) / len(latencies), 3),
            "p95_latency_ms": sorted_latencies[p95_index],
            "max_latency_ms": max(latencies),
        },
    }
    emit(report)
    if not ok:
        raise SystemExit(1)


def _load_deployment_soak_manifest(path: str) -> dict[str, Any]:
    try:
        manifest = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"deployment-soak manifest denied: {exc}") from exc
    if not isinstance(manifest, dict):
        raise SystemExit("deployment-soak manifest must be a JSON object")
    checks = manifest.get("checks")
    if not isinstance(checks, list) or not checks:
        raise SystemExit("deployment-soak manifest requires a non-empty checks array")
    return manifest


def _deployment_check_failure(index: int, raw: Any, error: str) -> dict[str, Any]:
    name = raw.get("name") if isinstance(raw, dict) else None
    command = raw.get("command") if isinstance(raw, dict) else None
    return {
        "index": index,
        "name": name or f"check-{index}",
        "command": command,
        "required": True,
        "ok": False,
        "error": error,
    }


def _deployment_check_spec(index: int, raw: Any, *, default_timeout: float) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("check must be an object")
    name = str(raw.get("name") or f"check-{index}")
    command = raw.get("command")
    if not isinstance(command, str) or not command:
        raise ValueError("check command must be a non-empty string")
    if command not in DEPLOYMENT_SOAK_COMMANDS:
        raise ValueError(f"check command {command!r} is not allowed")
    check_args = raw.get("args", [])
    if not isinstance(check_args, list) or not all(isinstance(item, str) for item in check_args):
        raise ValueError("check args must be an array of strings")
    global_args = _deployment_global_args(raw.get("global_args", []))
    timeout = raw.get("timeout", default_timeout)
    try:
        timeout_seconds = float(timeout)
    except (TypeError, ValueError) as exc:
        raise ValueError("check timeout must be numeric") from exc
    if timeout_seconds <= 0:
        raise ValueError("check timeout must be greater than 0")
    return {
        "index": index,
        "name": name,
        "command": command,
        "global_args": global_args,
        "args": list(check_args),
        "required": bool(raw.get("required", True)),
        "timeout_seconds": timeout_seconds,
    }


def _deployment_global_args(raw: Any) -> list[str]:
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError("check global_args must be an array of strings")
    normalized: list[str] = []
    expects_value: str | None = None
    for token in raw:
        if expects_value is not None:
            if token.startswith("--"):
                raise ValueError(f"global arg {expects_value!r} requires a value")
            normalized.append(token)
            expects_value = None
            continue
        option, separator, _value = token.partition("=")
        if option not in DEPLOYMENT_SOAK_GLOBAL_OPTIONS:
            raise ValueError(f"global arg {option!r} is not allowed")
        normalized.append(token)
        if not separator:
            expects_value = option
    if expects_value is not None:
        raise ValueError(f"global arg {expects_value!r} requires a value")
    return normalized


def _child_json(stdout: str) -> dict[str, Any] | None:
    stripped = stdout.strip()
    if not stripped:
        return None
    try:
        decoded = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return decoded if isinstance(decoded, dict) else None


def _deployment_evidence_file_name(index: int, name: str) -> str:
    slug = "".join(ch.lower() if ch.isalnum() else "-" for ch in name).strip("-")
    slug = "-".join(part for part in slug.split("-") if part)
    return f"{index:03d}-{slug or 'check'}.json"


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return "sha256:" + file_digest(stream, "sha256").hexdigest()


def _same_json(left: Any, right: Any) -> bool:
    """Object order is immaterial. True, 1 and 1.0 are distinct evidence values."""
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


PRODUCTION_EVIDENCE_BUNDLE_SCHEMA = "mnemosyne.production-evidence-bundle.v1"
PRODUCTION_EVIDENCE_BUNDLE_EXCLUDED_FILES = frozenset({"bundle-manifest.json", "summary.json"})
PRODUCTION_EVIDENCE_REQUIRED_FILES = frozenset(
    {
        "deployment-soak.stdout.json",
        "evidence/manifest.json",
        "operator-soak-manifest.json",
        "preflight.json",
        "redaction-scan.json",
        "release-audit.json",
        "source-soak-manifest.json",
    }
)
PRODUCTION_EVIDENCE_REDACTION_SCAN_EXTRA_FILES = frozenset(
    {
        "bundle-manifest.json",
        "redaction-scan.json",
        "summary.json",
    }
)


def _write_deployment_soak_evidence(
    *,
    evidence_dir: str,
    source_manifest: str,
    report: dict[str, Any],
) -> dict[str, Any]:
    package_dir = Path(evidence_dir).expanduser()
    checks_dir = package_dir / "checks"
    package_dir.mkdir(parents=True, exist_ok=True)
    checks_dir.mkdir(parents=True, exist_ok=True)
    check_files: list[dict[str, Any]] = []
    for item in report["checks"]:
        file_name = _deployment_evidence_file_name(int(item["index"]), str(item["name"]))
        path = checks_dir / file_name
        path.write_text(json.dumps(item, indent=2, sort_keys=True), encoding="utf-8", newline="\n")
        relative_path = f"{checks_dir.name}/{file_name}"
        check_files.append(
            {
                "index": item["index"],
                "name": item["name"],
                "command": item["command"],
                "ok": item["ok"],
                "required": item["required"],
                "evidence_class": item.get("evidence_class"),
                "path": relative_path,
                "sha256": _file_sha256(path),
            }
        )
    report_path = package_dir / "deployment-soak-report.json"
    manifest_path = package_dir / "manifest.json"
    bundle = {
        "dir": str(package_dir),
        "report_path": str(report_path),
        "manifest_path": str(manifest_path),
        "checks_dir": str(checks_dir),
        "check_files": check_files,
    }
    report["evidence_bundle"] = bundle
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8", newline="\n")
    report_sha256 = _file_sha256(report_path)
    manifest = {
        "kind": "mnemosyne.deployment_soak_evidence",
        "version": 1,
        "created_at": datetime.now(UTC).isoformat(),
        "ok": report["ok"],
        "source_manifest": str(Path(source_manifest).expanduser()),
        "validation_scope": report["validation_scope"],
        "redaction": report["redaction"],
        "files": {
            "report": report_path.name,
            "report_sha256": report_sha256,
            "checks_dir": checks_dir.name,
        },
        "summary": report["summary"],
        "checks": check_files,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8", newline="\n")
    return bundle


def _release_manifest_path(manifest_path: Path, value: Any, label: str) -> Path:
    if not isinstance(value, str) or not value:
        raise SystemExit(f"release evidence manifest requires {label}")
    relative_path = Path(value)
    if relative_path.is_absolute() or ".." in relative_path.parts:
        raise SystemExit(f"release evidence manifest {label} must be a relative path inside the evidence bundle")
    try:
        root = manifest_path.parent.resolve(strict=True)
        candidate = (manifest_path.parent / relative_path).resolve(strict=True)
    except OSError as exc:
        raise SystemExit(f"release evidence manifest {label} denied: {exc}") from exc
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise SystemExit(f"release evidence manifest {label} must resolve inside the evidence bundle") from exc
    return candidate


def _release_manifest_expected_sha256(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.startswith("sha256:"):
        raise SystemExit(f"release evidence manifest requires {label}")
    return value


def _verify_release_manifest_file(
    *,
    path: Path,
    expected_sha256: str,
    label: str,
) -> str:
    try:
        actual_sha256 = _file_sha256(path)
    except OSError as exc:
        raise SystemExit(f"release evidence manifest {label} denied: {exc}") from exc
    if actual_sha256 != expected_sha256:
        raise SystemExit(f"release evidence manifest {label} digest mismatch")
    return actual_sha256


def _deployment_validation_scope(manifest: Mapping[str, Any]) -> dict[str, Any]:
    raw_scope = manifest.get("validation_scope")
    scope = raw_scope if isinstance(raw_scope, Mapping) else {}
    production_validated = bool(scope.get("production_validated", manifest.get("production_validated", False)))
    target_environment = str(
        scope.get("target_environment")
        or manifest.get("target_environment")
        or ("production" if production_validated else "local")
    )
    note = str(
        scope.get("note")
        or (
            "Allowlisted checks run as local CLI child processes against operator-declared production targets."
            if production_validated
            else "Allowlisted checks run as local CLI child processes; production claims require operator-run endpoint evidence."
        )
    )
    return {
        "surface": "local_cli_orchestrator",
        "production_validated": production_validated,
        "target_environment": target_environment,
        "operator_asserted": bool(scope.get("operator_asserted") is True),
        "note": note,
    }


def cmd_deployment_soak(args: argparse.Namespace) -> None:
    if args.check_timeout <= 0:
        raise SystemExit("--check-timeout must be greater than 0.")
    manifest = _load_deployment_soak_manifest(args.soak_manifest)
    checks: list[dict[str, Any]] = []
    ok = True
    for index, raw_check in enumerate(manifest["checks"], start=1):
        try:
            spec = _deployment_check_spec(index, raw_check, default_timeout=args.check_timeout)
        except ValueError as exc:
            item = _deployment_check_failure(index, raw_check, str(exc))
            checks.append(item)
            ok = False
            continue

        started = time.monotonic()
        command_line = [
            sys.executable,
            "-m",
            "mnemosyne.cli",
            "--store",
            str(args.store),
            *spec["global_args"],
            spec["command"],
            *spec["args"],
        ]
        try:
            completed = subprocess.run(
                command_line,
                check=False,
                text=True,
                capture_output=True,
                timeout=spec["timeout_seconds"],
            )
            child_report = _child_json(completed.stdout)
            child_ok = bool(completed.returncode == 0 and isinstance(child_report, dict) and child_report.get("ok") is True)
            item = {
                "index": index,
                "name": spec["name"],
                "command": spec["command"],
                "required": spec["required"],
                "evidence_class": "allowlisted_local_cli_check",
                "redaction": {
                    "raw_command_omitted": True,
                    "stderr_omitted": True,
                    "stdout_json_only": True,
                },
                "ok": child_ok,
                "returncode": completed.returncode,
                "duration_ms": round((time.monotonic() - started) * 1000, 3),
                "timeout_seconds": spec["timeout_seconds"],
                "stdout_json": child_report,
                "stderr_present": bool(completed.stderr.strip()),
            }
            if not isinstance(child_report, dict):
                item["error"] = "check did not emit a JSON object"
            elif child_report.get("error"):
                item["error"] = child_report["error"]
            elif not child_ok:
                item["error"] = "check failed"
        except subprocess.TimeoutExpired:
            item = {
                "index": index,
                "name": spec["name"],
                "command": spec["command"],
                "required": spec["required"],
                "evidence_class": "allowlisted_local_cli_check",
                "redaction": {
                    "raw_command_omitted": True,
                    "stderr_omitted": True,
                    "stdout_json_only": True,
                },
                "ok": False,
                "returncode": None,
                "duration_ms": round((time.monotonic() - started) * 1000, 3),
                "timeout_seconds": spec["timeout_seconds"],
                "stdout_json": None,
                "stderr_present": False,
                "error": "check timed out",
            }
        checks.append(item)
        if spec["required"] and not item["ok"]:
            ok = False

    report = {
        "ok": ok,
        "manifest": {
            "path": str(Path(args.soak_manifest).expanduser()),
            "check_count": len(manifest["checks"]),
        },
        "validation_scope": {
            **_deployment_validation_scope(manifest),
        },
        "redaction": {
            "raw_command_omitted": True,
            "stderr_omitted": True,
            "stdout_json_only": True,
        },
        "allowed_commands": sorted(DEPLOYMENT_SOAK_COMMANDS),
        "checks": checks,
        "summary": {
            "checks": len(checks),
            "required_failures": sum(1 for item in checks if item.get("required") and not item.get("ok")),
            "optional_failures": sum(1 for item in checks if not item.get("required") and not item.get("ok")),
        },
    }
    if args.evidence_dir:
        _write_deployment_soak_evidence(evidence_dir=args.evidence_dir, source_manifest=args.soak_manifest, report=report)
    emit(report)
    if not ok:
        raise SystemExit(1)


def _load_release_audit_report(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, Any]]:
    if bool(args.soak_report) == bool(args.evidence_manifest):
        raise SystemExit("release-audit requires exactly one of --soak-report or --evidence-manifest")
    if args.evidence_manifest:
        manifest_path = Path(args.evidence_manifest).expanduser()
        try:
            evidence_manifest = _parse_strict_json(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            raise SystemExit(f"release evidence manifest denied: {exc}") from exc
        if not isinstance(evidence_manifest, dict):
            raise SystemExit("release evidence manifest must be a JSON object")
        if evidence_manifest.get("kind") != "mnemosyne.deployment_soak_evidence":
            raise SystemExit("release evidence manifest has unsupported kind")
        files = evidence_manifest.get("files")
        if not isinstance(files, Mapping):
            raise SystemExit("release evidence manifest requires files")
        report_path = _release_manifest_path(manifest_path, files.get("report"), "files.report")
        report_sha256 = _verify_release_manifest_file(
            path=report_path,
            expected_sha256=_release_manifest_expected_sha256(files.get("report_sha256"), "files.report_sha256"),
            label="files.report",
        )
        check_entries = evidence_manifest.get("checks")
        if not isinstance(check_entries, list):
            raise SystemExit("release evidence manifest requires checks")
        verified_checks: list[dict[str, Any]] = []
        for index, check_entry in enumerate(check_entries, start=1):
            if not isinstance(check_entry, Mapping):
                raise SystemExit(f"release evidence manifest checks[{index}] must be an object")
            check_path = _release_manifest_path(manifest_path, check_entry.get("path"), f"checks[{index}].path")
            check_sha256 = _verify_release_manifest_file(
                path=check_path,
                expected_sha256=_release_manifest_expected_sha256(
                    check_entry.get("sha256"),
                    f"checks[{index}].sha256",
                ),
                label=f"checks[{index}]",
            )
            verified_checks.append(
                {
                    "path": str(check_path),
                    "sha256": check_sha256,
                    "manifest": {
                        key: check_entry.get(key)
                        for key in ("index", "name", "command", "ok", "required")
                    },
                }
            )
        source = {
            "kind": "evidence_manifest",
            "manifest_path": str(manifest_path),
            "report_path": str(report_path),
            "integrity": {
                "report_sha256": report_sha256,
                "check_count": len(verified_checks),
                "checks": verified_checks,
            },
        }
    else:
        report_path = Path(args.soak_report).expanduser()
        source = {"kind": "soak_report", "report_path": str(report_path)}
    try:
        report = _parse_strict_json(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise SystemExit(f"deployment-soak report denied: {exc}") from exc
    if not isinstance(report, dict):
        raise SystemExit("deployment-soak report must be a JSON object")
    if source["kind"] == "evidence_manifest":
        report_checks = report.get("checks")
        if not isinstance(report_checks, list):
            raise SystemExit("deployment-soak report requires checks")
        if len(report_checks) != source["integrity"]["check_count"]:
            raise SystemExit("release evidence manifest check digest count mismatch")
        for index, (report_check, verified_check) in enumerate(
            zip(report_checks, source["integrity"]["checks"], strict=True),
            start=1,
        ):
            try:
                check_payload = _parse_strict_json(Path(verified_check["path"]).read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError) as exc:
                raise SystemExit(f"release evidence manifest checks[{index}] denied: {exc}") from exc
            if not isinstance(check_payload, dict):
                raise SystemExit(f"release evidence manifest checks[{index}] must contain a JSON object")
            if not _same_json(check_payload, report_check):
                raise SystemExit(f"release evidence manifest checks[{index}] content mismatch")
            for key, value in verified_check["manifest"].items():
                if not _same_json(check_payload.get(key), value):
                    raise SystemExit(f"release evidence manifest checks[{index}].{key} metadata mismatch")
    return report, source


def _release_finding(code: str, message: str, *, severity: str = "critical") -> dict[str, Any]:
    return {"code": code, "severity": severity, "message": message}


def _normalize_release_fingerprint_value(value: Any) -> Any:
    volatile_keys = {
        "duration_ms",
        "latency_ms",
        "avg_latency_ms",
        "p95_latency_ms",
        "max_latency_ms",
        "created_at",
        "started_at",
        "path",
        "dir",
        "report_path",
        "manifest_path",
        "checks_dir",
    }
    if isinstance(value, Mapping):
        return {
            str(key): _normalize_release_fingerprint_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            if str(key) not in volatile_keys
        }
    if isinstance(value, list):
        return [_normalize_release_fingerprint_value(item) for item in value]
    return value


def _release_audit_fingerprint(report: Mapping[str, Any]) -> str:
    fingerprint_payload = {
        "ok": report.get("ok"),
        "validation_scope": report.get("validation_scope"),
        "redaction": report.get("redaction"),
        "summary": report.get("summary"),
        "checks": [
            {
                "index": check.get("index"),
                "name": check.get("name"),
                "command": check.get("command"),
                "required": check.get("required"),
                "ok": check.get("ok"),
                "returncode": check.get("returncode"),
                "stdout_json": check.get("stdout_json"),
            }
            for check in report.get("checks", [])
            if isinstance(check, Mapping)
        ],
    }
    canonical = _normalize_release_fingerprint_value(fingerprint_payload)
    return sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _release_redaction_ok(report: Mapping[str, Any]) -> bool:
    redaction = report.get("redaction")
    if not isinstance(redaction, Mapping):
        return False
    return (
        redaction.get("raw_command_omitted") is True
        and redaction.get("stderr_omitted") is True
        and redaction.get("stdout_json_only") is True
    )


def _release_check_redaction_ok(check: Mapping[str, Any]) -> bool:
    redaction = check.get("redaction")
    if not isinstance(redaction, Mapping):
        return False
    return (
        redaction.get("raw_command_omitted") is True
        and redaction.get("stderr_omitted") is True
        and redaction.get("stdout_json_only") is True
    )


def _release_provider_stdout(checks: list[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    for check in checks:
        if check.get("command") != "provider-check" or check.get("ok") is not True:
            continue
        stdout_json = check.get("stdout_json")
        if isinstance(stdout_json, Mapping):
            return stdout_json
    return None


def _release_command_summary(checks: list[Mapping[str, Any]], required_commands: list[str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for command in required_commands:
        matching = [check for check in checks if check.get("command") == command]
        rows.append(
            {
                "command": command,
                "present": bool(matching),
                "ok": any(check.get("ok") is True for check in matching),
                "count": len(matching),
            }
        )
    return rows


def _release_worker_run_evidence_findings(stdout_json: Mapping[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []

    worker = stdout_json.get("worker")
    summary = stdout_json.get("summary")
    queue = stdout_json.get("queue")
    cycles = stdout_json.get("cycles")
    jobs = stdout_json.get("jobs")
    metrics = stdout_json.get("metrics")
    missing_sections = [
        name
        for name, value in (
            ("worker", worker),
            ("summary", summary),
            ("queue", queue),
            ("cycles", cycles),
            ("jobs", jobs),
            ("metrics", metrics),
        )
        if (isinstance(value, Mapping) and not value)
        or (isinstance(value, list) and not value)
        or value is None
    ]
    if missing_sections:
        findings.append(
            _release_finding(
                "required_worker_runtime_evidence_incomplete",
                "worker-run evidence has empty runtime sections: " + ", ".join(missing_sections),
            )
        )
        return findings
    summary_cycles = as_int(summary.get("cycles")) if isinstance(summary, Mapping) else None
    summary_processed = as_int(summary.get("processed")) if isinstance(summary, Mapping) else None
    if summary_cycles is None or summary_cycles < 1:
        findings.append(
            _release_finding(
                "required_worker_runtime_evidence_incomplete",
                "worker-run summary must prove at least one worker cycle",
            )
        )
    if summary_processed is None or summary_processed < 1:
        findings.append(
            _release_finding(
                "required_worker_runtime_evidence_incomplete",
                "worker-run summary must prove at least one processed job",
            )
        )
    worker_max_cycles = as_int(worker.get("max_cycles")) if isinstance(worker, Mapping) else None
    worker_idle_exit_after = as_int(worker.get("idle_exit_after")) if isinstance(worker, Mapping) else None
    worker_poll_interval = as_float(worker.get("poll_interval")) if isinstance(worker, Mapping) else None
    if worker_max_cycles is None or worker_max_cycles < 2:
        findings.append(
            _release_finding(
                "required_worker_runtime_evidence_incomplete",
                "worker-run cadence must prove supervised multi-cycle operation",
            )
        )
    if worker_idle_exit_after is None or worker_idle_exit_after < 1:
        findings.append(
            _release_finding(
                "required_worker_runtime_evidence_incomplete",
                "worker-run cadence must include an idle-exit threshold",
            )
        )
    if worker_poll_interval is None or worker_poll_interval <= 0:
        findings.append(
            _release_finding(
                "required_worker_runtime_evidence_incomplete",
                "worker-run cadence must include a nonzero poll interval",
            )
        )
    if not isinstance(worker, Mapping) or worker.get("fail_on_dead") is not True:
        findings.append(
            _release_finding(
                "required_worker_runtime_evidence_incomplete",
                "worker-run cadence must fail closed on dead jobs",
            )
        )
    if not isinstance(cycles, list) or not any(
        isinstance(cycle, Mapping)
        and (processed := as_int(cycle.get("processed"))) is not None
        and processed > 0
        for cycle in cycles
    ):
        findings.append(
            _release_finding(
                "required_worker_runtime_evidence_incomplete",
                "worker-run cycles must include a processed-job cycle",
            )
        )
    if not isinstance(jobs, list) or not any(
        isinstance(job, Mapping) and job.get("kind") and job.get("status") for job in jobs
    ):
        findings.append(
            _release_finding(
                "required_worker_runtime_evidence_incomplete",
                "worker-run jobs must include kind and status evidence",
            )
        )
    return findings


def _release_check_rows(
    checks: list[Any], command: str, add: Callable[[str], None],
) -> dict[str, Mapping[str, Any]]:
    """Never let a later check overwrite an earlier result with the same name."""
    rows = {}
    for item in checks:
        if not isinstance(item, Mapping):
            add(f"{command} checks must be structured objects")
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name or name != name.strip():
            add(f"{command} checks must include names")
        elif name in rows:
            add(f"{command} has duplicate check {name}")
        else:
            rows[name] = item
        if item.get("ok") is not True:
            add(f"{command} check {name} must be ok")
    return rows


class _ReleaseOps:
    """Validate a retained report independently of its declared outcome."""

    def __init__(
        self, report: Mapping[str, Any], command: str, required: tuple[str, ...], code: str = "bundle_ops",
    ) -> None:
        self.command = command
        self.code = "required_bundle_ops_evidence_incomplete"
        self.findings: list[dict[str, Any]] = []
        bundle, requirements = report.get("bundle"), report.get("requirements")
        rows, findings = report.get("checks"), report.get("findings")
        self.bundle = bundle if isinstance(bundle, Mapping) else {}
        self.requirements = requirements if isinstance(requirements, Mapping) else {}
        malformed = [key for key, valid in (
            ("bundle", self.bundle), ("requirements", self.requirements),
            ("checks", isinstance(rows, list) and rows), ("findings", isinstance(findings, list)),
        ) if not valid]
        if malformed:
            self.add(f"{command} evidence has empty or malformed sections: " + ", ".join(malformed))
        if report.get("ok") is not True:
            self.add(f"{command} report must be ok")
        if findings:
            self.add(f"{command} report must not contain findings")
        self.checks = _release_check_rows(rows if isinstance(rows, list) else [], command, self.add)
        self.code = f"required_{code}_evidence_incomplete"
        if code == "worker_ops":
            if not isinstance(report.get("redaction"), Mapping) or not report["redaction"]:
                malformed.append("redaction")
            if malformed:
                self.add(f"{command} evidence has empty or malformed sections: " + ", ".join(malformed))
        missing = [key for key in required if key not in self.checks]
        if missing:
            label = "evidence is missing checks" if code == "worker_ops" else "missing required checks"
            self.add(f"{command} {label}: " + ", ".join(missing))
        if "fingerprint" in report and report["fingerprint"] != _ops_fingerprint(report):
            self.add(f"{command} fingerprint does not match retained evidence")
        self._redaction(report.get("redaction"))

    def add(self, message: str) -> None:
        self.findings.append(_release_finding(self.code, message))

    def providers(self, is_local: Callable[[Any], bool], *, retrieval: bool = False) -> None:
        section = self.checks.get("provider_check", {})
        required = self.requirements.get("required_provider_checks")
        names = section.get("required_provider_checks" if retrieval else "required_checks")
        rows = section.get("provider_rows" if retrieval else "checks")
        if section.get("forbid_local") is not True:
            self.add(f"{self.command} provider_check must prove forbid_local")
        if not _string_list(required) or not required or not _string_list(names) or not isinstance(rows, list):
            self.add(f"{self.command} provider rows are missing")
            return
        seen = set()
        for row in rows:
            name = row.get("check") if isinstance(row, Mapping) else None
            if not isinstance(name, str) or not name or name in seen:
                self.add(f"{self.command} provider rows require unique names")
                continue
            seen.add(name)
            if row.get("ok") is not True or row.get("present") is not True or row.get("skipped", False) is not False:
                self.add(f"{self.command} provider row {name} must be ok")
            has_provider = not retrieval or name in {"embedding", "reranker"}
            if row.get("local_provider") is not False or (has_provider and is_local(row.get("provider"))):
                self.add(f"{self.command} provider row {name} must be non-local")
        if set(required) != seen or set(names) != seen:
            self.add(f"{self.command} provider checks do not cover the required providers")

    def _redaction(self, summary: object) -> None:
        row = self.checks.get("redaction", {})
        if not isinstance(summary, Mapping) or summary.get("forbidden_raw_fields_present") is not False:
            self.add(f"{self.command} redaction must prove no raw fields are present")
        for source in (row, summary):
            if not isinstance(source, Mapping):
                continue
            for field in _OPS_OMISSIONS[self.command]:
                flag = field if isinstance(field, str) else field[0]
                if source.get(flag) is not True:
                    self.add(f"{self.command} redaction flag {flag} is not proven")
            if source.get("forbidden_raw_paths") not in ([], None):
                self.add(f"{self.command} redaction contains raw field paths")
            if source is row and source.get("forbidden_raw_fields_present", False) is not False:
                self.add(f"{self.command} redaction must prove no raw fields are present")


# Each retained measurement is compared with the raw checker's published limit.
_OPS_MEASUREMENTS = {
    "auth-ops-check": {
        "idp_jwks": {"jwks_key_count": "min_jwks_keys", "token_ttl_seconds": "min_token_ttl_seconds",
                     "identity_trust_tier": "min_source_trust_tier"},
        "authz_rollout": {"allowed_case_count": "min_authz_allowed_cases", "denied_case_count": "min_authz_denied_cases",
                          "simulation_change_count": "max_authz_simulation_changes"},
        "session_secret": {"key_count": "min_session_secret_keys"},
        "tls": {"days_remaining": "min_cert_days", "overlap_days": "min_cert_overlap_days"},
        "tenant_isolation": {"tenant_count": "min_tenants", "case_count": "min_tenant_cases",
                             "allowed_cases": "min_tenant_allowed_cases", "denied_cases": "min_tenant_denied_cases"},
    },
    "consolidation-ops-check": {
        "worker": {"cycles": "min_worker_cycles", "processed_jobs": "min_processed_jobs", "dead_jobs": "max_dead_jobs"},
        "provider_check": {}, "hosted_providers": {},
        "projection_recompute": {"changed_evidence_count": "min_projection_cases"},
        "protected_suite": {"case_count": "min_gate_cases", "protected_case_count": "min_protected"},
        "embedding": {"dimensions": "min_embedding_dimensions", "embedded_cid_hash_count": "min_embedding_cids"},
        "consolidation_run": {"evaluated_candidates": "min_evaluated_candidates",
                              "promoted_candidates": "min_promoted_candidates"},
        "calibration": {"example_count": "min_calibration_examples", "correct_count": "min_calibration_correct",
                        "incorrect_count": "min_calibration_incorrect", "correct_coverage": "min_calibration_coverage",
                        "false_accept_rate": "max_calibration_false_accept_rate"},
        "lifecycle": {"evaluated": "min_lifecycle_evaluated"},
        "ops_report": {"contradiction_backlog": "max_contradiction_backlog", "dead_jobs": "max_dead_jobs"},
    },
    "multimodal-ops-check": {
        "provider_check": {}, "object_store": {"asset_hash_count": "min_media_cases"},
        "extraction": {"case_count": "min_media_cases", "searchable_cases": "min_media_cases",
                       "derived_relation_cases": "min_media_cases"},
        "media_embedding": {"dimensions": "min_embedding_dimensions", "embedded_hash_count": "min_media_cases"},
        "retrieval": {"case_count": "min_media_cases", "vector_cases": "min_vector_cases",
                      "derived_text_cases": "min_derived_text_cases"},
        "media_jobs": {"dead_jobs": "max_dead_jobs", "complete_jobs": "min_media_cases"},
    },
    "provenance-ops-check": {
        "c2pa_verifier": {"timeout_seconds": "max_verifier_timeout_seconds"},
        "trust_roots": {"trusted_root_count": "min_trusted_roots", "trusted_issuer_count": "min_trusted_issuers"},
        "provenance_trust": {"case_count": "min_cases"},
        "asset_bound_cases": {"case_count": "min_cases", "trusted_cases": "min_trusted_cases",
                              "quarantine_cases": "min_quarantine_cases"},
        "quarantine": {"case_count": "min_quarantine_cases"},
        "ingestion": {"trusted_ingest_count": "min_trusted_cases", "quarantined_ingest_count": "min_quarantine_cases"},
    },
}


def _check_retained_measurements(
    review: _ReleaseOps, section: str, row: Mapping[str, Any], fields: Mapping[str, str],
) -> None:
    for field, rule in fields.items():
        upper = rule.startswith("max_")
        ratio = field in {"correct_coverage", "false_accept_rate"}
        parse = as_float if ratio or field in {"latency_ms", "timeout_seconds", "days_remaining", "overlap_days"} else as_int
        value, limit = parse(row.get(field)), parse(review.requirements.get(rule))
        if limit is None or limit < 0 or (limit == 0 and not upper) or (ratio and limit > 1):
            review.add(f"{review.command} invalid {rule} requirement")
        elif value is None or value < 0 or (ratio and value > 1) or (value > limit if upper else value < limit):
            review.add(f"{review.command} {section}.{field} is missing or violates {rule}")


def _release_bundle_ops_evidence_findings(command: str, stdout_json: Mapping[str, Any]) -> list[dict[str, Any]]:
    sections = _OPS_MEASUREMENTS[command]
    required = (*sections, "redaction")
    if command != "auth-ops-check":
        required += ("validation_scope", "deployment")
    review = _ReleaseOps(stdout_json, command, required)
    for section, fields in sections.items():
        _check_retained_measurements(review, section, review.checks.get(section, {}), fields)

    def require(name: str, **flags: Any) -> None:
        row = review.requirements if name == "requirements" else review.checks.get(name, {})
        for field, expected in flags.items():
            actual = row.get(field)
            if type(actual) is not type(expected) or actual != expected:
                review.add(f"{command} {name}.{field} must be {expected}")

    if command == "auth-ops-check":
        require("idp_jwks", rotation_verified=True, issuer_present=True, audience_present=True)
        require("session_secret", provider="command")
        return review.findings

    for name in ("requirements", "validation_scope"):
        require(name, production_validated=True, target_environment="production", operator_asserted=True)
    require("deployment", execution_fingerprint_present=True, missing_controls=[])
    _check_retained_measurements(review, "deployment", review.checks.get("deployment", {}),
                                 {"latency_ms": "max_deployment_latency_ms"})
    if command == "provenance-ops-check":
        require("trust_roots", policy_fingerprint_present=True)
        require("provenance_trust", fingerprint_present=True)
        require("quarantine", hidden_from_default_retrieval=True)
        require("c2pa_verifier", provider_local=False, tool_hash_present=True, tool_version_present=True)
        require("ingestion", missing_tags=[])
        require("deployment", policy_fingerprint_matches=True, ingestion_hash_count_matches=True)
    else:
        review.providers(_multimodal_provider_local if command == "multimodal-ops-check" else _consolidation_provider_local)
        if command == "multimodal-ops-check":
            require("object_store", encrypted=True, provider_local=False)
            for name in ("extraction", "media_embedding"):
                require(name, missing_modalities=[], provider_local=False)
            require("deployment", asset_hash_count_matches=True, embedding_hash_count_matches=True,
                    extraction_case_count_matches=True, retrieval_case_count_matches=True, media_job_count_matches=True)
        else:
            require("worker", tenant_hash_present=True, missing_kinds=[])
            require("hosted_providers", forbid_local=True)
            require("lifecycle", status="complete", failed_cid_hash_count=0)
            require("projection_recompute", status="complete")
            counts = review.checks.get("projection_recompute", {}).get("affected_projection_counts")
            _check_retained_measurements(review, "affected_projection_counts", counts if isinstance(counts, Mapping) else {},
                                         {key: f"min_affected_{key}" for key in ("entities", "relations", "assertions")})
            require("consolidation_run", owner_role="consolidator", write_authorized=True, missing_passes=[], incomplete_passes=[])
            require("protected_suite", fingerprint_present=True, missing_tiers=[])
            require("embedding", model_present=True, provider_local=False)
            require("calibration", dataset_fingerprint_present=True)
            require("ops_report", tripwires_passed=True, missing_counters=[])
            require("deployment", alert_route_configured=True, alert_route_delivery_verified=True, binding_mismatches=[])
    return review.findings


def _release_limits(
    requirements: Mapping[str, Any], command: str, add: Callable[[str], None], *,
    counts: tuple[str, ...] = (), max_counts: tuple[str, ...] = (),
    positive: tuple[str, ...] = (), nonnegative: tuple[str, ...] = (),
) -> dict[str, int | float]:
    """Reject missing or malformed thresholds. A zero upper bound is still binding."""
    limits = {}
    for fields, parse, allow_zero in (
        (counts, as_int, False), (max_counts, as_int, True),
        (positive, as_float, False), (nonnegative, as_float, True),
    ):
        for field in fields:
            value = parse(requirements.get(field))
            if value is None or value < 0 or (not allow_zero and value == 0):
                rule = "non-negative" if allow_zero else "positive"
                add(f"{command} {field} requirement must be {rule}")
                value = 0 if allow_zero or parse is as_float else 1
            limits[field] = value
    return limits


def _release_retrieval_ops_evidence_findings(stdout_json: Mapping[str, Any]) -> list[dict[str, Any]]:
    review = _ReleaseOps(
        stdout_json, "retrieval-ops-check", ("provider_check", "retrieval", "adapter_probes", "calibration", "redaction"),
        "retrieval_ops",
    )
    add, checks_by_name = review.add, review.checks
    requirements, bundle = review.requirements, review.bundle

    required_adapter_probes = requirements.get("required_adapter_probes")
    if not isinstance(required_adapter_probes, list):
        required_adapter_probes = []
    required_adapters = {"graph", "lexical", "reranker", "vector"}
    if requirements.get("provider_forbid_local") is not True:
        add("retrieval-ops-check must prove local providers are forbidden")
    if requirements.get("backend") != "postgres":
        add("retrieval-ops-check must require the Postgres backend")
    limits = _release_limits(
        requirements, "retrieval-ops-check", add,
        counts=("min_cases", "min_lexical_cases", "min_vector_cases", "min_graph_cases", "min_reranked_cases",
                "min_calibration_examples", "min_calibration_correct", "min_calibration_incorrect"),
        positive=("min_empirical_coverage", "max_false_accept_rate", "max_adapter_latency_ms"),
    )
    if not required_adapters.issubset({str(item) for item in required_adapter_probes}):
        add("retrieval-ops-check must require graph, lexical, reranker, and vector adapter probes")

    lexical_backend = str(bundle.get("lexical_backend") or "").strip()
    graph_backend = str(bundle.get("graph_backend") or "").strip()
    if not lexical_backend or _is_local_retrieval_backend(lexical_backend):
        add("retrieval-ops-check lexical backend must be non-local")
    if not graph_backend or _is_local_retrieval_backend(graph_backend):
        add("retrieval-ops-check graph backend must be non-local")
    if (as_int(bundle.get("retrieval_case_count")) or 0) < limits["min_cases"]:
        add("retrieval-ops-check retrieval case count is below requirement")
    if (as_int(bundle.get("adapter_probe_count")) or 0) < len(required_adapters):
        add("retrieval-ops-check adapter probe count is below requirement")
    if bundle.get("calibration_dataset_fingerprint_present") is not True:
        add("retrieval-ops-check calibration dataset fingerprint is missing")

    provider = checks_by_name.get("provider_check")
    if isinstance(provider, Mapping):
        if provider.get("ok") is not True:
            add("retrieval-ops-check provider_check must be ok")
        review.providers(_retrieval_provider_local, retrieval=True)
        backends = provider.get("retrieval_backends")
        if not isinstance(backends, Mapping):
            add("retrieval-ops-check backend evidence is missing")
        else:
            for flag in ("lexical_local", "graph_local"):
                if backends.get(flag) is not False:
                    add(f"retrieval-ops-check backend flag {flag} must be false")
            for flag in ("lexical_probe_present", "graph_probe_present"):
                if backends.get(flag) is not True:
                    add(f"retrieval-ops-check backend flag {flag} is not proven")

    retrieval = checks_by_name.get("retrieval")
    if isinstance(retrieval, Mapping):
        if retrieval.get("ok") is not True:
            add("retrieval-ops-check retrieval check must be ok")
        if retrieval.get("backend") != "postgres":
            add("retrieval-ops-check retrieval backend must be postgres")
        case_count = as_int(retrieval.get("case_count")) or 0
        calibrated_cases = as_int(retrieval.get("calibrated_cases")) or 0
        for key, minimum in (
            ("case_count", limits["min_cases"]),
            ("lexical_cases", limits["min_lexical_cases"]),
            ("vector_cases", limits["min_vector_cases"]),
            ("graph_cases", limits["min_graph_cases"]),
            ("reranked_cases", limits["min_reranked_cases"]),
        ):
            if (as_int(retrieval.get(key)) or 0) < minimum:
                add(f"retrieval-ops-check retrieval {key} is below requirement")
        if calibrated_cases != case_count:
            add("retrieval-ops-check all retrieval cases must be calibrated")
        cases = retrieval.get("cases")
        if not isinstance(cases, list) or not cases:
            add("retrieval-ops-check retrieval cases are missing")
        else:
            for case in cases:
                if not isinstance(case, Mapping):
                    add("retrieval-ops-check retrieval cases must be structured")
                    continue
                case_id = str(case.get("id") or "unknown")
                for flag in ("query_hash_present", "tenant_hash_present"):
                    if case.get(flag) is not True:
                        add(f"retrieval-ops-check retrieval case {case_id} missing {flag}")

    adapter_probes = checks_by_name.get("adapter_probes")
    if isinstance(adapter_probes, Mapping):
        if adapter_probes.get("ok") is not True:
            add("retrieval-ops-check adapter_probes check must be ok")
        missing_adapters = adapter_probes.get("missing_adapters")
        if missing_adapters not in ([], None):
            add("retrieval-ops-check adapter probes have missing adapters")
        if (as_int(adapter_probes.get("ok_probe_count")) or 0) < len(required_adapters):
            add("retrieval-ops-check adapter probes have too few ok probes")
        probes = adapter_probes.get("probes")
        if not isinstance(probes, list) or not probes:
            add("retrieval-ops-check adapter probe rows are missing")
        else:
            for probe in probes:
                if not isinstance(probe, Mapping):
                    add("retrieval-ops-check adapter probe rows must be structured")
                    continue
                probe_id = str(probe.get("id") or "unknown")
                if probe.get("ok") is not True:
                    add(f"retrieval-ops-check adapter probe {probe_id} must be ok")
                for flag in ("production_validated", "command_fingerprint_present", "query_hash_present", "tenant_hash_present", "result_fingerprint_present", "source_snapshot_fingerprint_present", "top_id_hash_present"):
                    if probe.get(flag) is not True:
                        add(f"retrieval-ops-check adapter probe {probe_id} missing {flag}")
                for flag in ("backend_local", "provider_local"):
                    if probe.get(flag) is not False:
                        add(f"retrieval-ops-check adapter probe {probe_id} must be non-local")
                if (as_int(probe.get("hit_count")) or 0) <= 0:
                    add(f"retrieval-ops-check adapter probe {probe_id} hit count must be positive")
                latency_ms = as_float(probe.get("latency_ms"))
                if latency_ms is None or not 0 <= latency_ms <= limits["max_adapter_latency_ms"]:
                    add(f"retrieval-ops-check adapter probe {probe_id} latency exceeds threshold")

    calibration = checks_by_name.get("calibration")
    if isinstance(calibration, Mapping):
        if calibration.get("ok") is not True:
            add("retrieval-ops-check calibration check must be ok")
        if calibration.get("production_dataset") is not True:
            add("retrieval-ops-check calibration must use a production dataset")
        if calibration.get("dataset_fingerprint_present") is not True:
            add("retrieval-ops-check calibration dataset fingerprint is missing")
        for key, minimum in (
            ("example_count", limits["min_calibration_examples"]),
            ("correct_count", limits["min_calibration_correct"]),
            ("incorrect_count", limits["min_calibration_incorrect"]),
        ):
            if (as_int(calibration.get(key)) or 0) < minimum:
                add(f"retrieval-ops-check calibration {key} is below requirement")
        empirical_coverage = as_float(calibration.get("empirical_coverage"))
        if empirical_coverage is None or not limits["min_empirical_coverage"] <= empirical_coverage <= 1:
            add("retrieval-ops-check calibration empirical coverage is too low")
        false_accept_rate = as_float(calibration.get("false_accept_rate"))
        if false_accept_rate is None or not 0 <= false_accept_rate <= limits["max_false_accept_rate"]:
            add("retrieval-ops-check calibration false accept rate is too high")
        if calibration.get("threshold_present") is not True:
            add("retrieval-ops-check calibration threshold is missing")

    return review.findings


def _release_tls_lifecycle_evidence_findings(stdout_json: Mapping[str, Any]) -> list[dict[str, Any]]:
    review = _ReleaseOps(
        stdout_json, "tls-lifecycle-ops-check", ("validation_scope", "issuance", "renewal", "deployment", "secret_distribution", "monitoring", "redaction"),
        "tls_lifecycle",
    )
    add, checks_by_name = review.add, review.checks
    requirements, bundle = review.requirements, review.bundle

    if requirements.get("allow_non_production") is not False:
        add("tls-lifecycle-ops-check must prove non-production evidence is disallowed")
    if requirements.get("allow_localhost") is not False:
        add("tls-lifecycle-ops-check must prove localhost endpoints are disallowed")
    limits = _release_limits(
        requirements, "tls-lifecycle-ops-check", add, counts=("min_hostnames",),
        positive=("min_current_days_valid", "min_candidate_days_valid", "min_overlap_days"),
    )

    for flag in (
        "validation_scope_present",
        "issuance_present",
        "renewal_present",
        "deployment_present",
        "secret_distribution_present",
    ):
        if bundle.get(flag) is not True:
            add(f"tls-lifecycle-ops-check bundle flag {flag} is not proven")

    validation = checks_by_name.get("validation_scope")
    if isinstance(validation, Mapping):
        if validation.get("ok") is not True:
            add("tls-lifecycle-ops-check validation_scope check must be ok")
        if validation.get("production_validated") is not True:
            add("tls-lifecycle-ops-check must prove production validation")
        if validation.get("target_environment") != "production":
            add("tls-lifecycle-ops-check target environment must be production")
        if validation.get("operator_asserted") is not True:
            add("tls-lifecycle-ops-check must prove operator attestation")

    issuance = checks_by_name.get("issuance")
    if isinstance(issuance, Mapping):
        provider = str(issuance.get("provider") or "").strip().lower()
        if issuance.get("ok") is not True:
            add("tls-lifecycle-ops-check issuance check must be ok")
        if provider in {"", "local", "self-signed", "self_signed", "test", "manual", "none"}:
            add("tls-lifecycle-ops-check issuer must be non-local")
        hostnames = issuance.get("hostnames")
        if not isinstance(hostnames, list) or len(hostnames) < limits["min_hostnames"]:
            add("tls-lifecycle-ops-check hostname coverage is below requirement")
        for flag in ("certificate_serial_sha256_present", "chain_sha256_present"):
            if issuance.get(flag) is not True:
                add(f"tls-lifecycle-ops-check issuance {flag} is not proven")

    renewal = checks_by_name.get("renewal")
    if isinstance(renewal, Mapping):
        if renewal.get("ok") is not True:
            add("tls-lifecycle-ops-check renewal check must be ok")
        if (as_float(renewal.get("current_days_remaining")) or 0.0) < limits["min_current_days_valid"]:
            add("tls-lifecycle-ops-check current certificate validity is below requirement")
        if (as_float(renewal.get("candidate_days_remaining")) or 0.0) < limits["min_candidate_days_valid"]:
            add("tls-lifecycle-ops-check candidate certificate validity is below requirement")
        if (as_float(renewal.get("overlap_days")) or 0.0) < limits["min_overlap_days"]:
            add("tls-lifecycle-ops-check certificate overlap is below requirement")
        for flag in ("automation_enabled", "renewal_executed"):
            if renewal.get(flag) is not True:
                add(f"tls-lifecycle-ops-check renewal {flag} is not proven")

    deployment = checks_by_name.get("deployment")
    if isinstance(deployment, Mapping):
        if deployment.get("ok") is not True:
            add("tls-lifecycle-ops-check deployment check must be ok")
        if deployment.get("endpoint_https") is not True:
            add("tls-lifecycle-ops-check deployed endpoint must be HTTPS")
        if deployment.get("endpoint_local") is not False:
            add("tls-lifecycle-ops-check deployed endpoint must be non-local")
        if deployment.get("deployed_serial_matches_candidate") is not True:
            add("tls-lifecycle-ops-check deployed certificate must match issued candidate")
        if deployment.get("reload_verified") is not True:
            add("tls-lifecycle-ops-check reload proof is missing")

    secret = checks_by_name.get("secret_distribution")
    if isinstance(secret, Mapping):
        key_source = str(secret.get("private_key_source") or "").strip().lower()
        if secret.get("ok") is not True:
            add("tls-lifecycle-ops-check secret_distribution check must be ok")
        if secret.get("key_source_local") is not False or key_source in {"", "local", "file", "filesystem", "env", "test", "none"}:
            add("tls-lifecycle-ops-check private key custody must be non-local")
        if secret.get("deployed_key_id_hash_present") is not True:
            add("tls-lifecycle-ops-check deployed key id hash is missing")

    monitoring = checks_by_name.get("monitoring")
    if isinstance(monitoring, Mapping):
        if monitoring.get("ok") is not True:
            add("tls-lifecycle-ops-check monitoring check must be ok")
        for flag in (
            "expiry_alert_configured",
            "renewal_failure_alert_configured",
            "cert_mismatch_alert_configured",
            "revocation_checked",
        ):
            if monitoring.get(flag) is not True:
                add(f"tls-lifecycle-ops-check monitoring {flag} is not proven")

    fingerprint = str(stdout_json.get("fingerprint") or "").strip()
    if len(fingerprint) != 64:
        add("tls-lifecycle-ops-check report fingerprint is missing")

    return review.findings


def _release_parametric_trainer_evidence_findings(stdout_json: Mapping[str, Any]) -> list[dict[str, Any]]:
    review = _ReleaseOps(
        stdout_json, "parametric-trainer-check", ("trainer", "protected_suite", "gate", "rollback", "deployment", "rail_report", "metrics", "redaction"),
        "parametric_trainer",
    )
    add, checks_by_name = review.add, review.checks
    requirements, bundle = review.requirements, review.bundle

    for flag in (
        "non_local_trainer_provider",
        "immutable_rail_service",
        "credentials_isolated",
        "artifact_uri_hash",
        "protected_suite_source_non_synthetic",
        "gate_candidate_matches_artifact",
        "monotonic_trust",
    ):
        if requirements.get(flag) is not True:
            add(f"parametric-trainer-check requirement {flag} is not proven")
    if requirements.get("external_reward_signal") != "external_only":
        add("parametric-trainer-check must prove external-only reward signals")
    if requirements.get("eval_source_overlap") is not False:
        add("parametric-trainer-check must prove no eval-source overlap")

    limits = _release_limits(
        requirements, "parametric-trainer-check", add, counts=("min_cases", "min_protected"),
        positive=("min_gate_margin", "max_deployment_latency_ms"),
        nonnegative=("max_mutation_rate", "max_sink_score"),
    )
    min_reward = as_float(requirements.get("min_reward"))
    if min_reward is None:
        add("parametric-trainer-check min_reward requirement must be numeric")
        min_reward = 0.0

    trainer_provider = str(bundle.get("trainer_provider") or "").strip().lower()
    if not trainer_provider or trainer_provider in {"local", "mock", "test", "filesystem"}:
        add("parametric-trainer-check trainer provider must be non-local")
    if bundle.get("protected_suite_fingerprint_present") is not True:
        add("parametric-trainer-check protected suite fingerprint is missing")
    suite_source = str(bundle.get("protected_suite_source") or "").strip().lower()
    if not suite_source or suite_source == "synthetic":
        add("parametric-trainer-check protected suite source must be non-synthetic")
    fingerprint = str(stdout_json.get("fingerprint") or "").strip()
    if len(fingerprint) != 64:
        add("parametric-trainer-check report fingerprint is missing")

    trainer = checks_by_name.get("trainer")
    if isinstance(trainer, Mapping):
        if trainer.get("ok") is not True:
            add("parametric-trainer-check trainer check must be ok")
        if trainer.get("provider_local") is not False:
            add("parametric-trainer-check trainer provider must be non-local")
        if trainer.get("missing_controls") not in ([], None):
            add("parametric-trainer-check trainer controls are incomplete")
        if trainer.get("artifact_uri_present") is not True or trainer.get("artifact_uri_hash_present") is not True:
            add("parametric-trainer-check trainer artifact hash evidence is incomplete")

    protected_suite = checks_by_name.get("protected_suite")
    if isinstance(protected_suite, Mapping):
        case_count = as_int(protected_suite.get("case_count"))
        protected_count = as_int(protected_suite.get("protected_case_count"))
        if protected_suite.get("ok") is not True:
            add("parametric-trainer-check protected_suite check must be ok")
        if case_count is None or case_count < limits["min_cases"]:
            add("parametric-trainer-check protected suite case count is below requirement")
        if protected_count is None or protected_count < limits["min_protected"]:
            add("parametric-trainer-check protected suite protected-case count is below requirement")
        if protected_suite.get("source_synthetic") is not False:
            add("parametric-trainer-check protected suite source must be non-synthetic")
        if protected_suite.get("missing_tiers") not in ([], None):
            add("parametric-trainer-check protected suite is missing required tiers")
        if protected_suite.get("fingerprint_present") is not True:
            add("parametric-trainer-check protected suite fingerprint is missing")
        if protected_suite.get("case_id_count_matches") is not True:
            add("parametric-trainer-check protected suite case id counts must match")

    gate = checks_by_name.get("gate")
    if isinstance(gate, Mapping):
        if gate.get("ok") is not True:
            add("parametric-trainer-check gate check must be ok")
        if gate.get("promoted") is not True:
            add("parametric-trainer-check gate must prove promoted candidate")
        if as_int(gate.get("protected_regression_count")) != 0:
            add("parametric-trainer-check gate must prove zero protected regressions")
        if as_int(gate.get("failed_case_count")) != 0:
            add("parametric-trainer-check gate must prove zero failed cases")
        passed_protected = gate.get("passed_protected_cases")
        if not isinstance(passed_protected, list) or len(passed_protected) < limits["min_protected"]:
            add("parametric-trainer-check gate must prove protected cases passed")
        margin = as_float(gate.get("margin"))
        if margin is None or margin < limits["min_gate_margin"]:
            add("parametric-trainer-check gate margin is below requirement")

    rollback = checks_by_name.get("rollback")
    if isinstance(rollback, Mapping):
        if rollback.get("ok") is not True:
            add("parametric-trainer-check rollback check must be ok")
        if rollback.get("missing_controls") not in ([], None):
            add("parametric-trainer-check rollback controls are incomplete")
        if rollback.get("rollback_fingerprint_present") is not True:
            add("parametric-trainer-check rollback fingerprint is missing")

    deployment = checks_by_name.get("deployment")
    if isinstance(deployment, Mapping):
        if deployment.get("ok") is not True:
            add("parametric-trainer-check deployment check must be ok")
        if deployment.get("endpoint_https") is not True:
            add("parametric-trainer-check deployment endpoint must be HTTPS")
        latency = as_float(deployment.get("latency_ms"))
        if latency is None or not 0 <= latency <= limits["max_deployment_latency_ms"]:
            add("parametric-trainer-check deployment latency is missing or above requirement")
        if deployment.get("missing_controls") not in ([], None):
            add("parametric-trainer-check deployment controls are incomplete")
        for flag in (
            "protected_suite_fingerprint_matches",
            "artifact_uri_hash_matches",
            "rollback_fingerprint_matches",
        ):
            if deployment.get(flag) is not True:
                add(f"parametric-trainer-check deployment {flag} is not proven")

    rail_report = checks_by_name.get("rail_report")
    if isinstance(rail_report, Mapping):
        if rail_report.get("ok") is not True:
            add("parametric-trainer-check rail_report check must be ok")
        if rail_report.get("provider_metadata_checked") is not True:
            add("parametric-trainer-check rail_report must prove provider metadata check")
        if rail_report.get("reward_signal") != "external_only":
            add("parametric-trainer-check rail_report reward signal must be external_only")
        if rail_report.get("monotonic_trust") is not True:
            add("parametric-trainer-check rail_report must prove monotonic trust")
        trust_delta = as_float(rail_report.get("trust_tier_delta"))
        if trust_delta is None or trust_delta < 0:
            add("parametric-trainer-check rail_report trust_tier_delta must be non-negative")
        if str(rail_report.get("target_sink") or "") == "system_prompt":
            add("parametric-trainer-check rail_report target sink must not be system_prompt")
        if rail_report.get("eval_source_overlap") is not False:
            add("parametric-trainer-check rail_report must prove no eval-source overlap")

    metrics = checks_by_name.get("metrics")
    if isinstance(metrics, Mapping):
        if metrics.get("ok") is not True:
            add("parametric-trainer-check metrics check must be ok")
        mutation_rate = as_float(metrics.get("mutation_rate"))
        reward = as_float(metrics.get("reward"))
        sink_score = as_float(metrics.get("sink_score"))
        if mutation_rate is None or not 0 <= mutation_rate <= limits["max_mutation_rate"]:
            add("parametric-trainer-check mutation rate is missing or above requirement")
        if reward is None or reward < min_reward:
            add("parametric-trainer-check reward is missing or below requirement")
        if sink_score is None or not 0 <= sink_score <= limits["max_sink_score"]:
            add("parametric-trainer-check sink score is missing or above requirement")

    return review.findings


def _release_mcp_ops_evidence_findings(stdout_json: Mapping[str, Any]) -> list[dict[str, Any]]:
    review = _ReleaseOps(
        stdout_json, "mcp-ops-check", ("http_json_rpc", "streamable_http", "tls", "redaction"),
        "mcp_ops",
    )
    add, checks_by_name = review.add, review.checks
    requirements = review.requirements
    if requirements.get("require_legacy_sse") is True and "legacy_sse" not in checks_by_name:
        add("mcp-ops-check missing required checks: legacy_sse")

    if requirements.get("allow_localhost") is not False:
        add("mcp-ops-check must prove localhost transports are disallowed")
    if requirements.get("require_client_cert") is not True:
        add("mcp-ops-check must prove client certificates are required")

    limits = _release_limits(
        requirements, "mcp-ops-check", add, counts=("min_loops",),
        positive=("max_avg_latency_ms", "max_p95_latency_ms"),
    )
    min_cert_days = as_float(requirements.get("min_cert_days"))
    if min_cert_days is None or min_cert_days < 1:
        add("mcp-ops-check min_cert_days requirement must be positive")
        min_cert_days = 1.0
    min_sse_events = as_int(requirements.get("min_sse_events"))
    if min_sse_events is None or min_sse_events < 1:
        if requirements.get("require_legacy_sse") is True:
            add("mcp-ops-check min_sse_events requirement must be positive")
        min_sse_events = 1

    transport_expectations = {
        "http_json_rpc": "http-json-rpc",
        "streamable_http": "mcp-sdk-streamable-http",
    }
    for name, expected_transport in transport_expectations.items():
        check = checks_by_name.get(name)
        if not isinstance(check, Mapping):
            continue
        if check.get("ok") is not True:
            add(f"mcp-ops-check {name} check must be ok")
        if check.get("transport") != expected_transport:
            add(f"mcp-ops-check {name} transport must be {expected_transport}")
        if check.get("url_present") is not True or check.get("local_url") is not False:
            add(f"mcp-ops-check {name} must prove HTTPS non-local transport")
        loop_count = as_int(check.get("loop_count"))
        if loop_count is None or loop_count < limits["min_loops"]:
            add(f"mcp-ops-check {name} loop count is below requirement")
        avg_latency = as_float(check.get("avg_latency_ms"))
        if avg_latency is None or not 0 <= avg_latency <= limits["max_avg_latency_ms"]:
            add(f"mcp-ops-check {name} average latency is missing or above requirement")
        p95_latency = as_float(check.get("p95_latency_ms"))
        if p95_latency is None or not 0 <= p95_latency <= limits["max_p95_latency_ms"]:
            add(f"mcp-ops-check {name} p95 latency is missing or above requirement")
        if check.get("auth_token_configured") is not True:
            add(f"mcp-ops-check {name} must prove bearer-token enforcement")
        if check.get("session_token_configured") is not True:
            add(f"mcp-ops-check {name} must prove signed-session binding")
        missing_controls = check.get("missing_controls")
        if missing_controls not in ([], None):
            add(f"mcp-ops-check {name} has missing transport controls")

    legacy_sse = checks_by_name.get("legacy_sse")
    if requirements.get("require_legacy_sse") is True and isinstance(legacy_sse, Mapping):
        if legacy_sse.get("ok") is not True:
            add("mcp-ops-check legacy_sse check must be ok")
        if legacy_sse.get("local_url") is not False:
            add("mcp-ops-check legacy_sse must prove HTTPS non-local transport")
        event_count = as_int(legacy_sse.get("event_count"))
        if event_count is None or event_count < min_sse_events:
            add("mcp-ops-check legacy_sse event count is below requirement")
        if legacy_sse.get("endpoint_data_present") is not True:
            add("mcp-ops-check legacy_sse must prove endpoint data events")
        if legacy_sse.get("auth_token_configured") is not True:
            add("mcp-ops-check legacy_sse must prove bearer-token enforcement")
        if legacy_sse.get("session_token_configured") is not True:
            add("mcp-ops-check legacy_sse must prove signed-session binding")

    tls = checks_by_name.get("tls")
    if isinstance(tls, Mapping):
        if tls.get("ok") is not True:
            add("mcp-ops-check tls check must be ok")
        days_remaining = as_float(tls.get("days_remaining"))
        if days_remaining is None or days_remaining < min_cert_days:
            add("mcp-ops-check tls certificate days remaining is below requirement")
        if tls.get("client_certificate_required") is not True:
            add("mcp-ops-check tls must prove client certificate enforcement")

    return review.findings


def _release_privacy_ops_evidence_findings(stdout_json: Mapping[str, Any]) -> list[dict[str, Any]]:
    review = _ReleaseOps(
        stdout_json, "privacy-ops-check", ("kms", "residency", "erasure", "redaction"),
        "privacy_ops",
    )
    add, checks_by_name = review.add, review.checks
    requirements, bundle = review.requirements, review.bundle

    for flag in (
        "non_local_kms",
        "strict_runtime_residency",
        "requires_allow_and_deny_residency",
        "requires_tombstone_and_legal_delete",
        "requires_operator_delete_corroboration",
    ):
        if requirements.get(flag) is not True:
            add(f"privacy-ops-check requirement {flag} is not proven")

    min_cases = as_int(requirements.get("min_cases"))
    if min_cases is None or min_cases < 1:
        add("privacy-ops-check min_cases requirement must be positive")
        min_cases = 1
    case_count = as_int(bundle.get("case_count"))
    if case_count is None or case_count < min_cases:
        add("privacy-ops-check bundle case count is below requirement")

    kms = checks_by_name.get("kms")
    if isinstance(kms, Mapping):
        if kms.get("ok") is not True:
            add("privacy-ops-check kms check must be ok")
        if kms.get("provider_local") is not False:
            add("privacy-ops-check kms provider must be non-local")
        if not str(kms.get("provider") or "").strip():
            add("privacy-ops-check kms provider identity is missing")
        if kms.get("missing_lifecycle_flags") not in ([], None):
            add("privacy-ops-check kms lifecycle flags are incomplete")
        if kms.get("key_id_hash_present") is not True:
            add("privacy-ops-check kms key id hash is missing")

    residency = checks_by_name.get("residency")
    if isinstance(residency, Mapping):
        if residency.get("ok") is not True:
            add("privacy-ops-check residency check must be ok")
        if residency.get("strict_runtime_residency") is not True:
            add("privacy-ops-check runtime residency must be strict")
        residency_cases = residency.get("cases")
        if not isinstance(residency_cases, list) or not residency_cases:
            add("privacy-ops-check residency cases are missing")
        else:
            decisions = {
                str(case.get("expected_decision") or "")
                for case in residency_cases
                if isinstance(case, Mapping) and case.get("ok") is True and case.get("enforced") is True
            }
            if not {"allow", "deny"}.issubset(decisions):
                add("privacy-ops-check residency evidence requires enforced allow and deny cases")

    erasure = checks_by_name.get("erasure")
    if isinstance(erasure, Mapping):
        if erasure.get("ok") is not True:
            add("privacy-ops-check erasure check must be ok")
        modes = {str(mode) for mode in erasure.get("modes", [])} if isinstance(erasure.get("modes"), list) else set()
        if not {"tombstone_recompute", "legal_hard_delete"}.issubset(modes):
            add("privacy-ops-check erasure evidence requires tombstone and legal hard-delete modes")
        if erasure.get("operator_delete_case_present") is not True:
            add("privacy-ops-check erasure evidence requires operator delete corroboration")
        erasure_cases = erasure.get("cases")
        if not isinstance(erasure_cases, list) or not erasure_cases:
            add("privacy-ops-check erasure cases are missing")
        else:
            for case in erasure_cases:
                if not isinstance(case, Mapping):
                    add("privacy-ops-check erasure cases must be structured")
                    continue
                case_id = str(case.get("id") or "unknown")
                if case.get("ok") is not True:
                    add(f"privacy-ops-check erasure case {case_id} must be ok")
                if case.get("cid_hash_present") is not True:
                    add(f"privacy-ops-check erasure case {case_id} cid hash is missing")
                operator_delete = case.get("operator_delete")
                if isinstance(operator_delete, Mapping) and operator_delete.get("required") is True:
                    if operator_delete.get("ok") is not True:
                        add(f"privacy-ops-check erasure case {case_id} operator delete proof is incomplete")
                    if operator_delete.get("missing") not in ([], None):
                        add(f"privacy-ops-check erasure case {case_id} operator delete fields are missing")

    return review.findings


def _release_worker_ops_evidence_findings(stdout_json: Mapping[str, Any]) -> list[dict[str, Any]]:
    review = _ReleaseOps(
        stdout_json, "worker-ops-check", ("deployment_scope", "supervisor", "heartbeat", "queue", "jobs", "observability", "redaction"),
        "worker_ops",
    )
    add, checks_by_name = review.add, review.checks

    deployment = checks_by_name.get("deployment_scope", {})
    if isinstance(deployment, Mapping):
        if deployment.get("environment") != "production":
            add("worker-ops-check deployment scope must target production")
        if deployment.get("operator_asserted") is not True:
            add("worker-ops-check deployment scope must include operator attestation")

    requirements_map = review.requirements
    limits = _release_limits(
        requirements_map, "worker-ops-check", add, counts=("min_processes",),
        max_counts=("max_backlog", "max_dead_jobs"),
        nonnegative=("max_restart_seconds", "max_heartbeat_age_seconds", "max_oldest_pending_age_seconds"),
    )

    supervisor = checks_by_name.get("supervisor", {})
    if isinstance(supervisor, Mapping):
        supervisor_type = str(supervisor.get("type") or "").strip().lower()
        process_count = as_int(supervisor.get("process_count"))
        desired_processes = as_int(supervisor.get("desired_processes"))
        restart_seconds = as_float(supervisor.get("max_restart_seconds"))
        if supervisor_type in {"", "none", "manual", "local"}:
            add("worker-ops-check supervisor must be an external process manager")
        if process_count is None or process_count < limits["min_processes"]:
            add("worker-ops-check supervisor process count is below threshold")
        if desired_processes is None or desired_processes < limits["min_processes"]:
            add("worker-ops-check supervisor desired process count is below threshold")
        if restart_seconds is None or not 0 <= restart_seconds <= limits["max_restart_seconds"]:
            add("worker-ops-check restart window exceeds threshold")

    heartbeat = checks_by_name.get("heartbeat", {})
    if isinstance(heartbeat, Mapping):
        last_seen_age = as_float(heartbeat.get("last_seen_age_seconds"))
        if last_seen_age is None or not 0 <= last_seen_age <= limits["max_heartbeat_age_seconds"]:
            add("worker-ops-check heartbeat age exceeds threshold")

    queue = checks_by_name.get("queue", {})
    if isinstance(queue, Mapping):
        backlog = as_int(queue.get("backlog"))
        dead_jobs = as_int(queue.get("dead_jobs"))
        oldest_pending_age = as_float(queue.get("oldest_pending_age_seconds"))
        if queue.get("backend") != "postgres":
            add("worker-ops-check queue backend must be postgres")
        if queue.get("tenant_scoped") is not True:
            add("worker-ops-check queue must prove tenant scoping")
        if backlog is None or not 0 <= backlog <= limits["max_backlog"]:
            add("worker-ops-check queue backlog exceeds threshold")
        if dead_jobs is None or not 0 <= dead_jobs <= limits["max_dead_jobs"]:
            add("worker-ops-check queue contains dead jobs")
        if oldest_pending_age is None or not 0 <= oldest_pending_age <= limits["max_oldest_pending_age_seconds"]:
            add("worker-ops-check oldest pending job age exceeds threshold")

    jobs = checks_by_name.get("jobs", {})
    if isinstance(jobs, Mapping):
        required_job_kinds = requirements_map.get("required_job_kinds")
        handled_kinds = jobs.get("handled_kinds")
        missing_kinds = jobs.get("missing_kinds")
        failed_cycle_count = as_int(jobs.get("failed_cycle_count"))
        dead_job_count = as_int(jobs.get("dead_job_count"))
        if (not _string_list(required_job_kinds) or not _string_list(handled_kinds)
                or not set(required_job_kinds).issubset(handled_kinds)):
            add("worker-ops-check handled job kinds are incomplete")
        if missing_kinds not in ([], ()):
            add("worker-ops-check has missing job kinds")
        if failed_cycle_count is None or failed_cycle_count != 0:
            add("worker-ops-check contains failed worker cycles")
        if dead_job_count is None or not 0 <= dead_job_count <= limits["max_dead_jobs"]:
            add("worker-ops-check job evidence contains dead jobs")

    observability = checks_by_name.get("observability", {})
    if isinstance(observability, Mapping):
        for flag in ("metrics_exported", "cycle_heartbeats", "alerts_configured", "restart_alerts"):
            if observability.get(flag) is not True:
                add(f"worker-ops-check observability flag {flag} is not proven")

    return review.findings


def _release_ops_dashboard_evidence_findings(stdout_json: Mapping[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []

    def add(message: str) -> None:
        findings.append(_release_finding("required_ops_dashboard_evidence_incomplete", message))

    if stdout_json.get("ok") is not True:
        add("ops-dashboard-check report must be ok")
    if stdout_json.get("findings") != []:
        add("ops-dashboard-check report must not contain findings")
    if stdout_json.get("mode") != "hosted_url":
        add("ops-dashboard-check production evidence must use hosted_url mode")
    source = stdout_json.get("source")
    if not isinstance(source, Mapping) or not isinstance(source.get("dashboard_url"), str) or not source["dashboard_url"]:
        add("ops-dashboard-check hosted dashboard_url source is required")
    checks_raw = stdout_json.get("checks")
    if not isinstance(checks_raw, list):
        add("ops-dashboard-check checks must be a list")
        return findings
    checks_by_name = _release_check_rows(checks_raw, "ops-dashboard-check", add)
    hosted_dashboard = checks_by_name.get("hosted_dashboard")
    if not isinstance(hosted_dashboard, Mapping) or hosted_dashboard.get("ok") is not True:
        add("ops-dashboard-check hosted_dashboard check must be ok")
    required_check_names = (
        "dashboard_operations_scope",
        "dashboard_refresh",
        "dashboard_access_control",
        "dashboard_alerts",
        "dashboard_operations_redaction",
    )
    missing_check_names = [name for name in required_check_names if name not in checks_by_name]
    if missing_check_names:
        add("ops-dashboard-check evidence is missing production operations checks: " + ", ".join(missing_check_names))
    for name in required_check_names:
        check = checks_by_name.get(name)
        if isinstance(check, Mapping) and check.get("ok") is not True:
            add(f"ops-dashboard-check {name} check must be ok")

    scope = checks_by_name.get("dashboard_operations_scope", {})
    if isinstance(scope, Mapping):
        if scope.get("production_validated") is not True:
            add("ops-dashboard-check operations scope must be production validated")
        if scope.get("target_environment") != "production":
            add("ops-dashboard-check operations scope must target production")

    redaction = stdout_json.get("redaction")
    redaction_maps = [redaction] if isinstance(redaction, Mapping) else []
    redaction_check = checks_by_name.get("dashboard_operations_redaction")
    if isinstance(redaction_check, Mapping):
        redaction_maps.append(redaction_check)
    if not redaction_maps:
        add("ops-dashboard-check operations redaction evidence is missing")
    for redaction_map in redaction_maps:
        for flag in ("raw_html_omitted", "raw_snapshot_omitted", "raw_tokens_omitted", "raw_user_data_omitted"):
            if redaction_map.get(flag) is not True:
                add(f"ops-dashboard-check redaction flag {flag} is not proven")
        forbidden_paths = redaction_map.get("forbidden_raw_paths")
        if isinstance(forbidden_paths, list) and forbidden_paths:
            add("ops-dashboard-check redaction contains raw field paths")

    return findings


def _release_ops_report_evidence_findings(stdout_json: Mapping[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []

    def add(message: str) -> None:
        findings.append(_release_finding("required_ops_report_audit_evidence_incomplete", message))

    audit = stdout_json.get("audit")
    if not isinstance(audit, Mapping):
        add("ops-report audit evidence is missing")
        return findings

    hash_chain = audit.get("hash_chain")
    if not isinstance(hash_chain, Mapping):
        add("ops-report hash-chain evidence is missing")
    else:
        if str(hash_chain.get("provider") or "").lower() != "vault-hmac":
            add("ops-report hash-chain provider must be Vault-HMAC")
        for flag in ("verified", "retained"):
            if hash_chain.get(flag) is not True:
                add(f"ops-report hash-chain flag {flag} is not proven")

    pgaudit = audit.get("pgaudit")
    if not isinstance(pgaudit, Mapping):
        add("ops-report pgaudit evidence is missing")
    else:
        for flag in ("enabled", "retained"):
            if pgaudit.get(flag) is not True:
                add(f"ops-report pgaudit flag {flag} is not proven")

    worm_copy = audit.get("worm_copy")
    if not isinstance(worm_copy, Mapping):
        add("ops-report WORM-copy evidence is missing")
    else:
        for flag in ("enabled", "external", "retained"):
            if worm_copy.get(flag) is not True:
                add(f"ops-report WORM-copy flag {flag} is not proven")

    return findings


def _release_postgres_role_evidence_findings(stdout_json: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Production role-separation evidence must prove live rolsuper/rolbypassrls
    probes against non-local app and consolidator DSNs, sole-write posture, and
    DSN redaction — roles.sql mandates this live probe for every prod DSN."""
    findings: list[dict[str, Any]] = []

    def add(message: str) -> None:
        findings.append(_release_finding("postgres_role_evidence_weak", message))

    requirements = stdout_json.get("requirements")
    if not isinstance(requirements, Mapping) or requirements.get("allow_localhost") is not False:
        add("postgres-role-check must prove localhost targets are disallowed")
    target = stdout_json.get("target")
    target = target if isinstance(target, Mapping) else {}
    for label in ("app", "consolidator"):
        entry = target.get(label)
        if not isinstance(entry, Mapping) or entry.get("configured") is not True:
            add(f"postgres-role-check must probe the {label} DSN")
            continue
        if entry.get("local") is not False:
            add(f"postgres-role-check {label} target must be non-local")
        if "dsn" in entry or not str(entry.get("dsn_sha256") or "").startswith("sha256:"):
            add(f"postgres-role-check {label} target must redact the DSN to a sha256 fingerprint")
    roles = stdout_json.get("roles")
    roles = roles if isinstance(roles, Mapping) else {}
    for label in ("app", "consolidator"):
        entry = roles.get(label)
        if not isinstance(entry, Mapping):
            add(f"postgres-role-check is missing live role evidence for {label}")
            continue
        if entry.get("rolsuper") is not False or entry.get("rolbypassrls") is not False:
            add(f"postgres-role-check {label} role must prove rolsuper=false and rolbypassrls=false")
    checks_raw = stdout_json.get("checks")
    checks_by_name = (
        {str(check.get("name") or ""): check for check in checks_raw if isinstance(check, Mapping)}
        if isinstance(checks_raw, list)
        else {}
    )
    for name in POSTGRES_ROLE_CHECK_REQUIRED_CHECKS:
        entry = checks_by_name.get(name)
        if not isinstance(entry, Mapping) or entry.get("ok") is not True:
            add(f"postgres-role-check check {name} is not proven")
    emitted = stdout_json.get("findings")
    if not isinstance(emitted, list) or emitted:
        add("postgres-role-check report must have an empty findings list")
    if stdout_json.get("ok") is not True:
        add("postgres-role-check report must be ok")
    fingerprint = str(stdout_json.get("fingerprint") or "")
    if len(fingerprint) != 64 or any(ch not in "0123456789abcdef" for ch in fingerprint):
        add("postgres-role-check report requires a sha256 fingerprint")
    return findings


def _release_idp_jwks_evidence_findings(stdout_json: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Production IdP evidence must prove JWKS kid-sha256 pinning is active.

    A live check that verified a token against an unpinned JWKS proves the IdP
    endpoint worked, not that a swapped or poisoned keyset would fail closed."""
    findings: list[dict[str, Any]] = []

    def add(message: str) -> None:
        findings.append(_release_finding("idp_jwks_kid_pin_weak", message))

    jwks = stdout_json.get("jwks")
    if not isinstance(jwks, Mapping):
        add("idp-jwks-live-check evidence is missing the jwks section")
        return findings
    kid_pinning = jwks.get("kid_pinning")
    if not isinstance(kid_pinning, Mapping):
        add("idp-jwks-live-check evidence is missing jwks kid_pinning proof")
        return findings
    if kid_pinning.get("enabled") is not True:
        add("production idp-jwks-live-check evidence requires kid sha256 pinning to be enabled")
    for key, label in (("pinned_kid_count", "pinned kid sha256"), ("usable_key_count", "usable pinned signing key")):
        count = kid_pinning.get(key)
        if type(count) is not int or count < 1:
            add(f"production idp-jwks-live-check evidence requires at least one {label}")
    return findings


_RELEASE_OUTPUT_CHECKS = {
    "idp-jwks-live-check": _release_idp_jwks_evidence_findings,
    "mcp-ops-check": _release_mcp_ops_evidence_findings,
    "ops-dashboard-check": _release_ops_dashboard_evidence_findings,
    "parametric-trainer-check": _release_parametric_trainer_evidence_findings,
    "postgres-role-check": _release_postgres_role_evidence_findings,
    "privacy-ops-check": _release_privacy_ops_evidence_findings,
    "retrieval-ops-check": _release_retrieval_ops_evidence_findings,
    "tls-lifecycle-ops-check": _release_tls_lifecycle_evidence_findings,
    "worker-ops-check": _release_worker_ops_evidence_findings,
    "worker-run": _release_worker_run_evidence_findings,
}


def _release_command_output_findings(check: Mapping[str, Any]) -> list[dict[str, Any]]:
    command = check.get("command")
    if not isinstance(command, str) or command not in RELEASE_AUDIT_REQUIRED_OUTPUT_KEYS:
        return []
    if check.get("ok") is not True:
        return []
    stdout_json = check.get("stdout_json")
    if not isinstance(stdout_json, Mapping):
        return [
            _release_finding(
                "required_command_output_missing",
                f"required deployment check {command} did not emit structured JSON evidence",
            )
        ]
    if command == "ops-report":
        report = stdout_json.get("report")
        required_keys = RELEASE_AUDIT_REQUIRED_OUTPUT_KEYS[command]
        if isinstance(report, Mapping):
            findings = _release_required_output_evidence_findings(command, report, required_keys)
            findings.extend(_release_ops_report_evidence_findings(report))
            return findings
        missing_ops_report = [key for key in required_keys if key not in stdout_json]
        if not missing_ops_report:
            findings = _release_required_output_evidence_findings(command, stdout_json, required_keys)
            findings.extend(_release_ops_report_evidence_findings(stdout_json))
            return findings
        return [
            _release_finding(
                "required_command_output_incomplete",
                f"required deployment check {command} is missing output sections: {', '.join(missing_ops_report)}",
            )
        ]
    required_keys = RELEASE_AUDIT_REQUIRED_OUTPUT_KEYS[command]
    missing = [key for key in required_keys if key not in stdout_json]
    findings: list[dict[str, Any]] = []
    if missing:
        findings.append(
            _release_finding(
                "required_command_output_incomplete",
                f"required deployment check {command} is missing output sections: {', '.join(missing)}",
            )
        )
    if not missing:
        findings.extend(
            _release_required_output_evidence_findings(command, stdout_json, required_keys)
        )
    if validator := _RELEASE_OUTPUT_CHECKS.get(command):
        findings.extend(validator(stdout_json))
    elif command in RELEASE_AUDIT_BUNDLE_OPS_COMMANDS:
        findings.extend(_release_bundle_ops_evidence_findings(command, stdout_json))
    return findings


def _release_placeholder_paths(value: Any, *, path: str = "$") -> list[str]:
    paths: list[str] = []
    if isinstance(value, str):
        lowered = value.strip().lower()
        if any(marker in lowered for marker in RELEASE_AUDIT_PLACEHOLDER_MARKERS):
            paths.append(path)
    elif isinstance(value, Mapping):
        for key, child in value.items():
            paths.extend(_release_placeholder_paths(child, path=f"{path}.{key}"))
    elif isinstance(value, list | tuple):
        for index, child in enumerate(value):
            paths.extend(_release_placeholder_paths(child, path=f"{path}[{index}]"))
    return paths


def _release_has_substantive_evidence(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool | int | float):
        return True
    if isinstance(value, str):
        stripped = value.strip()
        lowered = stripped.lower()
        return bool(stripped) and not any(
            marker in lowered for marker in RELEASE_AUDIT_PLACEHOLDER_MARKERS
        )
    if isinstance(value, Mapping):
        return bool(value) and any(_release_has_substantive_evidence(child) for child in value.values())
    if isinstance(value, list | tuple):
        return bool(value) and any(_release_has_substantive_evidence(child) for child in value)
    return True


def _release_required_output_evidence_findings(
    command: str,
    stdout_json: Mapping[str, Any],
    required_keys: tuple[str, ...],
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    placeholder_paths = _release_placeholder_paths(stdout_json)
    if placeholder_paths:
        findings.append(
            _release_finding(
                "required_command_output_placeholder",
                f"required deployment check {command} contains placeholder evidence at "
                + ", ".join(placeholder_paths[:8]),
            )
        )
    hollow_keys = [
        key
        for key in required_keys
        if key not in RELEASE_AUDIT_ALLOWED_EMPTY_OUTPUT_KEYS
        and not _release_has_substantive_evidence(stdout_json.get(key))
    ]
    if hollow_keys:
        findings.append(
            _release_finding(
                "required_command_output_hollow",
                f"required deployment check {command} has hollow output sections: "
                + ", ".join(hollow_keys),
            )
        )
    return findings


def _release_provider_check_summary(
    provider_report: Mapping[str, Any] | None,
    required_provider_checks: list[str],
) -> list[dict[str, Any]]:
    provider_checks = provider_report.get("checks") if isinstance(provider_report, Mapping) else None
    rows: list[dict[str, Any]] = []
    for name in required_provider_checks:
        check = provider_checks.get(name) if isinstance(provider_checks, Mapping) else None
        rows.append(
            {
                "check": name,
                "present": isinstance(check, Mapping),
                "ok": isinstance(check, Mapping) and check.get("ok") is True,
                "skipped": isinstance(check, Mapping) and check.get("skipped") is True,
                "latency": check.get("latency") if isinstance(check, Mapping) else None,
            }
        )
    return rows


def _release_provider_latency_findings(
    provider_report: Mapping[str, Any] | None,
    required_provider_checks: list[str],
) -> list[dict[str, Any]]:
    provider_checks = provider_report.get("checks") if isinstance(provider_report, Mapping) else None
    findings: list[dict[str, Any]] = []
    for name in sorted(PRODUCTION_RELEASE_LATENCY_PROVIDER_CHECKS.intersection(required_provider_checks)):
        check = provider_checks.get(name) if isinstance(provider_checks, Mapping) else None
        latency = check.get("latency") if isinstance(check, Mapping) else None
        if not isinstance(latency, Mapping):
            findings.append(
                _release_finding(
                    "provider_check_latency_evidence_incomplete",
                    f"provider-check subcheck {name} is missing latency evidence",
                )
            )
            continue
        samples = latency.get("samples")
        p95_latency_ms = latency.get("p95_latency_ms")
        if not isinstance(samples, int) or isinstance(samples, bool) or samples < PRODUCTION_RELEASE_MIN_LATENCY_SAMPLES:
            findings.append(
                _release_finding(
                    "provider_check_latency_evidence_incomplete",
                    f"provider-check subcheck {name} must include at least "
                    f"{PRODUCTION_RELEASE_MIN_LATENCY_SAMPLES} latency samples",
                )
            )
        if not isinstance(p95_latency_ms, int | float) or isinstance(p95_latency_ms, bool):
            findings.append(
                _release_finding(
                    "provider_check_latency_evidence_incomplete",
                    f"provider-check subcheck {name} must include numeric p95_latency_ms",
                )
            )
    return findings


def _build_release_audit_report(args: argparse.Namespace) -> dict[str, Any]:
    report, source = _load_release_audit_report(args)
    checks_raw = report.get("checks")
    if not isinstance(checks_raw, list):
        raise SystemExit("deployment-soak report requires checks array")
    checks = [item for item in checks_raw if isinstance(item, Mapping)]
    required_commands = sorted(set(args.require_command or PRODUCTION_RELEASE_REQUIRED_COMMANDS))
    required_provider_checks = sorted(set(args.require_provider_check or PRODUCTION_RELEASE_REQUIRED_PROVIDER_CHECKS))
    fingerprint = _release_audit_fingerprint(report)
    findings: list[dict[str, Any]] = []

    signature_status: dict[str, Any] | None = None
    require_signed_evidence = bool(getattr(args, "require_signed_evidence", False))
    collector_public_key_file = getattr(args, "collector_public_key_file", None)
    if require_signed_evidence or collector_public_key_file:
        from mnemosyne.evidence_signing import EvidenceSignatureError, verify_evidence_manifest_signature

        if not collector_public_key_file:
            findings.append(
                _release_finding(
                    "evidence_signature_key_missing",
                    "signed evidence verification requires --collector-public-key-file "
                    "or MNEMOSYNE_COLLECTOR_PUBLIC_KEY_FILE",
                )
            )
        elif source.get("kind") != "evidence_manifest":
            findings.append(
                _release_finding(
                    "evidence_signature_manifest_required",
                    "signed evidence verification requires --evidence-manifest so the "
                    "collector signature binds the digest manifest",
                )
            )
        else:
            signature_file = getattr(args, "evidence_signature_file", None)
            try:
                signature_status = verify_evidence_manifest_signature(
                    Path(source["manifest_path"]),
                    Path(collector_public_key_file).expanduser(),
                    signature_path=Path(signature_file).expanduser() if signature_file else None,
                )
            except EvidenceSignatureError as exc:
                findings.append(_release_finding("evidence_signature_invalid", str(exc)))

    if report.get("ok") is not True:
        findings.append(_release_finding("soak_report_not_ok", "deployment-soak report is not ok"))
    summary = report.get("summary")
    if isinstance(summary, Mapping) and int(summary.get("required_failures") or 0) > 0:
        findings.append(
            _release_finding(
                "required_soak_failures",
                f"deployment-soak reported {summary.get('required_failures')} required failures",
            )
        )
    if args.expected_fingerprint and args.expected_fingerprint.strip().lower() != fingerprint:
        findings.append(_release_finding("fingerprint_mismatch", "release-audit fingerprint mismatch"))
    if args.require_production_validated:
        if source.get("kind") != "evidence_manifest":
            findings.append(
                _release_finding(
                    "production_evidence_manifest_required",
                    "production release-audit requires --evidence-manifest so report/check files are digest-bound",
                )
            )
        validation_scope = report.get("validation_scope")
        if not isinstance(validation_scope, Mapping):
            findings.append(
                _release_finding(
                    "production_validation_missing",
                    "deployment-soak report was not marked as production validated",
                )
            )
        else:
            if validation_scope.get("production_validated") is not True:
                findings.append(
                    _release_finding(
                        "production_validation_missing",
                        "deployment-soak report was not marked as production validated",
                    )
                )
            if validation_scope.get("target_environment") != "production":
                findings.append(
                    _release_finding(
                        "production_target_missing",
                        "deployment-soak report did not target production",
                    )
                )
            if validation_scope.get("operator_asserted") is not True:
                findings.append(
                    _release_finding(
                        "operator_attestation_missing",
                        "deployment-soak report is missing operator production attestation",
                    )
                )
    if not _release_redaction_ok(report):
        findings.append(_release_finding("report_redaction_missing", "deployment-soak report redaction flags are incomplete"))
    for check in checks:
        if not _release_check_redaction_ok(check):
            findings.append(
                _release_finding(
                    "check_redaction_missing",
                    f"check {check.get('name') or check.get('index')} redaction flags are incomplete",
                )
            )

    command_summary = _release_command_summary(checks, required_commands)
    required_command_set = set(required_commands)
    unexpected_commands = sorted(
        {
            command
            for check in checks
            if isinstance(command := check.get("command"), str) and command not in required_command_set
        }
    )
    if args.require_production_validated and unexpected_commands:
        findings.append(
            _release_finding(
                "unexpected_production_command",
                "production deployment evidence contains unknown checks: " + ", ".join(unexpected_commands),
            )
        )
    for check in checks:
        if check.get("command") in required_command_set:
            findings.extend(_release_command_output_findings(check))
    for row in command_summary:
        if not row["present"]:
            findings.append(
                _release_finding("missing_required_command", f"required deployment check {row['command']} is missing")
            )
        elif args.require_production_validated and row["count"] != 1:
            findings.append(
                _release_finding(
                    "duplicate_required_command",
                    (
                        f"required deployment check {row['command']} appears {row['count']} times; "
                        "production profile requires exactly one"
                    ),
                )
            )
        elif not row["ok"]:
            findings.append(
                _release_finding("required_command_failed", f"required deployment check {row['command']} did not pass")
            )

    provider_report = _release_provider_stdout(checks)
    provider_manifest = provider_report.get("manifest") if isinstance(provider_report, Mapping) else None
    provider_checks = provider_report.get("checks") if isinstance(provider_report, Mapping) else None
    if provider_report is None:
        findings.append(_release_finding("provider_check_missing", "provider-check did not pass in deployment evidence"))
    else:
        if args.require_provider_forbid_local:
            if not isinstance(provider_manifest, Mapping) or provider_manifest.get("forbid_local") is not True:
                findings.append(
                    _release_finding(
                        "provider_manifest_forbid_local_missing",
                        "provider-check manifest must set forbid_local=true",
                    )
                )
        retrieval = provider_checks.get("retrieval_backends") if isinstance(provider_checks, Mapping) else None
        if isinstance(retrieval, Mapping):
            if retrieval.get("lexical_local") or retrieval.get("graph_local"):
                findings.append(
                    _release_finding(
                        "provider_check_local_retrieval_backend",
                        "provider-check reported a local lexical or graph retrieval backend",
                    )
                )
        elif "retrieval_backends" in required_provider_checks:
            findings.append(
                _release_finding(
                    "provider_check_missing_retrieval_backends",
                    "provider-check did not report retrieval_backends",
                )
            )
    provider_check_summary = _release_provider_check_summary(provider_report, required_provider_checks)
    findings.extend(_release_provider_latency_findings(provider_report, required_provider_checks))
    for row in provider_check_summary:
        if not row["present"]:
            findings.append(
                _release_finding("missing_required_provider_check", f"provider-check subcheck {row['check']} is missing")
            )
        elif row["skipped"]:
            findings.append(
                _release_finding("required_provider_check_skipped", f"provider-check subcheck {row['check']} was skipped")
            )
        elif not row["ok"]:
            findings.append(
                _release_finding("required_provider_check_failed", f"provider-check subcheck {row['check']} did not pass")
            )

    report_out = {
        "ok": not findings,
        "source": source,
        "fingerprint": fingerprint,
        "expected_fingerprint_present": bool(args.expected_fingerprint),
        "requirements": {
            "required_commands": required_commands,
            "required_provider_checks": required_provider_checks,
            "require_provider_forbid_local": bool(args.require_provider_forbid_local),
            "require_production_validated": bool(args.require_production_validated),
            "require_signed_evidence": require_signed_evidence,
        },
        "signature": signature_status,
        "validation_scope": report.get("validation_scope"),
        "summary": {
            "checks": len(checks),
            "required_command_count": len(required_commands),
            "required_provider_check_count": len(required_provider_checks),
            "findings": len(findings),
        },
        "commands": command_summary,
        "provider": {
            "provider_check_found": provider_report is not None,
            "manifest": provider_manifest if isinstance(provider_manifest, Mapping) else None,
            "checks": provider_check_summary,
            "retrieval_backends": provider_checks.get("retrieval_backends")
            if isinstance(provider_checks, Mapping)
            else None,
        },
        "findings": findings,
    }
    return report_out


def cmd_release_audit(args: argparse.Namespace) -> None:
    report_out = _build_release_audit_report(args)
    emit(report_out)
    if report_out["findings"]:
        raise SystemExit(1)


def cmd_evidence_keygen(args: argparse.Namespace) -> None:
    from mnemosyne.evidence_signing import EvidenceSignatureError, generate_collector_keypair

    try:
        result = generate_collector_keypair(
            Path(args.private_key_file).expanduser(),
            Path(args.public_key_file).expanduser(),
        )
    except EvidenceSignatureError as exc:
        emit({"ok": False, "error": str(exc)})
        raise SystemExit(1) from exc
    emit({"ok": True, **result})


def cmd_evidence_sign(args: argparse.Namespace) -> None:
    from mnemosyne.evidence_signing import EvidenceSignatureError, sign_evidence_manifest

    try:
        result = sign_evidence_manifest(
            Path(args.evidence_manifest).expanduser(),
            Path(args.private_key_file).expanduser(),
            signature_path=Path(args.signature_file).expanduser() if args.signature_file else None,
        )
    except EvidenceSignatureError as exc:
        emit({"ok": False, "error": str(exc)})
        raise SystemExit(1) from exc
    emit({"ok": True, **result})


def cmd_evidence_verify(args: argparse.Namespace) -> None:
    from mnemosyne.evidence_signing import EvidenceSignatureError, verify_evidence_manifest_signature

    try:
        result = verify_evidence_manifest_signature(
            Path(args.evidence_manifest).expanduser(),
            Path(args.public_key_file).expanduser(),
            signature_path=Path(args.signature_file).expanduser() if args.signature_file else None,
        )
    except EvidenceSignatureError as exc:
        emit({"ok": False, "error": str(exc)})
        raise SystemExit(1) from exc
    emit({"ok": True, **result})


def _audit_chain_hmac_provider(args: argparse.Namespace) -> tuple[str, Any]:
    from mnemosyne.audit_chain import (
        LOCAL_HMAC_PROVIDER,
        VAULT_HMAC_PROVIDER,
        AuditChainError,
        command_hmac_provider,
        local_hmac_provider,
    )

    try:
        if args.hmac_command:
            return VAULT_HMAC_PROVIDER, command_hmac_provider(args.hmac_command, timeout=args.hmac_timeout)
        if args.local_hmac_secret_file:
            secret = Path(args.local_hmac_secret_file).expanduser().read_text(encoding="utf-8").strip()
            return LOCAL_HMAC_PROVIDER, local_hmac_provider(secret)
    except (OSError, AuditChainError) as exc:
        raise SystemExit(f"audit chain HMAC provider denied: {exc}") from exc
    raise SystemExit(
        "audit chain requires --hmac-command (Vault transit adapter) or "
        "--local-hmac-secret-file (explicitly non-production)"
    )


def _audit_chain_entries(engine: "MemoryEngine", tenant_id: str) -> list[Any]:
    exported = engine.export_tenant(tenant_id)
    entries = exported.get("audit_log")
    if not isinstance(entries, list):
        raise SystemExit("tenant export did not return an audit_log list")
    return entries


def cmd_audit_chain_export(args: argparse.Namespace) -> None:
    from mnemosyne.audit_chain import AuditChainError, build_audit_chain

    provider_name, hmac_provider = _audit_chain_hmac_provider(args)
    entries = _audit_chain_entries(load_engine(args), args.tenant)
    try:
        document = build_audit_chain(
            entries,
            tenant_id=args.tenant,
            provider_name=provider_name,
            hmac_provider=hmac_provider,
        )
    except AuditChainError as exc:
        emit({"ok": False, "tenant_id": args.tenant, "error": str(exc)})
        raise SystemExit(1) from exc
    output = Path(args.output).expanduser()
    output.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    emit(
        {
            "ok": True,
            "output": str(output),
            "schema": document["schema"],
            "provider": document["provider"],
            "non_production": document["non_production"],
            "tenant_id": args.tenant,
            "entry_count": document["entry_count"],
            "head_link_sha256": document["head_link_sha256"],
            "head_hmac": document["head_hmac"],
        }
    )


def cmd_audit_chain_verify(args: argparse.Namespace) -> None:
    from mnemosyne.audit_chain import AuditChainError, verify_audit_chain

    _provider_name, hmac_provider = _audit_chain_hmac_provider(args)
    try:
        document = json.loads(Path(args.chain_file).expanduser().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        emit({"ok": False, "tenant_id": args.tenant, "error": f"audit chain document denied: {exc}"})
        raise SystemExit(1) from exc
    entries = _audit_chain_entries(load_engine(args), args.tenant)
    try:
        result = verify_audit_chain(
            document,
            entries,
            tenant_id=args.tenant,
            hmac_provider=hmac_provider,
        )
    except AuditChainError as exc:
        emit({"ok": False, "tenant_id": args.tenant, "error": str(exc)})
        raise SystemExit(1) from exc
    emit({"ok": True, **result})


class _EvidenceChecks:
    """Append ordered findings to the report and track failures in this section, including subchecks."""

    def __init__(self, findings: list[dict[str, Any]]) -> None:
        self.findings = findings
        self.start = len(findings)

    def fail(self, code: str, message: str) -> None:
        self.findings.append(_release_finding(code, message))

    @property
    def ok(self) -> bool:
        return len(self.findings) == self.start


def _read_json_object_for_evidence(
    path: Path,
    label: str,
    findings: list[dict[str, Any]],
    *,
    bundle_dir: Path,
) -> dict[str, Any] | None:
    review = _EvidenceChecks(findings)
    if path.is_symlink():
        review.fail(f"{label}_symlink", f"{label} must be a retained JSON file, not a symlink")
        return None
    try:
        resolved_path = path.resolve(strict=True)
    except FileNotFoundError:
        review.fail(f"{label}_missing", f"{label} is missing")
        return None
    except OSError as exc:
        review.fail(f"{label}_invalid", f"{label} denied: {exc}")
        return None
    try:
        resolved_path.relative_to(bundle_dir)
    except ValueError:
        review.fail(f"{label}_escape", f"{label} resolves outside the production evidence bundle")
        return None
    if not resolved_path.is_file():
        review.fail(f"{label}_invalid", f"{label} must be a JSON file")
        return None
    try:
        payload = _parse_strict_json(resolved_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        review.fail(f"{label}_missing", f"{label} is missing")
        return None
    except (OSError, ValueError, RecursionError) as exc:
        review.fail(f"{label}_invalid", f"{label} denied: {exc}")
        return None
    if not isinstance(payload, dict):
        review.fail(f"{label}_invalid", f"{label} must be a JSON object")
        return None
    return payload


def _production_evidence_bundle_path(
    bundle_dir: Path,
    value: Any,
    label: str,
    findings: list[dict[str, Any]],
) -> Path | None:
    review = _EvidenceChecks(findings)
    if not isinstance(value, str) or not value:
        review.fail("bundle_manifest_invalid_path", f"{label} must be a non-empty path")
        return None
    relative_path = Path(value)
    if relative_path.is_absolute() or ".." in relative_path.parts:
        review.fail("bundle_manifest_invalid_path",
                    f"{label} must be a relative path inside the evidence bundle")
        return None
    try:
        root = bundle_dir.resolve(strict=True)
        candidate = (bundle_dir / relative_path).resolve(strict=True)
        candidate.relative_to(root)
    except FileNotFoundError:
        review.fail("bundle_file_missing", f"{label} is missing: {value}")
        return None
    except (OSError, ValueError) as exc:
        review.fail("bundle_manifest_invalid_path", f"{label} denied: {exc}")
        return None
    return bundle_dir / relative_path


def _production_evidence_bundle_entry(path: Path, bundle_dir: Path) -> dict[str, Any]:
    before = path.stat()
    digest = _file_sha256(path)
    after = path.stat()
    if not os.path.samestat(before, after) or before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns:
        raise OSError("artifact changed while reading")
    return {
        "path": path.relative_to(bundle_dir).as_posix(),
        "size_bytes": after.st_size,
        "sha256": digest,
    }


def _production_evidence_bundle_fingerprint(files: list[dict[str, Any]]) -> str:
    payload = {
        "schema": PRODUCTION_EVIDENCE_BUNDLE_SCHEMA,
        "files": files,
    }
    return "sha256:" + sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _actual_production_evidence_files(
    bundle_dir: Path,
    findings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    review = _EvidenceChecks(findings)
    actual_files: list[dict[str, Any]] = []
    root = bundle_dir.resolve(strict=True)
    for path in sorted(item for item in bundle_dir.rglob("*") if item.is_file() or item.is_symlink()):
        relative_path = path.relative_to(bundle_dir).as_posix()
        if relative_path in PRODUCTION_EVIDENCE_BUNDLE_EXCLUDED_FILES:
            continue
        if path.is_symlink():
            review.fail("bundle_file_symlink",
                        f"production evidence artifact must not be a symlink: {relative_path}")
            continue
        try:
            path.resolve(strict=True).relative_to(root)
        except (OSError, ValueError) as exc:
            review.fail("bundle_file_escape",
                        f"production evidence artifact resolves outside the bundle: {relative_path}: {exc}")
            continue
        try:
            actual_files.append(_production_evidence_bundle_entry(path, bundle_dir))
        except OSError as exc:
            review.fail("bundle_file_denied", f"production evidence artifact denied: {relative_path}: {exc}")
    return actual_files


def _verify_production_evidence_bundle_manifest(
    *,
    bundle_dir: Path,
    bundle_manifest: Mapping[str, Any],
    summary: Mapping[str, Any] | None,
    expected_bundle_fingerprint: str | None,
    findings: list[dict[str, Any]],
) -> tuple[str | None, str | None, list[dict[str, Any]]]:
    review = _EvidenceChecks(findings)
    if bundle_manifest.get("schema") != PRODUCTION_EVIDENCE_BUNDLE_SCHEMA:
        review.fail("bundle_manifest_schema_invalid", "bundle-manifest.json has unsupported schema")
    manifest_files = bundle_manifest.get("files")
    if not isinstance(manifest_files, list) or not all(isinstance(item, Mapping) for item in manifest_files):
        review.fail("bundle_manifest_files_invalid", "bundle-manifest.json files must be an array of objects")
        manifest_files = []
    typed_manifest_files = [
        {
            "path": item.get("path"),
            "size_bytes": item.get("size_bytes"),
            "sha256": item.get("sha256"),
        }
        for item in manifest_files
        if isinstance(item, Mapping)
    ]
    artifact_count = bundle_manifest.get("artifact_count")
    if type(artifact_count) is not int or artifact_count != len(typed_manifest_files):
        review.fail("bundle_manifest_artifact_count_mismatch",
                    "bundle-manifest.json artifact_count does not match files length")
    manifest_fingerprint = bundle_manifest.get("fingerprint")
    if not _production_evidence_sha256_digest_ok(manifest_fingerprint):
        review.fail("bundle_manifest_fingerprint_missing", "bundle-manifest.json requires a sha256 fingerprint")
        manifest_fingerprint = None
    recorded_fingerprint = _production_evidence_bundle_fingerprint(typed_manifest_files)
    if manifest_fingerprint and manifest_fingerprint != recorded_fingerprint:
        review.fail("bundle_manifest_fingerprint_mismatch",
                    "bundle-manifest.json fingerprint does not match its files payload")
    if expected_bundle_fingerprint and expected_bundle_fingerprint != manifest_fingerprint:
        review.fail("expected_bundle_fingerprint_mismatch",
                    "expected production evidence bundle fingerprint did not match")
    if summary is not None and summary.get("bundle_fingerprint") != manifest_fingerprint:
        review.fail("summary_bundle_fingerprint_mismatch",
                    "summary.json bundle_fingerprint does not match bundle-manifest.json")

    # Compare against the same streamed snapshot that supplies the final fingerprint.
    scan_findings = []
    actual_files = _actual_production_evidence_files(bundle_dir, scan_findings)
    actual = {item["path"]: item for item in actual_files}
    manifest_paths: set[str] = set()
    for index, item in enumerate(typed_manifest_files, start=1):
        rel_path = item.get("path")
        if not isinstance(rel_path, str):
            review.fail("bundle_manifest_invalid_path",
                        f"bundle-manifest.json files[{index}].path must be a string")
            continue
        if rel_path in PRODUCTION_EVIDENCE_BUNDLE_EXCLUDED_FILES:
            review.fail("bundle_manifest_excluded_file", f"bundle-manifest.json must not include {rel_path}")
        if rel_path in manifest_paths:
            review.fail("bundle_manifest_duplicate_file",
                        f"bundle-manifest.json lists {rel_path} more than once")
        manifest_paths.add(rel_path)
        path = _production_evidence_bundle_path(bundle_dir, rel_path, f"files[{index}].path", findings)
        if path is None:
            continue
        if path.is_symlink():
            review.fail("bundle_file_symlink",
                        f"production evidence artifact must not be a symlink: {rel_path}")
            continue
        entry = actual.get(rel_path)
        expected_size = item.get("size_bytes")
        if type(expected_size) is not int or expected_size < 0:
            review.fail("bundle_file_size_invalid",
                        f"bundle-manifest.json files[{index}].size_bytes must be a non-negative integer")
        elif entry and entry["size_bytes"] != expected_size:
            review.fail("bundle_file_size_mismatch", f"production evidence artifact size mismatch: {rel_path}")
        expected_sha256 = item.get("sha256")
        if not _production_evidence_sha256_digest_ok(expected_sha256):
            review.fail("bundle_file_sha256_invalid",
                        f"bundle-manifest.json files[{index}].sha256 must be a sha256 digest")
        elif entry and entry["sha256"] != expected_sha256:
            review.fail("bundle_file_sha256_mismatch",
                        f"production evidence artifact digest mismatch: {rel_path}")

    findings.extend(scan_findings)
    actual_paths = actual.keys()
    required_missing = sorted(PRODUCTION_EVIDENCE_REQUIRED_FILES - actual_paths)
    if required_missing:
        review.fail("production_evidence_required_file_missing",
                    "production evidence bundle is missing required files: " + ", ".join(required_missing))
    missing_from_manifest = sorted(actual_paths - manifest_paths)
    unexpected_manifest_paths = sorted(manifest_paths - actual_paths)
    if missing_from_manifest:
        review.fail("bundle_manifest_missing_actual_files",
                    "bundle-manifest.json does not list artifacts: " + ", ".join(missing_from_manifest))
    if unexpected_manifest_paths:
        review.fail("bundle_manifest_unknown_files",
                    "bundle-manifest.json lists missing artifacts: " + ", ".join(unexpected_manifest_paths))
    actual_fingerprint = _production_evidence_bundle_fingerprint(actual_files)
    if manifest_fingerprint and manifest_fingerprint != actual_fingerprint:
        review.fail("bundle_fingerprint_mismatch",
                    "bundle-manifest.json fingerprint does not match current bundle files")
    return manifest_fingerprint, actual_fingerprint, actual_files


def _production_evidence_summary_expected_paths(bundle_dir: Path) -> dict[str, Path]:
    return {
        "out_root": bundle_dir,
        "operator_manifest": bundle_dir / "operator-soak-manifest.json",
        "evidence_manifest": bundle_dir / "evidence" / "manifest.json",
        "redaction_scan": bundle_dir / "redaction-scan.json",
        "bundle_manifest": bundle_dir / "bundle-manifest.json",
    }


def _production_evidence_iso_datetime_ok(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    # fromisoformat also accepts plain calendar dates with implicit midnight.
    return ":" in value or bool(re.search(r"[Tt ]\d{2}", value))


def _production_evidence_summary_offline_verify_argv_ok(
    summary: Mapping[str, Any] | None,
    *,
    bundle_dir: Path,
) -> bool:
    if summary is None:
        return False
    offline_verify = summary.get("offline_verify")
    if not isinstance(offline_verify, Mapping):
        return False
    if not _production_evidence_path_matches(offline_verify.get("bundle_dir"), expected_path=bundle_dir):
        return False
    if "expected_bundle_fingerprint" in offline_verify:
        return False
    if offline_verify.get("expected_bundle_fingerprint_source") not in (
        "out-of-band-fingerprint-record", "out-of-band-capture-record",
    ):
        return False
    argv = offline_verify.get("argv")
    if (
        not isinstance(argv, list)
        or len(argv) not in {7, 9}
        or not all(isinstance(item, str) for item in argv)
    ):
        return False
    if not argv[0]:
        return False
    interpreter_name = Path(argv[0]).name.lower()
    if "python" not in interpreter_name:
        return False
    if argv[1:4] != ["-m", "mnemosyne.cli", "production-evidence-verify"]:
        return False
    if not _production_evidence_path_matches(argv[4], expected_path=bundle_dir):
        return False
    supported_expected_sources = {
        ("--expected-bundle-fingerprint", "<out-of-band-bundle-fingerprint>"),
        ("--fingerprint-record", "<out-of-band-fingerprint-record-json>"),
    }
    if tuple(argv[5:7]) not in supported_expected_sources:
        return False
    if len(argv) == 9 and argv[7:] != [
        "--report-output",
        "<external-review-report-json>",
    ]:
        return False
    note = offline_verify.get("note")
    return (
        isinstance(note, str)
        and "Custody review only" in note
        and "does not rerun production checks" in note
        and (
            "out-of-band fingerprint record" in note
            or "out-of-band capture record" in note
        )
    )


def _production_evidence_sha256_digest_ok(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None


def _production_evidence_bundle_relative_path(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    if path.is_absolute() or any(part == ".." for part in path.parts):
        return None
    return path.as_posix()


def _provider_manifest_commands(value: Any, path: str) -> Iterable[tuple[str, Any]]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            child = f"{path}.{key}"
            if key == "command":
                yield child, item
            yield from _provider_manifest_commands(item, child)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _provider_manifest_commands(item, f"{path}[{index}]")


def _production_evidence_provider_manifest_command_labels(
    preflight: Mapping[str, Any],
    *,
    bundle_dir: Path,
    findings: list[dict[str, Any]],
) -> set[str]:
    review = _EvidenceChecks(findings)
    input_artifacts = preflight.get("required_input_artifacts")
    if not isinstance(input_artifacts, list):
        return set()
    labels: set[str] = set()
    for artifact in input_artifacts:
        if not isinstance(artifact, Mapping):
            continue
        artifact_labels = artifact.get("labels", [])
        snapshot_path_value = artifact.get("snapshot_path")
        if not isinstance(snapshot_path_value, str) or not snapshot_path_value:
            continue
        if not (
            "provider-manifest" in Path(snapshot_path_value).name
            or (
                isinstance(artifact_labels, list)
                and any("--provider-manifest" in str(label) for label in artifact_labels)
            )
        ):
            continue
        try:
            snapshot_path = Path(snapshot_path_value).expanduser().resolve(strict=True)
            snapshot_path.relative_to(bundle_dir.resolve(strict=False))
            payload = _parse_strict_json(snapshot_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            review.fail("preflight_provider_manifest_command_labels_unreadable",
                        f"provider manifest command labels cannot be read from retained snapshot: {exc}")
            continue
        if not isinstance(payload, Mapping):
            review.fail("preflight_provider_manifest_command_labels_invalid",
                        "retained provider manifest must be a JSON object for command custody")
            continue
        if payload.get("forbid_local") is not True:
            review.fail("preflight_provider_manifest_forbid_local_missing",
                        "retained provider manifest must set forbid_local=true")
        required_checks = payload.get("required_checks")
        expected_checks = set(PRODUCTION_RELEASE_REQUIRED_PROVIDER_CHECKS)
        if not isinstance(required_checks, list) or not all(
            isinstance(item, str) for item in required_checks
        ):
            review.fail("preflight_provider_manifest_required_checks_invalid",
                        "retained provider manifest required_checks must be a string array")
        else:
            actual_checks = set(required_checks)
            missing_checks = sorted(expected_checks - actual_checks)
            extra_checks = sorted(actual_checks - expected_checks)
            if missing_checks:
                review.fail(
                    "preflight_provider_manifest_required_checks_missing",
                    "retained provider manifest missing production provider checks: "
                    + ", ".join(missing_checks),
                )
            if extra_checks:
                review.fail(
                    "preflight_provider_manifest_required_checks_unknown",
                    "retained provider manifest contains unsupported provider checks: "
                    + ", ".join(extra_checks),
                )
        if not isinstance(payload.get("providers"), Mapping):
            review.fail("preflight_provider_manifest_providers_invalid",
                        "retained provider manifest providers must be a JSON object")
        for child_path, item in _provider_manifest_commands(payload, "provider-manifest.production.json"):
            labels.add(child_path)
            if not isinstance(item, str):
                review.fail("preflight_provider_command_retained_value_invalid",
                            f"{child_path} must be a retained command string in the provider manifest snapshot")
                continue
            try:
                command_parts = split_command(item)
            except ValueError as exc:
                review.fail("preflight_provider_command_retained_value_invalid",
                            f"{child_path} command cannot be parsed in the retained provider manifest: {exc}")
                continue
            if len(command_parts) > 1:
                review.fail("preflight_provider_command_unretained_argument",
                            f"{child_path} command must be a single retained executable with no arguments after argv[0]")
    return labels


def _verify_production_evidence_executable_tool_references(
    preflight: Mapping[str, Any],
    findings: list[dict[str, Any]],
    *,
    bundle_dir: Path,
) -> bool:
    review = _EvidenceChecks(findings)
    references = preflight.get("executable_tool_references")
    if not isinstance(references, list) or not references:
        review.fail("preflight_executable_tool_references_missing",
                    "preflight.json must retain executable tool reference metadata")
        return False
    c2pa_reference_seen = False
    provider_command_labels = _production_evidence_provider_manifest_command_labels(
        preflight,
        bundle_dir=bundle_dir,
        findings=findings,
    )
    provider_command_reference_labels: set[str] = set()
    allowed_options = {"--c2pa-tool", "suite.tool", "suite.c2pa_tool", "MNEMOSYNE_C2PA_TOOL"}
    for index, reference in enumerate(references, start=1):
        if not isinstance(reference, Mapping):
            review.fail("preflight_executable_tool_reference_invalid",
                        f"preflight.json executable_tool_references[{index}] must be an object")
            continue
        option = reference.get("option")
        path_value = reference.get("path")
        labels = reference.get("labels")
        size_bytes = reference.get("size_bytes")
        expected_sha256 = reference.get("sha256")
        snapshot_path_value = reference.get("snapshot_path")
        snapshot_relative_path = reference.get("snapshot_relative_path")
        snapshot_size_bytes = reference.get("snapshot_size_bytes")
        snapshot_sha256 = reference.get("snapshot_sha256")
        if (
            not isinstance(option, str)
            or not option
            or not isinstance(path_value, str)
            or not path_value
            or not isinstance(labels, list)
            or not labels
            or not all(isinstance(label, str) and label for label in labels)
            or type(size_bytes) is not int
            or size_bytes < 0
            or not _production_evidence_sha256_digest_ok(expected_sha256)
            or not isinstance(snapshot_path_value, str)
            or not snapshot_path_value
            or _production_evidence_bundle_relative_path(snapshot_relative_path) is None
            or type(snapshot_size_bytes) is not int
            or snapshot_size_bytes < 0
            or not _production_evidence_sha256_digest_ok(snapshot_sha256)
        ):
            review.fail("preflight_executable_tool_reference_invalid",
                        f"preflight.json executable_tool_references[{index}] has invalid metadata")
            continue
        if option in allowed_options:
            c2pa_reference_seen = True
        if option == "provider-manifest.command":
            provider_command_reference_labels.update(labels)
        tool_path = Path(path_value).expanduser()
        if not tool_path.is_absolute():
            review.fail("preflight_executable_tool_reference_relative",
                        f"preflight.json executable_tool_references[{index}].path must be absolute")
            continue
        try:
            if tool_path.resolve(strict=False).is_relative_to(bundle_dir.resolve(strict=False)):
                review.fail(
                    "preflight_executable_tool_reference_path_not_external",
                    f"preflight.json executable_tool_references[{index}].path must be the deployed external tool path",
                )
        except (OSError, RuntimeError, ValueError):
            pass

        snapshot_path = Path(snapshot_path_value).expanduser()
        try:
            resolved_snapshot = snapshot_path.resolve(strict=True)
            resolved_snapshot.relative_to((bundle_dir / "tool-artifacts").resolve(strict=False))
            if resolved_snapshot.is_symlink():
                review.fail("preflight_executable_tool_snapshot_symlink",
                            f"preflight.json executable_tool_references[{index}].snapshot_path must not be a symlink")
                continue
            if not resolved_snapshot.is_file():
                review.fail("preflight_executable_tool_snapshot_not_file",
                            f"preflight.json executable_tool_references[{index}].snapshot_path is not a file")
                continue
            resolved_relative_path = resolved_snapshot.relative_to(bundle_dir.resolve(strict=False)).as_posix()
            if resolved_relative_path != snapshot_relative_path:
                review.fail(
                    "preflight_executable_tool_snapshot_relative_mismatch",
                    f"preflight.json executable_tool_references[{index}] snapshot relative path does not match retained file",
                )
                continue
            if resolved_snapshot.stat().st_size != size_bytes or snapshot_size_bytes != size_bytes:
                review.fail(
                    "preflight_executable_tool_snapshot_size_mismatch",
                    f"preflight.json executable_tool_references[{index}] size does not match retained executable snapshot",
                )
            retained_sha256 = _file_sha256(resolved_snapshot)
            if retained_sha256 != expected_sha256 or snapshot_sha256 != expected_sha256:
                review.fail(
                    "preflight_executable_tool_snapshot_sha256_mismatch",
                    f"preflight.json executable_tool_references[{index}] sha256 does not match retained executable snapshot",
                )
        except (OSError, ValueError) as exc:
            review.fail(
                "preflight_executable_tool_snapshot_missing",
                f"preflight.json executable_tool_references[{index}].snapshot_path is missing or outside tool-artifacts: {exc}",
            )
    if not c2pa_reference_seen:
        review.fail("preflight_c2pa_executable_reference_missing",
                    "preflight.json must retain C2PA executable digest metadata")
    missing_provider_labels = sorted(provider_command_labels - provider_command_reference_labels)
    if missing_provider_labels:
        review.fail(
            "preflight_provider_command_executable_reference_missing",
            "preflight.json must retain provider command executable digest metadata for: "
            + ", ".join(missing_provider_labels),
        )
    return review.ok


def _production_evidence_is_non_utf8_file(path: Path) -> bool:
    """True only if the file's actual bytes are not valid UTF-8 text.

    Anchored on the real bytes, never a declaration, so a text file can never be
    treated as binary custody and thereby skip the redaction secret-scan.
    """
    try:
        with path.open(encoding="utf-8") as stream:
            while stream.read(65536):
                pass
    except UnicodeDecodeError:
        return True
    except OSError:
        return False
    return False


def _production_evidence_binary_custody_paths(
    preflight: Mapping[str, Any] | None,
    *,
    bundle_dir: Path,
) -> set[str]:
    if preflight is None:
        return set()
    paths: set[str] = set()
    bundle_root = bundle_dir.resolve(strict=False)
    references = preflight.get("executable_tool_references")
    if isinstance(references, list):
        tool_root = (bundle_dir / "tool-artifacts").resolve(strict=False)
        for reference in references:
            if not isinstance(reference, Mapping):
                continue
            snapshot_path_value = reference.get("snapshot_path")
            if not isinstance(snapshot_path_value, str) or not snapshot_path_value:
                continue
            try:
                snapshot_path = Path(snapshot_path_value).expanduser().resolve(strict=False)
                snapshot_path.relative_to(tool_root)
                paths.add(snapshot_path.relative_to(bundle_root).as_posix())
            except (OSError, ValueError):
                continue
    # Retained C2PA provenance input assets that are genuinely non-UTF-8 (e.g. signed
    # PNG or C2PA manifests) are integrity-pinned binary custody, mirroring the final
    # capture scan so capture and verify agree end-to-end. Anchored on the ACTUAL bytes
    # being non-UTF-8 -- never a declaration -- so a text file under input-artifacts is
    # always secret-scanned and can never be smuggled past redaction. Symlinks are never
    # exempted; the input-artifact custody check enforces declared-ness separately.
    input_root_path = bundle_dir / "input-artifacts"
    if input_root_path.is_dir() and not input_root_path.is_symlink():
        input_root = input_root_path.resolve(strict=False)
        for candidate in sorted(input_root_path.rglob("*")):
            if candidate.is_symlink() or not candidate.is_file():
                continue
            try:
                resolved = candidate.resolve(strict=True)
                resolved.relative_to(input_root)
            except (OSError, ValueError):
                continue
            if _production_evidence_is_non_utf8_file(resolved):
                paths.add(resolved.relative_to(bundle_root).as_posix())
    return paths


def _verify_production_evidence_summary(
    *,
    summary: Mapping[str, Any] | None,
    preflight: Mapping[str, Any] | None,
    bundle_dir: Path,
    findings: list[dict[str, Any]],
) -> bool:
    review = _EvidenceChecks(findings)
    if summary is None:
        return False
    for key in ("redaction_scan_ok", "deployment_soak_ok", "release_audit_ok"):
        if summary.get(key) is not True:
            review.fail(f"summary_{key}_missing", f"summary.json does not confirm {key}")
    for key, expected_path in _production_evidence_summary_expected_paths(bundle_dir).items():
        if not _production_evidence_path_matches(summary.get(key), expected_path=expected_path):
            review.fail(f"summary_{key}_invalid",
                        f"summary.json {key} must resolve to the retained production evidence path")
    completed_at = summary.get("completed_at")
    if not isinstance(completed_at, str):
        review.fail("summary_completed_at_missing", "summary.json requires completed_at")
    elif not _production_evidence_iso_datetime_ok(completed_at):
        review.fail("summary_completed_at_invalid", "summary.json completed_at must be an ISO-8601 timestamp")
    if summary.get("release_audit_findings") != []:
        review.fail("summary_release_audit_findings_present", "summary.json reports release-audit findings")
    if not _production_evidence_summary_offline_verify_argv_ok(summary, bundle_dir=bundle_dir):
        review.fail(
            "summary_offline_verify_invalid",
            "summary.json offline_verify must contain a verifier command template that requires an out-of-band expected fingerprint",
        )
    summary_row_readiness = summary.get("parity_row_readiness")
    if not isinstance(summary_row_readiness, list):
        review.fail("summary_parity_row_readiness_invalid",
                    "summary.json parity_row_readiness must mirror preflight.json parity_row_readiness")
    elif isinstance(preflight, Mapping):
        preflight_row_readiness = preflight.get("parity_row_readiness")
        if isinstance(preflight_row_readiness, list) and not _same_json(summary_row_readiness, preflight_row_readiness):
            review.fail("summary_parity_row_readiness_mismatch",
                        "summary.json parity_row_readiness does not match preflight.json parity_row_readiness")
    if summary.get("row_review_source") != "preflight.json.parity_row_readiness":
        review.fail("summary_row_review_source_invalid",
                    "summary.json row_review_source must point reviewers at preflight.json.parity_row_readiness")
    return review.ok


def _production_evidence_row_review(preflight: Mapping[str, Any] | None) -> dict[str, Any]:
    source = "preflight.json.parity_row_readiness"
    row_readiness = preflight.get("parity_row_readiness") if isinstance(preflight, Mapping) else None
    rows = [dict(row) for row in row_readiness if isinstance(row, Mapping)] if isinstance(row_readiness, list) else []
    incomplete_rows = [
        {
            "lane": row.get("lane"),
            "row": row.get("row"),
            "title": row.get("title"),
            "runbook": row.get("runbook"),
            "missing_input_artifacts": row.get("missing_input_artifacts", []),
            "input_artifact_errors": row.get("input_artifact_errors", []),
        }
        for row in rows
        if row.get("input_artifacts_complete") is not True
    ]
    return {
        "source": source,
        "rows": rows,
        "row_count": len(rows),
        "complete_row_count": sum(1 for row in rows if row.get("input_artifacts_complete") is True),
        "incomplete_rows": incomplete_rows,
    }


def _production_evidence_reviewer_guidance(
    *,
    findings: list[dict[str, Any]],
    row_review: Mapping[str, Any],
    internal_consistency_only: bool,
) -> dict[str, Any]:
    codes = {
        code
        for finding in findings
        if isinstance((code := finding.get("code")), str)
    }
    incomplete_rows = row_review.get("incomplete_rows")
    incomplete_row_count = len(incomplete_rows) if isinstance(incomplete_rows, list) else 0
    next_steps: list[str] = []
    blocked_reason = None

    if "preflight_completion_missing" in codes:
        blocked_reason = "preflight_only_bundle"
        next_steps.append(
            "This bundle is setup proof only. Run infra/scripts/capture-production-evidence.sh "
            "without --preflight-only against the production soak manifest to capture completed evidence."
        )

    if "expected_bundle_fingerprint_missing" in codes:
        blocked_reason = blocked_reason or "missing_expected_fingerprint"
        next_steps.append(
            "Provide --fingerprint-record from the independently retained out-of-band "
            "operator fingerprint record, or provide --expected-bundle-fingerprint from that record. "
            "Do not copy the value from the bundle under review."
        )

    if "expected_bundle_fingerprint_mode_conflict" in codes:
        blocked_reason = blocked_reason or "fingerprint_mode_conflict"
        next_steps.append(
            "Choose exactly one verifier mode. For Tier B custody review, remove "
            "--internal-consistency-only and rerun with only the out-of-band "
            "--fingerprint-record or --expected-bundle-fingerprint."
        )
    if "expected_bundle_fingerprint_source_conflict" in codes:
        blocked_reason = blocked_reason or "fingerprint_source_conflict"
        next_steps.append(
            "Choose either --fingerprint-record or --expected-bundle-fingerprint. "
            "Prefer --fingerprint-record to avoid manual fingerprint transcription."
        )

    if "expected_bundle_fingerprint_mismatch" in codes:
        blocked_reason = blocked_reason or "expected_fingerprint_mismatch"
        next_steps.append(
            "Stop the review. Do not replace the expected fingerprint with a value copied from "
            "the bundle; compare the external fingerprint record against bundle-manifest.json and "
            "the reviewed bundle path, then rerun production capture if they cannot be reconciled."
        )

    if {
        "bundle_manifest_fingerprint_mismatch",
        "bundle_fingerprint_mismatch",
        "summary_bundle_fingerprint_mismatch",
    } & codes:
        blocked_reason = blocked_reason or "bundle_integrity_failure"
        next_steps.append(
            "Treat the retained bundle as mutated or internally inconsistent. Do not update the "
            "out-of-band fingerprint record from the bundle; rerun the production capture wrapper "
            "from the original production sources."
        )

    if internal_consistency_only:
        next_steps.append(
            "Internal-consistency mode is diagnostic only. For custody review, rerun with "
            "--fingerprint-record or --expected-bundle-fingerprint from the external "
            "fingerprint record."
        )

    if incomplete_row_count:
        blocked_reason = blocked_reason or "evidence_integrity_failure"
        next_steps.append(
            "Fix the row-local missing input artifacts or errors listed in row_review.incomplete_rows "
            "and retained preflight.json.parity_row_readiness, then rerun --check-environment or "
            "preflight capture before full production capture."
        )

    if any(code.startswith("redaction_scan") or code.startswith("evidence_manifest_redaction") for code in codes):
        blocked_reason = blocked_reason or "evidence_integrity_failure"
        next_steps.append(
            "Do not publish this bundle. Remove or redact the flagged retained artifacts, rerun "
            "production capture, and verify the new bundle with a fresh external fingerprint."
        )

    if findings and blocked_reason is None:
        blocked_reason = "evidence_integrity_failure"
    if findings and not next_steps:
        next_steps.append(
            "Repair the listed verifier findings at the production capture source, rerun the "
            "capture wrapper, retain the new external bundle fingerprint, and rerun verification."
        )
    if not findings and not next_steps:
        next_steps.append(
            "Custody verification passed. Review row_review.rows[] and release-audit evidence "
            "before updating any strict-audit row status."
        )

    return {
        "blocked_reason": blocked_reason,
        "next_steps": next_steps,
        "diagnostic_only": True,
    }


def _production_evidence_expected_fingerprint_from_record(
    record_path_raw: str | None,
    *,
    bundle_dir: Path,
    findings: list[dict[str, Any]],
) -> str | None:
    review = _EvidenceChecks(findings)
    if not record_path_raw:
        return None
    record_path = Path(record_path_raw).expanduser()
    if not record_path.is_absolute():
        review.fail("fingerprint_record_path_not_absolute",
                    "production fingerprint record path must be absolute")
        return None
    if record_path.is_symlink():
        review.fail("fingerprint_record_symlink", "production fingerprint record must not be a symlink")
        return None
    try:
        resolved_record = record_path.resolve(strict=True)
    except OSError as exc:
        review.fail("fingerprint_record_invalid", f"production fingerprint record denied: {exc}")
        return None
    try:
        resolved_record.relative_to(bundle_dir)
    except ValueError:
        pass
    else:
        review.fail("fingerprint_record_bundle_local",
                    "production fingerprint record must be outside the evidence bundle under review")
        return None
    if not resolved_record.is_file():
        review.fail("fingerprint_record_invalid", "production fingerprint record must be a JSON file")
        return None
    try:
        record = _parse_strict_json(resolved_record.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        review.fail("fingerprint_record_invalid", f"production fingerprint record denied: {exc}")
        return None
    if not isinstance(record, Mapping):
        review.fail("fingerprint_record_invalid", "production fingerprint record must contain a JSON object")
        return None
    if record.get("schema") != "mnemosyne.production-evidence-fingerprint-record.v1":
        review.fail("fingerprint_record_schema_invalid", "production fingerprint record schema is invalid")
    if record.get("record_kind") != "out-of-band-bundle-fingerprint":
        review.fail("fingerprint_record_kind_invalid", "production fingerprint record kind is invalid")
    if not _production_evidence_path_matches(record.get("bundle_dir"), expected_path=bundle_dir):
        review.fail("fingerprint_record_bundle_dir_mismatch",
                    "production fingerprint record bundle_dir does not match the reviewed bundle")
    expected_paths = {
        "bundle_manifest": bundle_dir / "bundle-manifest.json",
        "summary": bundle_dir / "summary.json",
    }
    for key, expected_path in expected_paths.items():
        if key in record and not _production_evidence_path_matches(
            record.get(key),
            expected_path=expected_path,
        ):
            review.fail(f"fingerprint_record_{key}_mismatch",
                        f"production fingerprint record {key} does not match the reviewed bundle")
    fingerprint = record.get("bundle_fingerprint")
    if not _production_evidence_sha256_digest_ok(fingerprint):
        review.fail("fingerprint_record_fingerprint_invalid",
                    "production fingerprint record bundle_fingerprint is invalid")
        return None
    return str(fingerprint)


def _write_production_evidence_verify_report(
    *,
    report: Mapping[str, Any],
    report_output: str | None,
    bundle_dir: Path,
) -> None:
    if not report_output:
        return
    report_path = Path(report_output).expanduser()
    if not report_path.is_absolute():
        raise SystemExit("production evidence verify report output must be an absolute path")
    if report_path.is_symlink():
        raise SystemExit("production evidence verify report output must not be a symlink")
    if report_path.exists():
        raise SystemExit("production evidence verify report output must not already exist")
    parent = report_path.parent
    if parent.is_symlink():
        raise SystemExit("production evidence verify report output parent must not be a symlink")
    try:
        resolved_parent = parent.resolve(strict=True)
    except OSError as exc:
        raise SystemExit(f"production evidence verify report output parent denied: {exc}") from exc
    if not resolved_parent.is_dir():
        raise SystemExit("production evidence verify report output parent must be a directory")
    try:
        resolved_bundle = bundle_dir.resolve(strict=True)
    except OSError as exc:
        raise SystemExit(f"production evidence bundle denied: {exc}") from exc
    resolved_report = resolved_parent / report_path.name
    try:
        resolved_report.relative_to(resolved_bundle)
    except ValueError:
        pass
    else:
        raise SystemExit(
            "production evidence verify report output must be outside the evidence bundle under review"
        )

    payload = json.dumps(report, indent=2, sort_keys=True, default=json_default) + "\n"
    temp_path: Path | None = None
    fd = -1
    try:
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{report_path.name}.",
            suffix=".tmp",
            dir=str(resolved_parent),
        )
        temp_path = Path(temp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
        os.link(temp_path, resolved_report)
    except FileExistsError as exc:
        raise SystemExit("production evidence verify report output must not already exist") from exc
    except OSError as exc:
        raise SystemExit(f"production evidence verify report output denied: {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass


def _verify_production_evidence_preflight(
    preflight: Mapping[str, Any] | None,
    *,
    bundle_dir: Path,
    findings: list[dict[str, Any]],
) -> bool:
    from mnemosyne.production_parity import build_parity_row_readiness

    review = _EvidenceChecks(findings)
    if preflight is None:
        return False
    if preflight.get("ok") is not True:
        review.fail("preflight_not_ok", "preflight.json is not ok")
    if preflight.get("preflight_only") is not False:
        review.fail("preflight_completion_missing",
                    "preflight.json does not describe a completed production capture")

    for key, filename in (
        ("copied_manifest", "operator-soak-manifest.json"),
        ("source_manifest_copy", "source-soak-manifest.json"),
        ("redaction_scan", "redaction-scan.json"),
    ):
        if not _production_evidence_path_matches(preflight.get(key), expected_path=bundle_dir / filename):
            review.fail(f"preflight_{key}_invalid",
                        f"preflight.json {key} must resolve to the retained {filename}")

    expected = set(PRODUCTION_RELEASE_REQUIRED_COMMANDS)
    for key in ("required_commands", "provided_commands"):
        commands = preflight.get(key)
        if (not isinstance(commands, list) or not all(isinstance(cmd, str) for cmd in commands)
                or len(commands) != len(PRODUCTION_RELEASE_REQUIRED_COMMANDS) or set(commands) != expected):
            review.fail(f"preflight_{key}_mismatch",
                        f"preflight.json {key} do not match the frozen production command set")

    input_artifacts = preflight.get("required_input_artifacts")
    if not isinstance(input_artifacts, list):
        review.fail("preflight_input_artifacts_invalid",
                    "preflight.json required_input_artifacts must be a list")
        input_artifacts = []
    elif not input_artifacts:
        review.fail("preflight_input_artifacts_missing",
                    "preflight.json must retain production input artifact snapshots")
    snapshot_root = (bundle_dir / "input-artifacts").resolve(strict=False)
    for index, artifact in enumerate(input_artifacts, start=1):
        if not isinstance(artifact, Mapping):
            review.fail("preflight_input_artifact_invalid",
                        f"preflight.json required_input_artifacts[{index}] must be an object")
            continue
        source_path = artifact.get("path")
        snapshot_path_value = artifact.get("snapshot_path")
        kind = artifact.get("kind")
        labels = artifact.get("labels")
        files = artifact.get("files")
        if not isinstance(source_path, str) or not source_path:
            review.fail("preflight_input_artifact_path_invalid",
                        f"preflight.json required_input_artifacts[{index}].path must be non-empty")
        if kind not in ("file", "directory"):
            review.fail("preflight_input_artifact_kind_invalid",
                        f"preflight.json required_input_artifacts[{index}].kind must be file or directory")
        if not isinstance(labels, list) or not labels or not all(isinstance(label, str) for label in labels):
            review.fail("preflight_input_artifact_labels_invalid",
                        f"preflight.json required_input_artifacts[{index}].labels must be a non-empty string list")
        if not isinstance(snapshot_path_value, str) or not snapshot_path_value:
            review.fail("preflight_input_artifact_snapshot_invalid",
                        f"preflight.json required_input_artifacts[{index}].snapshot_path must be non-empty")
            artifact_snapshot_root = None
        else:
            snapshot_path = Path(snapshot_path_value).expanduser()
            try:
                resolved_snapshot_path = snapshot_path.resolve(strict=True)
                resolved_snapshot_path.relative_to(snapshot_root)
                artifact_snapshot_root = resolved_snapshot_path
            except (OSError, ValueError):
                artifact_snapshot_root = None
                review.fail(
                    "preflight_input_artifact_snapshot_invalid",
                    f"preflight.json required_input_artifacts[{index}].snapshot_path must resolve under input-artifacts",
                )
        if not isinstance(files, list) or not files:
            review.fail("preflight_input_artifact_files_invalid",
                        f"preflight.json required_input_artifacts[{index}].files must be a non-empty list")
            continue
        for file_index, file_entry in enumerate(files, start=1):
            if not isinstance(file_entry, Mapping):
                review.fail("preflight_input_artifact_file_invalid",
                            f"preflight.json required_input_artifacts[{index}].files[{file_index}] must be an object")
                continue
            snapshot_file_value = file_entry.get("snapshot_path")
            relative_path = file_entry.get("relative_path")
            size_bytes = file_entry.get("size_bytes")
            expected_sha256 = file_entry.get("sha256")
            if not isinstance(relative_path, str) or not relative_path:
                review.fail(
                    "preflight_input_artifact_file_relative_path_invalid",
                    f"preflight.json required_input_artifacts[{index}].files[{file_index}].relative_path must be non-empty",
                )
            if (
                not isinstance(snapshot_file_value, str)
                or type(size_bytes) is not int
                or size_bytes < 0
                or not _production_evidence_sha256_digest_ok(expected_sha256)
            ):
                review.fail(
                    "preflight_input_artifact_file_digest_invalid",
                    f"preflight.json required_input_artifacts[{index}].files[{file_index}] has invalid digest metadata",
                )
                continue
            snapshot_file = Path(snapshot_file_value).expanduser()
            try:
                resolved_snapshot_file = snapshot_file.resolve(strict=True)
                resolved_snapshot_file.relative_to(snapshot_root)
            except (OSError, ValueError):
                review.fail(
                    "preflight_input_artifact_file_snapshot_invalid",
                    f"preflight.json required_input_artifacts[{index}].files[{file_index}].snapshot_path must resolve under input-artifacts",
                )
                continue
            if artifact_snapshot_root is not None:
                try:
                    if artifact_snapshot_root.is_file():
                        if resolved_snapshot_file != artifact_snapshot_root:
                            raise ValueError("snapshot file is outside parent file artifact")
                    else:
                        resolved_snapshot_file.relative_to(artifact_snapshot_root)
                except (OSError, ValueError) as exc:
                    review.fail(
                        "preflight_input_artifact_file_parent_mismatch",
                        f"preflight.json required_input_artifacts[{index}].files[{file_index}].snapshot_path "
                            f"must stay under its artifact snapshot root: {exc}",
                    )
                    continue
            if not resolved_snapshot_file.is_file():
                review.fail("preflight_input_artifact_file_missing",
                            f"preflight.json required_input_artifacts[{index}].files[{file_index}].snapshot_path is missing")
                continue
            if resolved_snapshot_file.stat().st_size != size_bytes:
                review.fail(
                    "preflight_input_artifact_file_size_mismatch",
                    f"preflight.json required_input_artifacts[{index}].files[{file_index}] size does not match snapshot",
                )
            if _file_sha256(resolved_snapshot_file) != expected_sha256:
                review.fail(
                    "preflight_input_artifact_file_sha256_mismatch",
                    f"preflight.json required_input_artifacts[{index}].files[{file_index}] sha256 does not match snapshot",
                )
    row_readiness = preflight.get("parity_row_readiness")
    if not isinstance(row_readiness, list):
        review.fail("preflight_parity_row_readiness_invalid",
                    "preflight.json parity_row_readiness must be a list")
    else:
        expected_readiness = build_parity_row_readiness(
            [
                {
                    "relative_path": _production_evidence_retained_input_path(
                        artifact,
                        bundle_dir=bundle_dir,
                    ),
                    "checks": artifact.get("checks", []),
                    "parity_routes": artifact.get("parity_routes", []),
                    "exists": True,
                }
                for artifact in input_artifacts
                if isinstance(artifact, Mapping)
            ]
        )
        if not _same_json(row_readiness, expected_readiness):
            review.fail("preflight_parity_row_readiness_mismatch",
                        "preflight.json parity_row_readiness does not match retained input artifacts")
    _verify_production_evidence_executable_tool_references(preflight, findings, bundle_dir=bundle_dir)
    return review.ok


def _production_evidence_retained_input_path(
    artifact: Mapping[str, Any],
    *,
    bundle_dir: Path,
) -> str:
    snapshot_path = artifact.get("snapshot_path")
    if not isinstance(snapshot_path, str) or not snapshot_path:
        return ""
    try:
        return Path(snapshot_path).resolve(strict=False).relative_to(bundle_dir).as_posix()
    except (OSError, ValueError):
        return Path(snapshot_path).name


def _iter_evidence_string_values(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _iter_evidence_string_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_evidence_string_values(item)


def _production_input_artifact_path(value: Any, *, input_root: Path) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        resolved = Path(value).expanduser().resolve(strict=True)
        resolved.relative_to(input_root)
    except (OSError, ValueError):
        return None
    return str(resolved)


def _verify_production_evidence_input_artifact_custody(
    *,
    preflight: Mapping[str, Any] | None,
    operator_manifest: Mapping[str, Any] | None,
    bundle_dir: Path,
    findings: list[dict[str, Any]],
) -> bool:
    review = _EvidenceChecks(findings)
    if preflight is None or operator_manifest is None:
        return False
    input_root_path = bundle_dir / "input-artifacts"
    input_root = input_root_path.resolve(strict=False)
    input_artifacts = preflight.get("required_input_artifacts")
    if not isinstance(input_artifacts, list):
        return False

    declared_artifact_roots: set[str] = set()
    declared_file_paths: set[str] = set()
    for artifact in input_artifacts:
        if not isinstance(artifact, Mapping):
            continue
        snapshot_path = _production_input_artifact_path(artifact.get("snapshot_path"), input_root=input_root)
        if snapshot_path is not None:
            declared_artifact_roots.add(snapshot_path)
        files = artifact.get("files")
        if not isinstance(files, list):
            continue
        for file_entry in files:
            if not isinstance(file_entry, Mapping):
                continue
            snapshot_file = _production_input_artifact_path(file_entry.get("snapshot_path"), input_root=input_root)
            if snapshot_file is not None:
                declared_file_paths.add(snapshot_file)

    actual_file_paths: dict[str, str] = {}
    if input_root_path.is_symlink():
        review.fail("preflight_input_artifact_symlink",
                    "input-artifacts must be a retained directory, not a symlink")
    elif not input_root_path.is_dir():
        review.fail("preflight_input_artifact_root_missing",
                    "input-artifacts must be retained in the production evidence bundle")
    elif input_root_path.exists():
        for path in sorted(input_root_path.rglob("*")):
            try:
                display_path = path.relative_to(input_root_path).as_posix()
            except ValueError:
                display_path = str(path)
            if path.is_symlink():
                review.fail("preflight_input_artifact_symlink",
                            f"input-artifacts contains a symlink: {display_path}")
                continue
            if not path.is_file():
                continue
            try:
                resolved_path = path.resolve(strict=True)
                resolved_path.relative_to(input_root)
                actual_file_paths[str(resolved_path)] = display_path
            except (OSError, ValueError) as exc:
                review.fail("preflight_input_artifact_file_escape",
                            f"input-artifacts contains an invalid retained file {display_path}: {exc}")
                continue
    unrecorded_files = sorted(set(actual_file_paths) - declared_file_paths)
    if unrecorded_files:
        review.fail(
            "preflight_input_artifact_unrecorded_snapshot_file",
            "input-artifacts contains files missing from preflight.json: "
            + ", ".join(actual_file_paths[item] for item in unrecorded_files),
        )

    declared_paths = declared_artifact_roots | declared_file_paths
    operator_strings = list(_iter_evidence_string_values(operator_manifest))
    operator_input_references = [
        value for value in operator_strings if str(input_root) in value
    ]
    for value in operator_input_references:
        if not any(path in value for path in declared_paths):
            review.fail("operator_manifest_input_artifact_reference_unrecorded",
                        "operator-soak-manifest.json references an input-artifacts path not recorded in preflight.json")
            break

    missing = {root for root in declared_artifact_roots if not any(root in text for text in operator_strings)}
    for file_path in sorted(declared_file_paths):
        if not missing:
            break
        path = Path(file_path)
        try:
            if path.stat().st_size <= 5 * 1024 * 1024:
                text = path.read_text(encoding="utf-8")
                missing = {root for root in missing if root not in text}
        except (OSError, UnicodeDecodeError):
            continue

    if missing:
        review.fail(
            "operator_manifest_input_artifact_reference_missing",
            "preflight.json records an input artifact snapshot not referenced by the retained operator manifest or nested artifact metadata",
        )
    return review.ok


def _verify_production_evidence_redaction_scan(
    redaction_scan: Mapping[str, Any] | None,
    *,
    bundle_dir: Path,
    actual_files: list[dict[str, Any]],
    preflight: Mapping[str, Any] | None,
    findings: list[dict[str, Any]],
) -> bool:
    from mnemosyne.evidence_redaction import scan_evidence_paths

    review = _EvidenceChecks(findings)
    if redaction_scan is None:
        return False
    if redaction_scan.get("ok") is not True:
        review.fail("redaction_scan_not_ok", "redaction-scan.json is not ok")
    if redaction_scan.get("findings") != []:
        review.fail("redaction_scan_findings_present", "redaction-scan.json contains findings")
    if redaction_scan.get("skipped_files") != []:
        review.fail("redaction_scan_skipped_files_present", "redaction-scan.json contains skipped files")
    scan_paths: list[Path] = []
    expected_scanned: set[str] = set()
    expected_recomputed_scanned: set[str] = set()
    expected_binary_custody = _production_evidence_binary_custody_paths(
        preflight,
        bundle_dir=bundle_dir,
    )
    for item in actual_files:
        rel_path = item.get("path")
        if not isinstance(rel_path, str) or rel_path == "redaction-scan.json":
            continue
        if rel_path in expected_binary_custody:
            continue
        scan_paths.append(bundle_dir / rel_path)
        expected_scanned.add(rel_path)
        expected_recomputed_scanned.add(rel_path)
    for rel_path in sorted(PRODUCTION_EVIDENCE_REDACTION_SCAN_EXTRA_FILES):
        extra_path = bundle_dir / rel_path
        if extra_path.exists():
            scan_paths.append(extra_path)
            expected_recomputed_scanned.add(rel_path)
    recomputed = scan_evidence_paths(
        scan_paths,
        scope="verify",
        reject_symlinks=True,
    )
    if recomputed.get("ok") is not True:
        review.fail("redaction_scan_recompute_not_ok",
                    "fresh redaction scan over current bundle artifacts and metadata is not ok")
    if recomputed.get("findings") != []:
        review.fail("redaction_scan_recompute_findings_present",
                    "fresh redaction scan found high-confidence secret material")
    if recomputed.get("skipped_files") != []:
        review.fail("redaction_scan_recompute_skipped_files_present",
                    "fresh redaction scan skipped current bundle artifacts or metadata")

    def relative_scanned_files(scan: Mapping[str, Any]) -> set[str] | None:
        scanned = scan.get("scanned_files")
        if not isinstance(scanned, list) or not all(isinstance(item, str) for item in scanned):
            return None
        relative: set[str] = set()
        for item in scanned:
            try:
                relative.add(Path(item).resolve(strict=False).relative_to(bundle_dir).as_posix())
            except ValueError:
                relative.add(item)
        return relative

    recorded_scanned = relative_scanned_files(redaction_scan)
    recomputed_scanned = relative_scanned_files(recomputed)
    if recorded_scanned is None:
        review.fail("redaction_scan_scanned_files_missing", "redaction-scan.json must list scanned_files")
    elif recorded_scanned != expected_scanned:
        review.fail("redaction_scan_scanned_files_mismatch",
                    "redaction-scan.json scanned_files do not match bundle-manifest artifacts except redaction-scan.json")
    if recomputed_scanned is not None and recomputed_scanned != expected_recomputed_scanned:
        review.fail("redaction_scan_recompute_scanned_files_mismatch",
                    "fresh redaction scan did not cover exactly the current bundle artifacts and metadata")
    binary_custody_files = redaction_scan.get("binary_custody_files", [])
    if not isinstance(binary_custody_files, list) or not all(isinstance(item, str) for item in binary_custody_files):
        recorded_binary_custody = None
    else:
        recorded_binary_custody = set()
        for item in binary_custody_files:
            try:
                recorded_binary_custody.add(Path(item).resolve(strict=False).relative_to(bundle_dir).as_posix())
            except ValueError:
                recorded_binary_custody.add(item)
    if recorded_binary_custody is None:
        review.fail("redaction_scan_binary_custody_files_missing",
                    "redaction-scan.json must list retained binary custody files")
    elif recorded_binary_custody != expected_binary_custody:
        review.fail("redaction_scan_binary_custody_files_mismatch",
                    "redaction-scan.json binary_custody_files do not match retained tool snapshots and binary input assets")
    return review.ok


def _verify_production_evidence_operator_manifest(
    operator_manifest: Mapping[str, Any] | None,
    findings: list[dict[str, Any]],
    *,
    label: str = "operator-soak-manifest.json",
    code_prefix: str = "operator_manifest",
) -> bool:
    from mnemosyne.evidence_redaction import manifest_argument_secret_errors

    review = _EvidenceChecks(findings)
    if operator_manifest is None:
        return False
    manifest_payload = json.dumps(operator_manifest, sort_keys=True)
    if "MNEMOSYNE_PROD_" in manifest_payload:
        review.fail(f"{code_prefix}_unresolved_placeholder",
                    f"{label} contains unresolved production placeholders")
    secret_argument_errors = manifest_argument_secret_errors(operator_manifest)
    for error in secret_argument_errors:
        review.fail(f"{code_prefix}_secret_argument", f"{label} {error}")

    validation_scope = operator_manifest.get("validation_scope")
    if not isinstance(validation_scope, Mapping):
        review.fail(f"{code_prefix}_validation_scope_missing", f"{label} is missing validation_scope")
    else:
        if validation_scope.get("production_validated") is not True:
            review.fail(f"{code_prefix}_production_validation_missing", f"{label} is not production validated")
        if validation_scope.get("target_environment") != "production":
            review.fail(f"{code_prefix}_target_missing", f"{label} did not target production")
        if validation_scope.get("operator_asserted") is not True:
            review.fail(f"{code_prefix}_attestation_missing", f"{label} is missing operator attestation")

    checks = operator_manifest.get("checks")
    if not isinstance(checks, list) or not checks:
        review.fail(f"{code_prefix}_checks_missing", f"{label} requires a non-empty checks array")
        return False

    commands: list[str] = []
    for index, check in enumerate(checks, start=1):
        if not isinstance(check, Mapping):
            review.fail(f"{code_prefix}_check_invalid", f"{label} checks[{index}] must be an object")
            continue
        command = check.get("command")
        if not isinstance(command, str) or not command:
            review.fail(f"{code_prefix}_command_invalid",
                        f"{label} checks[{index}].command must be a non-empty string")
            continue
        try:
            _deployment_check_spec(index, dict(check), default_timeout=30.0)
        except ValueError as exc:
            review.fail(f"{code_prefix}_check_spec_invalid",
                        f"{label} checks[{index}] failed deployment-soak preflight validation: {exc}")
            continue
        commands.append(command)

    required_commands = set(PRODUCTION_RELEASE_REQUIRED_COMMANDS)
    provided_commands = set(commands)
    missing = sorted(required_commands - provided_commands)
    if missing:
        review.fail(f"{code_prefix}_required_commands_missing",
                    f"{label} is missing production commands: " + ", ".join(missing))
    extra = sorted(provided_commands - required_commands)
    if extra:
        review.fail(f"{code_prefix}_unknown_commands",
                    f"{label} contains unknown production commands: " + ", ".join(extra))
    duplicates = sorted({command for command in commands if commands.count(command) > 1})
    if duplicates:
        review.fail(f"{code_prefix}_duplicate_commands",
                    f"{label} contains duplicate production commands: " + ", ".join(duplicates))
    return review.ok


def _production_evidence_manifest_commands(manifest: Mapping[str, Any] | None) -> list[str]:
    if manifest is None:
        return []
    checks = manifest.get("checks")
    if not isinstance(checks, list):
        return []
    commands: list[str] = []
    for check in checks:
        if not isinstance(check, Mapping):
            continue
        command = check.get("command")
        if isinstance(command, str) and command:
            commands.append(command)
    return commands


def _production_evidence_manifest_path_rewrites(preflight: Mapping[str, Any] | None) -> dict[str, str]:
    if preflight is None:
        return {}
    input_artifacts = preflight.get("required_input_artifacts")
    rewrites: dict[str, str] = {}

    def record_rewrite(source: str, snapshot: str) -> None:
        if not source or not snapshot:
            return
        snapshot_resolved = str(Path(snapshot).expanduser().resolve(strict=False))
        rewrites[source] = snapshot_resolved
        try:
            rewrites[str(Path(source).expanduser().resolve(strict=False))] = snapshot_resolved
        except (OSError, RuntimeError, ValueError):
            pass

    for artifact in input_artifacts if isinstance(input_artifacts, list) else []:
        if not isinstance(artifact, Mapping):
            continue
        source_path = artifact.get("path")
        snapshot_path = artifact.get("snapshot_path")
        if isinstance(source_path, str) and source_path and isinstance(snapshot_path, str) and snapshot_path:
            record_rewrite(source_path, snapshot_path)
            source_values = artifact.get("source_values", [])
            if isinstance(source_values, list):
                for source_value in source_values:
                    if isinstance(source_value, str):
                        record_rewrite(source_value, snapshot_path)
        files = artifact.get("files")
        if not isinstance(files, list):
            continue
        for file_entry in files:
            if not isinstance(file_entry, Mapping):
                continue
            source_file = file_entry.get("source_path")
            snapshot_file = file_entry.get("snapshot_path")
            if isinstance(source_file, str) and source_file and isinstance(snapshot_file, str) and snapshot_file:
                record_rewrite(source_file, snapshot_file)
    # Retained executable tool references (e.g. --c2pa-tool) are rewritten in the
    # operator manifest to their tool-artifacts/ snapshot exactly as the capture
    # wrapper does (capture-production-evidence.sh tool_path_rewrites, last-wins
    # over the (option, path)-sorted references). Fold the same source->snapshot
    # map in here so the source/operator manifest equivalence check accounts for
    # tool-path rewrites, not only input-artifact rewrites.
    tool_references = preflight.get("executable_tool_references")
    if isinstance(tool_references, list):
        for reference in tool_references:
            if not isinstance(reference, Mapping):
                continue
            source_path = reference.get("path")
            snapshot_path = reference.get("snapshot_path")
            if isinstance(source_path, str) and source_path and isinstance(snapshot_path, str) and snapshot_path:
                record_rewrite(source_path, snapshot_path)
    return rewrites


def _production_evidence_normalize_manifest_value(value: Any, *, path_rewrites: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        normalized = value
        for source_path, snapshot_path in sorted(path_rewrites.items(), key=lambda item: len(item[0]), reverse=True):
            pattern = re.compile(rf"(?<![\w.-]){re.escape(source_path)}(?=$|[\s\"',;:\]\)]|[/\\])")
            normalized = pattern.sub(lambda _match: snapshot_path, normalized)
        return normalized
    if isinstance(value, list):
        return [_production_evidence_normalize_manifest_value(item, path_rewrites=path_rewrites) for item in value]
    if isinstance(value, Mapping):
        return {
            str(key): _production_evidence_normalize_manifest_value(inner, path_rewrites=path_rewrites)
            for key, inner in sorted(value.items(), key=lambda item: str(item[0]))
        }
    return value


def _production_evidence_manifest_check_profile(
    manifest: Mapping[str, Any] | None,
    *,
    path_rewrites: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    if manifest is None:
        return []
    checks = manifest.get("checks")
    if not isinstance(checks, list):
        return []
    rewrites = path_rewrites or {}
    profile: list[dict[str, Any]] = []
    for check in checks:
        if not isinstance(check, Mapping):
            continue
        profile.append(
            _production_evidence_normalize_manifest_value(
                dict(check),
                path_rewrites=rewrites,
            )
        )
    return profile


def _verify_production_evidence_source_soak_manifest(
    source_manifest: Mapping[str, Any] | None,
    operator_manifest: Mapping[str, Any] | None,
    preflight: Mapping[str, Any] | None,
    findings: list[dict[str, Any]],
) -> bool:
    review = _EvidenceChecks(findings)
    _verify_production_evidence_operator_manifest(
        source_manifest,
        findings,
        label="source-soak-manifest.json",
        code_prefix="source_soak_manifest",
    )
    if source_manifest is None or operator_manifest is None:
        return False
    source_commands = _production_evidence_manifest_commands(source_manifest)
    operator_commands = _production_evidence_manifest_commands(operator_manifest)
    path_rewrites = _production_evidence_manifest_path_rewrites(preflight)
    source_profile = _production_evidence_manifest_check_profile(source_manifest, path_rewrites=path_rewrites)
    operator_profile = _production_evidence_manifest_check_profile(operator_manifest)
    source_payload = _production_evidence_normalize_manifest_value(
        dict(source_manifest),
        path_rewrites=path_rewrites,
    )
    operator_payload = _production_evidence_normalize_manifest_value(
        dict(operator_manifest),
        path_rewrites={},
    )
    if source_commands != operator_commands or source_profile != operator_profile:
        review.fail(
            "source_manifest_command_profile_mismatch",
            "source-soak-manifest.json command and argument profile must match "
                "operator-soak-manifest.json after retained input-artifact path rewrites",
        )
    if not _same_json(source_payload, operator_payload):
        review.fail(
            "source_manifest_payload_mismatch",
            "source-soak-manifest.json payload must match operator-soak-manifest.json "
                "after retained input-artifact path rewrites",
        )
    return review.ok


def _production_evidence_path_matches(path_value: Any, *, expected_path: Path) -> bool:
    if not isinstance(path_value, str) or not path_value:
        return False
    try:
        candidate = Path(path_value).expanduser()
        if not candidate.is_absolute():
            candidate = expected_path.parent / candidate
        return candidate.resolve(strict=True) == expected_path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return False


def _verify_production_evidence_manifest_contract(
    *,
    evidence_manifest: Mapping[str, Any] | None,
    deployment_soak: Mapping[str, Any] | None,
    findings: list[dict[str, Any]],
) -> bool:
    review = _EvidenceChecks(findings)
    if evidence_manifest is None:
        return False
    expected_count = len(PRODUCTION_RELEASE_REQUIRED_COMMANDS)
    if evidence_manifest.get("kind") != "mnemosyne.deployment_soak_evidence":
        review.fail("evidence_manifest_kind_invalid", "evidence/manifest.json has unsupported kind")
    if not _same_json(evidence_manifest.get("version"), 1):
        review.fail("evidence_manifest_version_invalid", "evidence/manifest.json requires version 1")
    if evidence_manifest.get("ok") is not True:
        review.fail("evidence_manifest_not_ok", "evidence/manifest.json must confirm ok=true")

    validation_scope = evidence_manifest.get("validation_scope")
    if not isinstance(validation_scope, Mapping):
        review.fail("evidence_manifest_validation_scope_missing",
                    "evidence/manifest.json is missing validation_scope")
    else:
        if validation_scope.get("production_validated") is not True:
            review.fail("evidence_manifest_production_validation_missing",
                        "evidence/manifest.json is not production validated")
        if validation_scope.get("target_environment") != "production":
            review.fail("evidence_manifest_target_missing", "evidence/manifest.json did not target production")
        if validation_scope.get("operator_asserted") is not True:
            review.fail("evidence_manifest_operator_attestation_missing",
                        "evidence/manifest.json is missing operator attestation")

    if not _release_redaction_ok(evidence_manifest):
        review.fail("evidence_manifest_redaction_missing",
                    "evidence/manifest.json redaction flags are incomplete")

    summary = evidence_manifest.get("summary")
    if not isinstance(summary, Mapping):
        review.fail("evidence_manifest_summary_missing", "evidence/manifest.json is missing summary")
    else:
        if not _same_json(summary.get("checks"), expected_count):
            review.fail("evidence_manifest_summary_check_count_mismatch",
                        "evidence/manifest.json summary.checks does not match the frozen production command set")
        if not _same_json(summary.get("required_failures"), 0):
            review.fail("evidence_manifest_required_failures_present",
                        "evidence/manifest.json summary reports required failures")
        if deployment_soak is not None and not _same_json(deployment_soak.get("summary"), summary):
            review.fail("evidence_manifest_summary_mismatch",
                        "evidence/manifest.json summary must match deployment-soak.stdout.json summary")

    checks = evidence_manifest.get("checks")
    report_checks = deployment_soak.get("checks") if isinstance(deployment_soak, Mapping) else None
    if not isinstance(checks, list) or not checks:
        review.fail("evidence_manifest_checks_missing",
                    "evidence/manifest.json requires a non-empty checks array")
        return False
    if len(checks) != expected_count:
        review.fail("evidence_manifest_check_count_mismatch",
                    "evidence/manifest.json checks do not match the frozen production command set")
    commands: list[str] = []
    for index, check in enumerate(checks, start=1):
        if not isinstance(check, Mapping):
            review.fail("evidence_manifest_check_invalid",
                        f"evidence/manifest.json checks[{index}] must be an object")
            continue
        command = check.get("command")
        if not isinstance(command, str) or not command:
            review.fail("evidence_manifest_command_invalid",
                        f"evidence/manifest.json checks[{index}].command must be a non-empty string")
        else:
            commands.append(command)
        if check.get("ok") is not True:
            review.fail("evidence_manifest_check_not_ok", f"evidence/manifest.json checks[{index}] is not ok")
        if check.get("required") is not True:
            review.fail("evidence_manifest_check_not_required",
                        f"evidence/manifest.json checks[{index}] must be required for production evidence")
        if not isinstance(check.get("path"), str) or not check.get("path"):
            review.fail("evidence_manifest_check_path_missing",
                        f"evidence/manifest.json checks[{index}] requires a retained check path")
        check_sha256 = check.get("sha256")
        if not _production_evidence_sha256_digest_ok(check_sha256):
            review.fail("evidence_manifest_check_sha256_missing",
                        f"evidence/manifest.json checks[{index}] requires a sha256 digest")
        if isinstance(report_checks, list) and index <= len(report_checks) and isinstance(report_checks[index - 1], Mapping):
            report_check = report_checks[index - 1]
            evidence_metadata = {
                key: check.get(key)
                for key in ("index", "name", "command", "ok", "required", "evidence_class")
            }
            report_metadata = {
                key: report_check.get(key)
                for key in ("index", "name", "command", "ok", "required", "evidence_class")
            }
            if not _same_json(evidence_metadata, report_metadata):
                review.fail("evidence_manifest_check_metadata_mismatch",
                            "evidence/manifest.json check metadata must match deployment-soak.stdout.json checks")
                break
    required_commands = set(PRODUCTION_RELEASE_REQUIRED_COMMANDS)
    provided_commands = set(commands)
    missing = sorted(required_commands - provided_commands)
    extra = sorted(provided_commands - required_commands)
    duplicates = sorted({command for command in commands if commands.count(command) > 1})
    if missing:
        review.fail("evidence_manifest_required_commands_missing",
                    "evidence/manifest.json is missing production commands: " + ", ".join(missing))
    if extra:
        review.fail("evidence_manifest_unknown_commands",
                    "evidence/manifest.json contains unknown production commands: " + ", ".join(extra))
    if duplicates:
        review.fail("evidence_manifest_duplicate_commands",
                    "evidence/manifest.json contains duplicate production commands: " + ", ".join(duplicates))
    return review.ok


def _verify_production_evidence_deployment_soak_manifest(
    *,
    expected_manifest_path: Path,
    bundle_dir: Path,
    deployment_soak: Mapping[str, Any] | None,
    evidence_manifest: Mapping[str, Any] | None,
    findings: list[dict[str, Any]],
) -> bool:
    review = _EvidenceChecks(findings)
    expected_count = len(PRODUCTION_RELEASE_REQUIRED_COMMANDS)
    if deployment_soak is not None:
        report_manifest = deployment_soak.get("manifest")
        if not isinstance(report_manifest, Mapping):
            review.fail("deployment_soak_manifest_missing",
                        "deployment-soak.stdout.json is missing manifest metadata")
        else:
            report_manifest_path = report_manifest.get("path")
            if not _production_evidence_path_matches(
                report_manifest_path,
                expected_path=expected_manifest_path,
            ):
                review.fail(
                    "deployment_soak_manifest_path_invalid",
                    "deployment-soak.stdout.json manifest.path must resolve to the retained operator-soak-manifest.json",
                )
            if not _same_json(report_manifest.get("check_count"), expected_count):
                review.fail(
                    "deployment_soak_manifest_check_count_mismatch",
                    "deployment-soak.stdout.json manifest.check_count does not match the frozen production command set",
                )
    if evidence_manifest is not None:
        source_manifest = evidence_manifest.get("source_manifest")
        if not _production_evidence_path_matches(
            source_manifest,
            expected_path=expected_manifest_path,
        ):
            review.fail("evidence_manifest_source_manifest_invalid",
                        "evidence/manifest.json source_manifest must resolve to the retained operator-soak-manifest.json")
        files = evidence_manifest.get("files")
        if not isinstance(files, Mapping):
            review.fail("evidence_manifest_files_missing", "evidence/manifest.json is missing files")
        else:
            manifest_path = bundle_dir / "evidence" / "manifest.json"
            try:
                report_path = _release_manifest_path(manifest_path, files.get("report"), "files.report")
                _verify_release_manifest_file(
                    path=report_path,
                    expected_sha256=_release_manifest_expected_sha256(
                        files.get("report_sha256"),
                        "files.report_sha256",
                    ),
                    label="files.report",
                )
                report_payload = _parse_strict_json(report_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError, SystemExit) as exc:
                review.fail("evidence_manifest_report_replay_failed",
                            f"evidence/manifest.json report replay failed: {exc}")
            else:
                if not isinstance(report_payload, Mapping):
                    review.fail("evidence_manifest_report_invalid",
                                "evidence/manifest.json files.report must contain a JSON object")
                elif deployment_soak is not None and not _same_json(dict(report_payload), dict(deployment_soak)):
                    review.fail(
                        "deployment_soak_stdout_report_mismatch",
                        "deployment-soak.stdout.json must equal the digest-bound evidence/manifest.json files.report",
                    )
    return deployment_soak is not None and evidence_manifest is not None and review.ok


def _verify_production_evidence_release_audit(
    *,
    bundle_dir: Path,
    release_audit: Mapping[str, Any] | None,
    deployment_soak: Mapping[str, Any] | None,
    summary: Mapping[str, Any] | None,
    findings: list[dict[str, Any]],
) -> dict[str, Any] | None:
    review = _EvidenceChecks(findings)
    if deployment_soak is not None and deployment_soak.get("ok") is not True:
        review.fail("deployment_soak_stdout_not_ok", "deployment-soak.stdout.json is not ok")
    if release_audit is not None:
        required_sections = {
            "source": Mapping,
            "summary": Mapping,
            "commands": list,
            "provider": Mapping,
        }
        for key, expected_type in required_sections.items():
            value = release_audit.get(key)
            if not isinstance(value, expected_type) or (isinstance(value, list | Mapping) and not value):
                review.fail(f"release_audit_{key}_missing", f"release-audit.json is missing {key}")
        if release_audit.get("ok") is not True:
            review.fail("release_audit_not_ok", "release-audit.json is not ok")
        if release_audit.get("findings") != []:
            review.fail("release_audit_findings_present", "release-audit.json contains findings")
        requirements = release_audit.get("requirements")
        if not isinstance(requirements, Mapping):
            review.fail("release_audit_requirements_missing", "release-audit.json is missing requirements")
        else:
            if requirements.get("require_production_validated") is not True:
                review.fail("release_audit_production_requirement_missing",
                            "release-audit.json did not require production validation")
            if requirements.get("require_provider_forbid_local") is not True:
                review.fail("release_audit_provider_requirement_missing",
                            "release-audit.json did not forbid local providers")
        validation_scope = release_audit.get("validation_scope")
        if not isinstance(validation_scope, Mapping):
            review.fail("release_audit_validation_scope_missing",
                        "release-audit.json is missing validation_scope")
        else:
            if validation_scope.get("production_validated") is not True:
                review.fail("release_audit_production_validation_missing",
                            "release-audit.json is not production validated")
            if validation_scope.get("target_environment") != "production":
                review.fail("release_audit_target_missing", "release-audit.json did not target production")
            if validation_scope.get("operator_asserted") is not True:
                review.fail("release_audit_operator_attestation_missing",
                            "release-audit.json is missing operator attestation")
    evidence_manifest_path = bundle_dir / "evidence" / "manifest.json"
    try:
        recomputed = _build_release_audit_report(
            argparse.Namespace(
                soak_report=None,
                evidence_manifest=str(evidence_manifest_path),
                require_command=None,
                require_provider_check=None,
                require_provider_forbid_local=True,
                require_production_validated=True,
                expected_fingerprint=None,
            )
        )
    except SystemExit as exc:
        review.fail("release_audit_recompute_failed", f"offline release-audit replay failed: {exc}")
        return None
    if recomputed.get("ok") is not True:
        review.fail("release_audit_recompute_not_ok", "offline release-audit replay is not ok")
    if release_audit is not None and recomputed.get("fingerprint") != release_audit.get("fingerprint"):
        review.fail("release_audit_fingerprint_mismatch",
                    "offline release-audit replay fingerprint does not match release-audit.json")
    if release_audit is not None and not _same_json(
        _normalize_release_fingerprint_value(release_audit), _normalize_release_fingerprint_value(recomputed)
    ):
        review.fail("release_audit_replay_mismatch",
                    "release-audit.json must match the offline replay aside from path-like volatile fields")
    if summary is not None and summary.get("release_audit_fingerprint") != recomputed.get("fingerprint"):
        review.fail("summary_release_audit_fingerprint_mismatch",
                    "summary.json release_audit_fingerprint does not match offline replay")
    return recomputed


def cmd_production_evidence_verify(args: argparse.Namespace) -> None:
    bundle_dir = Path(args.bundle_dir).expanduser()
    expected_bundle_fingerprint = None
    expected_bundle_fingerprint_source = None
    findings: list[dict[str, Any]] = []
    review = _EvidenceChecks(findings)
    if bundle_dir.is_symlink():
        raise SystemExit("production evidence bundle path must not be a symlink")
    try:
        resolved_bundle_dir = bundle_dir.resolve(strict=True)
    except OSError as exc:
        raise SystemExit(f"production evidence bundle denied: {exc}") from exc
    if not resolved_bundle_dir.is_dir():
        raise SystemExit("production evidence bundle path must be a directory")
    if args.expected_bundle_fingerprint and args.fingerprint_record:
        expected_bundle_fingerprint = args.expected_bundle_fingerprint.strip()
        expected_bundle_fingerprint_source = "conflicting-sources"
        review.fail("expected_bundle_fingerprint_source_conflict",
                    "use either --fingerprint-record or --expected-bundle-fingerprint, not both")
    elif args.fingerprint_record:
        expected_bundle_fingerprint = _production_evidence_expected_fingerprint_from_record(
            args.fingerprint_record,
            bundle_dir=resolved_bundle_dir,
            findings=findings,
        )
        if expected_bundle_fingerprint:
            expected_bundle_fingerprint_source = "out-of-band-fingerprint-record"
    elif args.expected_bundle_fingerprint:
        expected_bundle_fingerprint = args.expected_bundle_fingerprint.strip()
        expected_bundle_fingerprint_source = "cli-argument"

    def read(name: str, label: str) -> dict[str, Any] | None:
        return _read_json_object_for_evidence(resolved_bundle_dir / name, label, findings, bundle_dir=resolved_bundle_dir)

    summary = read("summary.json", "summary")
    redaction_scan = read("redaction-scan.json", "redaction_scan")
    bundle_manifest = read("bundle-manifest.json", "bundle_manifest")
    release_audit = read("release-audit.json", "release_audit")
    deployment_soak = read("deployment-soak.stdout.json", "deployment_soak_stdout")
    evidence_manifest = read("evidence/manifest.json", "evidence_manifest")
    preflight = read("preflight.json", "preflight")
    operator_manifest = read("operator-soak-manifest.json", "operator_soak_manifest")
    source_soak_manifest = read("source-soak-manifest.json", "source_soak_manifest")
    summary_ok = _verify_production_evidence_summary(
        summary=summary,
        preflight=preflight,
        bundle_dir=resolved_bundle_dir,
        findings=findings,
    )
    preflight_ok = _verify_production_evidence_preflight(
        preflight,
        bundle_dir=resolved_bundle_dir,
        findings=findings,
    )
    operator_manifest_ok = _verify_production_evidence_operator_manifest(operator_manifest, findings)
    source_soak_manifest_ok = _verify_production_evidence_source_soak_manifest(
        source_soak_manifest,
        operator_manifest,
        preflight,
        findings,
    )
    input_artifact_custody_ok = _verify_production_evidence_input_artifact_custody(
        preflight=preflight,
        operator_manifest=operator_manifest,
        bundle_dir=resolved_bundle_dir,
        findings=findings,
    )
    deployment_soak_manifest_ok = _verify_production_evidence_deployment_soak_manifest(
        expected_manifest_path=resolved_bundle_dir / "operator-soak-manifest.json",
        bundle_dir=resolved_bundle_dir,
        deployment_soak=deployment_soak,
        evidence_manifest=evidence_manifest,
        findings=findings,
    )
    evidence_manifest_ok = _verify_production_evidence_manifest_contract(
        evidence_manifest=evidence_manifest,
        deployment_soak=deployment_soak,
        findings=findings,
    )
    bundle_fingerprint = None
    actual_bundle_fingerprint = None
    artifact_count = 0
    actual_files: list[dict[str, Any]] = []
    manifest_review = _EvidenceChecks(findings)
    if bundle_manifest is not None:
        bundle_fingerprint, actual_bundle_fingerprint, actual_files = (
            _verify_production_evidence_bundle_manifest(
                bundle_dir=resolved_bundle_dir,
                bundle_manifest=bundle_manifest,
                summary=summary,
                expected_bundle_fingerprint=expected_bundle_fingerprint,
                findings=findings,
            )
        )
        artifact_count = len(actual_files)
    manifest_ok = bundle_manifest is not None and manifest_review.ok
    redaction_scan_ok = _verify_production_evidence_redaction_scan(
        redaction_scan,
        bundle_dir=resolved_bundle_dir,
        actual_files=actual_files,
        preflight=preflight,
        findings=findings,
    )
    recomputed_release_audit = _verify_production_evidence_release_audit(
        bundle_dir=resolved_bundle_dir,
        release_audit=release_audit,
        deployment_soak=deployment_soak,
        summary=summary,
        findings=findings,
    )
    expected_bundle_fingerprint_present = bool(expected_bundle_fingerprint)
    internal_consistency_only = bool(args.internal_consistency_only)
    if expected_bundle_fingerprint_present and internal_consistency_only:
        review.fail("expected_bundle_fingerprint_mode_conflict",
                    "use either custody fingerprint input or --internal-consistency-only, not both")
    if not expected_bundle_fingerprint_present and not internal_consistency_only:
        review.fail(
            "expected_bundle_fingerprint_missing",
            "production evidence custody review requires --fingerprint-record or "
            "--expected-bundle-fingerprint from an out-of-band fingerprint record; use "
            "--internal-consistency-only only for local diagnostics",
        )
    if expected_bundle_fingerprint_present and not internal_consistency_only and not args.report_output:
        review.fail(
            "report_output_missing",
            "production evidence custody review requires --report-output outside the "
            "bundle so reviewer guidance and row review are retained",
        )
    row_review = _production_evidence_row_review(preflight)
    report = {
        "ok": not findings,
        "bundle_dir": str(resolved_bundle_dir),
        "bundle_fingerprint": bundle_fingerprint,
        "expected_bundle_fingerprint": expected_bundle_fingerprint,
        "expected_bundle_fingerprint_present": expected_bundle_fingerprint_present,
        "expected_bundle_fingerprint_source": expected_bundle_fingerprint_source,
        "actual_bundle_fingerprint": actual_bundle_fingerprint,
        "internal_consistency_only": internal_consistency_only,
        "artifact_count": artifact_count,
        "release_audit_fingerprint": recomputed_release_audit.get("fingerprint")
        if isinstance(recomputed_release_audit, Mapping)
        else None,
        "row_review": row_review,
        "reviewer_guidance": _production_evidence_reviewer_guidance(
            findings=findings,
            row_review=row_review,
            internal_consistency_only=internal_consistency_only,
        ),
        "checks": {
            "summary": summary_ok,
            "preflight": preflight_ok,
            "redaction_scan": redaction_scan_ok,
            "bundle_manifest": manifest_ok,
            "operator_manifest": operator_manifest_ok,
            "source_soak_manifest": source_soak_manifest_ok,
            "input_artifact_custody": input_artifact_custody_ok,
            "deployment_soak_manifest": deployment_soak_manifest_ok,
            "evidence_manifest": evidence_manifest_ok,
            "deployment_soak_stdout": deployment_soak is not None and deployment_soak.get("ok") is True,
            "release_audit_replay": isinstance(recomputed_release_audit, Mapping)
            and recomputed_release_audit.get("ok") is True,
        },
        "findings": findings,
    }
    _write_production_evidence_verify_report(
        report=report,
        report_output=args.report_output,
        bundle_dir=resolved_bundle_dir,
    )
    emit(report)
    if findings:
        raise SystemExit(1)


def _tls_target(args: argparse.Namespace) -> tuple[str, int, str]:
    if args.url:
        parsed = urlsplit(args.url)
        if parsed.scheme != "https":
            raise SystemExit("--url must use https:// for tls-cert-check.")
        if not parsed.hostname:
            raise SystemExit("--url must include a hostname.")
        host = parsed.hostname
        port = int(parsed.port or 443)
    else:
        if not args.host:
            raise SystemExit("tls-cert-check requires --url or --host.")
        host = args.host
        port = int(args.port)
    return host, port, args.server_name or host


def _cert_name(value: Any) -> str:
    if not isinstance(value, tuple):
        return ""
    parts: list[str] = []
    for relative_name in value:
        if not isinstance(relative_name, tuple):
            continue
        for item in relative_name:
            if isinstance(item, tuple) and len(item) == 2:
                parts.append(f"{item[0]}={item[1]}")
    return ", ".join(parts)


def _parse_cert_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    return datetime.strptime(value, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=UTC)


def _tls_version(value: str) -> ssl.TLSVersion:
    versions = {
        "TLSv1.2": ssl.TLSVersion.TLSv1_2,
        "TLSv1.3": ssl.TLSVersion.TLSv1_3,
    }
    return versions[value]


def cmd_tls_cert_check(args: argparse.Namespace) -> None:
    host, port, server_name = _tls_target(args)
    if args.timeout <= 0:
        raise SystemExit("--timeout must be greater than 0.")
    if args.min_days_valid < 0:
        raise SystemExit("--min-days-valid must be zero or greater.")

    target = {
        "host": host,
        "port": port,
        "server_name": server_name,
        "ca_file_configured": bool(args.ca_file),
        "minimum_tls_version": args.min_tls_version,
    }
    try:
        context = ssl.create_default_context(cafile=args.ca_file)
        context.minimum_version = _tls_version(args.min_tls_version)
        started = time.monotonic()
        with socket.create_connection((host, port), timeout=args.timeout) as raw_socket:
            with context.wrap_socket(raw_socket, server_hostname=server_name) as tls_socket:
                certificate = tls_socket.getpeercert()
                tls_version = tls_socket.version()
                cipher = tls_socket.cipher()
        latency_ms = round((time.monotonic() - started) * 1000, 3)
    except (OSError, ssl.SSLError, ValueError) as exc:
        emit(
            {
                "ok": False,
                "target": target,
                "error": str(exc),
                "checks": {
                    "chain_valid": False,
                    "hostname_valid": False,
                    "min_days_valid": False,
                },
            }
        )
        raise SystemExit(1) from exc

    not_before = _parse_cert_time(certificate.get("notBefore"))
    not_after = _parse_cert_time(certificate.get("notAfter"))
    days_remaining = ((not_after - datetime.now(UTC)).total_seconds() / 86_400) if not_after else None
    subject_alt_names = [
        {"type": str(kind), "value": str(value)}
        for kind, value in certificate.get("subjectAltName", [])
        if isinstance(kind, str)
    ]
    min_days_ok = days_remaining is not None and days_remaining >= args.min_days_valid
    report = {
        "ok": bool(min_days_ok),
        "target": target,
        "tls": {
            "version": tls_version,
            "cipher": cipher[0] if cipher else None,
            "latency_ms": latency_ms,
        },
        "certificate": {
            "subject": _cert_name(certificate.get("subject")),
            "issuer": _cert_name(certificate.get("issuer")),
            "serial_number": certificate.get("serialNumber"),
            "not_before": not_before.isoformat() if not_before else None,
            "not_after": not_after.isoformat() if not_after else None,
            "days_remaining": round(days_remaining, 3) if days_remaining is not None else None,
            "subject_alt_names": subject_alt_names,
        },
        "checks": {
            "chain_valid": True,
            "hostname_valid": True,
            "min_days_valid": min_days_ok,
            "min_days_required": args.min_days_valid,
        },
    }
    emit(report)
    if not report["ok"]:
        raise SystemExit(1)


def _load_x509_certificate(path: str | Path) -> x509.Certificate:
    from cryptography import x509

    try:
        return x509.load_pem_x509_certificate(Path(path).expanduser().read_bytes())
    except Exception as exc:  # noqa: BLE001 - deployment checks return structured failures.
        raise ValueError(f"could not load certificate {path}: {exc}") from exc


def _x509_time(certificate: x509.Certificate, attr: str) -> datetime:

    utc_attr = f"{attr}_utc"
    value = getattr(certificate, utc_attr, None)
    if value is None:
        value = getattr(certificate, attr)
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
    return value


def _x509_sans(certificate: x509.Certificate) -> tuple[list[str], list[str]]:
    from cryptography import x509

    try:
        san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return [], []
    dns_names = [str(value) for value in san.get_values_for_type(x509.DNSName)]
    ip_addresses = [str(value) for value in san.get_values_for_type(x509.IPAddress)]
    return dns_names, ip_addresses


def _x509_matches_hostname(certificate: x509.Certificate, hostname: str) -> bool:

    dns_names, ip_addresses = _x509_sans(certificate)
    try:
        host_ip = ipaddress.ip_address(hostname)
    except ValueError:
        host_ip = None
    if host_ip is not None:
        return any(host_ip == ipaddress.ip_address(item) for item in ip_addresses)
    normalized = hostname.rstrip(".").lower()
    for pattern in dns_names:
        candidate = pattern.rstrip(".").lower()
        if candidate.startswith("*."):
            suffix = candidate[1:]
            if normalized.endswith(suffix) and normalized.count(".") == candidate.count("."):
                return True
        elif candidate == normalized:
            return True
    return False


def _x509_report(certificate: x509.Certificate, *, now: datetime) -> dict[str, Any]:

    not_before = _x509_time(certificate, "not_valid_before")
    not_after = _x509_time(certificate, "not_valid_after")
    dns_names, ip_addresses = _x509_sans(certificate)
    return {
        "subject": certificate.subject.rfc4514_string(),
        "issuer": certificate.issuer.rfc4514_string(),
        "serial_sha256": sha256(str(certificate.serial_number).encode("utf-8")).hexdigest()[:16],
        "not_before": not_before.isoformat(),
        "not_after": not_after.isoformat(),
        "days_remaining": round((not_after - now).total_seconds() / 86400, 3),
        "subject_alt_names": {
            "dns": dns_names,
            "ip": ip_addresses,
        },
    }


def _hostname_checks(certificate: x509.Certificate, hostnames: list[str]) -> dict[str, bool]:

    return {hostname: _x509_matches_hostname(certificate, hostname) for hostname in hostnames}


def cmd_tls_rotation_plan_check(args: argparse.Namespace) -> None:
    hostnames = [item.strip() for item in (args.hostname or []) for item in item.split(",") if item.strip()]
    if not hostnames:
        raise SystemExit("tls-rotation-plan-check requires --hostname or MNEMOSYNE_TLS_ROTATION_HOSTNAMES")
    if args.min_current_days_valid < 0 or args.min_candidate_days_valid < 0 or args.min_overlap_days < 0:
        raise SystemExit("TLS rotation day thresholds must be zero or greater.")

    now = datetime.now(UTC)
    try:
        current = _load_x509_certificate(args.current_cert_file)
        candidate = _load_x509_certificate(args.candidate_cert_file)
    except ValueError as exc:
        emit({"ok": False, "error": str(exc)})
        raise SystemExit(1) from exc

    current_not_before = _x509_time(current, "not_valid_before")
    current_not_after = _x509_time(current, "not_valid_after")
    candidate_not_before = _x509_time(candidate, "not_valid_before")
    candidate_not_after = _x509_time(candidate, "not_valid_after")
    overlap_start = max(now, current_not_before, candidate_not_before)
    overlap_end = min(current_not_after, candidate_not_after)
    overlap_days = max(0.0, (overlap_end - overlap_start).total_seconds() / 86400)
    current_days = (current_not_after - now).total_seconds() / 86400
    candidate_days = (candidate_not_after - now).total_seconds() / 86400
    current_hostname_checks = _hostname_checks(current, hostnames)
    candidate_hostname_checks = _hostname_checks(candidate, hostnames)
    issuer_continuity = current.issuer == candidate.issuer
    checks = {
        "current_min_days_valid": current_days >= args.min_current_days_valid,
        "candidate_min_days_valid": candidate_days >= args.min_candidate_days_valid,
        "overlap_valid": overlap_days >= args.min_overlap_days,
        "hostnames_valid": all(current_hostname_checks.values()) and all(candidate_hostname_checks.values()),
        "issuer_continuity_valid": issuer_continuity or not args.require_issuer_continuity,
    }
    ok = all(checks.values())
    report = {
        "ok": ok,
        "config": {
            "hostnames": hostnames,
            "min_current_days_valid": args.min_current_days_valid,
            "min_candidate_days_valid": args.min_candidate_days_valid,
            "min_overlap_days": args.min_overlap_days,
            "require_issuer_continuity": bool(args.require_issuer_continuity),
        },
        "current": _x509_report(current, now=now),
        "candidate": _x509_report(candidate, now=now),
        "rotation": {
            "overlap_days": round(overlap_days, 3),
            "current_hostname_checks": current_hostname_checks,
            "candidate_hostname_checks": candidate_hostname_checks,
            "issuer_continuity": issuer_continuity,
        },
        "checks": checks,
    }
    emit(report)
    if not ok:
        raise SystemExit(1)


def _load_tls_lifecycle_ops_bundle(args: argparse.Namespace) -> Mapping[str, Any]:
    if bool(args.bundle) == bool(args.bundle_json):
        raise SystemExit("tls-lifecycle-ops-check requires exactly one of --bundle or --bundle-json")
    try:
        loaded = (
            json.loads(Path(args.bundle).expanduser().read_text(encoding="utf-8"))
            if args.bundle
            else json.loads(args.bundle_json)
        )
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"TLS lifecycle ops bundle is not valid JSON: {exc}") from exc
    if not isinstance(loaded, Mapping):
        raise SystemExit("TLS lifecycle ops bundle must be a JSON object")
    return loaded


def _tls_lifecycle_hash_present(value: Any) -> bool:
    return "sha256:" in str(value or "").lower()


def _tls_lifecycle_hostnames(raw: Any, findings: list[dict[str, str]]) -> list[str]:
    if not isinstance(raw, list):
        findings.append(_ops_finding("tls_hostnames_invalid", "issuance.hostnames must be a list"))
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


def cmd_tls_lifecycle_ops_check(args: argparse.Namespace) -> None:
    bundle = _load_tls_lifecycle_ops_bundle(args)
    ops = _OpsChecks(bundle, "tls lifecycle ops")

    validation_raw = bundle.get("validation_scope")
    validation_present = isinstance(validation_raw, Mapping)
    validation = validation_raw if validation_present else {}
    validation_ok = (
        args.allow_non_production
        or (
            validation.get("production_validated") is True
            and validation.get("target_environment") == "production"
            and validation.get("operator_asserted") is True
            and bool(validation.get("run_id"))
            and bool(validation.get("started_at"))
            and bool(validation.get("completed_at"))
        )
    )
    if not args.allow_non_production:
        if validation.get("production_validated") is not True:
            ops.fail("production_validation_missing", "TLS lifecycle evidence must be production validated")
        if validation.get("target_environment") != "production":
            ops.fail("production_target_missing", "TLS lifecycle target environment must be production")
        if validation.get("operator_asserted") is not True:
            ops.fail("operator_attestation_missing", "TLS lifecycle evidence requires operator attestation")
        for field in ("run_id", "started_at", "completed_at"):
            if not validation.get(field):
                ops.fail("validation_field_missing", f"validation_scope.{field} is required")
    ops.record(
        "validation_scope", validation_ok,
        production_validated=validation.get("production_validated") is True,
        target_environment=validation.get("target_environment"),
        operator_asserted=validation.get("operator_asserted") is True,
    )

    issuance_raw = bundle.get("issuance")
    issuance_present = isinstance(issuance_raw, Mapping)
    issuance = issuance_raw if issuance_present else {}
    hostnames = _tls_lifecycle_hostnames(issuance.get("hostnames"), ops.findings)
    issuer = str(issuance.get("provider") or issuance.get("issuer") or "").strip().lower()
    issuer_local = issuer in {"", "local", "self-signed", "self_signed", "test", "manual", "none"}
    issuance_ok = ops.verify(
        (issuance_present, "missing_issuance_section", "TLS lifecycle bundle requires issuance section"),
        (issuance.get("ok") is True, "tls_issuance_not_ok", "issuance evidence must be ok"),
        (not issuer_local, "tls_issuer_local", "production TLS issuance must use a non-local CA/ACME provider"),
        (issuance.get("self_signed") is not True,
         "tls_self_signed", "production TLS certificate must not be self-signed"),
        (len(hostnames) >= args.min_hostnames,
         "tls_hostname_coverage_low", "TLS issuance hostname coverage is below threshold"),
        (_tls_lifecycle_hash_present(issuance.get("order_id_sha256") or issuance.get("request_id_sha256")),
         "tls_order_hash_missing", "TLS issuance requires hashed CA/ACME order or request id"),
        (_tls_lifecycle_hash_present(issuance.get("certificate_serial_sha256")),
         "tls_certificate_serial_missing", "TLS issuance requires hashed certificate serial"),
        (_tls_lifecycle_hash_present(issuance.get("chain_sha256")),
         "tls_chain_hash_missing", "TLS issuance requires certificate-chain hash"),
    )
    ops.record(
        "issuance", issuance_ok,
        provider=issuance.get("provider"),
        hostnames=hostnames,
        certificate_serial_sha256_present=_tls_lifecycle_hash_present(issuance.get("certificate_serial_sha256")),
        chain_sha256_present=_tls_lifecycle_hash_present(issuance.get("chain_sha256")),
    )

    renewal_raw = bundle.get("renewal")
    renewal_present = isinstance(renewal_raw, Mapping)
    renewal = renewal_raw if renewal_present else {}
    current_days = ops.number(
        renewal.get('current_days_remaining'), "renewal.current_days_remaining", "tls_current_days_invalid",
        required=True,
    )
    candidate_days = ops.number(
        renewal.get('candidate_days_remaining'), "renewal.candidate_days_remaining", "tls_candidate_days_invalid",
        required=True,
    )
    overlap_days = ops.number(
        renewal.get('overlap_days'), "renewal.overlap_days", "tls_overlap_days_invalid", required=True,
    )
    renewal_ok = ops.verify(
        (renewal_present, "missing_renewal_section", "TLS lifecycle bundle requires renewal section"),
        (not renewal_present or renewal.get("ok") is True,
         "tls_renewal_not_ok", "TLS lifecycle renewal evidence must be ok"),
        *((renewal.get(flag) is True, "tls_renewal_control_missing", f"renewal.{flag} is not proven")
          for flag in ("automation_enabled", "renewal_executed", "next_renewal_scheduled", "dry_run_passed")),
        (current_days >= args.min_current_days_valid,
         "tls_current_validity_low", "current certificate validity is below threshold"),
        (candidate_days >= args.min_candidate_days_valid,
         "tls_candidate_validity_low", "candidate certificate validity is below threshold"),
        (overlap_days >= args.min_overlap_days, "tls_overlap_low", "certificate overlap is below threshold"),
    )
    ops.record(
        "renewal", renewal_ok,
        current_days_remaining=current_days,
        candidate_days_remaining=candidate_days,
        overlap_days=overlap_days,
        automation_enabled=renewal.get("automation_enabled") is True,
        renewal_executed=renewal.get("renewal_executed") is True,
    )

    deployment_raw = bundle.get("deployment")
    deployment_present = isinstance(deployment_raw, Mapping)
    deployment = deployment_raw if deployment_present else {}
    endpoint = str(deployment.get("endpoint_url") or deployment.get("url") or "")
    endpoint_local = any(token in endpoint.lower() for token in ("localhost", "127.0.0.1", "[::1]"))
    deployed_serial = str(deployment.get("deployed_serial_sha256") or "")
    candidate_serial = str(deployment.get("candidate_serial_sha256") or issuance.get("certificate_serial_sha256") or "")
    deployment_ok = ops.verify(
        (deployment_present, "missing_deployment_section", "TLS lifecycle bundle requires deployment section"),
        (deployment.get("ok") is True, "tls_deployment_not_ok", "deployment evidence must be ok"),
        (endpoint.startswith("https://"), "tls_endpoint_not_https", "deployed TLS endpoint must be HTTPS"),
        (not endpoint_local or args.allow_localhost, "tls_endpoint_local", "production TLS endpoint must be non-local"),
        (_tls_lifecycle_hash_present(deployed_serial) and deployed_serial == candidate_serial,
         "tls_deployed_serial_mismatch", "deployed certificate serial must match issued candidate hash"),
        *((deployment.get(flag) is True, "tls_deployment_control_missing",
           f"deployment.{flag} is not proven")
          for flag in ("chain_verified", "hostname_verified", "reload_verified", "zero_downtime_reload",)),
    )
    ops.record(
        "deployment", deployment_ok,
        endpoint_https=endpoint.startswith("https://"),
        endpoint_local=endpoint_local,
        deployed_serial_matches_candidate=bool(deployed_serial) and deployed_serial == candidate_serial,
        reload_verified=deployment.get("reload_verified") is True,
    )

    secret_raw = bundle.get("secret_distribution")
    secret_present = isinstance(secret_raw, Mapping)
    secret_distribution = secret_raw if secret_present else {}
    key_source = str(secret_distribution.get("private_key_source") or secret_distribution.get("source") or "").strip().lower()
    key_source_local = key_source in {"", "local", "file", "filesystem", "env", "test", "none"}
    secret_ok = ops.verify(
        (secret_present,
         "missing_secret_distribution_section", "TLS lifecycle bundle requires secret_distribution section"),
        (secret_distribution.get("ok") is True,
         "tls_secret_distribution_not_ok", "secret distribution evidence must be ok"),
        (not key_source_local,
         "tls_key_source_local", "TLS private key custody must use non-local secret manager custody"),
        (_tls_lifecycle_hash_present(secret_distribution.get("deployed_key_id_sha256")),
         "tls_key_id_hash_missing", "secret distribution requires hashed deployed key id"),
        *((secret_distribution.get(flag) is True, "tls_secret_control_missing",
           f"secret_distribution.{flag} is not proven")
          for flag in ("private_key_material_omitted", "least_privilege_permissions", "key_rotation_supported",
                       "rollback_key_revocation_ready",)),
    )
    ops.record(
        "secret_distribution", secret_ok,
        private_key_source=secret_distribution.get("private_key_source") or secret_distribution.get("source"),
        key_source_local=key_source_local,
        deployed_key_id_hash_present=_tls_lifecycle_hash_present(secret_distribution.get("deployed_key_id_sha256")),
    )

    monitoring_raw = bundle.get("monitoring")
    monitoring = monitoring_raw if isinstance(monitoring_raw, Mapping) else {}
    monitoring_flags = {
        "expiry_alert_configured": monitoring.get("expiry_alert_configured") is True,
        "renewal_failure_alert_configured": monitoring.get("renewal_failure_alert_configured") is True,
        "cert_mismatch_alert_configured": monitoring.get("cert_mismatch_alert_configured") is True,
        "revocation_checked": monitoring.get("revocation_checked") is True,
    }
    missing_monitoring = [flag for flag, ok in monitoring_flags.items() if not ok]
    monitoring_ok = monitoring.get("ok") is True and not missing_monitoring
    if monitoring.get("ok") is not True:
        ops.fail("tls_monitoring_not_ok", "TLS lifecycle monitoring evidence must be ok")
    for flag in missing_monitoring:
        ops.fail("tls_monitoring_missing", f"monitoring.{flag} is not proven")
    ops.checks.append({"name": "monitoring", "ok": monitoring_ok, **monitoring_flags})

    redaction = ops.redaction(
        bundle.get("redaction"),
        _OPS_OMISSIONS["tls-lifecycle-ops-check"],
        _forbidden_raw_paths(bundle, fragments=_TLS_LIFECYCLE_RAW_FRAGMENTS),
        "TLS lifecycle bundle contains raw private key/cert/token/log fields",
        missing="redaction.{} is not proven", flag_code="tls_redaction_flag_missing", raw_code="tls_raw_field_present",
    )

    ops.emit(
        args.expected_fingerprint, "TLS lifecycle ops bundle", redaction,
        bundle={
            "name": bundle.get("name"),
            "validation_scope_present": validation_present,
            "issuance_present": issuance_present,
            "renewal_present": renewal_present,
            "deployment_present": deployment_present,
            "secret_distribution_present": secret_present,
        },
        requirements={
            **_report_options(args, "min_hostnames", "min_current_days_valid", "min_candidate_days_valid",
                              "min_overlap_days"),
            "allow_non_production": bool(args.allow_non_production),
            "allow_localhost": bool(args.allow_localhost),
        },
    )


def _read_provider_manifest(path: str | None) -> dict[str, Any]:
    if not path:
        return {}
    manifest = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise SystemExit("--provider-manifest must point to a JSON object")
    return manifest


def _manifest_value(value: Any) -> Any:
    if isinstance(value, dict) and set(value) == {"env"}:
        env_name = str(value["env"])
        env_value = os.environ.get(env_name)
        if env_value is None:
            raise SystemExit(f"provider manifest requires environment variable {env_name}")
        return env_value
    return value


def _manifest_string_list(value: Any, *, field: str) -> list[str]:
    resolved = _manifest_value(value)
    if isinstance(resolved, str):
        return [item.strip() for item in resolved.split(",") if item.strip()]
    if isinstance(resolved, list) and all(isinstance(item, str) and item.strip() for item in resolved):
        return [item.strip() for item in resolved]
    raise SystemExit(f"provider manifest field {field} must be a string list or comma-separated string")


def _manifest_bool(value: Any, *, field: str) -> bool:
    resolved = _manifest_value(value)
    if isinstance(resolved, bool):
        return resolved
    if isinstance(resolved, str):
        normalized = resolved.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    raise SystemExit(f"provider manifest field {field} must be a boolean")


def _apply_manifest_fields(args: argparse.Namespace, fields: dict[str, Any], mapping: dict[str, str]) -> None:
    for source, target in mapping.items():
        if source in fields and fields[source] is not None:
            setattr(args, target, _manifest_value(fields[source]))


def apply_provider_manifest(args: argparse.Namespace) -> dict[str, Any]:
    manifest = _read_provider_manifest(getattr(args, "provider_manifest", None))
    if not manifest:
        return {"name": None, "required_checks": [], "forbid_local": False}
    providers = manifest.get("providers", {})
    if not isinstance(providers, dict):
        raise SystemExit("provider manifest field 'providers' must be an object")
    retrieval = providers.get("retrieval", {})
    if isinstance(retrieval, dict):
        _apply_manifest_fields(
            args,
            retrieval.get("embedding", {}) if isinstance(retrieval.get("embedding", {}), dict) else {},
            {
                "provider": "embedding_provider",
                "url": "embedding_url",
                "model": "embedding_model",
                "api_key": "embedding_api_key",
                "dims": "embedding_dims",
                "timeout_seconds": "retrieval_timeout",
            },
        )
        _apply_manifest_fields(
            args,
            retrieval.get("reranker", {}) if isinstance(retrieval.get("reranker", {}), dict) else {},
            {
                "provider": "reranker_provider",
                "url": "reranker_url",
                "model": "reranker_model",
                "api_key": "reranker_api_key",
                "timeout_seconds": "retrieval_timeout",
            },
        )
        _apply_manifest_fields(
            args,
            retrieval,
            {
                "lexical_provider": "lexical_provider",
                "lexical_command": "lexical_command",
                "lexical_backend": "lexical_backend",
                "graph_provider": "graph_provider",
                "graph_command": "graph_command",
                "graph_backend": "graph_backend",
            },
        )
        _apply_manifest_fields(
            args,
            retrieval.get("lexical", {}) if isinstance(retrieval.get("lexical", {}), dict) else {},
            {
                "provider": "lexical_provider",
                "command": "lexical_command",
                "backend": "lexical_backend",
                "timeout_seconds": "retrieval_timeout",
            },
        )
        _apply_manifest_fields(
            args,
            retrieval.get("graph", {}) if isinstance(retrieval.get("graph", {}), dict) else {},
            {
                "provider": "graph_provider",
                "command": "graph_command",
                "backend": "graph_backend",
                "timeout_seconds": "retrieval_timeout",
            },
        )
    media = providers.get("media", {})
    if isinstance(media, dict):
        _apply_manifest_fields(
            args,
            media.get("extractor", {}) if isinstance(media.get("extractor", {}), dict) else {},
            {
                "command": "media_extractor_command",
                "timeout_seconds": "media_extractor_timeout",
            },
        )
        _apply_manifest_fields(
            args,
            media.get("embedding", {}) if isinstance(media.get("embedding", {}), dict) else {},
            {
                "provider": "media_embedding_provider",
                "command": "media_embedding_command",
                "dims": "media_embedding_dims",
                "timeout_seconds": "media_embedding_timeout",
            },
        )
    object_key = providers.get("object_key", {})
    if isinstance(object_key, dict):
        _apply_manifest_fields(
            args,
            object_key,
            {
                "provider": "object_key_provider",
                "command": "object_key_command",
                "timeout_seconds": "object_key_timeout",
                "store": "object_key_store",
            },
        )
        if object_key.get("required") is True:
            args.object_store_encryption = "aesgcm"
    parametric = providers.get("parametric", {})
    if isinstance(parametric, dict):
        _apply_manifest_fields(
            args,
            parametric,
            {
                "provider": "parametric_provider",
                "command": "parametric_command",
                "adapter_kind": "parametric_adapter_kind",
                "timeout_seconds": "parametric_timeout",
            },
        )
    entity_resolver = providers.get("entity_resolver", {})
    if isinstance(entity_resolver, dict):
        _apply_manifest_fields(
            args,
            entity_resolver,
            {
                "provider": "entity_resolver_provider",
                "command": "entity_resolver_command",
                "timeout_seconds": "entity_resolver_timeout",
            },
        )
    candidate_extractor = providers.get("candidate_extractor", {})
    if isinstance(candidate_extractor, dict):
        _apply_manifest_fields(
            args,
            candidate_extractor,
            {
                "provider": "candidate_extractor_provider",
                "command": "candidate_extractor_command",
                "timeout_seconds": "candidate_extractor_timeout",
            },
        )
    summarizer = providers.get("summarizer", {})
    if isinstance(summarizer, dict):
        _apply_manifest_fields(
            args,
            summarizer,
            {
                "provider": "summarizer_provider",
                "command": "summarizer_command",
                "timeout_seconds": "summarizer_timeout",
            },
        )
    lesson_distiller = providers.get("lesson_distiller", {})
    if isinstance(lesson_distiller, dict):
        _apply_manifest_fields(
            args,
            lesson_distiller,
            {
                "provider": "lesson_distiller_provider",
                "command": "lesson_distiller_command",
                "timeout_seconds": "lesson_distiller_timeout",
            },
        )
    skill_inducer = providers.get("skill_inducer", {})
    if isinstance(skill_inducer, dict):
        _apply_manifest_fields(
            args,
            skill_inducer,
            {
                "provider": "skill_inducer_provider",
                "command": "skill_inducer_command",
                "timeout_seconds": "skill_inducer_timeout",
            },
        )
    session_secret = providers.get("session_secret", {})
    if isinstance(session_secret, dict):
        _apply_manifest_fields(
            args,
            session_secret,
            {
                "command": "session_secret_command",
                "timeout_seconds": "session_secret_command_timeout",
            },
        )
    oidc = providers.get("oidc", {})
    if isinstance(oidc, dict):
        _apply_manifest_fields(
            args,
            oidc,
            {
                "jwks": "provider_oidc_jwks",
                "jwks_file": "provider_oidc_jwks_file",
                "jwks_url": "provider_oidc_jwks_url",
                "allow_insecure_jwks_url": "provider_oidc_allow_insecure_jwks_url",
                "issuer": "provider_oidc_issuer",
                "audience": "provider_oidc_audience",
                "authz_policy": "provider_oidc_authz_policy",
                "authz_policy_file": "provider_oidc_authz_policy_file",
                "timeout_seconds": "provider_oidc_timeout",
                "jwks_max_bytes": "provider_oidc_jwks_max_bytes",
            },
        )
    residency_policy = providers.get("residency_policy", {})
    if isinstance(residency_policy, dict):
        if "allowed_residencies" in residency_policy and residency_policy["allowed_residencies"] is not None:
            args.allowed_residency = _manifest_string_list(
                residency_policy["allowed_residencies"],
                field="providers.residency_policy.allowed_residencies",
            )
        if "runtime_residency" in residency_policy and residency_policy["runtime_residency"] is not None:
            args.runtime_residency = _manifest_value(residency_policy["runtime_residency"])
        if (
            "allowed_residency_transfers" in residency_policy
            and residency_policy["allowed_residency_transfers"] is not None
        ):
            args.allowed_residency_transfer = _manifest_string_list(
                residency_policy["allowed_residency_transfers"],
                field="providers.residency_policy.allowed_residency_transfers",
            )
        if (
            "require_runtime_residency" in residency_policy
            and residency_policy["require_runtime_residency"] is not None
        ):
            args.require_runtime_residency = _manifest_bool(
                residency_policy["require_runtime_residency"],
                field="providers.residency_policy.require_runtime_residency",
            )
    required = manifest.get("required_checks", [])
    if not isinstance(required, list) or not all(isinstance(item, str) for item in required):
        raise SystemExit("provider manifest field 'required_checks' must be an array of strings")
    forbid_local = bool(manifest.get("forbid_local", False))
    return {"name": manifest.get("name"), "required_checks": required, "forbid_local": forbid_local}


def _is_local_retrieval_backend(name: str | None) -> bool:
    normalized = str(name or "").strip().lower()
    return normalized in {
        "local",
        "local-bm25-lite",
        "local-fts",
        "bm25-lite",
        "local-ppr",
        "ppr-lite",
    } or normalized.startswith("local-")


def enforce_provider_manifest_policy(
    checks: dict[str, dict[str, Any]],
    manifest: dict[str, Any],
) -> bool:
    ok = True
    if manifest.get("forbid_local"):
        for check_name in ("embedding", "reranker"):
            check = checks.get(check_name, {})
            if check.get("ok") and check.get("provider") in {"local", "local-hashing", "hashing", "local-similarity"}:
                check["ok"] = False
                check["error"] = "provider manifest forbids local retrieval providers"
                ok = False
        backend_check = checks.get("retrieval_backends", {})
        if backend_check.get("ok") and (
            backend_check.get("lexical_local") or backend_check.get("graph_local")
        ):
            backend_check["ok"] = False
            backend_check["error"] = "provider manifest forbids local retrieval backends"
            ok = False
    for check_name in manifest.get("required_checks", []):
        check = checks.get(check_name)
        if check is None:
            checks[check_name] = {"ok": False, "error": "required check was not executed"}
            ok = False
        elif check.get("skipped"):
            check["ok"] = False
            check["error"] = "required check was skipped"
            ok = False
        elif not check.get("ok"):
            ok = False
    return ok


def _read_hosted_llm_manifest(path: str) -> dict[str, Any]:
    try:
        manifest = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"hosted LLM manifest denied: {exc}") from exc
    if not isinstance(manifest, dict):
        raise SystemExit("hosted LLM manifest must be a JSON object")
    providers = manifest.get("providers")
    if not isinstance(providers, list) or not providers:
        raise SystemExit("hosted LLM manifest requires a non-empty providers array")
    return manifest


def _is_loopback_host(host: str | None) -> bool:
    from mnemosyne.network_safety import is_loopback_host

    return is_loopback_host(host)


def _hosted_check_allowed_internal_hosts() -> tuple[str, ...]:
    """Internal hostnames hosted checks may probe (operator allowlist).

    Self-hosted deployments serve the hosted dashboard, MCP, and role-LLM
    surfaces on private addresses behind the internal ingress. The
    network-safety guard blocks private resolution by default; this is the
    explicit operator-scoped escape hatch, matching the Vault/Ollama/retrieval
    and OIDC provider paths (``MNEMOSYNE_*_ALLOWED_INTERNAL_HOSTS``). HTTPS is
    still required for allowlisted hosts.
    """

    raw = os.environ.get("MNEMOSYNE_HOSTED_CHECK_ALLOWED_INTERNAL_HOSTS", "")
    return tuple(host.strip() for host in raw.split(",") if host.strip())


def _validate_hosted_fetch_url(url: str, *, allow_insecure_localhost: bool) -> ValidatedFetchUrl:
    from mnemosyne.network_safety import validate_fetch_url

    try:
        return validate_fetch_url(
            url,
            allow_insecure_localhost=allow_insecure_localhost,
            allow_internal_hosts=_hosted_check_allowed_internal_hosts(),
            purpose="provider url",
        )
    except ValueError as exc:
        message = str(exc)
        if "requires https unless insecure localhost is explicitly allowed" in message:
            message = "hosted provider checks require https unless --allow-insecure-localhost is set"
        raise ValueError(message) from exc


def _validate_hosted_url(url: str, *, allow_insecure_localhost: bool) -> tuple[str, str]:
    validated = _validate_hosted_fetch_url(url, allow_insecure_localhost=allow_insecure_localhost)
    return validated.origin, validated.host


def _hosted_provider_request(provider: Mapping[str, Any], *, default_timeout: float) -> tuple[dict[str, Any], float]:
    request_payload = provider.get("request")
    if request_payload is None:
        request_payload = {
            "tenant_id": "hosted-provider-health",
            "payload": {"query": "Mnemosyne hosted provider health check"},
            "evidence": [
                {
                    "cid": "health-cid",
                    "content": "Provider Health is configured.",
                    "source_type": "hosted-llm-check",
                }
            ],
            "candidates": [
                {
                    "signature": "provider-health",
                    "query": "provider health",
                    "candidate_subject": "Provider Health",
                    "candidate_predicate": "is",
                    "candidate_object": "configured",
                }
            ],
        }
    if not isinstance(request_payload, Mapping):
        raise ValueError("provider request must be a JSON object")
    timeout = float(provider.get("timeout_seconds", default_timeout))
    return dict(request_payload), timeout


def _hosted_provider_api_key(provider: Mapping[str, Any]) -> tuple[str | None, str | None]:
    if provider.get("api_key_env"):
        env_name = str(provider["api_key_env"])
        value = os.environ.get(env_name)
        if not value:
            raise ValueError(f"api key env {env_name} is not set")
        return value, env_name
    if provider.get("api_key"):
        raise ValueError("hosted provider api_key must not be inline; use api_key_env or command-backed custody")
    return None, None


def _extract_openai_chat_payload(raw: Mapping[str, Any], *, role: str) -> Mapping[str, Any]:
    choices = raw.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("openai-chat-json response requires choices array")
    choice = choices[0]
    if not isinstance(choice, Mapping):
        raise ValueError("openai-chat-json choice must be an object")
    message = choice.get("message")
    content = message.get("content") if isinstance(message, Mapping) else choice.get("text")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("openai-chat-json response requires message content")
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        if role == "summarizer":
            return {"summary": content}
        raise ValueError("openai-chat-json message content must be JSON for this role") from None
    if not isinstance(parsed, Mapping):
        raise ValueError("openai-chat-json message content must decode to a JSON object")
    return parsed


def _hosted_role_payload(raw: Mapping[str, Any], *, protocol: str, role: str) -> Mapping[str, Any]:
    if protocol == "role-json":
        return raw
    if protocol == "openai-chat-json":
        return _extract_openai_chat_payload(raw, role=role)
    raise ValueError(f"unsupported hosted provider protocol {protocol}")


def _validate_hosted_role_payload(role: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    if role == "candidate_extractor":
        candidates = payload.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise ValueError("candidate extractor response requires non-empty candidates array")
        required = {"signature", "query", "candidate_subject", "candidate_predicate", "candidate_object"}
        first = candidates[0]
        if not isinstance(first, Mapping) or not required.issubset(first):
            raise ValueError("candidate extractor candidate is missing required fields")
        return {"candidate_count": len(candidates), "signatures": [str(item.get("signature")) for item in candidates[:5]]}
    if role == "summarizer":
        summary = payload.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("summarizer response requires non-empty summary")
        return {"summary_length": len(summary)}
    if role == "entity_resolver":
        candidates = payload.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise ValueError("entity resolver response requires non-empty candidates array")
        entity_keys = [str(item.get("entity_key") or "") for item in candidates if isinstance(item, Mapping)]
        if not entity_keys or not all(entity_keys):
            raise ValueError("entity resolver response requires entity_key on every candidate")
        return {"entity_count": len(entity_keys), "entity_keys": entity_keys[:5]}
    if role == "lesson_distiller":
        lessons = payload.get("lessons")
        if not isinstance(lessons, list) or not lessons:
            raise ValueError("lesson distiller response requires non-empty lessons array")
        first = lessons[0]
        if not isinstance(first, Mapping):
            raise ValueError("lesson distiller lesson must be an object")
        if not isinstance(first.get("content"), str) or not first["content"].strip():
            raise ValueError("lesson distiller lesson requires non-empty content")
        signature = first.get("failure_signature") or first.get("signature")
        if not isinstance(signature, str) or not signature.strip():
            raise ValueError("lesson distiller lesson requires failure_signature")
        return {
            "lesson_count": len(lessons),
            "failure_signatures": [
                str(item.get("failure_signature") or item.get("signature"))
                for item in lessons[:5]
                if isinstance(item, Mapping)
            ],
        }
    if role == "skill_inducer":
        procedures = payload.get("procedures")
        if not isinstance(procedures, list) or not procedures:
            raise ValueError("skill inducer response requires non-empty procedures array")
        first = procedures[0]
        if not isinstance(first, Mapping):
            raise ValueError("skill inducer procedure must be an object")
        if not isinstance(first.get("name"), str) or not first["name"].strip():
            raise ValueError("skill inducer procedure requires non-empty name")
        if not isinstance(first.get("body"), str) or not first["body"].strip():
            raise ValueError("skill inducer procedure requires non-empty body")
        if not isinstance(first.get("signature"), Mapping):
            raise ValueError("skill inducer procedure requires signature object")
        return {
            "procedure_count": len(procedures),
            "procedure_names": [
                str(item.get("name"))
                for item in procedures[:5]
                if isinstance(item, Mapping)
            ],
        }
    raise ValueError(f"unsupported hosted provider role {role}")


def _hosted_llm_fingerprint(report: Mapping[str, Any]) -> str:
    stable = {
        "manifest": report.get("manifest"),
        "required_roles": report.get("required_roles"),
        "checks": [
            {
                "name": item.get("name"),
                "role": item.get("role"),
                "protocol": item.get("protocol"),
                "ok": item.get("ok"),
                "provider_kind": item.get("provider_kind"),
                "contract": item.get("contract"),
            }
            for item in report.get("checks", [])
            if isinstance(item, Mapping)
        ],
    }
    return sha256(json.dumps(stable, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _run_hosted_provider_check(
    provider: Mapping[str, Any],
    *,
    default_timeout: float,
    allow_insecure_localhost: bool,
) -> dict[str, Any]:
    from mnemosyne.network_safety import safe_urlopen

    name = str(provider.get("name") or provider.get("role") or "hosted-provider")
    role = str(provider["role"])
    protocol = str(provider.get("protocol") or "role-json")
    url = str(provider["url"])
    request_payload, timeout = _hosted_provider_request(provider, default_timeout=default_timeout)
    api_key, api_key_source = _hosted_provider_api_key(provider)
    validated_url = _validate_hosted_fetch_url(
        url,
        allow_insecure_localhost=allow_insecure_localhost,
    )
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "mnemosyne-hosted-llm-check/1",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body = json.dumps(request_payload).encode("utf-8")
    request = urlrequest.Request(url, data=body, headers=headers, method=str(provider.get("method") or "POST").upper())
    started = time.monotonic()
    with safe_urlopen(request, validated=validated_url, timeout=timeout) as response:
        status_code = int(getattr(response, "status", response.getcode()))
        raw_bytes = response.read(int(provider.get("max_response_bytes", 65536)))
    duration_ms = round((time.monotonic() - started) * 1000, 3)
    raw = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("hosted provider response must be a JSON object")
    payload = _hosted_role_payload(raw, protocol=protocol, role=role)
    contract = _validate_hosted_role_payload(role, payload)
    return {
        "name": name,
        "role": role,
        "ok": True,
        "provider_kind": "hosted_http",
        "protocol": protocol,
        "origin": validated_url.origin,
        "host_sha256": sha256(validated_url.host.encode("utf-8")).hexdigest()[:16],
        "status_code": status_code,
        "duration_ms": duration_ms,
        "auth": {
            "api_key_present": bool(api_key),
            "api_key_source": api_key_source,
            "authorization_redacted": bool(api_key),
        },
        "contract": contract,
        "response_keys": sorted(str(key) for key in raw.keys()),
    }


def cmd_hosted_llm_check(args: argparse.Namespace) -> None:
    manifest = _read_hosted_llm_manifest(args.hosted_llm_manifest)
    required_roles = manifest.get("required_roles", ["candidate_extractor", "summarizer", "entity_resolver"])
    if not isinstance(required_roles, list) or not all(isinstance(item, str) for item in required_roles):
        raise SystemExit("hosted LLM manifest required_roles must be an array of strings")
    checks: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    for index, provider in enumerate(manifest["providers"], start=1):
        if not isinstance(provider, Mapping):
            checks.append({"index": index, "ok": False, "error": "provider must be a JSON object"})
            continue
        try:
            check = _run_hosted_provider_check(
                provider,
                default_timeout=args.timeout,
                allow_insecure_localhost=args.allow_insecure_localhost,
            )
            check["index"] = index
        except Exception as exc:  # noqa: BLE001 - deployment checks return structured failures.
            check = {
                "index": index,
                "name": str(provider.get("name") or provider.get("role") or f"provider-{index}"),
                "role": str(provider.get("role") or ""),
                "ok": False,
                "provider_kind": "hosted_http",
                "error": str(exc),
            }
        checks.append(check)
    for check in checks:
        if check.get("ok") is not True:
            findings.append(
                {
                    "code": "provider_check_failed",
                    "message": f"hosted provider {check.get('name') or check.get('index')} did not pass",
                }
            )
    for role in required_roles:
        role_checks = [item for item in checks if item.get("role") == role]
        if not role_checks:
            findings.append({"code": "missing_required_role", "message": f"hosted role {role} is missing"})
        elif not any(item.get("ok") is True for item in role_checks):
            findings.append({"code": "required_role_failed", "message": f"hosted role {role} did not pass"})
    if manifest.get("forbid_local") is True and args.allow_insecure_localhost:
        findings.append({"code": "local_provider_allowed", "message": "forbid_local manifest cannot allow insecure localhost"})
    report = {
        "ok": not findings,
        "manifest": {
            "name": manifest.get("name"),
            "provider_count": len(manifest["providers"]),
            "forbid_local": bool(manifest.get("forbid_local", False)),
        },
        "required_roles": sorted(required_roles),
        "redaction": {
            "authorization_header_redacted": True,
            "request_body_omitted": True,
            "response_body_omitted": True,
        },
        "checks": checks,
        "findings": findings,
    }
    report["fingerprint"] = _hosted_llm_fingerprint(report)
    report["expected_fingerprint_present"] = bool(args.expected_fingerprint)
    if args.expected_fingerprint and args.expected_fingerprint.strip().lower() != report["fingerprint"]:
        report["ok"] = False
        report["findings"].append({"code": "fingerprint_mismatch", "message": "hosted LLM check fingerprint mismatch"})
    emit(report)
    if not report["ok"]:
        raise SystemExit(1)


def _provider_latency_summary_ms(values: list[float]) -> dict[str, float | int]:
    ordered = sorted(values)
    p50_index = min(len(ordered) - 1, int(len(ordered) * 0.50))
    p95_index = min(len(ordered) - 1, int(len(ordered) * 0.95))
    return {
        "samples": len(ordered),
        "p50_latency_ms": ordered[p50_index],
        "p95_latency_ms": ordered[p95_index],
        "max_latency_ms": max(ordered),
    }


def _run_provider_latency_samples(samples: int, callback: Any) -> tuple[Any, dict[str, float | int]]:
    result: Any = None
    durations: list[float] = []
    for _ in range(max(1, samples)):
        start = time.perf_counter()
        result = callback()
        durations.append((time.perf_counter() - start) * 1000.0)
    return result, _provider_latency_summary_ms(durations)


def _native_retrieval_probe(args: argparse.Namespace) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[str]]:
    """Probe the native Postgres lexical + graph retrieval against a seeded
    health tenant, returning ``{top_id, hit_count}`` probes for provider-check.

    Native FTS + recursive-PPR are the deployed retrieval backends (provider
    kind ``postgres``); this proves they answer a live query, mirroring the
    probe the ``command`` provider path already emits. The ``provider-health``
    tenant is deterministic and idempotent (content-addressed CIDs dedupe
    re-seeds), and isolated from tenant data by RLS.
    """
    from mnemosyne.models import Evidence, Relation
    from mnemosyne.postgres_engine import PostgresEngine, PostgresUnavailableError

    errors: list[str] = []
    dsn = getattr(args, "postgres_dsn", None) or default_postgres_dsn()
    if not dsn:
        return None, None, ["native retrieval probe requires --postgres-dsn or MNEMOSYNE_POSTGRES_DSN"]
    tenant = "provider-health"
    try:
        engine = PostgresEngine(dsn, require_safe_role=bool(getattr(args, "postgres_require_safe_role", False)))
    except PostgresUnavailableError as exc:
        return None, None, [f"native retrieval probe engine unavailable: {exc}"]
    try:
        engine.ensure_tenant_and_branch(tenant, "main")
    except Exception:  # noqa: BLE001 - tenant/branch may already exist; seed writes below confirm.
        pass
    try:
        evidence_cid = engine.append_evidence(
            Evidence(
                tenant_id=tenant,
                user_id=tenant,
                actor="system",
                source_type="provider-health",
                content="provider health check retrieval lexical probe signal for the native backend",
                metadata={"reality_class": "grounded"},
                trust_tier=0,
                access_policy={"tenant": tenant},
            )
        )
        # The graph_ppr relation-hit security filter drops relations without a
        # trusted source-evidence CID, so bind the seeded health evidence.
        engine.add_relation(
            Relation(
                tenant_id=tenant,
                source="provider health retrieval signal",
                predicate="relates_to",
                target="native retrieval health node",
                source_evidence_cids=[evidence_cid],
            )
        )
    except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
        errors.append(f"native retrieval probe seed failed: {exc}")

    lexical_probe: dict[str, Any] | None = None
    graph_probe: dict[str, Any] | None = None
    if args.lexical_provider in {"postgres", "native"}:
        try:
            hits = engine.lexical_search(
                "provider health check retrieval",
                k=1,
                filt={"tenant_id": tenant, "branch": "main"},
            )
            if not hits:
                raise ValueError("native lexical provider returned no health-check hits")
            lexical_probe = {"hit_count": len(hits), "top_id": hits[0].id}
        except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
            errors.append(f"native lexical provider failed: {exc}")
    if args.graph_provider in {"postgres", "native"}:
        try:
            hits = engine.graph_ppr(
                ["provider", "health", "retrieval"],
                1,
                tenant_id=tenant,
                branch="main",
            )
            if not hits:
                raise ValueError("native graph provider returned no health-check hits")
            graph_probe = {"hit_count": len(hits), "top_id": hits[0].id}
        except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
            errors.append(f"native graph provider failed: {exc}")
    return lexical_probe, graph_probe, errors


# signature + one Description tEXt chunk + IEND, with valid CRCs
_PROVIDER_HEALTH_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00+tEXtDescription\x00Mnemosyne provider health check\xcf\xe1\xa8`"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _seed_provider_health_parametric_corpus(args: argparse.Namespace) -> list[str]:
    """Seed (idempotently) a minimal real training corpus for the parametric
    provider-check probe and return its evidence cids.

    The command trainer (``infra/providers/parametric-trainer.py``) trains on the
    tenant's embedded evidence restricted to the ``source_ids`` train split and
    hard-requires >=4 rows spanning >=2 trust tiers. The health probe therefore
    seeds four ``provider-health`` evidence rows across two trust tiers and hands
    their cids to the trainer as the train split, so the sub-check genuinely
    exercises the B9 trainer on adequate real evidence instead of a synthetic
    two-id proposal that can never satisfy the threshold. Content-addressed cids
    dedupe re-seeds (idempotent), RLS isolates the health tenant, and the engine's
    deterministic 1024-dim hashing embeddings give the rows real (non-zero) signal.
    """
    from mnemosyne.models import Evidence
    from mnemosyne.postgres_engine import PostgresEngine

    dsn = getattr(args, "postgres_dsn", None) or default_postgres_dsn()
    if not dsn:
        raise ValueError(
            "parametric provider-check requires --postgres-dsn or MNEMOSYNE_POSTGRES_DSN "
            "to seed the provider-health training corpus"
        )
    tenant = "provider-health"
    engine = PostgresEngine(dsn, require_safe_role=bool(getattr(args, "postgres_require_safe_role", False)))
    try:
        engine.ensure_tenant_and_branch(tenant, "main")
    except Exception:  # noqa: BLE001 - tenant/branch may already exist; the appends below confirm.
        pass
    # Two high-trust (label 1) + two low-trust (label 0) rows => >=4 rows, two classes.
    corpus = [
        ("provider health parametric high-trust signal: ingest provenance verified", 5),
        ("provider health parametric high-trust signal: gate promotion recorded", 5),
        ("provider health parametric low-trust signal: unverified external note", 0),
        ("provider health parametric low-trust signal: transient probe artifact", 0),
    ]
    cids: list[str] = []
    for content, trust_tier in corpus:
        cids.append(
            engine.append_evidence(
                Evidence(
                    tenant_id=tenant,
                    user_id=tenant,
                    actor="system",
                    source_type="provider-health-parametric",
                    content=content,
                    metadata={"reality_class": "grounded"},
                    trust_tier=trust_tier,
                    access_policy={"tenant": tenant},
                )
            )
        )
    return cids


def cmd_provider_check(args: argparse.Namespace) -> None:
    from mnemosyne.gate import RegressionCase
    from mnemosyne.ingestion import residency_policy_report
    from mnemosyne.learning import Lesson, Procedure
    from mnemosyne.models import Evidence, Hit
    from mnemosyne.oidc_jwks import load_oidc_authorization_policy, load_oidc_jwks
    from mnemosyne.parametric import (
        CommandParametricTrainer,
        ParametricArtifactStore,
        ParametricTier,
        protected_suite_report,
    )
    from mnemosyne.retrieval import CommandMediaEmbeddingProvider, HttpEmbeddingProvider, embed_query
    from mnemosyne.security import SessionAuthError, SessionIdentity, SessionTokenVerifier, load_session_secret_command

    manifest = apply_provider_manifest(args)
    latency_samples = max(1, int(getattr(args, "provider_latency_samples", 1)))
    max_provider_p95_latency_ms = float(getattr(args, "max_provider_p95_latency_ms", 2000.0))
    checks: dict[str, dict[str, Any]] = {}
    ok = True
    try:
        adapters = load_retrieval_adapters(args)
        embedding_cache: dict[str, object] | None = None
        if isinstance(adapters.embedding, HttpEmbeddingProvider):
            embedding_cache = adapters.embedding.cache_report()
            adapters = replace(adapters, embedding=replace(adapters.embedding, cache_size=0))
        vector, latency = _run_provider_latency_samples(
            latency_samples,
            lambda: embed_query(adapters.embedding, "Mnemosyne provider health check"),
        )
        latency_ok = float(latency["p95_latency_ms"]) <= max_provider_p95_latency_ms
        checks["embedding"] = {
            "ok": latency_ok,
            "provider": args.embedding_provider,
            "dimensions": len(vector),
            "model": args.embedding_model,
            "latency": latency,
        }
        if embedding_cache is not None:
            checks["embedding"]["cache"] = embedding_cache
            # The normalized vector always has the configured width; only the raw response shows truncation.
            native = len(adapters.embedding.raw_embedding("Mnemosyne provider health check"))
            checks["embedding"]["native_dimensions"] = native
            if native > len(vector):
                checks["embedding"]["warning"] = (
                    f"model returns {native} dimensions; vectors are truncated to {len(vector)}"
                )
        if not latency_ok:
            ok = False
            checks["embedding"]["error"] = "embedding p95 latency exceeds provider-check threshold"
    except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
        ok = False
        checks["embedding"] = {"ok": False, "provider": args.embedding_provider, "error": str(exc)}
        adapters = None

    try:
        reranker = adapters.reranker if adapters else load_retrieval_adapters(args).reranker
        hits = [
            Hit(
                id="a",
                kind="evidence",
                tenant_id="health",
                branch="main",
                text="irrelevant text",
                score=0.1,
                channel="health",
            ),
            Hit(
                id="b",
                kind="evidence",
                tenant_id="health",
                branch="main",
                text="provider health check",
                score=0.1,
                channel="health",
            ),
        ]
        ranked, latency = _run_provider_latency_samples(
            latency_samples,
            lambda: reranker.rerank("provider health", hits, k=2),
        )
        if not ranked:
            raise ValueError("reranker returned no health-check hits")
        latency_ok = float(latency["p95_latency_ms"]) <= max_provider_p95_latency_ms
        checks["reranker"] = {
            "ok": latency_ok,
            "provider": args.reranker_provider,
            "top_id": ranked[0].id if ranked else None,
            "model": args.reranker_model,
            "latency": latency,
        }
        if not latency_ok:
            ok = False
            checks["reranker"]["error"] = "reranker p95 latency exceeds provider-check threshold"
    except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
        ok = False
        checks["reranker"] = {"ok": False, "provider": args.reranker_provider, "error": str(exc)}

    lexical_backend = str(args.lexical_backend or "").strip()
    graph_backend = str(args.graph_backend or "").strip()
    retrieval_backend_ok = bool(lexical_backend and graph_backend)
    lexical_probe: dict[str, Any] | None = None
    graph_probe: dict[str, Any] | None = None
    retrieval_errors: list[str] = []
    # Native (postgres) lexical/graph providers are the deployed self-hosted
    # backends; probe them against a seeded health tenant so the non-local
    # backend proves a live retrieval (previously only the command path emitted
    # a probe, leaving native deployments without lexical_probe/graph_probe).
    # Gated on a real Postgres backend + DSN so non-postgres provider-check runs
    # (local/sqlite contexts) keep the prior no-probe behaviour.
    native_backend_available = (
        getattr(args, "backend", "") == "postgres"
        and bool(getattr(args, "postgres_dsn", None) or default_postgres_dsn())
    )
    if native_backend_available and (
        args.lexical_provider in {"postgres", "native"} or args.graph_provider in {"postgres", "native"}
    ):
        native_lexical_probe, native_graph_probe, native_errors = _native_retrieval_probe(args)
        if native_lexical_probe is not None:
            lexical_probe = native_lexical_probe
        if native_graph_probe is not None:
            graph_probe = native_graph_probe
        if native_errors:
            retrieval_backend_ok = False
            retrieval_errors.extend(native_errors)
    if args.lexical_provider == "command":
        try:
            if adapters is None or adapters.lexical_retriever is None:
                raise ValueError("command lexical provider was not configured")
            lexical_hits = adapters.lexical_retriever.search(
                "provider health",
                tenant_id="provider-health",
                branch="main",
                k=1,
                filt={"tenant_id": "provider-health", "branch": "main"},
            )
            if not lexical_hits:
                raise ValueError("command lexical provider returned no health-check hits")
            lexical_probe = {"hit_count": len(lexical_hits), "top_id": lexical_hits[0].id}
        except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
            retrieval_backend_ok = False
            retrieval_errors.append(f"lexical provider failed: {exc}")
    if args.graph_provider == "command":
        try:
            if adapters is None or adapters.graph_retriever is None:
                raise ValueError("command graph provider was not configured")
            graph_hits = adapters.graph_retriever.search(
                ["provider", "health"],
                tenant_id="provider-health",
                branch="main",
                k=1,
            )
            if not graph_hits:
                raise ValueError("command graph provider returned no health-check hits")
            graph_probe = {"hit_count": len(graph_hits), "top_id": graph_hits[0].id}
        except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
            retrieval_backend_ok = False
            retrieval_errors.append(f"graph provider failed: {exc}")
    checks["retrieval_backends"] = {
        "ok": retrieval_backend_ok,
        "lexical_provider": args.lexical_provider,
        "lexical_backend": lexical_backend,
        "lexical_command_configured": bool(args.lexical_command),
        "lexical_probe": lexical_probe,
        "graph_provider": args.graph_provider,
        "graph_backend": graph_backend,
        "graph_command_configured": bool(args.graph_command),
        "graph_probe": graph_probe,
        "lexical_local": _is_local_retrieval_backend(lexical_backend),
        "graph_local": _is_local_retrieval_backend(graph_backend),
    }
    if not checks["retrieval_backends"]["ok"]:
        ok = False
        checks["retrieval_backends"]["error"] = (
            "; ".join(retrieval_errors) if retrieval_errors else "retrieval backends require lexical and graph backend names"
        )

    try:
        # real bytes, no caption: proves the extractor reads media, not caller metadata
        extracted = load_media_extractor(args).extract(
            _PROVIDER_HEALTH_PNG,
            media_type="image/png",
            modality="image",
            metadata={},
        )
        checks["media_extractor"] = {
            "ok": True,
            "provider": "command" if args.media_extractor_command else "embedded",
            "text_length": len(extracted.text),
            "reads_bytes": bool(extracted.text.strip()),
            "sources": extracted.sources,
        }
    except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
        ok = False
        checks["media_extractor"] = {"ok": False, "provider": "command", "error": str(exc)}

    if args.media_embedding_provider == "command":
        try:
            if not args.media_embedding_command:
                raise ValueError("command media embedding provider requires --media-embedding-command")
            vector = CommandMediaEmbeddingProvider(
                args.media_embedding_command,
                dims=int(args.media_embedding_dims),
                timeout_seconds=float(args.media_embedding_timeout),
                max_media_bytes=max_ingest_bytes(args),
            ).embed_media(
                b"Mnemosyne media embedding provider health check",
                media_type="image/png",
                modality="image",
                metadata={"description": "Mnemosyne media embedding provider health check"},
            )
            checks["media_embedding"] = {
                "ok": True,
                "provider": "command",
                "dimensions": len(vector),
            }
        except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
            ok = False
            checks["media_embedding"] = {"ok": False, "provider": "command", "error": str(exc)}
    else:
        checks["media_embedding"] = {"ok": True, "provider": "none", "skipped": True}

    if args.parametric_provider == "command":
        try:
            if not args.parametric_command:
                raise ValueError("command parametric provider requires --parametric-command")
            with tempfile.TemporaryDirectory(prefix="mnemosyne-parametric-check-") as tmp:
                tier = ParametricTier(
                    ParametricArtifactStore(Path(tmp)),
                    trainer=CommandParametricTrainer(
                        args.parametric_command,
                        adapter_kind=args.parametric_adapter_kind,
                        timeout_seconds=float(args.parametric_timeout),
                    ),
                )
                # Seed a real >=4-row / two-trust-tier corpus and hand the trainer
                # its cids as the train split so the probe genuinely trains the B9
                # adapter on adequate real evidence (see _seed_... for why). When
                # no Postgres DSN is configured (local dev / the standalone
                # command-contract probe), fall back to a synthetic four-id split
                # so the trainer's propose/rollback JSON contract stays checkable
                # without a database. This does NOT weaken the production gate: a
                # production capture always supplies a DSN (every other prod
                # sub-check — postgres-role, retrieval-ops, the native retrieval
                # probe — also fails closed without one), so the real corpus is
                # always used there; a real trainer handed synthetic ids would
                # reject them and fail closed, only a fake/contract trainer passes.
                if getattr(args, "postgres_dsn", None) or default_postgres_dsn():
                    train_cids = _seed_provider_health_parametric_corpus(args)
                else:
                    train_cids = [f"provider-health-synthetic-{index}" for index in range(4)]
                artifact = tier.propose_from_lessons(
                    "provider-health",
                    [
                        Lesson(
                            tenant_id="provider-health",
                            lesson_type="behavior",
                            failure_signature="provider-health",
                            content="provider health check",
                            status="active",
                            origin="curated",
                            id=cid,
                        )
                        for cid in train_cids[:2]
                    ],
                    [
                        Procedure(
                            tenant_id="provider-health",
                            kind="skill",
                            name=f"provider-health-{index}",
                            body="provider health check",
                            signature={"check": "parametric"},
                            status="validated",
                            origin="curated",
                            id=cid,
                        )
                        for index, cid in enumerate(train_cids[2:])
                    ],
                )
                protected_cases = [
                    RegressionCase(
                        id="provider-health-protected",
                        signature="parametric provider health",
                        query="parametric provider health",
                        expected_substring="provider health",
                        tier="smoke",
                        protected=True,
                    )
                ]
                rolled_back = tier.rollback(artifact, "provider health rollback", protected_cases=protected_cases)
            checks["parametric"] = {
                "ok": True,
                "provider": "command",
                "adapter_kind": artifact.adapter_kind,
                "artifact_id": artifact.id,
                "rollback_ref": rolled_back.rollback_ref,
                "protected_suite": protected_suite_report(protected_cases),
            }
        except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
            ok = False
            checks["parametric"] = {"ok": False, "provider": "command", "error": str(exc)}
    else:
        checks["parametric"] = {"ok": True, "provider": "local", "skipped": True}

    sample_evidence = [
        Evidence(
            tenant_id="provider-health",
            user_id="provider-health",
            actor="user",
            source_type="provider-check",
            content="Provider Health is configured.",
            trust_tier=0,
            # an extractor must cite the evidence it read; the probe sample needs an id to cite
            cid="provider-health-sample",
        )
    ]
    sample_candidates = [
        {
            "signature": "provider-health",
            "query": "provider health",
            "candidate_subject": "Provider Health",
            "candidate_predicate": "is",
            "candidate_object": "configured",
            "entity_key": "provider-health",
        }
    ]
    if args.candidate_extractor_provider in {"command", "http"}:
        check_provider = "hosted_http" if args.candidate_extractor_provider == "http" else "command"
        try:
            extractor = load_candidate_extractor(args)
            if extractor is None:
                raise ValueError(f"{check_provider} candidate extractor was not configured")
            extracted = extractor.extract("provider-health", {}, sample_evidence)
            candidates = extracted["candidates"]
            if not candidates:
                raise ValueError("candidate extractor did not return candidates")
            checks["candidate_extractor"] = {
                "ok": True,
                "provider": check_provider,
                "strategy": extracted["details"]["strategy"],
                "candidate_count": len(candidates),
                "signatures": [str(item["signature"]) for item in candidates],
            }
        except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
            ok = False
            checks["candidate_extractor"] = {"ok": False, "provider": check_provider, "error": str(exc)}
    elif "candidate_extractor" in manifest.get("required_checks", []):
        checks["candidate_extractor"] = {"ok": True, "provider": "deterministic", "skipped": True}

    if args.summarizer_provider in {"command", "http"}:
        check_provider = "hosted_http" if args.summarizer_provider == "http" else "command"
        try:
            summarizer = load_consolidation_summarizer(args)
            if summarizer is None:
                raise ValueError(f"{check_provider} summarizer was not configured")
            summary = summarizer.summarize("provider-health", sample_evidence)
            if not summary or not str(summary.get("summary") or "").strip():
                raise ValueError("summarizer did not return a summary")
            checks["summarizer"] = {
                "ok": True,
                "provider": check_provider,
                "strategy": summary["strategy"],
                "summary_length": len(str(summary["summary"])),
                "evidence_count": summary["evidence_count"],
            }
        except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
            ok = False
            checks["summarizer"] = {"ok": False, "provider": check_provider, "error": str(exc)}
    elif "summarizer" in manifest.get("required_checks", []):
        checks["summarizer"] = {"ok": True, "provider": "deterministic", "skipped": True}

    if args.entity_resolver_provider in {"command", "http"}:
        check_provider = "hosted_http" if args.entity_resolver_provider == "http" else "command"
        try:
            resolver = load_entity_resolver(args)
            if resolver is None:
                raise ValueError(f"{check_provider} entity resolver was not configured")
            resolved = resolver.resolve("provider-health", sample_candidates)
            entity_keys = [str(item.get("entity_key") or "") for item in resolved["candidates"]]
            if not entity_keys or not all(entity_keys):
                raise ValueError("entity resolver did not return entity keys")
            checks["entity_resolver"] = {
                "ok": True,
                "provider": check_provider,
                "strategy": resolved["details"]["strategy"],
                "entity_keys": entity_keys,
                "resolved_entity_count": len(resolved["details"]["resolved_entities"]),
            }
        except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
            ok = False
            checks["entity_resolver"] = {"ok": False, "provider": check_provider, "error": str(exc)}
    else:
        checks["entity_resolver"] = {"ok": True, "provider": "deterministic", "skipped": True}

    if args.lesson_distiller_provider in {"command", "http"}:
        check_provider = "hosted_http" if args.lesson_distiller_provider == "http" else "command"
        try:
            distiller = load_lesson_distiller(args)
            if distiller is None:
                raise ValueError(f"{check_provider} lesson distiller was not configured")
            distilled = distiller.distill("provider-health", sample_candidates)
            lessons = distilled["lessons"]
            if not lessons:
                raise ValueError("lesson distiller did not return lessons")
            for lesson in lessons:
                if not str(lesson.get("content") or "").strip():
                    raise ValueError("lesson distiller returned a lesson without content")
                if not str(lesson.get("failure_signature") or "").strip():
                    raise ValueError("lesson distiller returned a lesson without failure_signature")
            checks["lesson_distiller"] = {
                "ok": True,
                "provider": check_provider,
                "strategy": distilled["details"]["strategy"],
                "lesson_count": len(lessons),
                "failure_signatures": [str(item["failure_signature"]) for item in lessons[:5]],
            }
        except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
            ok = False
            checks["lesson_distiller"] = {"ok": False, "provider": check_provider, "error": str(exc)}
    elif "lesson_distiller" in manifest.get("required_checks", []):
        checks["lesson_distiller"] = {"ok": True, "provider": "deterministic", "skipped": True}

    if args.skill_inducer_provider in {"command", "http"}:
        check_provider = "hosted_http" if args.skill_inducer_provider == "http" else "command"
        try:
            inducer = load_procedure_inducer(args)
            if inducer is None:
                raise ValueError(f"{check_provider} skill inducer was not configured")
            induced = inducer.induce("provider-health", sample_candidates)
            procedures = induced["procedures"]
            if not procedures:
                raise ValueError("skill inducer did not return procedures")
            for procedure in procedures:
                if not str(procedure.get("name") or "").strip():
                    raise ValueError("skill inducer returned a procedure without name")
                if not str(procedure.get("body") or "").strip():
                    raise ValueError("skill inducer returned a procedure without body")
                if not isinstance(procedure.get("signature"), dict):
                    raise ValueError("skill inducer returned a procedure without signature object")
            checks["skill_inducer"] = {
                "ok": True,
                "provider": check_provider,
                "strategy": induced["details"]["strategy"],
                "procedure_count": len(procedures),
                "procedure_names": [str(item["name"]) for item in procedures[:5]],
            }
        except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
            ok = False
            checks["skill_inducer"] = {"ok": False, "provider": check_provider, "error": str(exc)}
    elif "skill_inducer" in manifest.get("required_checks", []):
        checks["skill_inducer"] = {"ok": True, "provider": "deterministic", "skipped": True}

    if args.object_store_encryption == "aesgcm":
        try:
            manager = load_object_key_manager(args)
            tenant_id = "provider-health"
            cid = sha256(b"mnemosyne object key provider health check").hexdigest()
            key = manager.get_or_create_key(tenant_id, cid)
            exists = manager.has_key(tenant_id, cid)
            fetched = manager.get_key(tenant_id, cid)
            shredded = manager.shred_key(tenant_id, cid)
            if len(key) != 32 or fetched != key:
                raise ValueError("object key provider did not return a stable 32-byte AES-256 key")
            if not exists:
                raise ValueError("object key provider failed has_key after get_or_create_key")
            if not shredded:
                raise ValueError("object key provider failed shred_key after health check")
            if manager.has_key(tenant_id, cid):
                raise ValueError("object key provider retained key after shred_key health check")
            try:
                manager.get_key(tenant_id, cid)
            except Exception:  # noqa: BLE001 - missing key is the expected post-shred state.
                post_shred_verified = True
            else:
                raise ValueError("object key provider returned key after shred_key health check")
            checks["object_key_manager"] = {
                "ok": True,
                "provider": args.object_key_provider,
                "key_id": manager.key_id(tenant_id, cid),
                "shredded": True,
                "post_shred_verified": post_shred_verified,
            }
        except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
            ok = False
            checks["object_key_manager"] = {
                "ok": False,
                "provider": args.object_key_provider,
                "error": str(exc),
            }
    else:
        checks["object_key_manager"] = {
            "ok": True,
            "provider": args.object_key_provider,
            "skipped": True,
            "reason": "object-store encryption disabled",
        }

    oidc_fields = {
        "jwks": getattr(args, "provider_oidc_jwks", None),
        "jwks_file": getattr(args, "provider_oidc_jwks_file", None),
        "jwks_url": getattr(args, "provider_oidc_jwks_url", None),
        "issuer": getattr(args, "provider_oidc_issuer", None),
        "audience": getattr(args, "provider_oidc_audience", None),
        "authz_policy": getattr(args, "provider_oidc_authz_policy", None),
        "authz_policy_file": getattr(args, "provider_oidc_authz_policy_file", None),
    }
    if any(oidc_fields.values()):
        try:
            if not oidc_fields["issuer"] or not oidc_fields["audience"]:
                raise SessionAuthError("OIDC provider check requires issuer and audience")
            # A self-hosted IdP (e.g. Keycloak behind a private-network Caddy
            # ingress) resolves to a private address; without this allowlist the
            # JWKS fetch is rejected as an SSRF risk and the oidc subcheck can
            # never pass on a self-hosted deployment. Mirrors the idp-jwks-live
            # and hosted-check allowlist seams (MNEMOSYNE_IDP_ALLOWED_INTERNAL_HOSTS).
            oidc_allowed_internal_hosts = tuple(
                host.strip()
                for host in str(getattr(args, "provider_oidc_allowed_internal_hosts", "") or "").split(",")
                if host.strip()
            )
            jwks_document = load_oidc_jwks(
                jwks=oidc_fields["jwks"],
                jwks_file=oidc_fields["jwks_file"],
                jwks_url=oidc_fields["jwks_url"],
                allow_insecure_url=bool(getattr(args, "provider_oidc_allow_insecure_jwks_url", False)),
                timeout=float(getattr(args, "provider_oidc_timeout", 10.0)),
                max_bytes=int(getattr(args, "provider_oidc_jwks_max_bytes", 1024 * 1024)),
                allowed_internal_hosts=oidc_allowed_internal_hosts,
            )
            keys = jwks_document.get("keys") if isinstance(jwks_document, dict) else None
            if not isinstance(keys, list) or not keys:
                raise SessionAuthError("OIDC JWKS must include at least one key")
            policy = load_oidc_authorization_policy(
                policy=oidc_fields["authz_policy"],
                policy_file=oidc_fields["authz_policy_file"],
            )
            check: dict[str, Any] = {
                "ok": True,
                "jwks_key_count": len(keys),
                "issuer_configured": True,
                "audience_configured": True,
                "authz_policy_configured": policy is not None,
            }
            if policy is not None:
                check["authz_policy"] = policy.audit_summary()
            checks["oidc"] = check
        except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
            ok = False
            checks["oidc"] = {"ok": False, "error": str(exc)}
    else:
        checks["oidc"] = {"ok": True, "provider": "none", "skipped": True}

    if getattr(args, "session_secret_command", None):
        try:
            material, active_key_id = load_session_secret_command(
                args.session_secret_command,
                timeout_seconds=float(getattr(args, "session_secret_command_timeout", 10.0)),
            )
            if isinstance(material, Mapping):
                verifier = SessionTokenVerifier(material, active_key_id=active_key_id)
                source = "keyring"
                key_count = len(material)
            else:
                verifier = SessionTokenVerifier(material)
                source = "secret"
                key_count = 1
            token = verifier.sign(
                SessionIdentity(
                    tenant_id="provider-health",
                    user_id="provider-health",
                    role="operator",
                    source_trust_tier=0,
                    expires_at=int(time.time()) + 300,
                    session_id="provider-health",
                )
            )
            identity = verifier.verify(token)
            if identity.tenant_id != "provider-health" or identity.user_id != "provider-health":
                raise ValueError("session secret provider failed signed-token round trip")
            checks["session_secret"] = {
                "ok": True,
                "provider": "command",
                "source": source,
                "key_count": key_count,
                "active_key_id_present": active_key_id is not None,
                "roundtrip_verified": True,
            }
        except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
            ok = False
            checks["session_secret"] = {"ok": False, "provider": "command", "error": str(exc)}
    else:
        checks["session_secret"] = {"ok": True, "provider": "none", "skipped": True}

    try:
        # Configuration-only: never construct the full tools stack here. An
        # unrelated missing optional provider (e.g. the parametric trainer
        # command) must fail its OWN subcheck, not abort the whole report.
        checks["residency_policy"] = {
            "ok": True,
            **residency_policy_report(
                allowed_residencies=tuple(default_allowed_residencies() if args.allowed_residency is None else args.allowed_residency),
                runtime_residency=args.runtime_residency,
                require_runtime_residency=args.require_runtime_residency,
                allowed_residency_transfers=tuple(args.allowed_residency_transfer),
            ),
        }
    except Exception as exc:  # noqa: BLE001 - health checks return structured failures.
        ok = False
        checks["residency_policy"] = {"ok": False, "error": str(exc)}

    ok = enforce_provider_manifest_policy(checks, manifest) and ok
    emit({"ok": ok, "manifest": manifest, "checks": checks})
    if not ok:
        raise SystemExit(1)


def cmd_specialist_manifest(args: argparse.Namespace) -> None:
    from mnemosyne.providers import default_registry

    registry = default_registry()
    specialists = registry.specialist_manifest()
    if args.role:
        specialists = [item for item in specialists if item.get("role") == args.role]
    roles = sorted({str(item.get("role")) for item in specialists})
    emit(
        {
            "ok": True,
            "role": args.role,
            "count": len(specialists),
            "roles": roles,
            "specialists": specialists,
        }
    )
cmd_residency_policy = _tool_command("residency_policy")


def cmd_capability(args: argparse.Namespace) -> None:
    from mnemosyne import capability

    facts = capability.probe()
    tier, tier_source = capability.resolve_tier(facts=facts)
    recommendations = capability.recommended_env(tier, facts=facts)
    if getattr(args, "as_json", False):
        emit(
            {
                "ok": True,
                "tier": tier,
                "tier_source": tier_source,
                "autotune_enabled": capability.autotune_enabled(),
                "facts": facts,
                "recommended_env": recommendations,
            }
        )
        return
    print(f"# capability tier: {tier} ({tier_source}); recommendations only — nothing applied")
    for key in sorted(facts):
        print(f"# {key}={json.dumps(facts[key])}")
    for key, value in sorted(recommendations.items()):
        print(f"export {key}={shlex.quote(value)}")


def cmd_compact_local(args: argparse.Namespace) -> None:
    if getattr(args, "backend", None) == "postgres":
        raise SystemExit(
            "compact-local is restricted to local SQLite stores; PostgreSQL append-only audit logs are never mutated."
        )
    raw_target = getattr(args, "db", None) or getattr(args, "store", None)
    if not raw_target:
        raise SystemExit("compact-local requires --db <sqlite-file-or-dir> or --store <path>.")
    target_str = str(raw_target)
    if target_str.startswith(("postgresql://", "postgres://")):
        raise SystemExit(
            "compact-local is restricted to local SQLite stores; PostgreSQL URIs are refused."
        )
    target = Path(target_str)
    if not target.exists():
        raise SystemExit(f"compact-local target does not exist: {target}")
    if target.is_dir():
        db_files = sorted(
            p
            for p in target.iterdir()
            if p.is_file()
            and ".bak-" not in p.name
            and not p.name.endswith(("-wal", "-shm", "-journal"))
            and _is_sqlite_file(p)
        )
        if not db_files:
            raise SystemExit(f"no SQLite databases found in directory: {target}")
    else:
        if not _is_sqlite_file(target):
            raise SystemExit(
                f"compact-local requires a SQLite database file (got non-SQLite file: {target})"
            )
        db_files = [target]

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    archive_dir = Path(args.archive_dir) if getattr(args, "archive_dir", None) else None
    db_reports = [
        compact_local_store(
            db_file,
            dry_run=bool(args.dry_run),
            backup=bool(args.backup),
            archive_dir=archive_dir,
            keep_recent_audit_days=int(args.keep_recent_audit_days),
            max_audit_record_bytes=int(args.max_audit_record_bytes),
            compact_fts=bool(args.compact_fts),
            compact_tool_metadata=bool(args.compact_tool_metadata),
            compact_learning=bool(args.compact_learning),
            compact_knowledge_page_embeddings=bool(args.compact_knowledge_page_embeddings),
            compact_source_changes=bool(args.compact_source_changes),
            expire_working=bool(args.expire_working),
            vacuum=bool(args.vacuum),
            stamp=stamp,
        )
        for db_file in db_files
    ]

    cache_report: dict[str, Any] | None = None
    emb_cache = getattr(args, "embedding_cache", None)
    if emb_cache:
        cache_report = compact_embedding_cache(
            Path(emb_cache),
            dtype=str(args.embedding_cache_dtype),
            dry_run=bool(args.dry_run),
            backup=bool(args.backup),
            vacuum=bool(args.vacuum),
            stamp=stamp,
        )

    total_before = sum(r["before"]["total_bytes"] for r in db_reports) + (
        cache_report["before"]["total_bytes"] if cache_report else 0
    )
    payload: dict[str, Any] = {
        "ok": True,
        "dry_run": bool(args.dry_run),
        "databases": db_reports,
        "embedding_cache": cache_report,
        "total_before_bytes": total_before,
    }
    if not args.dry_run:
        total_after = sum(r["after"]["total_bytes"] for r in db_reports) + (
            cache_report["after"]["total_bytes"]
            if cache_report and "after" in cache_report
            else (cache_report["before"]["total_bytes"] if cache_report else 0)
        )
        payload["total_after_bytes"] = total_after
        payload["total_reclaimed_bytes"] = total_before - total_after
    emit(payload)


LEARNING_TOOL_COMMANDS = (
    "prepare_context", "observe_turn", "report_use", "record_signal", "end_session", "learning_status",
    "learning_explain", "learning_rollback", "learning_pause", "learning_resume", "learning_pin",
    "learning_lock", "learning_mode", "learning_defects", "learning_defect_export", "learning_reflect", "learning_verify_defect", "learning_export_training",
)

cmd_prepare_context = _tool_command(
    "prepare_context", "tenant_id", "user_id", "session_id", "query", "available_tools", "task_type",
    "risk_level", "workspace", "delivery_envelope", "role", "source_trust_tier", "exclude_recent_session_turns",
    "query_timezone", "in_context", "record",
)

cmd_observe_turn = _tool_command(
    "observe_turn", "tenant_id", "user_id", "session_id", "user_text", "assistant_text", "tool_events",
    "receipt_ids", "used_skills", "used_lessons", "role", "source_trust_tier", "mentioned_at",
    observation_id=lambda args: getattr(args, "observation_id", None),
)

cmd_report_use = _tool_command(
    "report_use", "tenant_id", "user_id", "receipt_id", "used", "role", "source_trust_tier",
)

cmd_record_signal = _tool_command(
    "record_signal", "tenant_id", "user_id", "session_id", "kind", "value", "episode_id", "receipt_id",
    "evidence", "final", "role", "source_trust_tier",
    target_ids=lambda args: getattr(args, "target_ids", None),
)
cmd_end_session = _tool_command("end_session", "tenant_id", "user_id", "session_id", "role", "source_trust_tier")
cmd_learning_status = _tool_command("learning_status", "tenant_id", "role", "source_trust_tier")

cmd_learning_explain = _tool_command(
    "learning_explain", "tenant_id", "target", "user_id", "session_id", "role", "source_trust_tier",
)
cmd_learning_rollback = _tool_command("learning_rollback", "tenant_id", "audit_id", "role", "source_trust_tier")
cmd_learning_pause = _tool_command("learning_pause", "tenant_id", "role", "source_trust_tier")
cmd_learning_resume = _tool_command("learning_resume", "tenant_id", "role", "source_trust_tier")

cmd_learning_pin = _tool_command(
    "learning_pin", "tenant_id", "target", "pinned", "role", "source_trust_tier", "approve_effects",
)
cmd_learning_lock = _tool_command("learning_lock", "tenant_id", "target", "locked", "role", "source_trust_tier")
cmd_learning_mode = _tool_command("learning_mode", "tenant_id", "component", "mode", "role", "source_trust_tier")
cmd_learning_defects = _tool_command("learning_defects", "tenant_id", "status", "role", "source_trust_tier")

cmd_learning_defect_export = _tool_command(
    "learning_defect_export", "tenant_id", "defect_id", "role", "source_trust_tier",
)
cmd_learning_reflect = _tool_command("learning_reflect", "tenant_id", "role", "source_trust_tier")

cmd_learning_verify_defect = _tool_command(
    "learning_verify_defect", "tenant_id", "defect_id", "fixing_commit", "role", "source_trust_tier",
)
cmd_learning_export_training = _tool_command("learning_export_training", "tenant_id", "role", "source_trust_tier")


def cmd_learning_retention(args: argparse.Namespace) -> None:
    tools = load_tools(args)
    emit(tools.learning_retention(
        tenant_id=args.tenant_id,
        days=args.days,
        apply=args.apply,
        role=args.role,
        source_trust_tier=args.source_trust_tier,
    ))


def _add_learning_commands(sub, requested=None) -> None:
    from mnemosyne.mcp_server import _to_mcp_tool_spec
    from mnemosyne.mcp_tools import TOOL_SPEC
    for spec in TOOL_SPEC:
        if spec['name'] not in LEARNING_TOOL_COMMANDS or (
            requested is not None and spec['name'].replace('_', '-') not in requested
        ):
            continue
        parser = sub.add_parser(spec['name'].replace('_', '-'), help=spec['description'])
        schema = _to_mcp_tool_spec(spec)['inputSchema']
        for name, value in schema['properties'].items():
            options = value.get('anyOf', [value])
            types = {option.get('type') for option in options}
            arguments = {'dest': name, 'required': name in schema.get('required', [])}
            if 'default' in value:
                arguments['default'] = value['default']
            flag = '--' + name.replace('_', '-')
            if 'boolean' in types:
                arguments['action'] = argparse.BooleanOptionalAction
            elif types & {'array', 'object'}:
                arguments['type'] = json.loads
            elif 'integer' in types:
                arguments['type'] = int
            elif 'number' in types:
                arguments['type'] = float
            else:
                arguments['type'] = str
            parser.add_argument(flag, **arguments)
        parser.set_defaults(func=globals()['cmd_' + spec['name']])


type _Option = tuple[tuple[str, ...], dict[str, Any]]


class _SelectedParser(argparse.ArgumentParser):
    def error(self, message):
        # Only the complete parser has the right command list for diagnostics.
        raise argparse.ArgumentError(None, message)


def build_parser(*, learning_commands: bool = True, _requested: set[str] | None = None) -> argparse.ArgumentParser:
    from mnemosyne.media_limits import DEFAULT_MAX_INGEST_BYTES

    def subparser_factory(*args: Any, **kwargs: Any) -> argparse.ArgumentParser:
        kwargs.setdefault("allow_abbrev", False)
        return argparse.ArgumentParser(*args, **kwargs)

    parser_class = argparse.ArgumentParser if _requested is None else _SelectedParser
    parser = parser_class(
        prog="mneme",
        description="Mnemosyne local memory compiler CLI",
        allow_abbrev=False,
    )

    def option(*flags: str, **kwargs: Any) -> _Option:
        return flags, kwargs

    def setting(flag: str, *, env: str | None = None, default: Any = None, **kwargs: Any) -> _Option:
        """Bind a flag to its MNEMOSYNE_ setting, including overrides for legacy names."""
        name = env or "MNEMOSYNE_" + flag.removeprefix("--").upper().replace("-", "_")
        if kwargs.get("action") == "store_true":
            value = env_flag(name, default=bool(default))
        else:
            value = os.environ.get(name, default)
            if kwargs.get("type") in (int, float):
                value = kwargs["type"](value)
        return option(flag, default=value, **kwargs)

    def add_options(target: argparse.ArgumentParser, *options: _Option) -> None:
        for flags, attributes in options:
            # argparse returns the original default when the flag is omitted.
            if isinstance(default := attributes.get("default"), list):
                attributes = dict(attributes, default=default.copy())
            target.add_argument(*flags, **attributes)

    add_options(parser,
        option("--backend", choices=["local", "postgres", "sqlite"], default=default_backend(), help="Storage backend"),
        option("--store", default=str(default_store()), help="Path to local JSON store"),
        option("--evaluation-read-only", action="store_true",
            help="Disable local-store persistence for deterministic search/explain evaluation"),
        option("--postgres-dsn", default=default_postgres_dsn(), help="PostgreSQL DSN for --backend postgres"),
        setting("--postgres-require-safe-role", action="store_true",
            help="Refuse Postgres connections whose current role is superuser or can bypass RLS"),
        setting("--queue-backend", choices=["local", "postgres", "sqlite"], help="Runtime job queue backend",
            default="local"),
        setting("--queue-tenant", help="Tenant used by standalone Postgres queue commands", default="system"),
        option("--object-store", default=default_object_store(),
            help="Path to local object storage for externalized payloads"),
        setting("--object-store-backend", choices=["local", "s3"],
            help="Object-store byte backend: local filesystem (default) or s3/SeaweedFS (MNEMOSYNE_S3_* env)",
            default="local"),
        option("--object-store-encryption", choices=["none", "aesgcm"], default=default_object_store_encryption(),
            help="Encrypt local object storage payloads with per-object AES-GCM keys"),
        option("--object-key-store", default=default_object_key_store(),
            help="Path to JSON key store for --object-store-encryption aesgcm and --object-key-provider json"),
        option("--object-key-provider", choices=["json", "command"], default=default_object_key_provider(),
            help="Envelope-key manager for encrypted object storage"),
        option("--object-key-command", default=default_object_key_command(),
            help="Command key provider invoked as '<command> <action>' with JSON stdin"),
        setting("--object-key-timeout", type=float, help="Timeout in seconds for --object-key-provider command",
            default=30.0),
        # The first --allowed-residency replaces the environment list.
        option("--allowed-residency", action="append", default=None,
            help="Allowed data residency label for ingestion; repeat or use MNEMOSYNE_ALLOWED_RESIDENCIES"),
        setting("--runtime-residency",
            help="Runtime processing residency; cross-region ingestion requires an allowed transfer"),
        option("--allowed-residency-transfer", action="append", default=default_allowed_residency_transfers(),
            help="Allowed cross-region transfer in source->target form; repeat or use MNEMOSYNE_ALLOWED_RESIDENCY_TRANSFERS"),
        setting("--require-runtime-residency", action="store_true",
            help="Fail ingestion unless a runtime processing residency is configured or supplied in metadata"),
        setting("--embedding-provider", choices=["local", "http", "auto"],
            help="local: offline hashing (default); auto: opt-in cached/loopback semantic discovery; http: explicit endpoint",
            default="local"),
        setting("--embedding-url"),
        setting("--embedding-model"),
        setting("--embedding-model-revision"),
        setting("--embedding-api-key"),
        option("--embedding-dims", type=int, default=os.environ.get('MNEMOSYNE_EMBEDDING_DIMS') or None),
        setting("--embedding-cache-size", type=int, default=8192),
        setting("--embedding-cache-path"),
        setting("--embedding-cache-ttl-seconds", type=float, default=86400.0),
        setting("--embedding-cache-scope", help="Privacy boundary label included in HTTP embedding cache keys",
            default="default"),
        setting("--reranker-provider", choices=["local", "http", "auto"],
            help="local: similarity (default); auto: opt-in loopback cross-encoder discovery; http: explicit endpoint",
            default="local"),
        setting("--reranker-url"),
        setting("--reranker-model"),
        setting("--reranker-api-key"),
        setting("--passage-index",
            help="SQLite file of the HippoRAG passage graph (OpenIE triples and vectors); when set, query_mode=passages ranks by it"),
        setting("--passage-chat-url",
            help="OpenAI-compatible chat completions URL for passage OpenIE and the recognition filter"),
        setting("--passage-chat-model", help="chat model that builds (and so names) the passage index"),
        setting("--passage-chat-api-key-env", help="name of the environment variable that holds the chat API key"),
        setting("--passage-chat-reasoning-effort"),
        setting("--passage-embedding-url",
            help="OpenAI-compatible embeddings URL for the passage graph (default: the main embedding provider)"),
        setting("--passage-embedding-model"),
        setting("--passage-embedding-api-key-env",
            help="name of the environment variable that holds the embeddings API key"),
        setting("--passage-embedding-dims", type=int, default=1024),
        setting("--passage-rerank-top", type=int,
            help="let the chat model reorder the top N graph passages (0 = off; one call per query)", default=0),
        setting("--passage-rerank-model",
            help="separate local chat model for reranking and second-hop searches (default: --passage-chat-model)"),
        setting("--passage-rerank-reasoning-effort"),
        setting("--passage-second-hop", action="store_true",
            help="ask the chat model for a follow-up search and fuse a second graph walk (one call per query)"),
        setting("--passage-recognition-filter", action="store_true",
            help="let the chat model drop linked facts that do not help the question (one call per query)"),
        setting("--retrieval-timeout", type=float, default=30.0),
        setting("--lexical-provider", choices=["postgres", "command"],
            help="Lexical retrieval provider for Postgres backend", default="postgres"),
        setting("--lexical-command"),
        setting("--lexical-backend", default="postgres-fts"),
        setting("--graph-provider", choices=["postgres", "command"],
            help="Graph retrieval provider for Postgres backend", default="postgres"),
        setting("--graph-command"),
        setting("--graph-backend", default="postgres-recursive-ppr"),
        setting("--c2pa-tool"),
        option("--trusted-provenance-issuer", action="append",
            default=os.environ.get('MNEMOSYNE_TRUSTED_PROVENANCE_ISSUERS', '').split(',') if os.environ.get('MNEMOSYNE_TRUSTED_PROVENANCE_ISSUERS') else []),
        option("--trusted-provenance-root", action="append",
            default=os.environ.get('MNEMOSYNE_TRUSTED_PROVENANCE_ROOTS', '').split(',') if os.environ.get('MNEMOSYNE_TRUSTED_PROVENANCE_ROOTS') else []),
        setting("--provenance-trust-policy"),
        setting("--provenance-timeout", type=float, default=30.0),
        setting("--media-extractor-command"),
        setting("--media-extractor-timeout", type=float, default=30.0),
        setting("--max-ingest-bytes", type=int,
            help="Maximum bytes accepted by ingest/media extraction/media embedding paths",
            default=str(DEFAULT_MAX_INGEST_BYTES)),
        setting("--entity-resolver-provider", choices=["deterministic", "command", "http"],
            help="Consolidation entity resolver provider", default="deterministic"),
        setting("--entity-resolver-command"),
        setting("--entity-resolver-url", help="HTTPS endpoint for the hosted entity resolver role provider"),
        setting("--entity-resolver-api-key-env",
            help="Env var holding an optional bearer token for the hosted entity resolver"),
        setting("--entity-resolver-timeout", type=float, default=30.0),
        setting("--proposal-provider-class", choices=["local", "frontier"],
            help="Disclosure class for model-backed proposal role providers", default="local"),
        setting("--proposal-provider-retention", choices=["zero_retention", "retentive"],
            help="Retention contract for model-backed proposal role providers", default="zero_retention"),
        setting("--proposal-provider-region", help="Processing region for model-backed proposal role providers"),
        setting("--proposal-evidence-window-chars", type=int,
            help="Opt-in: show a local candidate extractor whole turns in windows of this many characters (0 keeps the bounded gist; ignored unless --proposal-provider-class local)",
            default=0),
        setting("--candidate-extractor-provider", choices=["deterministic", "command", "http"],
            help="Consolidation candidate extractor provider", default="deterministic"),
        setting("--candidate-extractor-command"),
        setting("--candidate-extractor-url", help="HTTPS endpoint for the hosted candidate extractor role provider"),
        setting("--candidate-extractor-api-key-env",
            help="Env var holding an optional bearer token for the hosted candidate extractor"),
        setting("--candidate-extractor-timeout", type=float, default=30.0),
        setting("--summarizer-provider", choices=["deterministic", "command", "http"],
            help="Consolidation summarizer provider", default="deterministic"),
        setting("--summarizer-command"),
        setting("--summarizer-url", help="HTTPS endpoint for the hosted summarizer role provider"),
        setting("--summarizer-api-key-env", help="Env var holding an optional bearer token for the hosted summarizer"),
        setting("--summarizer-timeout", type=float, default=30.0),
        setting("--lesson-distiller-provider", choices=["deterministic", "command", "http"],
            help="Consolidation lesson distiller provider", default="deterministic"),
        setting("--lesson-distiller-command"),
        setting("--lesson-distiller-url", help="HTTPS endpoint for the hosted lesson distiller role provider"),
        setting("--lesson-distiller-api-key-env",
            help="Env var holding an optional bearer token for the hosted lesson distiller"),
        setting("--lesson-distiller-timeout", type=float, default=30.0),
        setting("--skill-inducer-provider", choices=["deterministic", "command", "http"],
            help="Consolidation skill/procedure inducer provider", default="deterministic"),
        setting("--skill-inducer-command"),
        setting("--skill-inducer-url", help="HTTPS endpoint for the hosted skill/procedure inducer role provider"),
        setting("--skill-inducer-api-key-env",
            help="Env var holding an optional bearer token for the hosted skill inducer"),
        setting("--skill-inducer-timeout", type=float, default=30.0),
        setting("--media-embedding-provider", choices=["none", "command"],
            help="Multimodal image/audio/video embedding provider", default="none"),
        setting("--media-embedding-command",
            help="Command media embedder invoked as '<command> <file>' with JSON metadata on stdin"),
        setting("--media-embedding-dims", type=int, default=os.environ.get('MNEMOSYNE_EMBEDDING_DIMS', '1024')),
        setting("--media-embedding-timeout", type=float, default=30.0),
        setting("--parametric-artifact-store"),
        setting("--parametric-provider", choices=["local", "command"],
            help="Parametric-tier provider for LoRA/test-time-training adapter artifacts", default="local"),
        setting("--parametric-command", help="Command provider invoked as '<command> <action>' with JSON stdin"),
        setting("--parametric-adapter-kind", help="Adapter kind label for --parametric-provider command",
            default="command-parametric-adapter"),
        setting("--parametric-timeout", type=float, help="Timeout in seconds for --parametric-provider command",
            default=300.0),
        setting("--session-token", help="Signed Mnemosyne session token for CLI identity binding"),
        setting("--session-secret",
            help="HMAC secret for --session-token verification; prefer MNEMOSYNE_SESSION_SECRET"),
        setting("--session-keyring",
            help="JSON object or comma-separated kid=secret HMAC keyring for signed session tokens"),
        setting("--session-secret-command",
            help="Shell-free command provider that returns session secret JSON for deployment secret custody"),
        setting("--session-secret-command-timeout", type=float, help="Timeout in seconds for --session-secret-command",
            default=10.0),
        setting("--session-key-id", help="Active key id used when issuing keyring-backed session tokens"),
        setting("--session-revoked-key-ids", help="Comma-separated session token key ids to reject"),
        setting("--session-revoked-ids", help="Comma-separated session ids to reject"),
    )
    sub = parser.add_subparsers(dest="command", required=True, parser_class=subparser_factory)

    if _requested is None or "profile" in _requested:
        from mnemosyne.profile_cli import add_arguments as add_profile_arguments

        add_profile_arguments(sub.add_parser("profile", help="Share one memory across clients and subscriptions"))

    def register(name: str, handler: Any, *options: _Option, **kwargs: Any) -> None:
        if _requested is not None and name not in _requested and _requested.isdisjoint(kwargs.get("aliases", ())):
            return
        command = sub.add_parser(name, **kwargs)
        add_options(command, *options)
        command.set_defaults(func=handler)

    def family(name: str, handler: Any, description: str, configure: Any, operations: dict[str, Any]) -> None:
        children = None
        if _requested is None or name in _requested:
            parent = sub.add_parser(name, help=description)
            parent.set_defaults(func=handler)
            children = parent.add_subparsers(dest=name.replace("-", "_") + "_command", required=True)
        for operation, run in operations.items():
            routes = [children.add_parser(operation)] if children is not None else []
            alias = f"{name}-{operation}"
            if _requested is None or alias in _requested:
                routes.append(sub.add_parser(alias, help=argparse.SUPPRESS))
            for route in routes:
                configure(route, operation)
                route.set_defaults(func=run)

    def required(flag: str) -> _Option:
        return option(flag, required=True)

    def bundle(description: str) -> tuple[_Option, _Option]:
        return (
            option("--bundle", help=f"Path to {description}"),
            option("--bundle-json", help=f"Inline {description} JSON"),
        )

    tenant, user = required("--tenant"), required("--user")
    main_branch = option("--branch", default="main")
    fingerprint = option("--expected-fingerprint")
    source_trust = option("--source-trust-tier", type=int)
    roles = ["reader", "agent", "consolidator", "operator"]
    role = option("--role", choices=roles)
    agent_role = option("--role", choices=roles, default="agent")
    operator_role = option("--role", choices=roles, default="operator")
    working_scope = (
        tenant, required("--session-id"), user, required("--agent-id"), required("--task-id"), required("--branch"),
    )
    read_context = (
        option("--role", default="reader", choices=roles),
        option("--user", help="the person whose memory to read; without it their captured memories are invisible"),
        option("--max-sensitivity", type=int), option("--capability-tag", action="append", default=[]),
        option("--purpose"), option("--lawful-basis"), option("--residency"), option("--region"),
        option("--break-glass", action="store_true"),
    )

    register("recall-report", cmd_recall_report,
        option("--state-dir", type=Path, required=True), option("--days", type=int, default=7),
        help="Summarise local recall telemetry (full/degraded/empty, wait p50/p95); never opens the store",
    )

    register("session-exchange", cmd_session_exchange,
        setting("--idp-token"), setting("--idp-jwks"), setting("--idp-jwks-file"),
        setting("--idp-jwks-url"),
        setting("--idp-allow-insecure-jwks-url", action="store_true"),
        setting("--idp-authz-policy"), setting("--idp-authz-policy-file"),
        setting("--idp-issuer", required=not bool(os.environ.get('MNEMOSYNE_IDP_ISSUER'))),
        setting("--idp-audience", required=not bool(os.environ.get('MNEMOSYNE_IDP_AUDIENCE'))),
        setting("--idp-tenant-claim", default="tenant_id"), setting("--idp-user-claim", default="sub"),
        setting("--idp-role-claim", default="mnemosyne_role"),
        setting("--idp-trust-claim", default="mnemosyne_source_trust_tier"),
        setting("--idp-session-id-claim", default="jti"),
        option("--idp-algorithm", action="append", default=None),
        setting("--idp-leeway-seconds", type=int, default=60),
        setting("--idp-timeout", type=float, default=10.0),
        setting("--idp-jwks-max-bytes", type=int, default=str(1024 * 1024)),
        setting("--idp-jwks-cache-ttl-seconds", type=int, default=300),
        setting("--idp-disable-refresh-on-unknown-kid", action="store_true"),
        option("--idp-expected-kid-sha256", action="append",
            default=os.environ.get('MNEMOSYNE_IDP_EXPECTED_KID_SHA256', '').split(',')),
        setting("--idp-allowed-internal-hosts", default=""),
        setting("--session-max-ttl-seconds", type=int, default=3600),
    )

    register("idp-jwks-live-check", cmd_idp_jwks_live_check,
        setting("--idp-token"), setting("--idp-jwks"), setting("--idp-jwks-file"),
        setting("--idp-jwks-url"),
        setting("--idp-allow-insecure-jwks-url", action="store_true"),
        setting("--idp-authz-policy"), setting("--idp-authz-policy-file"),
        setting("--idp-issuer", required=not bool(os.environ.get('MNEMOSYNE_IDP_ISSUER'))),
        setting("--idp-audience", required=not bool(os.environ.get('MNEMOSYNE_IDP_AUDIENCE'))),
        setting("--idp-tenant-claim", default="tenant_id"), setting("--idp-user-claim", default="sub"),
        setting("--idp-role-claim", default="mnemosyne_role"),
        setting("--idp-trust-claim", default="mnemosyne_source_trust_tier"),
        setting("--idp-session-id-claim", default="jti"),
        option("--idp-algorithm", action="append", default=None),
        setting("--idp-leeway-seconds", type=int, default=60),
        setting("--idp-timeout", type=float, default=10.0),
        setting("--idp-jwks-max-bytes", type=int, default=str(1024 * 1024)),
        setting("--idp-jwks-cache-ttl-seconds", type=int, default=300),
        setting("--idp-disable-refresh-on-unknown-kid", action="store_true"),
        option("--idp-expected-kid-sha256", action="append",
            default=os.environ.get('MNEMOSYNE_IDP_EXPECTED_KID_SHA256', '').split(',')),
        setting("--idp-allowed-internal-hosts", default=""),
    )

    register("postgres-role-check", cmd_postgres_role_check,
        # Dedicated app-role DSN env (symmetric with --consolidator-dsn /
        # MNEMOSYNE_POSTGRES_CONSOLIDATOR_DSN) so the role-separation probe does not
        # collide with the runtime's MNEMOSYNE_POSTGRES_DSN. A unified deployment-soak
        # runs its runtime/write checks with MNEMOSYNE_POSTGRES_DSN set to the
        # consolidator DSN; this check still proves the app role's least-privilege
        # posture via its own app DSN. Falls back to MNEMOSYNE_POSTGRES_DSN.
        option("--app-dsn",
            default=os.environ.get('MNEMOSYNE_POSTGRES_APP_DSN') or os.environ.get('MNEMOSYNE_POSTGRES_DSN')),
        setting("--consolidator-dsn", env="MNEMOSYNE_POSTGRES_CONSOLIDATOR_DSN"),
        setting("--expected-app-group", env="MNEMOSYNE_POSTGRES_APP_GROUP", default="mnemosyne_app"),
        setting("--expected-consolidator-group", env="MNEMOSYNE_POSTGRES_CONSOLIDATOR_GROUP",
            default="mnemosyne_consolidator"),
        setting("--readonly-group", env="MNEMOSYNE_POSTGRES_READONLY_GROUP", default="mnemosyne_readonly"),
        option("--audit-table", default="audit_log"),
        setting("--app-fk-cascade-delete-tables", env="MNEMOSYNE_POSTGRES_APP_FK_CASCADE_DELETE_TABLES",
            help="Comma-separated public tables the app role is permitted to hold DELETE on for documented derived-record deletion and ON DELETE CASCADE targets (assertions/branches/entities -> these tables) executed as the table owner (mnemosyne_app), plus the runtime_jobs operational queue. See infra/postgres/roles.sql and sql/schema.sql. DELETE on any other table, and all TRUNCATE, remain forbidden.",
            default="justifications,contradictions,mental_models,documents,entity_aliases,runtime_jobs,evidence_segment_vectors"),
        setting("--zero-delete-tables", env="MNEMOSYNE_POSTGRES_ZERO_DELETE_TABLES",
            help="Comma-separated public tables enforcing Zero-DELETE where DELETE is revoked from all roles including consolidator. See infra/postgres/roles.sql.",
            default="observations,knowledge_pages"),
        setting("--connect-timeout", env="MNEMOSYNE_POSTGRES_CONNECT_TIMEOUT", type=int, default=10),
        setting("--allow-localhost", env="MNEMOSYNE_POSTGRES_ROLE_CHECK_ALLOW_LOCALHOST", action="store_true"),
        setting("--expected-fingerprint", env="MNEMOSYNE_POSTGRES_ROLE_CHECK_EXPECTED_FINGERPRINT"),
    )

    register("idp-authz-policy-check", cmd_idp_authz_policy_check,
        setting("--idp-authz-policy"), setting("--idp-authz-policy-file"),
    )

    register("idp-authz-policy-rollout-check", cmd_idp_authz_policy_rollout_check,
        setting("--current-idp-authz-policy"), setting("--current-idp-authz-policy-file"),
        setting("--candidate-idp-authz-policy"), setting("--candidate-idp-authz-policy-file"),
        setting("--expected-current-fingerprint", env="MNEMOSYNE_EXPECTED_CURRENT_IDP_AUTHZ_POLICY_FINGERPRINT"),
        setting("--expected-candidate-fingerprint", env="MNEMOSYNE_EXPECTED_CANDIDATE_IDP_AUTHZ_POLICY_FINGERPRINT"),
        setting("--simulation-file", env="MNEMOSYNE_IDP_AUTHZ_POLICY_SIMULATION_FILE",
            help="JSON array of tenant/user/payload claim simulations for current-vs-candidate rollout checks"),
        setting("--allow-simulation-changes", env="MNEMOSYNE_IDP_AUTHZ_POLICY_ALLOW_SIMULATION_CHANGES",
            action="store_true"),
    )

    register("capture", cmd_capture,
        tenant, user,
        option("--actor", default="user", choices=["user", "assistant", "tool", "system", "external"]),
        required("--source-type"), option("--source-identity"), option("--session-id"),
        option("--turn-index", type=int), required("--content"), main_branch,
        option("--trust-tier", type=int, default=0),
        option("--metadata", help="JSON object stored as the evidence metadata"),
        option("--mirror-turn", action="store_true", default=False, help="Mirror captured turn to working memory"),
        option("--mentioned-at", help="ISO 8601 time with offset when backfilled content was originally said"),
        option("--fresh-user-statement", action="store_true", default=False,
            help="The user is saying this now: words they erased before get a new memory instead of being blocked as a replay (actor user, trust tier 0 or 1, no --mentioned-at)"),
    )

    register("working-seed", cmd_working_seed,
        *working_scope, required("--kind"), required("--content"),
        option("--evidence-cid", action="append", required=True),
        option("--ttl-seconds", type=int, required=True), required("--created-at"),
        option("--item-id"), agent_role, option("--source-trust-tier", type=int, required=True),
    )

    register("working-replace", cmd_working_replace,
        *working_scope, required("--kind"), required("--content"),
        option("--evidence-cid", action="append", required=True),
        option("--ttl-seconds", type=int, required=True), required("--created-at"),
        option("--supersedes-item-id"), agent_role,
        option("--source-trust-tier", type=int, required=True), option("--item-id"),
        option("--salience", type=float, default=0.5), option("--metadata"),
    )

    register("working-consolidate", cmd_working_consolidate,
        *working_scope,
        option("--item-id", action="append", default=[],
            help="Specific working item IDs to consolidate; omit for all eligible items"),
        option("--as-of"),
        option("--role", choices=["agent", "consolidator", "operator"], default="agent"),
        option("--source-trust-tier", type=int, default=0),
    )

    register("working-query", cmd_working_query,
        *working_scope, required("--as-of"),
        option("--limit", type=int, help="Return at most this many items"),
        option("--kind", action="append", default=[], help="Only items of this kind; repeat for several"),
    )

    register("working-promote", cmd_working_promote,
        *working_scope, required("--item-id"), required("--as-of"),
        option("--regression-case", action="append", required=True),
        option("--role", choices=["consolidator", "operator"], required=True),
        option("--source-trust-tier", type=int, required=True),
    )

    register("working-expire", cmd_working_expire,
        *working_scope, required("--expired-at"),
        option("--role", choices=["consolidator", "operator"], required=True),
        option("--source-trust-tier", type=int, required=True),
        option("--consolidate", action="store_true", default=False, help="Consolidate eligible items before expiry"),
    )

    register("capture-batch", cmd_capture_batch,
        option("--input-jsonl", type=Path, required=True),
        option("--max-records", type=int, default=100000),
        option("--consolidate", action="store_true",
            help="Consolidate every captured CID before atomically publishing the store"),
        option("--consolidation-rejections", choices=('refuse', 'report'), default="refuse",
            help="refuse (default): publish nothing when the promotion gate rejects any candidate. report: publish the captured evidence and every promoted fact, and list the gate-rejected candidates (their trial branches are discarded as always)"),
        option("--consolidation-gate-batch", type=int, default=64, metavar="N",
            help="promotion-gate candidates per gate run (default 64). The gate runs once per group of up to N candidates on one canary branch; a failing group is split in half until single candidates take the per-candidate gate, so every merge follows a passing run and every rejection is per candidate. 1 checks every candidate on its own canary, which copies the tenant once per candidate and is quadratic in a big batch"),
    )

    register("index-passages", cmd_index_passages,
        tenant, main_branch, option("--workers", type=int, default=8),
        option("--user", help="also index this person's owner-scoped passages"),
        help="index a tenant's readable passages for --retrieval-mode passages",
    )

    register("eval-query-batch", cmd_eval_query_batch,
        option("--input-jsonl", type=Path, required=True),
        option("--max-records", type=int, default=10000),
        option("--retrieval-token-budget", type=int, help="read-only evaluation token budget (1..262144)"),
        option("--retrieval-top-k", type=int, help="read-only evaluation result limit (1..100)"),
        option("--retrieval-mode", choices=('passages',),
            help="rank source passages by relevance without memory layout/recency"),
        option("--compact", action="store_true",
            help="omit passage text and repeated diagnostics from evaluation output"),
    )

    register("answer", cmd_answer, required("--question"), required("--context-json"))

    register("eval-answer-batch", cmd_eval_answer_batch,
        option("--input-jsonl", type=Path, required=True),
        option("--max-records", type=int, default=10000),
        option("--include-derivation", action="store_true",
            help="include versioned quotation/synthesis provenance in each claim"),
    )

    register("ingest", cmd_ingest,
        tenant, user,
        option("--actor", default="user", choices=["user", "assistant", "tool", "system", "external"]),
        required("--source-type"), option("--source-identity"), option("--content"),
        option("--file"),
        option("--modality", default="text", choices=["text", "image", "audio", "video", "binary", "multimodal"]),
        option("--media-type", default="text/plain"), option("--metadata", default="{}"),
        option("--signed-provenance"), option("--signed-provenance-file"),
        main_branch, option("--trust-tier", type=int),
        option("--capability-tag", action="append", default=[]),
        option("--sensitivity", type=int, default=0),
        option("--mentioned-at", help="ISO 8601 time with offset when backfilled content was originally written"),
        option("--no-enqueue-consolidation", action="store_true"),
        option("--run-consolidation-once", action="store_true"),
    )

    register("assert", cmd_assert,
        tenant, option("--user"), required("--subject"), required("--predicate"),
        required("--object"), option("--evidence-cid", action="append", default=[]),
        main_branch, option("--confidence", type=float, default=0.7),
        option("--trust-tier", type=int, default=0), agent_role, source_trust,
        option("--valid-from"), aliases=[MCP_TOOL_COMMAND_ALIASES['assert']],
    )

    register("source-sync", cmd_source_sync,
        tenant, user, required("--root"), main_branch, option("--apply", action="store_true"),
        option("--allow-dirty", action="store_true"), operator_role,
        option("--source-trust-tier", type=int, default=0),
    )

    register("source-export", cmd_source_export,
        tenant, required("--root"), main_branch, *read_context,
        help="Write current facts as editable Markdown that source-sync applies back",
    )

    register("relation", cmd_relation,
        tenant, required("--source"), required("--predicate"), required("--target"),
        option("--evidence-cid", action="append", default=[]), main_branch,
        option("--confidence", type=float, default=0.7), agent_role,
        option("--source-trust-tier", type=int, default=3),
    )

    register("preference", cmd_preference,
        tenant, user,
        option("--category", required=True, choices=["format", "tone", "workflow", "tooling", "domain", "constraint"]),
        required("--statement"), option("--explicit", action="store_true"),
        option("--confidence", type=float, default=0.7),
        option("--evidence-cid", action="append", default=[]), agent_role,
        source_trust,
        option("--access-policy", help="JSON object stored as the preference's access policy"),
    )

    register("reflect", cmd_reflect,
        tenant, required("--question"), main_branch, option("--role", default="reader", choices=roles),
        option("--user"), source_trust, option("--max-trust-tier", type=int),
        option("--max-sensitivity", type=int), option("--capability-tag", action="append", default=[]),
        option("--purpose", action="append", default=[]),
        option("--lawful-basis", action="append", default=[]), option("--residency"),
        option("--region"), option("--break-glass", action="store_true"),
        option("--as-of", help="Only use evidence visible at this timezone-aware ISO 8601 instant"),
        option("--disposition", help="JSON object of reflect disposition traits"),
        option("--mission", help="Advisory mission string for reflection prioritization"),
        option("--hierarchy-first", action=argparse.BooleanOptionalAction, default=True,
            help="Prioritize hierarchical knowledge pages and observations before raw evidence"),
        help="Answer from authorized memory with grounded citations",
    )

    register("entity-unmerge", cmd_entity_unmerge,
        tenant, required("--merged-entity-id"), option("--split-canonical-key"),
        main_branch, operator_role, option("--source-trust-tier", type=int, default=1),
        help="Split a previously merged entity back into separate canonical identities",
    )

    family("mental-model", cmd_mental_model, "Manage private saved grounded answers",
           _add_mental_model_args, {
        "create": cmd_mental_model_create,
        "get": cmd_mental_model_get,
        "list": cmd_mental_model_list,
        "refresh": cmd_mental_model_refresh,
        "update": cmd_mental_model_update,
        "schedule": cmd_mental_model_schedule,
        "delete": cmd_mental_model_delete,
        "history": cmd_mental_model_history,
    })

    if _requested is None or "mental-model-worker" in _requested:
        mental_worker = sub.add_parser("mental-model-worker", help="Run opt-in scheduled mental-model freshness checks")
        _add_mental_model_args(mental_worker, "worker")
        mental_worker.set_defaults(func=cmd_mental_model_worker)

    family("document", cmd_document, "Manage private document revisions",
           _add_document_args, {
        "create": cmd_document_create,
        "replace": cmd_document_replace,
        "append": cmd_document_append,
        "get": cmd_document_get,
        "reconcile-branch": cmd_document_reconcile_branch,
    })

    register("memory", cmd_memory,
        option("memory_command", choices=["view", "create", "str_replace", "insert", "delete", "rename"]),
        tenant, user, option("--path"), option("--view-range", type=int, nargs=2),
        *(option(flag) for flag in ('--file-text', '--old-str', '--new-str', '--insert-text', '--old-path', '--new-path')),
        option("--insert-line", type=int), main_branch, agent_role,
        source_trust,
        help="Claude memory tool commands over files under /memories",
    )

    family("observation", cmd_observation, "Manage evolving observations",
           _add_observation_args, {
        "upsert": cmd_observation_upsert,
        "get": cmd_observation_get,
        "list": cmd_observation_list,
        "reconcile": cmd_observation_reconcile,
    })

    family("knowledge-page", cmd_knowledge_page, "Manage living knowledge pages",
           _add_knowledge_page_args, {
        "create": cmd_knowledge_page_create,
        "update": cmd_knowledge_page_update,
        "get": cmd_knowledge_page_get,
        "list": cmd_knowledge_page_list,
        "refresh": cmd_knowledge_page_refresh,
        "render-markdown": cmd_knowledge_page_render_markdown,
    })

    register("search", cmd_search,
        tenant, required("--query"), main_branch, option("--min-trust-tier", type=int),
        option("--max-trust-tier", type=int),
        option("--session-id", help="Also read this session's working memory; needs --session-token for it"),
        option("--token-budget", type=int, help="Cap the returned context at this many tokens"),
        option("--lean", action="store_true", help="Return the compact payload without diagnostics"),
        option("--query-mode", help="Retrieval mode, for example passages"),
        option("--evaluated-at", help="ISO 8601 instant the question is asked at"),
        option("--query-timezone", type=_query_timezone_arg,
            help="IANA timezone for relative dates, e.g. America/New_York (default: host local zone)"),
        option("--multi-hop", action="store_true", help="Follow entity links one hop from the top match"),
        *read_context,
    )

    register("deep-search", cmd_deep_search,
        tenant, required("--query"), main_branch,
        option("--session-id", help="Also read this session's working memory; needs --session-token for it"),
        option("--token-budget", type=int, help="Cap the returned context at this many tokens"),
        option("--lean", action="store_true", help="Return the compact payload without diagnostics"),
        option("--multi-hop", action="store_true", help="Follow entity links one hop from the top match"),
        option("--query-timezone", type=_query_timezone_arg, help="IANA timezone for relative dates in the query"),
        *read_context,
    )

    register("explain", cmd_explain, tenant, required("--query"), main_branch, *read_context)

    register("get", cmd_get, tenant, required("--id"), option("--branch"), *read_context)

    register("propose", cmd_propose,
        tenant, user, required("--subject"), required("--predicate"),
        required("--object"), option("--evidence-cid", action="append", default=[]),
        option("--confidence", type=float, default=0.7), option("--trust-tier", type=int, default=1),
        option("--branch"), agent_role, source_trust,
    )

    register("confirm", cmd_confirm,
        required("--id"), option("--tenant"), option("--branch"), option("--into", default="main"),
        role, source_trust,
    )

    register("supersede", cmd_supersede,
        tenant, user, required("--id"),
        option("--new", help="JSON object containing object_value/object and optional assertion fields"),
        main_branch, option("--confidence", type=float, default=0.95),
        agent_role, option("--source-trust-tier", type=int, default=0),
        option("--valid-from"),
        option("--content", help="Corrected text replacing a memory source (evidence cid) instead of --new"),
        option("--actor", help="Actor of the replacement source; defaults to the replaced source's actor"),
    )

    register("correct", cmd_correct,
        tenant, user, required("--subject"), required("--predicate"),
        required("--object"), required("--correction"), main_branch,
        option("--confidence", type=float, default=0.95), agent_role,
        option("--source-trust-tier", type=int, default=0),
    )

    register("forget", cmd_forget,
        tenant, required("--cid"),
        option("--user", help="Owner of the hit id to resolve: preferences are visible only to their owner"),
        main_branch, option("--requested-by", default="user"), operator_role,
        option("--source-trust-tier", type=int, default=0),
        option("--erasure-mode", default="tombstone_recompute", choices=["tombstone_recompute", "hard_delete_legal"]),
        option("--all-branches", action=argparse.BooleanOptionalAction, default=True,
            help="Erase from every branch holding the cid (default); --no-all-branches erases on --branch only"),
    )

    register("forget-matching", cmd_forget_matching,
        tenant, required("--query"),
        option("--confirm-token", help="Token from the dry run; without it nothing is erased"),
        option("--user"), main_branch, option("--requested-by", default="user"),
        operator_role, option("--source-trust-tier", type=int, default=0),
        option("--erasure-mode", default="tombstone_recompute", choices=["tombstone_recompute", "hard_delete_legal"]),
        help="Preview, then erase, every source stating a phrase (pass the preview's --confirm-token)",
    )

    register("backup", cmd_backup,
        option("--to", type=Path, help="New backup directory (default: beside the store, in backups/<UTC stamp>)"),
        help="Copy the whole local or SQLite store, consistently, while clients keep running",
    )

    register("restore", cmd_restore,
        option("backup", type=Path, help="Backup directory from 'mneme backup'"),
        option("--skip-erasure-replay", action="store_true",
            help="Restore even when the current store is unreadable, so later erasures cannot be re-applied"),
        help="Replace the store with a backup, re-applying erasures made since",
    )

    register("store", cmd_store_migrate,
        option("store_command", choices=["migrate"]),
        option("--from", dest="source", required=True,
            help="Source store: local:PATH, sqlite:DIR or a postgresql:// DSN (a bare *.json path is Local)"),
        option("--to", dest="target", required=True, help="New, empty target store, same forms"),
        option("--apply", action="store_true", help="Write the target; without it, only report the plan"),
        help="'store migrate': copy every row of a store into a new, empty store on another backend (a dry run unless --apply)",
    )

    register("export", cmd_export, tenant, *read_context)

    register("list-memories", cmd_list_memories,
        tenant, option("--limit", type=int, default=50), option("--cursor"),
        main_branch, *read_context,
        help="Page remembered items newest first; each cid works with forget",
    )

    register("calibration-tune", cmd_calibration_tune,
        tenant, option("--memory-type", default="fact"),
        option("--dataset", help="Path to JSON array of labeled calibration examples"),
        option("--dataset-json", help="Inline JSON array of labeled calibration examples"),
        option("--target-coverage", type=float, default=0.9),
        option("--min-examples", type=int, default=20), option("--min-correct", type=int, default=1),
        option("--min-incorrect", type=int, default=1), option("--min-empirical-coverage", type=float),
        option("--max-false-accept-rate", type=float, default=0.1),
        option("--max-prediction-set-size", type=int, default=3),
        option("--dry-run", action="store_true"),
    )

    register("forgetting-policy-check", cmd_forgetting_policy_check,
        option("--cases", help="Path to JSON array of forgetting policy cases"),
        option("--cases-json", help="Inline JSON array of forgetting policy cases"),
        setting("--now", env="MNEMOSYNE_FORGETTING_POLICY_NOW"),
        option("--utility-threshold", type=float, default=0.18),
        option("--min-cases", type=int, default=3),
        option("--require-case", action="append", default=[]), fingerprint,
    )

    register("policy-ops-check", cmd_policy_ops_check,
        *bundle("policy ops validation bundle"), option("--min-variants", type=int, default=2),
        option("--min-outcomes", type=int, default=3), option("--min-tripwires", type=int, default=1),
        option("--require-variant", action="append", default=[]),
        option("--min-outcomes-per-required-variant", type=int, default=1),
        option("--min-cadence-window-hours", type=float, default=1.0),
        option("--max-updates-per-day", type=int, default=4),
        option("--min-diversity", type=float, default=0.2),
        option("--max-proxy-gap", type=float, default=0.15), fingerprint,
    )

    register("privacy-backfill-report", cmd_privacy_backfill_report,
        tenant, main_branch, option("--pii-sensitivity", default=3),
        option("--include-clean", action="store_true"),
        option("--fail-on-findings", action="store_true"),
    )

    register("privacy-backfill-apply", cmd_privacy_backfill_apply,
        tenant, main_branch, option("--pii-sensitivity", default=3),
        option("--actor", default="operator"), option("--confirm-apply", action="store_true"),
    )
    register("memory-repair", cmd_memory_repair,
        tenant, main_branch, option("--actor", default="operator"),
        option("--confirm-apply", action="store_true", help="Apply; without it the command only reports"),
        help="Remove tool-derived assertions, host-notice and mixed user turns, leftover observations and stranded canary branches",
    )

    register("owner-scope-captures", cmd_owner_scope_captures,
        tenant, main_branch, option("--actor", default="operator"),
        option("--apply", action="store_true", help="Change the store (default: count only)"),
        help="Count captures older versions left readable tenant-wide; --apply limits each to its owner",
    )

    register("vector-backfill-apply", cmd_vector_backfill_apply,
        tenant, main_branch, option("--limit", type=int, default=100),
        option("--actor", default="operator"), option("--confirm-apply", action="store_true"),
    )

    register("residue-cleanup", cmd_residue_cleanup,
        option("--apply", action="store_true", help="Change the store (default: count only)"),
        option("--skip-compaction", action="store_true",
            help="With --apply, skip the SQLite FTS rebuild, VACUUM and WAL truncate (free pages stay reported)"),
        option("--every-bucket-store-registered", action="store_true",
            help="On an S3 object store, confirm every store sharing the bucket has opened with this version (a bucket has no neighbour scan). With --apply this is recorded in the bucket once (who, when): from then on forget, discard and residue-cleanup shred there without holding payloads back for unknown stores"),
        help="Count leftovers older versions wrote to this store; --apply removes them",
    )

    register("assistant-retier", cmd_assistant_retier,
        tenant, main_branch, option("--actor", default="operator"),
        option("--apply", action="store_true", help="Change the store (default: count only)"),
        help="Count assistant turns older versions stored at another trust tier; --apply re-tiers them, audited",
    )

    register("privacy-ops-check", cmd_privacy_ops_check,
        *bundle("production privacy/KMS/residency evidence bundle"),
        option("--min-cases", type=int, default=4),
        option("--require-case", action="append", default=[]), fingerprint,
    )

    register("parametric-trainer-check", cmd_parametric_trainer_check,
        *bundle("production parametric trainer evidence bundle"),
        option("--min-cases", type=int, default=3), option("--min-protected", type=int, default=1),
        option("--min-gate-margin", type=float, default=0.01),
        option("--max-deployment-latency-ms", type=float, default=2000.0),
        option("--max-mutation-rate", type=float, default=0.05),
        option("--min-reward", type=float, default=0.0),
        option("--max-sink-score", type=float, default=0.05), fingerprint,
    )

    register("retrieval-ops-check", cmd_retrieval_ops_check,
        *bundle("production retrieval evidence bundle"),
        option("--require-provider-check", action="append", default=[]),
        option("--require-adapter-probe", action="append", choices=('graph', 'lexical', 'reranker', 'vector'),
            default=[]),
        option("--min-cases", type=int, default=3), option("--min-lexical-cases", type=int, default=1),
        option("--min-vector-cases", type=int, default=1),
        option("--min-graph-cases", type=int, default=1),
        option("--min-reranked-cases", type=int, default=1),
        option("--max-adapter-latency-ms", type=float, default=1000.0),
        option("--min-calibration-examples", type=int, default=20),
        option("--min-calibration-correct", type=int, default=1),
        option("--min-calibration-incorrect", type=int, default=1),
        option("--min-empirical-coverage", type=float, default=0.9),
        option("--max-false-accept-rate", type=float, default=0.1),
        fingerprint,
    )

    register("auth-ops-check", cmd_auth_ops_check,
        *bundle("production auth evidence bundle"), option("--min-jwks-keys", type=int, default=2),
        option("--min-token-ttl-seconds", type=int, default=60),
        option("--min-source-trust-tier", type=int, default=1),
        option("--max-authz-simulation-changes", type=int, default=0),
        option("--min-authz-allowed-cases", type=int, default=1),
        option("--min-authz-denied-cases", type=int, default=1),
        option("--min-session-secret-keys", type=int, default=2),
        setting("--min-cert-days", env="MNEMOSYNE_AUTH_OPS_MIN_CERT_DAYS", type=float, default=30.0),
        # Env default mirrors --min-cert-days above: 24h ACME deployments declare
        # their real rotation-overlap policy instead of being structurally rejected
        # by the long-lived-cert constant.
        setting("--min-cert-overlap-days", env="MNEMOSYNE_AUTH_OPS_MIN_CERT_OVERLAP_DAYS", type=float, default=7.0),
        option("--min-tenants", type=int, default=2),
        option("--min-tenant-cases", type=int, default=2),
        option("--min-tenant-allowed-cases", type=int, default=1),
        option("--min-tenant-denied-cases", type=int, default=1), fingerprint,
    )

    register("mcp-ops-check", cmd_mcp_ops_check,
        *bundle("production MCP runtime evidence bundle"), option("--min-loops", type=int, default=3),
        option("--max-avg-latency-ms", type=float, default=750.0),
        option("--max-p95-latency-ms", type=float, default=1500.0),
        # Env default mirrors tls-lifecycle/rotation checks: short-lived automated
        # ACME deployments (24h step-ca leafs) declare their real policy instead of
        # being structurally rejected by the long-lived-cert constant.
        setting("--min-cert-days", env="MNEMOSYNE_MCP_OPS_MIN_CERT_DAYS", type=float, default=30.0),
        option("--require-client-cert", action="store_true"),
        option("--require-legacy-sse", action="store_true"),
        option("--min-sse-events", type=int, default=1),
        option("--allow-localhost", action="store_true"), fingerprint,
    )

    register("mcp-serve", cmd_mcp_serve,
        setting("--transport", env="MNEMOSYNE_MCP_SERVE_TRANSPORT", choices=list(_MCP_SERVE_TRANSPORTS),
            help="stdio (default, what MCP clients spawn), sdk-stdio, streamable-http (localhost HTTP for the official SDK), or http (hosted JSON-RPC)",
            default="stdio"),
        setting("--host", env="MNEMOSYNE_MCP_HTTP_HOST", help="Bind address for the HTTP transports",
            default="127.0.0.1"),
        setting("--port", env="MNEMOSYNE_MCP_HTTP_PORT", type=int, help="Bind port for the HTTP transports",
            default=8765),
        option("--path", default="/mcp", help="JSON-RPC endpoint path for the HTTP transports"),
        option("--health-path", default="/healthz", help="Liveness endpoint path for the HTTP transports"),
        option("--stateful-sessions", action="store_true",
            help="Use stateful StreamableHTTP sessions instead of stateless per-request transports"),
        option("--auth-token",
            help="Require this bearer token for tools/call; prefer MNEMOSYNE_MCP_TOKEN, which the server reads itself"),
        option("--require-session", action="store_true", help="Require a valid signed session token on tools/call"),
        option("--self-test", action="store_true", help="Run MCP deployment validation checks and exit"),
        option("--print-command", action="store_true",
            help="Print the mneme-mcp argv this would run, as JSON, and exit without serving"),
        option("--mcp-arg", action="append", default=[],
            help="Extra raw mneme-mcp argument to forward verbatim; repeatable. Values that start with a dash need the equals form: --mcp-arg=--queue-tenant"),
        help="Start the local MCP server using the same runtime as the mneme-mcp executable",
    )

    register("worker-ops-check", cmd_worker_ops_check,
        *bundle("production worker deployment evidence bundle"),
        option("--min-processes", type=int, default=1),
        option("--max-restart-seconds", type=float, default=120.0),
        option("--max-heartbeat-age-seconds", type=float, default=120.0),
        option("--max-backlog", type=int, default=1000),
        option("--max-dead-jobs", type=int, default=0),
        option("--max-oldest-pending-age-seconds", type=float, default=300.0),
        option("--require-job-kind", action="append", default=[]),
        option("--allow-non-production", action="store_true"), fingerprint,
    )

    register("consolidation-ops-check", cmd_consolidation_ops_check,
        *bundle("production consolidation evidence bundle"),
        option("--min-worker-cycles", type=int, default=3),
        option("--min-processed-jobs", type=int, default=5),
        option("--max-dead-jobs", type=int, default=0),
        option("--require-worker-kind", action="append", default=[]),
        option("--require-provider-check", action="append", default=[]),
        option("--require-hosted-role", action="append", default=[]),
        option("--min-projection-cases", type=int, default=1),
        option("--min-affected-assertions", type=int, default=1),
        option("--min-affected-entities", type=int, default=1),
        option("--min-affected-relations", type=int, default=1),
        option("--min-gate-cases", type=int, default=3),
        option("--min-protected", type=int, default=1),
        option("--require-tier", choices=["smoke", "core", "archive"], action="append"),
        option("--min-embedding-dimensions", type=int, default=512),
        option("--min-embedding-cids", type=int, default=1),
        option("--require-consolidation-pass", action="append", default=[]),
        option("--min-evaluated-candidates", type=int, default=1),
        option("--min-promoted-candidates", type=int, default=1),
        option("--min-calibration-examples", type=int, default=20),
        option("--min-calibration-correct", type=int, default=1),
        option("--min-calibration-incorrect", type=int, default=1),
        option("--min-calibration-coverage", type=float, default=0.9),
        option("--max-calibration-false-accept-rate", type=float, default=0.1),
        option("--min-lifecycle-evaluated", type=int, default=1),
        option("--require-ops-counter", action="append", default=[]),
        option("--max-contradiction-backlog", type=int, default=0),
        option("--max-deployment-latency-ms", type=float, default=2000.0),
        fingerprint,
    )

    register("belief-revision-check", cmd_belief_revision_check,
        option("--cases", help="Path to JSON array of belief revision cases"),
        option("--cases-json", help="Inline JSON array of belief revision cases"),
        option("--min-cases", type=int, default=3),
        option("--require-case", action="append", default=[]), fingerprint,
    )

    register("provenance-trust-check", cmd_provenance_trust_check,
        option("--suite", help="Path to provenance trust validation suite JSON"),
        option("--suite-json", help="Inline provenance trust validation suite JSON"),
        setting("--c2pa-tool", help="Override c2patool-compatible verifier path for all suite cases"),
        setting("--timeout", env="MNEMOSYNE_PROVENANCE_TRUST_TIMEOUT", type=float,
            help="Per-case verifier timeout in seconds", default=30.0),
        option("--min-cases", type=int, default=1),
        option("--require-case", action="append", default=[]), fingerprint,
    )

    register("provenance-ops-check", cmd_provenance_ops_check,
        *bundle("production provenance operations evidence bundle"),
        option("--min-cases", type=int, default=3), option("--min-trusted-cases", type=int, default=1),
        option("--min-quarantine-cases", type=int, default=1),
        option("--min-trusted-roots", type=int, default=1),
        option("--min-trusted-issuers", type=int, default=1),
        option("--max-verifier-timeout-seconds", type=float, default=30.0),
        option("--max-deployment-latency-ms", type=float, default=2000.0),
        fingerprint,
    )

    register("multimodal-ops-check", cmd_multimodal_ops_check,
        *bundle("production multimodal retrieval evidence bundle"),
        option("--min-media-cases", type=int, default=3),
        option("--min-embedding-dimensions", type=int, default=512),
        option("--min-vector-cases", type=int, default=1),
        option("--min-derived-text-cases", type=int, default=1),
        option("--max-dead-jobs", type=int, default=0),
        option("--max-deployment-latency-ms", type=float, default=2000.0),
        option("--require-provider-check", action="append", default=[]),
        option("--require-modality", choices=["image", "audio", "video", "binary", "multimodal"], action="append"),
        fingerprint,
    )

    register("branch", cmd_branch,
        required("--name"),
        option("--from-branch", "--from", dest="from_branch", default="main"),
        option("--kind", default="scratch"),
        option("--tenant", help="Tenant scope for Postgres backend"),
        role, source_trust,
    )

    register("merge", cmd_merge,
        required("--from-branch"), option("--into", default="main"),
        option("--tenant", help="Tenant scope for Postgres backend"),
        role, source_trust,
    )

    register("discard", cmd_discard,
        required("--branch"),
        option("--tenant", help="Tenant scope for Postgres backend"),
        role, source_trust,
    )

    register("profile-add", cmd_profile_add,
        tenant, user,
        option("--kind", required=True,
            choices=["identity", "hard_instruction", "explicit_preference", "inferred_preference", "situational_preference", "temporary_state"]),
        required("--statement"), option("--scope", default="{}"), option("--exceptions", default="{}"),
        option("--confidence", type=float, default=0.7),
        option("--evidence-cid", action="append", default=[]), agent_role,
        source_trust,
    )

    register("profile-context", cmd_profile_context, tenant, user, option("--scope", default="{}"))

    register("profile-get-relevant", cmd_profile_get_relevant,
        tenant, user, option("--context", default="{}"),
    )

    register("profile-record-explicit", cmd_profile_record_explicit,
        tenant, user, required("--statement"), option("--scope", default="{}"),
        option("--confidence", type=float, default=0.9),
        option("--evidence-cid", action="append", default=[]),
    )

    register("profile-propose-inference", cmd_profile_propose_inference,
        tenant, user, required("--statement"), option("--context", default="{}"),
        option("--confidence", type=float, default=0.55),
        option("--evidence-cid", action="append", default=[]),
    )

    register("profile-correct", cmd_profile_correct,
        tenant, user, required("--id"), required("--statement"),
        option("--context", help="JSON object scope for the correction; omit to keep the corrected entry's scope"),
        option("--confidence", type=float, default=0.95), agent_role,
        option("--source-trust-tier", type=int, default=0),
    )

    register("profile-retire", cmd_profile_retire,
        tenant, user, required("--id"), operator_role,
        option("--source-trust-tier", type=int, default=0),
    )

    register("profile-record-mistake", cmd_profile_record_mistake,
        tenant, user, required("--pattern"), required("--description"),
        option("--scope", default="{}"), option("--suggestion"), option("--occurred-at"),
        agent_role, source_trust,
    )

    register("profile-retire-support-strategy", cmd_profile_retire_support_strategy,
        tenant, user, required("--strategy-id"), operator_role,
        option("--source-trust-tier", type=int, default=0),
    )

    register("graph-neighbors", cmd_graph_neighbors,
        tenant, option("--seed", action="append", required=True), main_branch,
        option("-k", type=int, default=8), *read_context,
    )

    register("graph-query", cmd_graph_query,
        tenant, option("--seed", action="append", required=True), main_branch,
        option("--hops", type=int, default=1), option("-k", type=int, default=8),
        *read_context,
    )

    register("graph-timeline", cmd_graph_timeline, tenant, required("--entity"), main_branch, *read_context)

    register("graph-as-of", cmd_graph_as_of,
        tenant, required("--subject"), required("--predicate"), required("--time"),
        main_branch, *read_context,
    )

    register("prefetch", cmd_prefetch,
        tenant,
        option("--candidates", required=True, help="JSON array of {query, probability, reason, metadata?}"),
        main_branch, agent_role, option("--user"),
        option("--capability-tag", action="append", default=[]), option("--purpose"),
    )

    for name, handler in (
        ("trajectory-log", cmd_trajectory_log),
        ("trajectory-record", cmd_trajectory_record),
    ):
        register(name, handler,
            tenant, user, required("--session"), required("--task"),
            option("--steps", required=True, help="JSON array of trajectory steps"),
            option("--outcome", required=True, choices=["success", "failure"]),
            option("--reward", type=float, required=True), required("--memory-version"),
        )

    for name, handler in (
        ("trajectory-attribute", cmd_trajectory_attribute),
        ("lesson-induce", cmd_lesson_induce),
        ("lesson-propose", cmd_lesson_propose),
    ):
        register(name, handler, option("--tenant"), required("--trajectory-id"))

    for name, handler in (
        ("procedure-induce", cmd_procedure_induce),
        ("procedure-propose", cmd_procedure_propose),
    ):
        register(name, handler, option("--tenant"), required("--lesson-id"))

    register("lesson-promote", cmd_lesson_promote,
        option("--tenant"), required("--lesson-id"),
        option("--cases", required=True, help="JSON array of regression cases"),
        role, source_trust,
    )

    for name, handler in (
        ("procedure-validate", cmd_procedure_validate),
        ("procedure-promote", cmd_procedure_promote),
    ):
        register(name, handler, option("--tenant"), required("--procedure-id"), role, source_trust)

    register("lesson-search", cmd_lesson_search,
        required("--signature"), option("--tenant"), option("--status"),
        option("--user"), operator_role, option("--limit", type=int, default=10),
    )

    register("procedure-search", cmd_procedure_search,
        required("--query"), option("--tenant"), option("--status"),
        option("--user"), operator_role, option("--limit", type=int, default=10),
    )

    register("framework-import", cmd_framework_import,
        required("--path"), option("--model", default=""), option("--name"),
        option("--tenant-id"), option("--user-id"),
        option("--wait", action="store_true", help="keep running until conversion finishes"),
    )

    register("skill-make-burnskill", cmd_skill_make_burnskill,
        required("--skill-id"), option("--model", default=""), option("--tenant-id"),
        option("--user-id"),
        option("--wait", action="store_true", help="keep running until conversion finishes"),
    )

    register("skill-ask", cmd_skill_ask,
        required("--skill-id"), required("--question"), option("--revision", type=int),
    )

    register("framework-status", cmd_framework_status, required("--skill-id"), option("--revision", type=int))

    register("skill-search", cmd_skill_search,
        required("--query"), option("--available", action="append"),
        option("--include-drafts", action="store_true"), option("--limit", type=int, default=5),
    )

    register("skill-get", cmd_skill_get,
        required("--skill-id"), option("--revision", type=int), option("--section"),
        option("--node-id", type=int), option("--attachment"), option("--offset", type=int, default=0),
        option("--limit", type=int, default=6000),
    )

    register("skill-set-state", cmd_skill_set_state,
        required("--skill-id"),
        option("--state", required=True, choices=["draft", "probation", "active", "labile", "demoted", "retired"]),
        option("--revision", type=int), option("--approve-effects", action="store_true"),
        option("--role", default="reader", choices=roles),
        option("--source-trust-tier", type=int, default=1),
    )

    register("skill-forget", cmd_skill_forget, required("--skill-id"))

    register("skill-export", cmd_skill_export,
        required("--skill-id"), required("--path"), option("--revision", type=int),
    )

    register("skill-validate", cmd_skill_validate, required("--path"))

    register("skill-outcome", cmd_skill_outcome,
        tenant, user, required("--skill-id"), option("--revision", type=int, required=True),
        option("--success", required=True, choices=["true", "false"]),
        required("--evidence"), option("--task", default=""), agent_role,
        option("--source-trust-tier", type=int, default=1),
    )

    register("procedure-rollback", cmd_procedure_rollback,
        option("--tenant"), required("--procedure-id"), role, source_trust,
    )

    register("intention-schedule", cmd_intention_schedule,
        tenant, user, required("--agent"), option("--trigger-type", default="exact_time"),
        required("--trigger-expression"), required("--action"), required("--due-at"),
        option("--evidence-cid", action="append", default=[]), option("--priority", default="normal"),
        option("--dependency", action="append", default=[]), option("--recurrence-policy"),
        option("--reschedule-history", help="JSON array of earlier reschedule records"),
        option("--idempotency-key"), aliases=[MCP_TOOL_COMMAND_ALIASES['intention-schedule']],
    )

    register("intention-cancel", cmd_intention_cancel,
        tenant, required("--intention-id"), option("--expected-revision"),
        option("--idempotency-key"), option("--cancelled-by"),
        aliases=[MCP_TOOL_COMMAND_ALIASES['intention-cancel']],
    )

    register("intention-update", cmd_intention_update,
        tenant, required("--intention-id"), user, required("--agent"),
        option("--due-at"), option("--action"), option("--recurrence-policy"),
        option("--expected-revision"), option("--idempotency-key"),
        aliases=[MCP_TOOL_COMMAND_ALIASES['intention-update']],
    )

    register("intention-evaluate", cmd_intention_evaluate,
        tenant, required("--evaluated-at"), required("--trigger-context"),
        required("--operating-point"), aliases=[MCP_TOOL_COMMAND_ALIASES['intention-evaluate']],
    )

    register("intention-list", cmd_intention_list,
        tenant, option("--include-revision", action="store_true"),
        aliases=[MCP_TOOL_COMMAND_ALIASES['intention-list']],
    )

    register("outcome-evaluate", cmd_outcome_evaluate,
        option("--trajectory-id"), option("--before-successes", type=int),
        option("--after-successes", type=int), option("--total-cases", type=int),
    )

    register("parametric-propose", cmd_parametric_propose, tenant, role, source_trust)

    register("parametric-evaluate", cmd_parametric_evaluate,
        required("--artifact-uri"), role, source_trust,
        option("--protected-case-count", type=int, default=1),
        option("--gate-failed", action="store_true"),
        option("--protected-regression", action="append", default=[]),
    )

    register("parametric-rollback", cmd_parametric_rollback,
        required("--artifact-uri"), required("--reason"), role, source_trust,
        option("--protected-case-count", type=int, default=1),
    )

    register("tools", cmd_tools)

    register("eval", cmd_eval,
        option("suite", nargs="?", choices=["seed", "g0"], default="seed"),
        option("--repo-root", type=Path, default=Path(__file__).resolve().parents[2]),
        option("--out-dir", type=Path, default=Path('eval/g0/reports')),
        option("--baseline-name", default="baseline-0"), option("--pinned-commit"),
        option("--controller-telemetry", type=Path,
            help="optional JSON artifact with controller_avg_watts and controller_cost_usd_per_hour for controller_watts_per_dollar"),
        option("--write-baseline", action="store_true"), option("--print-json", action="store_true"),
    )

    register("queue-snapshot", cmd_queue_snapshot)

    register("gate-case-add", cmd_gate_case_add,
        option("--id"), required("--signature"), required("--query"),
        required("--expected-substring"),
        option("--tier", choices=["smoke", "core", "archive"], default="smoke"),
        option("--origin", choices=["curated", "genuine", "synthetic"], default="curated"),
        option("--mode", choices=["shadow", "active"], default="active"),
        option("--protected", action="store_true"),
    )

    register("gate-case-list", cmd_gate_case_list)

    register("gate-suite-check", cmd_gate_suite_check,
        option("--min-cases", type=int, default=0), option("--min-protected", type=int, default=1),
        option("--require-tier", choices=["smoke", "core", "archive"], action="append"),
        fingerprint, option("--include-cases", action="store_true"),
    )

    register("queue-enqueue", cmd_queue_enqueue,
        required("--kind"), option("--payload", default="{}"),
        option("--max-attempts", type=int, default=3),
    )

    for name, handler in (
        ("projection-recompute-enqueue", cmd_projection_recompute_enqueue),
        ("projection-recompute-once", cmd_projection_recompute_once),
    ):
        register(name, handler,
            tenant, option("--user", default="system"), main_branch,
            option("--cid", action="append", required=True),
            option("--max-attempts", type=int, default=3),
            option("--no-enqueue-consolidation", action="store_true"),
        )

    register("queue-drain", cmd_queue_drain, option("--kind"), option("--limit", type=int, default=10))

    register("worker-run", cmd_worker_run,
        option("--kind"),
        setting("--limit", env="MNEMOSYNE_WORKER_LIMIT", type=int, default=10),
        setting("--max-cycles", env="MNEMOSYNE_WORKER_MAX_CYCLES", type=int,
            help="Maximum worker supervision cycles before exiting", default=1),
        setting("--idle-exit-after", env="MNEMOSYNE_WORKER_IDLE_EXIT_AFTER", type=int,
            help="Stop after this many idle cycles; set 0 to disable idle exit", default=1),
        setting("--poll-interval", env="MNEMOSYNE_WORKER_POLL_INTERVAL", type=float,
            help="Seconds to sleep between worker cycles", default=0.0),
        setting("--fail-on-dead", env="MNEMOSYNE_WORKER_FAIL_ON_DEAD", action="store_true",
            help="Exit nonzero if the final queue snapshot contains dead jobs"),
    )

    register("ops-report", cmd_ops_report,
        tenant, option("--proxy-score", type=float), option("--true-score", type=float),
        option("--min-diversity", type=float, default=0.2),
        option("--max-proxy-gap", type=float, default=0.15),
        option("--max-open-contradictions", type=int, default=0),
        option("--require-clean-vector-hygiene", action="store_true",
            help="Fail ops-report if Postgres has embeddable NULL vectors or vectors in the non-embeddable none partition"),
        option("--dashboard-html", help="Write a static HTML dashboard artifact to this path"),
        option("--dashboard-package-dir",
            help="Write static dashboard HTML, JSON snapshot, and manifest files to this directory"),
        setting("--audit-hmac-command",
            help="External Vault-transit HMAC adapter; setting it emits the audit-retention evidence section"),
        setting("--audit-hmac-timeout", type=float, default=30.0),
        setting("--audit-local-hmac-secret-file",
            help="Development-only non-production audit HMAC secret (never satisfies the vault-hmac gate)"),
        setting("--audit-retention-dir",
            help="Durable directory that retains the verified audit hash-chain document (hash_chain.retained)"),
        setting("--audit-pgaudit-dsn",
            help="DSN for the live pgaudit enablement/retention probe (defaults to the postgres backend DSN)"),
        setting("--audit-worm-command",
            help="External adapter that writes an object-locked WORM copy of the chain and prints retention evidence"),
        setting("--audit-worm-timeout", type=float, default=120.0),
    )

    register("ops-metrics-push", cmd_ops_metrics_push,
        tenant,
        setting("--metrics-url", env="MNEMOSYNE_OPS_METRICS_URL",
            help="VictoriaMetrics /api/v1/import/prometheus endpoint"),
        setting("--interval", env="MNEMOSYNE_OPS_METRICS_INTERVAL", type=float,
            help="Seconds between pushes; 0 pushes once and exits", default=0.0),
        option("--timeout", type=float, default=10.0),
        setting("--dashboard-html-out", env="MNEMOSYNE_OPS_DASHBOARD_HTML_OUT",
            help="Also render the ops dashboard HTML artifact to this path each push"),
        option("--min-diversity", type=float, default=0.2),
        option("--max-proxy-gap", type=float, default=0.15),
        option("--max-open-contradictions", type=int, default=0),
    )

    register("ops-dashboard-check", cmd_ops_dashboard_check,
        option("--dashboard-package-dir", help="Path to an ops-report dashboard package directory"),
        option("--dashboard-url", help="Hosted dashboard HTML URL to validate"),
        option("--manifest-url", help="Optional hosted dashboard package manifest URL"),
        option("--snapshot-url", help="Optional hosted dashboard snapshot JSON URL"),
        option("--ops-bundle", help="Path to production dashboard operations evidence bundle"),
        option("--ops-bundle-json", help="Inline production dashboard operations evidence bundle JSON"),
        option("--expected-tenant", help="Require dashboard package tenant_id to match this value"),
        option("--allow-insecure-localhost", action="store_true",
            help="Allow http://localhost or 127.0.0.1 only for local hosted dashboard tests"),
        setting("--timeout", env="MNEMOSYNE_OPS_DASHBOARD_CHECK_TIMEOUT", type=float, default=10.0),
        setting("--max-bytes", env="MNEMOSYNE_OPS_DASHBOARD_CHECK_MAX_BYTES", type=int, default=str(1024 * 1024)),
        option("--max-refresh-age-seconds", type=float, default=300.0),
        option("--max-refresh-interval-seconds", type=float, default=300.0),
        option("--allow-non-production", action="store_true"), fingerprint,
    )

    register("provider-check", cmd_provider_check,
        option("--provider-manifest", help="JSON deployment manifest for provider health gates"),
        setting("--provider-latency-samples", env="MNEMOSYNE_PROVIDER_CHECK_LATENCY_SAMPLES", type=int,
            help="Number of embedding/reranker health-call latency samples to collect", default=1),
        setting("--max-provider-p95-latency-ms", env="MNEMOSYNE_PROVIDER_CHECK_MAX_P95_LATENCY_MS", type=float,
            help="Fail provider-check when embedding or reranker p95 latency exceeds this threshold", default=2000.0),
        setting("--provider-oidc-allowed-internal-hosts", env="MNEMOSYNE_IDP_ALLOWED_INTERNAL_HOSTS",
            help="Comma-separated internal/private hostnames the OIDC JWKS URL may resolve to for a self-hosted IdP behind a private-network ingress. Mirrors idp-jwks-live-check's --idp-allowed-internal-hosts; without it the JWKS fetch is refused as an SSRF risk and the oidc subcheck can never pass on a self-hosted deployment.",
            default=""),
    )

    register("specialist-manifest", cmd_specialist_manifest,
        option("--role",
            choices=["reasoner", "extractor", "resolver", "embedder", "media_embedder", "reranker", "lexical_retriever", "graph_retriever", "parametric_trainer", "dreamer", "reality_monitor", "workspace_controller"],
            help="Return only specialists with this role"),
    )

    register("hosted-llm-check", cmd_hosted_llm_check,
        option("--hosted-llm-manifest", required=True,
            help="JSON manifest of hosted LLM/provider role endpoints to validate"),
        setting("--timeout", env="MNEMOSYNE_HOSTED_LLM_CHECK_TIMEOUT", type=float,
            help="Default per-provider timeout in seconds", default=30.0),
        option("--allow-insecure-localhost", action="store_true",
            help="Allow http://localhost or 127.0.0.1 only for local validation tests"),
        fingerprint,
    )

    register("deployment-soak", cmd_deployment_soak,
        setting("--soak-manifest", env="MNEMOSYNE_DEPLOYMENT_SOAK_MANIFEST",
            required=not bool(os.environ.get('MNEMOSYNE_DEPLOYMENT_SOAK_MANIFEST')),
            help="JSON manifest of allowed deployment preflight commands to run"),
        setting("--check-timeout", env="MNEMOSYNE_DEPLOYMENT_SOAK_CHECK_TIMEOUT", type=float,
            help="Default per-check timeout in seconds", default=30.0),
        option("--evidence-dir",
            help="Write deployment-soak report, per-check JSON, and manifest evidence files to this directory"),
    )

    register("release-audit", cmd_release_audit,
        option("--soak-report", help="Path to deployment-soak-report.json"),
        option("--evidence-manifest", help="Path to a mnemosyne.deployment_soak_evidence manifest.json bundle"),
        option("--require-command", action="append", choices=sorted(DEPLOYMENT_SOAK_COMMANDS),
            help="Required deployment-soak child command; defaults to the production release profile"),
        option("--require-provider-check", action="append",
            choices=sorted(PRODUCTION_RELEASE_REQUIRED_PROVIDER_CHECKS),
            help="Required provider-check subcheck; defaults to the production release profile"),
        option("--require-provider-forbid-local", action="store_true", dest="require_provider_forbid_local",
            default=True, help="Require provider-check manifest forbid_local=true and non-local retrieval backends"),
        option("--allow-provider-local", action="store_false", dest="require_provider_forbid_local",
            help="Allow local provider/retrieval evidence for non-production dry runs"),
        option("--require-production-validated", action="store_true", default=False,
            help="Fail unless the deployment-soak report is production scoped, operator asserted, and explicitly marked production_validated"),
        fingerprint,
        setting("--collector-public-key-file",
            help="Collector Ed25519 public key (PEM) used to verify the evidence-bundle signature"),
        setting("--evidence-signature-file",
            help="Detached signature document; defaults to <evidence-manifest>.sig.json"),
        setting("--require-signed-evidence", action="store_true",
            help="Fail unless the evidence manifest carries a valid collector signature"),
    )

    register("evidence-keygen", cmd_evidence_keygen,
        setting("--private-key-file", env="MNEMOSYNE_COLLECTOR_SIGNING_KEY_FILE",
            required=not bool(os.environ.get('MNEMOSYNE_COLLECTOR_SIGNING_KEY_FILE'))),
        setting("--public-key-file", env="MNEMOSYNE_COLLECTOR_PUBLIC_KEY_FILE",
            required=not bool(os.environ.get('MNEMOSYNE_COLLECTOR_PUBLIC_KEY_FILE'))),
    )

    register("evidence-sign", cmd_evidence_sign,
        required("--evidence-manifest"),
        setting("--private-key-file", env="MNEMOSYNE_COLLECTOR_SIGNING_KEY_FILE",
            required=not bool(os.environ.get('MNEMOSYNE_COLLECTOR_SIGNING_KEY_FILE'))),
        setting("--signature-file", env="MNEMOSYNE_EVIDENCE_SIGNATURE_FILE"),
    )

    register("evidence-verify", cmd_evidence_verify,
        required("--evidence-manifest"),
        setting("--public-key-file", env="MNEMOSYNE_COLLECTOR_PUBLIC_KEY_FILE",
            required=not bool(os.environ.get('MNEMOSYNE_COLLECTOR_PUBLIC_KEY_FILE'))),
        setting("--signature-file", env="MNEMOSYNE_EVIDENCE_SIGNATURE_FILE"),
    )

    register("audit-chain-export", cmd_audit_chain_export,
        tenant, required("--output"),
        setting("--hmac-command", env="MNEMOSYNE_AUDIT_HMAC_COMMAND"),
        setting("--hmac-timeout", env="MNEMOSYNE_AUDIT_HMAC_TIMEOUT", type=float, default=30.0),
        setting("--local-hmac-secret-file", env="MNEMOSYNE_AUDIT_LOCAL_HMAC_SECRET_FILE"),
    )

    register("audit-chain-verify", cmd_audit_chain_verify,
        tenant, required("--chain-file"),
        setting("--hmac-command", env="MNEMOSYNE_AUDIT_HMAC_COMMAND"),
        setting("--hmac-timeout", env="MNEMOSYNE_AUDIT_HMAC_TIMEOUT", type=float, default=30.0),
        setting("--local-hmac-secret-file", env="MNEMOSYNE_AUDIT_LOCAL_HMAC_SECRET_FILE"),
    )

    register("production-evidence-verify", cmd_production_evidence_verify,
        option("bundle_dir",
            help="Path to an already captured production evidence bundle; verifies custody metadata offline without rerunning production checks"),
        option("--expected-bundle-fingerprint",
            help="Expected bundle-manifest.json sha256 fingerprint from an out-of-band operator fingerprint record; required for custody review"),
        option("--fingerprint-record",
            help="Absolute path to the out-of-band production fingerprint record written by capture-production-evidence.sh; preferred over copying the fingerprint manually"),
        option("--internal-consistency-only", action="store_true",
            help="Allow offline structure/redaction replay without an out-of-band fingerprint; diagnostic only, not custody evidence"),
        option("--report-output",
            help="Absolute path outside the bundle under review where the verifier JSON report is written; the file must not already exist"),
    )

    register("tls-cert-check", cmd_tls_cert_check,
        setting("--url", env="MNEMOSYNE_TLS_CHECK_URL"),
        setting("--host", env="MNEMOSYNE_TLS_CHECK_HOST"),
        setting("--port", env="MNEMOSYNE_TLS_CHECK_PORT", type=int, default=443),
        setting("--server-name", env="MNEMOSYNE_TLS_CHECK_SERVER_NAME"),
        setting("--ca-file", env="MNEMOSYNE_TLS_CHECK_CA_FILE"),
        setting("--timeout", env="MNEMOSYNE_TLS_CHECK_TIMEOUT", type=float, default=10.0),
        setting("--min-days-valid", env="MNEMOSYNE_TLS_CHECK_MIN_DAYS_VALID", type=float, default=30.0),
        setting("--min-tls-version", env="MNEMOSYNE_TLS_CHECK_MIN_TLS_VERSION", choices=["TLSv1.2", "TLSv1.3"],
            default="TLSv1.2"),
    )

    register("tls-rotation-plan-check", cmd_tls_rotation_plan_check,
        setting("--current-cert-file", env="MNEMOSYNE_TLS_ROTATION_CURRENT_CERT_FILE",
            required=not bool(os.environ.get('MNEMOSYNE_TLS_ROTATION_CURRENT_CERT_FILE'))),
        setting("--candidate-cert-file", env="MNEMOSYNE_TLS_ROTATION_CANDIDATE_CERT_FILE",
            required=not bool(os.environ.get('MNEMOSYNE_TLS_ROTATION_CANDIDATE_CERT_FILE'))),
        option("--hostname", action="append",
            default=os.environ.get('MNEMOSYNE_TLS_ROTATION_HOSTNAMES', '').split(',') if os.environ.get('MNEMOSYNE_TLS_ROTATION_HOSTNAMES') else [],
            help="Hostname expected on both current and candidate certificates; repeat or comma-separate"),
        setting("--min-current-days-valid", env="MNEMOSYNE_TLS_ROTATION_MIN_CURRENT_DAYS_VALID", type=float,
            default=7.0),
        setting("--min-candidate-days-valid", env="MNEMOSYNE_TLS_ROTATION_MIN_CANDIDATE_DAYS_VALID", type=float,
            default=30.0),
        setting("--min-overlap-days", env="MNEMOSYNE_TLS_ROTATION_MIN_OVERLAP_DAYS", type=float, default=7.0),
        setting("--require-issuer-continuity", env="MNEMOSYNE_TLS_ROTATION_REQUIRE_ISSUER_CONTINUITY",
            action="store_true"),
    )

    register("tls-lifecycle-ops-check", cmd_tls_lifecycle_ops_check,
        *bundle("production TLS lifecycle evidence bundle"),
        option("--min-hostnames", type=int, default=1),
        # Mirrors tls-rotation-plan-check: deployments with short-lived automated
        # ACME certificates (e.g. 24h step-ca leafs) declare their real rotation
        # policy through these environment defaults instead of the long-lived-cert
        # constants, so honest lifecycle evidence is not rejected structurally.
        setting("--min-current-days-valid", env="MNEMOSYNE_TLS_LIFECYCLE_MIN_CURRENT_DAYS_VALID", type=float,
            default=7.0),
        setting("--min-candidate-days-valid", env="MNEMOSYNE_TLS_LIFECYCLE_MIN_CANDIDATE_DAYS_VALID", type=float,
            default=30.0),
        setting("--min-overlap-days", env="MNEMOSYNE_TLS_LIFECYCLE_MIN_OVERLAP_DAYS", type=float, default=7.0),
        option("--allow-non-production", action="store_true"),
        option("--allow-localhost", action="store_true"), fingerprint,
    )

    register("mcp-sse-soak", cmd_mcp_sse_soak,
        setting("--base-url", env="MNEMOSYNE_MCP_SSE_BASE_URL", dest="mcp_sse_base_url",
            help="Legacy MCP SSE base URL; derives /sse when --sse-url is omitted"),
        setting("--sse-url", env="MNEMOSYNE_MCP_SSE_URL", dest="mcp_sse_url",
            help="Explicit legacy MCP SSE endpoint URL"),
        option("--auth-token",
            default=os.environ.get('MNEMOSYNE_MCP_SSE_AUTH_TOKEN') or os.environ.get('MNEMOSYNE_MCP_TOKEN'),
            help="Bearer token for legacy SSE requests"),
        option("--mcp-session-token",
            default=os.environ.get('MNEMOSYNE_MCP_SSE_SESSION_TOKEN') or os.environ.get('MNEMOSYNE_MCP_SESSION_TOKEN'),
            help="Signed Mnemosyne session token forwarded to the legacy SSE endpoint"),
        setting("--iterations", env="MNEMOSYNE_MCP_SSE_SOAK_ITERATIONS", type=int,
            help="Number of legacy SSE stream-open checks to run", default=3),
        setting("--timeout", env="MNEMOSYNE_MCP_SSE_SOAK_TIMEOUT", type=float, help="Per-stream timeout in seconds",
            default=10.0),
        setting("--min-events", env="MNEMOSYNE_MCP_SSE_MIN_EVENTS", type=int,
            help="Minimum SSE events each stream must emit", default=1),
        setting("--max-bytes", env="MNEMOSYNE_MCP_SSE_MAX_BYTES", type=int,
            help="Maximum bytes read from each SSE stream before failing closed", default=65536),
        setting("--expected-event", env="MNEMOSYNE_MCP_SSE_EXPECTED_EVENT",
            help="Required SSE event name; pass an empty string to skip this check", default="endpoint"),
        setting("--require-endpoint-data", env="MNEMOSYNE_MCP_SSE_REQUIRE_ENDPOINT_DATA", action="store_true",
            dest="require_endpoint_data", help="Fail unless an endpoint event carries non-empty data", default=True),
        option("--no-require-endpoint-data", action="store_false", dest="require_endpoint_data",
            help="Allow streams without endpoint-event data"),
    )

    register("mcp-http-soak", cmd_mcp_http_soak,
        setting("--base-url", env="MNEMOSYNE_MCP_HTTP_BASE_URL", dest="mcp_http_base_url",
            help="Hosted MCP HTTP base URL; derives /healthz and /mcp when explicit URLs are omitted"),
        setting("--health-url", env="MNEMOSYNE_MCP_HTTP_HEALTH_URL", dest="mcp_http_health_url",
            help="Explicit hosted MCP health URL"),
        setting("--rpc-url", env="MNEMOSYNE_MCP_HTTP_RPC_URL", dest="mcp_http_rpc_url",
            help="Explicit hosted MCP JSON-RPC URL"),
        option("--auth-token",
            default=os.environ.get('MNEMOSYNE_MCP_HTTP_AUTH_TOKEN') or os.environ.get('MNEMOSYNE_MCP_TOKEN'),
            help="Bearer token for hosted MCP requests"),
        option("--mcp-session-token",
            default=os.environ.get('MNEMOSYNE_MCP_HTTP_SESSION_TOKEN') or os.environ.get('MNEMOSYNE_MCP_SESSION_TOKEN'),
            help="Signed Mnemosyne session token forwarded to the hosted MCP endpoint"),
        setting("--iterations", env="MNEMOSYNE_MCP_HTTP_SOAK_ITERATIONS", type=int,
            help="Number of initialize/list/read-only-call loops to run", default=5),
        setting("--timeout", env="MNEMOSYNE_MCP_HTTP_SOAK_TIMEOUT", type=float, help="Per-request timeout in seconds",
            default=10.0),
        setting("--read-only-tool", env="MNEMOSYNE_MCP_HTTP_SOAK_TOOL",
            help="Read-only MCP tool used for the repeated call check", default="residency_policy"),
        setting("--tool-arguments", env="MNEMOSYNE_MCP_HTTP_SOAK_TOOL_ARGUMENTS",
            help="JSON object of read-only tool arguments", default="{}"),
        setting("--expected-transport", env="MNEMOSYNE_MCP_HTTP_EXPECTED_TRANSPORT",
            help="Expected health transport value; pass an empty string to skip this check", default="http-json-rpc"),
        setting("--require-stateless", env="MNEMOSYNE_MCP_HTTP_SOAK_REQUIRE_STATELESS", action="store_true",
            help="Fail unless /healthz reports stateless=true"),
        setting("--client-cert", env="MNEMOSYNE_MCP_HTTP_CLIENT_CERT", dest="client_cert",
            help="PEM client certificate (leaf+intermediate bundle) presented for mutual TLS; requires --client-key"),
        setting("--client-key", env="MNEMOSYNE_MCP_HTTP_CLIENT_KEY", dest="client_key",
            help="PEM private key for --client-cert (mutual TLS)"),
    )

    register("mcp-streamable-http-soak", cmd_mcp_streamable_http_soak,
        setting("--base-url", env="MNEMOSYNE_MCP_STREAMABLE_HTTP_BASE_URL", dest="mcp_streamable_http_base_url",
            help="Official SDK StreamableHTTP base URL; derives /healthz and /mcp when explicit URLs are omitted"),
        setting("--health-url", env="MNEMOSYNE_MCP_STREAMABLE_HTTP_HEALTH_URL", dest="mcp_streamable_http_health_url",
            help="Explicit SDK StreamableHTTP health URL"),
        setting("--streamable-url", env="MNEMOSYNE_MCP_STREAMABLE_HTTP_URL", dest="mcp_streamable_http_url",
            help="Explicit SDK StreamableHTTP MCP endpoint URL"),
        option("--auth-token",
            default=os.environ.get('MNEMOSYNE_MCP_STREAMABLE_HTTP_AUTH_TOKEN') or os.environ.get('MNEMOSYNE_MCP_TOKEN'),
            help="Bearer token for hosted StreamableHTTP gateway requests"),
        option("--mcp-session-token",
            default=os.environ.get('MNEMOSYNE_MCP_STREAMABLE_HTTP_SESSION_TOKEN') or os.environ.get('MNEMOSYNE_MCP_SESSION_TOKEN'),
            help="Signed Mnemosyne session token forwarded to the hosted StreamableHTTP endpoint"),
        setting("--iterations", env="MNEMOSYNE_MCP_STREAMABLE_HTTP_SOAK_ITERATIONS", type=int,
            help="Number of initialize/list/read-only-call StreamableHTTP loops to run", default=3),
        setting("--timeout", env="MNEMOSYNE_MCP_STREAMABLE_HTTP_SOAK_TIMEOUT", type=float,
            help="Per-request timeout in seconds", default=10.0),
        setting("--read-only-tool", env="MNEMOSYNE_MCP_STREAMABLE_HTTP_SOAK_TOOL",
            help="Read-only MCP tool used for the repeated call check", default="residency_policy"),
        setting("--tool-arguments", env="MNEMOSYNE_MCP_STREAMABLE_HTTP_SOAK_TOOL_ARGUMENTS",
            help="JSON object of read-only tool arguments", default="{}"),
        setting("--expected-transport", env="MNEMOSYNE_MCP_STREAMABLE_HTTP_EXPECTED_TRANSPORT",
            help="Expected health transport value; pass an empty string to skip this check",
            default="mcp-sdk-streamable-http"),
        setting("--client-cert", env="MNEMOSYNE_MCP_STREAMABLE_HTTP_CLIENT_CERT", dest="client_cert",
            help="PEM client certificate (leaf+intermediate bundle) presented for mutual TLS; requires --client-key"),
        setting("--client-key", env="MNEMOSYNE_MCP_STREAMABLE_HTTP_CLIENT_KEY", dest="client_key",
            help="PEM private key for --client-cert (mutual TLS)"),
    )

    register("residency-policy", cmd_residency_policy)

    register("consolidate-once", cmd_consolidate_once)

    register("capability", cmd_capability,
        option("--json", dest="as_json", action="store_true",
            help="Emit the capability report as JSON instead of shell-exportable lines"),
    )

    register("compact-local", cmd_compact_local,
        option("--db",
            help="Path to a local SQLite database file or directory of per-tenant SQLite DBs (defaults to --store)"),
        option("--embedding-cache",
            help="Optional path to HTTP embedding cache SQLite database to migrate to binary BLOB storage"),
        option("--embedding-cache-dtype", default="f64", choices=["f32", "f16", "f64"],
            help="Precision for existing JSON vectors. The default f64 preserves values. f32 and f16 round them."),
        option("--dry-run", action="store_true", help="Inspect and report estimated savings without mutating any file"),
        option("--backup", action=argparse.BooleanOptionalAction, default=True,
            help="Create a verified SQLite backup before mutating files (default: enabled)"),
        option("--archive-dir",
            help="Directory for SHA-256 hash-chained gzip archives of pruned/compacted audit_log records"),
        option("--keep-recent-audit-days", type=int, default=7,
            help="Retain non-security audit_log rows newer than N days; pass -1 to disable age pruning"),
        option("--max-audit-record-bytes", type=int, default=16384,
            help="Compact oversized non-security audit_log diff payloads larger than this threshold"),
        option("--compact-fts", action=argparse.BooleanOptionalAction, default=True,
            help="Rebuild search with date anchors, excluding erased and operational rows"),
        option("--compact-tool-metadata", action=argparse.BooleanOptionalAction, default=True,
            help="Strip duplicated raw tool output from evidence.metadata['tool_observation'] while preserving structured keys"),
        option("--compact-learning", action=argparse.BooleanOptionalAction, default=True,
            help="Replace duplicate long tool outputs with checked references to live evidence"),
        option("--compact-knowledge-page-embeddings", action=argparse.BooleanOptionalAction, default=True,
            help="Migrate knowledge_pages.maintenance JSON embeddings into knowledge_pages.embedding BLOB"),
        option("--compact-source-changes", action=argparse.BooleanOptionalAction, default=True,
            help="Prune changes older than the last 4096 revisions per tenant, keeping incremental reads intact"),
        option("--expire-working", action=argparse.BooleanOptionalAction, default=True,
            help="Record due expirations and remove expired working items"),
        option("--vacuum", action=argparse.BooleanOptionalAction, default=True,
            help="Checkpoint WAL, VACUUM, and run PRAGMA quick_check after compaction"),
        help="Safely compact local SQLite memory store and optional embedding cache (never mutates Postgres)",
    )
    register("learning-retention", cmd_learning_retention,
        required("--tenant-id"),
        option("--days", type=int, default=None,
            help="Age cutoff in days (default: OperatingPolicy.learning_retention_days, else 90)"),
        option("--apply", action="store_true", help="Fold and drop the reported history; without it nothing is written"),
        option("--role", default="reader", help="Needs operator authority"),
        option("--source-trust-tier", type=int, default=1),
        help="Report, or with --apply drop, terminal learning episodes and receipts older than --days after folding everything derived from them into aggregates (operator only; dry run by default)",
    )
    if learning_commands:
        _add_learning_commands(sub, _requested)
    return parser


def main(argv: list[str] | None = None) -> int:
    from mnemosyne.capability import maybe_autotune

    # Opt-in capability autotune (MNEMOSYNE_CAPABILITY_AUTOTUNE=1): fills env
    # defaults for unset knobs before any command reads them; strict no-op
    # unless the flag is set (registered in CONFIG-DRIFT-CHECKS.md).
    maybe_autotune()
    tokens = sys.argv[1:] if argv is None else argv
    # A flag value can also be a command name. Build every possible match and
    # let argparse decide which token is the command. Help needs the full list.
    requested = None if not tokens or "-h" in tokens or "--help" in tokens else set(tokens)
    learning = requested is None or any(name.replace("_", "-") in requested for name in LEARNING_TOOL_COMMANDS)
    try:
        args = build_parser(learning_commands=learning, _requested=requested).parse_args(tokens)
    except argparse.ArgumentError:
        args = build_parser(learning_commands=learning).parse_args(tokens)
    # An MCP-name alias runs as the command it names, so the session and
    # authorization checks keyed on the command name apply to it unchanged.
    args.command = _CANONICAL_COMMAND.get(args.command, args.command)
    if args.evaluation_read_only and (
        args.backend != "local"
        or args.command not in {"search", "explain", "answer", "eval-query-batch", "eval-answer-batch"}
    ):
        build_parser(learning_commands=learning).error(
            "--evaluation-read-only is restricted to local evaluation query/answer commands"
        )
    if args.command not in {"session-exchange", "idp-authz-policy-check"}:
        apply_session_identity(args)
    from contextlib import ExitStack

    with ExitStack() as store_hold, ExitStack() as engine_lifetime:
        # Long-running commands lock the local store per call or cycle, and soak spawns children on it.
        if args.command not in {"mcp-serve", "worker-run", "ops-metrics-push", "deployment-soak"}:
            args.store_hold = store_hold
            args.engine_lifetime = engine_lifetime
        args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""OAuth resource-server configuration for the Streamable HTTP owner tools."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import anyio
from mcp.server.auth.middleware.bearer_auth import (
    AuthenticatedUser,
    BearerAuthBackend,
    RequireAuthMiddleware,
)
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.routes import (
    build_resource_metadata_url,
    create_protected_resource_routes,
)
from pydantic import AnyHttpUrl
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route, request_response

from mnemosyne.oidc_jwks import load_oidc_jwks, oidc_jwks_loader
from mnemosyne.owner_mcp import _WRITE_TOOLS, DELETE_SCOPE, READ_SCOPE, WRITE_SCOPE
from mnemosyne.security import OidcJwtVerifier, SessionAuthError, SessionIdentity
from mnemosyne.shared_profile import SharedProfile


def _https_url(value: Any, label: str) -> AnyHttpUrl:
    url = AnyHttpUrl(value)
    if url.scheme != "https" or any(
        part is not None
        for part in (url.username, url.password, url.query, url.fragment)
    ):
        raise ValueError(
            f"{label} must be an absolute HTTPS URL without credentials, query or fragment"
        )
    return url


def _nonempty(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and value.isprintable()
    )


def hosted_configuration(
    profile: SharedProfile,
    *,
    resource: str,
    issuer: str,
    jwks_url: str,
    subjects: list[str],
    clients: list[str],
) -> dict[str, Any]:
    """Build a personal resource-server configuration without contacting the identity provider."""
    public_url = str(_https_url(resource, "resource"))
    _https_url(issuer, "issuer")
    _https_url(jwks_url, "jwks_url")
    if (
        not subjects
        or not all(_nonempty(subject) for subject in subjects)
        or len(set(subjects)) != len(subjects)
    ):
        raise ValueError("Supply a unique nonempty OAuth subject for each linked login")
    if not clients:
        raise ValueError("Supply at least one --client CLIENT_ID=AGENT")
    registrations = {}
    for value in clients:
        client_id, _, agent = value.rpartition("=")
        if (
            not _nonempty(client_id)
            or not _nonempty(agent)
            or len(agent) > 256
            or client_id in registrations
        ):
            raise ValueError(
                "Each --client needs a unique CLIENT_ID and a printable AGENT label of up to 256 characters"
            )
        registrations[client_id] = agent
    return {
        "resource": public_url,
        "issuer": issuer,
        "jwks_url": jwks_url,
        "clients": registrations,
        "owners": {
            sub: {"tenant_id": profile.tenant_id, "user_id": profile.user_id}
            for sub in subjects
        },
    }


class HostedOAuth:
    """Bind IdP subjects to owner namespaces, independently of client subscriptions."""

    def __init__(self, path: str | Path):
        config_path = Path(path)
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(config, dict) or set(config) - {
            "resource",
            "issuer",
            "jwks_url",
            "jwks_file",
            "owners",
            "clients",
        }:
            raise ValueError("Invalid hosted OAuth configuration fields")
        self.resource_url = _https_url(config.get("resource"), "resource")
        self.issuer_url = _https_url(config.get("issuer"), "issuer")
        if config["resource"] != str(self.resource_url):
            raise ValueError(f"Use the canonical resource URL {self.resource_url}")
        self.metadata_url = build_resource_metadata_url(self.resource_url)
        self.clients = config.get("clients")
        self.owners = config.get("owners")
        if (
            not isinstance(self.clients, dict)
            or not self.clients
            or not all(_nonempty(k) and _nonempty(v) for k, v in self.clients.items())
        ):
            raise ValueError("clients must map OAuth client IDs to Mnemosyne agent IDs")
        if not isinstance(self.owners, dict) or not self.owners:
            raise ValueError("owners must map OAuth subjects to memory owners")
        tenant_owners = {}
        for subject, owner in self.owners.items():
            if (
                not _nonempty(subject)
                or not isinstance(owner, dict)
                or set(owner) != {"tenant_id", "user_id"}
                or not all(_nonempty(value) for value in owner.values())
            ):
                raise ValueError("Each owner requires a subject, tenant_id and user_id")
            if (
                tenant_owners.setdefault(owner["tenant_id"], owner["user_id"])
                != owner["user_id"]
            ):
                raise ValueError("Give distinct owners distinct tenants")
        jwks_file = config.get("jwks_file")
        jwks = {
            "jwks": None,
            "jwks_file": str(config_path.parent / jwks_file) if jwks_file else None,
            "jwks_url": config.get("jwks_url"),
            "allow_insecure_url": False,
            "timeout": 5.0,
            "max_bytes": 1024 * 1024,
        }
        self.verifier = OidcJwtVerifier(
            load_oidc_jwks(**jwks),
            issuer=config["issuer"],
            audience=str(self.resource_url),
            jwks_loader=oidc_jwks_loader(**jwks),
            jwks_cache_ttl_seconds=300,
            refresh_on_unknown_kid=True,
            leeway_seconds=0,
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = await asyncio.to_thread(self.verifier.verify_claims, token)
            subject = claims.get("sub")
            client = claims.get("client_id", claims.get("azp"))
            if (
                not _nonempty(client)
                or not _nonempty(subject)
                or client not in self.clients
                or subject not in self.owners
            ):
                return None
            scope = claims.get("scope", "")
            if not isinstance(scope, str):
                return None
            # A connection identifier, never a user-supplied conversation ID or the bearer credential.
            connection_id = "oauth-" + hashlib.sha256(token.encode()).hexdigest()[:32]
            return AccessToken(
                token=token,
                client_id=client,
                subject=subject,
                scopes=scope.split(),
                expires_at=int(claims["exp"]),
                resource=str(self.resource_url),
                claims={"iss": claims["iss"], "connection_id": connection_id},
            )
        except (SessionAuthError, ValueError, TypeError, OverflowError):
            return None

    def protected_endpoint(self, app: Any) -> Any:
        guarded = RequireAuthMiddleware(
            app, required_scopes=[READ_SCOPE], resource_metadata_url=self.metadata_url
        )
        return AuthenticationMiddleware(
            guarded,
            backend=BearerAuthBackend(self, resource_server_url=self.resource_url),
        )

    def routes(self, sdk_server: Any) -> list[Any]:
        async def source(request: Any) -> Any:
            identity = self.request_identity(request, "fetch")
            try:
                value = await anyio.to_thread.run_sync(
                    sdk_server.mnemosyne_fetch_source, identity, request.path_params["id"],
                    limiter=sdk_server.mnemosyne_limiter,
                )
            except KeyError:
                return JSONResponse(
                    {"error": "Text source unavailable."}, status_code=404
                )
            return JSONResponse(value, headers={"Cache-Control": "private, no-store"})

        routes = create_protected_resource_routes(
            self.resource_url, [self.issuer_url], [READ_SCOPE, WRITE_SCOPE, DELETE_SCOPE], "Mnemosyne"
        )
        routes.append(
            Route(
                f"{self.resource_url.path.rstrip('/')}/records/{{id}}",
                methods=["GET"],
                endpoint=self.protected_endpoint(request_response(source)),
            )
        )
        return routes

    def identity(self, ctx: Any, tool_name: str) -> SessionIdentity:
        return self.request_identity(ctx.request, tool_name)

    def request_identity(self, request: Any, tool_name: str) -> SessionIdentity:
        user = request.user if request is not None else None
        if not isinstance(user, AuthenticatedUser):
            raise PermissionError("OAuth authentication is required.")
        token = user.access_token
        if tool_name == "forget":
            if DELETE_SCOPE not in token.scopes:
                raise PermissionError("Erasing a memory requires memory:delete.")
        elif tool_name in _WRITE_TOOLS and tool_name != "memory" and WRITE_SCOPE not in token.scopes:
            raise PermissionError("Changing memory requires memory:write.")
        owner = self.owners[token.subject]
        return SessionIdentity(
            **owner,
            # forget passed the delete-scope check above; memory without write scope stays read-only.
            role="agent" if tool_name == "forget" or (tool_name in _WRITE_TOOLS and WRITE_SCOPE in token.scopes)
            else "reader",
            source_trust_tier=1,
            agent_id=self.clients[token.client_id],
            session_id=token.claims["connection_id"],
            expires_at=token.expires_at,
        )

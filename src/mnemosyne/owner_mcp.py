"""Daily memory tools whose authority comes from the connection to its owner."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from typing import Any
from urllib.parse import quote

from mnemosyne.mcp_server import (
    _DESTRUCTIVE_TOOLS,
    _READ_ONLY_TOOLS,
    MCP_INSTRUCTIONS,
    MnemosyneMcpServer,
    _tool_result,
    _validate_tool_arguments,
)
from mnemosyne.security import SessionIdentity

READ_SCOPE = "memory:read"
WRITE_SCOPE = "memory:write"
DELETE_SCOPE = "memory:delete"

_FIELDS = {
    "capture": ("content", "actor", "mentioned_at", "fresh_user_statement"),
    "search": ("query", "token_budget", "lean", "query_timezone", "multi_hop"),
    "deep_search": ("query", "token_budget", "lean", "query_timezone", "multi_hop"),
    "get": ("id",),
    "reflect": ("question",),
    "list_intentions": (),
    "list_memories": ("limit", "cursor"),
    "memory": ("command", "path", "view_range", "file_text", "old_str", "new_str",
               "insert_line", "insert_text", "old_path", "new_path"),
    "supersede": ("id", "content", "actor"),  # object_value is added below
    "forget": ("cid",),
}
_ACTOR_TIERS = {"user": 1, "assistant": 2, "external": 3}
# memory checks write permission per command itself (view stays readable).
_WRITE_TOOLS = frozenset({"capture", "memory", "supersede", "forget"})


def actor_identity(identity: SessionIdentity, actor: str) -> SessionIdentity:
    """A write on the owner connection never claims more trust than its actor earns."""
    return replace(identity, source_trust_tier=max(identity.source_trust_tier, _ACTOR_TIERS[actor]))


def capture_provenance(facade: MnemosyneMcpServer, identity: SessionIdentity,
                       metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    """An owner capture's source fields: chat, written by this agent in its session, in the owner's zone."""
    return {
        "source_type": "chat",
        "source_identity": identity.agent_id,
        "session_id": identity.session_id,
        "metadata": {**(metadata or {}), "agent_id": identity.agent_id,
                     **({"source_timezone": facade.source_timezone} if facade.source_timezone else {})},
    }


def _scopes(name: str) -> list[str]:
    if name == "forget":
        return [READ_SCOPE, DELETE_SCOPE]
    return [READ_SCOPE, WRITE_SCOPE] if name in _WRITE_TOOLS else [READ_SCOPE]


def build_owner_sdk_server(
    identity_provider: Callable[[Any, str], SessionIdentity],
    *,
    oauth_metadata_url: str | None = None,
    resource_url: str | None = None,
    after_capture: Callable[[], None] | None = None,
    **facade_kwargs: Any,
) -> Any:
    """Use a local profile or a verified HTTP principal to supply all authority fields."""
    import anyio
    import mcp_types as types
    from mcp.server.lowlevel import Server

    from mnemosyne.buildinfo import build_version

    facade = MnemosyneMcpServer(fresh_local_embeddings=True, lean_reads_default=True, **facade_kwargs)
    # Facade work runs off the event loop so health, OAuth and other clients stay live, one call at
    # a time: the stateful facade is not thread-safe.
    limiter = anyio.CapacityLimiter(1)
    try:
        if facade.auth_token or facade.require_session or facade.production_profile:
            raise ValueError(
                "Owner MCP uses connection authentication. Run it separately from signed-session MCP."
            )
        tool_specs = []
        schemas = {}
        for spec in facade._published_tools(frozenset(_FIELDS)):
            name = spec["name"]
            base = spec["inputSchema"]
            fields = ("query",) if resource_url and name == "search" else _FIELDS[name]
            schema = {
                "type": "object",
                "properties": {key: base["properties"][key] for key in fields},
                "required": [key for key in fields if key in base["required"]],
                "additionalProperties": False,
            }
            description = spec["description"]
            if "actor" in fields:
                schema["properties"]["actor"] = {
                    "type": "string",
                    "enum": list(_ACTOR_TIERS),
                    "default": "assistant",
                    "description": "Use user for a fact the user supplied, assistant for an inference, or external for imported material.",
                }
            if name == "capture":
                schema["required"] = ["content"]
                description = (
                    "Save one durable memory for the connected owner with provenance."
                )
            if name == "supersede":
                schema["properties"]["content"] = {"type": "string"}
                schema["properties"]["object_value"] = {"type": "string"}
                schema["required"] = ["id"]
                description = (
                    "Replace a saved memory that the user says is outdated or wrong; the old value stays in history "
                    "and stops being recalled. For a memory cid pass corrected content. For an assertion id pass "
                    "object_value, with actor user: only a correction the user stated replaces an assertion."
                )
            if name == "forget":
                description = (
                    "Erase one saved memory (a cid) and everything derived from it, on every branch. "
                    "Call only when the user asks to forget it."
                )
            tool = {
                "name": name,
                "description": description,
                "inputSchema": schema,
                "annotations": {
                    "readOnlyHint": name in _READ_ONLY_TOOLS,
                    "destructiveHint": name in _DESTRUCTIVE_TOOLS,
                    "openWorldHint": name == "reflect",
                },
            }
            if oauth_metadata_url:
                scopes = _scopes(name)
                tool["_meta"] = {
                    "securitySchemes": [{"type": "oauth2", "scopes": scopes}]
                }
            tool_specs.append(types.Tool.model_validate(tool))
            schemas[name] = schema
            if resource_url and name == "get":
                tool_specs.append(
                    types.Tool.model_validate(
                        {
                            **tool,
                            "name": "fetch",
                            "description": "Fetch the full text of a cited memory source by ID.",
                        }
                    )
                )
                schemas["fetch"] = schema

        def fetch_source(identity: SessionIdentity, record_id: str) -> dict[str, str]:
            args = facade._bind_session_identity("get", {"id": record_id}, identity)
            value = facade.call_tool("get", args)
            record = value["record"]
            if (
                value["kind"] != "evidence"
                or record.get("user_id") != identity.user_id
                or not isinstance(record.get("content"), str)
                or not record["content"]
            ):
                raise KeyError("Text source unavailable.")
            content = record["content"]
            return {
                "id": record_id,
                "title": " ".join(content.split())[:120],
                "text": content,
                "url": f"{resource_url.rstrip('/')}/records/{quote(record_id, safe='')}",
            }

        async def list_tools(_ctx: Any, _params: Any) -> Any:
            return types.ListToolsResult(tools=[tool.model_copy(deep=True) for tool in tool_specs])

        async def call_tool(ctx: Any, params: Any) -> Any:
            name = params.name
            args = dict(params.arguments or {})

            def dispatch() -> Any:
                _validate_tool_arguments(name, args, schemas)
                identity = identity_provider(ctx, name)
                if name in {"search", "deep_search"} and facade.source_timezone:
                    # "Yesterday" is on the owner's calendar, not the server's.
                    args.setdefault("query_timezone", facade.source_timezone)
                if name == "fetch":
                    return types.CallToolResult.model_validate(
                        _tool_result(fetch_source(identity, args["id"]))
                    )
                if name in _WRITE_TOOLS and name != "memory":
                    if identity.role == "reader":
                        raise PermissionError(
                            "Changing memory requires write permission."
                        )
                if "actor" in schemas[name]["properties"]:
                    identity = actor_identity(identity, args.setdefault("actor", "assistant"))
                if name == "capture":
                    args.update(capture_provenance(facade, identity))
                if name == "supersede":
                    if ("content" in args) == ("object_value" in args):
                        raise ValueError("Pass content for a memory cid or object_value for an assertion id.")
                    if "object_value" in args:
                        if args["actor"] != "user":
                            raise PermissionError("Only a correction the user stated can replace an assertion.")
                        args["new"] = {"object_value": args.pop("object_value")}
                        del args["actor"]
                        # A user-stated correction on the owner's connection carries correction authority.
                        identity = replace(identity, source_trust_tier=0)
                if name == "forget":
                    record = facade.engine.get_evidence(identity.tenant_id, args["cid"])
                    if record is None or record.user_id != identity.user_id:
                        raise KeyError("Memory unavailable.")
                    # Safe elevation: an explicit erasure of the owner's own memory on the owner's
                    # connection; the audit event and erasure manifest name the requesting agent.
                    identity = replace(identity, role="operator", source_trust_tier=0)
                    args["requested_by"] = identity.agent_id
                bound = facade._bind_session_identity(name, args, identity)
                response = facade.call_tool(name, bound)
                if name == "capture" and after_capture is not None:
                    with suppress(Exception):  # maintenance never fails a saved memory
                        after_capture()
                if name == "search" and resource_url:
                    # OpenAI's read/fetch contract cites retrievable source documents.
                    # Recheck each hit's evidence under the same principal before linking it.
                    results = []
                    seen = set()
                    hits = [] if response["abstained"] else response["hits"]
                    for hit in hits:
                        for cid in hit.get("provenance", []):
                            if cid in seen:
                                continue
                            seen.add(cid)
                            try:
                                source = fetch_source(identity, cid)
                            except KeyError:
                                continue
                            results.append(
                                {key: source[key] for key in ("id", "title", "url")}
                            )
                    response = {"results": results}
                return types.CallToolResult.model_validate(_tool_result(response))

            try:
                return await anyio.to_thread.run_sync(dispatch, limiter=limiter)
            except PermissionError as exc:
                meta = None
                if oauth_metadata_url:
                    scopes = " ".join(_scopes(name))
                    challenge = f'Bearer error="insufficient_scope", resource_metadata="{oauth_metadata_url}", scope="{scopes}"'
                    meta = {"mcp/www_authenticate": [challenge]}
                return types.CallToolResult(
                    is_error=True,
                    meta=meta,
                    content=[types.TextContent(type="text", text=str(exc))],
                )
            except (ValueError, KeyError) as exc:
                return types.CallToolResult(
                    is_error=True,
                    content=[types.TextContent(type="text", text=str(exc))],
                )

        server = Server(
            "mnemosyne-memory",
            version=build_version(),
            instructions=MCP_INSTRUCTIONS,
            on_list_tools=list_tools,
            on_call_tool=call_tool,
        )
        server.mnemosyne_mcp_facade = facade
        server.mnemosyne_call_tool = call_tool
        server.mnemosyne_limiter = limiter
        if resource_url:
            server.mnemosyne_fetch_source = fetch_source
        return server
    except BaseException:
        with suppress(Exception):
            facade.close()
        raise

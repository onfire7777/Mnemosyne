"""Hosted OAuth over the real SDK, with distinct clients sharing one durable owner."""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import re
import subprocess
import sys
import time

import pytest

pytest.importorskip("mcp")
import httpx2 as httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from mnemosyne.hosted_oauth import HostedOAuth, hosted_configuration
from mnemosyne.shared_profile import SharedProfile
from mnemosyne.mcp_server import (
    build_sdk_streamable_http_app,
    main,
    serve_sdk_streamable_http,
)

RESOURCE = "https://memory.example/mcp"
ISSUER = "https://identity.example/realms/memory"


@pytest.fixture
def installation(tmp_path: Path):
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key()))
    jwk.update(kid="server-key", alg="RS256", use="sig")
    (tmp_path / "jwks.json").write_text(json.dumps({"keys": [jwk]}), encoding="utf-8")
    profile = {"tenant_id": "shared", "user_id": "owner"}
    config = {
        "resource": RESOURCE,
        "issuer": ISSUER,
        "jwks_file": "jwks.json",
        "clients": {"chatgpt-registration": "chatgpt", "claude-registration": "claude"},
        "owners": {
            "person-a": profile,
            "linked-account": profile,
            "person-b": {"tenant_id": "other", "user_id": "other"},
        },
    }
    path = tmp_path / "hosted.json"
    path.write_text(json.dumps(config), encoding="utf-8")

    def token(**overrides):
        claims = {
            "sub": "person-a",
            "client_id": "chatgpt-registration",
            "iss": ISSUER,
            "aud": RESOURCE,
            "exp": int(time.time()) + 600,
            "scope": "memory:read memory:write",
            **overrides,
        }
        return jwt.encode(
            claims, signing_key, algorithm="RS256", headers={"kid": "server-key"}
        )

    return path, token


@asynccontextmanager
async def session(app, token, *, endpoint=RESOURCE):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app) if app else None,
        headers={"Authorization": f"Bearer {token}"},
    ) as http:
        async with streamable_http_client(
            endpoint, http_client=http, terminate_on_close=False
        ) as streams:
            async with ClientSession(streams[0], streams[1]) as client:
                await client.initialize()
                yield client


def test_hosted_clients_share_only_their_linked_owner(tmp_path, installation):
    path, token = installation
    app = build_sdk_streamable_http_app(
        hosted_oauth=HostedOAuth(path),
        store_path=tmp_path / "store",
        backend="sqlite",
    )

    async def exercise():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://memory.example",
            ) as client:
                missing = await client.post("/mcp")
                assert missing.status_code == 401
                metadata = (
                    "https://memory.example/.well-known/oauth-protected-resource/mcp"
                )
                assert metadata in missing.headers["WWW-Authenticate"]
                response = await client.get(metadata)
                assert response.json()["resource"] == RESOURCE
                assert response.json()["authorization_servers"] == [ISSUER]
                assert response.json()["scopes_supported"] == [
                    "memory:read",
                    "memory:write",
                    "memory:delete",
                ]
                for overrides in (
                    {"exp": int(time.time()) - 10},
                    {"exp": int(time.time())},
                    {"aud": "another-resource"},
                    {"iss": "another-issuer"},
                    {"sub": "unlinked"},
                    {"client_id": "unknown"},
                ):
                    denied = await client.post(
                        "/mcp",
                        headers={"Authorization": f"Bearer {token(**overrides)}"},
                    )
                    assert denied.status_code == 401, overrides
                denied = await client.post(
                    "/mcp", headers={"Authorization": f"Bearer {token(scope='openid')}"}
                )
                assert denied.status_code == 403
            async with session(app, token()) as writer:
                listed = await writer.list_tools()
                assert {tool.name for tool in listed.tools} == {
                    "search",
                    "fetch",
                    "get",
                    "deep_search",
                    "reflect",
                    "capture",
                    "list_intentions",
                    "memory",
                    "list_memories",
                    "supersede",
                    "forget",
                }
                capture = next(tool for tool in listed.tools if tool.name == "capture")
                assert capture.meta["securitySchemes"][0]["scopes"] == [
                    "memory:read",
                    "memory:write",
                ]
                # sw/event-time; fz/erasure-completeness adds fresh_user_statement (live re-statement after a forget)
                assert set(capture.input_schema["properties"]) == {
                    "actor", "content", "mentioned_at", "fresh_user_statement"}
                stored = await writer.call_tool(
                    "capture",
                    {
                        "actor": "user",
                        "content": "The garden key hangs beside the marigolds.",
                    },
                )
                assert not stored.is_error, stored.content
                cid = stored.structured_content["cid"]
            async with session(
                app,
                token(
                    client_id="claude-registration",
                    sub="linked-account",
                    scope="memory:read",
                ),
            ) as reader:
                found = await reader.call_tool(
                    "search", {"query": "garden key marigolds"}
                )
                assert not found.is_error, found.content
                assert set(found.structured_content) == {"results"}
                result = found.structured_content["results"][0]
                assert (
                    result["id"] == cid and result["url"] == f"{RESOURCE}/records/{cid}"
                )
                fetched = (
                    await reader.call_tool("fetch", {"id": cid})
                ).structured_content
                assert fetched == {
                    **result,
                    "text": "The garden key hangs beside the marigolds.",
                }
                record = (
                    await reader.call_tool("get", {"id": cid})
                ).structured_content["record"]
                assert (
                    record["tenant_id"],
                    record["user_id"],
                    record["source_identity"],
                ) == ("shared", "owner", "chatgpt")
                assert record["trust_tier"] == 1
                assert record["session_id"].startswith("oauth-")
                denied = await reader.call_tool("capture", {"content": "read-only"})
                assert (
                    denied.is_error
                    and "memory:write" in denied.meta["mcp/www_authenticate"][0]
                )
                denied = await reader.call_tool("forget", {"cid": cid})
                assert (
                    denied.is_error
                    and 'scope="memory:read memory:delete"' in denied.meta["mcp/www_authenticate"][0]
                )
                denied = await reader.call_tool("supersede", {"id": cid, "content": "moved"})
                assert (
                    denied.is_error
                    and "memory:write" in denied.meta["mcp/www_authenticate"][0]
                )
                assert (
                    await reader.call_tool("get", {"id": cid, "tenant_id": "other"})
                ).is_error
                assert (await reader.call_tool("erase", {"id": cid})).is_error
            async with session(app, token(sub="person-b")) as stranger:
                assert (await stranger.call_tool("get", {"id": cid})).is_error
                assert not (
                    await stranger.call_tool(
                        "search", {"query": "garden key marigolds"}
                    )
                ).structured_content["results"]
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app)
            ) as client:
                assert (await client.get(result["url"])).status_code == 401
                other = await client.get(
                    result["url"],
                    headers={"Authorization": f"Bearer {token(sub='person-b')}"},
                )
                assert other.status_code == 404
                source = await client.get(
                    result["url"], headers={"Authorization": f"Bearer {token()}"}
                )
                assert source.json() == fetched

    asyncio.run(exercise())


def test_hosted_rejects_conflicting_configuration(tmp_path, installation):
    path, _ = installation
    oauth = HostedOAuth(path)
    with pytest.raises(ValueError, match="resource path"):
        build_sdk_streamable_http_app(hosted_oauth=oauth, streamable_http_path="/wrong")
    with pytest.raises(ValueError, match="connection authentication"):
        build_sdk_streamable_http_app(
            hosted_oauth=oauth,
            require_session=True,
            backend="sqlite",
            store_path=tmp_path / "store",
        )
    with pytest.raises(ValueError, match="loopback"):
        serve_sdk_streamable_http(hosted_oauth=oauth, host="0.0.0.0")
    with pytest.raises(SystemExit):
        main(["--hosted-oauth", str(path)])
    config = json.loads(path.read_text(encoding="utf-8"))
    config["owners"]["person-b"]["tenant_id"] = "shared"
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="distinct tenants"):
        HostedOAuth(path)


def test_profile_stdio_and_network_host_share_in_both_directions(
    tmp_path, installation
):
    config, token = installation
    descriptor = tmp_path / "memory profile.json"
    cli = [sys.executable, "-m", "mnemosyne", "profile"]
    subprocess.run(
        [
            *cli,
            "init",
            "--profile",
            str(descriptor),
            "--tenant",
            "shared",
            "--user",
            "owner",
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    host = [
        *cli,
        "host",
        "--profile",
        str(descriptor),
        "--oauth-config",
        str(config),
        "--port",
        "0",
    ]
    refused = subprocess.run(host, text=True, capture_output=True, timeout=30)
    assert (
        refused.returncode
        and "Every authorized subject must map to this profile" in refused.stderr
    )
    generated = subprocess.run(
        [
            *cli,
            "host-config",
            "--profile",
            str(descriptor),
            "--resource",
            RESOURCE,
            "--issuer",
            ISSUER,
            "--jwks-url",
            ISSUER + "/keys",
            "--subject",
            "person-a",
            "--client",
            "claude-registration=claude",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    data = json.loads(generated.stdout)
    assert data.pop("jwks_url") == ISSUER + "/keys"
    # Exercise the same generated policy offline with the issuer's fixture public keys.
    data["jwks_file"] = "jwks.json"
    config.write_text(json.dumps(data), encoding="utf-8")

    async def run():
        proc = await asyncio.create_subprocess_exec(
            *host, stderr=asyncio.subprocess.PIPE
        )
        try:
            # Let the OS allocate a port and use the running service's announced address.
            async with asyncio.timeout(45):
                while line := await proc.stderr.readline():
                    match = re.search(
                        r"Uvicorn running on (http://127\.0\.0\.1:\d+)", line.decode()
                    )
                    if match:
                        endpoint = match.group(1) + "/mcp"
                        break
                else:
                    pytest.fail(
                        f"Profile host exited before opening the listener ({await proc.wait()})"
                    )

            spec = StdioServerParameters(
                command=sys.executable,
                args=[
                    *cli[1:],
                    "serve",
                    "--profile",
                    str(descriptor),
                    "--agent",
                    "local-hermes",
                ],
            )
            async with stdio_client(spec) as streams:
                async with ClientSession(*streams) as local:
                    await local.initialize()
                    async with session(
                        None, token(client_id="claude-registration"), endpoint=endpoint
                    ) as cloud:
                        local_write = await local.call_tool(
                            "capture",
                            {
                                "actor": "user",
                                "content": "The lighthouse mascot is Juniper.",
                            },
                        )
                        assert not local_write.is_error, local_write.content
                        cid = local_write.structured_content["cid"]
                        fetched = await cloud.call_tool("fetch", {"id": cid})
                        assert (
                            not fetched.is_error
                            and fetched.structured_content["text"]
                            == "The lighthouse mascot is Juniper."
                        )
                        remote_write = await cloud.call_tool(
                            "capture",
                            {
                                "actor": "user",
                                "content": "The cactus club meets on Thursday.",
                            },
                        )
                        assert not remote_write.is_error, remote_write.content
                        remote_cid = remote_write.structured_content["cid"]
                        found = await local.call_tool("get", {"id": remote_cid})
                        assert not found.is_error, found.content
                        record = found.structured_content["record"]
                        assert (
                            record["cid"] == remote_cid
                            and record["source_identity"] == "claude"
                        )
                        assert record["content"] == "The cactus club meets on Thursday."
        finally:
            if proc.returncode is None:
                proc.terminate()
            try:
                await asyncio.wait_for(proc.communicate(), timeout=10)
            except TimeoutError:
                proc.kill()
                await proc.communicate()

    asyncio.run(run())


def test_host_config_generator_binds_the_profile(tmp_path):
    profile = SharedProfile("personal", "jules", tmp_path / "memory")
    defaults = dict(
        resource=RESOURCE,
        issuer=ISSUER,
        jwks_url=ISSUER + "/keys",
        subjects=["s1", "s2"],
        clients=["c1=claude", "c2=chatgpt"],
    )
    generated = hosted_configuration(profile, **defaults)
    assert generated["clients"] == {"c1": "claude", "c2": "chatgpt"}
    assert generated["owners"] == {
        sub: {"tenant_id": "personal", "user_id": "jules"} for sub in ("s1", "s2")
    }
    for invalid in (
        {"resource": "http://memory.example/mcp"},
        {"issuer": ISSUER + "?extra"},
        {"subjects": ["s1", "s1"]},
        {"clients": ["c1=claude", "c1=chatgpt"]},
        {"clients": ["c1"]},
        {"jwks_url": "https://user:pass@example.com/keys"},
    ):
        with pytest.raises(ValueError):
            hosted_configuration(profile, **(defaults | invalid))

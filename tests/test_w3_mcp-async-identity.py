"""Wave 3: MCP SDK servers keep the event loop free, and lifecycle turns record their writer."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest


def _slow_and_serial(facade):
    """Replace facade.call_tool with a blocking call that records any overlap."""
    state = {"active": 0, "overlap": False}
    lock = threading.Lock()

    def slow(name, arguments):
        with lock:
            state["active"] += 1
            state["overlap"] |= state["active"] > 1
        time.sleep(0.3)
        with lock:
            state["active"] -= 1
        raise KeyError("slow")

    facade.call_tool = slow
    return state


async def _gaps_while(calls):
    """Run the calls next to a 10 ms ticker; return the ticker's largest gap."""
    gaps = []
    done = asyncio.Event()

    async def ticker():
        last = time.perf_counter()
        while not done.is_set():
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    task = asyncio.create_task(ticker())
    started = time.perf_counter()
    await asyncio.gather(*calls)
    wall = time.perf_counter() - started
    done.set()
    await task
    return max(gaps), wall


def test_sdk_server_runs_tools_off_the_loop_one_at_a_time(tmp_path):
    pytest.importorskip("mcp")
    from mnemosyne.mcp_server import build_sdk_server

    server = build_sdk_server(backend="sqlite", store_path=tmp_path / "store")
    try:
        state = _slow_and_serial(server.mnemosyne_mcp_facade)
        call = server.mnemosyne_call_tool
        owner = {"tenant_id": "t", "user_id": "u"}
        gap, wall = asyncio.run(_gaps_while([call("search", {**owner, "query": "a"}), call("search", {**owner, "query": "b"})]))
    finally:
        server.mnemosyne_mcp_facade.close()
    assert gap < 0.2  # health checks, OAuth and pings are served while a tool runs
    assert not state["overlap"] and wall >= 0.6  # the facade still runs one call at a time


def test_owner_server_runs_tools_off_the_loop_one_at_a_time(tmp_path):
    pytest.importorskip("mcp")
    from mcp_types import CallToolRequestParams

    from mnemosyne.owner_mcp import build_owner_sdk_server
    from mnemosyne.shared_profile import SharedProfile, bind_sqlite_owner, initialize_profile

    initialize_profile(tmp_path / "owner.json", store=tmp_path / "store")
    profile = SharedProfile.load(tmp_path / "owner.json")
    bind_sqlite_owner(profile.store, profile.tenant_id, profile.user_id)
    identity = profile.session("test-agent")
    server = build_owner_sdk_server(lambda _ctx, _name: identity, backend="sqlite", store_path=profile.store)
    try:
        state = _slow_and_serial(server.mnemosyne_mcp_facade)
        params = CallToolRequestParams(name="get", arguments={"id": "missing"})
        call = server.mnemosyne_call_tool
        results = []

        async def one():
            results.append(await call(None, params))

        gap, wall = asyncio.run(_gaps_while([one(), one()]))
    finally:
        server.mnemosyne_mcp_facade.close()
    assert gap < 0.2
    assert not state["overlap"] and wall >= 0.6
    assert all(result.is_error for result in results)  # the KeyError still becomes a tool error


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_lifecycle_turns_record_their_writer_as_metadata_only(tmp_path, backend):
    import json

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.hosts.hermes import HermesAdapter
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.security import SessionIdentity
    from mnemosyne.sqlite_engine import SqliteEngine

    engine = SqliteEngine(tmp_path / "db") if backend == "sqlite" else LocalMemoryEngine()
    tools = MemoryTools(engine)
    identity = SessionIdentity("t", "u", "operator", 1, agent_id="claude-code", session_id="s")
    observed = tools.observe_turn("t", "u", "s", "Please keep the Atlas notes short.", "Will do.",
                                  observation_id="w3:one", session_identity=identity)
    runtime = tools._learning_runtime()
    episode = runtime.episode("t", observed["episode_id"])
    assert episode["agent_id"] == "claude-code"
    sources = [engine.get_evidence("t", cid) for cid in episode["source_cids"]]
    assert sources and all(source.metadata.get("agent_id") == "claude-code" for source in sources)
    assert not any(source.source_identity for source in sources)  # the corroboration root is unchanged

    adapter = HermesAdapter(LearningRuntime(engine), tenant_id="t", user_id="u")
    adapter.initialize("h")
    hermes = adapter.sync_turn("Run the Atlas checks.", "Done.", messages=[
        {"role": "user", "content": "Run the Atlas checks."},
        {"role": "tool", "name": "pytest", "content": json.dumps({"output": "2 passed", "passed": 2, "failed": 0})},
    ])
    rows = [engine.get_evidence("t", cid) for cid in adapter.runtime.episode("t", hermes["episode_id"])["source_cids"]]
    assert {row.source_type for row in rows} >= {"learning_turn", "learning_tool_result"}
    assert all(row.metadata.get("agent_id") == "hermes" and not row.source_identity for row in rows)
    adapter.shutdown()

    # A direct library caller still writes without naming an agent.
    plain = LearningRuntime(engine).observe_turn("t", "u", "p", "Atlas uses Debian.", "")
    assert "agent_id" not in LearningRuntime(engine).episode("t", plain["episode_id"])

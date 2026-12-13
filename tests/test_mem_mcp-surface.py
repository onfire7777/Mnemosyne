"""Regressions for the agent-facing MCP surface: lean reads, list tools, graph scope, tool profile."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from mnemosyne.mcp_server import MnemosyneMcpServer
from mnemosyne.pipeline import LEAN_HIT_DIAGNOSTIC_KEYS

TENANT, USER = "tenant-surface", "user-surface"
FACTS = (
    "The billing service deploys every Tuesday at noon.",
    "The billing service runs on the payments cluster.",
    "Priya owns the billing service rollout checklist.",
)


def _rpc(server: MnemosyneMcpServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    response = server.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    )
    assert response is not None
    result = response["result"]
    assert not result.get("isError"), result
    return result["structuredContent"]


def _seeded(tmp_path: Path, **kwargs: Any) -> MnemosyneMcpServer:
    server = MnemosyneMcpServer(store_path=tmp_path / "store.json", **kwargs)
    for fact in FACTS:
        _rpc(server, "capture", {"tenant_id": TENANT, "user_id": USER, "actor": "user",
                                 "source_type": "conversation", "content": fact})
    return server


def test_lean_hits_carry_memory_not_ranking_internals(tmp_path: Path) -> None:
    server = _seeded(tmp_path)
    try:
        ask = {"tenant_id": TENANT, "user_id": USER, "query": "When does the billing service deploy?"}
        full = _rpc(server, "search", {**ask, "lean": False})
        lean = _rpc(server, "search", {**ask, "lean": True})
    finally:
        server.close()

    assert lean["hits"] and [h["id"] for h in lean["hits"]] == [h["id"] for h in full["hits"]]
    text_bytes = sum(len(hit["text"]) for hit in lean["hits"])
    for hit in lean["hits"]:
        assert {"id", "kind", "text", "score", "channel", "trust_tier", "provenance"} <= set(hit)
        assert {"memory_type", "created_at"} <= set(hit["metadata"])
        assert not set(LEAN_HIT_DIAGNOSTIC_KEYS) & set(hit["metadata"])
        assert "tenant_id" not in hit and "branch" not in hit
        assert hit["metadata"].get("source_evidence_cids") != hit["provenance"]
    # A bound on non-text bytes per hit, so new diagnostics cannot drift in unnoticed.
    overhead = len(json.dumps(lean["hits"])) - text_bytes
    assert overhead <= 900 * len(lean["hits"]), overhead


def _lean_default(server: MnemosyneMcpServer) -> dict[str, Any]:
    listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    assert listed is not None
    schemas = {tool["name"]: tool["inputSchema"] for tool in listed["result"]["tools"]}
    return {name: schemas[name]["properties"]["lean"]["default"] for name in ("search", "deep_search")}


def test_agent_hosts_read_lean_by_default_and_lean_false_restores_explain(tmp_path: Path) -> None:
    ask = {"tenant_id": TENANT, "user_id": USER, "query": "When does the billing service deploy?"}
    server = _seeded(tmp_path, lean_reads_default=True)
    try:
        assert _lean_default(server) == {"search": True, "deep_search": True}
        for name in ("search", "deep_search"):
            bare = _rpc(server, name, ask)
            full = _rpc(server, name, {**ask, "lean": False})
            assert "explain" not in bare and "explain" in full
            assert [h["id"] for h in bare["hits"]] == [h["id"] for h in full["hits"]]
            for key in ("abstained", "uncertainty_note", "token_budget", "used_tokens"):
                assert bare[key] == full[key]
            # Activation recency reads the wall clock, so two calls differ in the last digits.
            assert bare["confidence"] == pytest.approx(full["confidence"], abs=1e-6)
            assert len(json.dumps(bare)) * 3 <= len(json.dumps(full))
        # The library method keeps its full answer.
        assert "explain" in server.tools.search(**ask)
    finally:
        server.close()

    plain = MnemosyneMcpServer(store_path=tmp_path / "store.json")
    try:
        assert _lean_default(plain) == {"search": False, "deep_search": False}
        assert "explain" in _rpc(plain, "search", ask)
    finally:
        plain.close()


def _runtime() -> Any:
    path = Path(__file__).parents[1] / "integrations/codex/runtime_template.py"
    spec = importlib.util.spec_from_file_location("mcp_surface_runtime_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_fresh_call_returns_list_results_and_still_rejects_scalars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = _runtime()
    child = tmp_path / "runtime.py"
    monkeypatch.setattr(runtime, "__file__", str(child))
    child.write_text('import json,sys\njson.load(sys.stdin)\nprint(json.dumps([{"id": "page-1"}]))\n')
    assert runtime.fresh_call("knowledge_page_list", {"tenant_id": "t"}) == [{"id": "page-1"}]
    for scalar in ("null", '"text"'):
        child.write_text(f"import json,sys\njson.load(sys.stdin)\nprint({scalar!r})\n")
        with pytest.raises(ValueError, match="invalid response"):
            runtime.fresh_call("knowledge_page_list", {"tenant_id": "t"})


def test_graph_tools_read_the_callers_own_relations_and_hide_others(tmp_path: Path) -> None:
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.mcp_tools import MemoryTools

    tools = MemoryTools(LocalMemoryEngine())
    tools.capture(TENANT, USER, "user", "conversation", "My sister Ilromisa lives in Lisbon.")
    for reader, visible in ((USER, True), ("someone-else", False), (None, False)):
        assert bool(tools.graph_neighbors(TENANT, ["Ilromisa"], user_id=reader)["hits"]) is visible
        assert bool(tools.graph_query(TENANT, ["Ilromisa"], hops=2, user_id=reader)["hits"]) is visible

    # The hop horizon is the caller's view: the owner-only edge user-Ilromisa must not
    # pull the tenant-wide edge Ilromisa-Porto into a one-hop answer for anyone else.
    tools.relation(TENANT, "Ilromisa", "visits", "Porto")
    tools.relation(TENANT, "Porto", "hosts", "user")

    def texts(hops: int) -> set[str]:
        return {hit["text"] for hit in tools.graph_query(TENANT, ["user"], hops=hops)["hits"]}

    assert "Ilromisa visits Porto" not in texts(1)
    assert "Ilromisa visits Porto" in texts(2)

    # A signed session binds the caller's identity into both tools.
    for name in ("graph_neighbors", "graph_query"):
        assert {"user_id", "role"} <= MnemosyneMcpServer._tool_parameter_names(name)


def test_agent_profile_lists_a_described_compact_surface_and_keeps_every_tool_callable(tmp_path: Path) -> None:
    from mnemosyne.mcp_server import _AGENT_TOOLS, MCP_INSTRUCTIONS
    from mnemosyne.security import SessionIdentity, SessionTokenVerifier

    secret = "s" * 32
    full = MnemosyneMcpServer(store_path=tmp_path / "full.json")
    agent = MnemosyneMcpServer(store_path=tmp_path / "agent.json", session_secret=secret,
                               require_session=True, tool_profile="agent")
    try:
        full_listed = full.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        assert full_listed == full.tool_specs and len(full_listed) > len(_AGENT_TOOLS)
        listed = agent.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        assert {tool["name"] for tool in listed} == _AGENT_TOOLS
        assert len(json.dumps(listed, separators=(",", ":"))) < 20000
        for tool in listed:
            schema = tool["inputSchema"]
            assert not {"tenant_id", "user_id", "role", "source_trust_tier", "break_glass", "lawful_basis"} & (
                set(schema["properties"]) | set(schema["required"]))
            assert all(prop.get("description") for prop in schema["properties"].values()), tool["name"]
        init = agent.handle({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}})
        assert init["result"]["instructions"] == MCP_INSTRUCTIONS
        report = next(tool for tool in listed if tool["name"] == "report_use")
        assert report["inputSchema"]["required"] == ["receipt_id", "used"] and "report_use" in MCP_INSTRUCTIONS

        token = SessionTokenVerifier(secret).sign(SessionIdentity(
            TENANT, USER, "operator", 0, agent_id="agent", session_id="s1", expires_at=2**31))
        # A hidden tool and a call that still names the bound tenant both validate.
        for name, arguments in (("mental_model_list", {}),
                                ("search", {"tenant_id": TENANT, "query": "billing"})):
            _rpc(agent, name, {**arguments, "session_token": token})
    finally:
        full.close()
        agent.close()


def test_runtime_claims_agent_trust_only_for_non_user_captures() -> None:
    claimed_trust = _runtime().claimed_trust
    assert claimed_trust("capture", {"actor": "assistant"}) == 2
    assert claimed_trust("ingest", {"actor": "external"}) == 2
    assert claimed_trust("capture", {"actor": "user"}) == 0
    assert claimed_trust("capture", {"actor": "assistant", "trust_tier": 1}) == 1
    for name in ("correct", "forget", "observe_turn"):
        assert claimed_trust(name, {}) == 0

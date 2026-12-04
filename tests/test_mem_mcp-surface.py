"""Regressions for the agent-facing MCP surface: lean reads, list tools, graph scope, tool profile."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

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
